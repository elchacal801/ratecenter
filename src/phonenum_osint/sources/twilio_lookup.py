"""Twilio Lookup v2 — optional, requires TWILIO_ACCOUNT_SID + TWILIO_AUTH_TOKEN.

Packages are requested à la carte. `line_status` answers whether the line is
actually live, and `sim_swap` reports when the SIM behind a mobile number last
changed — the first feeds the absence signals in the synthetic-identity scorer,
the second is the account-takeover signal.

Both are entitlement-gated. An account without approval for a package gets an
error for the *whole* request, not just that package, so a rejected package is
dropped and the lookup retried with the ones that remain. That keeps one
un-entitled extra from taking out carrier and CNAM as collateral.
"""

from __future__ import annotations

import logging

import httpx

from phonenum_osint.config import get_config
from phonenum_osint.http_client import fetch

logger = logging.getLogger(__name__)

SOURCE_NAME = "twilio"

# Packages that every Lookup v2 account can request.
BASE_PACKAGES = ("line_type_intelligence", "caller_name")

# Twilio error codes that mean "this account/number is not approved for the
# package", rather than "the number is bad". 60601 is the one Canadian numbers
# return without separate NPAC approval.
PACKAGE_DENIED_CODES = {60601, 60602, 60603, 60604, 20003, 20008}


def is_available() -> bool:
    return get_config().sources.twilio.is_available()


def _error_code(payload: object) -> int | None:
    if isinstance(payload, dict):
        for key in ("code", "error_code", "status"):
            value = payload.get(key)
            if isinstance(value, int) and value > 1000:
                return value
    return None


async def _request(
    client: httpx.AsyncClient, e164: str, packages: list[str], auth: tuple[str, str]
) -> tuple[dict | None, int | None]:
    """One Lookup v2 call. Returns (payload, error_code)."""
    url = f"https://lookups.twilio.com/v2/PhoneNumbers/{e164}"
    params = {"Fields": ",".join(packages)} if packages else {}
    try:
        resp = await fetch(client, url, params=params, auth=auth)
        return resp.json(), None
    except httpx.HTTPStatusError as exc:
        try:
            payload = exc.response.json()
        except Exception:
            payload = {}
        code = _error_code(payload)
        logger.warning(
            "Twilio lookup rejected for %s (HTTP %s, code %s): %s",
            e164,
            exc.response.status_code,
            code,
            payload.get("message") if isinstance(payload, dict) else "",
        )
        return None, code
    except Exception:
        logger.exception("Twilio lookup failed for %s", e164)
        return None, None


async def lookup(client: httpx.AsyncClient, e164: str) -> dict:
    """Fetch Twilio Lookup v2 for a phone number. Returns parsed dict."""
    cfg = get_config().sources.twilio
    if not cfg.is_available():
        return {"_skipped": True, "_reason": "no credentials"}

    auth = (cfg.account_sid, cfg.auth_token)
    requested = list(cfg.packages)
    data, code = await _request(client, e164, requested, auth)

    dropped: list[str] = []
    if data is None and code in PACKAGE_DENIED_CODES:
        # Retry without the entitlement-gated extras rather than losing the
        # whole lookup to one package the account cannot use.
        fallback = [p for p in requested if p in BASE_PACKAGES]
        dropped = [p for p in requested if p not in fallback]
        if fallback and dropped:
            logger.warning(
                "Twilio: dropping unavailable package(s) %s for %s and retrying",
                ", ".join(dropped),
                e164,
            )
            data, code = await _request(client, e164, fallback, auth)

    if data is None:
        return {"_failed": True, "_error_code": code}

    result: dict = {}
    returned: list[str] = []

    lti = data.get("line_type_intelligence") or {}
    if lti and not _error_code(lti):
        result["current_carrier"] = lti.get("carrier_name")
        result["line_type"] = lti.get("type")
        returned.append("line_type_intelligence")

    caller = data.get("caller_name") or {}
    if caller and not _error_code(caller):
        result["cnam"] = caller.get("caller_name")
        returned.append("caller_name")

    status = data.get("line_status") or {}
    if status and not _error_code(status):
        raw_status = status.get("status")
        result["line_status"] = raw_status
        returned.append("line_status")
        if raw_status is None:
            logger.info("Twilio line_status returned no status field for %s", e164)

    sim = data.get("sim_swap") or {}
    if sim and not _error_code(sim):
        last = sim.get("last_sim_swap") or {}
        result["sim_swap_last_date"] = last.get("last_sim_swap_date")
        result["sim_swap_period"] = last.get("swapped_period")
        result["sim_swap_in_period"] = last.get("swapped_in_period")
        if sim.get("carrier_name") and not result.get("current_carrier"):
            result["current_carrier"] = sim.get("carrier_name")
        returned.append("sim_swap")

    result["_packages_requested"] = requested
    result["_packages_returned"] = returned
    if dropped:
        result["_packages_denied"] = dropped

    unfulfilled = [p for p in requested if p not in returned and p not in dropped]
    if unfulfilled:
        # Requested, not denied, and still absent: log it rather than letting
        # the field quietly read as "collected and empty".
        logger.info(
            "Twilio returned no data for package(s) %s on %s", ", ".join(unfulfilled), e164
        )

    return result
