"""NANPA area code database -- what an NPA is, before any prefix is looked up.

One row per area code, 800 of them, for the whole North American Numbering
Plan: the US, Canada, and the Caribbean and Pacific members that share
country code 1. It answers questions the CO code files cannot, because those
cover the US and Canada only:

* which country a number belongs to. `+1 876` dials like a domestic call and
  is Jamaica; the CO code files have nothing on it at all.
* whether the code is geographic. Toll-free, premium-rate, and the 5XX
  non-geographic codes have no rate centre to find.
* whether the code is in service. A number in an area code nobody has been
  assigned cannot have been issued to anyone.

The first line is `File Date,MM/DD/YYYY` rather than a header; the header is
the second line.
"""

from __future__ import annotations

import csv
import io
import logging
from datetime import date, datetime

import httpx

from ratecenter.bulk import LoadResult, Payload, download
from ratecenter.bulk.columns import ColumnSpec, clean_text, match_columns
from ratecenter.exceptions import BulkSchemaError
from ratecenter.warehouse import Warehouse

logger = logging.getLogger(__name__)

NAME = "nanpa_npas"
TABLE = "npas"
URL = "https://reports.nanpa.com/public/npa_report.csv"

SPECS = [
    ColumnSpec("npa", ("npa id",), required=True),
    ColumnSpec("type_of_code", ("type of code",)),
    ColumnSpec("assigned", ("assigned",), required=True),
    ColumnSpec("assignment_date", ("assignment dt",)),
    ColumnSpec("use_code", ("use",)),
    ColumnSpec("location", ("location",), required=True),
    ColumnSpec("country", ("country",), required=True),
    ColumnSpec("in_service", ("in service",), required=True, exclude=("dt",)),
    ColumnSpec("in_service_date", ("in service dt",)),
    ColumnSpec("overlay_complex", ("overlay complex",)),
    ColumnSpec("parent_npa", ("parent npa id",)),
    ColumnSpec("service", ("service",), exclude=("in service", "area")),
    ColumnSpec("time_zone", ("time zone",)),
]

# Planning and dialling-plan columns: real, published, and of no use to a
# lookup. Named so they are not reported as drift on every sync.
_NOT_LOADED = {
    "assignable", "explanation", "reserved", "status", "planning letters", "notes",
    "overlay", "area served", "map", "in jeopardy", "relief planning in progress",
    "home npa local calls", "home npa toll calls", "foreign npa local calls",
    "foreign npa toll calls", "perm hnpa local calls", "perm hnpa toll calls",
    "perm hnpa foreign local calls", "dialing plan notes",
}

COLUMNS = [
    "npa", "type_of_code", "assigned", "assignment_date", "use_code", "location",
    "country", "in_service", "in_service_date", "overlay_complex", "parent_npa",
    "service", "time_zone",
]

_YES = {"y", "yes"}
MIN_ROWS = 500


async def resolve_url(client: httpx.AsyncClient) -> str:
    return URL


async def fetch_payload(client: httpx.AsyncClient, url: str) -> Payload:
    raw = await download(client, url, NAME)
    return Payload(url=url, content=raw, download_bytes=len(raw))


def load(wh: Warehouse, payload: Payload, *, dry_run: bool = False) -> LoadResult:
    lines = list(csv.reader(io.StringIO(payload.content.decode("utf-8-sig", errors="replace"))))
    as_of: date | None = None
    if lines and lines[0] and lines[0][0].strip().lower() == "file date":
        as_of = _date(lines[0][1] if len(lines[0]) > 1 else None, "%m/%d/%Y")
        lines = lines[1:]
    if len(lines) < 2:
        raise BulkSchemaError(NAME, "file has no data rows")

    headers = lines[0]
    match = match_columns(headers, SPECS, dataset=NAME, ignore=_NOT_LOADED)
    idx = {s.name: match.index(s.name) for s in SPECS}

    def cell(row: list[str], name: str) -> str | None:
        i = idx[name]
        return clean_text(row[i]) if i is not None and i < len(row) else None

    rows: list[tuple] = []
    for row in lines[1:]:
        if not any(v.strip() for v in row):
            continue
        npa = cell(row, "npa")
        if not (npa and npa.isdigit() and len(npa) == 3):
            logger.warning("%s: row without a three-digit NPA, not loaded: %r", NAME, row[:4])
            continue
        rows.append(
            (
                npa,
                cell(row, "type_of_code"),
                (cell(row, "assigned") or "").lower() in _YES,
                _iso(cell(row, "assignment_date")),
                cell(row, "use_code"),
                cell(row, "location"),
                cell(row, "country"),
                (cell(row, "in_service") or "").lower() in _YES,
                _iso(cell(row, "in_service_date")),
                cell(row, "overlay_complex"),
                cell(row, "parent_npa"),
                cell(row, "service"),
                cell(row, "time_zone"),
            )
        )

    # The plan has had 800 possible codes since 1995. A file a fraction of
    # that size is a truncated download, not a smaller numbering plan.
    if len(rows) < MIN_ROWS:
        raise BulkSchemaError(NAME, f"only {len(rows)} area codes read; expected about 800")

    if dry_run:
        return LoadResult(0, match.matched_headers, match.unmapped, as_of)
    return LoadResult(wh.load_rows(TABLE, COLUMNS, rows), match.matched_headers, match.unmapped, as_of)


def _date(raw: str | None, fmt: str) -> date | None:
    if not raw:
        return None
    try:
        return datetime.strptime(raw.strip(), fmt).date()
    except ValueError:
        logger.warning("%s: unparseable date kept as null: %r", NAME, raw)
        return None


def _iso(raw: str | None) -> str | None:
    parsed = _date(raw, "%d-%b-%Y")
    return parsed.isoformat() if parsed else None
