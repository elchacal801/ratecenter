"""FCC Form 499 filer database — the corporate entity behind an FRN.

Legal name, DBAs, holding company, HQ address, and the agent for service of
process. Joins to the RMD on CORESID (the filer's FRN).

The published file is named `.xls` but is really xlsx, and openpyxl refuses a
`.xls` *path* on extension alone — it is always opened from bytes.
"""

from __future__ import annotations

import io
import logging
import re
import zipfile
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import httpx
from bs4 import BeautifulSoup

from ratecenter.bulk import LoadResult, Payload, download
from ratecenter.bulk.columns import (
    ColumnSpec,
    clean_text,
    match_columns,
    normalize_company,
    normalize_frn,
    normalize_header,
    parse_bool,
)
from ratecenter.exceptions import BulkFetchError, BulkSchemaError
from ratecenter.warehouse import Warehouse

logger = logging.getLogger(__name__)

NAME = "fcc_499"
TABLE = "form499"
PAGE_URL = "https://apps.fcc.gov/cgb/form499/499a.cfm"

SPECS = [
    ColumnSpec("filer_499_id", ("filer 499 id", "filer id", "499 id"), required=True),
    ColumnSpec("coresid", ("coresid", "cores id", "frn"), required=True),
    ColumnSpec("legal_name", ("legal name of carrier", "legal name"), required=True),
    ColumnSpec("dba", ("doing business as",)),
    ColumnSpec("holding_company", ("holding company",)),
    ColumnSpec("management_company", ("management company",)),
    ColumnSpec("principal_comm_type", ("principal comm type",)),
    ColumnSpec("usf_contributor", ("usf contributor",)),
    ColumnSpec("last_filing", ("lastfiling", "last filing")),
    ColumnSpec("hq_address", ("hq address1", "hq address")),
    ColumnSpec("hq_address2", ("hq address2",)),
    ColumnSpec("hq_city", ("hq city",)),
    ColumnSpec("hq_state", ("hq state",)),
    ColumnSpec("hq_zip", ("hq zip",)),
    ColumnSpec("dc_agent1", ("dc agent1",)),
    ColumnSpec("dc_agent2", ("dc agent2",)),
    ColumnSpec("dc_agent_address", ("dc agent address1", "dc agent address")),
    ColumnSpec("dc_agent_city", ("dc agent city",)),
    ColumnSpec("dc_agent_state", ("dc agent state",)),
    ColumnSpec("dc_agent_email", ("dc agent email",)),
    ColumnSpec("dc_agent_phone", ("dc agent telephone", "dc agent phone")),
]

# The workbook carries one TRUE/FALSE column per jurisdiction served; they are
# collapsed into a single list rather than 59 columns.
JURISDICTIONS = {
    normalize_header(name)
    for name in (
        "Alabama Alaska American_Samoa Arizona Arkansas California Colorado Connecticut "
        "Delaware District_of_Columbia Florida Georgia Guam Hawaii Idaho Illinois Indiana "
        "Iowa Johnston_Atoll Kansas Kentucky Louisiana Maine Maryland Massachusetts "
        "Michigan Midway_Atoll Minnesota Mississippi Missouri Montana Nebraska Nevada "
        "New_Hampshire New_Jersey New_Mexico New_York North_Carolina North_Dakota "
        "Northern_Mariana_Islands Ohio Oklahoma Oregon Pennsylvania Puerto_Rico "
        "Rhode_Island South_Carolina South_Dakota Tennessee Texas Utah US_Virgin_Islands "
        "Vermont Virginia Wake_Island Washington West_Virginia Wisconsin Wyoming"
    ).split()
}

COLUMNS = [
    "coresid", "filer_499_id", "legal_name", "legal_name_norm", "dba",
    "holding_company", "holding_company_norm", "management_company",
    "principal_comm_type", "usf_contributor", "last_filing",
    "hq_address", "hq_city", "hq_state", "hq_zip", "other_trade_names",
    "dc_agent", "dc_agent_address", "dc_agent_city", "dc_agent_state",
    "dc_agent_email", "dc_agent_phone", "jurisdictions", "jurisdiction_count",
    "extra", "loaded_at",
]

# apps.fcc.gov sits behind the same edge protection as www.fcc.gov. Since
# late 2026 it answers 403 to this client, and from a hosted network it
# answers 403 to a real browser as well, so no amount of looking like one is
# the fix -- and pretending to be one is not something this tool does.
REFUSED = (
    f"{PAGE_URL} refused this client (403). The FCC serves this file to a "
    "browser on an ordinary connection and not to automated clients. Open "
    "that page, save 'Excel Dump of all 499 filings', and load it with: "
    "ratecenter sync --source fcc_499 --from-file RegistrationData.xlsx"
)

_SHEET_DATE_RE = re.compile(r"([A-Za-z]{3,9})\s+(\d{4})")


async def resolve_url(client: httpx.AsyncClient) -> str:
    """Find the 'Excel Dump of all 499 filings' link on the filer page."""
    try:
        resp = await client.get(PAGE_URL, follow_redirects=True, timeout=30)
        if resp.status_code == 403:
            raise BulkFetchError(NAME, REFUSED)
        resp.raise_for_status()
    except BulkFetchError:
        raise
    except Exception as exc:
        raise BulkFetchError(NAME, f"could not load {PAGE_URL}: {exc}") from exc

    url = find_excel_link(resp.text, base_url=PAGE_URL)
    if url is None:
        raise BulkFetchError(
            NAME,
            f"no Excel dump link found on {PAGE_URL}; the page layout may have "
            "changed — check the page and update fcc_499.find_excel_link()",
        )
    logger.info("%s: resolved download URL %s", NAME, url)
    return url


def find_excel_link(html: str, *, base_url: str = PAGE_URL) -> str | None:
    from urllib.parse import urljoin

    soup = BeautifulSoup(html, "lxml")
    best: tuple[int, str] | None = None
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        text = anchor.get_text(" ", strip=True).lower()
        score = 0
        if re.search(r"\.xlsx?(\?|$)", href, re.I):
            score += 8
        if "excel" in text or "excel" in href.lower():
            score += 4
        if "dump" in text:
            score += 4
        if "499" in href or "499" in text:
            score += 1
        if score >= 5 and (best is None or score > best[0]):
            best = (score, urljoin(base_url, href))
    return best[1] if best else None


async def fetch_payload(client: httpx.AsyncClient, url: str) -> Payload:
    raw = await download(client, url, NAME)
    return Payload(url=url, content=raw, member_name="form499.xlsx", download_bytes=len(raw))


def load(wh: Warehouse, payload: Payload, *, dry_run: bool = False) -> LoadResult:
    headers, sheet_name, rows_iter = _open_workbook(payload.content)
    structural = JURISDICTIONS | {
        normalize_header(h) for h in headers if "other trade name" in normalize_header(h)
    }
    match = match_columns(headers, SPECS, dataset=NAME, ignore=structural)
    as_of = _sheet_as_of(sheet_name)

    claimed = set(match.positions.values())
    trade_name_idx = [
        i for i, h in enumerate(headers) if "other trade name" in normalize_header(h)
    ]
    jurisdiction_idx = [
        i for i, h in enumerate(headers) if normalize_header(h) in JURISDICTIONS
    ]
    extra_idx = [
        i
        for i in range(len(headers))
        if i not in claimed and i not in trade_name_idx and i not in jurisdiction_idx
    ]

    if dry_run:
        return LoadResult(0, match.matched_headers, match.unmapped, as_of)

    rows = list(
        _build_rows(headers, rows_iter, match, trade_name_idx, jurisdiction_idx, extra_idx)
    )
    count = wh.load_rows(TABLE, COLUMNS, rows)
    logger.info(
        "%s: loaded %d filers from sheet %r (%d jurisdiction columns collapsed, "
        "%d unmapped columns preserved in extra)",
        NAME,
        count,
        sheet_name,
        len(jurisdiction_idx),
        len(extra_idx),
    )
    return LoadResult(count, match.matched_headers, match.unmapped, as_of)


def _open_workbook(content: bytes) -> tuple[list[str], str, Iterator[tuple]]:
    from openpyxl import load_workbook

    if not zipfile.is_zipfile(io.BytesIO(content)):
        raise BulkFetchError(
            NAME,
            "downloaded file is not an xlsx workbook (legacy .xls binary format "
            "is not supported)",
        )
    workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    sheet = workbook[workbook.sheetnames[0]]
    rows = sheet.iter_rows(values_only=True)
    try:
        header_row = next(rows)
    except StopIteration:
        raise BulkSchemaError(NAME, "workbook is empty") from None
    headers = ["" if h is None else str(h) for h in header_row]
    return headers, str(sheet.title), rows


def _build_rows(
    headers: list[str],
    rows: Iterator[tuple],
    match: Any,
    trade_name_idx: list[int],
    jurisdiction_idx: list[int],
    extra_idx: list[int],
) -> Iterator[tuple]:
    import json

    now = datetime.now(UTC).replace(tzinfo=None)

    def value(row: tuple, name: str) -> str | None:
        idx = match.index(name)
        if idx is None or idx >= len(row):
            return None
        return clean_text(row[idx])

    for row in rows:
        if not any(cell not in (None, "") for cell in row):
            continue
        legal = value(row, "legal_name")
        holding = value(row, "holding_company")
        agent = value(row, "dc_agent2") or value(row, "dc_agent1")
        trade_names = [clean_text(row[i]) for i in trade_name_idx if i < len(row)]
        served = [
            headers[i].replace("_", " ")
            for i in jurisdiction_idx
            if i < len(row) and parse_bool(row[i])
        ]
        extra = {
            headers[i]: clean_text(row[i])
            for i in extra_idx
            if i < len(row) and clean_text(row[i]) is not None
        }
        yield (
            normalize_frn(value(row, "coresid")),
            value(row, "filer_499_id"),
            legal,
            normalize_company(legal),
            value(row, "dba"),
            holding,
            normalize_company(holding),
            value(row, "management_company"),
            value(row, "principal_comm_type"),
            value(row, "usf_contributor"),
            _parse_date(value(row, "last_filing")),
            value(row, "hq_address"),
            value(row, "hq_city"),
            value(row, "hq_state"),
            value(row, "hq_zip"),
            " | ".join(n for n in trade_names if n) or None,
            agent,
            value(row, "dc_agent_address"),
            value(row, "dc_agent_city"),
            value(row, "dc_agent_state"),
            value(row, "dc_agent_email"),
            value(row, "dc_agent_phone"),
            " | ".join(served) or None,
            len(served),
            json.dumps(extra) if extra else None,
            now,
        )


def _parse_date(raw: str | None) -> date | None:
    if not raw:
        return None
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(raw.strip(), fmt).date()
        except ValueError:
            continue
    logger.debug("%s: unparseable date %r", NAME, raw)
    return None


def _sheet_as_of(sheet_name: str) -> date | None:
    """The sheet name carries the vintage, e.g. 'Registration Data - Jul 2026'."""
    m = _SHEET_DATE_RE.search(sheet_name)
    if not m:
        return None
    for fmt in ("%b %Y", "%B %Y"):
        try:
            return datetime.strptime(f"{m.group(1)} {m.group(2)}", fmt).date()
        except ValueError:
            continue
    return None
