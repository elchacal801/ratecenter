"""Rate-centre coordinates — the input the geographic DPRK signal needs.

Neither NANPA bulk file carries coordinates, so `rate_center_coords` was only
ever available from a live LocalCallingGuide call, and a warehouse-served
prefix had none. That left the cheapest DPRK tell — a candidate claiming Denver
whose number sits in a New York rate centre — permanently reporting itself as
an uncollected input.

This loads coordinates from a file the analyst supplies, so the signal works
offline and nothing is geocoded over the network. Two shapes are accepted, and
both can be loaded together:

* **prefix-keyed** — NPA-NXX with latitude/longitude (most precise)
* **place-keyed** — a place name plus state, matched against the rate-centre
  name (the US Census national places gazetteer is the obvious free source)

Rate-centre names are matched on a normalized key: NANPA writes "BATONROUGE"
where a gazetteer writes "Baton Rouge city".
"""

from __future__ import annotations

import csv
import io
import logging
import re
from datetime import UTC, datetime
from pathlib import Path

from phonenum_osint.bulk.columns import ColumnSpec, match_columns
from phonenum_osint.exceptions import BulkSchemaError
from phonenum_osint.warehouse import Warehouse

logger = logging.getLogger(__name__)

NAME = "rate_center_coords"
TABLE = "rate_center_coords"

# Suffixes a gazetteer appends that a rate-centre name never has.
_PLACE_SUFFIXES = re.compile(
    r"\b(CITY|TOWN|VILLAGE|BOROUGH|CDP|MUNICIPALITY|TOWNSHIP|COMDIST)\b"
)

SPECS = [
    ColumnSpec("npa", ("npa",), exclude=("nxx",)),
    ColumnSpec("nxx", ("nxx",), exclude=("npa nxx", "npa-nxx")),
    ColumnSpec("npa_nxx", ("npanxx", "npa-nxx", "npa nxx")),
    ColumnSpec("place", ("name", "place", "city", "rate center", "ratecenter")),
    ColumnSpec("state", ("usps", "state", "stateiso", "st"), exclude=("statefp",)),
    ColumnSpec("latitude", ("intptlat", "latitude", "lat"), required=True),
    ColumnSpec("longitude", ("intptlong", "intptlon", "longitude", "lon", "lng"),
               required=True),
]


def normalize_place(raw: str | None) -> str | None:
    """Normalized join key shared by rate-centre names and gazetteer places."""
    if not raw:
        return None
    value = _PLACE_SUFFIXES.sub(" ", str(raw).upper())
    value = re.sub(r"[^A-Z0-9]", "", value)
    return value or None


def _sniff(text: str) -> str:
    first = text.splitlines()[0] if text.splitlines() else ""
    if "\t" in first:
        return "\t"
    if ";" in first and "," not in first:
        return ";"
    return ","


def load_from_file(wh: Warehouse, path: Path, *, source_label: str | None = None) -> dict:
    """Load a coordinate file into the warehouse. Returns a load summary."""
    path = Path(path).expanduser()
    if not path.exists():
        raise BulkSchemaError(NAME, f"coordinate file not found: {path}")

    text = path.read_text(encoding="utf-8", errors="replace")
    if not text.strip():
        raise BulkSchemaError(NAME, "coordinate file is empty")

    reader = csv.reader(io.StringIO(text), delimiter=_sniff(text))
    try:
        headers = [h.strip() for h in next(reader)]
    except StopIteration:
        raise BulkSchemaError(NAME, "coordinate file has no header") from None

    match = match_columns(headers, SPECS, dataset=NAME)
    if match.index("npa_nxx") is None and match.index("npa") is None and (
        match.index("place") is None
    ):
        raise BulkSchemaError(
            NAME,
            "file has neither an NPA-NXX column nor a place-name column, so its "
            "coordinates cannot be tied to a rate centre",
        )

    def value(row: list[str], key: str) -> str | None:
        idx = match.index(key)
        if idx is None or idx >= len(row):
            return None
        return (row[idx] or "").strip() or None

    now = datetime.now(UTC).replace(tzinfo=None)
    label = source_label or path.name
    rows: list[tuple] = []
    skipped = 0

    for raw_row in reader:
        if not any(cell.strip() for cell in raw_row):
            continue
        lat, lon = value(raw_row, "latitude"), value(raw_row, "longitude")
        try:
            latitude, longitude = float(lat), float(lon)
        except (TypeError, ValueError):
            skipped += 1
            continue

        npa = value(raw_row, "npa")
        nxx = value(raw_row, "nxx")
        combined = value(raw_row, "npa_nxx")
        if combined and not (npa and nxx):
            digits = re.sub(r"\D", "", combined)
            if len(digits) >= 6:
                npa, nxx = digits[:3], digits[3:6]

        place = value(raw_row, "place")
        place_key = normalize_place(place)
        if not (npa and nxx) and not place_key:
            skipped += 1
            continue

        rows.append((
            npa if npa and len(npa) == 3 else None,
            nxx if nxx and len(nxx) == 3 else None,
            place,
            place_key,
            (value(raw_row, "state") or "").upper()[:2] or None,
            latitude,
            longitude,
            label,
            now,
        ))

    if skipped:
        logger.warning(
            "%s: skipped %d row(s) with unusable coordinates or no join key",
            NAME, skipped,
        )
    if not rows:
        raise BulkSchemaError(NAME, "no usable rows in the coordinate file")

    columns = [
        "npa", "nxx", "place", "place_norm", "state",
        "latitude", "longitude", "source", "loaded_at",
    ]
    count = wh.append_rows_for_source(TABLE, columns, rows, source=label)
    prefix_keyed = sum(1 for r in rows if r[0] and r[1])
    logger.info(
        "%s: loaded %d coordinate rows (%d prefix-keyed, %d place-keyed) from %s",
        NAME, count, prefix_keyed, count - prefix_keyed, label,
    )
    wh.record_sync(
        NAME,
        url=None,
        row_count=count,
        content_hash=None,
        status="ok",
        bytes_downloaded=len(text.encode("utf-8", errors="replace")),
        column_map=match.matched_headers,
        unmapped_columns=match.unmapped,
    )
    return {
        "rows": count,
        "prefix_keyed": prefix_keyed,
        "place_keyed": count - prefix_keyed,
        "skipped": skipped,
        "source": label,
        "column_map": match.matched_headers,
        "unmapped": match.unmapped,
    }
