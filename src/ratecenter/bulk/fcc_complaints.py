"""FCC consumer complaints — unwanted calls (Socrata dataset vakf-fz8e).

~1.8M informal complaints, nightly updates, USGOV_WORKS licence. Two columns
make this the only source in the stack that produces a graph edge from a
spoofed ANI to real callback infrastructure:

* `caller_id_number` — the number that appeared on the consumer's display,
  which is disposable and frequently spoofed
* `advertiser_business_phone_number` — the number the caller gave the consumer
  during the call, which has to terminate somewhere the operation controls

A number seen only as a caller ID and never as a callback number is a spoofing
indicator; a number seen as a callback number is attributable infrastructure.

The upstream field name for the call-type column is `type_of_call_or_messge`
(sic) — the typo is in the published API, and the substring matcher absorbs it.
"""

from __future__ import annotations

import csv
import io
import logging
import tempfile
from pathlib import Path

import httpx

from ratecenter.bulk import LoadResult, Payload, download
from ratecenter.bulk.columns import ColumnSpec, match_columns, sql_date, sql_text
from ratecenter.exceptions import BulkSchemaError
from ratecenter.warehouse import Warehouse

logger = logging.getLogger(__name__)

NAME = "fcc_complaints"
TABLE = "fcc_complaints"
DATASET_ID = "vakf-fz8e"
# The SODA resource endpoint. The export this used to read
# (`/api/views/<id>/rows.csv?accessType=DOWNLOAD`) was retired by the platform
# in December 2026 and answers 410 Gone. The resource endpoint returns 1,000
# rows unless told otherwise, so the limit is explicit and far above the
# dataset; `load` refuses a file that comes back exactly that long, because
# that is a truncated answer and not a dataset that happens to be round.
ROW_LIMIT = 20_000_000
URL = (
    f"https://opendata.fcc.gov/resource/{DATASET_ID}.csv"
    f"?$limit={ROW_LIMIT}&$order=id"
)
DELIMITER = ","

SPECS = [
    ColumnSpec("ticket_id", ("ticket id", "id"), required=True),
    ColumnSpec("issue_date", ("date of issue", "issue date"), required=True),
    ColumnSpec("issue_time", ("time of issue", "issue time")),
    ColumnSpec("issue_type", ("form", "issue type")),
    ColumnSpec("method", ("method",)),
    ColumnSpec("issue", ("issue",)),
    ColumnSpec(
        "caller_id_number", ("caller id number", "caller id"), required=True
    ),
    ColumnSpec("call_type", ("type of call", "type of message", "messge")),
    ColumnSpec(
        "advertiser_number",
        ("advertiser business number", "advertiser business phone", "advertiser"),
        required=True,
    ),
    ColumnSpec("consumer_state", ("state",), exclude=("zip",)),
    ColumnSpec("consumer_zip", ("zip",)),
]


async def resolve_url(client: httpx.AsyncClient) -> str:
    return URL


async def fetch_payload(client: httpx.AsyncClient, url: str) -> Payload:
    raw = await download(client, url, NAME)
    return Payload(url=url, content=raw, member_name="complaints.csv", download_bytes=len(raw))


def load(wh: Warehouse, payload: Payload, *, dry_run: bool = False) -> LoadResult:
    headers = _read_header(payload.content)
    match = match_columns(headers, SPECS, dataset=NAME, ignore={"location 1", "location"})

    def col(name: str) -> str:
        idx = match.index(name)
        return f"col{idx}" if idx is not None else "NULL"

    caller = _digits(col("caller_id_number"))
    advertiser = _digits(col("advertiser_number"))

    exprs = {
        "ticket_id": sql_text(col("ticket_id")),
        "issue_date": sql_date(col("issue_date")),
        "issue_time": sql_text(col("issue_time")),
        "issue_type": sql_text(col("issue_type")),
        "method": sql_text(col("method")),
        "issue": sql_text(col("issue")),
        "call_type": sql_text(col("call_type")),
        "caller_id_number": caller,
        "caller_npa": _part(caller, 1, 3),
        "caller_nxx": _part(caller, 4, 3),
        "caller_block": _part(caller, 7, 1),
        "advertiser_number": advertiser,
        "advertiser_npa": _part(advertiser, 1, 3),
        "advertiser_nxx": _part(advertiser, 4, 3),
        "advertiser_block": _part(advertiser, 7, 1),
        "consumer_state": sql_text(col("consumer_state")),
        "consumer_zip": sql_text(col("consumer_zip")),
        "loaded_at": "current_timestamp::TIMESTAMP",
    }

    if dry_run:
        return LoadResult(0, match.matched_headers, match.unmapped)

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "complaints.csv"
        path.write_bytes(payload.content)
        rows = wh.load_delimited(
            TABLE, path, exprs, field_count=len(headers), delimiter=DELIMITER
        )

    if rows >= ROW_LIMIT:
        raise BulkSchemaError(
            NAME,
            f"exactly {rows:,} rows came back, which is the request's own limit: "
            "the dataset has outgrown ROW_LIMIT and this is a truncated copy",
        )
    undated = wh.con.execute(
        f"SELECT count(*) FROM {TABLE} WHERE issue_date IS NULL"
    ).fetchone()[0]
    if rows and undated > rows * 0.5:
        raise BulkSchemaError(
            NAME,
            f"{undated:,} of {rows:,} complaints have no readable issue date; "
            "the publisher has changed its date format",
        )

    usable = wh.con.execute(
        f"SELECT count(*) FROM {TABLE} WHERE caller_id_number IS NOT NULL"
    ).fetchone()[0]
    logger.info(
        "%s: %d complaints, %d with a usable caller ID number", NAME, rows, usable
    )
    return LoadResult(rows, match.matched_headers, match.unmapped)


def _digits(expr: str) -> str:
    """Normalize a consumer-entered phone number to 10 NANP digits.

    Consumers type these by hand: '+1 (225) 224-0100', '2252240100', and junk
    all appear. Anything that does not reduce to a 10-digit NANP number becomes
    NULL rather than a partial match.
    """
    stripped = f"regexp_replace(coalesce({expr}, ''), '[^0-9]', '', 'g')"
    trimmed = (
        f"CASE WHEN length({stripped}) = 11 AND starts_with({stripped}, '1') "
        f"THEN substr({stripped}, 2) ELSE {stripped} END"
    )
    return f"CASE WHEN length({trimmed}) = 10 THEN {trimmed} ELSE NULL END"


def _part(number_expr: str, start: int, length: int) -> str:
    return f"CASE WHEN {number_expr} IS NULL THEN NULL ELSE substr({number_expr}, {start}, {length}) END"


def _read_header(content: bytes) -> list[str]:
    text = content[:131072].decode("utf-8-sig", errors="replace")
    try:
        return next(csv.reader(io.StringIO(text)))
    except StopIteration:
        raise BulkSchemaError(NAME, "file is empty") from None
