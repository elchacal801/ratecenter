"""Selective verification of what the local joins already flagged.

The old flow sampled a fixed number per thousands block and rationed against a
`cost_per_lookup = 0.04` that was roughly 5x too pessimistic. Twilio Lookup v2
is priced per package — a line-type-only pass is $0.008, and Telnyx LRN is
$0.0015 — so the strategy is no longer "sample carefully" but "verify the whole
flagged set", with the cost shown before anything is spent.

Selection reads an investigation report (or an enrichment JSONL) and takes the
numbers whose scores land in the requested bands, rather than a stratified
sample of everything scanned.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from phonenum_osint.config import get_config
from phonenum_osint.http_client import create_client
from phonenum_osint.sources import telnyx, twilio_lookup

logger = logging.getLogger(__name__)

BANDS = ("high", "medium", "low")


class VerificationTarget(dict):
    """One number selected for verification, with why it was selected."""


def load_candidates(path: Path) -> list[dict[str, Any]]:
    """Read an investigate JSON report or an enrich JSONL file.

    Both carry per-number scores; the investigate report is the expected input
    because its scores come from local joins that cost nothing.
    """
    text = path.read_text().strip()
    if not text:
        return []

    # An investigate report is one JSON object; enrich output is one object per
    # line. Parsing the whole file first distinguishes them without guessing.
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    if isinstance(payload, list):
        return list(payload)
    if isinstance(payload, dict):
        if "providers" in payload:
            return list(payload.get("providers") or [])
        return [payload]
    return []


def _band_of(record: dict, key: str) -> str | None:
    score = record.get(key)
    if isinstance(score, dict):
        if not score.get("coverage", {}).get("signals_evaluated", 1):
            # Unmeasured is not "low" — never silently select or exclude it.
            return "unmeasured"
        return score.get("band")
    return None


def select_by_band(
    candidates: Iterable[dict],
    *,
    bands: Iterable[str] = ("high",),
    scores: Iterable[str] = ("fraud_score", "synthetic_identity_score"),
    include_unmeasured: bool = False,
) -> list[dict]:
    """Pick the numbers whose fraud or synthetic-identity score is in `bands`."""
    wanted = {b.lower() for b in bands}
    score_keys = list(scores)
    selected: list[dict] = []

    for record in candidates:
        reasons = []
        for key in score_keys:
            band = _band_of(record, key)
            if band is None:
                continue
            if band in wanted or (include_unmeasured and band == "unmeasured"):
                value = record.get(key, {})
                reasons.append(f"{key}={value.get('score', '?')} ({band})")
        if reasons:
            picked = dict(record)
            picked["selected_because"] = "; ".join(reasons)
            selected.append(picked)

    return selected


def project_cost(count: int, *, use_telnyx: bool, use_twilio: bool) -> dict:
    """What this verification run will cost, itemized, before spending it."""
    cfg = get_config().sources
    lines: list[dict] = []
    total = 0.0
    unpriced: list[str] = []

    if use_telnyx:
        per = cfg.telnyx.cost_per_lookup
        lines.append({"source": "telnyx", "per_lookup": per, "count": count,
                      "subtotal": round(per * count, 4)})
        total += per * count

    if use_twilio:
        per = cfg.twilio.cost_for()
        unpriced = cfg.twilio.unpriced()
        lines.append({"source": "twilio", "per_lookup": per, "count": count,
                      "subtotal": round(per * count, 4),
                      "packages": list(cfg.twilio.packages)})
        total += per * count

    return {
        "numbers": count,
        "items": lines,
        "total_usd": round(total, 2),
        "unpriced_packages": unpriced,
    }


def _number_of(record: dict) -> str | None:
    for key in ("e164", "number", "phone_number"):
        value = record.get(key)
        if value:
            return str(value)
    return None


async def verify_targets(
    targets: list[dict],
    *,
    use_telnyx: bool = True,
    use_twilio: bool = True,
    concurrency: int = 5,
    on_progress: Callable[[str], None] | None = None,
) -> list[dict]:
    """Run the paid dips over the selected numbers, cheapest tier first."""
    semaphore = asyncio.Semaphore(concurrency)
    done = 0

    async def verify_one(client, record: dict) -> dict:
        nonlocal done
        e164 = _number_of(record)
        result = dict(record)
        if not e164:
            result["verify_status"] = "skipped"
            result["verify_reason"] = "no phone number in record"
            return result

        async with semaphore:
            costs: dict[str, float] = {}
            statuses: list[str] = []

            if use_telnyx and telnyx.is_available():
                lrn = await telnyx.lookup(client, e164)
                if lrn.get("_failed"):
                    statuses.append("telnyx:failed")
                elif lrn.get("_skipped"):
                    statuses.append("telnyx:skipped")
                else:
                    for key in ("lrn", "ported", "ported_date", "current_spid",
                                "current_spid_carrier"):
                        result[key] = lrn.get(key)
                    costs["telnyx"] = lrn.get("cost_usd", 0.0)
                    statuses.append("telnyx:ok")

            if use_twilio and twilio_lookup.is_available():
                tw = await twilio_lookup.lookup(client, e164)
                if tw.get("_failed"):
                    statuses.append("twilio:failed")
                elif tw.get("_skipped"):
                    statuses.append("twilio:skipped")
                    result["verify_reason"] = tw.get("_reason")
                else:
                    for key in ("current_carrier", "line_type", "cnam", "line_status",
                                "sim_swap_last_date", "sim_swap_in_period",
                                "sms_pumping_risk_score"):
                        if tw.get(key) is not None:
                            result[key] = tw[key]
                    costs["twilio"] = tw.get("_cost_usd", 0.0)
                    statuses.append("twilio:ok")
                    if tw.get("_partial_reason"):
                        result["verify_reason"] = tw["_partial_reason"]

            result["lookup_costs"] = costs
            result["verify_status"] = "ok" if any(s.endswith(":ok") for s in statuses) else "failed"
            result["verify_detail"] = ", ".join(statuses) or "no paid source configured"

        done += 1
        if on_progress:
            on_progress(f"Verified {done}/{len(targets)}")
        return result

    async with create_client() as client:
        return list(await asyncio.gather(*[verify_one(client, r) for r in targets]))


def summarize(results: list[dict], plan: dict, source_path: Path) -> dict:
    """Build the verification report, including what was actually spent."""
    verified = [r for r in results if r.get("verify_status") == "ok"]
    spent = round(
        sum(sum((r.get("lookup_costs") or {}).values()) for r in results), 4
    )

    carriers: dict[str, int] = {}
    line_types: dict[str, int] = {}
    ported = 0
    for record in verified:
        carrier = record.get("current_carrier") or record.get("current_spid_carrier")
        if carrier:
            carriers[carrier] = carriers.get(carrier, 0) + 1
        if record.get("line_type"):
            line_types[record["line_type"]] = line_types.get(record["line_type"], 0) + 1
        if record.get("ported") is True:
            ported += 1

    return {
        "verify_ts": datetime.now(UTC).isoformat(),
        "source": str(source_path),
        "projected_cost": plan,
        "actual_cost_usd": spent,
        "results": {
            "selected": len(results),
            "verified": len(verified),
            "failed": len(results) - len(verified),
            "ported_count": ported,
            "carrier_distribution": dict(
                sorted(carriers.items(), key=lambda kv: -kv[1])
            ),
            "line_type_distribution": line_types,
        },
        "verified_numbers": results,
    }
