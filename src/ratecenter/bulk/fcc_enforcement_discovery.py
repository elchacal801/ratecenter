"""Finding enforcement documents the manifest does not know about yet.

The FCC publishes an index of its releases, and that index is unreachable to
anything automated: `www.fcc.gov` answers httpx and curl alike with 403
whatever User-Agent they send. `docs.fcc.gov` has no listing endpoint either.
So discovery cannot be "read the list of new orders" -- there is no list this
tool can read.

What is reachable is any document by its number. FCC document IDs are
sequential within a year (`DA-26-1`, `DA-26-2`, ...), and every one of them
publishes a plain-text rendering at a derivable address. So discovery walks
upward from the last number already seen until it runs off the end of what has
been released.

Two properties of that endpoint decide the design:

* **A number that does not exist answers 200, not 404.** It returns a ~1.1 KB
  HTML stub. Treating a 200 as a document would import an error page as an
  enforcement order, so a missing document is identified by shape and the walk
  stops on a run of them rather than on a status code.
* **A year is only ~750 documents.** A first walk is a few hundred requests at
  the same pace as the LCG crawl; every walk after that starts where the last
  one stopped and costs a handful.

Almost everything found is unrelated -- licensing, spectrum, satellite. A free
keyword pass drops those without asking anything of a model. Only what survives
it is worth a classification, and classification is opt-in on top of that.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

from ratecenter.bulk.fcc_enforcement import text_url_for
from ratecenter.exceptions import BulkFetchError, BulkSchemaError
from ratecenter.http_client import fetch

logger = logging.getLogger(__name__)

NAME = "fcc_enforcement_discovery"

# Bureau-level releases carry DA numbers; Commission-level ones carry FCC
# numbers. Both publish at the same address pattern and both can carry a
# robocall action, so both are walkable.
PREFIXES = ("DA", "FCC")

# One request at a time, spaced. This is a government host and the walk is
# hundreds of requests -- the same courtesy the LCG crawl extends.
REQUEST_DELAY = 0.6

# How many consecutive missing numbers end a walk. The FCC does not always
# publish contiguously -- a number can be reserved and released later -- so a
# single gap is not the end of the year.
DEFAULT_MAX_MISSES = 25

# A document that does not exist comes back as a short HTML stub with status
# 200. Anything this small that opens as markup is that stub.
_MISSING_MAX_BYTES = 4096
_HTML_START = re.compile(rb"^\s*(?:<!doctype html|<html|<\?xml[^>]*\?>\s*<html)", re.I)

# What makes a document worth a closer look. Cheap, free, and deliberately
# over-inclusive: the cost of a false positive here is one classification, and
# the cost of a false negative is a missed enforcement action.
KEYWORDS = (
    "robocall",
    "robocall mitigation database",
    "cease and desist",
    "stir/shaken",
    "caller id authentication",
    "64.6305",
    "64.1200",
    "traceback",
    "voice service provider",
    "gateway provider",
    "illegal robocalls",
)
# Terms that, on their own, mean the document is about something else entirely.
# Only used to explain a rejection, never to override a keyword hit.
_OFF_TOPIC = ("satellite", "spectrum auction", "broadcast license", "earth station")


@dataclass
class Candidate:
    """One document found by the walk, and what is known about it."""

    document_id: str
    url: str
    text: str = ""
    matched_keywords: tuple[str, ...] = ()
    classification: str = "unclassified"
    action: str | None = None
    action_date: str | None = None
    confidence: float | None = None
    reasoning: str | None = None
    has_appendix: bool | None = None
    recipients: list[dict] = field(default_factory=list)
    basis: str = "keywords"
    found_at: datetime = field(default_factory=lambda: datetime.now(UTC).replace(tzinfo=None))

    @property
    def is_relevant(self) -> bool:
        return bool(self.matched_keywords)


def is_missing_document(content: bytes) -> bool:
    """Whether this response is the endpoint's "no such document" stub.

    Identified by shape because the status code says 200 either way. Kept
    narrow: a real document that happens to be short is text, not markup, and
    a real HTML document would not be under four kilobytes.
    """
    if len(content) > _MISSING_MAX_BYTES:
        return False
    return bool(_HTML_START.match(content.lstrip()[:200]))


def matched_keywords(text: str) -> tuple[str, ...]:
    """Which subject-matter terms appear. Empty means not worth reading."""
    lowered = text.lower()
    return tuple(k for k in KEYWORDS if k in lowered)


def off_topic_terms(text: str) -> tuple[str, ...]:
    lowered = text.lower()
    return tuple(t for t in _OFF_TOPIC if t in lowered)


def document_id(prefix: str, year: int, number: int) -> str:
    """`DA-26-694`, the form the published address is built from."""
    return f"{prefix}-{year % 100:02d}-{number}"


# A gateway saying "not now". Over the thousand-odd requests a year takes, one
# of these is likely, and it says nothing about the document asked for.
_TRANSIENT = frozenset({429, 502, 503, 504})
RETRY_DELAYS = (5.0, 15.0, 45.0)


async def fetch_document(client: httpx.AsyncClient, doc_id: str) -> str | None:
    """The document's text, or None if that number has not been released.

    A transport failure is not a missing document and is not silently treated
    as one: it raises, so a walk cannot mistake an outage for the end of the
    year. A gateway error is waited out first, because it usually passes.
    """
    url = text_url_for(doc_id)
    for delay in (*RETRY_DELAYS, None):
        try:
            resp = await fetch(client, url)
            break
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status not in _TRANSIENT or delay is None:
                raise BulkFetchError(NAME, f"{doc_id}: {exc}") from exc
            logger.info("%s: %s answered %d, retrying in %.0fs", NAME, doc_id, status, delay)
            await asyncio.sleep(delay)
        except Exception as exc:
            raise BulkFetchError(NAME, f"{doc_id}: {exc}") from exc
    if is_missing_document(resp.content):
        return None
    return resp.text


async def walk(
    client: httpx.AsyncClient,
    *,
    prefix: str = "DA",
    year: int | None = None,
    start: int = 1,
    limit: int | None = None,
    max_misses: int = DEFAULT_MAX_MISSES,
    on_progress=None,
) -> list[Candidate]:
    """Walk document numbers upward, keeping the ones about robocalls.

    Stops after `max_misses` consecutive unreleased numbers, or once `limit`
    documents have been fetched. Everything fetched is reported; only what the
    keyword pass matches is marked relevant.

    `on_progress` receives each document as it is read. A caller that wants to
    keep what was read before a failure collects them there, because a walk
    that raises returns nothing.
    """
    if prefix not in PREFIXES:
        raise ValueError(f"unknown document prefix {prefix!r}; expected one of {PREFIXES}")
    year = year if year is not None else datetime.now(UTC).year

    found: list[Candidate] = []
    misses = 0
    fetched = 0
    number = start

    while misses < max_misses and (limit is None or fetched < limit):
        doc_id = document_id(prefix, year, number)
        text = await fetch_document(client, doc_id)
        fetched += 1
        number += 1
        await asyncio.sleep(REQUEST_DELAY)

        if text is None:
            misses += 1
            continue
        misses = 0

        keywords = matched_keywords(text)
        candidate = Candidate(
            document_id=doc_id,
            url=text_url_for(doc_id),
            text=text,
            matched_keywords=keywords,
        )
        found.append(candidate)
        if on_progress:
            on_progress(candidate)
        if keywords:
            logger.info(
                "%s: %s matches %s", NAME, doc_id, ", ".join(keywords[:4])
            )

    relevant = [c for c in found if c.is_relevant]
    logger.info(
        "%s: walked %d document(s) from %s, %d released, %d about robocalls",
        NAME, fetched, document_id(prefix, year, start), len(found), len(relevant),
    )
    return found


# --- classification, opt-in ------------------------------------------------

CLASSIFY_SCHEMA = {
    "type": "object",
    "properties": {
        "is_robocall_enforcement": {"type": "boolean"},
        "action": {
            "type": "string",
            "enum": ["removal", "cease_and_desist", "blocking_order", "other"],
        },
        "has_provider_appendix": {"type": "boolean"},
        "action_date": {"type": "string"},
        "stated_provider_count": {"type": "integer"},
        "recipients": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "company": {"type": "string"},
                    "source_line": {"type": "string"},
                },
                "required": ["company", "source_line"],
                "additionalProperties": False,
            },
        },
        "confidence": {"type": "number"},
        "reasoning": {"type": "string"},
    },
    "required": [
        "is_robocall_enforcement",
        "action",
        "has_provider_appendix",
        "recipients",
        "confidence",
        "reasoning",
    ],
    "additionalProperties": False,
}

CLASSIFY_SYSTEM = """You read published FCC documents and report what they are.

You are given the text of one FCC release. Answer only from that text.

is_robocall_enforcement: true only if this document takes or announces an
enforcement action about illegal robocalls -- removing providers from the
Robocall Mitigation Database, ordering traffic blocked, or directing a named
provider to cease and desist. A rulemaking, a licensing notice, a satellite
authorisation, or a press release describing someone else's action is false.

has_provider_appendix: true if the document carries a list or table of
sanctioned providers. A document naming one provider in prose has no appendix.

recipients: every provider this document itself sanctions or warns, ONLY when
there is no appendix -- appendices are read separately and more reliably by an
exact-key extractor. For each one give the company name exactly as written, and
source_line: the verbatim sentence naming it. Never infer a name that is not
written in the document. An empty list is a correct answer.

action_date: the release date, YYYY-MM-DD, if the document states one.

confidence: 0 to 1, your confidence in is_robocall_enforcement.
reasoning: one sentence, citing what in the text decided it."""

# Prose documents are short; an appendix can be long. Only the head and tail
# are needed to classify, and the head carries the caption, the date and the
# opening paragraph that names a cease-and-desist recipient.
_HEAD_CHARS = 12000
_TAIL_CHARS = 3000


def _excerpt(text: str) -> str:
    if len(text) <= _HEAD_CHARS + _TAIL_CHARS:
        return text
    return (
        text[:_HEAD_CHARS]
        + "\n\n[...document truncated for classification; the appendix is read "
        "separately by the deterministic extractor...]\n\n"
        + text[-_TAIL_CHARS:]
    )


async def classify(
    candidate: Candidate,
    llm,
    client: httpx.AsyncClient,
) -> Candidate:
    """Ask what this document is. Mutates and returns the candidate.

    Only ever called on a document the keyword pass already matched, and only
    when an operator asked for classification. The document is public; nothing
    about a subject is in the prompt.
    """
    data = await llm.complete_json(
        client,
        system=CLASSIFY_SYSTEM,
        user=f"FCC document {candidate.document_id}\n\n{_excerpt(candidate.text)}",
        schema=CLASSIFY_SCHEMA,
        context=candidate.document_id,
    )
    candidate.classification = (
        "enforcement" if data.get("is_robocall_enforcement") else "unrelated"
    )
    candidate.has_appendix = data.get("has_provider_appendix")
    candidate.action = data.get("action")
    candidate.action_date = data.get("action_date") or None
    candidate.confidence = data.get("confidence")
    candidate.reasoning = data.get("reasoning")
    candidate.basis = "llm"

    recipients = []
    for row in data.get("recipients") or []:
        company = (row.get("company") or "").strip()
        line = (row.get("source_line") or "").strip()
        if not company:
            continue
        # A name the document does not contain is a fabrication, not an
        # extraction. Drop it loudly rather than record it.
        if line and line not in candidate.text:
            logger.warning(
                "%s: %s: discarding %r -- its source line is not in the document",
                NAME, candidate.document_id, company[:60],
            )
            continue
        recipients.append({"company": company, "source_line": line})
    candidate.recipients = recipients
    logger.info(
        "%s: %s classified %s (%s), %d recipient(s) named in prose",
        NAME, candidate.document_id, candidate.classification,
        candidate.action, len(recipients),
    )
    return candidate


# --- ingestion -------------------------------------------------------------

def import_candidate(wh, candidate: Candidate) -> int:
    """Store what a discovered document names, and say how it was obtained.

    Two paths, deliberately unequal:

    * A document with an appendix goes through the deterministic extractor,
      the same one proven against DA 25-694 and DA 25-737. Its rows join on an
      exact key and are marked `appendix`.
    * A document naming providers in prose stores those names, marked `llm`,
      with the sentence that named each one. A name can only ever match a
      provider by company name, and the row says so.

    Returns the number of rows stored.
    """
    from ratecenter.bulk.columns import normalize_company
    from ratecenter.bulk.fcc_enforcement import (
        Document,
        _parse_date,
        parse_document,
        store,
    )

    document = Document(
        document_id=candidate.document_id,
        action=candidate.action or "other",
        action_date=_parse_date(candidate.action_date),
        title=None,
        url=candidate.url,
    )

    # The extractor refuses a document whose layout it does not recognise, and
    # that refusal is right for a manifest import: a short list there means the
    # layout was misread. Here it means something different -- a discovered
    # document may simply have no appendix, which is the normal shape of a
    # cease-and-desist letter. So the refusal is caught and turned into a
    # decision, unless classification said an appendix was there, in which case
    # failing to read it is a real failure and stays loud.
    try:
        rows = parse_document(candidate.text.encode("utf-8"), document, is_text=True)
    except BulkSchemaError:
        if candidate.has_appendix:
            logger.warning(
                "%s: %s was classified as carrying an appendix, but none could be "
                "extracted -- the layout is not one this reads", NAME,
                candidate.document_id,
            )
            raise
        logger.info(
            "%s: %s carries no readable appendix; reading what it names in prose",
            NAME, candidate.document_id,
        )
        rows = []
    if rows:
        stored = store(wh, rows)
        logger.info(
            "%s: %s imported %d row(s) from its appendix",
            NAME, candidate.document_id, stored,
        )
        return stored

    if not candidate.recipients:
        logger.info(
            "%s: %s named no provider in an appendix or in prose, nothing imported",
            NAME, candidate.document_id,
        )
        return 0

    now = datetime.now(UTC).replace(tzinfo=None)
    prose_rows = [
        {
            "rmd_id": None,
            "frn": None,
            "company": r["company"],
            "company_norm": normalize_company(r["company"]),
            "action": document.action,
            "action_date": document.action_date,
            "document_id": candidate.document_id,
            "document_title": None,
            "source_url": candidate.url,
            "page": 0,
            # The sentence that named them, kept verbatim: this is the whole
            # basis for the row, and a case file has to be able to see it.
            "source_line": r["source_line"] or r["company"],
            "loaded_at": now,
        }
        for r in candidate.recipients
    ]
    stored = store(wh, prose_rows)
    logger.info(
        "%s: %s imported %d recipient(s) named in prose",
        NAME, candidate.document_id, stored,
    )
    return stored


def record(wh, candidate: Candidate, *, rows_imported: int = 0, status: str = "seen") -> None:
    """Write what was decided about one document, so a later walk resumes."""
    prefix, _, rest = candidate.document_id.partition("-")
    year_part, _, number_part = rest.partition("-")
    from ratecenter.bulk.fcc_enforcement import _parse_date

    wh.record_enforcement_document({
        "document_id": candidate.document_id,
        "prefix": prefix,
        "year": 2000 + int(year_part) if year_part.isdigit() else None,
        "number": int(number_part) if number_part.isdigit() else None,
        "url": candidate.url,
        "matched_keywords": ", ".join(candidate.matched_keywords) or None,
        "classification": candidate.classification,
        "action": candidate.action,
        "action_date": _parse_date(candidate.action_date),
        "confidence": candidate.confidence,
        "reasoning": candidate.reasoning,
        "basis": candidate.basis,
        "recipients_found": len(candidate.recipients),
        "rows_imported": rows_imported,
        "status": status,
        "found_at": candidate.found_at,
    })
