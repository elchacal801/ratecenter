"""Disposable numbers -- published inboxes that receive anyone's text messages.

A site that shows incoming texts to every visitor lets somebody pass a text
message check without owning a phone. A number given as a person's own that
turns out to be one of these is not theirs.

iP.1 Networks collects the numbers such sites offer and publishes the list
under the MIT licence, with the day each was last seen on one. It is read from
the npm registry rather than the repository because the registry publishes a
checksum with each release, and the file is refused if it does not match.

What it can and cannot say:

* The day matters. A number is dropped by a site and later issued to somebody
  else, so an old entry describes a previous holder. The scorer counts only
  recent ones; the date is on the record either way.
* Being absent says nothing. The list holds what public sites show, and most
  numbers rented for a verification are never shown on one.

Only US and Canadian numbers are kept, since those are the ones this tool
resolves. About seven in ten entries are for other countries.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import tarfile
from datetime import date

import httpx

from ratecenter.bulk import LoadResult, Payload, download
from ratecenter.exceptions import BulkFetchError, BulkSchemaError
from ratecenter.warehouse import Warehouse

logger = logging.getLogger(__name__)

NAME = "disposable_numbers"
TABLE = "disposable_numbers"
URL = "https://registry.npmjs.org/@ip1sms/disposable-phone-numbers/latest"
_REGISTRY = "https://registry.npmjs.org/"
_MEMBER = "package/number-list.json"

COLUMNS = ["number", "npa", "nxx", "block", "last_seen"]

# 132,000 entries in December 2026. A small fraction of that is a broken
# release, not a smaller world.
MIN_ROWS = 20_000


async def resolve_url(client: httpx.AsyncClient) -> str:
    return URL


async def fetch_payload(client: httpx.AsyncClient, url: str) -> Payload:
    try:
        dist = json.loads(await download(client, url, NAME))["dist"]
        tarball, integrity = str(dist["tarball"]), str(dist["integrity"])
    except (ValueError, KeyError, TypeError) as exc:
        raise BulkSchemaError(NAME, f"registry entry is not the expected shape: {exc!r}") from None
    if not tarball.startswith(_REGISTRY):
        raise BulkFetchError(NAME, f"registry points outside itself, not followed: {tarball}")

    archive = await download(client, tarball, NAME)
    _verify(archive, integrity)
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
            handle = tar.extractfile(_MEMBER)
            content = handle.read() if handle else b""
    except (tarfile.TarError, KeyError, OSError) as exc:
        raise BulkSchemaError(NAME, f"{_MEMBER} could not be read from the release: {exc}") from None
    return Payload(url=tarball, content=content, member_name=_MEMBER, download_bytes=len(archive))


def _verify(archive: bytes, integrity: str) -> None:
    """Check the archive against the registry's `sha512-<base64>` string."""
    algorithm, _, expected = integrity.partition("-")
    if algorithm != "sha512" or not expected:
        raise BulkFetchError(NAME, f"no sha512 checksum published ({integrity[:40]!r})")
    actual = base64.b64encode(hashlib.sha512(archive).digest()).decode()
    if actual != expected:
        raise BulkFetchError(NAME, "download does not match the checksum published with it")


def load(wh: Warehouse, payload: Payload, *, dry_run: bool = False) -> LoadResult:
    try:
        entries = json.loads(payload.content)
    except ValueError:
        raise BulkSchemaError(NAME, "list is not JSON") from None
    if not isinstance(entries, dict):
        raise BulkSchemaError(NAME, "list is not an object of number to date")
    if len(entries) < MIN_ROWS:
        raise BulkSchemaError(
            NAME, f"only {len(entries):,} entries; expected at least {MIN_ROWS:,}"
        )

    rows: list[tuple] = []
    elsewhere = undated = 0
    for raw, seen in entries.items():
        number = _us_or_canadian(str(raw))
        if number is None:
            elsewhere += 1
            continue
        last_seen = _day(seen)
        if last_seen is None:
            undated += 1
        rows.append((number, number[:3], number[3:6], number[6],
                     last_seen.isoformat() if last_seen else None))

    if not rows:
        raise BulkSchemaError(NAME, "no US or Canadian number in the list; its format has changed")
    if undated > len(rows) // 20:
        raise BulkSchemaError(NAME, f"{undated:,} of {len(rows):,} entries have no readable date")
    logger.info(
        "%s: %d US or Canadian number(s); %d for other countries not loaded, %d undated",
        NAME, len(rows), elsewhere, undated,
    )
    as_of = max((date.fromisoformat(r[4]) for r in rows if r[4]), default=None)
    column_map = {"number": "key", "last_seen": "value"}
    if dry_run:
        return LoadResult(0, column_map, [], as_of)
    return LoadResult(wh.load_rows(TABLE, COLUMNS, rows), column_map, [], as_of)


def _us_or_canadian(raw: str) -> str | None:
    """Ten digits when this is a +1 number, else None."""
    if len(raw) == 11 and raw.isdigit() and raw[0] == "1" and raw[1] > "1" and raw[4] > "1":
        return raw[1:]
    return None


def _day(raw: object) -> date | None:
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None
