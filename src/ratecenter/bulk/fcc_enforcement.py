"""FCC enforcement actions, extracted from the PDF appendices that publish them.

The Robocall Mitigation Database export has no government-action column, and
the orders that remove a provider are published only as PDF appendices to
Enforcement Bureau public notices. `warehouse.record_rmd_snapshot` infers a
removal by watching a provider disappear between two exports, which works from
the first snapshot forward and says nothing about the past. This module reads
the orders themselves, so an action from before the warehouse existed is still
available, and so a removal can be attributed to an actual order rather than
merely observed.

**These documents are not a dataset.** They are prose public notices with a
table bolted on, and the table's shape varies between them: some carry an FRN
column, some list company names only, some are numbered lists rather than ruled
tables. Two extractors run over every page and their results are merged:

* ruled-table extraction, for documents with real table borders
* line extraction, for numbered lists and whitespace-aligned columns

Both are deliberately noisy, and everything downstream is built to make that
safe: every row keeps the page and the verbatim line it came from, boilerplate
is rejected by an explicit deny-list rather than by position, and a document
that yields implausibly little is a loud failure rather than a quiet zero. A
wrong provider in an enforcement table is worse than a missing one.
"""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path

from ratecenter.bulk import LoadResult, Payload
from ratecenter.bulk.columns import normalize_company, normalize_frn
from ratecenter.exceptions import BulkSchemaError

logger = logging.getLogger(__name__)

NAME = "fcc_enforcement"
TABLE = "fcc_enforcement"

MANIFEST = Path(__file__).resolve().parent.parent / "data" / "fcc_enforcement_documents.csv"

# What kind of action a document records. Kept coarse on purpose: the FCC's own
# vocabulary varies between notices and over-classifying would be inventing
# distinctions the documents do not consistently draw.
ACTIONS = ("removal", "cease_and_desist", "blocking_order", "other")

# An FCC Registration Number is exactly ten digits.
_FRN = re.compile(r"(?<!\d)(\d{10})(?!\d)")
# An RMD filing ID: "RMD0007721". This, not the FRN, is what the removal orders
# actually list, and it joins straight to rmd_filings.filing_id -- an exact key,
# where a company name is only ever a guess.
_RMD_ID = re.compile(r"(?<![A-Za-z0-9])(RMD\d{6,8})(?![0-9])", re.I)
# "12. Some Provider LLC" or "12) Some Provider LLC"
_NUMBERED = re.compile(r"^\s*\d{1,4}\s*[.)]\s+(?P<name>\S.*)$")
# "12 Some Provider LLC" -- an unruled table whose index column is separated by
# nothing but a space, which is what an unruled appendix extracts as.
_LEADING_NUMBER = re.compile(r"^\s*(?P<index>\d{1,4})\s+(?P<rest>\S.*)$")
# A leading number is only an index if the page's leading numbers step by one.
# "360 Communications LLC" would otherwise lose its first word, and prose
# beginning "47 CFR..." would otherwise become a provider.
_INDEX_QUORUM = 3
_INDEX_MONOTONIC = 0.8

# Lines that are page furniture, not providers. Matched case-insensitively
# against the whole line, so a company whose name merely contains one of these
# words is unaffected.
_BOILERPLATE = re.compile(
    r"^\s*(?:"
    r"appendix\s*[a-z0-9]*|attachment\s*[a-z0-9]*|table\s+of\s+contents|"
    r"provider\s*(?:name)?|company\s*(?:name)?|name\s+of\s+provider|"
    r"entity|filer(?:\s*id)?|frn|no\.?|num(?:ber)?|#|state|country|date|"
    r"federal\s+communications\s+commission|"
    r"(?:da|fcc)\s*\d{2}-\d+|"
    r"page\s+\d+(?:\s+of\s+\d+)?|\d+|"
    # The footer a browser adds when printing the .txt or PDF to paper:
    # "https://docs.fcc.gov/public/attachments/DA-25-694A1.txt 8/21/26, 4:57 AM"
    r"https?://\S+.*|"
    r"[-–—_\s.]*"
    r")\s*$",
    re.I,
)

# A provider name has to look like one. These bounds reject stray table
# fragments without needing to know the document's layout.
_MIN_NAME = 3
_MAX_NAME = 120
_MAX_NAME_WORDS = 12

# FCC orders number their *paragraphs*, so "1. By this Order, the Enforcement
# Bureau..." is indistinguishable from "1. Some Provider LLC" by shape alone.
# What separates them is grammar: prose leans on lowercase function words and a
# company name does not. A name that keeps its capitals ("The Net Calls, LLC")
# is unaffected, and one that genuinely contains a couple ("Voice of the People
# LLC") stays under the threshold.
_FUNCTION_WORDS = re.compile(
    r"\b(?:the|this|that|these|those|of|and|to|for|with|by|from|which|shall|"
    r"must|has|have|had|is|are|was|were|been|its|their|our|not|any|each|such)\b",
    re.I,
)
_MAX_FUNCTION_WORDS = 2

# The rest of what a body paragraph or a footnote looks like. Grammar alone let
# nine lines through on the two real orders -- "Id.", "See 47 CFR § 64.6305(g).",
# "Under the amended rule, voice service providers, gateway providers, and
# non-gateway" -- because a capitalised first word is not a lowercase function
# word and a citation has no function words at all.
#
# These apply only to a candidate carrying neither an RMD filing ID nor an FRN.
# A row with an exact key is an appendix entry whatever its grammar, and
# second-guessing it would lose real providers.
_CITATION_ONLY = re.compile(r"^(?:id|ibid)\.?$", re.I)
_CITATION_OPENER = re.compile(
    r"^(?:see\s+also|but\s+see|see|accord|compare|cf\.|e\.g\.|i\.e\.)\b", re.I
)
_CITATION_MARKER = re.compile(
    r"(?:\bsupra\b|\binfra\b|\bparas?\.|\bnotes?\s+\d|§|\bC\.?\s?F\.?\s?R\.?\b|"
    r"\bU\.?\s?S\.?\s?C\.?\b|\bFCC\s+Rcd\b|\bslip\s+op\b)",
    re.I,
)
# Two sentences on one line: "...obligations.  Section 64.6305". No company
# name carries a sentence boundary.
_SENTENCE_BREAK = re.compile(r"[.!?]\s+[A-Z]")
# A comma-heavy long line is a sentence or a citation string. A company name
# reaches one comma ("Kall8, Inc."); it does not reach two at this length.
_PROSE_COMMAS = 2
_PROSE_WORDS = 8

# Below this, extraction is assumed to have failed rather than to have found a
# genuinely tiny appendix. Overridable per document in the manifest.
DEFAULT_MIN_ROWS = 5


@dataclass(frozen=True)
class Document:
    """One published notice, and what it is."""

    document_id: str
    action: str
    action_date: date | None
    title: str | None = None
    url: str | None = None
    expected_rows: int | None = None
    notes: str | None = None

    @property
    def min_rows(self) -> int:
        if self.expected_rows:
            # Allow for an appendix the notice miscounts, but not for silence.
            return max(1, int(self.expected_rows * 0.5))
        return DEFAULT_MIN_ROWS


@dataclass(frozen=True)
class _Candidate:
    """One extracted row, before it is deduplicated and stored."""

    rmd_id: str | None
    frn: str | None
    company: str | None
    source_line: str


def _identifiers(text: str) -> tuple[str | None, str | None]:
    """(rmd_id, frn) found anywhere in a line or joined table row."""
    rmd = _RMD_ID.search(text)
    frn = _FRN.search(text)
    return (
        rmd.group(1).upper() if rmd else None,
        normalize_frn(frn.group(1)) if frn else None,
    )


def _require_pdfplumber():
    try:
        import pdfplumber
    except ImportError as exc:  # pragma: no cover - exercised by the message
        raise BulkSchemaError(
            NAME,
            "reading FCC enforcement PDFs needs pdfplumber: "
            "pip install 'ratecenter[pdf]'",
        ) from exc
    return pdfplumber


def _is_prose(name: str) -> str | None:
    """Why this line is body text rather than a provider, or None if it is not.

    Returns the reason so the rejection can be logged: a dropped row has to be
    accountable, and "which line, and on what grounds" is what makes it so.
    """
    if _CITATION_ONLY.match(name):
        return "citation"
    if _CITATION_OPENER.match(name):
        return "citation opener"
    if _CITATION_MARKER.search(name):
        return "citation marker"
    if _SENTENCE_BREAK.search(name):
        return "sentence boundary"
    if name.count(",") >= _PROSE_COMMAS and len(name.split()) >= _PROSE_WORDS:
        return "comma-heavy prose"
    return None


def _clean_name(raw: str | None, *, has_identifier: bool = False) -> str | None:
    """Trim a candidate provider name, or reject it.

    `has_identifier` says the row carries an RMD filing ID or an FRN. Those
    rows keep their name as the document wrote it: the grammar tests exist to
    tell prose from a name when there is no key to settle it, and applying
    them to a keyed row only discards the name of a provider already known to
    be in the appendix.
    """
    if not raw:
        return None
    name = re.sub(r"\s+", " ", str(raw)).strip()
    name = _RMD_ID.sub("", name).strip()
    # Drop a trailing FRN and any leading list number that came along with it.
    # A trailing period is left alone: it is usually part of the name ("Inc.",
    # "Co."), and a case file should show the provider as the document wrote it.
    name = _FRN.sub("", name).strip(" ;,|\t").lstrip(". ")
    name = re.sub(r"^\d{1,4}\s*[.)]\s*", "", name).strip()
    # A dot-leader table of contents line: "Provider .......... 14"
    name = re.sub(r"[.…]{3,}\s*\d*$", "", name).strip()
    if len(name) < _MIN_NAME or len(name) > _MAX_NAME:
        return None
    if _BOILERPLATE.match(name):
        return None
    # Needs at least two letters: one letter plus punctuation is table debris,
    # and no real carrier name is shorter than that.
    if len(re.findall(r"[A-Za-z]", name)) < 2:
        return None
    if len(name.split()) > _MAX_NAME_WORDS:
        return None
    if has_identifier:
        return name
    if len(_FUNCTION_WORDS.findall(name)) > _MAX_FUNCTION_WORDS:
        logger.info("%s: rejected prose-shaped candidate: %r", NAME, name[:80])
        return None
    if reason := _is_prose(name):
        logger.info("%s: rejected %s, not a provider: %r", NAME, reason, name[:80])
        return None
    return name


def _dedupe_key(candidate: _Candidate) -> str:
    """Identity for merging the two extractors' views of the same provider.

    The RMD filing ID first: it is what the removal orders actually list, and
    it joins straight to rmd_filings. Then the FRN, then the normalized name
    -- and nothing more. An earlier version also stripped a leading number here, to reconcile
    a table's index column with the way line extraction reads it into the name.
    That collapsed every company whose name begins with a number onto one key:
    "301 Communications" and "302 Communications" became the same provider.
    The index is removed during extraction instead, where a monotonic sequence
    distinguishes it from a name (see `_has_index_column`), so both extractors
    already agree by the time they get here.
    """
    if candidate.rmd_id:
        return f"rmd:{candidate.rmd_id}"
    if candidate.frn:
        return f"frn:{candidate.frn}"
    return f"name:{normalize_company(candidate.company)}"


def _rows_from_table(table: list[list[str | None]]) -> list[_Candidate]:
    """Candidates from one ruled table, ignoring its header row."""
    found: list[_Candidate] = []
    for cells in table:
        joined = " ".join(c for c in cells if c)
        if not joined.strip() or _BOILERPLATE.match(joined.strip()):
            continue
        rmd_id, frn = _identifiers(joined)
        # The name is the longest cell that survives cleaning: column order
        # varies between documents, so position cannot be relied on.
        names = [
            n for n in
            (_clean_name(c, has_identifier=bool(rmd_id or frn)) for c in cells if c)
            if n
        ]
        if not names and not rmd_id:
            continue
        found.append(_Candidate(
            rmd_id, frn, max(names, key=len) if names else None, "table row",
        ))
    return found


def _has_index_column(lines: list[str]) -> bool:
    """Whether this page's leading numbers are a row index.

    Decided by whether they count upwards, not by how they are spaced. An
    unruled appendix extracts its index with a single space, exactly like a
    company whose name starts with a number and exactly like prose citing
    "47 CFR"; only the sequence tells them apart.
    """
    numbers = [
        int(m.group("index"))
        for m in (_LEADING_NUMBER.match(line) for line in lines)
        if m
    ]
    if len(numbers) < _INDEX_QUORUM:
        return False
    # Increments of exactly one, not merely rising. Real numeric company names
    # ("360 Communications", "8x8", "911 Datamaster") do not step by one down a
    # page; an index always does. A page listing "301, 302, 303 Communications"
    # in order would still fool this, and nothing short of reading the column
    # header could tell the difference -- but real appendices are alphabetical,
    # so that ordering does not arise.
    consecutive = sum(1 for a, b in zip(numbers, numbers[1:]) if b == a + 1)
    return consecutive >= _INDEX_MONOTONIC * (len(numbers) - 1)


_BARE_RMD_ID = re.compile(r"^\s*RMD\d{6,8}\s*$", re.I)


def _is_stacked(lines: list[str]) -> bool:
    """Whether table cells were written one to a line, ID above name.

    The 2026 orders are rendered this way. Decided by most IDs standing alone:
    DA 25-694 ends with three that stand alone because the order names nobody
    for them, and borrowing the line below would invent a provider.
    """
    keyed = [line for line in lines if _RMD_ID.search(line)]
    return bool(keyed) and 2 * sum(1 for k in keyed if _BARE_RMD_ID.match(k)) > len(keyed)


def _rows_from_lines(text: str) -> list[_Candidate]:
    """Candidates from free text: identifier rows, numbered lists, columns."""
    lines = [
        line for line in text.splitlines()
        if line.strip() and not _BOILERPLATE.match(line)
    ]
    indexed = _has_index_column(lines)
    stacked = _is_stacked(lines)
    found: list[_Candidate] = []

    for position, line in enumerate(lines):
        rmd_id, frn = _identifiers(line)
        numbered = _NUMBERED.match(line)
        bare = _LEADING_NUMBER.match(line) if indexed else None

        if numbered:
            raw = numbered.group("name")
        elif bare:
            raw = bare.group("rest")
        elif rmd_id or frn:
            raw = line
        else:
            continue

        name = _clean_name(raw, has_identifier=bool(rmd_id or frn))
        if stacked and name is None and _BARE_RMD_ID.match(line):
            below = lines[position + 1] if position + 1 < len(lines) else ""
            if not any(_identifiers(below)):
                name = _clean_name(below, has_identifier=True)
        # An identifier with no name is still a real entry: the DA 25-694
        # appendix ends with several. Recording the ID with a null company is
        # right; dropping the row would understate the order.
        if not name and not rmd_id:
            continue
        found.append(_Candidate(rmd_id, frn, name, line.strip()))
    return found


def parse_pdf(content: bytes, document: Document) -> list[dict]:
    """Extract provider rows from one published notice.

    Raises rather than returning a short list when the document yields no text
    at all, or implausibly few rows: a silently empty appendix would read as
    "no providers were sanctioned", which is the opposite of the truth.
    """
    pdfplumber = _require_pdfplumber()
    now = datetime.now(UTC).replace(tzinfo=None)
    seen: set[str] = set()
    rows: list[dict] = []
    pages_with_text = 0

    try:
        pdf = pdfplumber.open(io.BytesIO(content))
    except Exception as exc:
        raise BulkSchemaError(NAME, f"{document.document_id}: unreadable PDF ({exc})") from exc

    with pdf:
        for page_number, page in enumerate(pdf.pages, start=1):
            text = page.extract_text() or ""
            if text.strip():
                pages_with_text += 1

            # Ruled-table extraction first: it keeps the index column separate
            # from the name, so where both extractors see a row, its version is
            # the cleaner one and wins the dedupe below.
            candidates: list[_Candidate] = []
            try:
                for table in page.extract_tables() or []:
                    candidates.extend(_rows_from_table(table))
            except Exception:
                logger.warning(
                    "%s: table extraction failed on page %d, falling back to lines",
                    document.document_id, page_number,
                )
            candidates.extend(_rows_from_lines(text))
            rows.extend(_accept(candidates, document, page_number, now, seen))

    if pages_with_text == 0:
        raise BulkSchemaError(
            NAME,
            f"{document.document_id}: no extractable text. This is a scanned "
            "image; run it through OCR before importing.",
        )
    _check_yield(rows, document, pages=len(pdf.pages))
    return rows


def _accept(
    candidates: list[_Candidate],
    document: Document,
    page_number: int,
    now: datetime,
    seen: set[str],
) -> list[dict]:
    """Turn candidates into stored rows, dropping ones already recorded."""
    rows: list[dict] = []
    for candidate in candidates:
        key = _dedupe_key(candidate)
        if key in seen:
            continue
        seen.add(key)
        rows.append({
            "rmd_id": candidate.rmd_id,
            "frn": candidate.frn,
            "company": candidate.company,
            "company_norm": (
                normalize_company(candidate.company) if candidate.company else None
            ),
            "action": document.action,
            "action_date": document.action_date,
            "document_id": document.document_id,
            "document_title": document.title,
            "source_url": document.url,
            "page": page_number,
            "source_line": candidate.source_line[:300],
            "loaded_at": now,
        })
    return rows


def parse_text(text: str, document: Document) -> list[dict]:
    """Extract provider rows from the plain-text rendering of a notice.

    Every FCC document is published as .txt alongside the PDF, at a URL derived
    from its number. That is the format to prefer: no layout to reconstruct, no
    column geometry to guess, and no pdfplumber dependency. The text carries no
    page breaks, so rows are attributed to page 0.
    """
    if not text.strip():
        raise BulkSchemaError(NAME, f"{document.document_id}: file is empty")
    now = datetime.now(UTC).replace(tzinfo=None)
    # A provider discussed in the body is met there first, without a name. The
    # appendix entry that names it has to win, so named candidates go first.
    candidates = sorted(_rows_from_lines(text), key=lambda c: c.company is None)
    rows = _accept(candidates, document, 0, now, set())
    _check_yield(rows, document, pages=1)
    return rows


def _check_yield(rows: list[dict], document: Document, *, pages: int) -> None:
    """Refuse a suspiciously thin extraction; flag a suspiciously fat one."""
    if len(rows) < document.min_rows:
        raise BulkSchemaError(
            NAME,
            f"{document.document_id}: extracted only {len(rows)} provider(s) from "
            f"{pages} page(s), below the {document.min_rows} expected. The layout "
            "is probably not one this reads; inspect the document rather than "
            "trusting a short list.",
        )
    if document.expected_rows and len(rows) > document.expected_rows * 1.25:
        # Not fatal -- a notice can undercount its own appendix -- but a large
        # overshoot usually means one provider was extracted twice.
        logger.warning(
            "%s: %s extracted %d provider(s) against a stated %d; check for "
            "duplicate rows before relying on the count",
            NAME, document.document_id, len(rows), document.expected_rows,
        )
    identified = sum(1 for r in rows if r["rmd_id"] or r["frn"])
    logger.info(
        "%s: %s yielded %d provider(s), %d with an exact identifier",
        NAME, document.document_id, len(rows), identified,
    )


COLUMNS = [
    "rmd_id", "frn", "company", "company_norm",
    "action", "action_date", "document_id",
    "document_title", "source_url", "page", "source_line", "loaded_at",
]


def store(wh, rows: list[dict]) -> int:
    """Insert rows, replacing anything previously loaded for the same document.

    Re-importing a corrected copy of a notice must not double-count it.
    """
    if not rows:
        return 0
    document_id = rows[0]["document_id"]
    return wh.append_rows_for_source(
        TABLE,
        COLUMNS,
        [tuple(r[c] for c in COLUMNS) for r in rows],
        source=document_id,
        source_column="document_id",
    )


TEXT_URL = "https://docs.fcc.gov/public/attachments/{document_id}A1.txt"


def text_url_for(document_id: str) -> str:
    """The plain-text rendering of a notice, derived from its number.

    Every FCC document is published as .txt alongside the PDF at a predictable
    address, so the URL does not have to be recorded per document -- which is
    what made an earlier version leave the manifest's url column blank.
    """
    return TEXT_URL.format(document_id=document_id.strip().upper())


def parse_document(content: bytes, document: Document, *, is_text: bool) -> list[dict]:
    """Parse a notice from either rendering. Text is preferred where available."""
    if is_text:
        return parse_text(content.decode("utf-8", errors="replace"), document)
    return parse_pdf(content, document)


def load_file(wh, path: Path, document: Document) -> dict:
    """Import one downloaded notice. The path that needs no network access.

    A .txt file is read as text and a .pdf as a PDF; anything else is sniffed,
    because a notice saved without an extension is still worth importing.
    """
    path = Path(path).expanduser()
    if not path.exists():
        raise BulkSchemaError(NAME, f"file not found: {path}")
    content = path.read_bytes()
    is_text = path.suffix.lower() == ".txt" or (
        path.suffix.lower() != ".pdf" and not content.startswith(b"%PDF")
    )
    rows = parse_document(content, document, is_text=is_text)
    count = store(wh, rows)
    return {
        "document_id": document.document_id,
        "rows": count,
        "identified": sum(1 for r in rows if r["rmd_id"] or r["frn"]),
        "format": "text" if is_text else "pdf",
        "action": document.action,
        "action_date": document.action_date,
    }


LETTERS = Path(__file__).resolve().parent.parent / "data" / "fcc_cease_and_desist.csv"


def load_cease_and_desist(wh, path: Path | None = None) -> dict:
    """Import the shipped cease-and-desist recipient list.

    The FCC's index of these letters is an HTML page whose link text names each
    recipient ("Vultik Letter"). Mining company names out of that automatically
    would produce guesses, so the list is a reviewed transcription instead, and
    it is shipped rather than fetched.

    These letters carry no RMD filing ID and no FRN, so every row here can only
    ever match on company name. That is recorded honestly: `matched_by` comes
    back as "company_name", not as an exact identifier.
    """
    import csv

    source = path or LETTERS
    if not source.exists():
        raise BulkSchemaError(NAME, f"cease-and-desist list not found: {source}")

    now = datetime.now(UTC).replace(tzinfo=None)
    grouped: dict[str, list[dict]] = {}
    skipped = 0

    with source.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(line for line in handle if not line.startswith("#")):
            company = _clean_name(row.get("company"))
            document_id = (row.get("document_id") or "").strip()
            if not company or not document_id:
                logger.warning("%s: unusable cease-and-desist row %r", NAME, row)
                skipped += 1
                continue
            grouped.setdefault(document_id, []).append({
                "rmd_id": None,
                "frn": None,
                "company": company,
                "company_norm": normalize_company(company),
                "action": "cease_and_desist",
                "action_date": _parse_date(row.get("action_date")),
                "document_id": document_id,
                "document_title": (row.get("campaign") or "").strip() or None,
                "source_url": CND_INDEX_URL,
                "page": 0,
                "source_line": f"{company} Letter",
                "loaded_at": now,
            })

    if not grouped:
        raise BulkSchemaError(NAME, "no usable rows in the cease-and-desist list")

    total = sum(store(wh, rows) for rows in grouped.values())
    logger.info(
        "%s: %d cease-and-desist recipient(s) across %d notice(s)",
        NAME, total, len(grouped),
    )
    return {"rows": total, "notices": len(grouped), "skipped": skipped}


CND_INDEX_URL = "https://www.fcc.gov/robocall-facilitators-must-cease-and-desist"


def read_manifest(path: Path | None = None) -> list[Document]:
    """Documents this build knows about. Analysts add rows as they find them."""
    import csv

    source = path or MANIFEST
    if not source.exists():
        logger.warning("%s: manifest missing at %s", NAME, source)
        return []
    documents: list[Document] = []
    with source.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(line for line in handle if not line.startswith("#")):
            document_id = (row.get("document_id") or "").strip()
            action = (row.get("action") or "other").strip()
            if not document_id:
                continue
            if action not in ACTIONS:
                logger.warning(
                    "%s: unknown action %r for %s, recording as 'other'",
                    NAME, action, document_id,
                )
                action = "other"
            documents.append(Document(
                document_id=document_id,
                action=action,
                action_date=_parse_date(row.get("action_date")),
                title=(row.get("title") or "").strip() or None,
                url=(row.get("url") or "").strip() or None,
                expected_rows=_parse_int(row.get("expected_rows")),
                notes=(row.get("notes") or "").strip() or None,
            ))
    return documents


def _parse_date(raw: str | None) -> date | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    logger.warning("%s: unparsed action_date %r", NAME, raw)
    return None


def _parse_int(raw: str | None) -> int | None:
    raw = re.sub(r"[^0-9]", "", raw or "")
    return int(raw) if raw else None


# --- sync integration -------------------------------------------------------

async def resolve_url(client) -> str:
    return "manifest://fcc_enforcement_documents.csv"


ACCEPTS_CONTEXT = True


def _current_year() -> int:
    return datetime.now(UTC).year


async def fetch_payload(client, url: str, *, warehouse=None, discover: bool = False) -> Payload:
    """Download every manifest document, and anything new worth reading.

    With a warehouse and `discover=True`, the document numbers released since
    the last walk are checked first, and any that mention robocalls join the
    manifest documents in this payload. Classification is not run here: that
    costs money and belongs behind `discover-enforcement --classify llm`. What
    happens here is free -- a walk and a keyword pass -- and what it finds is
    extracted by the same deterministic extractor as everything else.

    Documents are concatenated with a header naming each one, so the payload
    stays a single hashable blob and `load` can attribute rows correctly.
    """
    from ratecenter.bulk import download

    documents = read_manifest()
    if not documents:
        raise BulkSchemaError(NAME, "the enforcement manifest is empty")

    discovered: list = []
    if discover and warehouse is not None:
        from ratecenter.bulk import fcc_enforcement_discovery as discovery

        year = _current_year()
        found: list = []
        try:
            # Numbering restarts each January. A year that was being walked is
            # finished first, or whatever was released after its last walk
            # would never be read by anyone.
            for walked in (year - 1, year):
                last = warehouse.last_enforcement_document("DA", walked)
                if walked == year or last:
                    await discovery.walk(
                        client, prefix="DA", year=walked, start=last + 1,
                        on_progress=found.append,
                    )
        except Exception as exc:
            # Discovery failing must not cost the manifest documents, and must
            # not cost the walk either: what was read before it stopped is
            # recorded below, so the next sync resumes there instead of
            # starting the year again and meeting the same odds.
            logger.warning(
                "%s: discovery walk stopped after %d document(s), the next sync "
                "resumes from there (%s)",
                NAME, len(found), exc,
            )
        for candidate in found:
            discovery.record(
                warehouse, candidate,
                status="seen" if candidate.is_relevant else "not_relevant",
            )
            if candidate.is_relevant:
                discovered.append(candidate)
        if discovered:
            logger.info(
                "%s: %d newly released document(s) mention robocalls: %s",
                NAME, len(discovered),
                ", ".join(c.document_id for c in discovered[:5]),
            )

    parts: list[bytes] = []
    downloaded = 0
    for candidate in discovered:
        parts.append(
            candidate.document_id.encode() + b"\n" + candidate.text.encode("utf-8")
        )
        downloaded += len(candidate.text)
    for doc in documents:
        # The .txt rendering unless the manifest overrides it: text needs no
        # layout reconstruction, so it is both more reliable and cheaper.
        target = doc.url or text_url_for(doc.document_id)
        try:
            content = await download(client, target, NAME)
        except Exception as exc:
            logger.warning("%s: %s failed to download (%s)", NAME, doc.document_id, exc)
            continue
        parts.append(doc.document_id.encode() + b"\n" + content)
        downloaded += len(content)
    if not parts:
        raise BulkSchemaError(NAME, "every manifest document failed to download")
    return Payload(url=url, content=_SEPARATOR.join(parts), download_bytes=downloaded)


_SEPARATOR = b"\n<!--fcc-enforcement-boundary-->\n"


# What a removal order says it does, in its first sentence. Every one read so
# far -- DA 25-694, 25-737, 26-872, 26-1226 -- opens this way. An order to show
# cause lists its companies in the same appendix, under the same filing IDs,
# and opens "directs the thirty-five companies ... to cure the deficiencies":
# only the verb tells them apart.
_REMOVES = re.compile(
    r"\bBy this Order\b[^.]{0,200}?\bremoves the "
    r"(?:Robocall Mitigation Database \(RMD\) )?certifications of\b"
)
_RELEASED = re.compile(r"\bReleased:\s*([A-Z][a-z]+ \d{1,2}, \d{4})")
_APPENDIX_HEADING = re.compile(r"^\s*APPENDIX\s+([A-Z])\s*$", re.I | re.M)


def _appendix(text: str) -> str | None:
    """The body of Appendix A, or None when no such heading stands alone."""
    headings = list(_APPENDIX_HEADING.finditer(text))
    for n, heading in enumerate(headings):
        if heading.group(1).upper() == "A":
            end = headings[n + 1].start() if n + 1 < len(headings) else len(text)
            return text[heading.end():end]
    return None


def _rows_from_discovered(content: bytes, document: Document, *, is_text: bool) -> list[dict]:
    """Rows from a removal order the walk found, or none if it is not one.

    A manifest document was put there by a person who read it, so a layout
    the extractor cannot read is a hard failure. A discovered document got
    here because it contains the word "robocall", and being listed in one is
    not the same as being sanctioned by it. Read live against 2026: DA 26-282
    lists 35 companies by filing ID and orders them to correct their filings.
    Fourteen did not and were removed; twenty of the rest are registered. Nearly
    all of them had been removed once already, in 2025, but that order is on the
    record in its own right, and this one sanctions nobody.

    So three things have to hold: the order says in its first sentence that it
    removes certifications, the companies are in Appendix A rather than
    mentioned along the way, and every one carries an exact identifier.
    Anything else stays recorded as seen, for `discover-enforcement` and a
    person to decide. A wrong provider in this table is worse than a missing
    one.
    """
    def leave(reason: str) -> list[dict]:
        logger.info("%s: %s left for review: %s", NAME, document.document_id, reason)
        return []

    if not is_text:
        return leave("not the text rendering")
    # Table cells are separated by a bare carriage return in these files, so it
    # is a line break here and not half of one.
    text = "\n".join(content.decode("utf-8", errors="replace").splitlines())
    flat = re.sub(r"\s+", " ", text)
    if not _REMOVES.search(flat):
        return leave("mentions robocalls but does not say it removes certifications")
    released = _RELEASED.search(flat)
    if not released:
        return leave("no release date")
    listed = _appendix(text)
    if listed is None:
        return leave("no Appendix A")

    order = replace(
        document,
        action="removal",
        action_date=datetime.strptime(released.group(1), "%B %d, %Y").date(),
        title="Robocall Mitigation Database certifications removed",
    )
    try:
        rows = parse_text(listed, order)
    except BulkSchemaError as exc:
        return leave(exc.message.split(":", 1)[-1].strip()[:80])
    unidentified = [r for r in rows if not (r.get("rmd_id") or r.get("frn"))]
    if unidentified:
        return leave(f"{len(unidentified)} row(s) without an RMD ID or FRN")
    return rows


def _forget_unread_imports(wh) -> None:
    """Drop rows an earlier version imported from a walk without reading them.

    They are marked `other` against a document nobody classified. A document
    already walked is not fetched again, so nothing else would ever correct
    them, and a published warehouse would carry them forward every week.
    """
    where = (
        f"FROM {TABLE} WHERE action = 'other' AND document_id IN ("
        "SELECT document_id FROM enforcement_documents "
        "WHERE classification = 'unclassified')"
    )
    stale = wh.con.execute(f"SELECT count(*) {where}").fetchone()[0]
    if stale:
        wh.con.execute(f"DELETE {where}")
        logger.warning(
            "%s: removed %d row(s) an earlier version imported from documents "
            "it had not established were removals",
            NAME, stale,
        )


def load(wh, payload: Payload, *, dry_run: bool = False) -> LoadResult:
    by_id = {d.document_id: d for d in read_manifest()}
    total = 0
    for part in payload.content.split(_SEPARATOR):
        document_id, _, content = part.partition(b"\n")
        doc_id = document_id.decode(errors="replace").strip()
        document = by_id.get(doc_id)
        discovered = document is None
        if document is None and doc_id:
            # Not in the manifest: this is a document the walk found. What is
            # known about it lives in the discovery record rather than in the
            # shipped file. Without a classification the kind of action is
            # genuinely unknown, and "other" says that rather than guessing
            # "removal" from the fact that it mentions robocalls.
            found = wh.discovered_document(doc_id) if hasattr(wh, "discovered_document") else None
            if found is not None:
                document = Document(
                    document_id=doc_id,
                    action=found.get("action") or "other",
                    action_date=found.get("action_date"),
                    title=None,
                    url=found.get("url"),
                )
        if document is None or not content:
            continue
        is_text = not content.lstrip().startswith(b"%PDF")
        if discovered:
            rows = _rows_from_discovered(content, document, is_text=is_text)
            if not rows:
                continue
        else:
            rows = parse_document(content, document, is_text=is_text)
        total += len(rows) if dry_run else store(wh, rows)
    if not dry_run:
        _forget_unread_imports(wh)
        # The shipped letter list rides along: it is the only record of the
        # cease-and-desist actions, and it needs no network.
        total += load_cease_and_desist(wh)["rows"]
    if total == 0:
        raise BulkSchemaError(NAME, "no enforcement rows extracted from any document")
    return LoadResult(total, {c: "pdf" for c in COLUMNS}, [])
