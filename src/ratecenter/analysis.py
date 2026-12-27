"""Analysis utilities for IOC correlation and block scanning.

Correlation runs as SQL against the local warehouse. A thousands block is
1,000 consecutive numbers assigned to one carrier at one rate center, so two
unrelated subjects landing in the same block is unlikely and three is not
chance — shared-block is the highest-weighted signal here, and unlike the old
sampled version it is now exact.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path

import httpx

from ratecenter.bulk.columns import sql_contact_phone
from ratecenter.cache import ResponseCache
from ratecenter.exceptions import WarehouseUnavailable
from ratecenter.http_client import create_client
from ratecenter.models import Disclosure
from ratecenter.sources import (
    fcc_complaints,
    ftc_dnc,
    localcallingguide,
    robokiller,
    telcodata,
)
from ratecenter.warehouse import Warehouse, open_for_reading
from ratecenter.watchlist import Watchlist

logger = logging.getLogger(__name__)

# Relative weight of each correlation, highest first. Shared block dominates:
# it is a 1-in-1,000 co-occurrence under the same carrier at the same rate
# center, where a shared rate center only means "same town".
SIGNAL_WEIGHTS = {
    "shared_block": 10,
    # Somebody's earlier conclusion about this very number, or about another in
    # the same thousand. Only when the operator supplied a watchlist.
    "watchlist_match": 9,
    "watchlist_block": 7,
    "provider_enforcement": 8,
    # Removed once and registered again. Worth knowing, and half the weight,
    # as in the per-number score.
    "provider_reinstated": 4,
    "shared_ocn": 6,
    "shared_parent": 5,
    "shared_registration": 5,
    "disposable_number": 5,
    "shared_carrier": 4,
    "foreign_provider": 4,
    "shared_rate_center": 3,
    "stir_shaken_gap": 3,
}

# One filing per carrier name and one filer per FRN, so a target cannot fan
# out into duplicate correlation rows.
_BASE_CTE = """
WITH {targets_cte},
rmd_by_name AS (
    SELECT business_name_norm AS name_key, 'ocn_name' AS link, * FROM rmd_filings
    QUALIFY row_number() OVER (
        PARTITION BY business_name_norm ORDER BY last_updated DESC NULLS LAST, filing_id
    ) = 1
),
rmd_pick AS (
    SELECT * FROM rmd_by_name
    {declared_names}
),
f499_by_frn AS (
    SELECT * FROM form499
    QUALIFY row_number() OVER (
        PARTITION BY coresid ORDER BY last_filing DESC NULLS LAST, filer_499_id
    ) = 1
),
f499_by_name AS (
    SELECT * FROM form499
    QUALIFY row_number() OVER (
        PARTITION BY legal_name_norm ORDER BY last_filing DESC NULLS LAST, filer_499_id
    ) = 1
),
cnac_held AS (
    -- Codes held outside the US geographic plan: Canada, and the
    -- non-geographic 5XX codes. Neither is pooled.
    SELECT * FROM {cnac_source} WHERE company IS NOT NULL
    QUALIFY row_number() OVER (
        PARTITION BY npa, nxx ORDER BY assign_date DESC NULLS LAST
    ) = 1
),
resolved AS (
    SELECT
        t.e164, t.npa, t.nxx, t.block,
        b.npa_nxx_x,
        -- The block file lists pooled prefixes only. Where a prefix is not
        -- pooled -- most landlines, and all of Canada -- the code holder holds
        -- every number under it. A pooled block with no assignee is a block
        -- nobody holds, and the code holder is not its holder.
        coalesce(b.ocn, k.ocn, h.ocn) AS ocn,
        coalesce(b.company, k.company, h.company) AS company,
        coalesce(b.company_norm, k.company_norm, h.company_norm) AS company_norm,
        b.status, b.status_desc,
        b.date_assigned, b.contaminated,
        coalesce(b.rate_center, c.rate_center, k.rate_center) AS rate_center,
        coalesce(b.state, c.state, k.state) AS state,
        b.region,
        coalesce(c.ocn, k.ocn) AS code_holder_ocn,
        coalesce(c.company, k.company) AS code_holder_company,
        coalesce(c.assign_date, k.assign_date) AS code_assign_date,
        coalesce(c.pooled_code, k.pooled_code) AS pooled_code,
        coalesce(c.in_service, k.in_service) AS in_service,
        r.filing_id AS rmd_id, r.frn, r.business_name, r.foreign_provider,
        r.country, r.implementation, {contact_phone} AS contact_phone,
        r.role_voice_service, r.role_gateway, r.role_intermediate,
        coalesce(ff.legal_name, fn.legal_name) AS legal_name,
        coalesce(ff.holding_company, fn.holding_company) AS holding_company,
        coalesce(ff.principal_comm_type, fn.principal_comm_type) AS principal_comm_type,
        coalesce(ff.dc_agent, fn.dc_agent) AS dc_agent,
        coalesce(ff.hq_city, fn.hq_city) AS hq_city,
        coalesce(ff.hq_state, fn.hq_state) AS hq_state,
        CASE
            WHEN r.filing_id IS NOT NULL OR ff.coresid IS NOT NULL THEN r.link
            ELSE NULL
        END AS provider_resolution
    FROM targets t
    LEFT JOIN blocks b ON b.npa = t.npa AND b.nxx = t.nxx AND b.block = t.block
    LEFT JOIN co_codes c ON c.npa = t.npa AND c.nxx = t.nxx
    LEFT JOIN co_codes h ON h.npa = t.npa AND h.nxx = t.nxx AND b.npa IS NULL
    LEFT JOIN cnac_held k ON k.npa = t.npa AND k.nxx = t.nxx
    LEFT JOIN rmd_pick r
        ON r.name_key = coalesce(b.company_norm, k.company_norm, h.company_norm)
    LEFT JOIN f499_by_frn ff ON ff.coresid = r.frn
    LEFT JOIN f499_by_name fn
        ON fn.legal_name_norm = coalesce(b.company_norm, k.company_norm, h.company_norm)
)
"""


# What `cnac_held` reads when the warehouse predates the Canadian dataset and
# was opened read-only, so the table could not be created: the same columns,
# no rows.
_NO_CNAC = (
    "(SELECT NULL::VARCHAR AS npa, NULL::VARCHAR AS nxx, NULL::VARCHAR AS ocn, "
    "NULL::VARCHAR AS company, NULL::VARCHAR AS company_norm, "
    "NULL::VARCHAR AS rate_center, NULL::VARCHAR AS state, NULL::DATE AS assign_date, "
    "NULL::BOOLEAN AS pooled_code, NULL::BOOLEAN AS in_service WHERE false)"
)


# A name exactly one filer gives as another of its own, where nobody files
# under it. The same rule as Warehouse._resolve_by_declared_name.
_DECLARED_NAMES = """
    UNION ALL
    SELECT n.name_norm AS name_key, 'ocn_declared_name' AS link, f.*
    FROM (
        SELECT name_norm, any_value(filing_id) AS filing_id FROM rmd_names
        GROUP BY name_norm HAVING count(DISTINCT frn) = 1
    ) n
    JOIN rmd_filings f USING (filing_id)
    WHERE NOT EXISTS (SELECT 1 FROM rmd_by_name m WHERE m.name_key = n.name_norm)
"""

_HELD_COLUMNS = (
    "npa, nxx, ocn, company, company_norm, rate_center, state, assign_date, "
    "pooled_code, in_service"
)
_5XX_AS_HELD = (
    "SELECT npa, nxx, ocn, company, company_norm, NULL::VARCHAR AS rate_center, "
    "NULL::VARCHAR AS state, NULL::DATE AS assign_date, NULL::BOOLEAN AS pooled_code, "
    "in_service FROM codes_5xx"
)


def _base_cte(wh: Warehouse, targets_cte: str) -> str:
    parts = []
    if wh.has_data("cnac_co_codes"):
        parts.append(f"SELECT {_HELD_COLUMNS} FROM cnac_co_codes")
    if wh.has_data("codes_5xx"):
        parts.append(_5XX_AS_HELD)
    source = f"({' UNION ALL '.join(parts)})" if parts else _NO_CNAC
    return _BASE_CTE.format(
        targets_cte=targets_cte,
        cnac_source=source,
        declared_names=_DECLARED_NAMES if wh.has_data("rmd_names") else "",
        contact_phone=sql_contact_phone("r.contact_phone"),
    )


async def scan_thousands_block(
    client: httpx.AsyncClient,
    npa: str,
    nxx: str,
    block_digit: str,
    sample_suffixes: list[str] | None = None,
) -> tuple[list[dict], dict]:
    """Scan a sample of numbers in a thousands block via RoboKiller.

    Returns (hits, coverage). Hits are numbers with any signal; coverage says
    how much of the plan actually ran. The scan stops on the first block or
    failure, and a scan that got 3 of 20 samples in must not look identical to
    one that completed.
    """
    if sample_suffixes is None:
        # Sample evenly across the block: X000, X100, X200, ..., X900 plus some randoms
        sample_suffixes = [
            f"{block_digit}{h:01d}{t:02d}"
            for h in range(10)
            for t in [0, 50]
        ]

    hits: list[dict] = []
    attempted = 0
    stopped_early: str | None = None

    for suffix in sample_suffixes:
        result = await robokiller.lookup(client, npa, nxx, suffix)
        attempted += 1
        if result.get("_failed") or result.get("_blocked"):
            stopped_early = "blocked" if result.get("_blocked") else "failed"
            logger.warning(
                "RoboKiller %s for %s-%s-%s after %d/%d samples — partial coverage",
                stopped_early, npa, nxx, suffix, attempted - 1, len(sample_suffixes),
            )
            break

        if result.get("spam_total_calls") or result.get("spam_reputation") == "negative":
            hits.append({
                "number": f"+1{npa}{nxx}{suffix}",
                "formatted": f"{npa}-{nxx}-{suffix}",
                "spam_reputation": result.get("spam_reputation", "unknown"),
                "spam_total_calls": result.get("spam_total_calls"),
                "spam_user_reports": result.get("spam_user_reports"),
            })

    coverage = {
        "planned": len(sample_suffixes),
        "attempted": attempted - (1 if stopped_early else 0),
        "complete": stopped_early is None,
        "stopped_early": stopped_early,
    }
    return hits, coverage


async def map_npa_nxx_blocks(
    client: httpx.AsyncClient,
    cache: ResponseCache,
    npa: str,
    nxx: str,
    disclosures: list[Disclosure],
) -> dict:
    """Carrier mapping for all thousands blocks in an NPA-NXX, asked online.

    Returns dict with prefix-level info and per-block carrier assignments.
    """
    def recorder(party: str) -> Callable[[bool], None]:
        def record(from_cache: bool) -> None:
            note = "; answered from the cache of an earlier request" if from_cache else ""
            disclosures.append(
                Disclosure(party=party, identifier=f"{npa}-{nxx}", identifier_type="npa_nxx",
                           at=datetime.now(UTC), purpose="prefix carrier lookup" + note)
            )
        return record

    lcg_data = await localcallingguide.lookup(
        client, cache, npa, nxx, allow_network=True, on_send=recorder("localcallingguide")
    )
    telco_data = await telcodata.lookup(
        client, cache, npa, nxx, allow_network=True, on_send=recorder("telcodata")
    )

    return {
        "npa_nxx": f"{npa}-{nxx}",
        "lcg": lcg_data,
        "telcodata": telco_data,
    }


def _targets_cte(targets: list[dict]) -> tuple[str, list]:
    """Inline the target list as a VALUES CTE.

    The warehouse is opened read-only for investigation, so the targets cannot
    be staged in a table.
    """
    values = ", ".join("(?, ?, ?, ?)" for _ in targets)
    params: list = []
    for t in targets:
        params.extend([t["e164"], t["npa"], t["nxx"], t["xxxx"][0]])
    return f"targets AS (SELECT * FROM (VALUES {values}) AS v(e164, npa, nxx, block))", params


def _grouped(
    wh: Warehouse,
    targets_cte: str,
    params: list,
    *,
    keys: str,
    label: str,
    extra: str = "",
    where: str = "",
    having: str = "",
) -> list[dict]:
    """Run one GROUP BY correlation over the resolved target set.

    `extra` holds aggregate expressions for context columns, so it is selected
    but never grouped on.
    """
    sql = _base_cte(wh, targets_cte) + f"""
        SELECT {keys}, {extra + ', ' if extra else ''}
               count(DISTINCT e164) AS number_count,
               list(DISTINCT e164 ORDER BY e164) AS numbers
        FROM resolved
        WHERE {where or '1=1'}
        GROUP BY {keys}
        HAVING count(DISTINCT e164) > 1 {'AND ' + having if having else ''}
        ORDER BY number_count DESC, {keys}
    """
    rows = wh.query(sql, list(params))
    for row in rows:
        row["signal"] = label
        row["weight"] = SIGNAL_WEIGHTS.get(label, 1)
    return rows


def run_warehouse_correlation(wh: Warehouse, targets: list[dict]) -> dict:
    """Answer the investigative questions with local joins instead of fetches."""
    wh.prepare(t["e164"][2:] for t in targets)
    targets_cte, params = _targets_cte(targets)

    resolved = wh.query(
        _base_cte(wh, targets_cte) + " SELECT * FROM resolved ORDER BY e164",
        list(params),
    )
    enforcement = _attach_enforcement(wh, resolved)

    correlations = {
        "shared_block": _grouped(
            wh, targets_cte, params,
            keys="npa, nxx, block",
            extra="min(company) AS carrier, min(ocn) AS ocn, "
                  "min(rate_center) AS rate_center",
            label="shared_block",
            where="ocn IS NOT NULL",
        ),
        "shared_ocn": _grouped(
            wh, targets_cte, params,
            keys="ocn",
            extra="min(company) AS carrier",
            label="shared_ocn",
            where="ocn IS NOT NULL",
        ),
        "shared_carrier": _grouped(
            wh, targets_cte, params,
            keys="company_norm",
            extra="min(company) AS carrier",
            label="shared_carrier",
            where="company_norm IS NOT NULL",
        ),
        "shared_parent": _grouped(
            wh, targets_cte, params,
            keys="holding_company",
            label="shared_parent",
            where="holding_company IS NOT NULL",
        ),
        # Different carriers, one contact number behind them, whether that is
        # one filing covering both or two filings. A group under a single
        # carrier name is already shared_carrier.
        "shared_registration": _grouped(
            wh, targets_cte, params,
            keys="contact_phone",
            extra="list(DISTINCT company ORDER BY company) AS carriers",
            label="shared_registration",
            where="contact_phone IS NOT NULL",
            having="count(DISTINCT company_norm) > 1",
        ),
        "shared_rate_center": _grouped(
            wh, targets_cte, params,
            keys="rate_center, state",
            label="shared_rate_center",
            where="rate_center IS NOT NULL",
        ),
    }

    foreign = wh.query(
        _base_cte(wh, targets_cte) + """
            SELECT business_name AS provider, country, count(DISTINCT e164) AS number_count,
                   list(DISTINCT e164 ORDER BY e164) AS numbers
            FROM resolved WHERE foreign_provider = 'Yes'
            GROUP BY 1, 2 ORDER BY number_count DESC, 1, 2
        """,
        list(params),
    )

    # An incomplete STIR/SHAKEN attestation on a provider that carries gateway
    # or intermediate traffic.
    stir_gaps = wh.query(
        _base_cte(wh, targets_cte) + """
            SELECT business_name AS provider, implementation,
                   bool_or(role_gateway) AS gateway,
                   bool_or(role_intermediate) AS intermediate,
                   count(DISTINCT e164) AS number_count, list(DISTINCT e164 ORDER BY e164) AS numbers
            FROM resolved
            WHERE implementation IS NOT NULL
              AND implementation NOT ILIKE 'Complete%'
            GROUP BY 1, 2 ORDER BY number_count DESC, 1, 2
        """,
        list(params),
    )

    distributions = {
        "rate_center": _distribution(wh, targets_cte, params, "rate_center"),
        "state": _distribution(wh, targets_cte, params, "state"),
        "carrier": _distribution(wh, targets_cte, params, "company"),
        "provider_parent": _distribution(wh, targets_cte, params, "holding_company"),
        "block_status": _distribution(wh, targets_cte, params, "status_desc"),
        "lata": {},
    }

    unresolved = [r["e164"] for r in resolved if r["ocn"] is None]
    no_provider = [r["e164"] for r in resolved if r["ocn"] and not r["legal_name"]]

    signals = _rank_signals(correlations, foreign, stir_gaps, enforcement)
    disposable = wh.disposable_listings(t["e164"] for t in targets)
    if disposable:
        signals.append(
            {
                "signal": "disposable_number",
                "weight": SIGNAL_WEIGHTS["disposable_number"],
                "key": "on sites that show their texts to anyone",
                "number_count": len(disposable),
                "numbers": sorted(disposable),
            }
        )
        _sort_signals(signals)

    return {
        "resolved_targets": resolved,
        "correlations": correlations,
        "foreign_providers": foreign,
        "stir_shaken_gaps": stir_gaps,
        "enforcement_providers": enforcement,
        # None when the list was never synced, which is not the same as none found.
        "disposable_numbers": disposable,
        "distributions": distributions,
        "signals": signals,
        "coverage": {
            "targets": len(targets),
            "blocks_matched": len(targets) - len(unresolved),
            "unmatched_numbers": unresolved,
            "provider_unresolved_numbers": no_provider,
        },
        "notes": [
            "LATA is not published in the NANPA bulk files; it is only available "
            "from LocalCallingGuide over the network, so the LATA distribution is "
            "empty for warehouse-served investigations.",
            _enforcement_note(wh),
            "Providers are resolved from OCN through the normalized carrier name "
            "because this RMD export has no OCN column; an FRN-based match is only "
            "possible when a live Telcodata lookup supplied the FRN.",
        ],
    }


_ENFORCEMENT_FIELDS = (
    "provider_enforcement",
    "provider_enforcement_basis",
    "provider_enforcement_actions",
    "provider_reinstated",
    "provider_related_count",
    "provider_related_on_record",
)


def _attach_enforcement(wh: Warehouse, resolved: list[dict]) -> list[dict]:
    """Put what is on record against each carrier on its targets, and list it.

    Resolved through the same call `enrich` makes, so a list and a lookup
    cannot disagree about a carrier, and so a provider removed and gone from
    every current table is still found: it is in no join above.
    """
    by_carrier: dict[tuple, list[dict]] = {}
    for row in resolved:
        row.update(dict.fromkeys(_ENFORCEMENT_FIELDS))
        if row["ocn"]:
            by_carrier.setdefault((row["ocn"], row["company_norm"]), []).append(row)

    found: list[dict] = []
    for (ocn, company_norm), rows in by_carrier.items():
        provider = wh.resolve_provider(ocn=ocn, company_norm=company_norm)
        if provider is None:
            continue
        for row in rows:
            row.update({f: provider.get(f) for f in _ENFORCEMENT_FIELDS})
        if provider.get("provider_enforcement") is not True:
            continue
        numbers = sorted({row["e164"] for row in rows})
        found.append(
            {
                "provider": provider.get("provider_entity") or rows[0]["company"],
                "carrier": rows[0]["company"],
                "ocn": ocn,
                "basis": provider["provider_enforcement_basis"],
                "reinstated": bool(provider.get("provider_reinstated")),
                "actions": provider.get("provider_enforcement_actions") or [],
                "number_count": len(numbers),
                "numbers": numbers,
            }
        )
    found.sort(key=lambda f: (f["reinstated"], -f["number_count"], f["ocn"]))
    return found


def _enforcement_note(wh: Warehouse) -> str:
    if wh.has_data("fcc_enforcement"):
        return (
            "enforcement_providers comes from published FCC orders and from providers "
            "that left the Robocall Mitigation Database between observed exports. A "
            "carrier is linked to its filing by company name; each basis says so."
        )
    return (
        "No published FCC orders are loaded, so an empty enforcement_providers says "
        "nothing about these carriers. Run `sync --source fcc_enforcement`."
    )


def _distribution(wh: Warehouse, targets_cte: str, params: list, column: str) -> dict:
    rows = wh.query(
        _base_cte(wh, targets_cte) + f"""
            SELECT {column} AS key, count(DISTINCT e164) AS number_count
            FROM resolved WHERE {column} IS NOT NULL
            GROUP BY 1 ORDER BY number_count DESC, key
        """,
        list(params),
    )
    return {r["key"]: r["number_count"] for r in rows}


def _rank_signals(
    correlations: dict,
    foreign: list[dict],
    stir_gaps: list[dict],
    enforcement: list[dict] | None = None,
) -> list[dict]:
    """Flatten every hit into one weighted, ranked list."""
    signals: list[dict] = []
    for row in enforcement or []:
        name = "provider_reinstated" if row["reinstated"] else "provider_enforcement"
        signals.append(
            {
                "signal": name,
                "weight": SIGNAL_WEIGHTS[name],
                "key": f"{row['provider']}: {row['basis']}",
                "number_count": row["number_count"],
                "numbers": row["numbers"],
            }
        )
    for name, rows in correlations.items():
        for row in rows:
            signals.append(
                {
                    "signal": name,
                    "weight": SIGNAL_WEIGHTS.get(name, 1),
                    "key": _signal_key(name, row),
                    "number_count": row["number_count"],
                    "numbers": row["numbers"],
                }
            )
    for row in foreign:
        signals.append(
            {
                "signal": "foreign_provider",
                "weight": SIGNAL_WEIGHTS["foreign_provider"],
                "key": f"{row['provider']} ({row['country']})",
                "number_count": row["number_count"],
                "numbers": row["numbers"],
            }
        )
    for row in stir_gaps:
        signals.append(
            {
                "signal": "stir_shaken_gap",
                "weight": SIGNAL_WEIGHTS["stir_shaken_gap"],
                "key": f"{row['provider']}: {row['implementation']}",
                "number_count": row["number_count"],
                "numbers": row["numbers"],
            }
        )
    _sort_signals(signals)
    return signals


def _sort_signals(signals: list[dict]) -> None:
    signals.sort(key=lambda s: (-s["weight"], -s["number_count"], s["key"] or ""))


def add_watchlist(report: dict, numbers: Iterable[str], watchlist: Watchlist) -> None:
    """Add what the operator's own list says about these numbers to a report."""
    exact: dict[str, dict] = {}
    nearby: dict[str, dict] = {}
    for number in dict.fromkeys(numbers):
        for entries, found, name in (
            (watchlist.matches(number), exact, "watchlist_match"),
            (watchlist.neighbours(number), nearby, "watchlist_block"),
        ):
            for entry in entries:
                key = str(entry) if name == "watchlist_match" else (
                    f"same thousand as {entry.number}: {entry}"
                )
                row = found.setdefault(key, {"signal": name, "key": key, "numbers": []})
                if number not in row["numbers"]:
                    row["numbers"].append(number)

    rows = [
        row | {"weight": SIGNAL_WEIGHTS[row["signal"]], "number_count": len(row["numbers"])}
        for row in (*exact.values(), *nearby.values())
    ]
    report["watchlist"] = {"entries": len(watchlist), "found": rows}
    signals = report.setdefault("signals", [])
    signals.extend(rows)
    _sort_signals(signals)


def _signal_key(name: str, row: dict) -> str:
    if name == "shared_block":
        return f"{row['npa']}-{row['nxx']}-{row['block']}XXX ({row.get('carrier') or '?'})"
    if name == "shared_ocn":
        return f"{row['ocn']} ({row.get('carrier') or '?'})"
    if name == "shared_carrier":
        return row.get("carrier") or row.get("company_norm") or "?"
    if name == "shared_parent":
        return row.get("holding_company") or "?"
    if name == "shared_registration":
        return " + ".join(sorted(row["carriers"])) + " register with one contact number"
    if name == "shared_rate_center":
        return f"{row.get('rate_center')}, {row.get('state')}"
    return "?"


async def run_block_investigation(
    targets: list[dict],
    cache: ResponseCache,
    output_path: Path,
    sample_size: int = 20,
    warehouse: Warehouse | None = None,
    watchlist: Watchlist | None = None,
    allow_network: bool = False,
) -> dict:
    """Run a full investigation for a list of target numbers.

    The correlations are exact local joins and nothing is disclosed to a third
    party. Without a usable warehouse this raises WarehouseUnavailable, unless
    `allow_network` was given: then it asks two public sites about each prefix
    and RoboKiller about twenty numbers in each target's block, and lists all
    of it under `disclosures` in the report.

    The report keeps every key the previous version emitted; new findings are
    added as new sections.

    Args:
        targets: list of dicts with keys: e164, npa, nxx, xxxx
        cache: ResponseCache instance
        output_path: path to write investigation JSON
        sample_size: how many numbers to probe per block (network path only)
        warehouse: an open warehouse, or None to use the configured one
        watchlist: numbers already known about, to be matched against these
        allow_network: agree to the online path when there is no warehouse

    Returns:
        Investigation report dict
    """
    targets = list({t["e164"]: t for t in targets}.values())
    wh, owns_warehouse = warehouse, False
    if wh is None:
        try:
            wh, owns_warehouse = open_for_reading(), True
        except WarehouseUnavailable as exc:
            if not allow_network:
                raise
            logger.warning("%s Asking online instead.", exc)
    try:
        if wh is not None:
            report = _build_warehouse_report(wh, targets)
        else:
            report = await _run_network_investigation(targets, cache, sample_size)
    finally:
        if owns_warehouse and wh is not None:
            wh.close()

    if watchlist is not None:
        add_watchlist(report, (t["e164"] for t in targets), watchlist)

    with open(output_path, "w") as f:
        json.dump(report, f, indent=2, default=str)

    return report


def _build_warehouse_report(wh: Warehouse, targets: list[dict]) -> dict:
    """Assemble the investigation report from local joins."""
    result = run_warehouse_correlation(wh, targets)
    resolved = result["resolved_targets"]

    by_prefix: dict[tuple[str, str], list[dict]] = {}
    for row in resolved:
        by_prefix.setdefault((row["npa"], row["nxx"]), []).append(row)

    carrier_maps = []
    for (npa, nxx), rows in sorted(by_prefix.items()):
        prefix = wh.lookup_prefix(npa, nxx) or {}
        blocks = [
            {
                "block_id": b["block"],
                "ocn": b["ocn"],
                "company": b["company"],
                "status": b.get("status"),
                "effdate": b.get("date_assigned"),
            }
            for b in prefix.get("blocks", [])
        ]
        carrier_maps.append(
            {
                "npa_nxx": f"{npa}-{nxx}",
                "rate_center": rows[0].get("rate_center") or prefix.get("rate_center"),
                "state": rows[0].get("state") or prefix.get("state"),
                # Not published in the NANPA bulk files — see report notes.
                "lata": None,
                "prefix_ocn": prefix.get("ocn"),
                "prefix_carrier": prefix.get("company"),
                "lcg_blocks": blocks,
                "telcodata_blocks": blocks,
                "_source_path": "warehouse",
            }
        )

    def as_map(rows: list[dict], key: str) -> dict:
        return {str(r[key]): r["numbers"] for r in rows if r.get(key)}

    correlations = result["correlations"]
    cross_references = {
        # Existing keys, now computed exactly rather than sampled.
        "shared_ocn": as_map(correlations["shared_ocn"], "ocn"),
        "shared_lata": {},
        "carrier_type_distribution": result["distributions"]["carrier"],
        "block_reputation_density": {},
        # New sections.
        "shared_block": {
            f"{r['npa']}-{r['nxx']}-{r['block']}": r["numbers"]
            for r in correlations["shared_block"]
        },
        "shared_carrier": as_map(correlations["shared_carrier"], "carrier"),
        "shared_parent": as_map(correlations["shared_parent"], "holding_company"),
        "shared_registration": as_map(correlations["shared_registration"], "contact_phone"),
        "shared_rate_center": {
            f"{r['rate_center']}, {r['state']}": r["numbers"]
            for r in correlations["shared_rate_center"]
        },
    }

    freshness = {
        s.source: {
            "fetched_at": s.fetched_at,
            "row_count": s.row_count,
            "age_days": round(s.age_days, 1) if s.age_days is not None else None,
            "source_as_of": s.source_as_of,
        }
        for s in wh.freshness(
            ["nanpa_blocks", "nanpa_cocodes", "cnac_cocodes", "fcc_rmd", "fcc_499", "fcc_enforcement"]
        )
    }

    # Whether each number is on the disposable list feeds its score.
    disposable = result["disposable_numbers"]
    for row in resolved:
        row["disposable_listed"] = None if disposable is None else row["e164"] in disposable
        row["disposable_last_seen"] = (disposable or {}).get(row["e164"])

    scored = {row["e164"]: _score_resolved(wh, row) for row in resolved}

    return {
        "investigation_ts": datetime.now(UTC).isoformat(),
        "mode": "warehouse",
        # Every line of this report is a local join.
        "disclosures": [],
        "targets": targets,
        "block_scans": [],
        "carrier_maps": carrier_maps,
        "cross_references": cross_references,
        "correlations": correlations,
        "signals": result["signals"],
        "providers": [
            {
                "e164": r["e164"],
                "block": f"{r['npa']}-{r['nxx']}-{r['block']}",
                "ocn": r["ocn"],
                "carrier": r["company"],
                "provider_entity": r["legal_name"] or r["business_name"],
                "provider_parent": r["holding_company"],
                "provider_foreign": r["foreign_provider"],
                "provider_country": r["country"],
                "provider_call_role": _call_role(r),
                "provider_comm_type": r["principal_comm_type"],
                "provider_agent": r["dc_agent"],
                "provider_stir_shaken": r["implementation"],
                "provider_resolution": r["provider_resolution"],
                "provider_enforcement": r["provider_enforcement"],
                "provider_enforcement_basis": r["provider_enforcement_basis"],
                "provider_reinstated": r["provider_reinstated"],
                "provider_related_count": r["provider_related_count"],
                "provider_related_on_record": r["provider_related_on_record"],
                "rate_center": r["rate_center"],
                "state": r["state"],
                "block_status": r["status_desc"],
                "block_assigned": r["date_assigned"],
                "code_assign_date": r["code_assign_date"],
                "disposable_listed": r["disposable_listed"],
                "disposable_last_seen": r["disposable_last_seen"],
                # Computed from local joins only — no paid dip has been spent
                # yet. verify-sample selects on these bands.
                "fraud_score": scored[r["e164"]]["fraud_score"],
                "synthetic_identity_score": scored[r["e164"]]["synthetic_identity_score"],
            }
            for r in resolved
        ],
        "foreign_providers": result["foreign_providers"],
        "stir_shaken_gaps": result["stir_shaken_gaps"],
        "enforcement_providers": result["enforcement_providers"],
        "disposable_numbers": result["disposable_numbers"],
        "distributions": result["distributions"],
        "coverage": result["coverage"],
        "warehouse": freshness,
        "notes": result["notes"],
    }


def _score_resolved(wh: Warehouse, row: dict) -> dict:
    """Score one resolved target from warehouse data alone.

    Everything here is a local join, so an investigation can rank its targets
    before spending anything on a paid dip — which is exactly what
    `verify-sample` then selects on.
    """
    from ratecenter.models import PhoneEnrichment
    from ratecenter.scoring import score_record

    foreign_raw = (row.get("foreign_provider") or "").strip().upper()
    foreign = True if foreign_raw == "YES" else False if foreign_raw == "NO" else None

    record = PhoneEnrichment(
        e164=row["e164"],
        npa=row["npa"],
        nxx=row["nxx"],
        block=row["block"],
        block_ocn=row.get("ocn"),
        block_carrier=row.get("company"),
        block_assign_date=row.get("date_assigned") or row.get("code_assign_date"),
        **_complaint_fields(wh, row),
        rate_center=row.get("rate_center"),
        rate_center_state=row.get("state"),
        provider_entity=row.get("legal_name") or row.get("business_name"),
        provider_parent=row.get("holding_company"),
        provider_foreign=foreign,
        provider_foreign_country=row.get("country"),
        provider_call_role=_call_role(row),
        provider_resolution=row.get("provider_resolution"),
        provider_stir_shaken=row.get("implementation"),
        provider_enforcement=row.get("provider_enforcement"),
        provider_enforcement_basis=row.get("provider_enforcement_basis"),
        provider_enforcement_actions=row.get("provider_enforcement_actions") or [],
        provider_reinstated=row.get("provider_reinstated"),
        disposable_listed=row.get("disposable_listed"),
        disposable_last_seen=(
            str(row["disposable_last_seen"]) if row.get("disposable_last_seen") else None
        ),
        fetched_at=datetime.now(UTC),
    )
    return score_record(record, warehouse=wh)


def _complaint_fields(wh: Warehouse, row: dict) -> dict:
    """The complaints `enrich` puts on a record, so the two score alike."""
    where = (row["npa"], row["nxx"], row["e164"][-4:])
    found = ftc_dnc.lookup_local(wh, *where) | fcc_complaints.lookup_local(wh, *where)
    return {k: v for k, v in found.items() if not k.startswith("_")}


def _call_role(row: dict) -> str | None:
    roles = []
    if row.get("role_voice_service"):
        roles.append("originating")
    if row.get("role_intermediate"):
        roles.append("intermediate")
    if row.get("role_gateway"):
        roles.append("gateway")
    return "/".join(roles) or None


async def _run_network_investigation(
    targets: list[dict],
    cache: ResponseCache,
    sample_size: int = 20,
) -> dict:
    """The online investigation, for somebody with no warehouse who agreed to it."""
    disclosures: list[Disclosure] = []
    async with create_client() as client:
        report = {
            "investigation_ts": datetime.now(UTC).isoformat(),
            "targets": [],
            "block_scans": [],
            "carrier_maps": [],
            "cross_references": {},
        }

        # 1. Map all NPA-NXX carrier landscapes
        unique_prefixes = dict.fromkeys((t["npa"], t["nxx"]) for t in targets)
        carrier_maps = {}
        for npa, nxx in unique_prefixes:
            logger.info("Mapping carrier blocks for %s-%s...", npa, nxx)
            carrier_maps[(npa, nxx)] = await map_npa_nxx_blocks(
                client, cache, npa, nxx, disclosures
            )

        # 2. Scan thousands blocks around each target
        block_scans = {}
        for t in targets:
            npa, nxx, xxxx = t["npa"], t["nxx"], t["xxxx"]
            block_digit = xxxx[0]
            block_key = f"{npa}-{nxx}-{block_digit}"

            if block_key in block_scans:
                continue  # Already scanned this block

            logger.info("Scanning block %sXXX for reputation signals...", block_key)
            hits, coverage = await scan_thousands_block(client, npa, nxx, block_digit)
            disclosures.append(
                Disclosure(
                    party="robokiller", identifier=block_key, identifier_type="thousands_block",
                    at=datetime.now(UTC),
                    purpose=f"reputation of {coverage['attempted']} numbers spaced through "
                    "the block",
                )
            )
            if not coverage["complete"]:
                logger.warning(
                    "Block %s scanned %d/%d samples before RoboKiller %s — "
                    "results are partial",
                    block_key, coverage["attempted"], coverage["planned"],
                    coverage["stopped_early"],
                )
            block_scans[block_key] = {
                "block": block_key,
                "hits": hits,
                "hit_count": len(hits),
                "total_calls_in_block": sum(
                    h.get("spam_total_calls") or 0 for h in hits
                ),
                # Without this, a partial scan is indistinguishable from a
                # clean one in the report.
                "coverage": coverage,
            }

        # 3. Build cross-reference analysis
        # OCN clustering
        ocn_to_numbers: dict[str, list[str]] = {}
        for t in targets:
            npa, nxx = t["npa"], t["nxx"]
            cm = carrier_maps.get((npa, nxx), {})
            ocn = cm.get("lcg", {}).get("ocn")
            if ocn:
                ocn_to_numbers.setdefault(ocn, []).append(t["e164"])

        # LATA clustering
        lata_to_numbers: dict[str, list[str]] = {}
        for t in targets:
            npa, nxx = t["npa"], t["nxx"]
            cm = carrier_maps.get((npa, nxx), {})
            lata = cm.get("lcg", {}).get("lata")
            if lata:
                lata_to_numbers.setdefault(lata, []).append(t["e164"])

        # Carrier type analysis
        carrier_types: dict[str, list[str]] = {}
        for t in targets:
            npa, nxx = t["npa"], t["nxx"]
            telco = carrier_maps.get((npa, nxx), {}).get("telcodata", [])
            for block_data in telco:
                if isinstance(block_data, dict) and block_data.get("block_type"):
                    carrier_types.setdefault(block_data["block_type"], []).append(t["e164"])

        # Neighboring block reputation density
        block_density: dict[str, dict] = {}
        for block_key, scan in block_scans.items():
            if scan["hit_count"] > 0:
                block_density[block_key] = {
                    "negative_numbers_found": scan["hit_count"],
                    "total_calls_across_block": scan["total_calls_in_block"],
                    "numbers": [h["formatted"] for h in scan["hits"]],
                    "coverage": scan["coverage"],
                }

        report["carrier_maps"] = [
            {
                "npa_nxx": f"{npa}-{nxx}",
                "rate_center": cm.get("lcg", {}).get("rate_center"),
                "state": cm.get("lcg", {}).get("rate_center_state"),
                "lata": cm.get("lcg", {}).get("lata"),
                "prefix_ocn": cm.get("lcg", {}).get("ocn"),
                "prefix_carrier": cm.get("lcg", {}).get("company"),
                "lcg_blocks": cm.get("lcg", {}).get("blocks", []),
                "telcodata_blocks": [
                    b for b in cm.get("telcodata", [])
                    if isinstance(b, dict) and not b.get("_failed") and not b.get("_blocked")
                ],
            }
            for (npa, nxx), cm in carrier_maps.items()
        ]
        report["block_scans"] = list(block_scans.values())
        report["cross_references"] = {
            "shared_ocn": {k: v for k, v in ocn_to_numbers.items() if len(v) > 1},
            "shared_lata": {k: v for k, v in lata_to_numbers.items() if len(v) > 1},
            "carrier_type_distribution": carrier_types,
            "block_reputation_density": block_density,
        }
        report["targets"] = targets
        report["mode"] = "network"
        report["disclosures"] = [d.model_dump(mode="json") for d in disclosures]

        return report
