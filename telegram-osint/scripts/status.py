#!/usr/bin/env python3
import json
import sys
from pathlib import Path
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.channels import read_channels
from src.paths import ANALYSIS_DIR, CONFIG_DIR, DIGESTS_DIR, POSTS_DIR, STATE_DIR
from src.settings import load_settings


def main() -> int:
    settings = load_settings()
    try:
        with urlopen(f"{str(settings.ollama.base_url).rstrip('/')}/api/tags", timeout=5) as response:
            models = json.loads(response.read().decode("utf-8")).get("models", [])
        available = {item.get("name") for item in models}
        ollama = "OK" if settings.ollama.model in available else "FAIL (модель не найдена)"
    except Exception:
        ollama = "FAIL"
    failures = 0
    for checkpoint in (STATE_DIR / "daily").rglob("*.checkpoint.json") if (STATE_DIR / "daily").exists() else []:
        try:
            failures += len(json.loads(checkpoint.read_text(encoding="utf-8")).get("failed", []))
        except (OSError, json.JSONDecodeError):
            failures += 1
    analyses = [path for path in ANALYSIS_DIR.glob("*.json") if path.is_file()]
    print(f"Ollama: {ollama}")
    print(f"Model: {settings.ollama.model}")
    print(f"Channels: {len(read_channels(CONFIG_DIR / 'channels.txt'))}")
    print(f"Posts: {sum(1 for _ in POSTS_DIR.rglob('*.md'))}")
    print(f"Analyses: {len(analyses)}")
    print(f"Digests: {sum(1 for _ in DIGESTS_DIR.glob('*.md'))}")
    print(f"Failed jobs: {failures}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
