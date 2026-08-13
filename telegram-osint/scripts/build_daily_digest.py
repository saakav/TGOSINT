#!/usr/bin/env python3
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.daily import DailySynthesisFailed, build_daily_digest
from src.settings import load_settings


def main() -> int:
    if len(sys.argv) != 2:
        print("Использование: python3 scripts/build_daily_digest.py YYYY-MM-DD", file=sys.stderr)
        return 1
    try:
        day = date.fromisoformat(sys.argv[1])
        output = build_daily_digest(day, load_settings())
    except KeyboardInterrupt:
        print("Остановлено. Checkpoint сохранён.", file=sys.stderr)
        return 130
    except (ValueError, DailySynthesisFailed) as error:
        print(f"Ошибка даты или настроек: {error}", file=sys.stderr)
        return 1
    print(f"Сводка: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
