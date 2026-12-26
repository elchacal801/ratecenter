"""The warehouse as tools an AI agent can call, over the Model Context Protocol.

An agent driving the command line has to guess at flags, parse tables meant for
people, and be trusted not to add `--allow-network`. Here each question is one
tool with a typed answer, and what an agent may spend or disclose is settled by
whoever starts the server, not by the agent.

Two rules shape it:

* The free tools send nothing anywhere. `enrich` will ask a public service
  about a prefix the warehouse does not hold; these do not, and say the prefix
  is missing instead.
* The paid tool does not exist unless the server was started with
  `--allow-paid`, and then only up to `--max-spend` for as long as the server
  runs. The ceiling is reserved before anything is sent, and only lookups with
  a published price are made, because a ceiling over an unknown price is not
  one.

Neither changes what the agent itself does with a number. A model running in
the cloud has read every number it is given and every answer it gets back.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

from ratecenter.cache import ResponseCache
from ratecenter.config import get_config
from ratecenter.warehouse import Warehouse
from ratecenter.watchlist import Watchlist, annotate

logger = logging.getLogger(__name__)

MAX_LOOKUP = 100
MAX_INVESTIGATE = 5000
MAX_PAID_PER_CALL = 50

# Answered from the warehouse alone once prefix lookups are kept off the network.
OFFLINE_SOURCES = {"phonenumbers", "localcallingguide", "telcodata", "ftc_dnc"}

INSTRUCTIONS = """\
Answers who a US or Canadian phone number was assigned to, the company behind \
that carrier, and what the FCC has on record about it, from a local database.

Reading the answers:
- The carrier is who the number was ASSIGNED to. It may have been ported since; \
only a paid lookup shows the carrier serving it now.
- An FCC order is against a carrier, not against its customers. A complaint is a \
consumer's allegation, and caller ID can be spoofed.
- "unmeasured" and "unknown" mean nobody looked, not that nothing was found. Say \
so when reporting a result.
- For more than one number, prefer investigate_numbers: what a list has in common \
says more than each number alone.
- `watchlist` is something the person running this server already concluded about that \
number or, for `watchlist_same_block`, about one beside it. Give its source and \
confidence. It is not evidence found by this lookup.
- Quote the `basis` text for any enforcement finding. It names the FCC document and \
how the company was matched.
"""


class Budget:
    """What paid lookups may cost for the life of the server.

    Reserved in full before a request goes out and never handed back. A lookup
    that timed out may have been billed, and a ceiling that assumes otherwise
    is a hope.
    """

    def __init__(self, ceiling: float):
        self.ceiling = ceiling
        self.reserved = 0.0
        self.billed = 0.0

    @property
    def remaining(self) -> float:
        return round(max(0.0, self.ceiling - self.reserved), 6)

    def reserve(self, amount: float) -> None:
        if amount > self.remaining + 1e-9:
            raise ValueError(
                f"This would cost up to ${amount:.4f} and ${self.remaining:.4f} is left of "
                f"the ${self.ceiling:.2f} this server was started with. Nothing was sent. "
                "Ask for fewer numbers or fewer sources; only the person running the server "
                "can raise the limit, with --max-spend."
            )
        self.reserved = round(self.reserved + amount, 6)


def build_server(
    *,
    db_path: Path | None = None,
    allow_paid: bool = False,
    max_spend: float = 1.0,
    watchlist: Watchlist | None = None,
):
    """The server, with the paid tool only if it was asked for."""
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations

    from ratecenter import __version__

    server = MCPServer(
        "ratecenter",
        version=__version__,
        instructions=INSTRUCTIONS,
        website_url="https://github.com/elchacal801/ratecenter",
        log_level="WARNING",
    )
    local = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False)

    @contextmanager
    def warehouse():
        # Opened for one call and closed after it, so a `sync` in another
        # terminal is not locked out for as long as an agent is connected.
        path = Path(db_path or get_config().warehouse.db_path).expanduser()
        if not path.exists():
            raise ToolError(
                f"There is no database at {path}. The person running this server needs to "
                "run `ratecenter sync --prebuilt` first."
            )
        try:
            wh = Warehouse(path, read_only=True)
            ready = wh.has_data("blocks")
        except Exception as exc:
            raise ToolError(
                f"The database at {path} could not be opened ({exc}). If a `ratecenter sync` "
                "is running, try again when it finishes."
            ) from exc
        try:
            if not ready:
                raise ToolError(f"The database at {path} holds no numbering data; run a sync.")
            yield wh
        finally:
            wh.close()

    @server.tool(title="Look up phone numbers", annotations=local)
    async def lookup_numbers(
        numbers: list[str],
        claimed_location: str | None = None,
        detail: Literal["summary", "full"] = "summary",
    ) -> dict[str, Any]:
        """Who each number was assigned to, the company behind it, and what is on record.

        Local database only: nothing is sent anywhere and nothing is charged.
        For each number: carrier, location, corporate identity and related
        companies, FCC enforcement, complaints, and two independent scores (abuse,
        and signs of an identity built to look clean).

        Args:
            numbers: US or Canadian numbers in any common format, up to 100.
            claimed_location: Where the subject says they live ("Denver, CO" or
                "39.74,-104.99"). Enables the location mismatch check.
            detail: "full" returns every field with its provenance.
        """
        _check_count(numbers, MAX_LOOKUP, "use investigate_numbers for a longer list")
        with warehouse() as wh:
            return await _lookup(
                wh, numbers, claimed_location, detail, OFFLINE_SOURCES, watchlist
            )

    @server.tool(title="Find what a list of numbers has in common", annotations=local)
    def investigate_numbers(numbers: list[str], max_findings: int = 25) -> dict[str, Any]:
        """What ties a set of numbers together: shared number block, carrier, parent, registration.

        Local database only. Returns findings ranked by strength, every carrier with
        an FCC enforcement record and the numbers under it, and how much of the list
        could be resolved. Numbers in one thousands block are the strongest tie: 1,000
        consecutive numbers given to one carrier in one place.

        Args:
            numbers: US or Canadian numbers in any common format, up to 5,000.
            max_findings: How many ranked findings to return.
        """
        _check_count(numbers, MAX_INVESTIGATE, "split the list")
        with warehouse() as wh:
            return _investigate(wh, numbers, max_findings, watchlist)

    @server.tool(title="Look up a carrier", annotations=local)
    def lookup_carrier(
        name: str | None = None, ocn: str | None = None, frn: str | None = None
    ) -> dict[str, Any]:
        """A phone company: its FCC registration, related companies, enforcement, and numbers held.

        Local database only. Give exactly one argument. A name that matches nobody
        returns the closest names on file to choose from.

        Args:
            name: Company name as the numbering plan or the FCC writes it.
            ocn: Operating Company Number, 4 characters.
            frn: FCC Registration Number, 10 digits.
        """
        if sum(1 for v in (name, ocn, frn) if v) != 1:
            raise ToolError("Give exactly one of name, ocn, or frn.")
        with warehouse() as wh:
            return _carrier(wh, name=name, ocn=ocn, frn=frn)

    @server.tool(title="Check the database", annotations=local)
    def database_status() -> dict[str, Any]:
        """What the local database holds and how old each part is.

        Check this before reporting that nothing was found: a dataset that was never
        loaded finds nothing.
        """
        with warehouse() as wh:
            return _status(wh, allow_paid=allow_paid) | {
                "watchlist": f"{len(watchlist)} numbers" if watchlist else "none supplied"
            }

    if allow_paid:
        _add_paid_tool(
            server, warehouse, Budget(max_spend), ToolError, ToolAnnotations, watchlist
        )
    return server


def _add_paid_tool(
    server, warehouse, budget: Budget, ToolError, ToolAnnotations, watchlist: Watchlist | None
) -> None:
    cfg = get_config().sources
    # A ceiling cannot hold over a lookup nobody has published a price for.
    cfg.twilio.packages = [p for p in cfg.twilio.packages if p not in cfg.twilio.unpriced([p])]
    prices = {}
    if cfg.telnyx.is_available():
        prices["telnyx"] = cfg.telnyx.cost_per_lookup
    if cfg.twilio.is_available():
        prices["twilio"] = cfg.twilio.cost_for()

    @server.tool(
        title="Paid lookup (sends numbers to a third party)",
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
        ),
    )
    async def paid_lookup(
        numbers: list[str],
        sources: list[Literal["telnyx", "twilio"]],
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """Ask a paid service about numbers. COSTS MONEY and DISCLOSES each number to it.

        Shows what the local database cannot: the carrier serving a number now, after
        any porting (telnyx), and whether it is a mobile, landline or internet line plus
        its caller name (twilio). Use it for the few numbers that need it, after
        lookup_numbers or investigate_numbers, never as a first pass over a list.

        Call with dry_run true first. It sends nothing and returns the cost and who
        would receive the numbers. Get the person's agreement to that before calling
        with dry_run false.

        Args:
            numbers: Up to 50 numbers.
            sources: "telnyx", "twilio", or both.
            dry_run: True returns the cost only. False sends the numbers and spends.
        """
        _check_count(numbers, MAX_PAID_PER_CALL, "a paid lookup is for a selected few")
        wanted = list(dict.fromkeys(sources))
        if not wanted:
            raise ToolError("Name at least one source: telnyx or twilio.")
        missing = [s for s in wanted if s not in prices]
        if missing:
            raise ToolError(
                f"No API key is configured for {', '.join(missing)}. The person running this "
                "server sets TELNYX_API_KEY, or TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN."
            )
        parsed, invalid = _parse(numbers)
        if not parsed:
            raise ToolError("None of those is a valid US or Canadian number. Nothing was sent.")
        cost = round(sum(prices[s] for s in wanted) * len(parsed), 6)
        plan = {
            "numbers": len(parsed),
            "sent_to": wanted,
            "price_per_number_usd": {s: prices[s] for s in wanted},
            "cost_up_to_usd": cost,
            "budget_remaining_usd": budget.remaining,
            "invalid_numbers": invalid,
        }
        if dry_run:
            return plan | {
                "dry_run": True,
                "within_budget": cost <= budget.remaining + 1e-9,
                "note": "Nothing was sent. Each number would be disclosed in full to "
                + " and ".join(wanted) + ".",
            }
        try:
            budget.reserve(cost)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        with warehouse() as wh:
            answer = await _lookup(
                wh, parsed, None, "summary", OFFLINE_SOURCES | set(wanted), watchlist
            )
        billed = sum(sum(r["paid"]["costs_usd"].values()) for r in answer["results"])
        budget.billed = round(budget.billed + billed, 6)
        return answer | {
            "dry_run": False,
            "sent_to": wanted,
            "billed_usd": round(billed, 6),
            "budget_remaining_usd": budget.remaining,
            "invalid_numbers": invalid,
        }


# --- answers ---------------------------------------------------------------


def _check_count(numbers: list[str], limit: int, instead: str) -> None:
    from mcp.server.mcpserver.exceptions import ToolError

    if not numbers:
        raise ToolError("Give at least one number.")
    if len(numbers) > limit:
        raise ToolError(f"{len(numbers)} numbers is over the limit of {limit} here; {instead}.")


def _parse(numbers: list[str]) -> tuple[list[str], list[str]]:
    """(valid numbers as E.164 without repeats, the ones that are not numbers)."""
    from ratecenter.enricher import parse_phone

    valid: dict[str, None] = {}
    invalid = []
    for raw in numbers:
        parsed = parse_phone(str(raw))
        if parsed:
            valid.setdefault(parsed[0])
        else:
            invalid.append(str(raw))
    return list(valid), invalid


async def _lookup(
    wh: Warehouse,
    numbers: list[str],
    claimed: str | None,
    detail: str,
    sources: set[str],
    watchlist: Watchlist | None,
) -> dict[str, Any]:
    from ratecenter.enricher import enrich_batch
    from ratecenter.scoring import parse_claimed_location, score_record

    cfg = get_config()
    valid, invalid = _parse(numbers)
    location = parse_claimed_location(claimed, cfg.scoring.gazetteer_path) if claimed else None
    cache = ResponseCache(cfg.cache.dir)
    try:
        records = await enrich_batch(
            valid,
            cache,
            warehouse=wh,
            enabled_sources=sources,
            enable_scrape=False,
            prefix_network=False,
        )
    finally:
        cache.close()

    results = []
    for record in records:
        scores = score_record(record, claimed_location=location, warehouse=wh)
        if watchlist is not None:
            annotate(record, watchlist)
        if detail == "full":
            row = record.model_dump(mode="json", exclude_none=True) | scores
        else:
            row = _summary(record, scores, wh)
        if sources - OFFLINE_SOURCES:
            row["paid"] = {
                "carrier_now": record.current_carrier or record.current_spid_carrier,
                "ported": record.ported,
                "line_type": record.line_type,
                "caller_name": record.cnam,
                "costs_usd": record.lookup_costs,
                "failed": [s for s in record.sources_failed if s in sources - OFFLINE_SOURCES],
                "disclosed_to": [d.party for d in record.disclosures],
            }
        results.append(row)
    answer: dict[str, Any] = {"results": results, "invalid_numbers": invalid}
    if location is not None and not location.is_resolved:
        answer["note"] = (
            f"{claimed!r} could not be placed, so no location check was made. Try "
            "'City, ST' or 'lat,lon'."
        )
    return answer


def _summary(record, scores: dict[str, dict], wh: Warehouse) -> dict[str, Any]:
    """One number, without the fields that are only there to be audited."""
    complaints = wh.complaint_profile(record.npa, record.nxx, record.e164[-4:]) or {}
    place = ", ".join(p for p in (record.rate_center, record.rate_center_state) if p)
    row: dict[str, Any] = {
        "number": record.e164,
        "assigned_carrier": record.block_carrier,
        "ocn": record.block_ocn,
        "location": place or record.npa_location,
        "country": record.npa_country,
        "service": record.npa_service,
        "assigned_on": str(record.block_assign_date) if record.block_assign_date else None,
        "company": record.provider_entity,
        "company_matched_by": record.provider_resolution,
        "parent": record.provider_parent,
        "foreign_provider": record.provider_foreign,
        "related_companies": record.provider_related_filers or None,
        "related_company_count": record.provider_related_count,
        "related_on_record": record.provider_related_on_record or None,
        "fcc_enforcement": record.provider_enforcement,
        "fcc_enforcement_basis": record.provider_enforcement_basis,
        "reinstated_since": record.provider_reinstated,
        "fcc_complaints": complaints.get("complaints"),
        "fcc_complaints_last": str(complaints["last_seen"]) if complaints.get("last_seen") else None,
        "fcc_complaints_nearby": complaints.get("block_numbers_complained"),
        "ftc_complaints": record.ftc_complaint_count,
        "ftc_complaints_counted_from": record.ftc_window_start,
        "disposable_number_last_seen": record.disposable_last_seen,
        "watchlist": record.watchlist_matches or None,
        "watchlist_same_block": record.watchlist_nearby or None,
    }
    row = {k: v for k, v in row.items() if v is not None}
    if not record.block_carrier:
        row["not_found"] = (
            "The database has no holder for this prefix. It may be unassigned, newer than "
            "the database, or outside the US and Canada."
        )
    for label, key in (("abuse_score", "fraud_score"),
                       ("synthetic_identity_score", "synthetic_identity_score")):
        score = scores[key]
        coverage = score.get("coverage") or {}
        row[label] = {
            "score": score["score"],
            "band": score["band"],
            "signals_checked": f"{coverage.get('signals_evaluated', 0)} of "
            f"{coverage.get('signals_total', 0)}",
            "because": [c["note"] for c in score["contributions"]],
        }
    return row


def _investigate(
    wh: Warehouse, numbers: list[str], max_findings: int, watchlist: Watchlist | None
) -> dict[str, Any]:
    from ratecenter.analysis import add_watchlist, run_warehouse_correlation

    valid, invalid = _parse(numbers)
    targets = [
        {"e164": n, "npa": n[2:5], "nxx": n[5:8], "xxxx": n[8:], "block": n[8]} for n in valid
    ]
    if not targets:
        return {"findings": [], "invalid_numbers": invalid}
    report = run_warehouse_correlation(wh, targets)
    if watchlist is not None:
        add_watchlist(report, valid, watchlist)
    signals = report["signals"]
    coverage = report["coverage"]
    return {
        "numbers": len(targets),
        "findings": [
            {
                "kind": s["signal"],
                "strength": s["weight"],
                "what": s["key"],
                "number_count": s["number_count"],
                "numbers": s["numbers"][:20],
            }
            for s in signals[:max_findings]
        ],
        "findings_not_shown": max(0, len(signals) - max_findings),
        "carriers_with_fcc_enforcement": [
            {
                "carrier": e["carrier"],
                "company": e["provider"],
                "basis": e["basis"],
                "reinstated_since": e["reinstated"],
                "number_count": e["number_count"],
                "numbers": e["numbers"][:20],
            }
            for e in report["enforcement_providers"]
        ],
        "carriers": dict(list(report["distributions"]["carrier"].items())[:25]),
        "states": report["distributions"]["state"],
        "no_carrier_found": coverage["unmatched_numbers"][:50],
        "invalid_numbers": invalid,
        "notes": report["notes"],
    }


def _carrier(
    wh: Warehouse, *, name: str | None, ocn: str | None, frn: str | None
) -> dict[str, Any]:
    from ratecenter.bulk.columns import normalize_company, normalize_frn, normalize_ocn

    key = normalize_company(name) if name else None
    if ocn:
        ocn = normalize_ocn(ocn)
    if frn:
        frn = normalize_frn(frn)
    provider = wh.resolve_provider(ocn=ocn, frn=frn, company_norm=key)

    where, value = ("ocn = ?", ocn) if ocn else ("company_norm = ?", key)
    if frn:
        value = normalize_company((provider or {}).get("provider_entity"))
    held = wh.query(
        "SELECT ocn, any_value(company) AS company, state, count(*) AS blocks FROM blocks "
        f"WHERE {where} AND status = 'AS' GROUP BY ocn, state ORDER BY blocks DESC",
        [value],
    ) if value else []

    if provider is None and not held:
        # Contains it, or is spelled nearly like it.
        close = wh.query(
            "SELECT any_value(name) AS name, max(greatest("
            "  jaro_winkler_similarity(key, $1), if(contains(key, $1), 0.95, 0))) AS likeness "
            "FROM (SELECT business_name AS name, business_name_norm AS key FROM rmd_filings "
            "      UNION SELECT company, company_norm FROM blocks) "
            "WHERE key IS NOT NULL GROUP BY key HAVING likeness >= 0.88 "
            "ORDER BY likeness DESC, name LIMIT 12",
            [key],
        ) if key else []
        return {
            "found": False,
            "similar_names": [c["name"] for c in close],
            "note": "No carrier or FCC registration under that. A name matches only when it is "
            "the same apart from Inc, LLC, punctuation and spacing.",
        }

    states: dict[str, int] = {}
    for h in held:
        states[h["state"] or "?"] = states.get(h["state"] or "?", 0) + h["blocks"]
    answer = {
        "found": True,
        "carrier": held[0]["company"] if held else None,
        "ocns": sorted({h["ocn"] for h in held}),
        "number_blocks_held": sum(states.values()),
        "states": dict(sorted(states.items(), key=lambda kv: -kv[1])[:15]),
    }
    if provider is None:
        return answer | {"fcc_registration": None,
                         "note": "Holds numbers, but no FCC registration under this name was found."}
    return answer | {
        k.removeprefix("provider_"): v
        for k, v in provider.items()
        if v not in (None, [], "") and k != "provider_same_name_filers"
    }


def _status(wh: Warehouse, *, allow_paid: bool) -> dict[str, Any]:
    from ratecenter.bulk import DATASETS

    datasets = {}
    for name, module in DATASETS.items():
        rows = wh.table_count(module.TABLE)
        last = wh.last_sync(name)
        datasets[name] = {
            "rows": rows,
            "loaded": str(last.fetched_at)[:10] if last and last.fetched_at else None,
            "published": str(last.source_as_of) if last and last.source_as_of else None,
        } if rows else "not loaded"
    window = wh.ftc_window()
    return {
        "datasets": datasets,
        "ftc_complaints_cover": (
            f"{window['first_day']} to {window['last_day']}" if window else "not loaded"
        ),
        "paid_lookups": "available through paid_lookup" if allow_paid else "turned off",
    }
