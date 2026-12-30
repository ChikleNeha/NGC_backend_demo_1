"""Invalidate retrieval and semantic caches after knowledge changes (spec 11.2 step 7)."""

from __future__ import annotations

import structlog

from app.config import Settings
from app.redis_client import create_redis_client

logger = structlog.get_logger(__name__)

PATTERNS = ("cc:retrieval:*", "cc:semantic:*")


async def purge_search_caches(settings: Settings) -> int:
    """Delete retrieval and semantic cache entries. Never raises to the caller."""
    client = create_redis_client(settings.redis_cache_url)
    deleted = 0
    try:
        for pattern in PATTERNS:
            keys = [key async for key in client.scan_iter(match=pattern, count=200)]
            if keys:
                deleted += int(await client.delete(*keys))
    except Exception as error:
        logger.warning("search.cache_purge_failed", error=type(error).__name__)
    finally:
        await client.aclose()
    return deleted
