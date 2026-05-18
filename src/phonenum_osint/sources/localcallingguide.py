"""LocalCallingGuide XML source — free, no auth, NPA-NXX level."""

from __future__ import annotations

import logging
from xml.etree import ElementTree

from phonenum_osint.cache import ResponseCache
from phonenum_osint.http_client import fetch

import httpx

logger = logging.getLogger(__name__)

SOURCE_NAME = "localcallingguide"
TTL_SECONDS = 30 * 24 * 3600  # 30 days


def _text(el: ElementTree.Element | None, tag: str) -> str | None:
    child = el.find(tag) if el is not None else None
    if child is not None and child.text:
        return child.text.strip()
    return None


async def lookup(
    client: httpx.AsyncClient,
    cache: ResponseCache,
    npa: str,
    nxx: str,
) -> dict:
    """Fetch LCG XML for an NPA-NXX prefix. Returns parsed dict."""
    cache_key = f"lcg:{npa}:{nxx}"
    cached = cache.get(cache_key)

    if cached is None:
        url = f"https://localcallingguide.com/xmlprefix.php?npa={npa}&nxx={nxx}&blocks=1"
        try:
            resp = await fetch(client, url)
            cached = resp.text
            cache.set(cache_key, cached, TTL_SECONDS)
        except Exception:
            logger.exception("LCG fetch failed for %s-%s", npa, nxx)
            return {"_failed": True}

    try:
        root = ElementTree.fromstring(cached)
    except ElementTree.ParseError:
        logger.error("LCG XML parse failed for %s-%s", npa, nxx)
        return {"_failed": True}

    prefix_el = root.find(".//prefixdata")
    result: dict = {}

    result["rate_center"] = _text(prefix_el, "rc")
    result["rate_center_state"] = _text(prefix_el, "region")
    result["lata"] = _text(prefix_el, "lata")

    rc_lat = _text(prefix_el, "rc-lat")
    rc_lon = _text(prefix_el, "rc-lon")
    if rc_lat and rc_lon:
        try:
            result["rate_center_coords"] = (float(rc_lat), float(rc_lon))
        except ValueError:
            pass

    result["ocn"] = _text(prefix_el, "ocn")
    result["company"] = _text(prefix_el, "company-name")
    result["switch_clli"] = _text(prefix_el, "switch")
    result["ilec_ocn"] = _text(prefix_el, "ilec-ocn")
    result["effdate"] = _text(prefix_el, "effdate")

    # Parse thousands blocks
    blocks: list[dict] = []
    for block_el in root.findall(".//block"):
        b: dict = {}
        b["block_id"] = _text(block_el, "block-id")
        b["ocn"] = _text(block_el, "npa-nxx-x-ocn")
        b["company"] = _text(block_el, "npa-nxx-x-company-name")
        b["effdate"] = _text(block_el, "npa-nxx-x-effdate")
        blocks.append(b)
    result["blocks"] = blocks

    return result
