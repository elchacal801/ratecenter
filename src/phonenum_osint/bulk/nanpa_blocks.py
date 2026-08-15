"""NANPA thousands-block assignments — every block in the country.

The authoritative source behind the Telcodata scrape: one comma-delimited
file, ~1.4M rows, covering NPA-NXX-X assignment, status, rate center, and OCN.
"""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path

import httpx

from phonenum_osint.bulk import LoadResult, Payload, download, extract_single_member
from phonenum_osint.bulk.columns import (
    ColumnSpec,
    match_columns,
    sql_company_norm,
    sql_date,
    sql_ocn,
    sql_text,
)
from phonenum_osint.warehouse import BLOCK_STATUS, Warehouse

logger = logging.getLogger(__name__)

NAME = "nanpa_blocks"
TABLE = "blocks"
URL = "https://reports.nanpa.com/public/ThousandsBlockAssignment_All_Augmented.zip"
DELIMITER = ","

SPECS = [
    ColumnSpec("region", ("region",)),
    ColumnSpec("state", ("state",), required=True),
    ColumnSpec("npa", ("npa",), required=True),
    ColumnSpec("nxx", ("nxx",), required=True),
    ColumnSpec("block", ("x", "block id", "thousands"), required=True),
    ColumnSpec("status", ("status",), required=True),
    ColumnSpec("code_holder", ("code holder",)),
    ColumnSpec("contaminated", ("contaminated (y or n)", "contaminated"), exclude=("tns",)),
    ColumnSpec("contaminated_tns", ("contaminated tns", "not available for assignment")),
    ColumnSpec("rate_center", ("rate center", "ratecenter")),
    ColumnSpec("block_effective_date", ("block effective date", "effective date")),
    ColumnSpec("block_available_date", ("block available date", "available date")),
    ColumnSpec("company", ("assigned to", "block assignee")),
    ColumnSpec("ocn", ("ocn",), required=True),
    ColumnSpec("date_assigned", ("date assigned", "assign date")),
]


async def resolve_url(client: httpx.AsyncClient) -> str:
    return URL


async def fetch_payload(client: httpx.AsyncClient, url: str) -> Payload:
    raw = await download(client, url, NAME)
    member, content = extract_single_member(raw, NAME)
    return Payload(url=url, content=content, member_name=member, download_bytes=len(raw))


def load(wh: Warehouse, payload: Payload, *, dry_run: bool = False) -> LoadResult:
    header_line, field_count = _peek(payload.content)
    headers = _split_csv_header(header_line)
    match = match_columns(headers, SPECS, dataset=NAME)

    def col(name: str) -> str:
        idx = match.index(name)
        return f"col{idx}" if idx is not None else "NULL"

    status = f"upper({sql_text(col('status'))})"
    status_desc = "CASE " + " ".join(
        f"WHEN {status} = '{code}' THEN '{desc}'" for code, desc in BLOCK_STATUS.items()
    ) + " ELSE NULL END"

    exprs = {
        "npa": sql_text(col("npa")),
        "nxx": sql_text(col("nxx")),
        "block": sql_text(col("block")),
        "npa_nxx_x": (
            f"concat_ws('-', {sql_text(col('npa'))}, {sql_text(col('nxx'))}, "
            f"{sql_text(col('block'))})"
        ),
        "status": status,
        "status_desc": status_desc,
        "ocn": sql_ocn(col("ocn")),
        "company": sql_text(col("company")),
        "company_norm": sql_company_norm(col("company")),
        "code_holder": sql_text(col("code_holder")),
        # Mixed-case y/n appears in the real file; fold it or you get four values.
        "contaminated": f"upper({sql_text(col('contaminated'))})",
        "contaminated_tns": sql_text(col("contaminated_tns")),
        "rate_center": sql_text(col("rate_center")),
        "state": sql_text(col("state")),
        "region": sql_text(col("region")),
        "block_effective_date": sql_date(col("block_effective_date")),
        "block_available_date": sql_date(col("block_available_date")),
        "date_assigned": sql_date(col("date_assigned")),
        "loaded_at": "current_timestamp::TIMESTAMP",
    }

    if dry_run:
        return LoadResult(0, match.matched_headers, match.unmapped)

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / (payload.member_name or "blocks.txt")
        path.write_bytes(payload.content)
        rows = wh.load_delimited(
            TABLE,
            path,
            exprs,
            field_count=field_count,
            delimiter=DELIMITER,
        )

    _warn_on_malformed(wh)
    return LoadResult(rows, match.matched_headers, match.unmapped)


def _peek(content: bytes) -> tuple[str, int]:
    """Read the header line and the field count of the first data row."""
    text = content[:65536].decode("latin-1")
    lines = text.splitlines()
    if len(lines) < 2:
        from phonenum_osint.exceptions import BulkSchemaError

        raise BulkSchemaError(NAME, "file has no data rows")
    return lines[0], len(_split_csv_header(lines[1]))


def _split_csv_header(line: str) -> list[str]:
    import csv
    import io as _io

    return next(csv.reader(_io.StringIO(line)))


def _warn_on_malformed(wh: Warehouse) -> None:
    bad = wh.con.execute(
        f"""
        SELECT count(*) FROM {TABLE}
        WHERE npa IS NULL OR nxx IS NULL OR block IS NULL
           OR NOT regexp_matches(npa, '^[0-9]{{3}}$')
           OR NOT regexp_matches(nxx, '^[0-9]{{3}}$')
           OR NOT regexp_matches(block, '^[0-9]$')
        """
    ).fetchone()[0]
    if bad:
        logger.warning("%s: %d rows have a malformed NPA/NXX/block and will not join", NAME, bad)
