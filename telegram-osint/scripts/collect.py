#!/usr/bin/env python3
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.collector import run
from src.settings import load_settings


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Collect Telegram posts via web interface; never runs automatically."
    )
    parser.add_argument("--limit", type=int, help="Maximum messages per channel (for testing)")
    parser.add_argument("--channel", type=str, help="Single channel to collect (for testing)")
    parser.add_argument("--dry-run", action="store_true", help="Log what would be collected without saving")
    args = parser.parse_args()
    try:
        print(f"Сохранено новых постов: {run(load_settings(), args.limit, args.channel, args.dry_run)}")
        return 0
    except Exception as error:
        print(f"Сбор не выполнен: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
