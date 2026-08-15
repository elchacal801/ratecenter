# phonenum-osint

Enrich US/CA phone numbers with carrier, rate-center, fraud scoring, spam reputation, and business-listing data from 9 open sources. Built for OSINT investigators and fraud analysts.

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

## Install

```bash
pip install phonenum-osint
```

Or from source:

```bash
git clone https://github.com/elchacal801/phonenum-osint.git
cd phonenum-osint
pip install -e ".[dev]"
```

## Quick Start

```bash
# Enrich a single number (free sources only, no API keys needed)
phonenum-osint enrich --number "218-552-5559"

# Enrich from a file
phonenum-osint enrich --input numbers.txt --output results.jsonl

# Check which sources are configured
phonenum-osint config
```

## Commands

### `enrich` — Core enrichment

Enrich one or more phone numbers with data from all available sources.

```bash
# Single number
phonenum-osint enrich -n "+12185525559"

# From file, JSON output
phonenum-osint enrich -i numbers.txt -f json -o results.json

# CSV output
phonenum-osint enrich -i numbers.txt -f csv -o results.csv

# Select specific sources only
phonenum-osint enrich -n "218-552-5559" --source phonenumbers,localcallingguide,robokiller

# Disable paid/scraped sources
phonenum-osint enrich -i numbers.txt --no-twilio --no-scrape
```

**Input formats** (one per line in file, or `--number` for single):
- `+12185525559` (E.164)
- `218-552-5559` (dashed)
- `(218) 552-5559` (parenthesized)
- `2185525559` (bare digits)

**Output formats**: `jsonl` (default, incremental/crash-safe), `json`, `csv`

### `sync` — Build the local warehouse

Download the authoritative NANPA and FCC bulk files into a local DuckDB warehouse. Once synced, carrier and block lookups are local joins: instant, reproducible, and they disclose nothing to a third party.

```bash
phonenum-osint sync                          # all four datasets
phonenum-osint sync --source fcc_rmd         # one dataset (repeatable, comma-tolerant)
phonenum-osint sync --force                  # ignore freshness, re-download
phonenum-osint sync --dry-run                # fetch, map columns, write nothing
```

| Dataset | Source | Rows | Join key |
|---|---|---|---|
| `nanpa_blocks` | NANPA thousands-block assignments | ~1.4M | NPA-NXX-X |
| `nanpa_cocodes` | NANPA CO code assignments | ~205k | NPA-NXX |
| `fcc_rmd` | FCC Robocall Mitigation Database | ~11k | FRN |
| `fcc_499` | FCC Form 499 filer database | ~21k | FRN (CORESID) |
| `fcc_complaints` | FCC consumer complaints — unwanted calls | ~1.8M | number |

Datasets are skipped when the last successful sync is under 30 days old (`warehouse.max_age_days`) or when the downloaded content hash is unchanged. Each attempt is recorded in a `sync_log` table; `phonenum-osint config` shows per-dataset freshness.

### `investigate` — IOC correlation

Correlate a set of target numbers over the local warehouse: shared thousands block, shared OCN, shared carrier, shared corporate parent, rate-center distribution, and provider entity resolution (OCN → RMD → Form 499).

```bash
phonenum-osint investigate -i target_numbers.txt -o report.json
```

Shared-block is the strongest signal in the set: a thousands block is 1,000 consecutive numbers assigned to one carrier at one rate center, so two unrelated subjects landing in the same block is unlikely and three is not chance.

With a warehouse present the command runs entirely offline. Without one it falls back to the original network path (LCG + Telcodata + RoboKiller sampling).

### Dual scoring — fraud vs synthetic identity

Fraud investigation and DPRK IT-worker detection want **opposite** signals from the same record, so `enrich` computes two independent scores. Neither is the inverse of the other, and they do not share a scale.

- **`fraud_score`** — evidence of abuse: complaint count and velocity, subject concentration, block-level complaint density, declared enforcement exposure, foreign provider, and the spoofing indicator (seen as a Caller ID number but never as a callback number).
- **`synthetic_identity_score`** — evidence of provisioning for deception: non-fixed VoIP line type, a rate centre inconsistent with the claimed residence, a recently assigned block, an OCN belonging to a known VoIP wholesaler, and absence signals (no CNAM, no business listing, no complaint history).

```bash
phonenum-osint enrich -i targets.txt --claimed-location "Denver, CO"
phonenum-osint enrich -n 225-224-0001 --claimed-location "39.7392,-104.9903"
```

`--claimed-location` accepts `lat,lon`, a ZIP, or a place name. Coordinates enable the great-circle distance check; a place name with a state still enables the state-level mismatch check offline. ZIP and place-name lookups need a local gazetteer (`scoring.gazetteer_path`) — the US Census national places gazetteer works. Nothing is geocoded over the network.

Each score returns its contributions **and** its `missing_inputs`:

```json
{
  "score": 64, "band": "medium",
  "contributions": [
    {"signal": "voip_wholesaler", "weight": 2.0, "value": "Bandwidth.com",
     "note": "OCN belongs to Bandwidth.com (Google Voice; voip.ms)"}
  ],
  "missing_inputs": ["non_fixed_voip: line type unknown (needs Twilio Line Type Intelligence or IPQS)"],
  "coverage": {"signals_evaluated": 4, "signals_total": 10}
}
```

A low score because a signal was clean is a different finding from a low score because the signal was never collected. When nothing could be evaluated at all, the summary shows `n/a` rather than a confident zero.

**The default weights are starting points, not validated thresholds.** Nothing here has been calibrated against a labelled corpus. Tune them in `config.toml` before treating a band as a conclusion.

### `deep-scan` — Exhaustive block scanning

Scan every number in target thousands blocks (1000 per block) + neighbors via RoboKiller, then optionally Twilio-verify all hits.

```bash
phonenum-osint deep-scan -i targets.txt -o scan.json
phonenum-osint deep-scan -i targets.txt --no-neighbors --no-twilio
```

### `verify-sample` — Cost-controlled Twilio verification

Stratified sampling from a deep-scan to verify carrier data without burning through Twilio credits.

```bash
phonenum-osint verify-sample --scan scan.json --per-block 25
```

### `config` — Show configuration

Display current config, cache status, and API key availability.

```bash
phonenum-osint config
phonenum-osint config -v  # verbose — show rate limits
```

## Data Sources

The tool queries up to 9 sources in priority order. All are optional — the tool works with zero API keys using free/open sources.

| # | Source | Data Returned | Auth Required | Free Tier | Cache |
|---|--------|--------------|---------------|-----------|-------|
| 1 | **phonenumbers** (local) | Carrier, geo, timezone, number type | None | Unlimited | N/A |
| 2 | **LocalCallingGuide** | Rate center, LATA, coordinates, OCN, blocks | None | Unlimited | 30 days |
| 3 | **Telcodata.us** | Block-level carrier, type (CLEC/WIRELESS/etc), FRN | None (scrape) | Unlimited | 30 days |
| 4 | **FTC DNC** | Complaint count, date range, subject categories | Data.gov API key | Unlimited | 7 days |
| 5 | **NumVerify** | Carrier validation, line type, location | API key | 100/month | 30 days |
| 6 | **IPQS** | Fraud score, VoIP, prepaid, active, leaked, abuse | API key | 5,000/month | 1 day |
| 7 | **Twilio Lookup v2** | Current carrier, line type, CNAM, line status, SIM swap | SID + token | Basic free, ~$0.018/lookup + gated packages | None |
| 8 | **RoboKiller** | Spam reputation, call count, user reports | None (scrape) | Rate-limited | None |
| 9 | **DuckDuckGo** | Business listings, addresses | None | Rate-limited | None |

Sources 2 and 3 are served from the local warehouse when `sync` has been run; the network is only consulted for prefixes the bulk files do not yet cover. Two fields exist only upstream — `lata` and `rate_center_coords` come from LocalCallingGuide, and `frn` from Telcodata — so a warehouse-served prefix reports them as `None`. Every enrichment records a `data_provenance` map showing whether each value came from a local join or a live fetch.

## Configuration

### Config file + environment variables

Create `~/.phonenum-osint/config.toml` for defaults:

```toml
[scoring]
# Every weight is tunable without a code change. These are STARTING POINTS.
recent_assignment_months = 12   # a block assigned within N months counts as recent
geo_distance_miles = 100.0      # rate centre further than this is inconsistent
fraud_band_medium = 35
fraud_band_high = 65
# gazetteer_path = "~/data/2025_Gaz_place_national.txt"

[scoring.fraud_weights]
complaint_count = 2.0
complaint_velocity = 2.0
subject_concentration = 1.0
block_complaint_density = 2.5
provider_enforcement = 3.0
provider_foreign = 1.5
spoofing_indicator = 2.5

[scoring.synthetic_weights]
non_fixed_voip = 3.0
geographic_inconsistency = 2.5
state_mismatch = 1.5
recent_assignment = 2.0
voip_wholesaler = 2.0
no_cnam = 1.0
no_business_listing = 1.0
no_complaint_history = 0.5
line_inactive = 1.0
reachable_but_inactive = 1.0

[sources.twilio]
# Lookup v2 is priced per package, so this list is the cost lever.
# line_status and sim_swap are entitlement-gated: if the account is not
# approved, they are dropped and the lookup is retried with the rest.
packages = ["line_type_intelligence", "caller_name", "line_status", "sim_swap"]

[cache]
ttl_days = 30

[rate_limits]
default_interval = 1.0
robokiller_interval = 2.0

[sources.twilio]
cost_per_lookup = 0.04
```

API keys are set via environment variables (override config file):

```bash
export TWILIO_ACCOUNT_SID=ACxxxxx
export TWILIO_AUTH_TOKEN=xxxxx
export IPQS_API_KEY=xxxxx
export NUMVERIFY_API_KEY=xxxxx
export FTC_DATA_GOV_API_KEY=xxxxx
```

Or use a `.env` file — see [.env.example](.env.example) for the template.

## Rate Limiting

- Default: 1 request/second per domain
- RoboKiller: 2 seconds between requests (configurable)
- Concurrency semaphore (default 5) limits total parallel requests
- robots.txt is checked on first request to each scraped domain
- All rate limits are configurable via `config.toml`

## Known Limitations

- **Telcodata.us** may block automated requests or change HTML structure. Degrades gracefully.
- **RoboKiller** may serve CAPTCHAs or rate-limit aggressively. Failures are logged, not fatal.
- **NumVerify** free tier is HTTP only (not HTTPS).
- **Web search** results vary; business listing extraction uses heuristics.

## Development

```bash
pip install -e ".[dev]"

# Run tests (mocked HTTP, no network)
pytest tests/ -v

# Lint
ruff check src/ tests/

# Run against real sources
phonenum-osint enrich -n "218-552-5559" -v
```

## License

MIT — see [LICENSE](LICENSE).
