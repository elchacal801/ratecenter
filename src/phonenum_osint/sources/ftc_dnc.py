"""FTC Do Not Call complaint data — free with Data.gov API key."""

from __future__ import annotations

import logging

import httpx

from phonenum_osint.cache import ResponseCache
from phonenum_osint.config import get_config
from phonenum_osint.http_client import fetch

logger = logging.getLogger(__name__)

SOURCE_NAME = "ftc_dnc"
TTL_SECONDS = 7 * 24 * 3600  # 7 days

# Bump when the parsing below changes shape; the cache holds the raw response
# so a parser change re-derives rather than serving a stale shape.
PARSER_VERSION = 1


def is_available() -> bool:
    return get_config().sources.ftc.is_available()


async def lookup(
    client: httpx.AsyncClient,
    cache: ResponseCache,
    e164: str,
) -> dict:
    """Query FTC DNC complaints for a phone number."""
    cfg = get_config().sources.ftc
    if not cfg.is_available():
        return {"_skipped": True, "_reason": "no FTC API key"}

    # FTC expects 10 digits. lstrip() strips a character SET, not a prefix:
    # "+11115551212".lstrip("+1") yields "5551212". Use removeprefix.
    phone_digits = e164.removeprefix("+1") if e164.startswith("+1") else e164.removeprefix("+")

    import json

    cache_key = f"ftc:v{PARSER_VERSION}:{phone_digits}"
    cached = cache.get(cache_key)

    if cached is None:
        url = "https://api.ftc.gov/v0/dnc-complaints"
        params = {
            "api_key": cfg.api_key,
            "phone_number": phone_digits,
            "response_format": "json",
        }
        try:
            resp = await fetch(client, url, params=params)
            cached = resp.text
        except Exception:
            logger.exception("FTC DNC lookup failed for %s", e164)
            return {"_failed": True}
        # Response body only: the API key lives in the query string.
        cache.set(cache_key, cached, TTL_SECONDS)

    try:
        data = json.loads(cached)
    except Exception:
        logger.error("FTC response was not JSON for %s", e164)
        return {"_failed": True}

    result: dict = {}
    try:
        records = data.get("data", [])
        if not records:
            result["ftc_complaint_count"] = 0
        else:
            result["ftc_complaint_count"] = len(records)

            dates = []
            subjects = set()
            for rec in records:
                attrs = rec.get("attributes", {})
                created = attrs.get("created_date")
                if created:
                    dates.append(created[:10])  # YYYY-MM-DD
                subj = attrs.get("subject")
                if subj:
                    subjects.add(subj)

            if dates:
                dates.sort()
                result["ftc_first_complaint"] = dates[0]
                result["ftc_last_complaint"] = dates[-1]

            if subjects:
                result["ftc_subjects"] = sorted(subjects)

    except Exception:
        logger.exception("FTC DNC parse failed for %s", e164)
        return {"_failed": True}

    return result
