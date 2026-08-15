"""NANPA CO code assignments — NPA-NXX level, with the assignment date.

Tab-delimited, and the most irregular of the four files:

* the header row carries 12 fields but every data row carries 11 — the extra
  header is a `File Updated MM/DD/YYYY` stamp, whose *name* changes daily. It
  is read as the dataset's as-of date instead of a column.
* headers are space-padded (`'OCN '`, `'AssignDate   '`).
* company values are quote-wrapped inside tab fields, with padding after the
  closing quote, so quote handling is disabled and the quotes are stripped in
  SQL.
* AssignDate is blank on ~59% of rows — NANPA only populates it from Jan 2001
  forward, which bounds any recency signal built on it.
"""

from __future__ import annotations

import logging
import re
import tempfile
from datetime import date, datetime
from pathlib import Path

import httpx

from phonenum_osint.bulk import LoadResult, Payload, download, extract_single_member
from phonenum_osint.bulk.columns import (
    ColumnSpec,
    match_columns,
    sql_bool,
    sql_company_norm,
    sql_date,
    sql_ocn,
    sql_text,
)
from phonenum_osint.warehouse import Warehouse

logger = logging.getLogger(__name__)

NAME = "nanpa_cocodes"
TABLE = "co_codes"
URL = "https://reports.nanpa.com/public/CoCodeAssignment_Utilized_AllStates_Public.zip"
DELIMITER = "\t"

SPECS = [
    ColumnSpec("state", ("state",), required=True),
    ColumnSpec("npa_nxx", ("npa-nxx", "npa nxx"), required=True),
    ColumnSpec("ocn", ("ocn",), required=True),
    ColumnSpec("company", ("company",), required=True),
    ColumnSpec("rate_center", ("ratecenter", "rate center")),
    ColumnSpec("effective_date", ("effectivedate", "effective date")),
    ColumnSpec("use_code", ("use",)),
    ColumnSpec("assign_date", ("assigndate", "assign date")),
    ColumnSpec("initial_growth", ("initial/growth", "initial growth")),
    ColumnSpec("pooled_code", ("pooled",)),
    ColumnSpec("in_service", ("in service",)),
]

_AS_OF_RE = re.compile(r"(\d{1,2}/\d{1,2}/\d{4})")


async def resolve_url(client: httpx.AsyncClient) -> str:
    return URL


async def fetch_payload(client: httpx.AsyncClient, url: str) -> Payload:
    raw = await download(client, url, NAME)
    member, content = extract_single_member(raw, NAME)
    return Payload(url=url, content=content, member_name=member, download_bytes=len(raw))


def load(wh: Warehouse, payload: Payload, *, dry_run: bool = False) -> LoadResult:
    header_line, field_count = _peek(payload.content)
    headers = [h.strip() for h in header_line.split(DELIMITER)]
    as_of = _extract_as_of(headers)

    # The trailing stamp column has no data; matching against it would let a
    # real column bind to it. Drop it before matching.
    if len(headers) > field_count:
        logger.info(
            "%s: header has %d fields but rows have %d; treating trailing header(s) "
            "as a file stamp: %r",
            NAME,
            len(headers),
            field_count,
            headers[field_count:],
        )
        headers = headers[:field_count]

    match = match_columns(headers, SPECS, dataset=NAME)

    def col(name: str) -> str:
        idx = match.index(name)
        return f"col{idx}" if idx is not None else "NULL"

    npa_nxx = sql_text(col("npa_nxx"))
    exprs = {
        "npa": f"regexp_extract({npa_nxx}, '^([0-9]{{3}})', 1)",
        "nxx": f"regexp_extract({npa_nxx}, '^[0-9]{{3}}[^0-9]([0-9]{{3}})', 1)",
        "npa_nxx": npa_nxx,
        "ocn": sql_ocn(col("ocn")),
        "company": sql_text(col("company")),
        "company_norm": sql_company_norm(col("company")),
        "rate_center": sql_text(col("rate_center")),
        "state": sql_text(col("state")),
        "use_code": f"upper({sql_text(col('use_code'))})",
        "effective_date": sql_date(col("effective_date")),
        "assign_date": sql_date(col("assign_date")),
        "initial_growth": f"upper({sql_text(col('initial_growth'))})",
        "pooled_code": sql_bool(col("pooled_code")),
        "in_service": sql_bool(col("in_service")),
        "loaded_at": "current_timestamp::TIMESTAMP",
    }

    if dry_run:
        return LoadResult(0, match.matched_headers, match.unmapped, as_of)

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / (payload.member_name or "cocodes.txt")
        path.write_bytes(payload.content)
        rows = wh.load_delimited(
            TABLE,
            path,
            exprs,
            field_count=field_count,
            delimiter=DELIMITER,
            quote="",
        )

    missing_assign = wh.con.execute(
        f"SELECT count(*) FROM {TABLE} WHERE assign_date IS NULL"
    ).fetchone()[0]
    if missing_assign:
        logger.info(
            "%s: %d of %d rows have no AssignDate (NANPA populates it from 2001 forward)",
            NAME,
            missing_assign,
            rows,
        )
    return LoadResult(rows, match.matched_headers, match.unmapped, as_of)


def _peek(content: bytes) -> tuple[str, int]:
    text = content[:65536].decode("latin-1")
    lines = text.splitlines()
    if len(lines) < 2:
        from phonenum_osint.exceptions import BulkSchemaError

        raise BulkSchemaError(NAME, "file has no data rows")
    return lines[0], len(lines[1].split(DELIMITER))


def _extract_as_of(headers: list[str]) -> date | None:
    """Pull the publication date out of the `File Updated MM/DD/YYYY` header."""
    for header in headers:
        if "file updated" in header.lower():
            m = _AS_OF_RE.search(header)
            if m:
                try:
                    return datetime.strptime(m.group(1), "%m/%d/%Y").date()
                except ValueError:
                    logger.warning("%s: unparseable file-updated stamp: %r", NAME, header)
    return None
