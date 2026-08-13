import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PostContent:
    metadata: dict[str, str]
    text: str


def read_post(path: Path) -> PostContent:
    raw = path.read_bytes().decode("utf-8-sig")
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    metadata: dict[str, str] = {}
    text = raw
    if raw.startswith("---\n"):
        marker = raw.find("\n---\n", 4)
        if marker != -1:
            for line in raw[4:marker].splitlines():
                key, separator, value = line.partition(":")
                if separator and key.strip():
                    metadata[key.strip()] = value.strip()
            text = raw[marker + 5 :]
            # A conventional blank separator after YAML is not post content.
            if text.startswith("\n"):
                text = text[1:]
    return PostContent(metadata=metadata, text=text)


def normalise_text(text: str) -> str:
    # Keep Markdown, quoted text, links, emoji and code-block layout intact.
    return text.replace("\r\n", "\n").replace("\r", "\n")


def safe_post_id(path: Path, metadata: dict[str, str]) -> str:
    candidate = metadata.get("post_id") or path.stem
    return re.sub(r"[^A-Za-zА-Яа-яЁё0-9_.-]+", "_", candidate).strip("._") or "post"
