"""Numbers you already know about, matched against the ones you are looking at.

A list from your own cases, a threat report, or a colleague. It is read into
memory from a file you name, compared locally, and never written to the
warehouse, so a warehouse can be shared or published without it.

A match is reported and never scored. It is somebody's earlier conclusion
rather than evidence about the number, and a score that contained it would
agree with the list for no reason of its own. Each match carries the source
and confidence written beside it for the same reason: numbers are reassigned,
and some of the ones on any such list belong to the person whose identity was
used.
"""

from __future__ import annotations

import csv
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from ratecenter.models import PhoneEnrichment

logger = logging.getLogger(__name__)

# Column in the file -> field on the match. The first name is the documented one.
_COLUMNS = {
    "number": ("number", "phone", "phone_number", "e164"),
    "label": ("label", "name", "tag"),
    "source": ("source",),
    "confidence": ("confidence",),
    "date": ("date", "as_of", "seen"),
    "url": ("url", "reference", "link"),
    "notes": ("notes", "note", "comment"),
}


class WatchlistError(ValueError):
    """The file cannot be used, and why."""


@dataclass(frozen=True)
class Entry:
    number: str
    label: str | None = None
    source: str | None = None
    confidence: str | None = None
    date: str | None = None
    url: str | None = None
    notes: str | None = None

    def as_dict(self) -> dict[str, str]:
        return {k: v for k, v in vars(self).items() if v}

    def __str__(self) -> str:
        origin = ", ".join(v for v in (self.source, self.confidence) if v)
        return (self.label or "listed") + (f" ({origin})" if origin else "")


class Watchlist:
    def __init__(self, entries: Iterable[Entry]):
        self._by_number: dict[str, list[Entry]] = {}
        self._by_block: dict[str, set[str]] = {}
        for entry in entries:
            self._by_number.setdefault(entry.number, []).append(entry)
            # +1NPANXXX: a thousand consecutive numbers under one carrier.
            self._by_block.setdefault(entry.number[:9], set()).add(entry.number)

    def __len__(self) -> int:
        return len(self._by_number)

    def matches(self, e164: str) -> list[Entry]:
        return self._by_number.get(e164, [])

    def neighbours(self, e164: str) -> list[Entry]:
        """Entries for other numbers in the same thousands block."""
        others = self._by_block.get(e164[:9], set()) - {e164}
        return [entry for number in sorted(others) for entry in self._by_number[number]]


def annotate(record: PhoneEnrichment, watchlist: Watchlist) -> None:
    """Put what the list says about one number on its record."""
    record.watchlist_matches = [e.as_dict() for e in watchlist.matches(record.e164)]
    record.watchlist_nearby = [e.as_dict() for e in watchlist.neighbours(record.e164)]


def load(path: Path) -> Watchlist:
    """Read a CSV with a `number` column, or a plain list of one per line.

    A row that is not a +1 number is named by its line and left
    out, since this tool could never match it. A file with nothing usable in
    it is an error: a watchlist that silently matches nothing is worse than
    none.
    """
    from ratecenter.enricher import parse_phone

    path = Path(path).expanduser()
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise WatchlistError(f"Could not read the watchlist {path}: {exc}") from None

    rows = [(n, row) for n, row in enumerate(csv.reader(text.splitlines()), 1)
            if any(cell.strip() for cell in row) and not row[0].lstrip().startswith("#")]
    if not rows:
        raise WatchlistError(f"The watchlist {path} is empty.")

    header = [cell.strip().lower() for cell in rows[0][1]]
    positions = {
        field: next((header.index(name) for name in names if name in header), None)
        for field, names in _COLUMNS.items()
    }
    if positions["number"] is not None:
        rows = rows[1:]
    elif any(len(row) > 1 for _, row in rows):
        raise WatchlistError(
            f"The watchlist {path} has several columns and none is headed 'number'."
        )
    else:
        positions["number"] = 0

    entries: list[Entry] = []
    unusable: list[int] = []
    for line, row in rows:
        values = {
            field: row[i].strip() or None
            for field, i in positions.items() if i is not None and i < len(row)
        }
        parsed = parse_phone(values.get("number") or "")
        if parsed is None:
            unusable.append(line)
            continue
        entries.append(Entry(**(values | {"number": parsed[0]})))

    if unusable:
        logger.warning(
            "Watchlist %s: %d row(s) are not +1 numbers and cannot match: line %s",
            path.name, len(unusable), ", ".join(map(str, unusable[:20])),
        )
    if not entries:
        raise WatchlistError(f"The watchlist {path} has no +1 number in it.")
    return Watchlist(entries)
