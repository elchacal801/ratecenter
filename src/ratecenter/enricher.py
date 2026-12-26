"""Core enrichment pipeline — orchestrates sources for each phone number."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path

import httpx
import phonenumbers

from ratecenter.cache import ResponseCache
from ratecenter.config import get_config
from ratecenter.http_client import create_client
from ratecenter.models import Disclosure, PhoneEnrichment
from ratecenter.sources import (
    freecnam,
    ftc_dnc,
    ipqs,
    localcallingguide,
    numverify,
    phonenumbers_info,
    robokiller,
    telcodata,
    telnyx,
    twilio_lookup,
    web_search,
)
from ratecenter.warehouse import Warehouse

logger = logging.getLogger(__name__)

# All available sources in pipeline order
ALL_SOURCES = [
    "phonenumbers", "localcallingguide", "telcodata", "ftc_dnc",
    "numverify", "ipqs", "freecnam", "telnyx", "twilio", "robokiller", "web_search",
]

# Sources that transmit the subject's own number to a third party. Running one
# discloses a case-associated identifier, so they are opt-in: the default
# posture is offline and every one of these is off unless the caller asks.
DISCLOSING_SOURCES = frozenset({
    "numverify", "ipqs", "freecnam", "telnyx", "twilio",
    "robokiller", "web_search",
})

# Network sources that transmit only NPA-NXX. A prefix is not the subject's
# number -- it is shared with up to ten thousand other subscribers -- so these
# stay on by default, and a synced warehouse answers them without any call at
# all. They are still recorded in the disclosure log when they do go out.
PREFIX_ONLY_SOURCES = frozenset({"localcallingguide", "telcodata"})

# What runs when nothing is opted in.
DEFAULT_SOURCES = frozenset(ALL_SOURCES) - DISCLOSING_SOURCES


def parse_phone(raw: str, *, strict: bool = True) -> tuple[str, str, str, str] | None:
    """Parse a phone number string. Returns (e164, npa, nxx, xxxx) or None.

    `strict` requires a *valid* assigned number, which is right for enrichment.
    Block scanning deliberately probes unassigned ranges, so it passes
    strict=False and accepts anything structurally possible.

    Only +1 numbers. Several countries write theirs with ten digits, and those
    would otherwise be split as if they were ours: a Mexico City number came
    back as a New Jersey one, with a New Jersey carrier.
    """
    raw = raw.strip()
    if not raw:
        return None

    try:
        parsed = phonenumbers.parse(raw, "US")
        if parsed.country_code != 1:
            return None
        acceptable = (
            phonenumbers.is_valid_number(parsed)
            if strict
            else phonenumbers.is_possible_number(parsed)
        )
        if not acceptable:
            return None
        e164 = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
        national = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.NATIONAL)
        digits = "".join(c for c in national if c.isdigit())
        if len(digits) != 10:
            return None
        return e164, digits[:3], digits[3:6], digits[6:]
    except phonenumbers.NumberParseException:
        return None


async def enrich_number(
    client: httpx.AsyncClient,
    cache: ResponseCache,
    e164: str,
    npa: str,
    nxx: str,
    xxxx: str,
    lcg_data: dict | None,
    telco_data: list[dict] | None,
    *,
    enable_twilio: bool = True,
    enable_scrape: bool = True,
    enable_paid: bool = True,
    enabled_sources: set[str] | None = None,
    warehouse: Warehouse | None = None,
) -> PhoneEnrichment:
    """Enrich a single phone number using all enabled sources."""
    block = xxxx[0]
    sources_consulted: list[str] = []
    sources_failed: list[str] = []
    sources_skipped: dict[str, str] = {}
    lookup_costs: dict[str, float] = {}
    provenance: dict[str, str] = {}
    disclosures: list[Disclosure] = []

    def disclose(party: str, identifier: str, kind: str, purpose: str,
                 cost: float | None = None) -> Disclosure:
        """Record an identifier leaving the box. Warehouse joins never call this.

        Recorded before the request goes out, because a call that throws still
        transmitted the number. The cost at that point is what the dip would
        cost if it worked; `settle_cost` corrects it once the outcome is known,
        so a case file totals what was actually billed rather than what was
        attempted.
        """
        record = Disclosure(
            party=party,
            identifier=identifier,
            identifier_type=kind,
            at=datetime.now(UTC),
            purpose=purpose,
            cost_usd=cost,
        )
        disclosures.append(record)
        return record

    def settle_cost(record: Disclosure | None, charged: float) -> None:
        """What the third party actually billed for a disclosure already made."""
        if record is not None:
            record.cost_usd = charged

    # If specific sources requested, use that set; otherwise use all
    active = enabled_sources if enabled_sources else set(ALL_SOURCES)

    result_kwargs: dict = {
        "e164": e164,
        "npa": npa,
        "nxx": nxx,
        "block": block,
        "fetched_at": datetime.now(UTC),
    }

    # --- 1. phonenumbers (local, instant) ---
    if "phonenumbers" in active:
        sources_consulted.append("phonenumbers")
        pn_data = phonenumbers_info.enrich(e164)
        if pn_data.get("_failed"):
            sources_failed.append("phonenumbers")
        else:
            for key in ("pn_carrier", "pn_geo_description", "pn_timezones", "pn_number_type"):
                if key in pn_data:
                    result_kwargs[key] = pn_data[key]

    # --- 1b. The area code itself (local; nothing transmitted) ---
    if warehouse is not None:
        try:
            area = warehouse.lookup_npa(npa)
        except Exception:
            area = None
            logger.exception("Area code lookup failed for %s", npa)
        if area is not None:
            result_kwargs["npa_country"] = area.get("country")
            result_kwargs["npa_location"] = area.get("location")
            result_kwargs["npa_service"] = area.get("service")
            result_kwargs["npa_in_service"] = area.get("in_service")
            for field in ("npa_country", "npa_location", "npa_service", "npa_in_service"):
                if result_kwargs.get(field) is not None:
                    provenance[field] = "warehouse:npas"

    # --- 1c. Published list of disposable numbers (local; nothing transmitted) ---
    if warehouse is not None:
        try:
            listed = warehouse.disposable_listings([e164])
        except Exception:
            listed = None
            logger.exception("Disposable-number lookup failed for %s", e164)
        if listed is not None:
            result_kwargs["disposable_listed"] = e164 in listed
            seen = listed.get(e164)
            result_kwargs["disposable_last_seen"] = seen.isoformat() if seen else None
            provenance["disposable_listed"] = "warehouse:disposable_numbers"

    # --- 2. LocalCallingGuide (prefix-level, pre-fetched) ---
    if "localcallingguide" in active and lcg_data is not None:
        sources_consulted.append("localcallingguide")
        if lcg_data.get("_failed"):
            sources_failed.append("localcallingguide")
        else:
            origin = lcg_data.get("_provenance", "network:localcallingguide")
            if lcg_data.get("_source_path") == "network":
                disclose("localcallingguide", f"{npa}-{nxx}", "npa_nxx",
                         "rate centre and prefix carrier lookup")
            result_kwargs["rate_center"] = lcg_data.get("rate_center")
            result_kwargs["rate_center_state"] = lcg_data.get("rate_center_state")
            result_kwargs["rate_center_coords"] = lcg_data.get("rate_center_coords")
            result_kwargs["lata"] = lcg_data.get("lata")
            # The other two fields this source exists to supply. They were
            # collected and then dropped here, which reads downstream exactly
            # like a source that never returned them.
            result_kwargs["switch_clli"] = lcg_data.get("switch_clli")
            result_kwargs["ilec_ocn"] = lcg_data.get("ilec_ocn")
            for field in ("rate_center", "rate_center_state", "lata",
                          "switch_clli", "ilec_ocn"):
                if result_kwargs.get(field) is not None:
                    provenance[field] = origin
            lcg_blocks = lcg_data.get("blocks", [])
            for b in lcg_blocks:
                if b.get("block_id") == block:
                    result_kwargs.setdefault("block_ocn", b.get("ocn"))
                    result_kwargs.setdefault("block_carrier", b.get("company"))
                    break
            else:
                result_kwargs.setdefault("block_ocn", lcg_data.get("ocn"))
                result_kwargs.setdefault("block_carrier", lcg_data.get("company"))
            # The holder came from the same prefix record as the rate centre,
            # so it carries the same origin. Left unrecorded, a Canadian
            # number's carrier had no provenance at all -- there is no block
            # table behind it to supply one later.
            for field in ("block_ocn", "block_carrier"):
                if result_kwargs.get(field) is not None:
                    provenance.setdefault(field, origin)

    # --- 3. Telcodata (prefix-level, pre-fetched) ---
    if "telcodata" in active and telco_data is not None:
        sources_consulted.append("telcodata")
        if any(d.get("_failed") or d.get("_blocked") for d in telco_data):
            sources_failed.append("telcodata")
        else:
            for td in telco_data:
                if td.get("block_id") == block or td.get("block_id") == xxxx[0]:
                    result_kwargs["block_ocn"] = td.get("ocn") or result_kwargs.get("block_ocn")
                    result_kwargs["block_carrier"] = td.get("company") or result_kwargs.get(
                        "block_carrier"
                    )
                    result_kwargs["block_type"] = td.get("block_type")
                    result_kwargs["block_assign_date"] = td.get("assign_date")
                    result_kwargs["block_frn"] = td.get("frn")
                    result_kwargs["block_rmd_id"] = td.get("rmd_id")
                    origin = td.get("_provenance", "network:telcodata")
                    if td.get("_source_path") == "network":
                        disclose("telcodata", f"{npa}-{nxx}", "npa_nxx",
                                 "thousands-block detail lookup")
                    for field in ("block_ocn", "block_carrier", "block_assign_date"):
                        if result_kwargs.get(field) is not None:
                            provenance[field] = origin
                    break
            else:
                if telco_data:
                    td = telco_data[0]
                    result_kwargs.setdefault("block_ocn", td.get("ocn"))
                    result_kwargs.setdefault("block_carrier", td.get("company"))
                    result_kwargs.setdefault("block_type", td.get("block_type"))

    # --- 4. FTC DNC (per-number, from the local corpus; nothing transmitted) ---
    if "ftc_dnc" in active:
        try:
            ftc = ftc_dnc.lookup_local(warehouse, npa, nxx, xxxx)
            if ftc.get("_skipped"):
                sources_skipped["ftc_dnc"] = ftc["_reason"]
            else:
                sources_consulted.append("ftc_dnc")
                for key in (
                    "ftc_complaint_count", "ftc_first_complaint", "ftc_last_complaint",
                    "ftc_subjects", "ftc_window_start", "ftc_window_end",
                ):
                    if key in ftc:
                        result_kwargs[key] = ftc[key]
                provenance["ftc_complaint_count"] = ftc["_provenance"]
        except Exception:
            sources_failed.append("ftc_dnc")
            logger.exception("FTC DNC failed for %s", e164)

    # --- 5. NumVerify (per-number, cached, low quota) ---
    if "numverify" in active and numverify.is_available():
        sources_consulted.append("numverify")
        try:
            disclose("numverify", e164, "e164", "number validation")
            nv = await numverify.lookup(client, cache, e164)
            if nv.get("_failed"):
                sources_failed.append("numverify")
            elif not nv.get("_skipped"):
                for key in ("numverify_valid", "numverify_carrier", "numverify_line_type", "numverify_location"):
                    if key in nv:
                        result_kwargs[key] = nv[key]
        except Exception:
            sources_failed.append("numverify")
            logger.exception("NumVerify failed for %s", e164)

    # --- 6. IPQS (per-number, cached) ---
    if "ipqs" in active and ipqs.is_available():
        sources_consulted.append("ipqs")
        try:
            disclose("ipqs", e164, "e164", "fraud scoring")
            iq = await ipqs.lookup(client, cache, e164)
            if iq.get("_failed"):
                sources_failed.append("ipqs")
            elif not iq.get("_skipped"):
                for key in ("ipqs_fraud_score", "ipqs_active", "ipqs_voip", "ipqs_prepaid",
                            "ipqs_recent_abuse", "ipqs_leaked", "ipqs_risk_level"):
                    if key in iq:
                        result_kwargs[key] = iq[key]
        except Exception:
            sources_failed.append("ipqs")
            logger.exception("IPQS failed for %s", e164)

    # --- 6b. freecnam (free community CNAM, best-effort, before any paid dip) ---
    if "freecnam" in active and freecnam.is_available():
        sources_consulted.append("freecnam")
        try:
            disclose("freecnam", e164, "e164", "community CNAM dip")
            fc = await freecnam.lookup(client, cache, e164)
            if fc.get("_skipped"):
                sources_skipped["freecnam"] = fc.get("_reason", "unavailable")
            elif fc.get("cnam"):
                result_kwargs["cnam"] = fc["cnam"]
                provenance["cnam"] = "network:freecnam"
        except Exception:
            # A volunteer service is never allowed to fail an enrichment.
            logger.info("freecnam best-effort lookup failed for %s", e164)
            sources_skipped["freecnam"] = "unavailable"

    # --- 6c. Telnyx LRN (cheapest paid tier, ~$0.0015) ---
    if "telnyx" in active and enable_paid and telnyx.is_available():
        sources_consulted.append("telnyx")
        telnyx_disclosure = None
        try:
            telnyx_disclosure = disclose(
                "telnyx", e164, "e164", "LRN dip",
                get_config().sources.telnyx.cost_per_lookup,
            )
            tx = await telnyx.lookup(client, e164)
            if tx.get("_failed"):
                sources_failed.append("telnyx")
                # A refused dip is not a billed one. The account may lack the
                # entitlement (Telnyx answers 403 with code 10038), the number
                # may be unsupported, or the request may have failed outright.
                settle_cost(telnyx_disclosure, 0.0)
            elif tx.get("_skipped"):
                sources_skipped["telnyx"] = tx.get("_reason", "skipped")
                settle_cost(telnyx_disclosure, 0.0)
            else:
                for key in ("lrn", "ported", "ported_date", "current_spid",
                            "current_spid_carrier"):
                    if tx.get(key) is not None:
                        result_kwargs[key] = tx[key]
                        provenance[key] = "network:telnyx"
                lookup_costs["telnyx"] = tx.get("cost_usd", 0.0)
                settle_cost(telnyx_disclosure, tx.get("cost_usd", 0.0))
        except Exception:
            sources_failed.append("telnyx")
            settle_cost(telnyx_disclosure, 0.0)
            logger.exception("Telnyx failed for %s", e164)

    # --- 7. Twilio (per-number, paid) ---
    if "twilio" in active and enable_twilio and twilio_lookup.is_available():
        sources_consulted.append("twilio")
        try:
            # A freecnam hit means the $0.01 caller_name package is already
            # satisfied; do not pay for it twice.
            skip = ["caller_name"] if result_kwargs.get("cnam") else []
            tw = await twilio_lookup.lookup(client, e164, skip_packages=skip)
            disclose("twilio", e164, "e164",
                     f"Lookup v2: {', '.join(tw.get('_packages_requested', []))}",
                     tw.get("_cost_usd"))
            if tw.get("_failed"):
                sources_failed.append("twilio")
            elif tw.get("_skipped"):
                sources_skipped["twilio"] = tw.get("_reason", "skipped")
            else:
                if tw.get("_partial_reason"):
                    sources_skipped["twilio.line_type_intelligence"] = tw["_partial_reason"]
                result_kwargs["current_carrier"] = tw.get("current_carrier")
                result_kwargs["line_type"] = tw.get("line_type")
                if tw.get("cnam"):
                    result_kwargs["cnam"] = tw["cnam"]
                result_kwargs["line_status"] = tw.get("line_status")
                result_kwargs["sim_swap_last_date"] = tw.get("sim_swap_last_date")
                result_kwargs["sim_swap_period"] = tw.get("sim_swap_period")
                result_kwargs["sim_swap_in_period"] = tw.get("sim_swap_in_period")
                result_kwargs["twilio_packages"] = tw.get("_packages_returned", [])
                result_kwargs["sms_pumping_risk_score"] = tw.get("sms_pumping_risk_score")
                result_kwargs["sms_pumping_carrier_risk"] = tw.get("sms_pumping_carrier_risk")
                result_kwargs["sms_pumping_number_blocked"] = tw.get(
                    "sms_pumping_number_blocked"
                )
                lookup_costs["twilio"] = tw.get("_cost_usd", 0.0)
                for field in ("current_carrier", "line_type", "cnam", "line_status"):
                    if result_kwargs.get(field) is not None:
                        provenance[field] = "network:twilio"
        except Exception:
            sources_failed.append("twilio")
            logger.exception("Twilio failed for %s", e164)

    # --- 8. RoboKiller (per-number, scrape) ---
    if "robokiller" in active and enable_scrape:
        sources_consulted.append("robokiller")
        try:
            disclose("robokiller", e164, "e164", "spam reputation scrape")
            rk = await robokiller.lookup(client, npa, nxx, xxxx)
            if rk.get("_failed") or rk.get("_blocked"):
                sources_failed.append("robokiller")
            else:
                result_kwargs["spam_reputation"] = rk.get("spam_reputation", "unknown")
                result_kwargs["spam_total_calls"] = rk.get("spam_total_calls")
                result_kwargs["spam_last_seen"] = rk.get("spam_last_seen")
                result_kwargs["spam_user_reports"] = rk.get("spam_user_reports")
        except Exception:
            sources_failed.append("robokiller")
            logger.exception("RoboKiller failed for %s", e164)

    # --- 9. Web search (per-number, scrape) ---
    if "web_search" in active and enable_scrape:
        sources_consulted.append("web_search")
        try:
            formatted = f"{npa}-{nxx}-{xxxx}"
            disclose("duckduckgo", e164, "e164", "business listing search")
            listings = await web_search.lookup(client, e164, formatted)
            result_kwargs["business_listings"] = listings
        except Exception:
            sources_failed.append("web_search")
            logger.exception("Web search failed for %s", e164)

    # --- 10. Entity resolution: OCN / FRN -> RMD -> Form 499 (local, free) ---
    if warehouse is not None:
        try:
            provider = warehouse.resolve_provider(
                ocn=result_kwargs.get("block_ocn"),
                frn=result_kwargs.get("block_frn"),
            )
        except Exception:
            logger.exception("Entity resolution failed for %s", e164)
            sources_failed.append("warehouse_entity")
            provider = None
        if provider is not None:
            sources_consulted.append("warehouse_entity")
            result_kwargs.update(provider)
            # A provider resolved from retained history is not in the current
            # export at all, so labelling it as an RMD join would misdescribe
            # where the value came from.
            origin = (
                "warehouse:rmd_history"
                if provider.get("provider_resolution") == "rmd_history"
                else "warehouse:rmd+form499"
            )
            for field, value in provider.items():
                if value is not None:
                    provenance[field] = origin

    result_kwargs["sources_consulted"] = sources_consulted
    result_kwargs["sources_failed"] = sources_failed
    result_kwargs["sources_skipped"] = sources_skipped
    result_kwargs["disclosures"] = disclosures
    result_kwargs["lookup_costs"] = lookup_costs
    result_kwargs["data_provenance"] = provenance

    return PhoneEnrichment(**result_kwargs)


async def enrich_batch(
    numbers: list[str],
    cache: ResponseCache,
    *,
    concurrency: int = 5,
    enable_twilio: bool = True,
    enable_scrape: bool = True,
    enable_paid: bool = True,
    enabled_sources: set[str] | None = None,
    on_result: callable | None = None,
    warehouse: Warehouse | None = None,
    use_warehouse: bool = True,
    prefix_network: bool = True,
) -> list[PhoneEnrichment]:
    """Enrich a batch of phone numbers with deduped NPA-NXX lookups.

    Prefix data is served from the local warehouse when it is present; the
    network sources are only consulted for prefixes the bulk data misses.
    `prefix_network=False` does not consult them even then.
    """

    parsed: list[tuple[str, str, str, str, str]] = []
    for raw in numbers:
        result = parse_phone(raw)
        if result is None:
            logger.warning("Not a valid +1 phone number, skipping: %s", raw.strip())
            continue
        e164, npa, nxx, xxxx = result
        parsed.append((raw, e164, npa, nxx, xxxx))

    if not parsed:
        return []

    unique_prefixes: set[tuple[str, str]] = {(npa, nxx) for _, _, npa, nxx, _ in parsed}
    sem = asyncio.Semaphore(concurrency)

    owns_warehouse = False
    if warehouse is None and use_warehouse:
        warehouse = _open_warehouse_if_available()
        owns_warehouse = warehouse is not None

    # One client factory, so timeout/UA/redirect config cannot drift.
    async with create_client() as client:

        lcg_results: dict[tuple[str, str], dict] = {}
        telco_results: dict[tuple[str, str], list[dict]] = {}

        async def fetch_prefix(npa: str, nxx: str) -> None:
            async with sem:
                lcg_results[(npa, nxx)] = await localcallingguide.lookup(
                    client, cache, npa, nxx, warehouse=warehouse,
                    allow_network=prefix_network,
                )
                local_hit = lcg_results[(npa, nxx)].get("_source_path") == "warehouse"
                if enable_scrape or local_hit:
                    telco_results[(npa, nxx)] = await telcodata.lookup(
                        client,
                        cache,
                        npa,
                        nxx,
                        warehouse=warehouse,
                        allow_network=enable_scrape and prefix_network,
                    )

        await asyncio.gather(*[fetch_prefix(npa, nxx) for npa, nxx in unique_prefixes])

        # Preallocated and filled by index: concurrent appends made the output
        # order vary run to run, and investigative artifacts must be reproducible.
        slots: list[PhoneEnrichment | None] = [None] * len(parsed)

        async def enrich_one(
            index: int, raw: str, e164: str, npa: str, nxx: str, xxxx: str
        ) -> None:
            async with sem:
                enrichment = await enrich_number(
                    client,
                    cache,
                    e164,
                    npa,
                    nxx,
                    xxxx,
                    lcg_results.get((npa, nxx)),
                    telco_results.get((npa, nxx)),
                    enable_twilio=enable_twilio,
                    enable_scrape=enable_scrape,
                    enable_paid=enable_paid,
                    enabled_sources=enabled_sources,
                    warehouse=warehouse,
                )
                slots[index] = enrichment
                if on_result:
                    on_result(enrichment)

        await asyncio.gather(
            *[
                enrich_one(index, raw, e164, npa, nxx, xxxx)
                for index, (raw, e164, npa, nxx, xxxx) in enumerate(parsed)
            ]
        )
        results = [record for record in slots if record is not None]

    if owns_warehouse and warehouse is not None:
        warehouse.close()

    return results


def _open_warehouse_if_available() -> Warehouse | None:
    """Open the configured warehouse read-only, or None if it has no data."""
    cfg = get_config()
    if not cfg.warehouse.prefer_local:
        return None
    path = Path(cfg.warehouse.db_path).expanduser()
    if not path.exists():
        logger.info("No warehouse at %s; using network sources (run 'sync')", path)
        return None
    try:
        wh = Warehouse(path, read_only=True)
        if not wh.has_data("blocks"):
            logger.warning("Warehouse at %s has no block data; run 'sync'", path)
            wh.close()
            return None
        return wh
    except Exception:
        logger.exception("Could not open warehouse at %s", path)
        return None
