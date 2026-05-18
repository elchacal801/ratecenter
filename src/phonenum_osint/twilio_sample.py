"""Post-scan Twilio sampling — verify a stratified sample of hits per block."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

from phonenum_osint.http_client import create_client
from phonenum_osint.sources import twilio_lookup

logger = logging.getLogger(__name__)


async def twilio_sample_from_scan(
    scan_path: Path,
    output_path: Path,
    per_block: int = 25,
) -> dict:
    """Read a deep scan JSON, sample N hits per block, Twilio-verify them.

    Args:
        scan_path: path to deep_scan_results.json
        output_path: path to write sampled verification results
        per_block: number of hits to verify per block
    """
    with open(scan_path) as f:
        scan = json.load(f)

    all_hits = scan.get("all_negative_hits", [])
    # Group hits by block
    by_block: dict[str, list[dict]] = {}
    for h in all_hits:
        block_key = f"{h['npa']}-{h['nxx']}-{h['xxxx'][0]}"
        by_block.setdefault(block_key, []).append(h)

    # Stratified sample: N per block, evenly spaced
    sample: list[dict] = []
    sample_plan: list[dict] = []
    for block_key in sorted(by_block.keys()):
        block_hits = by_block[block_key]
        n = min(per_block, len(block_hits))
        # Evenly spaced selection for representative coverage
        if n >= len(block_hits):
            selected = block_hits
        else:
            step = len(block_hits) / n
            selected = [block_hits[int(i * step)] for i in range(n)]
        sample.extend(selected)
        sample_plan.append({
            "block": block_key,
            "total_hits": len(block_hits),
            "sampled": len(selected),
        })

    total_lookups = len(sample)
    est_cost = total_lookups * 0.04
    logger.info(f"Twilio sample plan: {total_lookups} lookups across {len(by_block)} blocks")
    logger.info(f"Estimated cost: ${est_cost:.2f}")

    # Run Twilio lookups
    sem = asyncio.Semaphore(5)

    async def verify_one(hit: dict) -> None:
        async with sem:
            result = await twilio_lookup.lookup(client, hit["e164"])
            if result.get("_failed") or result.get("_skipped"):
                hit["twilio_status"] = "failed"
                return
            hit["current_carrier"] = result.get("current_carrier")
            hit["line_type"] = result.get("line_type")
            hit["cnam"] = result.get("cnam")
            hit["twilio_status"] = "ok"

    async with create_client() as client:
        batch_size = 10
        for i in range(0, len(sample), batch_size):
            batch = sample[i : i + batch_size]
            await asyncio.gather(*[verify_one(h) for h in batch])
            logger.info(f"Twilio progress: {min(i + batch_size, len(sample))}/{len(sample)}")

    # Analyze results
    verified = [h for h in sample if h.get("twilio_status") == "ok"]
    anonyome = [h for h in verified if "anonyome" in (h.get("current_carrier") or "").lower()]
    non_fixed_voip = [h for h in verified if h.get("line_type") == "nonFixedVoip"]
    other_voip = [h for h in non_fixed_voip if h not in anonyome]

    # Per-block breakdown
    block_results: list[dict] = []
    for block_key in sorted(by_block.keys()):
        block_sample = [h for h in sample if f"{h['npa']}-{h['nxx']}-{h['xxxx'][0]}" == block_key]
        block_verified = [h for h in block_sample if h.get("twilio_status") == "ok"]
        block_anonyome = [h for h in block_verified if "anonyome" in (h.get("current_carrier") or "").lower()]
        block_voip = [h for h in block_verified if h.get("line_type") == "nonFixedVoip"]

        # Unique carriers in this block's sample
        carriers = {}
        for h in block_verified:
            c = h.get("current_carrier", "unknown")
            carriers[c] = carriers.get(c, 0) + 1

        block_results.append({
            "block": block_key,
            "sampled": len(block_sample),
            "verified": len(block_verified),
            "anonyome_count": len(block_anonyome),
            "anonyome_pct": round(len(block_anonyome) / len(block_verified) * 100, 1) if block_verified else 0,
            "voip_count": len(block_voip),
            "carrier_distribution": carriers,
        })

    report = {
        "sample_ts": datetime.now(UTC).isoformat(),
        "scan_source": str(scan_path),
        "sample_plan": sample_plan,
        "total_lookups": total_lookups,
        "estimated_cost_usd": est_cost,
        "results": {
            "total_verified": len(verified),
            "anonyome_count": len(anonyome),
            "anonyome_pct": round(len(anonyome) / len(verified) * 100, 1) if verified else 0,
            "non_fixed_voip_count": len(non_fixed_voip),
            "other_voip_count": len(other_voip),
            "unique_carriers": list(set(h.get("current_carrier", "unknown") for h in verified)),
        },
        "per_block": block_results,
        "sampled_hits": sample,
    }

    with open(output_path, "w") as f:
        json.dump(report, f, indent=2, default=str)

    return report
