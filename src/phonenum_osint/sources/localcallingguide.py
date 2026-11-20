"""LocalCallingGuide prefix data — served from the local warehouse when possible.

The NANPA bulk files carry the same NPA-NXX assignment data LCG republishes, so
the warehouse answers first and the network is only consulted for prefixes the
bulk data does not cover (it lags a live prefix by days to weeks).

`lata`, `switch_clli`, and `ilec_ocn` are in neither NANPA bulk file. They are
served locally once the `lcg_prefixes` dataset has been synced, which crawls
the same upstream endpoint by area code instead of by prefix; without it they
stay None and are reported as unavailable rather than silently absent.

`rate_center_coords` is also absent from the NANPA files, but the warehouse can
hold coordinates loaded separately (see `import-coords`). When that table is
populated the geographic-inconsistency signal works fully offline; when it is
not, the field stays None and the scorer reports it as uncollected.
"""

from __future__ import annotations

import logging
from xml.etree import ElementTree

import httpx

from phonenum_osint.cache import ResponseCache
from phonenum_osint.http_client import fetch

logger = logging.getLogger(__name__)

SOURCE_NAME = "localcallingguide"
TTL_SECONDS = 30 * 24 * 3600  # 30 days

# Fields the bulk data cannot supply; kept explicit so their absence is a
# documented gap rather than a silent null.
LOCAL_UNAVAILABLE = ("lata", "switch_clli", "ilec_ocn")

# Where each of those lives in an lcg_prefixes row.
_LCG_FIELDS = {"lata": "lata", "switch_clli": "switch_clli", "ilec_ocn": "ilec_ocn"}


def _text(el: ElementTree.Element | None, tag: str) -> str | None:
    child = el.find(tag) if el is not None else None
    if child is not None and child.text:
        return child.text.strip()
    return None


def lookup_local(warehouse, npa: str, nxx: str) -> dict | None:
    """Answer a prefix lookup from the warehouse, or None if not covered."""
    prefix = warehouse.lookup_prefix(npa, nxx)
    if prefix is None:
        return None

    blocks = [
        {
            "block_id": b["block"],
            "ocn": b["ocn"],
            "company": b["company"],
            "effdate": b["date_assigned"].isoformat() if b.get("date_assigned") else None,
            "status": b.get("status"),
        }
        for b in prefix.get("blocks", [])
    ]
    assign_date = prefix.get("assign_date")

    coords = None
    try:
        coords = warehouse.rate_center_coords(
            npa, nxx, prefix.get("rate_center"), prefix.get("state")
        )
    except Exception:
        logger.exception("Rate-centre coordinate lookup failed for %s-%s", npa, nxx)

    # The crawled LCG dataset, when synced, supplies exactly the fields the
    # NANPA files do not carry.
    lcg = None
    try:
        lcg = warehouse.lookup_lcg(npa, nxx)
    except Exception:
        logger.exception("Warehouse LCG lookup failed for %s-%s", npa, nxx)
    lcg = lcg or {}

    provenance = (
        "warehouse:cnac_co_codes"
        if prefix.get("_table") == "cnac_co_codes"
        else "warehouse:co_codes+blocks"
    )
    if lcg:
        provenance += "+lcg_prefixes"

    missing = [f for f in LOCAL_UNAVAILABLE if not lcg.get(_LCG_FIELDS[f])]
    if not coords:
        missing.append("rate_center_coords")

    return {
        "rate_center": prefix.get("rate_center") or lcg.get("rate_center"),
        "rate_center_state": prefix.get("state") or lcg.get("state"),
        "rate_center_coords": coords,
        "lata": lcg.get("lata"),
        "ocn": prefix.get("ocn"),
        "company": prefix.get("company"),
        "switch_clli": lcg.get("switch_clli"),
        "ilec_ocn": lcg.get("ilec_ocn"),
        "effdate": assign_date.isoformat() if assign_date else None,
        "blocks": blocks,
        "_source_path": "warehouse",
        "_provenance": provenance,
        "_unavailable_locally": missing,
    }


async def lookup(
    client: httpx.AsyncClient,
    cache: ResponseCache,
    npa: str,
    nxx: str,
    *,
    warehouse=None,
    allow_local: bool = True,
    allow_network: bool = True,
) -> dict:
    """Fetch prefix data for an NPA-NXX. Warehouse first, network as fallback."""
    if warehouse is not None and allow_local:
        try:
            local = lookup_local(warehouse, npa, nxx)
        except Exception:
            logger.exception("Warehouse prefix lookup failed for %s-%s", npa, nxx)
            local = None
        if local is not None:
            logger.debug("LCG served from warehouse for %s-%s", npa, nxx)
            return local
        logger.info(
            "Prefix %s-%s missing from bulk data, falling back to LocalCallingGuide", npa, nxx
        )

    if not allow_network:
        return {"_failed": True, "_source_path": "none", "_reason": "offline"}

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
            return {"_failed": True, "_source_path": "network"}

    try:
        root = ElementTree.fromstring(cached)
    except ElementTree.ParseError:
        logger.error("LCG XML parse failed for %s-%s", npa, nxx)
        return {"_failed": True, "_source_path": "network"}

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
    result["_source_path"] = "network"
    result["_provenance"] = "network:localcallingguide"

    return result
