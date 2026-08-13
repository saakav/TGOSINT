import json
from pathlib import Path

from pydantic import ValidationError

from .json_tools import JsonExtractionError, extract_json
from .logging_utils import get_logger
from .ollama_client import OllamaError, call_model
from .post_utils import read_post, safe_post_id
from .prompts import SYSTEM_RULES, analysis_prompt, correction_prompt
from .schemas import AnalysisResult
from .settings import Settings

LOGGER = get_logger("telegram_osint.analyzer", "analysis.log")


class AnalysisFailed(RuntimeError):
    def __init__(self, message: str, raw_response: str = "") -> None:
        super().__init__(message)
        self.raw_response = raw_response


class InputTooLongError(AnalysisFailed):
    pass


def analyze_text(text: str, settings: Settings) -> tuple[AnalysisResult, str]:
    if not text.strip():
        raise AnalysisFailed("В посте нет текста")
    if len(text) > settings.analysis.max_post_chars:
        raise InputTooLongError(f"Пост длиннее лимита {settings.analysis.max_post_chars} символов; он не был усечён и не анализировался")
    try:
        raw = call_model(analysis_prompt(text), settings.ollama, system=SYSTEM_RULES)
        return AnalysisResult.model_validate(extract_json(raw)), raw
    except OllamaError as error:
        raise AnalysisFailed(f"Ошибка Ollama: {error}") from error
    except (JsonExtractionError, ValidationError) as initial_error:
        LOGGER.warning("Первый ответ не прошёл JSON/schema validation: %s", initial_error)
        if settings.ollama.validation_retries == 0:
            raise AnalysisFailed(f"Некорректный ответ модели: {initial_error}", raw) from initial_error
        # First request was successful, so one correction request makes no more than four
        # HTTP attempts in total (3 transport attempts + 1 correction attempt).
        try:
            corrected = call_model(correction_prompt(raw), settings.ollama, system=SYSTEM_RULES, transport_retries=0)
            return AnalysisResult.model_validate(extract_json(corrected)), corrected
        except OllamaError as error:
            raise AnalysisFailed(f"Ошибка Ollama при исправлении формата: {error}", raw) from error
        except (JsonExtractionError, ValidationError) as correction_error:
            raise AnalysisFailed(f"Некорректный ответ модели после исправления: {correction_error}", corrected) from correction_error


def analyze_file(input_path: Path, settings: Settings) -> tuple[Path, Path | None, AnalysisResult]:
    post = read_post(input_path)
    post_id = safe_post_id(input_path, post.metadata)
    output_dir = Path(__file__).resolve().parents[1] / "data" / "analysis"
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_path = output_dir / f"{post_id}.raw.txt"
    try:
        result, raw = analyze_text(post.text, settings)
    except AnalysisFailed as error:
        if settings.analysis.save_raw and error.raw_response:
            from .io_utils import atomic_write_text
            atomic_write_text(raw_path, error.raw_response)
        raise
    output_path = output_dir / f"{post_id}.json"
    from .io_utils import atomic_write_json, atomic_write_text
    atomic_write_json(output_path, result.model_dump(mode="json", by_alias=True))
    saved_raw = None
    if settings.analysis.save_raw:
        atomic_write_text(raw_path, raw)
        saved_raw = raw_path
    return output_path, saved_raw, result
