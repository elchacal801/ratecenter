"""Analysis utilities for IOC correlation and block scanning."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import httpx

from phonenum_osint.cache import ResponseCache
from phonenum_osint.http_client import create_client
from phonenum_osint.sources import localcallingguide, robokiller, telcodata

logger = logging.getLogger(__name__)


async def scan_thousands_block(
    client: httpx.AsyncClient,
    npa: str,
    nxx: str,
    block_digit: str,
    sample_suffixes: list[str] | None = None,
) -> list[dict]:
    """Scan a sample of numbers in a thousands block via RoboKiller.

    Returns list of dicts with number + reputation data for numbers that
    have any signal (skips empty/unknown results).
    """
    if sample_suffixes is None:
        # Sample evenly across the block: X000, X100, X200, ..., X900 plus some randoms
        sample_suffixes = [
            f"{block_digit}{h:01d}{t:02d}"
            for h in range(10)
            for t in [0, 50]
        ]

    hits: list[dict] = []
    for suffix in sample_suffixes:
        result = await robokiller.lookup(client, npa, nxx, suffix)
        if result.get("_failed") or result.get("_blocked"):
            logger.warning("RoboKiller blocked/failed for %s-%s-%s", npa, nxx, suffix)
            break  # Stop scanning this block if we hit issues

        if result.get("spam_total_calls") or result.get("spam_reputation") == "negative":
            hits.append({
                "number": f"+1{npa}{nxx}{suffix}",
                "formatted": f"{npa}-{nxx}-{suffix}",
                "spam_reputation": result.get("spam_reputation", "unknown"),
                "spam_total_calls": result.get("spam_total_calls"),
                "spam_user_reports": result.get("spam_user_reports"),
            })

    return hits


async def map_npa_nxx_blocks(
    client: httpx.AsyncClient,
    cache: ResponseCache,
    npa: str,
    nxx: str,
) -> dict:
    """Get full carrier mapping for all thousands blocks in an NPA-NXX.

    Returns dict with prefix-level info and per-block carrier assignments.
    """
    lcg_data = await localcallingguide.lookup(client, cache, npa, nxx)
    telco_data = await telcodata.lookup(client, cache, npa, nxx)

    return {
        "npa_nxx": f"{npa}-{nxx}",
        "lcg": lcg_data,
        "telcodata": telco_data,
    }


async def run_block_investigation(
    targets: list[dict],
    cache: ResponseCache,
    output_path: Path,
    sample_size: int = 20,
) -> dict:
    """Run full block investigation for a list of target numbers.

    Args:
        targets: list of dicts with keys: e164, npa, nxx, xxxx
        cache: ResponseCache instance
        output_path: path to write investigation JSON
        sample_size: how many numbers to probe per block

    Returns:
        Investigation report dict
    """
    async with create_client() as client:
        report = {
            "investigation_ts": datetime.now(UTC).isoformat(),
            "targets": [],
            "block_scans": [],
            "carrier_maps": [],
            "cross_references": {},
        }

        # 1. Map all NPA-NXX carrier landscapes
        unique_prefixes = {(t["npa"], t["nxx"]) for t in targets}
        carrier_maps = {}
        for npa, nxx in unique_prefixes:
            logger.info("Mapping carrier blocks for %s-%s...", npa, nxx)
            carrier_maps[(npa, nxx)] = await map_npa_nxx_blocks(client, cache, npa, nxx)

        # 2. Scan thousands blocks around each target
        block_scans = {}
        for t in targets:
            npa, nxx, xxxx = t["npa"], t["nxx"], t["xxxx"]
            block_digit = xxxx[0]
            block_key = f"{npa}-{nxx}-{block_digit}"

            if block_key in block_scans:
                continue  # Already scanned this block

            logger.info("Scanning block %sXXX for reputation signals...", block_key)
            hits = await scan_thousands_block(client, npa, nxx, block_digit)
            block_scans[block_key] = {
                "block": block_key,
                "hits": hits,
                "hit_count": len(hits),
                "total_calls_in_block": sum(
                    h.get("spam_total_calls") or 0 for h in hits
                ),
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

        # Write report
        with open(output_path, "w") as f:
            json.dump(report, f, indent=2, default=str)

        return report
