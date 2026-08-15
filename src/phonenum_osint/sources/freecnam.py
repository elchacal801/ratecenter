"""freecnam.org — free community CNAM dip, no API key.

`GET https://freecnam.org/dip?q=<number>` returns a bare CNAM string, capped at
the 15 characters the CNAM system itself allows. It is run by volunteers, so:

* it is rate limited harder than anything else in the stack (see
  `rate_limits.freecnam_interval`)
* it is strictly best-effort — a failure is never an enrichment failure
* it is tried *before* a paid CNAM dip, and a hit lets the Twilio request drop
  the caller_name package entirely, which is a real $0.01 per number

Because it is a community mirror rather than an authoritative dip, the value is
recorded with its own provenance so a case file never implies the CNAM came
from a carrier-grade source.
"""

from __future__ import annotations

import logging

import httpx

from phonenum_osint.cache import ResponseCache
from phonenum_osint.config import get_config
from phonenum_osint.http_client import fetch

logger = logging.getLogger(__name__)

SOURCE_NAME = "freecnam"
URL = "https://freecnam.org/dip"
TTL_SECONDS = 30 * 24 * 3600  # 30 days

# CNAM is a 15-character field; anything longer is an error page or a banner.
MAX_CNAM_LENGTH = 15

# Values the service returns to mean "nothing found".
_EMPTY_VALUES = {"", "unknown", "unavailable", "none", "not found", "n/a", "null"}


def is_available() -> bool:
    return get_config().sources.freecnam.is_available()


def _clean(raw: str) -> str | None:
    value = (raw or "").strip().strip('"').strip()
    if not value or "\n" in value or "<" in value:
        return None
    if value.lower() in _EMPTY_VALUES:
        return None
    if len(value) > MAX_CNAM_LENGTH:
        # Longer than a CNAM field can be: almost certainly an error body.
        logger.info("freecnam returned %d characters, ignoring", len(value))
        return None
    return value


async def lookup(client: httpx.AsyncClient, cache: ResponseCache, e164: str) -> dict:
    """Best-effort CNAM dip. Never raises, never fails an enrichment."""
    if not is_available():
        return {"_skipped": True, "_reason": "disabled in config"}

    cache_key = f"freecnam:v1:{e164}"
    cached = cache.get(cache_key)

    if cached is None:
        number = e164.removeprefix("+")
        try:
            resp = await fetch(client, URL, params={"q": number})
            cached = resp.text
            cache.set(cache_key, cached, TTL_SECONDS)
        except Exception as exc:
            # A volunteer service being down is not an investigation failure.
            logger.info("freecnam unavailable for %s (%s)", e164, type(exc).__name__)
            return {"_skipped": True, "_reason": "service unavailable"}

    cnam = _clean(cached)
    if cnam is None:
        return {"cnam": None, "_source": SOURCE_NAME}
    return {"cnam": cnam, "_source": SOURCE_NAME}
