"""Column matching and normalization shared by every bulk dataset.

Government files rename and re-pad their headers between releases, so columns
are matched case-insensitively on substrings rather than by exact name. A
required column that cannot be matched raises BulkSchemaError; an unmatched
header is reported so drift shows up in the sync log instead of silently
becoming a column of nulls.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from ratecenter.exceptions import BulkSchemaError

logger = logging.getLogger(__name__)

# Legal-entity suffixes stripped when building a company_norm bridge key.
#
# Legal form and connecting words only. This list used to drop TELEPHONE,
# TELECOM, COMMUNICATIONS, US and AMERICA as well, which made one name of
# "Communications Corp. of Indiana" and "Indiana Telephone Company", and gave
# the first the second's removal order. In this industry those words are the
# name. Against the December 2026 data, keeping them costs 0.6% of matched
# blocks and takes the carriers whose name fits several filers from 119 to 28.
_LEGAL_SUFFIXES = (
    "LLC|L L C|INC|INCORPORATED|CORP|CORPORATION|CO|COMPANY|LP|L P|LLP|PLC|"
    "LTD|LIMITED|SA|SA DE CV|PARTNERSHIP|OF|THE|AND"
)

# The same word written two ways, which is not the same as two words.
_SPELLINGS = (
    (r"\bTELECOMMUNICATIONS?\b", "TELECOM"),
    (r"\bCOMMUNICATION\b", "COMMUNICATIONS"),
)


@dataclass(frozen=True)
class ColumnSpec:
    """One target column and the header substrings that may carry it."""

    name: str
    patterns: tuple[str, ...]
    required: bool = False
    exclude: tuple[str, ...] = ()


@dataclass
class ColumnMatch:
    """Result of matching a file's headers against a dataset's specs."""

    positions: dict[str, int] = field(default_factory=dict)
    matched_headers: dict[str, str] = field(default_factory=dict)
    unmapped: list[str] = field(default_factory=list)

    def index(self, name: str) -> int | None:
        return self.positions.get(name)


def normalize_header(raw: str) -> str:
    """Lowercase, de-pad, and collapse a header for substring matching."""
    h = (raw or "").strip().lower()
    h = h.replace("_", " ")
    return re.sub(r"\s+", " ", h)


def match_columns(
    headers: list[str],
    specs: list[ColumnSpec],
    *,
    dataset: str,
    ignore: set[str] | None = None,
) -> ColumnMatch:
    """Map target column names to header positions.

    Exact matches win over substring matches, and each header is claimed at
    most once. Raises BulkSchemaError listing every required column that could
    not be matched — never a partial load.

    `ignore` names headers the caller handles structurally (Form 499's 59
    per-jurisdiction flags, for instance) so they are not reported as drift.
    """
    ignored = ignore or set()
    normalized = [normalize_header(h) for h in headers]
    claimed: set[int] = set()
    result = ColumnMatch()

    def _try(spec: ColumnSpec, exact: bool) -> bool:
        for pattern in spec.patterns:
            for idx, header in enumerate(normalized):
                if idx in claimed:
                    continue
                hit = header == pattern if exact else pattern in header
                if not hit:
                    continue
                if any(bad in header for bad in spec.exclude):
                    continue
                claimed.add(idx)
                result.positions[spec.name] = idx
                result.matched_headers[spec.name] = headers[idx]
                return True
        return False

    for exact in (True, False):
        for spec in specs:
            if spec.name in result.positions:
                continue
            _try(spec, exact)

    missing = [s.name for s in specs if s.required and s.name not in result.positions]
    if missing:
        raise BulkSchemaError(
            dataset,
            f"required column(s) not found in file header: {', '.join(missing)}. "
            f"Headers seen: {', '.join(headers)}",
        )

    result.unmapped = [
        headers[i]
        for i in range(len(headers))
        if i not in claimed and normalized[i] not in ignored
    ]
    if result.unmapped:
        logger.warning(
            "%s: %d unmapped column(s) in source file: %s",
            dataset,
            len(result.unmapped),
            ", ".join(repr(h) for h in result.unmapped),
        )

    return result


# --- Python-side normalizers (used by the xlsx loader and by tests) ---


def normalize_ocn(raw: str | None) -> str | None:
    """OCNs are 4 alphanumeric chars; zero-pad short ones so joins line up."""
    if raw is None:
        return None
    val = str(raw).strip().strip('"').strip().upper()
    if not val:
        return None
    if len(val) < 4:
        return val.rjust(4, "0")
    if len(val) > 4:
        logger.warning("OCN longer than 4 characters, keeping raw: %r", val)
    return val


def normalize_frn(raw: str | None) -> str | None:
    """FRNs are 10 digits. RMD and Form 499 pad them differently."""
    if raw is None:
        return None
    digits = re.sub(r"\D", "", str(raw))
    if not digits:
        return None
    if len(digits) < 10:
        return digits.rjust(10, "0")
    if len(digits) > 10:
        logger.warning("FRN longer than 10 digits, keeping raw: %r", raw)
    return digits


def normalize_company(raw: str | None) -> str | None:
    """Build the bridge key used to join carrier names to FCC entity names.

    NANPA suffixes company names with a state ("BANDWIDTH.COM CLEC, LLC - LA")
    and embeds DBAs; the FCC files do neither. Both are stripped here so the
    OCN-to-entity bridge has something to match on.

    Two names share a key only when they are the same name apart from legal
    form, punctuation and spacing. A bridge that finds nobody is a gap; one
    that finds the wrong company puts its enforcement record on a stranger.
    """
    if raw is None:
        return None
    val = str(raw).upper().strip().strip('"').strip()
    if not val:
        return None
    val = re.sub(r"\s+-\s+[A-Z]{2}$", " ", val)
    val = re.sub(r"\bD/?B/?A\b.*$", " ", val)
    val = re.sub(r"\bFKA\b.*$", " ", val)
    val = re.sub(r"[^A-Z0-9 ]", " ", val)
    for pattern, spelling in _SPELLINGS:
        val = re.sub(pattern, spelling, val)
    val = re.sub(rf"\b({_LEGAL_SUFFIXES})\b", " ", val)
    val = re.sub(r"\s+", "", val)
    return val or None


def parse_bool(raw: str | None) -> bool | None:
    """Y/N style flags. Anything else (including 'N/A') stays None."""
    if raw is None:
        return None
    val = str(raw).strip().upper()
    if val in ("Y", "YES", "TRUE", "T", "1", "X"):
        return True
    if val in ("N", "NO", "FALSE", "F", "0"):
        return False
    return None


def clean_text(raw: object) -> str | None:
    if raw is None:
        return None
    val = str(raw).strip().strip('"').strip()
    return val or None


# --- SQL-side normalizers ---
#
# The three delimited files are normalized inside DuckDB rather than in Python:
# 1.4M block rows through a Python loop is a minute of CPU for no benefit.


def sql_text(expr: str) -> str:
    return f"nullif(trim(both '\"' from trim({expr})), '')"


def sql_ocn(expr: str) -> str:
    inner = f"upper({sql_text(expr)})"
    return (
        f"CASE WHEN {inner} IS NULL THEN NULL "
        f"WHEN length({inner}) < 4 THEN lpad({inner}, 4, '0') "
        f"ELSE {inner} END"
    )


def sql_frn(expr: str) -> str:
    digits = f"regexp_replace({sql_text(expr)}, '[^0-9]', '', 'g')"
    return (
        f"CASE WHEN nullif({digits}, '') IS NULL THEN NULL "
        f"WHEN length({digits}) < 10 THEN lpad({digits}, 10, '0') "
        f"ELSE {digits} END"
    )


def sql_date(expr: str) -> str:
    # An ISO timestamp is a date with a time bolted on: the Socrata API
    # writes `2021-08-12T00:00:00.000` where its retired export wrote a bare
    # date. Anchored on the full date so `01-OCT-93` keeps its T.
    expr = f"regexp_replace({sql_text(expr)}, '^(\\d{{4}}-\\d{{2}}-\\d{{2}})T.*$', '\\1')"
    return (
        f"try_cast(try_strptime({expr}, "
        f"['%m/%d/%Y', '%Y-%m-%d', '%d-%b-%y', '%m/%d/%y']) AS DATE)"
    )


def sql_bool(expr: str) -> str:
    upper = f"upper({sql_text(expr)})"
    return (
        f"CASE WHEN {upper} IN ('Y', 'YES', 'TRUE', 'T', '1', 'X') THEN TRUE "
        f"WHEN {upper} IN ('N', 'NO', 'FALSE', 'F', '0') THEN FALSE ELSE NULL END"
    )


def sql_contact_phone(expr: str) -> str:
    """A registration contact number as digits, or NULL when it is not one.

    Ten digits at least, a leading country code 1 dropped, and the numbers
    people type to get past a required field left out: they would tie every
    filer that used one to every other.
    """
    digits = f"regexp_replace(coalesce({expr}, ''), '[^0-9]', '', 'g')"
    digits = f"regexp_replace({digits}, '^1(\\d{{10}})$', '\\1')"
    return (
        f"CASE WHEN length({digits}) < 10 THEN NULL "
        f"WHEN replace({digits}, left({digits}, 1), '') = '' THEN NULL "
        f"WHEN {digits} IN ('1234567890', '0123456789') THEN NULL "
        f"ELSE {digits} END"
    )


def sql_company_norm(expr: str) -> str:
    """SQL twin of normalize_company(); keep the two in step."""
    val = f"upper({sql_text(expr)})"
    val = f"regexp_replace({val}, '\\s+-\\s+[A-Z]{{2}}$', ' ')"
    val = f"regexp_replace({val}, '\\bD/?B/?A\\b.*$', ' ')"
    val = f"regexp_replace({val}, '\\bFKA\\b.*$', ' ')"
    val = f"regexp_replace({val}, '[^A-Z0-9 ]', ' ', 'g')"
    for pattern, spelling in _SPELLINGS:
        val = f"regexp_replace({val}, '{pattern}', '{spelling}', 'g')"
    val = f"regexp_replace({val}, '\\b({_LEGAL_SUFFIXES})\\b', ' ', 'g')"
    val = f"regexp_replace({val}, '\\s+', '', 'g')"
    return f"nullif({val}, '')"
