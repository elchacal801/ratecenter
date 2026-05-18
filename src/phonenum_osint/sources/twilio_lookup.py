"""Twilio Lookup v2 — optional, requires TWILIO_ACCOUNT_SID + TWILIO_AUTH_TOKEN."""

from __future__ import annotations

import logging

import httpx

from phonenum_osint.config import get_config
from phonenum_osint.http_client import fetch

logger = logging.getLogger(__name__)

SOURCE_NAME = "twilio"


def is_available() -> bool:
    return get_config().sources.twilio.is_available()


async def lookup(client: httpx.AsyncClient, e164: str) -> dict:
    """Fetch Twilio Lookup v2 for a phone number. Returns parsed dict."""
    cfg = get_config().sources.twilio
    if not cfg.is_available():
        return {"_skipped": True, "_reason": "no credentials"}

    url = f"https://lookups.twilio.com/v2/PhoneNumbers/{e164}"
    params = {"Fields": "line_type_intelligence,caller_name"}

    try:
        resp = await fetch(client, url, params=params, auth=(cfg.account_sid, cfg.auth_token))
        data = resp.json()
    except Exception:
        logger.exception("Twilio lookup failed for %s", e164)
        return {"_failed": True}

    result: dict = {}

    lti = data.get("line_type_intelligence", {})
    if lti:
        result["current_carrier"] = lti.get("carrier_name")
        result["line_type"] = lti.get("type")

    caller = data.get("caller_name", {})
    if caller:
        result["cnam"] = caller.get("caller_name")

    return result
