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
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from phonenum_osint.bulk import LoadResult, Payload
from phonenum_osint.bulk.columns import normalize_company, normalize_frn
from phonenum_osint.exceptions import BulkSchemaError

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
    r"[-–—_\s.]*"
    r")\s*$",
    re.I,
)

# A provider name has to look like one. These bounds reject stray table
# fragments without needing to know the document's layout.
_MIN_NAME = 3
_MAX_NAME = 120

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


def _require_pdfplumber():
    try:
        import pdfplumber
    except ImportError as exc:  # pragma: no cover - exercised by the message
        raise BulkSchemaError(
            NAME,
            "reading FCC enforcement PDFs needs pdfplumber: "
            "pip install 'phonenum-osint[pdf]'",
        ) from exc
    return pdfplumber


def _clean_name(raw: str | None) -> str | None:
    """Trim a candidate provider name, or reject it."""
    if not raw:
        return None
    name = re.sub(r"\s+", " ", str(raw)).strip()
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
    return name


def _dedupe_key(frn: str | None, name: str) -> str:
    """Identity for merging the two extractors' views of the same provider.

    The FRN when there is one, the normalized name otherwise -- and nothing
    more. An earlier version also stripped a leading number here, to reconcile
    a table's index column with the way line extraction reads it into the name.
    That collapsed every company whose name begins with a number onto one key:
    "301 Communications" and "302 Communications" became the same provider.
    The index is removed during extraction instead, where a monotonic sequence
    distinguishes it from a name (see `_has_index_column`), so both extractors
    already agree by the time they get here.
    """
    return f"frn:{frn}" if frn else f"name:{normalize_company(name)}"


def _rows_from_table(table: list[list[str | None]]) -> list[tuple[str | None, str]]:
    """(frn, name) pairs from one ruled table, ignoring its header row."""
    found: list[tuple[str | None, str]] = []
    for cells in table:
        joined = " ".join(c for c in cells if c)
        if not joined.strip() or _BOILERPLATE.match(joined.strip()):
            continue
        frn_match = _FRN.search(joined)
        frn = normalize_frn(frn_match.group(1)) if frn_match else None
        # The name is the longest cell that survives cleaning: column order
        # varies between documents, so position cannot be relied on.
        candidates = [_clean_name(c) for c in cells if c]
        names = [c for c in candidates if c]
        if not names:
            continue
        found.append((frn, max(names, key=len)))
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


def _rows_from_lines(text: str) -> list[tuple[str | None, str, str]]:
    """(frn, name, source_line) from free text: numbered lists and columns."""
    lines = [
        line for line in text.splitlines()
        if line.strip() and not _BOILERPLATE.match(line)
    ]
    indexed = _has_index_column(lines)
    found: list[tuple[str | None, str, str]] = []

    for line in lines:
        frn_match = _FRN.search(line)
        numbered = _NUMBERED.match(line)
        bare = _LEADING_NUMBER.match(line) if indexed else None

        if numbered:
            raw = numbered.group("name")
        elif bare:
            raw = bare.group("rest")
        elif frn_match:
            raw = line
        else:
            continue

        name = _clean_name(raw)
        if not name:
            continue
        frn = normalize_frn(frn_match.group(1)) if frn_match else None
        found.append((frn, name, line.strip()))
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
            candidates: list[tuple[str | None, str, str]] = []
            try:
                for table in page.extract_tables() or []:
                    candidates.extend(
                        (frn, name, "table row") for frn, name in _rows_from_table(table)
                    )
            except Exception:
                logger.warning(
                    "%s: table extraction failed on page %d, falling back to lines",
                    document.document_id, page_number,
                )
            candidates.extend(_rows_from_lines(text))

            for frn, name, source in candidates:
                key = _dedupe_key(frn, name)
                if key in seen:
                    continue
                seen.add(key)
                rows.append({
                    "frn": frn,
                    "company": name,
                    "company_norm": normalize_company(name),
                    "action": document.action,
                    "action_date": document.action_date,
                    "document_id": document.document_id,
                    "document_title": document.title,
                    "source_url": document.url,
                    "page": page_number,
                    "source_line": source[:300],
                    "loaded_at": now,
                })

    if pages_with_text == 0:
        raise BulkSchemaError(
            NAME,
            f"{document.document_id}: no extractable text. This is a scanned "
            "image; run it through OCR before importing.",
        )
    if len(rows) < document.min_rows:
        raise BulkSchemaError(
            NAME,
            f"{document.document_id}: extracted only {len(rows)} provider(s) from "
            f"{len(pdf.pages)} page(s), below the {document.min_rows} expected. The "
            "layout is probably not one of the two this reads; inspect the "
            "document rather than trusting a short list.",
        )

    if document.expected_rows and len(rows) > document.expected_rows * 1.25:
        # Not fatal -- a notice can undercount its own appendix -- but a large
        # overshoot usually means one provider was extracted twice.
        logger.warning(
            "%s: %s extracted %d provider(s) against a stated %d; check for "
            "duplicate rows before relying on the count",
            NAME, document.document_id, len(rows), document.expected_rows,
        )

    with_frn = sum(1 for r in rows if r["frn"])
    logger.info(
        "%s: %s yielded %d provider(s), %d with an FRN",
        NAME, document.document_id, len(rows), with_frn,
    )
    return rows


COLUMNS = [
    "frn", "company", "company_norm", "action", "action_date", "document_id",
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


def load_file(wh, path: Path, document: Document) -> dict:
    """Import one downloaded notice. The path that needs no network access."""
    path = Path(path).expanduser()
    if not path.exists():
        raise BulkSchemaError(NAME, f"file not found: {path}")
    rows = parse_pdf(path.read_bytes(), document)
    count = store(wh, rows)
    return {
        "document_id": document.document_id,
        "rows": count,
        "with_frn": sum(1 for r in rows if r["frn"]),
        "action": document.action,
        "action_date": document.action_date,
    }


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


async def fetch_payload(client, url: str) -> Payload:
    """Download every manifest document that has a URL.

    Documents are concatenated with a header naming each one, so the payload
    stays a single hashable blob and `load` can attribute rows correctly.
    """
    from phonenum_osint.bulk import download

    documents = [d for d in read_manifest() if d.url]
    if not documents:
        raise BulkSchemaError(
            NAME,
            "no manifest entry has a URL. Download the notices and use "
            "`phonenum-osint import-enforcement` instead.",
        )
    parts: list[bytes] = []
    downloaded = 0
    for doc in documents:
        try:
            content = await download(client, doc.url, NAME)
        except Exception as exc:
            logger.warning("%s: %s failed to download (%s)", NAME, doc.document_id, exc)
            continue
        parts.append(doc.document_id.encode() + b"\n" + content)
        downloaded += len(content)
    if not parts:
        raise BulkSchemaError(NAME, "every manifest document failed to download")
    return Payload(url=url, content=_SEPARATOR.join(parts), download_bytes=downloaded)


_SEPARATOR = b"\n<!--fcc-enforcement-boundary-->\n"


def load(wh, payload: Payload, *, dry_run: bool = False) -> LoadResult:
    by_id = {d.document_id: d for d in read_manifest()}
    total = 0
    for part in payload.content.split(_SEPARATOR):
        document_id, _, content = part.partition(b"\n")
        document = by_id.get(document_id.decode(errors="replace").strip())
        if document is None or not content:
            continue
        rows = parse_pdf(content, document)
        total += len(rows) if dry_run else store(wh, rows)
    if total == 0:
        raise BulkSchemaError(NAME, "no enforcement rows extracted from any document")
    return LoadResult(total, {c: "pdf" for c in COLUMNS}, [])
