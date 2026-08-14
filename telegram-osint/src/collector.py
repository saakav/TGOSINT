"""Collect and normalize public Telegram posts using web access."""
import re
import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from .channels import read_channels
from .logging_utils import get_logger
from .io_utils import atomic_write_text, atomic_write_json
from .paths import CONFIG_DIR, POSTS_DIR, RAW_DIR, STATE_DIR
from .post_utils import normalise_text
from .settings import Settings
from .web_collector import (
    collect_channel_posts,
    collect_post_by_url,
    WebCollectorError,
    ChannelNotFoundError,
    PostNotFoundError,
    normalize_channel_username,
)

LOGGER = get_logger("telegram_osint.collector", "collector.log")


def _safe_filename(value: str) -> str:
    """Convert string to safe filesystem name."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value)


def _load_checkpoint(path: Path) -> dict:
    """Load checkpoint state."""
    if not path.exists():
        return {"processed_post_ids": set(), "failed_posts": {}, "last_run": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        # Convert processed_post_ids back to set
        data["processed_post_ids"] = set(data.get("processed_post_ids", []))
        return data
    except Exception as error:
        LOGGER.warning("Failed to load checkpoint: %s", error)
        return {"processed_post_ids": set(), "failed_posts": {}, "last_run": None}


def _save_checkpoint(path: Path, checkpoint: dict) -> None:
    """Save checkpoint state atomically."""
    # Convert set to list for JSON serialization
    data = {
        "processed_post_ids": list(checkpoint["processed_post_ids"]),
        "failed_posts": checkpoint["failed_posts"],
        "last_run": checkpoint["last_run"],
    }
    atomic_write_json(path, data)


def collect(
    settings: Settings,
    *,
    limit: int | None = None,
    dry_run: bool = False,
    channel: str | None = None,
    url: str | None = None,
) -> dict:
    """Collect Telegram posts using web access.
    
    Args:
        settings: Settings object
        limit: Maximum number of posts per channel
        dry_run: If True, don't save posts to disk
        channel: Specific channel to collect (if None, use all from channels.txt)
        url: Specific post URL to collect
        
    Returns:
        Statistics dictionary
    """
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    stats = {
        "total_posts": 0,
        "saved_posts": 0,
        "failed_posts": 0,
        "channels": {},
        "errors": [],
    }
    
    checkpoint_path = STATE_DIR / "collector_checkpoint.json"
    checkpoint = _load_checkpoint(checkpoint_path)
    
    # Single URL mode
    if url:
        LOGGER.info("Collecting single post from URL: %s", url)
        try:
            post = collect_post_by_url(url, settings.web_collector)
            stats["total_posts"] = 1
            
            if not dry_run:
                # Save RAW
                date = datetime.fromisoformat(post.collected_at.replace("Z", "+00:00")).strftime("%Y/%m/%d")
                raw_path = RAW_DIR / date / f"{post.channel}_{post.post_id}.html"
                raw_path.parent.mkdir(parents=True, exist_ok=True)
                
                if not raw_path.exists():
                    atomic_write_text(raw_path, post.raw_html)
                
                # Save normalized post
                post_path = POSTS_DIR / date / f"{post.channel}_{post.post_id}.md"
                post_path.parent.mkdir(parents=True, exist_ok=True)
                
                if not post_path.exists():
                    content = (
                        "---\n"
                        f"channel: {post.channel}\n"
                        f"post_id: {post.post_id}\n"
                        f"source: {post.source_url}\n"
                        f"collected_at: {post.collected_at}\n"
                        f"collector: web\n"
                        f"type: telegram_post\n"
                    )
                    if post.timestamp:
                        content += f"timestamp: {post.timestamp}\n"
                    content += "---\n\n"
                    content += normalise_text(post.text) + "\n"
                    
                    atomic_write_text(post_path, content)
                    stats["saved_posts"] = 1
            else:
                LOGGER.info("[DRY-RUN] Would save post %s/%s", post.channel, post.post_id)
                
        except (WebCollectorError, PostNotFoundError, ChannelNotFoundError) as error:
            LOGGER.error("Failed to collect post: %s", error)
            stats["failed_posts"] = 1
            stats["errors"].append(str(error))
        
        if not dry_run:
            checkpoint["last_run"] = datetime.now(timezone.utc).isoformat()
            _save_checkpoint(checkpoint_path, checkpoint)
        
        return stats
    
    # Multi-channel mode
    channels_to_collect = []
    if channel:
        # Single channel specified
        try:
            normalized = normalize_channel_username(channel)
            channels_to_collect = [normalized]
        except ValueError as error:
            LOGGER.error("Invalid channel: %s", error)
            stats["errors"].append(str(error))
            return stats
    else:
        # All channels from config
        channels_to_collect = read_channels(CONFIG_DIR / "channels.txt")
    
    for ch in channels_to_collect:
        channel_stats = {
            "total": 0,
            "saved": 0,
            "failed": 0,
            "errors": [],
        }
        
        try:
            posts = collect_channel_posts(
                ch,
                settings.web_collector,
                limit=limit,
            )
            
            channel_stats["total"] = len(posts)
            stats["total_posts"] += len(posts)
            
            for post in posts:
                # Skip already processed
                post_key = f"{post.channel}_{post.post_id}"
                if post_key in checkpoint["processed_post_ids"]:
                    LOGGER.info("Post already processed: %s", post_key)
                    continue
                
                if not dry_run:
                    # Save RAW HTML
                    date = datetime.fromisoformat(
                        post.collected_at.replace("Z", "+00:00")
                    ).strftime("%Y/%m/%d")
                    raw_path = RAW_DIR / date / f"{post_key}.html"
                    raw_path.parent.mkdir(parents=True, exist_ok=True)
                    
                    # RAW is immutable: never overwrite
                    if not raw_path.exists():
                        atomic_write_text(raw_path, post.raw_html)
                        LOGGER.info("Saved raw: %s", raw_path)
                    
                    # Save normalized Markdown post
                    post_path = POSTS_DIR / date / f"{post_key}.md"
                    post_path.parent.mkdir(parents=True, exist_ok=True)
                    
                    if not post_path.exists():
                        content = (
                            "---\n"
                            f"channel: {post.channel}\n"
                            f"post_id: {post.post_id}\n"
                            f"source: {post.source_url}\n"
                            f"collected_at: {post.collected_at}\n"
                            f"collector: web\n"
                            f"type: telegram_post\n"
                        )
                        if post.timestamp:
                            content += f"timestamp: {post.timestamp}\n"
                        if post.reply_count is not None:
                            content += f"reply_count: {post.reply_count}\n"
                        if post.view_count is not None:
                            content += f"view_count: {post.view_count}\n"
                        if post.media_urls:
                            content += f"media_urls: {json.dumps(post.media_urls)}\n"
                        
                        content += "---\n\n"
                        content += normalise_text(post.text) + "\n"
                        
                        atomic_write_text(post_path, content)
                        channel_stats["saved"] += 1
                        stats["saved_posts"] += 1
                        LOGGER.info("Saved post: %s/%s", post.channel, post.post_id)
                    
                    # Update checkpoint
                    checkpoint["processed_post_ids"].add(post_key)
                else:
                    LOGGER.info("[DRY-RUN] Would save post %s/%s", post.channel, post.post_id)
                    channel_stats["saved"] += 1
            
        except ChannelNotFoundError as error:
            LOGGER.error("Channel not found: %s", error)
            channel_stats["errors"].append(str(error))
            stats["failed_posts"] += 1
        except WebCollectorError as error:
            LOGGER.error("Collection error for channel %s: %s", ch, error)
            channel_stats["errors"].append(str(error))
            stats["failed_posts"] += 1
        except Exception as error:
            LOGGER.exception("Unexpected error while collecting from %s: %s", ch, error)
            channel_stats["errors"].append(str(error))
            stats["failed_posts"] += 1
        
        stats["channels"][ch] = channel_stats
    
    # Save checkpoint
    if not dry_run:
        checkpoint["last_run"] = datetime.now(timezone.utc).isoformat()
        _save_checkpoint(checkpoint_path, checkpoint)
    
    return stats


def run(
    settings: Settings,
    limit: int | None = None,
    dry_run: bool = False,
    channel: str | None = None,
    url: str | None = None,
) -> int:
    """Run collector and return number of saved posts."""
    try:
        stats = collect(settings, limit=limit, dry_run=dry_run, channel=channel, url=url)
        LOGGER.info("Collector statistics: %s", stats)
        return stats["saved_posts"]
    except Exception as error:
        LOGGER.exception("Collector failed: %s", error)
        raise

