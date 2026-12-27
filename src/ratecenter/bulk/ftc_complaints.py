"""FTC Do Not Call complaints -- the corpus, pulled a day at a time.

The FTC's complaint API cannot be asked about a number. It filters by the
date a complaint was created, by state, by area code and by subject, and a
`phone_number` parameter is accepted and ignored: the answer is the newest
complaints about anyone. So the only honest way to say "this number has N
complaints" is to hold the complaints and count locally, which also means the
subject's number is never sent anywhere.

One request returns at most 50 complaints and a day is several thousand, so
this is an incremental dataset rather than a download:

* each sync first reads forward from the last day already held (that day is
  read again, because it was probably incomplete when it was last fetched),
  then backward from the first, until it holds `backfill_days`;
* rows are keyed by the API's own complaint id, so re-reading a day adds only
  what is new;
* a request budget stops the run before the key's hourly limit does, and the
  next sync carries on from there, in the middle of a day if that is where it
  stopped. A Friday can hold more complaints than a key may read in an hour,
  so a sync that could only keep whole days would never get past one.

The API runs days behind, longer over a holiday, so the newest days asked for
come back empty; that is normal and costs one request each. It holds about a
year: in December 2026 the end of December 2025 was there and October 2025
was not.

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

# The FTC publishes at most once a day. A sync this soon after another skips
# the last day held unless a newer one has appeared, so that several runs an
# hour apart spend their requests going further back.
_RECENT = timedelta(hours=12)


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
    oldest = today - timedelta(days=max(cfg.backfill_days, 1) - 1)
    held = warehouse.ftc_window() if warehouse is not None else None
    begun = warehouse.ftc_unfinished_day() if warehouse is not None else None

    records: list[dict] = []
    requests = 0
    stopped: str | None = None
    read: list[date] = []
    unfinished: tuple[date, int] | None = begun

    async def take(day: date, offset: int = 0) -> bool:
        """Read one day; False when the run has to stop, wherever that was."""
        nonlocal requests, stopped, unfinished
        found, used, stopped = await _day(
            client, url, cfg.api_key, day, cfg.max_requests - requests, offset
        )
        requests += used
        records.extend(found)
        if stopped is None:
            read.append(day)
            unfinished = None
            return True
        reached = offset + len(found)
        # Nothing read means nothing to resume: the day is simply still unread.
        unfinished = (day, reached) if reached else None
        return False

    first = held["first_day"] if held else None
    last = held["last_day"] if held else None
    going = True
    if begun:
        # Finish it before anything else: only one day is ever left half read.
        # A day lists its newest complaints first, so any added since push the
        # rest further down. That repeats a few and skips none.
        going = await take(*begun)
        first = min(first or begun[0], begun[0])

    if going and last:
        # Forward from the last day held, however long ago that was. The FTC
        # publishes days late, so a limit on how far back this looks would step
        # over the ones that appeared in between and leave a hole nobody sees.
        if begun and begun[0] >= last:
            forward = _days(begun[0] + timedelta(days=1), today)
        else:
            forward = _days(last, today)
            if _synced_recently(warehouse):
                newer, used, stopped = await _any_complaints(
                    client, url, cfg.api_key, forward[1:], cfg.max_requests - requests
                )
                requests += used
                going = stopped is None
                if not newer:
                    forward = []
        for day in forward if going else ():
            if not (going := await take(day)):
                break

    if going:
        # Then backward, newest first, until the corpus is as deep as asked for.
        for day in _days(oldest, first - timedelta(days=1) if first else today)[::-1]:
            if not await take(day):
                break

    if stopped:
        if not records:
            raise BulkFetchError(NAME, stopped)
        logger.warning("%s: stopped early, the next sync carries on: %s", NAME, stopped)
    logger.info(
        "%s: %d complaint(s) from %d day(s) in %d request(s)",
        NAME, len(records), len(read), requests,
    )
    body = {
        "requests": requests,
        "stopped": stopped,
        "unfinished": [unfinished[0].isoformat(), unfinished[1]] if unfinished else None,
        "records": records,
    }
    content = json.dumps(body, sort_keys=True).encode()
    return Payload(url=url, content=content, download_bytes=len(content))


def _days(first: date, last: date) -> list[date]:
    return [first + timedelta(days=n) for n in range((last - first).days + 1)]


def _synced_recently(warehouse: Warehouse) -> bool:
    last = warehouse.last_sync(NAME)
    if last is None or last.fetched_at is None:
        return False
    return datetime.now(UTC).replace(tzinfo=None) - last.fetched_at < _RECENT


async def _any_complaints(
    client: httpx.AsyncClient, url: str, api_key: str, days: list[date], budget: int
) -> tuple[bool, int, str | None]:
    """(whether any of these days has complaints, requests used, why it stopped)."""
    used = 0
    for day in days:
        if used >= budget:
            return False, used, f"the request budget ran out on {day}"
        used += 1
        try:
            if await _page(client, url, api_key, day, 0):
                return True, used, None
        except BulkFetchError as exc:
            return False, used, exc.message
    return False, used, None


async def _day(
    client: httpx.AsyncClient, url: str, api_key: str, day: date, budget: int, offset: int = 0
) -> tuple[list[dict], int, str | None]:
    """(complaints from `offset` on, requests used, why it stopped short or None)."""
    found: list[dict] = []
    used = 0
    while True:
        if used >= budget:
            return found, used, f"the request budget ran out on {day}"
        try:
            page = await _page(client, url, api_key, day, offset + used * PAGE_SIZE)
        except BulkFetchError as exc:
            # The days already read are kept, and the caller reports this.
            return found, used + 1, exc.message
        used += 1
        found.extend(page)
        if len(page) < PAGE_SIZE:
            return found, used, None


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
        # What the server says its limit is. Keys have been cut off well short
        # of the published allowance, and this is the only evidence of why.
        said = ", ".join(
            f"{name} {exc.response.headers[name]}"
            for name in ("X-RateLimit-Limit", "X-RateLimit-Remaining", "Retry-After")
            if name in exc.response.headers
        )
        raise BulkFetchError(
            NAME,
            f"HTTP {status} for {day} offset {offset}: {hint}" + (f" [{said}]" if said else ""),
        ) from None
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

    unfinished = body.get("unfinished")
    wh.append_ftc_complaints(
        COLUMNS,
        rows,
        # A hand-saved response says nothing about where a sync had got to.
        **(
            {"unfinished": (date.fromisoformat(unfinished[0]), unfinished[1]) if unfinished else None}
            if "unfinished" in body
            else {}
        ),
    )
    # A run that only went further back must not make the corpus look older.
    window = wh.ftc_window()
    return LoadResult(
        wh.table_count(TABLE), column_map, [], window["last_day"] if window else as_of
    )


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
