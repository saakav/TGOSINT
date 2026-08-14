import asyncio
import json
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import URLError

from pydantic import ValidationError

from src.analyzer import AnalysisFailed, InputTooLongError, analyze_text
from src.collector import collect
from src.daily import _chunk_posts, _manifest, build_daily_digest
from src.io_utils import atomic_write_json, atomic_write_text
from src.json_tools import JsonExtractionError, extract_json
from src.ollama_client import OllamaError, call_model
from src.post_utils import normalise_text, read_post
from src.prompts import SYSTEM_RULES
from src.schemas import AnalysisResult, DailySynthesisResult
from src.settings import load_settings


VALID = {
    "importance": 1,
    "events": [{"text": "МИД Молдовы отозвал посла", "status": "reported"}],
    "claims": [{"text": "Источник утверждает, что БПЛА был российским", "source_position": "claim", "confidence": "medium"}],
    "contradictions": [{"text": "Один источник утверждает российское происхождение БПЛА, другой указывает, что принадлежность не установлена"}],
    "entities": {"persons": [], "organizations": [], "locations": []},
    "needs_verification": True,
}

SYNTHESIS = {
    "date": "2026-08-14",
    "key_events": [{"text": "МИД Молдовы отозвал посла", "status": "reported", "source_post_ids": ["one"], "source_count": 1}],
    "claims": [], "contradictions": [], "themes": ["дипломатия"], "needs_verification": ["Событие требует проверки"],
    "duplicate_groups": [], "entities": {"persons": [], "organizations": [], "locations": []},
}


class JsonSchemaTests(unittest.TestCase):
    def test_json_variants(self):
        encoded = json.dumps(VALID, ensure_ascii=False)
        self.assertEqual(extract_json(encoded), VALID)
        self.assertEqual(extract_json(f"```json\n{encoded}\n```"), VALID)
        self.assertEqual(extract_json(f"Вот результат:\n{encoded}\nКонец"), VALID)
        self.assertEqual(extract_json(encoded[:-1] + ",}"), VALID)

    def test_comments_and_empty_are_controlled_errors(self):
        with self.assertRaises(JsonExtractionError): extract_json('{"importance": 1 // comment}')
        with self.assertRaises(JsonExtractionError): extract_json("")

    def test_real_enum_strings_validate(self):
        result = AnalysisResult.model_validate(VALID)
        self.assertEqual(result.events[0].status.value, "reported")
        self.assertEqual(result.claims[0].source_position.value, "claim")
        self.assertEqual(result.contradictions[0].type.value, "contextual")

    def test_inference_is_canonical_and_not_fact(self):
        payload = VALID | {"claims": [{"text": "В тексте отсутствуют данные, позволяющие установить принадлежность БПЛА", "source_position": "inference", "confidence": "high"}]}
        self.assertEqual(AnalysisResult.model_validate(payload).claims[0].source_position.value, "inference")

    def test_strict_non_enum_scalars_and_extra_fields(self):
        with self.assertRaises(ValidationError): AnalysisResult.model_validate(VALID | {"importance": "1"})
        with self.assertRaises(ValidationError): AnalysisResult.model_validate(VALID | {"needs_verification": 1})
        with self.assertRaises(ValidationError): AnalysisResult.model_validate(VALID | {"reasoning": "no"})


class ParsingTests(unittest.TestCase):
    def test_bom_crlf_markdown_links_emoji_quotes_and_code(self):
        content = "\ufeff---\r\nchannel: test\r\npost_id: test_1\r\n---\r\n\r\n> цитата 😀\r\n[ссылка](https://example.test)\r\n```\r\n  code  \r\n```\r\n"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "post.md"; path.write_bytes(content.encode("utf-8"))
            post = read_post(path)
        self.assertEqual(post.metadata["channel"], "test")
        self.assertIn("> цитата 😀", post.text)
        self.assertIn("[ссылка](https://example.test)", post.text)
        self.assertIn("  code  ", post.text)
        self.assertEqual(normalise_text(post.text), post.text)


class EntityGraphTests(unittest.TestCase):
    @staticmethod
    def payload() -> dict:
        return VALID | {
            "entities": {
                "persons": [{"name": "Посол государства X", "entity_type": "person", "mention_status": "explicit", "confidence": "high"}],
                "organizations": [{"name": "власти государства Y", "entity_type": "government_body", "mention_status": "explicit", "confidence": "high"}],
                "locations": [],
                "other": [
                    {"name": "Посольство государства X", "entity_type": "diplomatic_mission", "mention_status": "inferred", "confidence": "high"},
                    {"name": "Государство X", "entity_type": "state", "mention_status": "normalized", "confidence": "high"},
                ],
            },
            "entity_relations": [
                {"from": "Посол государства X", "to": "Посольство государства X", "relation": "represents", "source": "inferred", "confidence": "high"},
                {"from": "Посольство государства X", "to": "Государство X", "relation": "affiliated_with", "source": "normalized", "confidence": "medium"},
            ],
        }

    def test_explicit_and_inferred_entities_with_russian_text(self):
        result = AnalysisResult.model_validate(self.payload())
        self.assertEqual(result.entities.persons[0].mention_status.value, "explicit")
        self.assertEqual(result.entities.organizations[0].entity_type.value, "government_body")
        self.assertEqual(result.entities.other[0].mention_status.value, "inferred")
        self.assertEqual(result.entities.other[1].mention_status.value, "normalized")
        self.assertNotIn("Иван", {entity.name for entity in result.entities.persons})

    def test_inferred_and_normalized_relation_have_source_and_confidence(self):
        result = AnalysisResult.model_validate(self.payload())
        relation = result.entity_relations[0]
        self.assertEqual((relation.relation.value, relation.source.value, relation.confidence.value), ("represents", "inferred", "high"))
        self.assertEqual(result.model_dump(mode="json", by_alias=True)["entity_relations"][0]["from"], "Посол государства X")

    def test_explicit_relation(self):
        payload = self.payload()
        payload["entity_relations"] = [{"from": "Посол государства X", "to": "власти государства Y", "relation": "associated_with", "source": "explicit", "confidence": "low"}]
        self.assertEqual(AnalysisResult.model_validate(payload).entity_relations[0].source.value, "explicit")

    def test_inferred_entity_cannot_be_relabelled_as_explicit_by_defaults(self):
        result = AnalysisResult.model_validate(self.payload())
        self.assertNotEqual(result.entities.other[0].mention_status.value, "explicit")

    def test_relation_to_invented_entity_is_rejected(self):
        payload = self.payload()
        payload["entity_relations"].append({"from": "Посол государства X", "to": "Придуманная организация", "relation": "works_for", "source": "inferred", "confidence": "high"})
        with self.assertRaises(ValidationError): AnalysisResult.model_validate(payload)

    def test_duplicate_mentions_are_preserved_not_merged(self):
        payload = self.payload()
        payload["entities"]["persons"].append({"name": "Посол государства X", "entity_type": "person", "mention_status": "explicit", "confidence": "medium"})
        result = AnalysisResult.model_validate(payload)
        self.assertEqual(len(result.entities.persons), 2)

    def test_legacy_entity_json_is_backward_compatible(self):
        legacy = VALID | {"entities": {"persons": [{"name": "Сущность"}], "organizations": [], "locations": []}}
        entity = AnalysisResult.model_validate(legacy).entities.persons[0]
        self.assertEqual((entity.entity_type.value, entity.mention_status.value), ("other", "unknown"))

    def test_prompt_prohibits_invented_names_and_unsupported_organizations(self):
        self.assertIn("Не придумывай имя человека", SYSTEM_RULES)
        self.assertIn("Если контекста недостаточно для организации или связи, не создавай их", SYSTEM_RULES)
        self.assertIn("никогда не являются явно упомянутым текстовым фактом", SYSTEM_RULES)

    def test_markdown_url_and_emoji_entity_names_are_not_rewritten(self):
        payload = self.payload()
        payload["entities"]["other"].append({"name": "[Медиа 😀](https://example.test)", "entity_type": "media", "mention_status": "explicit", "confidence": "high"})
        names = {entity.name for entity in AnalysisResult.model_validate(payload).entities.other}
        self.assertIn("[Медиа 😀](https://example.test)", names)


class RetryTests(unittest.TestCase):
    def setUp(self): self.settings = load_settings()

    @patch("src.analyzer.call_model")
    def test_one_validation_correction_only(self, model):
        model.side_effect = ["{bad", json.dumps(VALID)]
        result, _ = analyze_text("текст", self.settings)
        self.assertEqual(result.importance, 1)
        self.assertEqual(model.call_count, 2)
        self.assertEqual(model.call_args_list[1].kwargs["transport_retries"], 0)

    @patch("src.analyzer.call_model")
    def test_json_comment_triggers_controlled_correction(self, model):
        model.side_effect = ['{"importance": 1 // comment}', json.dumps(VALID)]
        self.assertEqual(analyze_text("текст", self.settings)[0].importance, 1)
        self.assertEqual(model.call_count, 2)

    @patch("src.analyzer.call_model", side_effect=OllamaError("offline"))
    def test_ollama_unavailable_is_controlled(self, _):
        with self.assertRaises(AnalysisFailed): analyze_text("текст", self.settings)

    def test_long_post_is_not_silently_truncated(self):
        with self.assertRaises(InputTooLongError): analyze_text("а" * 12001, self.settings)

    def test_empty_post_is_controlled(self):
        with self.assertRaises(AnalysisFailed): analyze_text("\n \t", self.settings)

    @patch("src.ollama_client.urlopen", side_effect=URLError("offline"))
    def test_transport_retry_is_exactly_three_attempts(self, urlopen):
        with self.assertRaises(OllamaError): call_model("{}", self.settings.ollama)
        self.assertEqual(urlopen.call_count, 3)

    @patch("src.ollama_client.urlopen", side_effect=TimeoutError("timed out"))
    def test_timeout_uses_same_bounded_transport_retry(self, urlopen):
        with self.assertRaises(OllamaError): call_model("{}", self.settings.ollama)
        self.assertEqual(urlopen.call_count, 3)


class DailyTests(unittest.TestCase):
    def setUp(self): self.settings = load_settings()

    @staticmethod
    def _post(path: Path, post_id: str, channel: str, text: str) -> None:
        path.write_text(f"---\nchannel: {channel}\npost_id: {post_id}\n---\n\n{text}", encoding="utf-8")

    def test_100_posts_each_in_one_ordinary_chunk(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            for number in range(100): self._post(base / f"{number}.md", f"post_{number}", f"channel_{number}", ("текст " * (number % 15 + 1)) + str(number))
            chunks, _, _ = _chunk_posts(sorted(base.glob("*.md")), 1200)
            ids = [unit.original_post_id for chunk in chunks if chunk.kind == "ordinary" for unit in chunk.units]
            self.assertEqual(set(ids), {f"post_{number}" for number in range(100)})
            self.assertEqual(len(ids), len(set(ids)))

    def test_1000_posts_approximately_900kb_have_no_loss(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            for number in range(1000):
                self._post(base / f"{number}.md", f"post_{number}", f"channel_{number}", ("данные " * 125) + str(number))
            self.assertGreater(sum(path.stat().st_size for path in base.glob("*.md")), 800_000)
            chunks, _, _ = _chunk_posts(sorted(base.glob("*.md")), 6000)
            ids = [unit.original_post_id for chunk in chunks if chunk.kind == "ordinary" for unit in chunk.units]
            self.assertEqual(set(ids), {f"post_{number}" for number in range(1000)})
            self.assertEqual(len(ids), 1000)

    def test_oversized_post_is_explicit_and_lossless(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "long.md"; original = "абв " * 5000
            self._post(path, "long", "channel", original)
            chunks, _, _ = _chunk_posts([path], 1000)
            self.assertTrue(all(chunk.kind == "oversized_part" for chunk in chunks))
            units = [chunk.units[0] for chunk in chunks]
            self.assertEqual("".join(unit.text for unit in units), original)
            self.assertTrue(all(unit.original_post_id == "long" for unit in units))
            self.assertEqual([unit.part_number for unit in units], list(range(1, len(units) + 1)))

    def test_duplicates_are_analyzed_once_with_source_count(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            for number in range(5): self._post(base / f"d{number}.md", f"d{number}", f"ch{number}", "одинаковый текст")
            self._post(base / "u1.md", "u1", "one", "уникальный один")
            self._post(base / "u2.md", "u2", "two", "уникальный два")
            chunks, groups, _ = _chunk_posts(sorted(base.glob("*.md")), 6000)
            self.assertEqual(sum(len(chunk.units) for chunk in chunks), 3)
            duplicate = next(group for group in groups if group.source_count == 5)
            self.assertEqual(len(duplicate.source_post_ids), 5)
            self.assertEqual(len(duplicate.source_channels), 5)

    def test_manifest_changes_with_input(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory); first = base / "one.md"
            self._post(first, "one", "ch", "первый")
            chunks, _, posts = _chunk_posts([first], 6000)
            first_id, _ = _manifest(date(2026, 8, 14), posts, chunks)
            self._post(first, "one", "ch", "изменённый")
            chunks, _, posts = _chunk_posts([first], 6000)
            second_id, _ = _manifest(date(2026, 8, 14), posts, chunks)
            self.assertNotEqual(first_id, second_id)

    def test_ctrl_c_writes_checkpoint_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); posts = root / "posts" / "2026" / "08" / "14"; posts.mkdir(parents=True)
            self._post(posts / "one.md", "one", "ch", "текст")
            with patch("src.daily.POSTS_DIR", root / "posts"), patch("src.daily.STATE_DIR", root / "state"), patch("src.daily.ANALYSIS_DIR", root / "analysis"), patch("src.daily.DIGESTS_DIR", root / "digests"), patch("src.daily.analyze_text", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt): build_daily_digest(date(2026, 8, 14), self.settings)
            files = list((root / "state").rglob("*.checkpoint.json"))
            self.assertEqual(len(files), 1)
            self.assertEqual(json.loads(files[0].read_text(encoding="utf-8"))["total"], 1)

    @patch("src.daily.call_model")
    def test_daily_uses_local_analysis_then_synthesis(self, model):
        model.return_value = json.dumps(SYNTHESIS, ensure_ascii=False)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); posts = root / "posts" / "2026" / "08" / "14"; posts.mkdir(parents=True)
            self._post(posts / "one.md", "one", "ch", "текст")
            with patch("src.daily.POSTS_DIR", root / "posts"), patch("src.daily.STATE_DIR", root / "state"), patch("src.daily.ANALYSIS_DIR", root / "analysis"), patch("src.daily.DIGESTS_DIR", root / "digests"), patch("src.daily.analyze_text", return_value=(AnalysisResult.model_validate(VALID), json.dumps(VALID))):
                digest = build_daily_digest(date(2026, 8, 14), self.settings)
            self.assertTrue(digest.exists())
            self.assertTrue(any(call.args[0].startswith("DATE:") for call in model.call_args_list))
            synthesis = list((root / "analysis").rglob("daily_synthesis.json"))[0]
            result = DailySynthesisResult.model_validate_json(synthesis.read_text(encoding="utf-8"))
            self.assertEqual(result.date, "2026-08-14")
            self.assertEqual(result.duplicate_groups[0].source_count, 1)

    @patch("src.daily.call_model", return_value=json.dumps(SYNTHESIS, ensure_ascii=False))
    def test_resume_skips_completed_chunk_analysis(self, _):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); posts = root / "posts" / "2026" / "08" / "14"; posts.mkdir(parents=True)
            self._post(posts / "one.md", "one", "ch", "текст")
            with patch("src.daily.POSTS_DIR", root / "posts"), patch("src.daily.STATE_DIR", root / "state"), patch("src.daily.ANALYSIS_DIR", root / "analysis"), patch("src.daily.DIGESTS_DIR", root / "digests"), patch("src.daily.analyze_text", return_value=(AnalysisResult.model_validate(VALID), json.dumps(VALID))) as analyze:
                build_daily_digest(date(2026, 8, 14), self.settings)
                build_daily_digest(date(2026, 8, 14), self.settings)
            self.assertEqual(analyze.call_count, 1)


class AtomicAndCollectorTests(unittest.TestCase):
    def test_atomic_json_replaces_complete_file(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"; target.write_text('{"old": true}', encoding="utf-8")
            atomic_write_json(target, {"new": "значение"})
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"new": "значение"})
            self.assertFalse(list(Path(directory).glob(".*.tmp")))

    def test_atomic_failure_keeps_previous_file(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"; target.write_text("old", encoding="utf-8")
            with patch("src.io_utils.os.replace", side_effect=OSError("disk")):
                with self.assertRaises(OSError): atomic_write_text(target, "new")
            self.assertEqual(target.read_text(encoding="utf-8"), "old")


class WebCollectorUnitTests(unittest.TestCase):
    """Unit tests for web-based collector without network access."""

    def setUp(self):
        self.settings = load_settings()

    def test_clean_html_preserves_newlines_and_emoji(self):
        from src.collector import _clean_html
        html = "Hello<br>World 😀<br>Test"
        result = _clean_html(html)
        self.assertIn("Hello", result)
        self.assertIn("World 😀", result)
        self.assertIn("\n", result)

    def test_clean_html_removes_tags(self):
        from src.collector import _clean_html
        html = "<b>Bold</b> <i>Italic</i> <a href='link'>Text</a>"
        result = _clean_html(html)
        self.assertEqual(result, "Bold Italic Text")

    def test_extract_posts_empty_html(self):
        from src.collector import _extract_posts_from_html
        posts = _extract_posts_from_html("", "test_channel")
        self.assertEqual(posts, [])

    def test_extract_posts_no_messages(self):
        from src.collector import _extract_posts_from_html
        html = "<html><body><div>No messages here</div></body></html>"
        posts = _extract_posts_from_html(html, "test_channel")
        self.assertEqual(posts, [])

    def test_has_next_page_false(self):
        from src.collector import _has_next_page
        self.assertFalse(_has_next_page("<html></html>"))
        self.assertFalse(_has_next_page(""))

    def test_get_next_offset_none(self):
        from src.collector import _get_next_offset
        self.assertIsNone(_get_next_offset("<html></html>"))
        self.assertIsNone(_get_next_offset(""))

    def test_safe_channel(self):
        from src.collector import _safe_channel
        self.assertEqual(_safe_channel("test_channel"), "test_channel")
        self.assertEqual(_safe_channel("test@channel!"), "test_channel_")
        self.assertEqual(_safe_channel("канал_123"), "канал_123")

    @patch("src.collector._fetch_url")
    def test_collect_dry_run_does_not_save(self, mock_fetch):
        from src.collector import collect
        # Mock HTML response with a message
        mock_html = '''
        <html>
        <div class="tgme_widget_message" data-post="test/1">
            <time datetime="2024-01-15T10:00:00Z"></time>
            <div class="tgme_widget_message_text">Test message</div>
        </div>
        </html>
        '''
        mock_fetch.return_value = (200, mock_html)

        with tempfile.TemporaryDirectory() as tmpdir:
            channels_file = Path(tmpdir) / "channels.txt"
            channels_file.write_text("test\n")
            with patch("src.collector.CONFIG_DIR", Path(tmpdir)), \
                 patch("src.collector.read_channels", return_value=["test"]), \
                 patch("src.collector.STATE_DIR", Path(tmpdir) / "state"):
                saved = collect(self.settings, channel_filter="test", dry_run=True)
                self.assertEqual(saved, 1)
                # Verify no files were created in the global data directories
                from src.paths import RAW_DIR, POSTS_DIR
                self.assertEqual(list(RAW_DIR.rglob("*")), [])
                self.assertEqual(list(POSTS_DIR.rglob("*")), [])

    @patch("src.collector._fetch_url")
    def test_collect_handles_404(self, mock_fetch):
        from src.collector import collect
        mock_fetch.return_value = (404, "")

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("src.collector.read_channels", return_value=["nonexistent"]), \
                 patch("src.collector.STATE_DIR", Path(tmpdir) / "state"):
                saved = collect(self.settings, channel_filter="nonexistent")
                self.assertEqual(saved, 0)

    @patch("src.collector._fetch_url")
    def test_collect_handles_network_error(self, mock_fetch):
        from src.collector import collect
        mock_fetch.return_value = (0, "")

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("src.collector.read_channels", return_value=["error_channel"]), \
                 patch("src.collector.STATE_DIR", Path(tmpdir) / "state"):
                saved = collect(self.settings, channel_filter="error_channel")
                self.assertEqual(saved, 0)


if __name__ == "__main__":
    unittest.main()
