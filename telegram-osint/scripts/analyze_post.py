#!/usr/bin/env python3
"""Analyse one UTF-8 Telegram post with the local Ollama model."""
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from src.analyzer import AnalysisFailed, analyze_file
from src.post_utils import read_post
from src.settings import load_settings


def main() -> int:
    if len(sys.argv) != 2:
        print("Использование: python3 scripts/analyze_post.py PATH_TO_POST", file=sys.stderr)
        return 1
    path = Path(sys.argv[1]).expanduser()
    if not path.is_file():
        print(f"Файл не найден: {path}", file=sys.stderr)
        return 1
    try:
        settings = load_settings()
        post = read_post(path)
    except (OSError, UnicodeDecodeError, ValueError) as error:
        print(f"Не удалось прочитать UTF-8 файл: {error}", file=sys.stderr)
        return 1
    print(f"Модель: {settings.ollama.model}")
    print(f"Файл: {path}")
    print(f"Текст: {len(post.text)} символов")
    if len(post.text) > settings.analysis.max_post_chars:
        print(f"Текст превышает лимит {settings.analysis.max_post_chars}; он не будет молча усечён")
    print("Анализ...")
    try:
        json_path, raw_path, _ = analyze_file(path, settings)
    except AnalysisFailed as error:
        print(f"Ошибка анализа: {error}", file=sys.stderr)
        return 2
    print(f"JSON: {json_path}")
    if raw_path:
        print(f"RAW: {raw_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
