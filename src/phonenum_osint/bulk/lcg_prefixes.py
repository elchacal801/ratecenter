"""LocalCallingGuide prefix data, crawled in bulk into the warehouse.

This is the source that closes the two remaining gaps in the local data. LATA
is published in neither NANPA bulk file, and neither carries rate-centre
coordinates, so both were per-prefix network lookups or nothing at all. LCG
publishes both, for every prefix, through a query interface it offers for
programmatic use -- the same `xmlprefix.php` endpoint `sources/localcallingguide`
already calls one prefix at a time.

The crawl is by area code, not by prefix. Omitting `nxx` returns every prefix
in the NPA in one response, which turns what would be ~205,000 requests into
roughly 350. That distinction is the whole reason this is a reasonable thing to
run at all.

LCG is a free service run for the community, so this is deliberately slow and
deliberately infrequent:

* one request at a time, never concurrent
* a delay between requests (`REQUEST_DELAY`), so a full crawl takes ~10 minutes
* robots.txt is checked before the first request and honoured
* LERG data changes slowly, so a monthly schedule is plenty -- there is no
  reason to run this nightly

The XML element names parsed here are the ones the live endpoint returns for a
single-prefix query, which the per-prefix source has been reading all along.
Anything unrecognised is logged rather than dropped.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, date, datetime
from xml.etree import ElementTree

import httpx

from phonenum_osint.bulk import LoadResult, Payload
from phonenum_osint.exceptions import BulkFetchError, BulkSchemaError
from phonenum_osint.http_client import fetch, fetch_with_robots_check

logger = logging.getLogger(__name__)

NAME = "lcg_prefixes"
TABLE = "lcg_prefixes"

BASE = "https://localcallingguide.com"
XML_URL = f"{BASE}/xmlprefix.php"
NPA_LIST_URL = f"{BASE}/lca_listnpa.php"

# Seconds between requests. Slow on purpose: this hits a free community service
# a few hundred times, and finishing ten minutes sooner is worth nothing.
REQUEST_DELAY = 1.5

# The NPA index is split into these pages.
NPA_LIST_SECTIONS = tuple(range(1, 9))

# Documents are concatenated with this so the payload stays one hashable blob
# while remaining splittable for parsing.
SEPARATOR = b"\n<!--lcg-npa-boundary-->\n"

_NPA_RE = re.compile(r"\b([2-9]\d{2})\b")


def _text(el: ElementTree.Element | None, tag: str) -> str | None:
    child = el.find(tag) if el is not None else None
    if child is not None and child.text and child.text.strip():
        return child.text.strip()
    return None


def _date(raw: str | None) -> date | None:
    if not raw:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    logger.info("%s: unparsed effective date %r", NAME, raw)
    return None


def _float(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        logger.info("%s: unparsed coordinate %r", NAME, raw)
        return None


async def resolve_url(client: httpx.AsyncClient) -> str:
    """The endpoint this dataset crawls. Recorded in sync_log as provenance."""
    return XML_URL


async def discover_npas(client: httpx.AsyncClient) -> list[str]:
    """Every area code LCG lists, read from its own index pages."""
    found: set[str] = set()
    for section in NPA_LIST_SECTIONS:
        url = f"{NPA_LIST_URL}?section={section}"
        resp = await fetch_with_robots_check(client, url)
        if resp is None:
            raise BulkFetchError(NAME, f"robots.txt disallows {url}")
        # The index is a table of area codes; the page also contains the
        # section ranges themselves ("200-299"), which are not area codes, so
        # only cells that stand alone as a three-digit code are taken.
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(resp.text, "lxml")
        for cell in soup.find_all(["td", "th"]):
            text = cell.get_text(strip=True)
            if len(text) == 3 and _NPA_RE.fullmatch(text):
                found.add(text)
        await asyncio.sleep(REQUEST_DELAY)

    if not found:
        raise BulkSchemaError(
            NAME,
            "no area codes found in the LCG index; the page layout has changed",
        )
    logger.info("%s: %d area codes to crawl", NAME, len(found))
    return sorted(found)


async def fetch_payload(client: httpx.AsyncClient, url: str) -> Payload:
    """Crawl every area code and return the concatenated XML.

    One request per NPA, sequential, spaced. A single NPA failing is recorded
    and skipped rather than aborting a crawl that has already been polite about
    three hundred other requests.
    """
    npas = await discover_npas(client)
    documents: list[bytes] = []
    failed: list[str] = []
    downloaded = 0

    for index, npa in enumerate(npas, start=1):
        target = f"{url}?npa={npa}&blocks=1"
        try:
            resp = await fetch(client, target)
            documents.append(resp.content)
            downloaded += len(resp.content)
        except Exception as exc:
            logger.warning("%s: NPA %s failed (%s), continuing", NAME, npa, exc)
            failed.append(npa)
        if index % 50 == 0:
            logger.info("%s: %d/%d area codes fetched", NAME, index, len(npas))
        await asyncio.sleep(REQUEST_DELAY)

    if not documents:
        raise BulkFetchError(NAME, "every area code request failed")
    if failed:
        logger.warning(
            "%s: %d of %d area codes failed: %s",
            NAME, len(failed), len(npas), ", ".join(failed[:10]),
        )
    return Payload(url=url, content=SEPARATOR.join(documents), download_bytes=downloaded)


def parse(content: bytes) -> list[tuple]:
    """Rows for the warehouse, one per prefix, from concatenated XML."""
    rows: list[tuple] = []
    now = datetime.now(UTC).replace(tzinfo=None)
    unparsed = 0

    for document in content.split(SEPARATOR):
        if not document.strip():
            continue
        try:
            root = ElementTree.fromstring(document)
        except ElementTree.ParseError as exc:
            # A truncated response must not be mistaken for an empty NPA.
            logger.warning("%s: unparsable XML document skipped (%s)", NAME, exc)
            unparsed += 1
            continue

        for entry in root.iter("prefixdata"):
            npa, nxx = _text(entry, "npa"), _text(entry, "nxx")
            if not (npa and nxx):
                logger.info("%s: prefixdata entry without npa/nxx, skipped", NAME)
                continue
            rows.append((
                npa,
                nxx,
                _text(entry, "rc"),
                _text(entry, "region"),
                _text(entry, "lata"),
                _float(_text(entry, "rc-lat")),
                _float(_text(entry, "rc-lon")),
                _text(entry, "ocn"),
                _text(entry, "company-name"),
                _text(entry, "switch"),
                _text(entry, "ilec-ocn"),
                _date(_text(entry, "effdate")),
                now,
            ))

    if unparsed:
        logger.warning("%s: %d document(s) could not be parsed", NAME, unparsed)
    if not rows:
        raise BulkSchemaError(NAME, "no prefix records found in the crawled XML")
    return rows


COLUMNS = [
    "npa", "nxx", "rate_center", "state", "lata", "latitude", "longitude",
    "ocn", "company", "switch_clli", "ilec_ocn", "effective_date", "loaded_at",
]


def load(wh, payload: Payload, *, dry_run: bool = False) -> LoadResult:
    rows = parse(payload.content)
    if dry_run:
        return LoadResult(row_count=len(rows), column_map=dict.fromkeys(COLUMNS, "xml"))
    count = wh.load_rows(TABLE, COLUMNS, rows)
    wh.rebuild_lcg_coords()
    logger.info("%s: loaded %d prefixes", NAME, count)
    return LoadResult(row_count=count, column_map=dict.fromkeys(COLUMNS, "xml"))
