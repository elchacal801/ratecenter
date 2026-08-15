"""Telnyx Number Lookup — LRN-only dips at ~$0.0015.

The LRN (Location Routing Number) identifies the switch actually serving a
number today, after any porting. That is worth more here than a carrier-name
string: a number ported away from the carrier its thousands block was assigned
to is precisely the discrepancy an investigation cares about, and the warehouse
already knows the original block assignee.

At $0.0015 this is the cheapest paid tier in the stack — roughly one fifth the
cost of Twilio's Line Type Intelligence — so it is the right first spend on a
flagged set.
"""

from __future__ import annotations

import logging

import httpx

from phonenum_osint.config import get_config
from phonenum_osint.http_client import fetch

logger = logging.getLogger(__name__)

SOURCE_NAME = "telnyx"
BASE_URL = "https://api.telnyx.com/v2/number_lookup"

# Telnyx reports portability status as a string; these mean "has been ported".
PORTED_STATUSES = {"y", "yes", "ported", "true"}


def is_available() -> bool:
    return get_config().sources.telnyx.is_available()


def cost_per_lookup() -> float:
    return get_config().sources.telnyx.cost_per_lookup


async def lookup(client: httpx.AsyncClient, e164: str) -> dict:
    """Fetch the LRN record for a number. Returns parsed dict."""
    cfg = get_config().sources.telnyx
    if not cfg.is_available():
        return {"_skipped": True, "_reason": "no API key"}

    url = f"{BASE_URL}/{e164}"
    headers = {"Authorization": f"Bearer {cfg.api_key}"}

    try:
        resp = await fetch(client, url, headers=headers, params={"type": "carrier"})
        payload = resp.json()
    except httpx.HTTPStatusError as exc:
        detail = ""
        try:
            errors = exc.response.json().get("errors") or []
            detail = "; ".join(e.get("detail", "") for e in errors)
        except Exception:
            pass
        logger.warning(
            "Telnyx lookup rejected for %s (HTTP %s): %s",
            e164,
            exc.response.status_code,
            detail,
        )
        return {"_failed": True, "_status": exc.response.status_code, "_reason": detail}
    except Exception:
        logger.exception("Telnyx lookup failed for %s", e164)
        return {"_failed": True}

    data = payload.get("data") or {}
    portability = data.get("portability") or {}
    if not portability:
        logger.info("Telnyx returned no portability block for %s", e164)

    ported_raw = portability.get("ported_status")
    ported: bool | None = None
    if ported_raw not in (None, ""):
        normalized = str(ported_raw).strip().lower()
        if normalized in PORTED_STATUSES:
            ported = True
        elif normalized in {"n", "no", "not_ported", "false"}:
            ported = False
        else:
            # Never silently drop an unrecognized value.
            logger.warning("Telnyx: unmapped ported_status %r for %s", ported_raw, e164)

    result = {
        "lrn": portability.get("lrn"),
        "ported": ported,
        "ported_date": portability.get("ported_date"),
        "current_spid": portability.get("spid"),
        "current_spid_carrier": portability.get("spid_carrier_name"),
        "telnyx_ocn": portability.get("ocn"),
        "telnyx_line_type": portability.get("line_type"),
        "cost_usd": cfg.cost_per_lookup,
    }

    carrier = data.get("carrier") or {}
    if carrier.get("name"):
        result["telnyx_carrier"] = carrier["name"]

    return result
