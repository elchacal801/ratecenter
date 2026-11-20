"""Twilio Lookup v2 — optional, requires TWILIO_ACCOUNT_SID + TWILIO_AUTH_TOKEN.

Packages are requested à la carte and priced per package per request, so the
package list is the cost lever:

    validation / formatting        free
    sms_pumping_risk (NA)          free — always worth asking for
    line_type_intelligence         ~$0.008
    caller_name (CNAM, US only)    ~$0.01
    line_status, sim_swap          entitlement-gated, no published flat rate
    identity_match                 ~$0.10

Canadian numbers are a documented special case: Line Type Intelligence on a CA
number without separate NPAC approval returns error 60601. We advertise US/CA
support, so that is recorded as a source-specific skip with the reason, not as
a generic failure — an analyst needs to see "not entitled for CA" rather than
"Twilio broke".
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import httpx

from phonenum_osint.config import get_config
from phonenum_osint.http_client import fetch

logger = logging.getLogger(__name__)

SOURCE_NAME = "twilio"

# Packages that every Lookup v2 account can request.
BASE_PACKAGES = ("line_type_intelligence", "caller_name")

# Twilio error codes that mean "this account/number is not approved for the
# package", rather than "the number is bad".
PACKAGE_DENIED_CODES = {60601, 60602, 60603, 60604, 20003, 20008}

# Line Type Intelligence on a Canadian number without NPAC approval.
NPAC_NOT_AUTHORIZED = 60601

# Packages that CA numbers cannot use without separate NPAC approval.
NPAC_GATED_PACKAGES = ("line_type_intelligence",)


def region_of(e164: str) -> str | None:
    """ISO region for a number, used to explain CA-specific refusals."""
    try:
        import phonenumbers

        return phonenumbers.region_code_for_number(phonenumbers.parse(e164, "US"))
    except Exception:
        return None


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


async def lookup(
    client: httpx.AsyncClient,
    e164: str,
    *,
    skip_packages: Sequence[str] = (),
) -> dict:
    """Fetch Twilio Lookup v2 for a phone number. Returns parsed dict.

    `skip_packages` drops packages the caller has already satisfied elsewhere —
    a freecnam hit means caller_name is $0.01 that does not need spending.
    """
    cfg = get_config().sources.twilio
    if not cfg.is_available():
        return {"_skipped": True, "_reason": "no credentials"}

    auth = (cfg.account_sid, cfg.auth_token)
    requested = [p for p in cfg.packages if p not in set(skip_packages)]
    if not requested:
        return {"_skipped": True, "_reason": "all packages already satisfied"}

    region = region_of(e164)
    data, code = await _request(client, e164, requested, auth)

    dropped: list[str] = []
    skipped_reason: str | None = None

    if data is None and code == NPAC_NOT_AUTHORIZED and region == "CA":
        # Documented and expected: we advertise US/CA support, and CA line-type
        # data needs NPAC approval this account does not have.
        fallback = [p for p in requested if p not in NPAC_GATED_PACKAGES]
        dropped = [p for p in requested if p not in fallback]
        skipped_reason = (
            "Canadian number: Line Type Intelligence requires separate NPAC "
            "approval (Twilio error 60601)"
        )
        logger.info("Twilio: %s for %s; retrying without %s", skipped_reason, e164, dropped)
        if fallback:
            data, code = await _request(client, e164, fallback, auth)
        if data is None:
            return {
                "_skipped": True,
                "_reason": skipped_reason,
                "_error_code": code,
                "_region": region,
                "_packages_denied": dropped,
            }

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

    pumping = data.get("sms_pumping_risk") or {}
    if pumping and not _error_code(pumping):
        result["sms_pumping_risk_score"] = pumping.get("sms_pumping_risk_score")
        result["sms_pumping_carrier_risk"] = pumping.get("carrier_risk_category")
        result["sms_pumping_number_blocked"] = pumping.get("number_blocked")
        returned.append("sms_pumping_risk")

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
    # Billed for what was asked for and came back — a package the response
    # volunteers without being requested is not a charge.
    billed = [p for p in returned if p in requested]
    result["_cost_usd"] = cfg.cost_for(billed)
    result["_cost_unpriced_packages"] = cfg.unpriced(billed)
    if dropped:
        result["_packages_denied"] = dropped
    if skipped_reason:
        result["_partial_reason"] = skipped_reason
        result["_region"] = region

    unfulfilled = [p for p in requested if p not in returned and p not in dropped]
    if unfulfilled:
        # Requested, not denied, and still absent: log it rather than letting
        # the field quietly read as "collected and empty".
        logger.info(
            "Twilio returned no data for package(s) %s on %s", ", ".join(unfulfilled), e164
        )

    return result
