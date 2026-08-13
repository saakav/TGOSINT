# Telegram OSINT (local)

Локальный pipeline: Telegram → неизменяемый raw → нормализованный Markdown → строгий JSON-анализ через Ollama → суточная сводка.

`data/` — единственный источник истины. Checkpoint и manifest находятся только в `data/state/`; корневой `state/` не используется. Obsidian vault пока не дублирует данные: позднее экспорт должен ссылаться на эти файлы, а не создавать второй набор записей.

## Подготовка

```sh
.venv/bin/python3 scripts/status.py
cp .env.example .env
# заполните только TELEGRAM_API_ID и TELEGRAM_API_HASH локально
```

Модель и параметры меняются в `config/settings.json`. Система использует только `http://localhost:11434/api/generate`; облачных API нет.

## Команды

```sh
.venv/bin/python3 scripts/analyze_post.py /tmp/test_post.md
.venv/bin/python3 scripts/collect.py --limit 10
.venv/bin/python3 scripts/build_daily_digest.py 2026-08-14
.venv/bin/python3 scripts/status.py
.venv/bin/python3 -m unittest discover -s tests -v
```

Сбор не запускается автоматически. Raw-посты сохраняются в `data/raw/YYYY/MM/DD/` без перезаписи, нормализованные посты — в `data/posts/YYYY/MM/DD/`.

Суточная задача группирует целые посты в chunks. Сверхдлинный пост становится явно маркированными частями с `original_post_id`, `part_number` и `total_parts`; символы не теряются. Каждый запуск получает manifest hash: результаты другого набора входных данных не смешиваются. Chunk-анализы и local Ollama synthesis хранятся в `data/analysis/daily/YYYY-MM-DD/<manifest-id>/`, checkpoint — в `data/state/daily/YYYY-MM-DD/<manifest-id>.checkpoint.json`.

Каноническая схема различает `fact_in_corpus`, `reported`, `claim`, `opinion` и `inference`. `inference` — только осторожный вывод из данного текста, а не внешний факт.

## Entity graph

Каждая entity содержит `name`, `entity_type`, `mention_status` (`explicit`, `normalized`, `inferred`, `unknown`) и `confidence`. Старые JSON с одним `name` остаются читаемыми. `entity_relations` содержит `from`, `to`, `relation`, `source` и `confidence`; оба конца связи обязаны совпадать с именами entities текущего результата. Inferred entity или relation остаётся элементом графа и не меняет статусы событий или claims.
