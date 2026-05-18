"""RoboKiller HTML scrape — per-number spam reputation, no auth."""

from __future__ import annotations

import logging
import re
from datetime import date, datetime

from bs4 import BeautifulSoup

from phonenum_osint.http_client import fetch_with_robots_check

import httpx

logger = logging.getLogger(__name__)

SOURCE_NAME = "robokiller"


def _parse_int(s: str) -> int | None:
    nums = re.sub(r"[^\d]", "", s)
    return int(nums) if nums else None


def _parse_date_text(s: str) -> date | None:
    """Parse dates like 'Aug 15, 2024' or '2024-08-15'."""
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(s.strip(), fmt).date()
        except ValueError:
            continue
    return None


async def lookup(client: httpx.AsyncClient, npa: str, nxx: str, xxxx: str) -> dict:
    """Fetch RoboKiller page for a phone number. Returns parsed dict."""
    url = f"https://lookup.robokiller.com/p/{npa}-{nxx}-{xxxx}"

    try:
        resp = await fetch_with_robots_check(client, url)
        if resp is None:
            logger.warning("RoboKiller blocked by robots.txt")
            return {"_blocked": True}
    except Exception:
        logger.exception("RoboKiller fetch failed for %s-%s-%s", npa, nxx, xxxx)
        return {"_failed": True}

    result: dict = {}
    try:
        soup = BeautifulSoup(resp.text, "lxml")
        text = soup.get_text(" ", strip=True)

        # Look for total calls
        calls_match = re.search(r"([\d,]+)\s*(?:total\s*)?(?:calls|times?\s*called)", text, re.I)
        if calls_match:
            result["spam_total_calls"] = _parse_int(calls_match.group(1))

        # Look for user reports
        reports_match = re.search(r"([\d,]+)\s*(?:user\s*)?reports?", text, re.I)
        if reports_match:
            result["spam_user_reports"] = _parse_int(reports_match.group(1))

        # Look for last seen / last call date
        last_match = re.search(
            r"(?:last\s*(?:called|seen|reported|activity))[:\s]*([A-Za-z]+\s+\d{1,2},?\s+\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4})",
            text,
            re.I,
        )
        if last_match:
            result["spam_last_seen"] = _parse_date_text(last_match.group(1))

        # Reputation
        text_lower = text.lower()
        if any(w in text_lower for w in ["spam", "scam", "robocall", "negative", "dangerous", "block"]):
            result["spam_reputation"] = "negative"
        elif any(w in text_lower for w in ["safe", "positive", "legitimate"]):
            result["spam_reputation"] = "positive"
        elif any(w in text_lower for w in ["neutral", "unknown caller"]):
            result["spam_reputation"] = "neutral"
        else:
            result["spam_reputation"] = "unknown"

    except Exception:
        logger.exception("RoboKiller parse failed for %s-%s-%s", npa, nxx, xxxx)
        return {"_failed": True}

    return result
