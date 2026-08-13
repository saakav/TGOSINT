"""Checkpointed, source-aware daily OSINT analysis and local synthesis."""
import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import date as date_type
from pathlib import Path

from pydantic import ValidationError

from .analyzer import AnalysisFailed, analyze_text
from .io_utils import atomic_write_json, atomic_write_text
from .json_tools import JsonExtractionError, extract_json
from .logging_utils import get_logger
from .ollama_client import OllamaError, call_model
from .paths import ANALYSIS_DIR, DIGESTS_DIR, POSTS_DIR, STATE_DIR
from .post_utils import normalise_text, read_post, safe_post_id
from .prompts import SYNTHESIS_RULES, SYNTHESIS_SCHEMA_JSON, correction_prompt, synthesis_prompt
from .schemas import DailySynthesisResult, DuplicateGroup
from .settings import Settings

PIPELINE_VERSION = "2"
LOGGER = get_logger("telegram_osint.daily", "daily.log")


@dataclass(frozen=True)
class PostUnit:
    post_id: str
    original_post_id: str
    channel: str
    text: str
    duplicate_group: str
    source_count: int
    source_post_ids: list[str]
    source_channels: list[str]
    source_urls: list[str]
    part_number: int = 1
    total_parts: int = 1


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    kind: str  # ordinary or oversized_part
    units: list[PostUnit]


class DailySynthesisFailed(RuntimeError):
    pass


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _post_units(paths: list[Path]) -> tuple[list[PostUnit], list[DuplicateGroup], list[dict]]:
    grouped: dict[str, list[tuple[Path, str, str, str, str]]] = {}
    manifest_posts: list[dict] = []
    for path in paths:
        post = read_post(path)
        post_id = safe_post_id(path, post.metadata)
        channel = post.metadata.get("channel", "unknown")
        source_url = post.metadata.get("source", "")
        text_hash = hashlib.sha256(normalise_text(post.text).casefold().encode("utf-8")).hexdigest()
        grouped.setdefault(text_hash, []).append((path, post_id, channel, source_url, post.text))
        manifest_posts.append({"post_id": post_id, "channel": channel, "text_hash": text_hash})
    units: list[PostUnit] = []
    duplicates: list[DuplicateGroup] = []
    for text_hash, sources in grouped.items():
        _, original_post_id, channel, _, text = sources[0]
        source_post_ids = [source[1] for source in sources]
        source_channels = list(dict.fromkeys(source[2] for source in sources))
        source_urls = [source[3] for source in sources if source[3]]
        duplicate_group = text_hash[:20]
        duplicates.append(DuplicateGroup(
            duplicate_group=duplicate_group,
            source_count=len(sources),
            source_post_ids=source_post_ids,
            source_channels=source_channels,
            source_urls=source_urls,
        ))
        units.append(PostUnit(
            post_id=original_post_id,
            original_post_id=original_post_id,
            channel=channel,
            text=text,
            duplicate_group=duplicate_group,
            source_count=len(sources),
            source_post_ids=source_post_ids,
            source_channels=source_channels,
            source_urls=source_urls,
        ))
    return units, duplicates, sorted(manifest_posts, key=lambda item: item["post_id"])


def _unit_record(unit: PostUnit) -> dict:
    return asdict(unit)


def _split_long_text(text: str, limit: int) -> list[str]:
    """Explicit oversized-post strategy: preserve every character and prefer boundaries."""
    pieces: list[str] = []
    remainder = text
    while len(remainder) > limit:
        boundary = max(remainder.rfind("\n", 0, limit), remainder.rfind(" ", 0, limit))
        if boundary <= 0:
            boundary = limit
        else:
            boundary += 1
        pieces.append(remainder[:boundary])
        remainder = remainder[boundary:]
    pieces.append(remainder)
    return pieces


def _make_chunk(kind: str, units: list[PostUnit]) -> Chunk:
    seed = {"pipeline_version": PIPELINE_VERSION, "kind": kind, "units": [_unit_record(unit) for unit in units]}
    return Chunk(hashlib.sha256(_canonical_bytes(seed)).hexdigest()[:20], kind, units)


def _chunk_posts(paths: list[Path], chunk_chars: int) -> tuple[list[Chunk], list[DuplicateGroup], list[dict]]:
    """Group whole posts. Only explicit oversized_post parts may span chunks."""
    units, duplicates, manifest_posts = _post_units(paths)
    chunks: list[Chunk] = []
    ordinary: list[PostUnit] = []
    ordinary_size = 0
    for unit in units:
        serialized_size = len(_canonical_bytes(_unit_record(unit)))
        if serialized_size > chunk_chars:
            if ordinary:
                chunks.append(_make_chunk("ordinary", ordinary))
                ordinary, ordinary_size = [], 0
            # Metadata consumes space; parts retain an explicit original ID and order.
            part_limit = max(1, chunk_chars - 900)
            parts = _split_long_text(unit.text, part_limit)
            for number, part in enumerate(parts, start=1):
                part_unit = PostUnit(**(asdict(unit) | {"post_id": f"{unit.original_post_id}__part_{number}", "text": part, "part_number": number, "total_parts": len(parts)}))
                chunks.append(_make_chunk("oversized_part", [part_unit]))
            continue
        if ordinary and ordinary_size + serialized_size > chunk_chars:
            chunks.append(_make_chunk("ordinary", ordinary))
            ordinary, ordinary_size = [], 0
        ordinary.append(unit)
        ordinary_size += serialized_size
    if ordinary:
        chunks.append(_make_chunk("ordinary", ordinary))
    return chunks, duplicates, manifest_posts


def _paths(day: date_type, manifest_id: str) -> tuple[Path, Path, Path, Path]:
    date_text = day.isoformat()
    return (
        POSTS_DIR / day.strftime("%Y/%m/%d"),
        STATE_DIR / "daily" / date_text / f"{manifest_id}.manifest.json",
        STATE_DIR / "daily" / date_text / f"{manifest_id}.checkpoint.json",
        ANALYSIS_DIR / "daily" / date_text / manifest_id,
    )


def _manifest(day: date_type, posts: list[dict], chunks: list[Chunk]) -> tuple[str, dict]:
    payload = {
        "pipeline_version": PIPELINE_VERSION,
        "date": day.isoformat(),
        "post_count": len(posts),
        "post_ids": [post["post_id"] for post in posts],
        "posts": posts,
        "chunks": [
            {"chunk_id": chunk.chunk_id, "kind": chunk.kind, "post_ids": [unit.post_id for unit in chunk.units], "hash": hashlib.sha256(_canonical_bytes([_unit_record(unit) for unit in chunk.units])).hexdigest()}
            for chunk in chunks
        ],
    }
    payload["input_hash"] = hashlib.sha256(_canonical_bytes(payload)).hexdigest()
    return payload["input_hash"][:20], payload


def _chunk_prompt(chunk: Chunk) -> str:
    return json.dumps({"chunk_id": chunk.chunk_id, "kind": chunk.kind, "posts": [_unit_record(unit) for unit in chunk.units]}, ensure_ascii=False)


def _synthesize(date_text: str, records: list[dict], settings: Settings) -> DailySynthesisResult:
    prompt = synthesis_prompt(date_text, records)
    try:
        raw = call_model(prompt, settings.ollama, system=SYNTHESIS_RULES)
        return DailySynthesisResult.model_validate(extract_json(raw))
    except OllamaError as error:
        raise DailySynthesisFailed(f"Ошибка Ollama при synthesis: {error}") from error
    except (JsonExtractionError, ValidationError) as initial_error:
        if settings.ollama.validation_retries == 0:
            raise DailySynthesisFailed(f"Некорректный synthesis JSON: {initial_error}") from initial_error
        try:
            raw = call_model(correction_prompt(raw, SYNTHESIS_SCHEMA_JSON), settings.ollama, system=SYNTHESIS_RULES, transport_retries=0)
            return DailySynthesisResult.model_validate(extract_json(raw))
        except (OllamaError, JsonExtractionError, ValidationError) as correction_error:
            raise DailySynthesisFailed(f"Некорректный synthesis после исправления: {correction_error}") from correction_error


def _batches(records: list[dict], char_limit: int) -> list[list[dict]]:
    batches: list[list[dict]] = []
    current: list[dict] = []
    current_size = 2
    for record in records:
        size = len(_canonical_bytes(record))
        if current and current_size + size > char_limit:
            batches.append(current)
            current, current_size = [], 2
        current.append(record)
        current_size += size
    if current:
        batches.append(current)
    return batches


def _hierarchical_synthesis(date_text: str, records: list[dict], settings: Settings, output_dir: Path) -> DailySynthesisResult:
    if not records:
        return DailySynthesisResult(date=date_text, entities={"persons": [], "organizations": [], "locations": []})
    level = 0
    current = records
    while True:
        results: list[dict] = []
        for batch_number, batch in enumerate(_batches(current, settings.analysis.synthesis_chars), start=1):
            synthesized = _synthesize(date_text, batch, settings)
            value = synthesized.model_dump(mode="json")
            atomic_write_json(output_dir / "synthesis" / f"level-{level}-{batch_number}.json", value)
            results.append(value)
        if len(results) == 1:
            return DailySynthesisResult.model_validate(results[0])
        current = results
        level += 1


def _render_digest(result: DailySynthesisResult) -> str:
    lines = [f"# Суточная сводка — {result.date}", "", "_Локальный synthesis по структурированным анализам; внешняя верификация не выполнялась._", "", "## Ключевые события"]
    lines += [f"- [{item.status.value}; источников: {item.source_count}] {item.text} ({', '.join(item.source_post_ids)})" for item in result.key_events] or ["- Не выделены."]
    lines += ["", "## Claims и inference"]
    lines += [f"- [{item.source_position.value}; {item.confidence.value}; источников: {item.source_count}] {item.text} ({', '.join(item.source_post_ids)})" for item in result.claims] or ["- Не выделены."]
    lines += ["", "## Противоречия"]
    lines += [f"- [{item.type.value}] {item.text}" for item in result.contradictions] or ["- Не выделены."]
    lines += ["", "## Темы", *([f"- {theme}" for theme in result.themes] or ["- Не выделены."])]
    lines += ["", "## Требует проверки", *([f"- {item}" for item in result.needs_verification] or ["- Не выделено."])]
    lines += ["", "## Дубликаты"]
    lines += [f"- {group.duplicate_group}: {group.source_count} источников ({', '.join(group.source_post_ids)})" for group in result.duplicate_groups] or ["- Не выделены."]
    for kind, title in (("persons", "Персоны"), ("organizations", "Организации"), ("locations", "География")):
        lines += ["", f"## {title}"] + ([f"- {entity.name}" for entity in getattr(result.entities, kind)] or ["- Не выделено."])
    return "\n".join(lines) + "\n"


def build_daily_digest(day: date_type, settings: Settings) -> Path:
    posts_dir = POSTS_DIR / day.strftime("%Y/%m/%d")
    paths = sorted(posts_dir.glob("*.md")) if posts_dir.exists() else []
    chunks, duplicates, manifest_posts = _chunk_posts(paths, settings.analysis.chunk_chars)
    manifest_id, manifest = _manifest(day, manifest_posts, chunks)
    _, manifest_path, checkpoint_path, output_dir = _paths(day, manifest_id)
    if not manifest_path.exists():
        atomic_write_json(manifest_path, manifest)
    checkpoint = {"pipeline_version": PIPELINE_VERSION, "manifest_id": manifest_id, "date": day.isoformat(), "completed": [], "failed": [], "total": len(chunks), "synthesis_completed": False}
    if checkpoint_path.exists():
        loaded = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        if loaded.get("manifest_id") == manifest_id:
            checkpoint.update(loaded)
    completed = set(checkpoint["completed"])
    failed = set(checkpoint["failed"])
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        for chunk in chunks:
            if chunk.chunk_id in completed:
                continue
            try:
                result, raw = analyze_text(_chunk_prompt(chunk), settings)
                artifact = {"pipeline_version": PIPELINE_VERSION, "manifest_id": manifest_id, "chunk_id": chunk.chunk_id, "kind": chunk.kind, "units": [_unit_record(unit) for unit in chunk.units], "analysis": result.model_dump(mode="json", by_alias=True)}
                atomic_write_json(output_dir / f"{chunk.chunk_id}.json", artifact)
                if settings.analysis.save_raw:
                    atomic_write_text(output_dir / f"{chunk.chunk_id}.raw.txt", raw)
                completed.add(chunk.chunk_id)
                failed.discard(chunk.chunk_id)
            except AnalysisFailed as error:
                LOGGER.warning("Daily chunk %s failed: %s", chunk.chunk_id, error)
                failed.add(chunk.chunk_id)
                if error.raw_response and settings.analysis.save_raw:
                    atomic_write_text(output_dir / f"{chunk.chunk_id}.raw.txt", error.raw_response)
            checkpoint.update({"completed": sorted(completed), "failed": sorted(failed), "total": len(chunks)})
            atomic_write_json(checkpoint_path, checkpoint)
    except KeyboardInterrupt:
        checkpoint.update({"completed": sorted(completed), "failed": sorted(failed)})
        atomic_write_json(checkpoint_path, checkpoint)
        raise
    records = [json.loads((output_dir / f"{chunk.chunk_id}.json").read_text(encoding="utf-8")) for chunk in chunks if chunk.chunk_id in completed and (output_dir / f"{chunk.chunk_id}.json").exists()]
    if failed:
        raise DailySynthesisFailed(f"Не все chunks обработаны: {len(failed)} failed; synthesis не запущен")
    final = _hierarchical_synthesis(day.isoformat(), records, settings, output_dir)
    # Duplicate metadata is input evidence, not a model invention. Retain all groups if omitted.
    present = {group.duplicate_group for group in final.duplicate_groups}
    final = final.model_copy(update={"duplicate_groups": [*final.duplicate_groups, *(group for group in duplicates if group.duplicate_group not in present)]})
    atomic_write_json(output_dir / "daily_synthesis.json", final.model_dump(mode="json"))
    checkpoint["synthesis_completed"] = True
    atomic_write_json(checkpoint_path, checkpoint)
    digest = DIGESTS_DIR / f"{day.isoformat()}-{manifest_id}.md"
    atomic_write_text(digest, _render_digest(final))
    return digest
