"""Telcodata.us HTML scrape — free, NPA-NXX level, thousands-block detail."""

from __future__ import annotations

import logging
from datetime import date

from bs4 import BeautifulSoup

from phonenum_osint.cache import ResponseCache
from phonenum_osint.http_client import fetch_with_robots_check

import httpx

logger = logging.getLogger(__name__)

SOURCE_NAME = "telcodata"
TTL_SECONDS = 30 * 24 * 3600  # 30 days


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
    raw = raw.strip().upper()
    mapping = {
        "CLEC": "CLEC",
        "WIRELESS": "WIRELESS",
        "ILEC": "ILEC",
        "IPES": "IPES",
        "RESELLER": "RESELLER",
        "CAP": "CLEC",
    }
    return mapping.get(raw)


async def lookup(
    client: httpx.AsyncClient,
    cache: ResponseCache,
    npa: str,
    nxx: str,
) -> list[dict]:
    """Fetch Telcodata page for NPA-NXX. Returns list of block dicts."""
    cache_key = f"telcodata:{npa}:{nxx}"
    cached = cache.get(cache_key)

    if cached is None:
        url = f"https://www.telcodata.us/search-area-code-exchange-detail?npa={npa}&exchange={nxx}"
        try:
            resp = await fetch_with_robots_check(client, url)
            if resp is None:
                logger.warning("Telcodata blocked by robots.txt for %s-%s", npa, nxx)
                return [{"_blocked": True}]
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
                    blocks.append(block)
    except Exception:
        logger.exception("Telcodata parse failed for %s-%s", npa, nxx)
        return [{"_failed": True}]

    return blocks
