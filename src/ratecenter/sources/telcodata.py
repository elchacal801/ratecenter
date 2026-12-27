"""Thousands-block detail — warehouse first, Telcodata scrape as fallback.

Telcodata republishes the NANPA thousands-block file, so the warehouse serves
this directly and authoritatively. The scrape stays as a fallback for prefixes
the bulk data has not caught up with yet; it is rate-limited, robots-gated, and
HTML-structure-dependent, which is exactly why it is no longer the first stop.

One field is only available from the scrape: `frn`. The NANPA file carries OCN
but no FRN, so a warehouse-served block resolves its provider through the OCN
name bridge rather than the direct FRN join (see warehouse.resolve_provider).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date

import httpx
from bs4 import BeautifulSoup

from ratecenter.cache import ResponseCache
from ratecenter.exceptions import WarehouseUnavailable
from ratecenter.http_client import check_robots_txt, fetch
from ratecenter.sources.localcallingguide import why_not_online

logger = logging.getLogger(__name__)

SOURCE_NAME = "telcodata"
TTL_SECONDS = 30 * 24 * 3600  # 30 days

# Only the scrape carries these; the bulk file does not.
LOCAL_UNAVAILABLE = ("frn", "rmd_id", "block_type")


def _parse_date(s: str) -> date | None:
    """Try to parse a date string like '01/15/2020' or '2020-01-15'."""
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            from datetime import datetime as dt
            return dt.strptime(s.strip(), fmt).date()
        except ValueError:
            continue
    return None


def _normalize_type(raw: str) -> str | None:
    """Map a Telcodata carrier type to a canonical value.

    Real Telcodata values run well past the handful below — PCS, cellular
    variants, and others appear. An unmapped value is logged and returned as
    the raw uppercased string rather than becoming None: silently dropping
    unparseable data hides real carrier types from the output.
    """
    raw = (raw or "").strip().upper()
    if not raw:
        return None
    mapping = {
        "CLEC": "CLEC",
        "WIRELESS": "WIRELESS",
        "ILEC": "ILEC",
        "IPES": "IPES",
        "RESELLER": "RESELLER",
        "CAP": "CLEC",
    }
    mapped = mapping.get(raw)
    if mapped is None:
        logger.info("Telcodata: unmapped block type %r, keeping raw value", raw)
        return raw
    return mapped


def lookup_local(warehouse, npa: str, nxx: str) -> list[dict] | None:
    """Return per-block records from the warehouse, or None if not covered."""
    prefix = warehouse.lookup_prefix(npa, nxx)
    if prefix is None:
        return None
    if not prefix.get("blocks"):
        # Covered, and there is no block detail to find: the prefix is not
        # pooled, so the code holder already on the record is the whole
        # answer. That is all of Canada, the 5XX codes, and three US prefixes
        # in ten. None here would send a prefix the warehouse has answered out
        # to a scrape.
        return []

    return [
        {
            "block_id": b["block"],
            "ocn": b["ocn"],
            "company": b["company"],
            "block_type": None,
            "assign_date": b.get("date_assigned"),
            "frn": None,
            "rmd_id": None,
            "status": b.get("status"),
            "status_desc": b.get("status_desc"),
            "rate_center": b.get("rate_center"),
            "_source_path": "warehouse",
            "_provenance": "warehouse:blocks",
        }
        for b in prefix["blocks"]
    ]


async def lookup(
    client: httpx.AsyncClient,
    cache: ResponseCache,
    npa: str,
    nxx: str,
    *,
    warehouse=None,
    allow_network: bool = False,
    on_send: Callable[[bool], None] | None = None,
) -> list[dict]:
    """Block detail for NPA-NXX. Warehouse first; scraped only if allowed.

    `on_send` works as it does in localcallingguide.lookup.
    """
    if warehouse is not None:
        try:
            local = lookup_local(warehouse, npa, nxx)
        except WarehouseUnavailable:
            raise
        except Exception:
            logger.exception("Warehouse block lookup failed for %s-%s", npa, nxx)
            local = None
        if local is not None:
            logger.debug("Telcodata served from warehouse for %s-%s", npa, nxx)
            return local

    if reason := why_not_online(npa, allow_network):
        return [{"_skipped": True, "_source_path": "none", "_reason": reason}]
    logger.info("Prefix %s-%s is not in the database; asking Telcodata", npa, nxx)

    cache_key = f"telcodata:{npa}:{nxx}"
    cached = cache.get(cache_key)
    if cached is not None and on_send:
        on_send(True)

    if cached is None:
        url = f"https://www.telcodata.us/search-area-code-exchange-detail?npa={npa}&exchange={nxx}"
        try:
            if not await check_robots_txt(client, url):
                logger.warning("Telcodata blocked by robots.txt for %s-%s", npa, nxx)
                return [{"_blocked": True}]
            if on_send:
                on_send(False)
            resp = await fetch(client, url)
            cached = resp.text
            cache.set(cache_key, cached, TTL_SECONDS)
        except Exception:
            logger.exception("Telcodata fetch failed for %s-%s", npa, nxx)
            return [{"_failed": True}]

    blocks: list[dict] = []
    try:
        soup = BeautifulSoup(cached, "lxml")
        # Find the main data table
        tables = soup.find_all("table")
        for table in tables:
            rows = table.find_all("tr")
            if not rows:
                continue
            headers = [th.get_text(strip=True).lower() for th in rows[0].find_all(["th", "td"])]
            if "ocn" not in " ".join(headers) and "company" not in " ".join(headers):
                continue

            for row in rows[1:]:
                cells = [td.get_text(strip=True) for td in row.find_all("td")]
                if len(cells) < 4:
                    continue
                block: dict = {}
                for i, header in enumerate(headers):
                    if i >= len(cells):
                        break
                    val = cells[i]
                    if "ocn" in header and "frn" not in header:
                        block["ocn"] = val
                    elif "frn" in header:
                        block["frn"] = val
                    elif "rmd" in header:
                        block["rmd_id"] = val
                    elif "company" in header or "name" in header:
                        block["company"] = val
                    elif "type" in header or "prefix" in header:
                        block["block_type"] = _normalize_type(val)
                    elif "date" in header or "assign" in header:
                        block["assign_date"] = _parse_date(val)
                    elif "block" in header or "thousand" in header or "x" == header:
                        block["block_id"] = val
                if block:
                    block["_source_path"] = "network"
                    block["_provenance"] = "network:telcodata"
                    blocks.append(block)
    except Exception:
        logger.exception("Telcodata parse failed for %s-%s", npa, nxx)
        return [{"_failed": True}]

    return blocks
