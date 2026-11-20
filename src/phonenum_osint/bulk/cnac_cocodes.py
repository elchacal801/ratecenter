"""CNAC CO code status -- the Canadian half of the numbering plan.

NANPA's bulk files stop at the border: Canadian CO codes are administered by
the Canadian Numbering Administrator, which publishes its own nightly export.
Without it a Canadian number has no local record at all, and a tool described
as US/CA answers half of that from the network or not at all.

Comma-delimited and far more regular than the NANPA files, with two quirks:

* the second line is not data -- nine empty fields and a publication date in
  the last one. It is read as the dataset's as-of date and skipped.
* roughly four rows in ten are codes nobody holds (`Available`, `New NPA`,
  `Not Available`, `For Special Use`). They are kept, because "this prefix is
  unassigned" is an answer, but a lookup only returns a row with a holder.

"Exchange Area" is CNAC's name for what NANPA calls a rate centre, published
in full (`Lac Du Bonnet`) rather than in LERG shorthand, and it lands in the
same `rate_center` column so everything downstream reads one field.

Canada began thousands-block pooling as a trial; the block file is a few
hundred test rows and is not loaded. Until pooling is real there, the code
holder is the holder of every block under it.
"""

from __future__ import annotations

import csv
import io
import logging
from datetime import date

import httpx

from phonenum_osint.bulk import LoadResult, Payload, download, extract_single_member
from phonenum_osint.bulk.columns import (
    ColumnSpec,
    clean_text,
    match_columns,
    normalize_company,
    normalize_ocn,
    parse_bool,
)
from phonenum_osint.exceptions import BulkSchemaError
from phonenum_osint.warehouse import Warehouse

logger = logging.getLogger(__name__)

NAME = "cnac_cocodes"
TABLE = "cnac_co_codes"
URL = "https://www.cnac.ca/data/COCodeStatus_ALL.zip"

SPECS = [
    ColumnSpec("npa", ("npa",), required=True),
    ColumnSpec("nxx", ("co code (nxx)", "co code", "nxx"), required=True),
    ColumnSpec("status", ("status",), required=True),
    ColumnSpec("pooled", ("pooled",)),
    ColumnSpec("exchange_area", ("exchange area", "exchange"), required=True),
    ColumnSpec("province", ("province",), required=True),
    ColumnSpec("company", ("company",), required=True),
    ColumnSpec("ocn", ("ocn",), required=True),
    ColumnSpec("assign_date", ("date assigned", "assigned"), exclude=("status",)),
    ColumnSpec("remarks", ("remarks",)),
]

COLUMNS = [
    "npa",
    "nxx",
    "npa_nxx",
    "ocn",
    "company",
    "company_norm",
    "rate_center",
    "state",
    "status",
    "assign_date",
    "pooled_code",
    "in_service",
    "remarks",
]

# The one status that means numbers under the code can be in use. `Assigned`
# is a code with a holder that has not been activated yet.
IN_SERVICE = "in service"


async def resolve_url(client: httpx.AsyncClient) -> str:
    return URL


async def fetch_payload(client: httpx.AsyncClient, url: str) -> Payload:
    raw = await download(client, url, NAME)
    member, content = extract_single_member(raw, NAME)
    return Payload(url=url, content=content, member_name=member, download_bytes=len(raw))


def load(wh: Warehouse, payload: Payload, *, dry_run: bool = False) -> LoadResult:
    content = payload.content
    if content[:2] == b"PK":
        # `--from-file` hands over whatever was saved, and what CNAC serves is
        # the archive.
        _, content = extract_single_member(content, NAME)

    reader = csv.reader(io.StringIO(content.decode("utf-8-sig", errors="replace")))
    try:
        headers = next(reader)
    except StopIteration:
        raise BulkSchemaError(NAME, "file is empty") from None

    match = match_columns(headers, SPECS, dataset=NAME)
    idx = {name: match.index(name) for name in (s.name for s in SPECS)}

    def cell(row: list[str], name: str) -> str | None:
        i = idx[name]
        value = clean_text(row[i]) if i is not None and i < len(row) else None
        # A routing code has no exchange area, and CNAC writes that as a dash.
        return None if value == "-" else value

    as_of: date | None = None
    rows: list[tuple] = []
    rejected = 0
    for row in reader:
        if not any(v.strip() for v in row):
            continue
        npa, nxx = cell(row, "npa"), cell(row, "nxx")
        if npa is None and nxx is None:
            stamp = _stamp(row)
            if stamp is not None:
                as_of = stamp
                continue
        if not (npa and nxx and npa.isdigit() and nxx.isdigit() and len(npa) == 3):
            rejected += 1
            logger.warning("%s: row with no usable NPA-NXX, not loaded: %r", NAME, row)
            continue
        nxx = nxx.rjust(3, "0")
        status = cell(row, "status")
        company = cell(row, "company")
        rows.append(
            (
                npa,
                nxx,
                f"{npa}-{nxx}",
                normalize_ocn(cell(row, "ocn")),
                company,
                normalize_company(company),
                cell(row, "exchange_area"),
                cell(row, "province"),
                status,
                _iso_date(cell(row, "assign_date")),
                parse_bool(cell(row, "pooled")),
                (status or "").lower() == IN_SERVICE,
                cell(row, "remarks"),
            )
        )

    if not rows:
        raise BulkSchemaError(NAME, "file has no data rows")
    if rejected:
        logger.warning("%s: %d row(s) rejected for an unusable NPA-NXX", NAME, rejected)

    if dry_run:
        return LoadResult(0, match.matched_headers, match.unmapped, as_of)

    count = wh.load_rows(TABLE, COLUMNS, rows)
    held = sum(1 for r in rows if r[3])
    logger.info("%s: %d codes loaded, %d with a holder", NAME, count, held)
    return LoadResult(count, match.matched_headers, match.unmapped, as_of)


def _stamp(row: list[str]) -> date | None:
    """The publication date from the otherwise empty second line."""
    filled = [v.strip() for v in row if v.strip()]
    if len(filled) != 1:
        return None
    try:
        return date.fromisoformat(filled[0])
    except ValueError:
        return None


def _iso_date(raw: str | None) -> str | None:
    if raw is None:
        return None
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError:
        logger.warning("%s: unparseable assignment date kept as null: %r", NAME, raw)
        return None
