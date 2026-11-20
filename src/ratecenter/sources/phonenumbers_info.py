"""phonenumbers library enrichment — local computation, no network, always available."""

from __future__ import annotations

import logging

import phonenumbers
from phonenumbers import PhoneNumberType, carrier, geocoder, timezone

logger = logging.getLogger(__name__)

SOURCE_NAME = "phonenumbers"

_TYPE_MAP = {
    PhoneNumberType.FIXED_LINE: "FIXED_LINE",
    PhoneNumberType.MOBILE: "MOBILE",
    PhoneNumberType.FIXED_LINE_OR_MOBILE: "FIXED_LINE_OR_MOBILE",
    PhoneNumberType.TOLL_FREE: "TOLL_FREE",
    PhoneNumberType.PREMIUM_RATE: "PREMIUM_RATE",
    PhoneNumberType.SHARED_COST: "SHARED_COST",
    PhoneNumberType.VOIP: "VOIP",
    PhoneNumberType.PERSONAL_NUMBER: "PERSONAL_NUMBER",
    PhoneNumberType.PAGER: "PAGER",
    PhoneNumberType.UAN: "UAN",
    PhoneNumberType.UNKNOWN: "UNKNOWN",
}


def enrich(e164: str) -> dict:
    """Extract carrier, geo, timezone, and number type from phonenumbers lib.

    This is a synchronous, local-only operation — no network calls.
    """
    try:
        parsed = phonenumbers.parse(e164, "US")
    except phonenumbers.NumberParseException:
        logger.warning("phonenumbers: failed to parse %s", e164)
        return {"_failed": True}

    result: dict = {}

    try:
        carrier_name = carrier.name_for_number(parsed, "en")
        if carrier_name:
            result["pn_carrier"] = carrier_name
    except Exception:
        pass

    try:
        geo = geocoder.description_for_number(parsed, "en")
        if geo:
            result["pn_geo_description"] = geo
    except Exception:
        pass

    try:
        tzs = timezone.time_zones_for_number(parsed)
        if tzs:
            result["pn_timezones"] = list(tzs)
    except Exception:
        pass

    try:
        num_type = phonenumbers.number_type(parsed)
        result["pn_number_type"] = _TYPE_MAP.get(num_type, "UNKNOWN")
    except Exception:
        pass

    return result
