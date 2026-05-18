"""NumVerify phone validation — carrier, line type, location."""

from __future__ import annotations

import logging

import httpx

from phonenum_osint.cache import ResponseCache
from phonenum_osint.config import get_config
from phonenum_osint.http_client import fetch

logger = logging.getLogger(__name__)

SOURCE_NAME = "numverify"
TTL_SECONDS = 30 * 24 * 3600  # 30 days — carrier data changes slowly


def is_available() -> bool:
    return get_config().sources.numverify.is_available()


async def lookup(
    client: httpx.AsyncClient,
    cache: ResponseCache,
    e164: str,
) -> dict:
    """Query NumVerify validation API."""
    cfg = get_config().sources.numverify
    if not cfg.is_available():
        return {"_skipped": True, "_reason": "no NumVerify API key"}

    # NumVerify expects number with country code, no +
    phone = e164.lstrip("+")

    cache_key = f"numverify:{phone}"
    cached = cache.get(cache_key)
    if cached is not None:
        import json
        try:
            return json.loads(cached)
        except Exception:
            pass

    # Note: free tier is HTTP only (not HTTPS)
    url = "http://apilayer.net/api/validate"
    params = {
        "access_key": cfg.api_key,
        "number": phone,
    }

    try:
        resp = await fetch(client, url, params=params)
        data = resp.json()
    except Exception:
        logger.exception("NumVerify lookup failed for %s", e164)
        return {"_failed": True}

    if "error" in data:
        err = data["error"]
        logger.warning("NumVerify error for %s: %s", e164, err.get("info", err.get("type")))
        return {"_failed": True}

    result: dict = {}
    try:
        result["numverify_valid"] = data.get("valid")
        result["numverify_carrier"] = data.get("carrier") or None
        result["numverify_line_type"] = data.get("line_type") or None
        result["numverify_location"] = data.get("location") or None

        import json
        cache.set(cache_key, json.dumps(result), TTL_SECONDS)
    except Exception:
        logger.exception("NumVerify parse failed for %s", e164)
        return {"_failed": True}

    return result
