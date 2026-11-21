"""FTC Do Not Call complaints -- the corpus, pulled a day at a time.

The FTC's complaint API cannot be asked about a number. It filters by the
date a complaint was created, by state, by area code and by subject, and a
`phone_number` parameter is accepted and ignored: the answer is the newest
complaints about anyone. So the only honest way to say "this number has N
complaints" is to hold the complaints and count locally, which also means the
subject's number is never sent anywhere.

One request returns at most 50 complaints and a day is several thousand, so
this is an incremental dataset rather than a download:

* each sync fetches whole days, oldest first, starting from the last day
  already held (that day is re-read, because it was probably incomplete when
  it was last fetched) or `backfill_days` back on a first run;
* rows are keyed by the API's own complaint id, so re-reading a day adds only
  what is new;
* a request budget stops the run before the key's hourly limit does, and
  because days are fetched oldest first the next sync resumes where this one
  stopped.

The API runs a day or two behind, so the newest days asked for come back
empty; that is normal and costs one request each.

The corpus therefore covers a window, not all time, and the window travels
with every answer: zero complaints in nine days of data is not "no complaint
history".

Roughly one row in twelve carries no number at all, and a few carry something
that is not one. Neither can ever be joined to a subject, so they are counted
and reported rather than stored.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime, timedelta

import httpx

from ratecenter.bulk import LoadResult, Payload
from ratecenter.config import get_config
from ratecenter.exceptions import BulkFetchError, BulkSchemaError
from ratecenter.http_client import fetch
from ratecenter.warehouse import Warehouse

logger = logging.getLogger(__name__)

NAME = "ftc_complaints"
TABLE = "ftc_complaints"
URL = "https://api.ftc.gov/v0/dnc-complaints"
PAGE_SIZE = 50

# The API is the dataset, so "is it fresh" is a question about yesterday, not
# about last month.
MAX_AGE_DAYS = 1
ACCEPTS_CONTEXT = True

COLUMNS = [
    "complaint_id",
    "company_number",
    "npa",
    "nxx",
    "block",
    "created_at",
    "violation_at",
    "consumer_city",
    "consumer_state",
    "consumer_area_code",
    "subject",
    "robocall",
]

# What a record must carry to be a complaint at all. A response without these
# is a changed API, not an empty day.
_REQUIRED = ("company-phone-number", "created-date")


async def resolve_url(client: httpx.AsyncClient) -> str:
    return URL


async def fetch_payload(
    client: httpx.AsyncClient, url: str, *, warehouse=None, discover: bool = False
) -> Payload:
    cfg = get_config().sources.ftc
    if not cfg.is_available():
        raise BulkFetchError(
            NAME,
            "needs a free api.data.gov key: set FTC_DATA_GOV_API_KEY or "
            "[sources.ftc] api_key (https://api.data.gov/signup/)",
        )

    today = datetime.now(UTC).date()
    start = today - timedelta(days=max(cfg.backfill_days, 1) - 1)
    held = warehouse.ftc_window() if warehouse is not None else None
    if held and held["last_day"] and held["last_day"] > start:
        start = held["last_day"]

    records: list[dict] = []
    requests = 0
    completed: date | None = None
    stopped: str | None = None
    day = start
    while day <= today and stopped is None:
        offset = 0
        while True:
            if requests >= cfg.max_requests:
                stopped = (
                    f"request budget of {cfg.max_requests} reached on {day}; "
                    "the next sync resumes from that day"
                )
                break
            page = await _page(client, url, cfg.api_key, day, offset)
            requests += 1
            records.extend(page)
            if len(page) < PAGE_SIZE:
                completed = day
                break
            offset += PAGE_SIZE
        day += timedelta(days=1)

    if stopped:
        logger.warning("%s: %s", NAME, stopped)
    logger.info(
        "%s: %d complaint(s) from %s to %s in %d request(s)",
        NAME, len(records), start, completed or start, requests,
    )
    body = {
        "window_start": start.isoformat(),
        "window_end": (completed or start).isoformat(),
        "requests": requests,
        "stopped": stopped,
        "records": records,
    }
    content = json.dumps(body, sort_keys=True).encode()
    return Payload(url=url, content=content, download_bytes=len(content))


async def _page(
    client: httpx.AsyncClient, url: str, api_key: str, day: date, offset: int
) -> list[dict]:
    try:
        resp = await fetch(
            client,
            url,
            params={
                "created_date": day.isoformat(),
                "items_per_page": PAGE_SIZE,
                "offset": offset,
            },
            # In a header, not the query string: a URL is what gets logged.
            headers={"X-Api-Key": api_key},
        )
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        hint = {
            403: "the key was refused",
            429: "the key's hourly limit is spent; lower [sources.ftc] max_requests",
        }.get(status, "unexpected status")
        raise BulkFetchError(NAME, f"HTTP {status} for {day} offset {offset}: {hint}") from None
    except Exception as exc:
        raise BulkFetchError(NAME, f"request failed for {day} offset {offset}: {exc}") from exc
    try:
        data = resp.json()["data"]
    except (ValueError, KeyError, TypeError):
        raise BulkSchemaError(NAME, f"response for {day} is not the expected JSON") from None
    if not isinstance(data, list):
        raise BulkSchemaError(NAME, f"response for {day} has no record list")
    return data


def load(wh: Warehouse, payload: Payload, *, dry_run: bool = False) -> LoadResult:
    try:
        body = json.loads(payload.content)
    except ValueError:
        raise BulkSchemaError(NAME, "payload is not JSON") from None
    # A hand-saved API response (`--from-file`) is the bare API shape.
    records = body.get("records", body.get("data")) if isinstance(body, dict) else None
    if not isinstance(records, list):
        raise BulkSchemaError(NAME, "payload carries no record list")

    rows: list[tuple] = []
    no_number = 0
    rejected = 0
    for rec in records:
        attrs = rec.get("attributes") if isinstance(rec, dict) else None
        if not isinstance(attrs, dict) or any(k not in attrs for k in _REQUIRED):
            raise BulkSchemaError(
                NAME,
                f"record without {' / '.join(_REQUIRED)}; the API has changed: {rec!r:.200}",
            )
        raw = str(attrs.get("company-phone-number") or "").strip()
        if not raw:
            no_number += 1
            continue
        number = _ten_digits(raw)
        created = _timestamp(attrs.get("created-date"))
        if number is None or created is None or not rec.get("id"):
            rejected += 1
            logger.warning(
                "%s: unusable record not loaded (number %r, created %r)",
                NAME, raw, attrs.get("created-date"),
            )
            continue
        rows.append(
            (
                str(rec["id"]),
                number,
                number[:3],
                number[3:6],
                number[6],
                created,
                _timestamp(attrs.get("violation-date")),
                _text(attrs.get("consumer-city")),
                _text(attrs.get("consumer-state")),
                _text(attrs.get("consumer-area-code")),
                _text(attrs.get("subject")),
                _flag(attrs.get("recorded-message-or-robocall")),
            )
        )

    if no_number or rejected:
        logger.info(
            "%s: %d complaint(s) named no number and %d were unusable, of %d",
            NAME, no_number, rejected, len(records),
        )

    # The newest complaint actually received, not the last day asked for:
    # the API runs a day or two behind, and the most recent days are empty.
    as_of = max(r[5] for r in rows).date() if rows else None

    column_map = {"company_number": "company-phone-number", "created_at": "created-date"}
    if dry_run:
        return LoadResult(0, column_map, [], as_of)

    wh.append_ftc_complaints(COLUMNS, rows)
    return LoadResult(wh.table_count(TABLE), column_map, [], as_of)


def _ten_digits(raw: str) -> str | None:
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    # An NPA and an NXX both begin 2-9; anything else is not a NANP number.
    if len(digits) != 10 or digits[0] in "01" or digits[3] in "01":
        return None
    return digits


def _timestamp(raw: object) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).strip())
    except ValueError:
        return None


def _text(raw: object) -> str | None:
    value = str(raw).strip() if raw is not None else ""
    return value or None


def _flag(raw: object) -> bool | None:
    value = str(raw or "").strip().upper()
    return {"Y": True, "N": False}.get(value)
