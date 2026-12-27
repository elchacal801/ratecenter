"""Files of phone numbers, read the same way by every command that takes one.

A plain list with one number to a line, or a table with a column headed
`number` (or `phone`, or one of the other names below). What cannot be used is
counted and named rather than dropped in silence, because a run that quietly
covered half a list reads exactly like one that covered all of it.
"""

from __future__ import annotations

import codecs
import csv
import re
from dataclasses import dataclass, field
from pathlib import Path

# Headings that mean "the phone number is in this column". The first is the
# documented one. Compared in lower case with everything else made "_".
NUMBER_HEADINGS = (
    "number", "phone", "phone_number", "e164", "telephone", "telephone_number", "tel",
    "phone_no", "mobile", "mobile_number", "cell", "cell_phone", "caller_id",
)

# How a file that is not text starts, and what to call it.
_NOT_TEXT = (
    (b"PK\x03\x04", "a spreadsheet or another zipped document"),
    (b"\xd0\xcf\x11\xe0", "an old Excel or Word document"),
    (b"%PDF", "a PDF"),
)


class InputError(ValueError):
    """The file cannot be used, and why."""


@dataclass
class Numbers:
    """What a file held, in the order it was first seen."""

    e164: list[str] = field(default_factory=list)
    # (line, text) of everything that is not a US or Canadian number.
    unusable: list[tuple[int, str]] = field(default_factory=list)
    repeats: int = 0
    extensions: int = 0


def heading(cell: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", cell.strip().lower()).strip("_")


def read_text(path: Path) -> str:
    """The text of a file saved by a person, whichever program saved it.

    Excel writes a byte-order mark or UTF-16 depending on the menu entry, and
    plain Windows-1252 from the one most people pick.
    """
    try:
        data = Path(path).expanduser().read_bytes()
    except OSError as exc:
        raise InputError(f"Could not read {path}: {exc.strerror or exc}") from None
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            raise InputError(f"{path} is not a text file.") from None
    for magic, kind in _NOT_TEXT:
        if data.startswith(magic):
            raise InputError(
                f"{path} is {kind}, not text. Save it as CSV, with the phone numbers in a "
                "column headed 'number'."
            )
    if b"\x00" in data:
        raise InputError(f"{path} is not a text file.")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def table_rows(text: str) -> list[tuple[int, list[str]]]:
    """(line, cells) for each row that is not blank or a `#` comment.

    Split on whichever of comma, semicolon and tab finds a number heading in
    the first row, since the list separator depends on the computer's region.
    """
    first: list[tuple[int, list[str]]] = []
    for delimiter in ",;\t":
        reader = csv.reader(text.splitlines(), delimiter=delimiter)
        rows = [
            (reader.line_num, row) for row in reader
            if any(cell.strip() for cell in row) and not row[0].lstrip().startswith("#")
        ]
        if rows and any(heading(cell) in NUMBER_HEADINGS for cell in rows[0][1]):
            return rows
        first = first or rows
    return first


def read_numbers(path: Path, *, strict: bool = True) -> Numbers:
    """Every different phone number in a file, or InputError if it holds none."""
    from ratecenter.enricher import extension_of, parse_phone

    path = Path(path).expanduser()
    if not path.exists():
        raise InputError(f"Input file not found: {path}")
    text = read_text(path)
    rows = table_rows(text)
    if not rows:
        raise InputError(f"{path} is empty.")

    headings = [heading(cell) for cell in rows[0][1]]
    column = next((headings.index(name) for name in NUMBER_HEADINGS if name in headings), None)
    if column is not None:
        cells = [(line, row[column] if column < len(row) else "") for line, row in rows[1:]]
    else:
        # A list. A line may hold a comma of its own, so it is read whole
        # unless the rest of its cells are empty.
        lines = text.splitlines()
        cells = []
        for line, row in rows:
            filled = [cell for cell in row if cell.strip()]
            cells.append((line, filled[0] if len(filled) == 1 else lines[line - 1]))

    found = Numbers()
    seen: dict[str, None] = {}
    for line, raw in cells:
        parsed = parse_phone(raw, strict=strict)
        if parsed is None:
            found.unusable.append((line, raw.strip()))
        elif parsed[0] in seen:
            found.repeats += 1
        else:
            seen[parsed[0]] = None
            found.extensions += extension_of(raw) is not None
    found.e164 = list(seen)
    if not found.e164:
        hint = (
            " It has several columns; head the one with the phone numbers 'number'."
            if column is None and any(len(row) > 1 for _, row in rows)
            else ""
        )
        raise InputError(f"No US or Canadian phone numbers in {path}.{hint}")
    return found


def target(e164: str) -> dict[str, str]:
    """The parts of a +1 number the correlation code works with."""
    return {"e164": e164, "npa": e164[2:5], "nxx": e164[5:8], "xxxx": e164[8:]}
