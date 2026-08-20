"""IPQualityScore phone intelligence — fraud score, VoIP detection, active status."""

from __future__ import annotations

import logging

import httpx

from phonenum_osint.cache import ResponseCache
from phonenum_osint.config import get_config
from phonenum_osint.http_client import fetch

logger = logging.getLogger(__name__)

SOURCE_NAME = "ipqs"
TTL_SECONDS = 1 * 24 * 3600  # 1 day — fraud scores change

# Bump when the parsing below changes shape. The cache holds the raw response,
# so a parser change re-derives from it instead of serving an old shape for the
# rest of the TTL.
PARSER_VERSION = 1


def is_available() -> bool:
    return get_config().sources.ipqs.is_available()


def _risk_level(score: int) -> str:
    if score >= 85:
        return "high"
    elif score >= 50:
        return "medium"
    return "low"


async def lookup(
    client: httpx.AsyncClient,
    cache: ResponseCache,
    e164: str,
) -> dict:
    """Query IPQS phone reputation API."""
    cfg = get_config().sources.ipqs
    if not cfg.is_available():
        return {"_skipped": True, "_reason": "no IPQS API key"}

    # IPQS expects number without + prefix
    phone = e164.removeprefix("+")

    import json

    cache_key = f"ipqs:v{PARSER_VERSION}:{phone}"
    cached = cache.get(cache_key)

    if cached is None:
        url = f"https://ipqualityscore.com/api/json/phone/{cfg.api_key}/{phone}"
        try:
            resp = await fetch(client, url)
            cached = resp.text
        except Exception:
            logger.exception("IPQS lookup failed for %s", e164)
            return {"_failed": True}
        # The API key is in the URL, never in the cached body.
        cache.set(cache_key, cached, TTL_SECONDS)

    try:
        data = json.loads(cached)
    except Exception:
        logger.error("IPQS response was not JSON for %s", e164)
        return {"_failed": True}

    if not data.get("success", False):
        msg = data.get("message", "unknown error")
        logger.warning("IPQS returned error for %s: %s", e164, msg)
        return {"_failed": True}

    result: dict = {}
    try:
        fraud_score = data.get("fraud_score")
        if fraud_score is not None:
            result["ipqs_fraud_score"] = int(fraud_score)
            result["ipqs_risk_level"] = _risk_level(int(fraud_score))

        result["ipqs_active"] = data.get("active")
        result["ipqs_voip"] = data.get("VOIP")
        result["ipqs_prepaid"] = data.get("prepaid")
        result["ipqs_recent_abuse"] = data.get("recent_abuse")
        result["ipqs_leaked"] = data.get("leaked")

    except Exception:
        logger.exception("IPQS parse failed for %s", e164)
        return {"_failed": True}

    return result
