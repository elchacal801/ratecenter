"""FCC Robocall Mitigation Database — every provider carrying voice traffic.

The export comes from the FCC's ServiceNow instance, which is where the
database lives and where the welcome page's own download link goes. The
welcome page on www.fcc.gov is kept as a fallback but cannot be relied on: it
sits behind bot protection that answers any automated client with 403,
regardless of User-Agent, so resolving the link through it fails where
downloading the file directly succeeds.

Note what this export does *not* contain, despite common belief: there is no
OCN column and no "robocall-related government action" field. The join key is
FRN, the corporate-graph text is the DBA history, and the call-chain role
arrives as three separate Yes/No columns.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import tempfile
from pathlib import Path
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from ratecenter.bulk import LoadResult, Payload, download
from ratecenter.bulk.columns import (
    ColumnSpec,
    match_columns,
    sql_bool,
    sql_company_norm,
    sql_date,
    sql_frn,
    sql_text,
)
from ratecenter.exceptions import BulkFetchError, BulkSchemaError
from ratecenter.warehouse import Warehouse

logger = logging.getLogger(__name__)

NAME = "fcc_rmd"
TABLE = "rmd_filings"
PAGE_URL = "https://www.fcc.gov/robocall-mitigation-database"
# The endpoint the welcome page's "Download Database" link points at, on the
# ServiceNow instance that hosts the database itself. Reachable by ordinary
# clients, which www.fcc.gov is not.
EXPORT_URL = (
    "https://fccprod.servicenowservices.com/api/x_g_fmc_rmd/rmd/csv_download"
)
DELIMITER = ","

SPECS = [
    ColumnSpec("filing_id", ("number", "rmd id", "filing id"), required=True),
    ColumnSpec("frn", ("frn",), required=True, exclude=("other",)),
    ColumnSpec("business_name", ("business name", "company name"), required=True),
    ColumnSpec("business_address", ("business address",), exclude=("contact",)),
    ColumnSpec("foreign_provider", ("foreign voice provider", "foreign")),
    ColumnSpec("country", ("country",), exclude=("contact",)),
    ColumnSpec("other_frns", ("other frns", "other frn")),
    ColumnSpec("other_dba_names", ("other dba",)),
    ColumnSpec("previous_dba_names", ("previous dba",)),
    ColumnSpec("implementation", ("implementation",)),
    ColumnSpec("role_voice_service", ("voice service provider choice", "voice service")),
    ColumnSpec("role_gateway", ("gateway provider choice", "gateway")),
    ColumnSpec("role_intermediate", ("intermediate provider choice", "intermediate")),
    ColumnSpec("contact_name", ("robocall mitigation contact name", "contact name")),
    ColumnSpec("contact_title", ("contact title",)),
    ColumnSpec("contact_department", ("contact department",)),
    ColumnSpec("contact_address", ("contact business address",)),
    ColumnSpec("contact_country", ("contact country",)),
    ColumnSpec("contact_phone", ("contact telephone", "contact phone"), exclude=("extension",)),
    ColumnSpec("filing_url", ("filing url", "url")),
    ColumnSpec("last_updated", ("last updated",)),
    ColumnSpec("last_recertified", ("last recertified",)),
]


async def resolve_url(client: httpx.AsyncClient) -> str:
    """Where the export is served from, confirmed to answer before it is used.

    The database itself is hosted on the FCC's ServiceNow instance, and its
    export endpoint is what the welcome page's "Download Database" link points
    at. Going through the welcome page first turns a working download into a
    failure: www.fcc.gov answers automated clients with 403 whatever
    User-Agent they send, while the ServiceNow host serves the CSV without
    complaint. The page is still tried as a fallback, in case the endpoint
    moves and the link is updated before this module is.
    """
    try:
        resp = await client.head(EXPORT_URL, follow_redirects=True, timeout=30)
        resp.raise_for_status()
        logger.info("%s: export endpoint answered %s", NAME, resp.status_code)
        return EXPORT_URL
    except Exception as exc:
        endpoint_error = exc
        logger.warning(
            "%s: export endpoint %s did not answer (%s), falling back to the "
            "welcome page", NAME, EXPORT_URL, exc,
        )

    try:
        resp = await client.get(PAGE_URL, follow_redirects=True, timeout=30)
        resp.raise_for_status()
    except Exception as exc:
        raise BulkFetchError(
            NAME,
            f"neither the export endpoint nor the welcome page could be "
            f"reached: {EXPORT_URL} gave {endpoint_error}, {PAGE_URL} gave "
            f"{exc}. A copy downloaded by hand can be loaded with "
            f"`sync --source fcc_rmd --from-file <path>`.",
        ) from exc

    url = find_csv_link(resp.text, base_url=PAGE_URL)
    if url is None:
        raise BulkFetchError(
            NAME,
            f"no CSV download link found on {PAGE_URL}; the page layout may have "
            "changed — check the page and update fcc_rmd.find_csv_link()",
        )
    logger.info("%s: resolved download URL %s", NAME, url)
    return url


def find_csv_link(html: str, *, base_url: str = PAGE_URL) -> str | None:
    """Score anchors on the welcome page and return the best CSV candidate."""
    soup = BeautifulSoup(html, "lxml")
    best: tuple[int, str] | None = None
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        text = anchor.get_text(" ", strip=True).lower()
        score = 0
        if re.search(r"\.csv(\?|$)", href, re.I):
            score += 10
        if "csv" in href.lower():
            score += 4
        if "csv" in text:
            score += 3
        if any(word in text for word in ("download", "export", "database")):
            score += 2
        if "rmd" in href.lower() or "robocall" in href.lower():
            score += 2
        if score >= 5 and (best is None or score > best[0]):
            best = (score, urljoin(base_url, href))
    return best[1] if best else None


async def fetch_payload(client: httpx.AsyncClient, url: str) -> Payload:
    raw = await download(client, url, NAME)
    return Payload(url=url, content=raw, member_name="rmd.csv", download_bytes=len(raw))


def load(wh: Warehouse, payload: Payload, *, dry_run: bool = False) -> LoadResult:
    headers = _read_header(payload.content)
    match = match_columns(headers, SPECS, dataset=NAME)

    def col(name: str) -> str:
        idx = match.index(name)
        return f"col{idx}" if idx is not None else "NULL"

    claimed = set(match.positions.values())
    extra_pairs = [
        f"'{headers[i].replace(chr(39), '')}', col{i}"
        for i in range(len(headers))
        if i not in claimed
    ]
    extra = f"to_json(struct_pack({', '.join(_struct_args(headers, claimed))}))" if extra_pairs else "NULL"

    exprs = {
        "filing_id": sql_text(col("filing_id")),
        "frn": sql_frn(col("frn")),
        "business_name": sql_text(col("business_name")),
        "business_name_norm": sql_company_norm(col("business_name")),
        "business_address": sql_text(col("business_address")),
        # Tri-state: Yes / No / N/A. Coercing to boolean would turn "unknown"
        # into "domestic", which is exactly backwards for a fraud signal.
        "foreign_provider": sql_text(col("foreign_provider")),
        "country": sql_text(col("country")),
        "other_frns_raw": sql_text(col("other_frns")),
        "other_dba_names": sql_text(col("other_dba_names")),
        "previous_dba_names": sql_text(col("previous_dba_names")),
        "implementation": sql_text(col("implementation")),
        "role_voice_service": sql_bool(col("role_voice_service")),
        "role_gateway": sql_bool(col("role_gateway")),
        "role_intermediate": sql_bool(col("role_intermediate")),
        "contact_name": sql_text(col("contact_name")),
        "contact_title": sql_text(col("contact_title")),
        "contact_department": sql_text(col("contact_department")),
        "contact_address": sql_text(col("contact_address")),
        "contact_country": sql_text(col("contact_country")),
        "contact_phone": sql_text(col("contact_phone")),
        "filing_url": sql_text(col("filing_url")),
        "last_updated": sql_date(col("last_updated")),
        "last_recertified": sql_date(col("last_recertified")),
        "extra": extra,
        "loaded_at": "current_timestamp::TIMESTAMP",
    }

    if dry_run:
        return LoadResult(0, match.matched_headers, match.unmapped)

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "rmd.csv"
        path.write_bytes(payload.content)
        rows = wh.load_delimited(
            TABLE,
            path,
            exprs,
            field_count=len(headers),
            delimiter=DELIMITER,
        )

    exploded = wh.rebuild_rmd_frn()
    names = wh.rebuild_rmd_names()
    logger.info(
        "%s: %d filings, %d FRN links, %d other names", NAME, rows, exploded, names
    )

    # Record who was in this export. A provider removed by the FCC simply stops
    # appearing, and comparing consecutive exports is the only machine-readable
    # way to see that -- the removal orders themselves are PDF appendices.
    snapshot = wh.record_rmd_snapshot(
        content_hash=payload.content_hash, source_as_of=None
    )
    if snapshot.get("removed"):
        logger.warning(
            "%s: %d provider(s) have disappeared since the previous export",
            NAME, len(snapshot["removed"]),
        )

    return LoadResult(rows, match.matched_headers, match.unmapped)


def _struct_args(headers: list[str], claimed: set[int]) -> list[str]:
    args = []
    for i, header in enumerate(headers):
        if i in claimed:
            continue
        safe = re.sub(r"[^A-Za-z0-9_]", "_", header) or f"col{i}"
        args.append(f"{safe} := col{i}")
    return args


def _read_header(content: bytes) -> list[str]:
    text = content[:131072].decode("utf-8-sig", errors="replace")
    try:
        return next(csv.reader(io.StringIO(text)))
    except StopIteration:
        raise BulkSchemaError(NAME, "file is empty") from None
