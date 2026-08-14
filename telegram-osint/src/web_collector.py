"""Web collector for public Telegram channels using HTTP and HTML parsing."""
import json
import re
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from urllib.parse import urljoin

from .logging_utils import get_logger
from .settings import WebCollectorSettings

LOGGER = get_logger("telegram_osint.web_collector", "collector.log")


@dataclass(frozen=True)
class TelegramPost:
    """Parsed Telegram post from web source."""
    channel: str
    post_id: str
    source_url: str
    text: str
    raw_html: str
    collected_at: str
    timestamp: Optional[str] = None
    reply_count: Optional[int] = None
    view_count: Optional[int] = None
    media_urls: Optional[list[str]] = None


class WebCollectorError(RuntimeError):
    """Web collector-specific error."""
    pass


class ChannelNotFoundError(WebCollectorError):
    """Channel is not accessible or doesn't exist."""
    pass


class PostNotFoundError(WebCollectorError):
    """Specific post is not accessible."""
    pass


def normalize_channel_username(value: str) -> str:
    """Normalize channel username from various formats."""
    # Remove protocols and t.me domain
    value = value.replace("https://", "").replace("http://", "")
    if value.lower().startswith("t.me/"):
        value = value[5:]
    # Remove trailing slash and normalize
    value = value.strip("/@ ").split("/", 1)[0]
    # Keep alphanumeric, underscore
    if not value:
        raise ValueError(f"Invalid channel: {value}")
    return value


def _fetch_page(url: str, settings: WebCollectorSettings, *, retries: Optional[int] = None) -> str:
    """Fetch HTTP content with retries and exponential backoff."""
    max_retries = settings.retries if retries is None else retries
    backoff = settings.backoff_factor
    timeout = settings.request_timeout
    user_agent = settings.user_agent

    headers = {"User-Agent": user_agent}
    last_error: Exception | None = None

    for attempt in range(max_retries + 1):
        try:
            request = Request(url, headers=headers, method="GET")
            with urlopen(request, timeout=timeout) as response:
                status = response.status
                if status == 404:
                    raise PostNotFoundError(f"Post not found: {url}")
                if status == 403:
                    raise WebCollectorError(f"Access denied: {url}")
                if status == 429:
                    raise WebCollectorError(f"Rate limited: {url}")
                if status >= 500:
                    raise WebCollectorError(f"Server error: HTTP {status}")
                if status != 200:
                    raise WebCollectorError(f"HTTP {status}: {url}")
                content = response.read().decode("utf-8", errors="replace")
            LOGGER.info("Fetched %s", url)
            return content
        except (HTTPError, URLError) as error:
            if isinstance(error, HTTPError):
                if error.code == 404:
                    raise PostNotFoundError(f"Post not found: {url}") from error
                if error.code == 403:
                    raise WebCollectorError(f"Access denied: {url}") from error
                if error.code == 429:
                    raise WebCollectorError(f"Rate limited: {url}") from error
                if error.code >= 500:
                    raise WebCollectorError(f"Server error: HTTP {error.code}") from error
            last_error = error
            LOGGER.warning(
                "Fetch failed (attempt %d/%d): %s %s",
                attempt + 1, max_retries + 1, type(error).__name__, error
            )
            if attempt < max_retries:
                delay = backoff ** attempt
                time.sleep(min(delay, 60))
        except (TimeoutError, UnicodeDecodeError) as error:
            last_error = error
            LOGGER.warning(
                "Fetch failed (attempt %d/%d): %s %s",
                attempt + 1, max_retries + 1, type(error).__name__, error
            )
            if attempt < max_retries:
                delay = backoff ** attempt
                time.sleep(min(delay, 60))

    if isinstance(last_error, (PostNotFoundError, WebCollectorError)):
        raise last_error
    raise WebCollectorError(f"Failed to fetch {url} after {max_retries + 1} attempts: {last_error}") from last_error


def _parse_post_id_from_text(text: str) -> str:
    """Extract post ID from Telegram URLs in text."""
    # Try t.me/channel/12345 format
    match = re.search(r"t\.me/[a-zA-Z0-9_]+/(\d+)", text)
    if match:
        return match.group(1)
    # Try message_id pattern
    match = re.search(r"/(\d+)(?:\?|$)", text)
    if match:
        return match.group(1)
    return ""


def _extract_timestamp(html: str) -> Optional[str]:
    """Extract post timestamp from various HTML patterns."""
    # Look for datetime or timestamp attributes
    patterns = [
        r'datetime="([^"]+)"',
        r'time="([^"]+)"',
        r'"datetime":"([^"]+)"',
        r'data-timestamp="([^"]+)"',
    ]
    for pattern in patterns:
        match = re.search(pattern, html)
        if match:
            try:
                timestamp_str = match.group(1)
                # Try to parse ISO format
                if timestamp_str:
                    return timestamp_str
            except Exception:
                pass
    return None


def _extract_og_metadata(html: str) -> dict[str, str]:
    """Extract OpenGraph metadata from HTML."""
    metadata = {}
    # og:title
    match = re.search(r'<meta\s+property="og:title"\s+content="([^"]*)"', html, re.IGNORECASE)
    if match:
        metadata["title"] = match.group(1)
    # og:description
    match = re.search(r'<meta\s+property="og:description"\s+content="([^"]*)"', html, re.IGNORECASE)
    if match:
        metadata["description"] = match.group(1)
    # og:image
    match = re.search(r'<meta\s+property="og:image"\s+content="([^"]*)"', html, re.IGNORECASE)
    if match:
        metadata["image"] = match.group(1)
    # og:url
    match = re.search(r'<meta\s+property="og:url"\s+content="([^"]*)"', html, re.IGNORECASE)
    if match:
        metadata["url"] = match.group(1)
    return metadata


def _extract_text_from_html(html: str) -> str:
    """Extract and normalize text content from HTML."""
    # Remove script and style tags
    text = re.sub(r"<script[^>]*>.*?</script>", "", html, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<style[^>]*>.*?</style>", "", text, flags=re.DOTALL | re.IGNORECASE)
    
    # Try to extract from common message containers
    patterns = [
        r'<div[^>]*class="[^"]*message[^"]*"[^>]*>(.*?)</div>',
        r'<div[^>]*class="[^"]*tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>',
        r'<article[^>]*>(.*?)</article>',
        r'<main[^>]*>(.*?)</main>',
    ]
    
    extracted = ""
    for pattern in patterns:
        match = re.search(pattern, html, re.DOTALL | re.IGNORECASE)
        if match:
            extracted = match.group(1)
            break
    
    # If nothing found in containers, use body content
    if not extracted:
        # Remove everything before body
        body_match = re.search(r"<body[^>]*>(.*)</body>", html, re.DOTALL | re.IGNORECASE)
        extracted = body_match.group(1) if body_match else html
    
    # Remove HTML tags but preserve structure
    # Replace br, p, div with newlines
    text = re.sub(r"</p>|</div>|<br\s*/?>\s*", "\n", extracted, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    
    # Decode HTML entities
    text = text.replace("&nbsp;", " ").replace("&lt;", "<").replace("&gt;", ">")
    text = text.replace("&amp;", "&").replace("&quot;", '"').replace("&#39;", "'")
    
    # Clean up whitespace but preserve paragraph structure
    lines = [line.strip() for line in text.split("\n")]
    text = "\n".join(line for line in lines if line)
    
    # Normalize CRLF and multiple spaces
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    
    return text.strip()


def _extract_media_urls(html: str, base_url: str) -> list[str]:
    """Extract media URLs from HTML."""
    urls = []
    # Extract image sources
    for match in re.finditer(r'<img[^>]+src="([^"]+)"', html, re.IGNORECASE):
        url = match.group(1)
        if url and not url.startswith("data:"):
            urls.append(urljoin(base_url, url))
    # Extract video sources
    for match in re.finditer(r'<source[^>]+src="([^"]+)"', html, re.IGNORECASE):
        url = match.group(1)
        if url:
            urls.append(urljoin(base_url, url))
    # Extract links to files
    for match in re.finditer(r'href="([^"]*(?:\.mp4|\.webm|\.jpg|\.png|\.gif|\.pdf)[^"]*)"', html, re.IGNORECASE):
        url = match.group(1)
        if url:
            urls.append(urljoin(base_url, url))
    return urls


def collect_channel_posts(
    channel_username: str,
    settings: WebCollectorSettings,
    *,
    limit: Optional[int] = None,
) -> list[TelegramPost]:
    """Collect posts from a public Telegram channel.
    
    Args:
        channel_username: Channel username (without @)
        settings: Web collector settings
        limit: Maximum number of posts to collect
        
    Returns:
        List of parsed posts
    """
    channel = normalize_channel_username(channel_username)
    
    posts: list[TelegramPost] = []
    
    # Telegram public channel main page
    channel_url = f"https://t.me/{channel}"
    
    LOGGER.info("Collecting posts from channel: %s", channel)
    
    try:
        html = _fetch_page(channel_url, settings)
    except WebCollectorError as error:
        if isinstance(error, PostNotFoundError):
            raise ChannelNotFoundError(f"Channel not found or not public: {channel}") from error
        raise
    
    # Try to extract posts from the HTML
    # Telegram web pages contain message data in various formats
    
    # Strategy 1: Look for tgme_widget_message_text
    text_patterns = re.findall(
        r'<div\s+class="tgme_widget_message_text"[^>]*>(.*?)</div>',
        html,
        re.DOTALL | re.IGNORECASE
    )
    
    # Strategy 2: Look for message containers
    if not text_patterns:
        text_patterns = re.findall(
            r'<div\s+class="[^"]*message[^"]*"[^>]*>.*?<div[^>]*>(.*?)</div>',
            html,
            re.DOTALL | re.IGNORECASE
        )
    
    # Strategy 3: Extract post IDs from URLs in the page
    post_id_patterns = re.findall(
        r'href="https?://t\.me/[a-zA-Z0-9_]+/(\d+)"',
        html
    )
    
    if not post_id_patterns:
        post_id_patterns = re.findall(
            r't\.me/[a-zA-Z0-9_]+/(\d+)',
            html
        )
    
    collected_at = datetime.now(timezone.utc).isoformat()
    
    # Create posts from extracted data
    for idx, post_id in enumerate(post_id_patterns[:limit] if limit else post_id_patterns):
        if not post_id:
            continue
        
        # Get the specific post page
        post_url = f"{channel_url}/{post_id}"
        try:
            post_html = _fetch_page(post_url, settings, retries=settings.retries)
        except WebCollectorError as error:
            LOGGER.warning("Failed to fetch post %s: %s", post_id, error)
            continue
        
        # Add delay between requests
        if idx < len(post_id_patterns) - 1:
            time.sleep(settings.request_delay)
        
        # Extract text
        text = _extract_text_from_html(post_html)
        if not text:
            text = ""
        
        # Extract timestamp
        timestamp = _extract_timestamp(post_html)
        
        # Extract media URLs
        media_urls = _extract_media_urls(post_html, post_url)
        
        # Extract metadata
        og_metadata = _extract_og_metadata(post_html)
        
        # Get view/reply counts if available
        reply_count = None
        view_count = None
        
        # Try to extract counts
        views_match = re.search(r'(\d+)\s*views?', post_html, re.IGNORECASE)
        if views_match:
            try:
                view_count = int(views_match.group(1))
            except ValueError:
                pass
        
        replies_match = re.search(r'(\d+)\s*(?:comment|reply|replies)', post_html, re.IGNORECASE)
        if replies_match:
            try:
                reply_count = int(replies_match.group(1))
            except ValueError:
                pass
        
        post = TelegramPost(
            channel=channel,
            post_id=post_id,
            source_url=post_url,
            text=text,
            raw_html=post_html,
            collected_at=collected_at,
            timestamp=timestamp,
            reply_count=reply_count,
            view_count=view_count,
            media_urls=media_urls if media_urls else None,
        )
        
        posts.append(post)
        LOGGER.info("Collected post %s/%s from %s", idx + 1, len(post_id_patterns), channel)
    
    LOGGER.info("Collected %d posts from channel %s", len(posts), channel)
    return posts


def collect_post_by_url(
    url: str,
    settings: WebCollectorSettings,
) -> TelegramPost:
    """Collect a single post by URL.
    
    Args:
        url: Telegram message URL (e.g., https://t.me/channel_name/12345)
        settings: Web collector settings
        
    Returns:
        Parsed post
    """
    # Normalize URL
    url = url.strip()
    
    # Extract channel and post_id from URL
    match = re.match(r"https?://t\.me/([a-zA-Z0-9_]+)/(\d+)", url, re.IGNORECASE)
    if not match:
        raise WebCollectorError(f"Invalid Telegram URL: {url}")
    
    channel = match.group(1)
    post_id = match.group(2)
    
    LOGGER.info("Collecting post from URL: %s", url)
    
    try:
        html = _fetch_page(url, settings)
    except WebCollectorError as error:
        if isinstance(error, PostNotFoundError):
            raise PostNotFoundError(f"Post not found: {url}") from error
        raise
    
    # Extract text
    text = _extract_text_from_html(html)
    if not text:
        text = ""
    
    # Extract timestamp
    timestamp = _extract_timestamp(html)
    
    # Extract media URLs
    media_urls = _extract_media_urls(html, url)
    
    # Extract view/reply counts
    reply_count = None
    view_count = None
    
    views_match = re.search(r'(\d+)\s*views?', html, re.IGNORECASE)
    if views_match:
        try:
            view_count = int(views_match.group(1))
        except ValueError:
            pass
    
    replies_match = re.search(r'(\d+)\s*(?:comment|reply|replies)', html, re.IGNORECASE)
    if replies_match:
        try:
            reply_count = int(replies_match.group(1))
        except ValueError:
            pass
    
    collected_at = datetime.now(timezone.utc).isoformat()
    
    post = TelegramPost(
        channel=channel,
        post_id=post_id,
        source_url=url,
        text=text,
        raw_html=html,
        collected_at=collected_at,
        timestamp=timestamp,
        reply_count=reply_count,
        view_count=view_count,
        media_urls=media_urls if media_urls else None,
    )
    
    LOGGER.info("Collected post %s from %s", post_id, channel)
    return post
