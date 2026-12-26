"""NANPA 5XX-NXX codes -- the non-geographic numbers with a holder on record.

Area codes 500, 521-529, 532, 533, 538, 542-544, 566, 577 and 588 are
assigned a prefix at a time like any other, but belong to no place: they
carry machine-to-machine and "follow me" services. They are absent from the
CO code and thousands-block files, so without this a 5XX number resolves to
nothing, and these are exactly the numbers a device or a forwarding service
would present.

Tab-delimited. The first line is a description of the report with the file
date on the end; the header is the second line. About 30,400 rows, of which
`AS` are assigned; `VC` (vacant) and `UA` (unassignable) have no holder and
are kept so that "this code is unassigned" is an answer.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime

import httpx

from ratecenter.bulk import LoadResult, Payload, download
from ratecenter.bulk.columns import (
    ColumnSpec,
    clean_text,
    match_columns,
    normalize_company,
    normalize_ocn,
)
from ratecenter.exceptions import BulkSchemaError
from ratecenter.warehouse import Warehouse

logger = logging.getLogger(__name__)

NAME = "nanpa_5xx"
TABLE = "codes_5xx"
URL = "https://reports.nanpa.com/public/All5XXNXXCodesReport.txt"

SPECS = [
    ColumnSpec("npa", ("npa",), required=True),
    ColumnSpec("nxx", ("nxx",), required=True),
    ColumnSpec("use_code", ("use",), required=True),
    ColumnSpec("ocn", ("ocn",), required=True),
    ColumnSpec("company", ("company name", "company"), required=True),
]

COLUMNS = ["npa", "nxx", "npa_nxx", "use_code", "ocn", "company", "company_norm", "in_service"]

ASSIGNED = "AS"
_STAMP_RE = re.compile(r"File Updated:\s*(\d{1,2}/\d{1,2}/\d{4})", re.IGNORECASE)


async def resolve_url(client: httpx.AsyncClient) -> str:
    return URL


async def fetch_payload(client: httpx.AsyncClient, url: str) -> Payload:
    raw = await download(client, url, NAME)
    return Payload(url=url, content=raw, download_bytes=len(raw))


def load(wh: Warehouse, payload: Payload, *, dry_run: bool = False) -> LoadResult:
    lines = payload.content.decode("latin-1").splitlines()
    as_of: date | None = None
    if lines and (m := _STAMP_RE.search(lines[0])):
        as_of = datetime.strptime(m.group(1), "%m/%d/%Y").date()
    # The header is the first line whose first field is exactly NPA.
    start = next(
        (i for i, line in enumerate(lines[:5]) if line.split("\t")[0].strip().upper() == "NPA"),
        None,
    )
    if start is None:
        raise BulkSchemaError(NAME, f"no header row found; file begins {lines[:1]!r:.160}")

    headers = [h.strip() for h in lines[start].split("\t")]
    match = match_columns(headers, SPECS, dataset=NAME)
    idx = {s.name: match.index(s.name) for s in SPECS}

    rows: list[tuple] = []
    for line in lines[start + 1 :]:
        if not line.strip():
            continue
        fields = line.split("\t")

        def cell(name: str, fields: list[str] = fields) -> str | None:
            i = idx[name]
            return clean_text(fields[i]) if i is not None and i < len(fields) else None

        npa, nxx = cell("npa"), cell("nxx")
        if not (npa and nxx and npa.isdigit() and nxx.isdigit() and len(npa) == 3):
            logger.warning("%s: row with no usable NPA-NXX, not loaded: %r", NAME, line[:80])
            continue
        use = (cell("use_code") or "").upper() or None
        company = cell("company")
        rows.append(
            (
                npa,
                nxx.rjust(3, "0"),
                f"{npa}-{nxx.rjust(3, '0')}",
                use,
                normalize_ocn(cell("ocn")),
                company,
                normalize_company(company),
                use == ASSIGNED,
            )
        )

    if not rows:
        raise BulkSchemaError(NAME, "file has no data rows")
    if dry_run:
        return LoadResult(0, match.matched_headers, match.unmapped, as_of)
    return LoadResult(wh.load_rows(TABLE, COLUMNS, rows), match.matched_headers, match.unmapped, as_of)
