from pathlib import Path


def read_channels(path: Path) -> list[str]:
    """Read unique Telegram usernames, accepting @name and t.me/name."""
    channels: list[str] = []
    seen: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        value = line.split("#", 1)[0].strip()
        if not value:
            continue
        value = value.removeprefix("https://").removeprefix("http://")
        if value.lower().startswith("t.me/"):
            value = value[5:]
        value = value.strip("/@ ").split("/", 1)[0]
        key = value.casefold()
        if value and key not in seen:
            channels.append(value)
            seen.add(key)
    return channels
