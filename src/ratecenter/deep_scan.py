"""Deep block scanning — exhaustive scan of thousands blocks with Twilio verification."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import httpx

from ratecenter.http_client import create_client
from ratecenter.models import Disclosure
from ratecenter.sources import robokiller, twilio_lookup

logger = logging.getLogger(__name__)


async def scan_block_exhaustive(
    client: httpx.AsyncClient,
    npa: str,
    nxx: str,
    block_digit: str,
    sem: asyncio.Semaphore,
) -> list[dict]:
    """Scan every number in a thousands block (X000-X999) via RoboKiller."""
    hits: list[dict] = []

    async def check_one(suffix: str) -> None:
        async with sem:
            result = await robokiller.lookup(client, npa, nxx, suffix)
            if result.get("_failed") or result.get("_blocked"):
                return
            if result.get("spam_total_calls") or result.get("spam_reputation") == "negative":
                hits.append({
                    "e164": f"+1{npa}{nxx}{suffix}",
                    "formatted": f"{npa}-{nxx}-{suffix}",
                    "npa": npa,
                    "nxx": nxx,
                    "xxxx": suffix,
                    "spam_reputation": result.get("spam_reputation", "unknown"),
                    "spam_total_calls": result.get("spam_total_calls"),
                    "spam_user_reports": result.get("spam_user_reports"),
                })

    # Process in batches of 50 to avoid overwhelming the connection pool
    suffixes = [f"{block_digit}{i:03d}" for i in range(1000)]
    batch_size = 50
    for i in range(0, len(suffixes), batch_size):
        batch = suffixes[i : i + batch_size]
        await asyncio.gather(*[check_one(s) for s in batch])

    return sorted(hits, key=lambda h: h["xxxx"])


async def twilio_verify_hits(
    client: httpx.AsyncClient,
    hits: list[dict],
    sem: asyncio.Semaphore,
) -> list[dict]:
    """Run Twilio Lookup on each hit to get current carrier and line type."""
    if not twilio_lookup.is_available():
        logger.warning("Twilio credentials not set, skipping verification")
        return hits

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

    batch_size = 10
    for i in range(0, len(hits), batch_size):
        batch = hits[i : i + batch_size]
        await asyncio.gather(*[verify_one(h) for h in batch])

    return hits


async def run_deep_scan(
    targets: list[dict],
    output_path: Path,
    *,
    scan_neighbors: bool = True,
    twilio_verify: bool = True,
    concurrency: int = 5,
    on_progress: callable | None = None,
) -> dict:
    """Run exhaustive block scans + neighbor scans + Twilio verification.

    Args:
        targets: list of dicts with keys: e164, npa, nxx, xxxx
        output_path: path to write results JSON
        scan_neighbors: also scan adjacent thousands blocks
        twilio_verify: run Twilio on negative hits
        concurrency: semaphore limit
        on_progress: callback(message: str) for progress updates
    """
    sem = asyncio.Semaphore(concurrency)

    def progress(msg: str) -> None:
        logger.info(msg)
        if on_progress:
            on_progress(msg)

    async with create_client() as client:
        report = {
            "scan_ts": datetime.now(UTC).isoformat(),
            "targets": targets,
            "blocks_scanned": [],
            "all_negative_hits": [],
            "anonyome_hits": [],
            "other_carrier_hits": [],
            "summary": {},
            "disclosures": [],
        }

        def disclose(party: str, identifier: str, kind: str, purpose: str) -> None:
            entry = Disclosure(
                party=party, identifier=identifier, identifier_type=kind,
                at=datetime.now(UTC), purpose=purpose,
            )
            report["disclosures"].append(entry.model_dump(mode="json"))

        # Determine blocks to scan
        blocks_to_scan: list[tuple[str, str, str]] = []  # (npa, nxx, block_digit)
        for t in targets:
            block_digit = t["xxxx"][0]
            blocks_to_scan.append((t["npa"], t["nxx"], block_digit))

            if scan_neighbors:
                # Add adjacent blocks (block_digit - 1 and + 1)
                bd = int(block_digit)
                for adj in [bd - 1, bd + 1]:
                    if 0 <= adj <= 9:
                        blocks_to_scan.append((t["npa"], t["nxx"], str(adj)))

        # Deduplicate
        blocks_to_scan = list(set(blocks_to_scan))
        blocks_to_scan.sort()

        progress(f"Scanning {len(blocks_to_scan)} blocks ({len(blocks_to_scan) * 1000} numbers total)")

        # Scan each block
        all_hits: list[dict] = []
        for i, (npa, nxx, bd) in enumerate(blocks_to_scan):
            progress(f"[{i+1}/{len(blocks_to_scan)}] Scanning {npa}-{nxx}-{bd}XXX...")
            disclose("robokiller", f"{npa}-{nxx}-{bd}", "thousands_block",
                     "reputation of every number in the block")
            hits = await scan_block_exhaustive(client, npa, nxx, bd, sem)
            progress(f"  -> {len(hits)} negative numbers found")

            report["blocks_scanned"].append({
                "block": f"{npa}-{nxx}-{bd}",
                "numbers_scanned": 1000,
                "negative_hits": len(hits),
                "total_calls": sum(h.get("spam_total_calls") or 0 for h in hits),
            })
            all_hits.extend(hits)

            # Write after each block so interruptions don't lose data
            report["all_negative_hits"] = all_hits
            report["summary"] = {
                "blocks_scanned": i + 1,
                "numbers_scanned": (i + 1) * 1000,
                "total_negative_hits": len(all_hits),
            }
            with open(output_path, "w") as f:
                json.dump(report, f, indent=2, default=str)

        progress(f"Total negative hits across all blocks: {len(all_hits)}")

        # Twilio verification
        if twilio_verify and all_hits:
            progress(f"Running Twilio Lookup on {len(all_hits)} negative numbers...")
            if twilio_lookup.is_available():
                for hit in all_hits:
                    disclose("twilio", hit["e164"], "e164", "current carrier and line type")
            all_hits = await twilio_verify_hits(client, all_hits, sem)

            anonyome = [h for h in all_hits if "anonyome" in (h.get("current_carrier") or "").lower()]
            bandwidth_voip = [
                h for h in all_hits
                if h.get("line_type") == "nonFixedVoip"
                and "anonyome" not in (h.get("current_carrier") or "").lower()
            ]
            other = [h for h in all_hits if h not in anonyome and h not in bandwidth_voip]

            report["anonyome_hits"] = anonyome
            report["other_voip_hits"] = bandwidth_voip
            report["other_carrier_hits"] = other

            progress(f"Anonyome Labs numbers found: {len(anonyome)}")
            progress(f"Other nonFixedVoip numbers: {len(bandwidth_voip)}")
            progress(f"Other carrier numbers: {len(other)}")

        report["all_negative_hits"] = all_hits
        report["summary"] = {
            "blocks_scanned": len(blocks_to_scan),
            "numbers_scanned": len(blocks_to_scan) * 1000,
            "total_negative_hits": len(all_hits),
            "anonyome_count": len(report.get("anonyome_hits", [])),
            "other_voip_count": len(report.get("other_voip_hits", [])),
            "unique_carriers": list(set(
                h.get("current_carrier", "unknown") for h in all_hits if h.get("current_carrier")
            )),
        }

        # Write incrementally
        with open(output_path, "w") as f:
            json.dump(report, f, indent=2, default=str)

        return report
