# phonenum-osint Design Spec

**Date:** 2026-05-01
**Status:** Approved (user-provided spec)

## Summary

CLI tool that enriches US/CA phone numbers with carrier, rate-center, scam-reputation, and business-listing data from open sources. Input: newline-delimited file. Output: JSONL + optional CSV.

## Architecture

- **Async pipeline:** httpx + tenacity for retries, asyncio semaphore for concurrency (default 5)
- **Per-domain rate limiting:** 1 req/s default, 2s for RoboKiller
- **Caching:** diskcache keyed by URL, per-source TTL (30 days for LCG/Telcodata)
- **Graceful degradation:** each source fails independently, logged in `sources_failed`

## Data Sources (priority order)

1. LocalCallingGuide XML (free, no auth, NPA-NXX level)
2. Telcodata.us HTML scrape (free, NPA-NXX level, thousands-block detail)
3. Twilio Lookup v2 (optional, requires env vars, per-number)
4. RoboKiller HTML scrape (per-number, 2s delay, no caching)
5. Web search fallback (best-effort business listings)

## CLI Flags

- `--no-scrape` disables Telcodata + RoboKiller + web search
- `--no-twilio` disables Twilio lookup
- `--csv` enables CSV output
- `--cache-dir` configures cache location
- `--concurrency` sets semaphore limit

## Output

- JSONL written incrementally (crash-safe)
- CSV flattened at end if requested
- Rich summary table printed to stderr

See user's original spec for full Pydantic schema and test fixtures.
