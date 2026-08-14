import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, HttpUrl

from .paths import CONFIG_DIR


class OllamaSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: HttpUrl
    model: str = Field(min_length=1)
    temperature: float = Field(default=0.1, ge=0, le=1)
    timeout: int = Field(default=180, ge=1, le=1800)
    transport_retries: int = Field(default=2, ge=0, le=2)
    validation_retries: int = Field(default=1, ge=0, le=1)


class WebCollectorSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_timeout: int = Field(default=30, ge=1, le=300)
    retries: int = Field(default=2, ge=0, le=5)
    backoff_factor: float = Field(default=1.5, ge=1.0, le=10.0)
    request_delay: float = Field(default=1.0, ge=0.0, le=60.0)
    user_agent: str = Field(default="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


class TelegramSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_posts_per_channel_test: int = Field(default=10, ge=1)


class AnalysisSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_post_chars: int = Field(default=12000, ge=1000, le=50000)
    chunk_chars: int = Field(default=6000, ge=1000, le=12000)
    synthesis_chars: int = Field(default=9000, ge=2000, le=12000)
    save_raw: bool = True


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ollama: OllamaSettings
    web_collector: WebCollectorSettings = WebCollectorSettings()
    telegram: TelegramSettings = TelegramSettings()
    analysis: AnalysisSettings = AnalysisSettings()


def load_settings(path: Path | None = None) -> Settings:
    settings_path = path or CONFIG_DIR / "settings.json"
    with settings_path.open(encoding="utf-8") as file:
        return Settings.model_validate(json.load(file))
