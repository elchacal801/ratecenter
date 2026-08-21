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
from functools import lru_cache
from pathlib import Path

from phonenum_osint.bulk.columns import ColumnSpec, match_columns
from phonenum_osint.exceptions import BulkSchemaError
from phonenum_osint.warehouse import Warehouse

logger = logging.getLogger(__name__)

NAME = "rate_center_coords"
TABLE = "rate_center_coords"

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


# Legal/statistical designations a gazetteer appends that a rate-centre name
# never carries. Taken from the tokens that actually terminate names in the
# Census place and county-subdivision files, not guessed: CDP and "city" alone
# account for two thirds of the places file.
_DESIGNATIONS = frozenset(
    """CDP CITY TOWN TOWNSHIP VILLAGE BOROUGH BORO MUNICIPALITY CCD UT BARRIO
    COMUNIDAD URBANA PRECINCT DISTRICT COMDIST COUNTY GOVERNMENT METROPOLITAN
    CONSOLIDATED UNIFIED METRO URBAN CORPORATION PLANTATION RESERVATION
    BALANCE""".split()
)

# NANPA writes a rate centre in ten characters of LERG shorthand, so a large
# metro is split into numbered or compass zones: CHICGOZN01, WSHNGTNZN1,
# ATLANTA NE. The zone is not part of the place, and stripping it is what makes
# the biggest metros joinable at all.
_ZONE_SUFFIX = re.compile(
    r"(?:\s|-)*(?:ZONE\s*\d+|ZON\s*\d+|ZN\s*\d+|Z\s*\d+|"
    r"NE|NW|SE|SW|CNTRL|CENTRAL|CNTR|CEN|MAIN|"
    r"NORTH|SOUTH|EAST|WEST)$"
)


def _tokens(raw: str) -> list[str]:
    return [t for t in re.split(r"[^A-Z0-9]+", raw.upper()) if t]


def _collapse(tokens: list[str]) -> str | None:
    return "".join(tokens) or None


def place_keys(raw: str | None) -> list[str]:
    """Every key a gazetteer place should be findable under, longest first.

    One key is not enough, because a designation word is only reliably a
    suffix, not a word to delete everywhere. Deleting "city" wherever it
    appears turns "Kansas City city" into KANSAS, which matches no rate centre;
    keeping it whole leaves KANSASCITYCITY, which matches none either. The
    place is stored under both, plus KANSASCITY in between, and the rate centre
    finds it on the middle one.
    """
    tokens = _tokens(raw or "")
    if not tokens:
        return []
    keys, seen = [], set()
    while tokens:
        key = _collapse(tokens)
        if key and key not in seen:
            seen.add(key)
            keys.append(key)
        if tokens[-1] not in _DESIGNATIONS:
            break
        tokens = tokens[:-1]
    return keys


def rate_center_keys(raw: str | None) -> list[str]:
    """Every key a NANPA rate-centre name should be looked up under.

    Exact first, then with the LERG zone qualifier removed, so ATLANTA NE finds
    Atlanta but a rate centre that genuinely ends in a compass word still gets
    its exact match tried first.
    """
    if not raw:
        return []
    value = str(raw).upper().strip()
    stripped = _ZONE_SUFFIX.sub("", value)
    candidates = [value, stripped]

    # LERG also splits a metro as "<city> <subzone>" -- SCRM MAIN, SNDG SNDG,
    # LSAN DA 01 -- where only the first token names the place. Tried last, so
    # a rate centre whose full name matches something is never overridden by
    # its own first word.
    tokens = _tokens(stripped)
    if len(tokens) > 1:
        candidates.append(tokens[0])

    keys, seen = [], set()
    for candidate in candidates:
        key = _collapse(_tokens(candidate))
        if key and key not in seen:
            seen.add(key)
            keys.append(key)
    return keys


ALIAS_FILE = Path(__file__).resolve().parent.parent / "data" / "rate_center_aliases.csv"


@lru_cache(maxsize=1)
def load_aliases(path: Path | None = None) -> dict[tuple[str, str], str]:
    """LERG shorthand -> Census place name, keyed by (rate-centre key, state).

    A blank state in the file means "any state" and is stored under "".
    """
    source = path or ALIAS_FILE
    aliases: dict[tuple[str, str], str] = {}
    if not source.exists():
        logger.warning("Rate-centre alias file missing at %s", source)
        return aliases
    with source.open(newline="", encoding="utf-8") as handle:
        rows = csv.DictReader(line for line in handle if not line.startswith("#"))
        for row in rows:
            key = _collapse(_tokens(row.get("rate_center") or ""))
            place = (row.get("place") or "").strip()
            if not key or not place:
                logger.info("Skipping unusable alias row: %r", row)
                continue
            aliases[(key, (row.get("state") or "").strip().upper())] = place
    return aliases


def lookup_keys(rate_center: str | None, state: str | None) -> list[str]:
    """Keys to try for a rate centre, most specific first.

    The rate centre's own keys come first so a plain name never depends on the
    alias table; an alias only contributes the keys its place name expands to,
    which is what reaches the metros LERG shorthand hides.
    """
    keys = rate_center_keys(rate_center)
    aliases = load_aliases()
    for key in list(keys):
        for scope in ((state or "").upper(), ""):
            place = aliases.get((key, scope))
            if place:
                keys.extend(k for k in place_keys(place) if k not in keys)
                break
    return keys


def normalize_place(raw: str | None) -> str | None:
    """The shortest key for a place: designations stripped from the end."""
    keys = place_keys(raw)
    return keys[-1] if keys else None


def collapse_place(raw: str | None) -> str | None:
    """The whole name as one key, with nothing stripped."""
    keys = place_keys(raw)
    return keys[0] if keys else None


def _sniff(text: str) -> str:
    """Delimiter of the header line. Census gazetteer files are pipe-delimited."""
    first = text.splitlines()[0] if text.splitlines() else ""
    for candidate in ("|", "\t", ";"):
        if candidate in first:
            return candidate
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
    seen: set[tuple] = set()
    skipped = 0
    duplicates = 0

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
        if not (npa and nxx) and not place_keys(place):
            skipped += 1
            continue

        npa = npa if npa and len(npa) == 3 else None
        nxx = nxx if nxx and len(nxx) == 3 else None
        state = (value(raw_row, "state") or "").upper()[:2] or None

        # A prefix-keyed row needs no name key; a place-keyed row is stored
        # once per candidate key. Same-named places inside one state (a
        # township and a village both called Springfield) would otherwise make
        # the lookup depend on file order, so the first occurrence of a key
        # wins and the collisions are counted.
        for key in [None] if (npa and nxx) else place_keys(place):
            identity = (npa, nxx) if npa and nxx else (key, state)
            if identity in seen:
                duplicates += 1
                continue
            seen.add(identity)
            rows.append(
                (npa, nxx, place, key, state, latitude, longitude, label, now)
            )

    if skipped:
        logger.warning(
            "%s: skipped %d row(s) with unusable coordinates or no join key",
            NAME, skipped,
        )
    if duplicates:
        logger.info(
            "%s: dropped %d row(s) duplicating an earlier join key in %s",
            NAME, duplicates, label,
        )
    if not rows:
        raise BulkSchemaError(NAME, "no usable rows in the coordinate file")

    columns = [
        "npa", "nxx", "place", "place_key", "state",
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
        "duplicates": duplicates,
        "source": label,
        "column_map": match.matched_headers,
        "unmapped": match.unmapped,
    }
