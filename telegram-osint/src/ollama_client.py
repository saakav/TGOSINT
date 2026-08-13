import json
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .logging_utils import get_logger
from .settings import OllamaSettings

LOGGER = get_logger("telegram_osint.ollama", "analysis.log")


class OllamaError(RuntimeError):
    pass


def call_model(prompt: str, settings: OllamaSettings, *, system: str | None = None, transport_retries: int | None = None) -> str:
    """Call only the local Ollama HTTP API and return its completion text."""
    payload: dict[str, object] = {
        "model": settings.model,
        "prompt": prompt,
        "stream": False,
        "format": "json",
        "options": {"temperature": settings.temperature},
    }
    if system:
        payload["system"] = system
    endpoint = f"{str(settings.base_url).rstrip('/')}/api/generate"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last_error: Exception | None = None
    retries = settings.transport_retries if transport_retries is None else transport_retries
    for attempt in range(retries + 1):
        try:
            request = Request(endpoint, data=body, headers={"Content-Type": "application/json"}, method="POST")
            with urlopen(request, timeout=settings.timeout) as response:
                if response.status != 200:
                    raise OllamaError(f"Ollama HTTP status {response.status}")
                decoded = json.loads(response.read().decode("utf-8"))
            answer = decoded.get("response")
            if not isinstance(answer, str):
                raise OllamaError("Ollama не вернул строковое поле response")
            return answer.strip()
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OllamaError) as error:
            last_error = error
            LOGGER.warning("Ollama request failed (attempt %s/%s): %s", attempt + 1, retries + 1, error)
            if attempt < retries:
                time.sleep(min(2**attempt, 2))
    if isinstance(last_error, URLError):
        raise OllamaError("Не удалось подключиться к Ollama на localhost:11434. Проверьте, что Ollama запущен.") from last_error
    raise OllamaError(f"Ollama request failed: {last_error}") from last_error
