import asyncio
import os
import re
from datetime import timezone
from pathlib import Path

from telethon import TelegramClient

from .channels import read_channels
from .logging_utils import get_logger
from .io_utils import atomic_write_text
from .paths import CONFIG_DIR, POSTS_DIR, RAW_DIR, STATE_DIR
from .post_utils import normalise_text
from .settings import Settings

LOGGER = get_logger("telegram_osint.collector", "collector.log")


def _load_local_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        key, separator, value = line.strip().partition("=")
        if separator and key and not key.startswith("#"):
            os.environ.setdefault(key, value.strip().strip('"').strip("'"))


def _safe_channel(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value)


async def collect(settings: Settings, *, limit: int | None = None) -> int:
    _load_local_env(Path(__file__).resolve().parents[1] / ".env")
    api_id = os.getenv("TELEGRAM_API_ID")
    api_hash = os.getenv("TELEGRAM_API_HASH")
    if not api_id or not api_hash:
        raise RuntimeError("Не заданы TELEGRAM_API_ID и TELEGRAM_API_HASH. Скопируйте .env.example в .env.")
    session_name = os.getenv("TELEGRAM_SESSION", "telegram")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(STATE_DIR / session_name), int(api_id), api_hash, timeout=settings.telegram.request_timeout)
    saved = 0
    await client.start()
    try:
        for username in read_channels(CONFIG_DIR / "channels.txt"):
            try:
                entity = await client.get_entity(username)
                async for message in client.iter_messages(entity, limit=limit):
                    if not message.message:
                        continue
                    date = message.date.astimezone(timezone.utc)
                    folder = date.strftime("%Y/%m/%d")
                    filename = f"{_safe_channel(username)}_{message.id}"
                    raw_path = RAW_DIR / folder / f"{filename}.txt"
                    post_path = POSTS_DIR / folder / f"{filename}.md"
                    raw_path.parent.mkdir(parents=True, exist_ok=True)
                    post_path.parent.mkdir(parents=True, exist_ok=True)
                    # Raw data is immutable: a previously captured source is never overwritten.
                    if not raw_path.exists():
                        atomic_write_text(raw_path, message.message)
                    if not post_path.exists():
                        source = f"https://t.me/{username}/{message.id}"
                        content = (
                            "---\n"
                            "type: telegram_post\n"
                            f"channel: {username}\nmessage_id: {message.id}\n"
                            f"date: {date.isoformat()}\nsource: {source}\n"
                            f"post_id: {filename}\n---\n\n{normalise_text(message.message)}\n"
                        )
                        atomic_write_text(post_path, content)
                        saved += 1
            except Exception as error:  # Continue with remaining channels.
                LOGGER.exception("Channel %s failed: %s", username, error)
    finally:
        await client.disconnect()
    LOGGER.info("Collector saved %s posts", saved)
    return saved


def run(settings: Settings, limit: int | None = None) -> int:
    return asyncio.run(collect(settings, limit=limit))
