"""Web search fallback — best-effort business listing surface via DuckDuckGo HTML."""

from __future__ import annotations

import logging
import re

from bs4 import BeautifulSoup

from phonenum_osint.http_client import fetch
from phonenum_osint.models import BusinessListing

import httpx

logger = logging.getLogger(__name__)

SOURCE_NAME = "web_search"


async def lookup(client: httpx.AsyncClient, e164: str, formatted: str) -> list[BusinessListing]:
    """Search for a phone number and extract business listings from results."""
    # Use DuckDuckGo HTML lite
    query = f'"{formatted}"'
    url = "https://html.duckduckgo.com/html/"

    try:
        resp = await fetch(client, url, params={"q": query})
    except Exception:
        logger.exception("Web search failed for %s", e164)
        return []

    listings: list[BusinessListing] = []
    try:
        soup = BeautifulSoup(resp.text, "lxml")
        results = soup.find_all("div", class_="result") or soup.find_all("div", class_="links_main")

        for result_div in results[:5]:
            title_el = result_div.find("a", class_="result__a") or result_div.find("a")
            snippet_el = result_div.find("a", class_="result__snippet") or result_div.find(
                class_="result__snippet"
            )

            if not title_el:
                continue

            title = title_el.get_text(strip=True)
            href = title_el.get("href", "")
            snippet = snippet_el.get_text(strip=True) if snippet_el else ""

            # Skip generic phone lookup sites
            skip_domains = [
                "whitepages", "truecaller", "spokeo", "beenverified",
                "fastpeoplesearch", "robokiller", "nomorobo", "800notes",
                "whocalledme", "callercomplaints", "yellowpages.com/phone",
            ]
            if any(d in href.lower() for d in skip_domains):
                continue

            # Heuristic: if the title doesn't look like a generic lookup result,
            # treat it as a potential business listing
            if title and not re.search(r"who\s*(called|is)|phone\s*lookup|reverse", title, re.I):
                # Try to extract address from snippet
                addr_match = re.search(
                    r"\d+\s+[\w\s]+(?:St|Ave|Blvd|Dr|Rd|Ln|Way|Ct|Pl|Hwy|Pike|Pkwy)[.,]?\s*[\w\s]*,?\s*[A-Z]{2}\s*\d{5}",
                    snippet,
                )
                address = addr_match.group(0).strip() if addr_match else None

                listings.append(
                    BusinessListing(
                        name=title[:200],
                        address=address,
                        source_url=href if href.startswith("http") else None,
                    )
                )

            if len(listings) >= 3:
                break

    except Exception:
        logger.exception("Web search parse failed for %s", e164)

    return listings
