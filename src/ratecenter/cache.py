"""Response caching using diskcache, keyed by URL."""

from __future__ import annotations

import logging
from pathlib import Path

import diskcache

from ratecenter import paths

logger = logging.getLogger(__name__)

DEFAULT_CACHE_DIR = paths.cache_dir()


class ResponseCache:
    def __init__(self, cache_dir: Path = DEFAULT_CACHE_DIR):
        self._cache = diskcache.Cache(str(cache_dir))

    def get(self, key: str) -> str | None:
        val = self._cache.get(key)
        if val is not None:
            logger.info("CACHE HIT: %s", key)
        return val

    def set(self, key: str, value: str, ttl_seconds: int) -> None:
        logger.info("CACHE SET: %s (TTL %ds)", key, ttl_seconds)
        self._cache.set(key, value, expire=ttl_seconds)

    def close(self) -> None:
        self._cache.close()
