"""Web-based Telegram channel collector without Telethon/MTProto."""
import asyncio
import hashlib
import os
import re
import time
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .channels import read_channels
from .io_utils import atomic_write_text
from .logging_utils import get_logger
from .paths import CONFIG_DIR, POSTS_DIR, RAW_DIR, STATE_DIR
from .post_utils import normalise_text
from .settings import Settings

LOGGER = get_logger("telegram_osint.collector", "collector.log")

# Telegram web uses lazy loading; we fetch multiple pages to collect posts.
MESSAGES_PER_PAGE = 20
MAX_RETRIES = 3
RETRY_DELAY = 2.0

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def _safe_channel(value: str) -> str:
    """Sanitize channel name for use in filenames. Preserve Unicode letters."""
    return re.sub(r"[^A-Za-zА-Яа-яЁё0-9_.-]+", "_", value)


def _fetch_url(url: str, timeout: int = 30) -> tuple[int, str]:
    """Fetch URL with retry logic. Returns (status_code, content)."""
    last_error: Exception | None = None
    for attempt in range(MAX_RETRIES):
        try:
            req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"})
            with urlopen(req, timeout=timeout) as response:
                content = response.read().decode("utf-8")
                return response.status, content
        except HTTPError as e:
            LOGGER.warning("HTTP %s for %s (attempt %d/%d)", e.code, url, attempt + 1, MAX_RETRIES)
            if e.code >= 500 and attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_DELAY * (attempt + 1))
                last_error = e
                continue
            return e.code, ""
        except (URLError, TimeoutError, OSError) as e:
            LOGGER.warning("Network error for %s (attempt %d/%d): %s", url, attempt + 1, MAX_RETRIES, e)
            if attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_DELAY * (attempt + 1))
                last_error = e
                continue
            return 0, ""
    LOGGER.error("All retries exhausted for %s: %s", url, last_error)
    return 0, ""


def _extract_posts_from_html(html: str, channel: str) -> list[dict[str, Any]]:
    """Parse Telegram web HTML to extract message data.
    
    Telegram web structure: each message is in a <div class="tgme_widget_message">.
    We extract: id, date, text, link.
    """
    posts: list[dict[str, Any]] = []
    
    # Find all message widgets - match opening tag and find corresponding closing
    # Use a more flexible pattern that handles various nesting levels
    message_pattern = re.compile(
        r'<div[^>]*class="[^"]*tgme_widget_message[^"]*"[^>]*>',
        re.DOTALL
    )
    
    for match in message_pattern.finditer(html):
        start_pos = match.end()
        # Find the matching closing div by counting nesting level
        depth = 1
        pos = start_pos
        msg_html = ""
        while pos < len(html) and depth > 0:
            next_open = html.find('<div', pos)
            next_close = html.find('</div>', pos)
            
            if next_close == -1:
                break
            
            if next_open != -1 and next_open < next_close:
                depth += 1
                pos = next_open + 4
            else:
                depth -= 1
                if depth == 0:
                    msg_html = html[start_pos:next_close]
                pos = next_close + 6
        
        if not msg_html:
            continue
        
        # Extract message ID from data-post attribute in the opening tag
        opening_tag = match.group(0)
        id_match = re.search(r'data-post=["\']([^"\']+)["\']', opening_tag)
        if not id_match:
            # Try to find from href within content
            href_match = re.search(r'href="[^"]*/([^/]+)/(\d+)"', msg_html)
            if href_match:
                msg_id = href_match.group(2)
            else:
                continue
        else:
            post_ref = id_match.group(1)
            msg_id_match = re.search(r'/(\d+)$', post_ref)
            if msg_id_match:
                msg_id = msg_id_match.group(1)
            else:
                continue
        
        # Extract date/time
        date_match = re.search(
            r'<time[^>]*datetime=["\']([^"\']+)["\'][^>]*>',
            msg_html
        )
        if date_match:
            date_str = date_match.group(1)
            try:
                dt = datetime.fromisoformat(date_str.replace('Z', '+00:00'))
                date_utc = dt.astimezone(timezone.utc)
            except ValueError:
                continue
        else:
            continue
        
        # Extract text content - handle various structures
        text_parts: list[str] = []
        
        # Main message text
        text_match = re.search(
            r'<div[^>]*class="[^"]*tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>',
            msg_html,
            re.DOTALL
        )
        if text_match:
            text_html = text_match.group(1)
            text_parts.append(_clean_html(text_html))
        
        # Quoted/reply text
        quote_match = re.search(
            r'<div[^>]*class="[^"]*tgme_widget_message_quote_text[^"]*"[^>]*>(.*?)</div>',
            msg_html,
            re.DOTALL
        )
        if quote_match:
            quote_html = quote_match.group(1)
            quote_text = _clean_html(quote_html)
            if quote_text:
                text_parts.insert(0, f"> {quote_text}")
        
        # Forward header
        forward_match = re.search(
            r'<div[^>]*class="[^"]*tgme_widget_message_forward[^"]*"[^>]*>(.*?)</div>',
            msg_html,
            re.DOTALL
        )
        if forward_match:
            forward_html = forward_match.group(1)
            forward_text = _clean_html(forward_html)
            if forward_text:
                text_parts.insert(0, forward_text)
        
        full_text = "\n\n".join(p for p in text_parts if p)
        
        if not full_text.strip():
            continue
        
        # Build source URL
        source_url = f"https://t.me/{channel}/{msg_id}"
        
        posts.append({
            "id": int(msg_id),
            "date": date_utc,
            "channel": channel,
            "text": full_text,
            "source": source_url,
            "raw_html": msg_html,
        })
    
    return posts


def _clean_html(html: str) -> str:
    """Clean HTML tags while preserving meaningful structure."""
    text = html
    
    # Replace <br> with newlines
    text = re.sub(r'<br\s*/?>', '\n', text)
    
    # Remove remaining HTML tags
    text = re.sub(r'<[^>]+>', '', text)
    
    # Decode HTML entities
    text = unescape(text)
    
    # Normalize whitespace but preserve intentional line breaks
    lines = [line.strip() for line in text.split('\n')]
    text = '\n'.join(line for line in lines if line)
    
    return text.strip()


def _has_next_page(html: str) -> bool:
    """Check if there's a next page (older messages) available."""
    return 'data-has-next="true"' in html or 'next-page-link' in html


def _get_next_offset(html: str) -> str | None:
    """Extract offset/pagination token for next page."""
    # Telegram web uses different pagination mechanisms
    # Try to find the next page offset
    match = re.search(r'data-max-id=["\'](\d+)["\']', html)
    if match:
        return match.group(1)
    return None


def collect(
    settings: Settings,
    *,
    limit: int | None = None,
    channel_filter: str | None = None,
    dry_run: bool = False,
) -> int:
    """Collect posts from public Telegram channels via web interface.
    
    Args:
        settings: Application settings
        limit: Maximum messages per channel (for testing)
        channel_filter: Single channel to collect (for testing)
        dry_run: If True, only log what would be collected without saving
    
    Returns:
        Number of posts saved
    """
    channels_file = CONFIG_DIR / "channels.txt"
    if not channels_file.exists():
        raise RuntimeError(f"Файл каналов не найден: {channels_file}")
    
    channels = read_channels(channels_file)
    if channel_filter:
        channels = [ch for ch in channels if ch.lower() == channel_filter.lower()]
        if not channels:
            LOGGER.warning("Канал %s не найден в списке", channel_filter)
            return 0
    
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    saved = 0
    http_log: list[dict] = []
    
    for username in channels:
        LOGGER.info("Сбор канала: %s", username)
        base_url = f"https://t.me/s/{username}"
        current_url = base_url
        page = 0
        posts_collected = 0
        
        while True:
            page += 1
            LOGGER.debug("Загрузка страницы %d для %s", page, username)
            
            status_code, html = _fetch_url(current_url, timeout=settings.telegram.request_timeout)
            http_log.append({"channel": username, "page": page, "url": current_url, "status": status_code})
            
            if status_code == 0:
                LOGGER.error("Не удалось получить доступ к %s (сеть/таймаут)", username)
                break
            elif status_code == 404:
                LOGGER.warning("Канал %s не найден (404)", username)
                break
            elif status_code >= 400:
                LOGGER.warning("HTTP ошибка %d для канала %s", status_code, username)
                if status_code >= 500:
                    time.sleep(RETRY_DELAY)
                    continue
                break
            
            posts = _extract_posts_from_html(html, username)
            
            if not posts:
                LOGGER.info("Посты не найдены на странице %d для %s", page, username)
                # Check if it's a private channel or no posts
                if '<div class="tgme_channel_info">' not in html:
                    LOGGER.warning("Возможно, канал %s приватный или недоступен через веб", username)
                break
            
            for post in posts:
                if limit and posts_collected >= limit:
                    break
                
                date = post["date"]
                folder = date.strftime("%Y/%m/%d")
                filename = f"{_safe_channel(username)}_{post['id']}"
                
                raw_path = RAW_DIR / folder / f"{filename}.html"
                post_path = POSTS_DIR / folder / f"{filename}.md"
                
                if dry_run:
                    LOGGER.info("[DRY-RUN] Сохранил бы: %s", post_path)
                    saved += 1
                    posts_collected += 1
                    continue
                
                raw_path.parent.mkdir(parents=True, exist_ok=True)
                post_path.parent.mkdir(parents=True, exist_ok=True)
                
                # Save raw HTML (immutable)
                if not raw_path.exists():
                    atomic_write_text(raw_path, post["raw_html"])
                
                # Save normalized post
                if not post_path.exists():
                    content = (
                        "---\n"
                        "type: telegram_post\n"
                        f"channel: {username}\n"
                        f"message_id: {post['id']}\n"
                        f"date: {date.isoformat()}\n"
                        f"source: {post['source']}\n"
                        f"post_id: {filename}\n"
                        "---\n\n"
                        f"{normalise_text(post['text'])}\n"
                    )
                    atomic_write_text(post_path, content)
                    saved += 1
                
                posts_collected += 1
            
            if limit and posts_collected >= limit:
                break
            
            # Check for pagination
            if not _has_next_page(html):
                LOGGER.info("Достигнут конец сообщений для %s", username)
                break
            
            next_offset = _get_next_offset(html)
            if not next_offset:
                break
            
            # Build next page URL
            current_url = f"{base_url}?before={next_offset}"
            
            # Rate limiting between pages
            time.sleep(1.0)
        
        LOGGER.info("Канал %s: собрано %d постов", username, posts_collected)
    
    # Log HTTP statistics
    if http_log:
        status_counts: dict[int, int] = {}
        for entry in http_log:
            status_counts[entry["status"]] = status_counts.get(entry["status"], 0) + 1
        LOGGER.info("HTTP статистика: %s", status_counts)
    
    LOGGER.info("Collector сохранил %d постов", saved)
    return saved


def run(
    settings: Settings,
    limit: int | None = None,
    channel: str | None = None,
    dry_run: bool = False,
) -> int:
    """Synchronous wrapper for collect()."""
    return asyncio.run(collect(settings, limit=limit, channel_filter=channel, dry_run=dry_run))
