# ratecenter

**Offline telecom intelligence for US and Canadian phone numbers.** Who a number was assigned to, the company behind that carrier, and what the regulator has said about it — answered from a local warehouse of public numbering and FCC data, without sending the number anywhere.

[![CI](https://github.com/elchacal801/ratecenter/actions/workflows/ci.yml/badge.svg)](https://github.com/elchacal801/ratecenter/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/ratecenter.svg)](https://pypi.org/project/ratecenter/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

```bash
pip install ratecenter
ratecenter sync --prebuilt              # a finished warehouse, checksum-verified
ratecenter enrich -n "202-456-1414"     # answered locally; nothing is transmitted
```

Built for OSINT investigators and fraud analysts. By default nothing is sent anywhere: four of its ten sources run, all answered from your own disk. The other six transmit the number and are opt-in, one flag at a time, with every disclosure logged per number.

## Why a local warehouse

Almost every phone lookup tool works the same way: it forwards the number to somebody's API and prints what comes back. That costs money per number, tells a third party who you are investigating, and returns an answer you cannot reproduce next month.

The authoritative data underneath those APIs is mostly public. The numbering administrators publish who holds every block of numbers; the FCC publishes who those carriers are, what they have certified about their robocall controls, who it has ordered removed, and the complaints it has received. Held locally and joined, that data answers questions no per-number API is built to answer:

- **It discloses nothing.** A lookup is a SQL join on your machine. For work where the subject must not learn they are being looked at, and where a vendor's query log is itself a liability, that is the difference between usable and not.
- **It works on a list, not a number.** Eight of forty numbers sitting in blocks held by one carrier that appears in a 2025 FCC removal order is a finding. No single lookup can see it, and at API prices nobody runs the join.
- **It follows the carrier past its name.** Number → block holder → corporate filer → holding company → enforcement record. Two carriers with different names and one parent are one actor.
- **It is reproducible and dated.** Every dataset records when it was fetched and what the publisher dated it. A finding can be re-derived from the same warehouse, and a later one compared against it.
- **It costs nothing per number**, so screening an entire list is the default first step and paid lookups become verification of the handful the local joins flagged.

What it cannot see is anything that changed after assignment: a number ported to another carrier, its line type, whether it is live. Those need a paid lookup, and the tool treats them that way — opt-in, selective, and logged.

## How it works

Most authoritative US telecom data is a free bulk download. Pull it once into a local DuckDB warehouse and "what is this number" becomes a SQL join instead of a network call. Paid sources stop being a first pass and become selective verification of what the local joins already flagged.

```mermaid
flowchart LR
    subgraph PUB["Public bulk data - free, no key, no disclosure"]
        direction TB
        N1["NANPA blocks<br/>1.4M thousands-blocks"]
        N2["NANPA CO codes<br/>205K prefixes"]
        N3["CNAC CO codes<br/>46K Canadian prefixes"]
        F1["FCC RMD<br/>11.4K filings"]
        F2["FCC Form 499<br/>20.7K filers"]
        F3["FCC complaints<br/>1.8M rows"]
        F4["FCC enforcement<br/>orders + C and D letters"]
        L1["LocalCallingGuide<br/>231K prefixes<br/>LATA, coords, switch"]
    end
    PUB -->|"sync"| WH[("DuckDB warehouse<br/>~400 MB, on your machine")]
    WH -->|"local joins only"| REC["Enriched record<br/>rate centre - LATA - coordinates<br/>block carrier - corporate entity<br/>enforcement - complaint density"]
    REC --> SC["Two independent scores"]
    REC -.->|"flagged subset only"| PAID["Opt-in network tiers<br/>Telnyx LRN ~$0.0015<br/>Twilio LTI ~$0.008"]
    PAID -.->|"verified fields<br/>+ disclosure logged"| REC
```

Everything left of the dotted line runs offline. Crossing it transmits the subject's number, so it is gated behind `--allow-network` or naming the source explicitly, and every crossing is recorded per number in the output. With no database, or a damaged one, a command stops and says so; it never goes online instead.

### Working a list of numbers

```mermaid
flowchart TD
    A["numbers.txt<br/>the whole list"] --> B["enrich<br/>free, offline, discloses nothing"]
    B --> C["investigate / graph<br/>shared block, rate centre,<br/>carrier, LATA, corporate parent"]
    B --> D["per-number bands<br/>fraud + synthetic identity<br/>each with its own coverage"]
    C --> E["verify-sample<br/>select by band, project cost"]
    D --> E
    E --> F["paid dips on the flagged<br/>subset only"]
```

Run stage one over the entire list — it costs nothing and sends nothing. The set-level view is what a list buys you: eight numbers sitting in blocks held by one OCN that appears in a 2025 removal order is a finding no single lookup can see.


## Install

```bash
pip install ratecenter
```

Python 3.11 or newer. Or from source:

```bash
git clone https://github.com/elchacal801/ratecenter.git
cd ratecenter
pip install -e ".[dev]"
```

## Quick Start

Nothing below needs an API key, and nothing below sends a number, or any part of one, anywhere.

```bash
# 0. The short way: download the warehouse the project publishes weekly.
#    Verified against a published checksum. Skip to step 4 if you do this.
ratecenter sync --prebuilt

# 1. Or build it yourself from the publishers (a few minutes)
ratecenter sync

# 2. Add LATA, the switch, and true rate-centre coordinates.
#    ~16 minutes, deliberately slow, monthly at most.
ratecenter sync --source lcg_prefixes

# 3. Load the published enforcement orders and the cease-and-desist list
ratecenter sync --source fcc_enforcement

# 4. Confirm what is loaded and which sources are configured
ratecenter config

# 5. Score a number, or a list, entirely offline
ratecenter enrich --number "202-456-1414"      # the White House switchboard
ratecenter enrich -i candidates.txt --claimed-location "Denver, CO"

# 6. Correlate a set of targets against each other
ratecenter investigate -i targets.txt -o report.json
```

Steps 1 to 3 are the whole setup, and on a measured run they produce a ~400 MB warehouse: 1.4M thousands-blocks, 205k prefixes, 11.4k RMD filings, 20.7k Form 499 filers, 1.8M complaints, 231k LCG prefixes, 1,385 enforcement rows. Everything after them is a local join.

If the crawl in step 2 is not an option, the Census gazetteer is the fallback — it reaches 78.2% of prefixes where the crawl reaches 99.9% of the in-service ones, and the two can both be loaded:

```bash
curl -O https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2025_Gazetteer/2025_Gaz_place_national.zip
curl -O https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2025_Gazetteer/2025_Gaz_cousubs_national.zip
unzip -o '2025_Gaz_*.zip'
ratecenter import-coords 2025_Gaz_place_national.txt 2025_Gaz_cousubs_national.txt
```

### Adding paid sources

Paid sources are **selective verification of what the local joins already flagged**, never a first pass. Add them in this order — each one buys a signal the previous tier cannot see:

| Tier | Source | Cost | What it adds that nothing free can |
|---|---|---|---|
| 1 | `TELNYX_API_KEY` | ~$0.0015/number | The switch **actually serving** the number today, plus ported flag and current SPID. Porting away from the original block assignee is the one discrepancy the warehouse structurally cannot see. |
| 2 | `TWILIO_ACCOUNT_SID` + `TWILIO_AUTH_TOKEN` | ~$0.008/number | Line Type Intelligence. **`non_fixed_voip` is the highest-weighted synthetic-identity signal (3.0)** and no free source reports line type — this is the single biggest lift for DPRK detection. |
| 3 | (same Twilio key) | ~$0.01/number | Caller Name (CNAM), feeding the `no_cnam` signal. |
| 4 | `IPQS_API_KEY`, `NUMVERIFY_API_KEY` | free tiers | Fraud score, VoIP/prepaid flags, basic validation. Largely redundant with tiers 1–3 and the warehouse, so lowest priority. |

`FTC_DATA_GOV_API_KEY` is different in kind: it is not a per-number lookup. It lets `sync --source ftc_complaints` pull the FTC complaint corpus into the warehouse, after which complaint counts are local joins. See [the FTC corpus](#the-ftc-complaint-corpus).

```bash
export TELNYX_API_KEY=...
export TWILIO_ACCOUNT_SID=...  TWILIO_AUTH_TOKEN=...
export IPQS_API_KEY=...  NUMVERIFY_API_KEY=...
ratecenter config          # confirms which keys resolved, never prints them
```

Keys can also live in `~/.ratecenter/config.toml` (see [Configuration](#configuration)). Store that file readable only by you — it holds credentials in plain text.

**Entitlements are separate from keys, on both paid tiers.** A working key is not the same as an account allowed to use the feature:

- **Telnyx** answers a Number Lookup with `403` and error code `10038` — *"This feature is not permitted at this account level"* — when the account lacks the entitlement. That is authenticated-but-not-allowed; a bad key returns `401`. The lookup is recorded as failed, the enrichment continues, and the disclosure settles at **$0.00** because nothing was billed.
- **Twilio** requires entitlement for `line_status` and `sim_swap` separately, and an un-approved account has the **whole** request rejected rather than just that package — which is why a denied package is dropped and the lookup retried with the rest.

Once keys are set, nothing changes until you ask for it: `enrich` is still offline by default. Use `--allow-network`, or run `verify-sample`, which selects by score band and prints the projected spend before it dips anything.

## Commands

### `enrich` — Core enrichment

Enrich one or more phone numbers with carrier, rate-centre, reputation, and entity data.

**Offline by default.** A bare `enrich` answers from your database and sends nothing, whatever it finds there. A prefix the database does not hold is reported as not found. Three things change that:

| You add | What is sent | To |
|---|---|---|
| `--allow-prefix-lookups` | the first six digits, only for a prefix the database does not hold | LocalCallingGuide, Telcodata |
| `--source NAME` | whatever that source needs: the full number, or six digits for those two | the ones you name |
| `--allow-network` | both of the above | every online source; those that need credentials are skipped without them |

Six digits are shared with up to ten thousand other people, but they still say something about who you are looking at, so they are not sent unasked either. Toll-free prefixes are never sent: those numbers are assigned one by one, and no site can say who holds the prefix.

```bash
# Offline: local joins only, discloses nothing
ratecenter enrich -n "+12024561414"

# Opt in to every source that transmits the number
ratecenter enrich -i numbers.txt --allow-network

# Or opt in to specific ones — naming a source is itself the opt-in
ratecenter enrich -n "202-456-1414" --source phonenumbers,localcallingguide,twilio

# Score against a claimed residence (the geographic DPRK signal)
ratecenter enrich -i candidates.txt --claimed-location "Denver, CO"

# JSON or CSV instead of JSONL
ratecenter enrich -i numbers.txt -f json -o results.json
```

Every run prints what it will disclose before it starts, and the per-number `disclosures` array records which third party received which identifier and when.

**Only +1 numbers are looked up.** A number from another country is skipped with a warning.

**Input files** are a plain list, one number to a line, or a CSV with the numbers in a column headed `number` or `phone`. Files saved by Excel as "CSV", "CSV UTF-8" or "Unicode Text" all work; an `.xlsx` has to be saved as CSV first. Repeats are looked up once, extensions are ignored, and any line that is not a US or Canadian number is named on screen. `investigate`, `graph` and `deep-scan` read files the same way.

**Numbers** can be written as:
- `+12024561414` (E.164)
- `202-456-1414` (dashed)
- `(202) 456-1414` (parenthesized)
- `2024561414` (bare digits)

**Output formats**: `jsonl` (default, written as it goes, so an interrupted run keeps what it had), `json`, `csv`. An existing file is replaced.

Five thousand numbers take about a minute.

#### `--watchlist`: numbers you already know about

```bash
ratecenter enrich -i candidates.txt --watchlist known.csv
ratecenter investigate -i candidates.txt --watchlist known.csv
```

```csv
number,label,source,confidence,date,url,notes
+12255550100,front company,Case 2026-014,suspected,2026-03-02,,
```

Only `number` is required, and a plain list with one number per line works too. Set `watchlist = "~/cases/known.csv"` at the top of `config.toml` to use one every time.

- **It stays yours.** The file is read into memory, compared locally, and never written to the warehouse, so a warehouse can be shared without it. The matches do go into the output of the run.
- **It reports the number itself and its neighbours**: `watchlist_matches`, and `watchlist_nearby` for listed numbers in the same thousands block. `investigate` ranks both among the signals.
- **It is never scored.** A match is somebody's earlier conclusion, not evidence about the number. Numbers are reassigned, and some on any such list belong to the person whose identity was used. Write down the source and how sure it was; both are shown with every match.
- A row that cannot match, such as a number from outside +1, is reported by line. A file with nothing usable in it stops the run.

### `sync` — Build the local warehouse

Download the authoritative NANPA and FCC bulk files into a local DuckDB warehouse. Once synced, carrier and block lookups are local joins: instant, reproducible, and they disclose nothing to a third party.

```bash
ratecenter sync --prebuilt               # download the published warehouse instead of building one
ratecenter sync                          # the nine bulk files, eight of them from the numbering administrators and the FCC
ratecenter sync --source fcc_rmd         # one dataset (repeatable, comma-tolerant)
ratecenter sync --force                  # ignore freshness, re-download
ratecenter sync --dry-run                # fetch, map columns, write nothing
ratecenter sync --source fcc_rmd --from-file rmd.csv   # load a copy saved by hand
```

`--from-file` exists because a publisher can refuse an automated client: the RMD welcome page answers httpx and curl alike with 403 whatever User-Agent they send. The export itself is fetched from the endpoint that serves it, and `--from-file` is the fallback for the next host that does this. It takes exactly one `--source`, and the path it read is recorded in `sync_log` the way a download URL would be.

| Dataset | Source | Rows | Join key |
|---|---|---|---|
| `nanpa_blocks` | NANPA thousands-block assignments | ~1.4M | NPA-NXX-X |
| `nanpa_cocodes` | NANPA CO code assignments | ~205k | NPA-NXX |
| `cnac_cocodes` | CNAC CO code status — Canada | ~46k | NPA-NXX |
| `nanpa_npas` | NANPA area code database — the whole numbering plan | 800 | NPA |
| `nanpa_5xx` | NANPA non-geographic 5XX codes | ~30k | NPA-NXX |
| `ftc_complaints` | FTC Do Not Call complaints (opt-in, needs a free key) | ~4k/day | number |
| `fcc_rmd` | FCC Robocall Mitigation Database | ~11k | FRN |
| `fcc_499` | FCC Form 499 filer database | ~21k | FRN (CORESID) |
| `fcc_complaints` | FCC consumer complaints — unwanted calls | ~1.8M | number |
| `disposable_numbers` | US and Canadian numbers seen on sites that show incoming texts to anyone | ~37k | number |
| `lcg_prefixes` | LocalCallingGuide prefix data (opt-in crawl) | ~231k | NPA-NXX |
| `fcc_enforcement` | Published FCC orders + cease-and-desist list, and newly discovered orders (opt-in) | ~1.4k | RMD filing ID, FRN, name |

**Canada comes from its own administrator.** NANPA's bulk files stop at the border: Canadian codes are assigned by the Canadian Numbering Administrator, which publishes a nightly export. `cnac_cocodes` loads it — one request, about 46,400 codes of which some 28,800 have a holder — and a Canadian prefix then resolves locally to its holder, OCN, exchange area, and province, with `data_provenance` naming `warehouse:cnac_co_codes` as the table that answered. Three things differ from a US record, and the record does not paper over them:

- **There is no block-level holder.** Canada does not pool thousands-blocks beyond a trial, so the code holder is the holder of every number under the code and `investigate` reports no shared block for Canadian targets rather than inventing one.
- **The rate centre is CNAC's "exchange area"**, written in full (`Lac Du Bonnet`) rather than in LERG shorthand.
- **The FCC joins mostly do not apply.** A Canadian carrier appears in the Robocall Mitigation Database or Form 499 only if it also files in the US, so an unresolved `provider_entity` on a Canadian number is the expected result, not a gap in the sync.

#### `--prebuilt`: start from a finished warehouse

A first sync is a few minutes of downloads, and the optional crawl is sixteen more. The project's [Warehouse workflow](.github/workflows/warehouse.yml) does that weekly and publishes the result; `sync --prebuilt` downloads it.

- **It is verified.** A SHA-256 is published beside the file. A download that does not match, or a release with no checksum, installs nothing.
- **It never replaces your warehouse** unless you pass `--force`. Yours holds things a download cannot give back: your own history of RMD snapshots, your FTC complaint window, your record of which enforcement documents have been read.
- **It is a head start, not a dependency.** The checksum proves the file arrived intact, not what is in it. The contents are public bulk data, and every table is rebuilt from the publisher the next time you `sync` that dataset.

To publish your own — for a team, or an air-gapped network — run the workflow in a fork, or host the gzipped warehouse and its `.sha256` anywhere and set `warehouse.prebuilt_url`.

#### The whole numbering plan, not only US geographic numbers

Two small NANPA files cover what the CO code files leave out:

- **`nanpa_npas`** is the area code database for every member of the plan. It is what says `+1 876` — which dials like a domestic call — is Jamaica, that 800 is toll-free and 900 premium-rate, and that an area code is not in service at all. The record carries `npa_country`, `npa_location`, `npa_service`, and `npa_in_service`.
- **`nanpa_5xx`** is the non-geographic codes (500, 521–529, 532, 533, 538, 542–544, 566, 577, 588). They are assigned a prefix at a time and appear in neither the CO code nor the block file; they carry machine-to-machine and forwarding services. They resolve to their holder with no rate centre, because they have none.

#### Disposable numbers

Some sites publish phone numbers together with every text sent to them, so anybody can pass a text-message check without owning a phone. [iP.1 Networks](https://www.npmjs.com/package/@ip1sms/disposable-phone-numbers) collects those numbers and publishes the list with the day each was last seen. `sync` checks the download against the checksum published with it. The record carries `disposable_listed` and `disposable_last_seen`.

- **The day matters.** A number is dropped by a site and later issued to somebody else. `synthetic_identity_score` counts a number seen in the last 12 months (`scoring.disposable_recent_months`), which is about one in seven of them. An older sighting is on the record and not in the score.
- **Not being listed says nothing.** Most numbers rented for a verification never appear on a public site, so the score treats an absence as unmeasured rather than clean.
- **It is not a sign of abuse by itself**, so `fraud_score` leaves it out. These numbers receive texts; they rarely place calls.

#### The FTC complaint corpus

```bash
export FTC_DATA_GOV_API_KEY=...             # free: https://api.data.gov/signup/
ratecenter sync --source ftc_complaints     # the newest days first
ratecenter sync --source ftc_complaints     # each later run: what is new, then further back
```

The FTC's complaint API cannot be asked about a number. It filters by date, state, area code, and subject; a `phone_number` parameter is accepted and ignored. So complaints are pulled by date into the warehouse and counted there, which also means **no subject's number is ever sent to the FTC**. The key is sent in a header, never in a URL.

**Each complaint is counted once.** The API returns nearly every complaint twice, under two different ids. Counting what it returns doubles every figure, so records that agree on everything but the id are one complaint here. If your counts from another tool are exactly double these, that is why.

Three things follow from building the corpus a day at a time:

- **The count is a count within a window**, and the window is on the record as `ftc_window_start` / `ftc_window_end`.
- **A zero needs a long window to mean anything.** No complaints in nine days of data is not a clean history, and the synthetic-identity scorer scores on exactly that absence. Until the corpus spans `scoring.complaint_window_min_days` (90 by default), a zero is reported *unmeasured*. A complaint that exists is evidence whatever the window.
- **It grows with every sync.** A weekday is 8,000 to 16,000 records at 50 a request. A standard key is meant to allow 1,000 requests an hour; in December 2026 runs were cut off after 220 to 500. A run stops at the limit, or at `sources.ftc.max_requests` (900) if that comes first, and the next one carries on from there, part way through a day if need be. It reads forward from the last day held, then backward until it holds `sources.ftc.backfill_days` (100), which takes dozens of runs an hour apart. A day still being read is left out of the window and the counts until it is complete. The FTC keeps about a year.

About one complaint in twelve names no number, and a few name something that is not one. They are counted in the log and not stored.

`lcg_prefixes`, `fcc_enforcement`, and `ftc_complaints` are **not** in the default set and must be asked for by name (or with `--source all`). The crawl is hundreds of requests against a free community service; the enforcement loader reads published orders, where a layout it does not understand is a hard failure by design. Neither belongs in a routine refresh that happens by typing `sync`:

```bash
ratecenter sync --source lcg_prefixes
```

It is the only free source carrying **LATA** and **true rate-centre coordinates**, neither of which appears in any NANPA bulk file — so it closes both remaining gaps in the local data outright. It crawls by area code rather than by prefix, which is ~455 requests instead of ~205,000, and runs them one at a time with a delay, honouring robots.txt. LocalCallingGuide is a free service run for the community: **do not run this more often than monthly**, which is also more often than LERG data actually changes. The shipped GitHub Actions workflow schedules it monthly for exactly that reason.

Once synced, `lata`, `switch_clli`, and `ilec_ocn` are served from the warehouse, and its prefix-keyed coordinates outrank anything `import-coords` loaded — a gazetteer only ever offers the coordinates of a place whose *name* matches, where LCG gives the rate centre's own.

Datasets are skipped when the last successful sync is under 30 days old (`warehouse.max_age_days`) or when the downloaded content hash is unchanged. Each attempt is recorded in a `sync_log` table; `ratecenter config` shows per-dataset freshness.

### Where `provider_enforcement` gets its basis

Three independent routes reach the same signal, and the record always says which one answered.

```mermaid
flowchart TD
    O["Published removal order<br/>appendix of RMD filing IDs<br/>DA 25-694: 137 - DA 25-737: 1,190"] -->|"exact key: filing_id"| PE
    C["Cease-and-desist letters<br/>36 recipients, 2021-2024<br/>company name only"] -->|"normalized name"| PE
    S1["RMD export, month N"] --> D{"diff"}
    S2["RMD export, month N+1"] --> D
    D -->|"FRN present, then absent"| PE["provider_enforcement"]
    PE --> B["provider_enforcement_basis<br/>which route, which document,<br/>which date - the analyst concludes"]
```

A published order outranks a disappearance: it is dated, attributable, and reaches back before your first snapshot. A disappearance needs two exports before it can say anything at all, which is why the signal reports *uncollected* rather than clean until then.

### `rmd-changes` — Enforcement by disappearance

The FCC removes providers from the Robocall Mitigation Database by order, but publishes those orders as PDF appendices. The export itself has no government-action column — a removed provider simply stops appearing in it.

So every `sync` of `fcc_rmd` records which FRNs were present. Comparing the two most recent exports surfaces removals with nothing scraped:

```bash
ratecenter sync --source fcc_rmd     # each run records who was listed
ratecenter rmd-changes               # what moved since the previous export
ratecenter rmd-changes -o changes.json
```

This is what fills `provider_enforcement`, the highest-weighted fraud signal (3.0). Three properties make it usable in a case file:

- **One export proves nothing.** Until two have been observed the signal reports itself *uncollected*, never clean — `ratecenter config` shows the count. The value accrues from whenever you start; it says nothing about the past.
- **A removed provider still resolves.** It is gone from `rmd_filings`, so entity resolution falls back to retained identity and returns `provider_resolution: "rmd_history"` with the name intact.
- **The record states the observation, not a conclusion.** Removal follows an FCC order but can also be a re-filing, a merger, or an exit, so `provider_enforcement_basis` says exactly what was seen and leaves the inference to you.

Storage is negligible — one row per listed FRN per export, about 11k rows a month.

### `discover-enforcement` — Finding orders nobody told you about

The manifest lists documents somebody added by hand. New ones appear without notice, and the FCC pages that list them answer an automated client with 403 — there is no index this tool can read.

Documents themselves are served by number, and numbers run sequentially within a year, so discovery walks them:

```bash
# Free: walk, keep what mentions robocalls, record what was seen
ratecenter discover-enforcement --year 2026

# Resume where the last walk stopped, cap the work
ratecenter discover-enforcement --limit 200

# Opt in to classification, and import what it confirms
ratecenter discover-enforcement --classify llm --import
```

A number that was never released answers **200 with a short HTML stub**, not 404, so a missing document is recognised by shape rather than by status — reading that stub as a document would file an error page as an enforcement order. A run of them ends the walk; a transport failure stops the walk with an error instead, because an outage must not be mistaken for the end of the year. A gateway error is retried first, and whatever was read before a walk stops is recorded, so the next one resumes there. When the year turns, `sync` finishes the one it was walking before starting the new one.

Every document fetched is recorded in `enforcement_documents`, so the next run resumes rather than re-reading the year, and a decision about a document can be audited instead of repeated. `sync --source fcc_enforcement` walks too, since walking is free; `--no-discover` turns that off. What a walk during `sync` finds is imported only when the order's first sentence says it *removes* certifications, and then only the companies in its Appendix A, by filing ID. Being listed is not being sanctioned: DA 26-282 lists 35 companies the same way and directs them to correct their filings, and most did. Anything else is recorded as seen and left for this command and a person to decide.

#### What the model does, and what it is not allowed to do

The keyword pass is free and over-inclusive on purpose — walking 2025 from DA-25-690, it flagged DA 25-694, the real removal order, and also a broadcast licensing document that merely cites a cease-and-desist case. Deciding between those is what classification is for, and it is opt-in:

```mermaid
flowchart TD
    W["walk document numbers"] --> K{"keyword pass<br/>free, over-inclusive"}
    K -->|"no match"| X["recorded as not relevant"]
    K -->|"match"| C{"--classify llm?"}
    C -->|"no"| L["listed for a human"]
    C -->|"yes"| M["model says what it is"]
    M --> A{"appendix?"}
    A -->|"yes"| D["deterministic extractor<br/>exact RMD filing ID key<br/>basis: appendix"]
    A -->|"no"| P["recipients named in prose<br/>basis: llm, source sentence kept"]
    D --> V["stored, with the basis on every row"]
    P --> V
```

The split is deliberate. Appendix tables are extracted deterministically against an exact key — 137 of 137 and 1,190 of 1,190 on the two real orders — and a model never touches them. What a model is asked to do is the part no table extractor can reach: classify a document, and read a recipient out of the sentence that names it, which is the shape every cease-and-desist letter takes.

Three constraints keep a model's answer usable in a case file:

- **A name whose source sentence is not in the document is discarded**, loudly. That is the failure mode that matters, and it is checked against the text rather than trusted.
- **Every row records its basis** — `appendix`, `curated`, or `llm` — so an analyst sees how a provider got there.
- **A promised appendix that cannot be read stays a hard failure.** If classification says a document carries a table and extraction finds none, that is a layout this does not understand, not a document that named nobody.

**Nothing about a subject is ever sent.** The input is a published government document. Subject identifiers belong to the disclosure log, not to a prompt.

```toml
[sources.anthropic]
# api_key = "sk-ant-..."       # or the ANTHROPIC_API_KEY environment variable
model = "claude-opus-5"
effort = "low"                  # these documents are short and the questions narrow
```

Cost is reported per run — calls, tokens in and out, and an estimate from the rates in config. Measured: classifying two candidate documents cost about $0.08, and reading a recipient out of one cease-and-desist notice about $0.03.

Verified against the published record: on DA 24-1081 this returns `Identidad Advertising Development LLC`, dated 2024-10-18, which is character-for-character the row that was previously transcribed by hand — reached from the letter itself rather than from the index page that cannot be fetched.

### `import-enforcement` — FCC orders from their PDF appendices

`rmd-changes` detects a removal by watching a provider disappear, which works from your first snapshot forward and says nothing about the past. The orders themselves go back years — they are just published as PDF appendices to Enforcement Bureau public notices.

**Prefer the `.txt`.** Every FCC document publishes a plain-text rendering alongside the PDF, at an address derived from its number — `docs.fcc.gov/public/attachments/<DOC>A1.txt`. No layout to reconstruct, no column geometry to guess, and no `pdfplumber` needed.

```bash
# Fetch what the manifest lists (derives each .txt URL)
ratecenter sync --source fcc_enforcement

# Or import a downloaded copy — no network at all
ratecenter import-enforcement DA-25-694.txt
ratecenter import-enforcement notice.pdf --action blocking_order --date 2023-05-08 --expect 185
```

A file named after its FCC document number picks up that notice's action, date, and stated provider count from the shipped manifest (`data/fcc_enforcement_documents.csv`) automatically. Anything else needs the flags. `.txt` is read as text, `.pdf` as a PDF, and a file with neither extension is sniffed.

**Cease-and-desist letters ship with the tool.** Run `import-enforcement` with no arguments to load 36 recipients across 15 notices, 2021–2024, transcribed from the [FCC's own index](https://www.fcc.gov/robocall-facilitators-must-cease-and-desist):

```bash
ratecenter import-enforcement          # loads the letter list, no network
```

It is a reviewed transcription, not a scrape: that index is an HTML page whose link text names each recipient (`Vultik Letter`, `Avid Telecom Letter`), and mining company names out of headlines automatically would produce guesses. Four 2024 notices name no recipient in their link text and are **deliberately absent rather than invented**. These letters carry no RMD filing ID and no FRN, so they can only ever match on company name — and every row says so.

Loading both sources puts a provider's whole history in one place. Five of the companies warned between 2021 and 2023 turn up in DA 25-694's 2025 removal appendix:

| Provider | Cease and desist | Removed |
|---|---|---|
| Urth Access | 2022-11-10 | 2025-08-06 |
| Vultik | 2023-01-11 | 2025-08-06 |
| One Eye LLC | 2023-02-15 | 2025-08-06 |
| Solid Double | 2023-12-20 | 2025-08-06 |
| CallWin | 2023-12-20 | 2025-08-06 |

`provider_enforcement_actions` returns the full list, newest first, each with its document and how it matched.

**The identifier is an RMD filing ID, not an FRN.** The removal orders list `RMD0009215`, which joins straight to `rmd_filings.filing_id` — an exact key. Matching is tried strongest first: RMD filing ID, then FRN, then company name, and the record says which one hit.

**These documents are not a dataset** — they are prose with a table bolted on, and the shape varies. Two extractors run over every page and merge: ruled-table extraction, and line extraction covering identifier rows, numbered lists, and whitespace-aligned columns. Verified two ways: against the real DA 25-694 removal order (137 of 137 appendix entries, no false positives), and against synthetic notices in six layouts at 1,203 rows each (ruled/unruled × index/no index × FRN/names-only), extracting all 1,203 clean in every one.

Everything downstream assumes extraction is noisy:

- **Every row keeps its page and the verbatim line it came from**, so a finding traces to a spot in the document.
- **A short extraction is a hard failure, not a short list.** Below the count the notice states — or below 5 with no stated count — it raises. A silently empty appendix would read as "no providers were sanctioned", which is the opposite of the truth. A scanned PDF with no text layer says so and tells you to OCR it.
- **Boilerplate is rejected by an explicit deny-list**, matched against whole lines, so `Appendix Telecom Holdings LLC` survives while `APPENDIX A` does not.
- **An index column is identified by counting up in steps of one**, which is what keeps `360 Communications LLC` and `8x8 Inc.` intact.
- **Numbered prose is rejected by its grammar.** FCC orders number their *paragraphs*, so `1. By this Order, the Enforcement Bureau...` has the exact shape of `1. Some Provider LLC`. A candidate leaning on lowercase function words is prose; `The Net Calls, LLC` keeps its capitals and survives.
- **An entry with an identifier but no company name is kept.** DA 25-694's appendix ends with three bare RMD IDs; dropping them would understate the order.

A published order outranks an inferred disappearance in `provider_enforcement`: it is dated, attributable to a document and page, and needs no second snapshot. The basis records how the provider was matched — **by FRN (exact), or by company name (not an exact identifier)** — so you can weigh a name match yourself.

**A provider can be removed and come back.** The FCC reinstated many of those it removed in August 2025. The basis says when a removed provider is listed again, and if that one removal is all there is on record, `provider_reinstated` is true and the signal counts half (`scoring.reinstated_scale`). A second removal, or a cease-and-desist, keeps the full weight.

Needs the PDF extra: `pip install 'ratecenter[pdf]'`.

### `import-coords` — Rate-centre coordinates

Neither NANPA bulk file carries coordinates, so a warehouse-served prefix has a rate-centre *name* and nothing to measure a distance against. Without them the geographic-inconsistency signal — a candidate claiming Denver whose number sits in a New York rate centre — reports itself as an uncollected input rather than as clean.

```bash
ratecenter import-coords 2026_Gaz_place_national.txt        # place-keyed gazetteer
ratecenter import-coords npanxx_coords.csv                  # prefix-keyed, more precise
ratecenter import-coords a.csv b.csv --db-path ./telecom.duckdb
```

Two file shapes are accepted, and both can be loaded side by side:

| Shape | Columns it looks for | Precision |
|---|---|---|
| Prefix-keyed | `npa` + `nxx` (or a combined `npanxx`) plus latitude/longitude | exact per prefix |
| Place-keyed | a place name plus state and latitude/longitude | rate centre named after a place |

A prefix match always wins over a place match.

Matching a place name to a rate centre is the hard part, because NANPA writes a rate centre in ten characters of LERG shorthand. Three things bridge it:

- **Multiple keys per place.** A gazetteer name is stored under every form it might be written as, so `Kansas City city` is findable as `KANSASCITYCITY`, `KANSASCITY`, and `KANSAS`. Stripping a designation word wherever it appears rather than only at the end is what makes `Kansas City` unmatchable, and that is the bug this avoids.
- **Zone qualifiers.** Large metros are split into numbered or compass zones — `CHICGOZN01`, `WSHNGTNZN1`, `ATLANTA NE`, `SCRM MAIN`. The qualifier is stripped and the exact name is still tried first.
- **A shipped alias table** (`data/rate_center_aliases.csv`) for shorthand no rule can recover: `CHICGO` is a vowel-drop, not a truncation. ~140 rows covering the metros that carry the most prefixes.

Against the real NANPA CO-code file and the 2025 Census places + county-subdivision gazetteers, this resolves coordinates for **73.8% of rate centres and 78.2% of assigned prefixes**. The rest are LERG shorthand too squeezed to recover, plus NANPA's own `XXXXXXXXXX` placeholder rows, which have no rate centre to find.

Nothing is fetched and nothing is geocoded over the network — you supply the file:

```bash
# 2025 Census gazetteer: places first, county subdivisions to fill townships
curl -O https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2025_Gazetteer/2025_Gaz_place_national.zip
curl -O https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2025_Gazetteer/2025_Gaz_cousubs_national.zip
unzip -o '2025_Gaz_*.zip'
ratecenter import-coords 2025_Gaz_place_national.txt 2025_Gaz_cousubs_national.txt
```

The tract, congressional-district, and CBSA gazetteers do **not** work: the first two carry no place name to join on and are rejected with an explicit error, and CBSA names are metro areas (`Susanville, CA Micro Area`), far too coarse for a rate centre. Commercial NPA-NXX databases carry true rate-centre coordinates and would replace all of this.

### `investigate` — IOC correlation

Correlate a set of target numbers over the local warehouse: shared thousands block, shared OCN, shared carrier, shared corporate parent, carriers registered with one contact number, carriers with an FCC enforcement record, rate-center distribution, and provider entity resolution (OCN → RMD → Form 499).

```bash
ratecenter investigate -i target_numbers.txt -o report.json
```

Shared-block is the strongest signal in the set: a thousands block is 1,000 consecutive numbers assigned to one carrier at one rate center, so two unrelated subjects landing in the same block is unlikely and three is not chance.

`enforcement_providers` lists each carrier named in an FCC order once, with every one of your numbers under it. It resolves carriers the same way `enrich` does, so a carrier that was removed and is gone from every current table is still found, and the two commands cannot disagree. An empty list with no orders loaded says so in `notes` rather than reading as clean.

`shared_registration` ties together carriers that look unrelated and register with the FCC under one contact number. Usually that is a corporate family: 107 Verizon companies give the same number. It is also how somebody who files again under a new name shows up. The warehouse keeps the contact number of a company after it leaves the Robocall Mitigation Database, so `provider_related_on_record` can say that a live filer shares its number with one that was removed. That history starts with your first sync. A shared lawyer or compliance firm looks the same, so it is reported and never scored.

The command runs entirely offline, and without a database it stops. `--allow-network` lets it ask online in that case only: it sends each number's first six digits to LocalCallingGuide and Telcodata, and twenty numbers from its thousands block to RoboKiller. What was sent is listed under `disclosures` in the report. Its scores are the ones `enrich` gives, complaints included.

### Dual scoring — fraud vs synthetic identity

Fraud investigation and DPRK IT-worker detection want **opposite** signals from the same record, so `enrich` computes two independent scores. Neither is the inverse of the other, and they do not share a scale.

- **`fraud_score`** — evidence of abuse: complaint count and velocity, subject concentration, block-level complaint density, declared enforcement exposure, foreign provider, the spoofing indicator (seen as a Caller ID number but never as a callback number), and a carrier that wholesales numbers to online services.
- **`synthetic_identity_score`** — evidence of provisioning for deception: non-fixed VoIP line type, a rate centre inconsistent with the claimed residence, a recently assigned block, an OCN belonging to a known VoIP wholesaler, a recent appearance on a site that shows its texts to anyone, and absence signals (no CNAM, no business listing, no complaint history).


```mermaid
flowchart LR
    R["one enriched record"] --> FR["fraud_score<br/>evidence of abuse"]
    R --> SY["synthetic_identity_score<br/>evidence of deliberate cleanliness"]
    FR --> FRS["complaint_velocity - complaint_count<br/>block_complaint_density - spoofing_indicator<br/>provider_enforcement - provider_foreign<br/>sim_swap_recent - subject_concentration<br/>sms_pumping_risk - line_unreachable<br/>voip_wholesaler"]
    SY --> SYS["non_fixed_voip - recent_assignment - voip_wholesaler<br/>no_cnam - no_business_listing - no_complaint_history<br/>no_sim_history - geographic_inconsistency<br/>state_mismatch - line_inactive<br/>disposable_number"]
```

Note the polarity: a long complaint history raises `fraud_score`, while *no* complaint history raises `synthetic_identity_score`. The same fact pushes opposite ways, which is why collapsing them into one number would make a purpose-built clean number look good.

```bash
ratecenter enrich -i targets.txt --claimed-location "Denver, CO"
ratecenter enrich -n 225-224-0001 --claimed-location "39.7392,-104.9903"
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

A low score because a signal was clean is a different finding from a low score because the signal was never collected. When nothing could be evaluated at all, the record carries `"band": "unmeasured"` and `"score": null` — in the JSONL and the CSV, not only in the summary table, so a case-management import or a spreadsheet filter cannot read an unexamined number as a clean one.

**Read the band with its coverage.** A score normalizes over the signals that *could* be evaluated, so a number with two of eleven signals available can land in `medium` on the strength of one of them. That is deliberate — sparse enrichment must not flatten to low-risk — but it means `band` alone is not interpretable. `coverage.signals_evaluated` is in every record and in the summary table for exactly this reason.

**Enough complaints decide by themselves.** Dividing by every signal checked means a clean carrier can talk down a number that hundreds of people reported. So there is a rate of complaints about the number itself that puts it in a band whatever else is known, and `floor_reason` in the score says so:

| Band | FTC complaints | FCC complaints |
|---|---|---|
| at least medium | 6 per 30 days | 10 in the past year |
| high | 50 per 30 days | 25 in the past year |

The rate is never worked out over less than two weeks, so one bad day is not a month of them. These bars were set in December 2026 against numbers known to be legitimate. None of 5,394 hospital numbers reached medium. Of 35 public lines that scammers like to imitate, one did: American Express, with 8 FTC complaints in nine days. That is the limit of this evidence: **caller ID can be faked**, and complaints about a famous number may be about somebody imitating it.

**Two signals support others and never decide.** About a quarter of all US numbers are held by a carrier that wholesales them to online services. So are 73% of the numbers people first complained about to the FCC after October 2025, and 3% of hospital and nursing-home numbers. That makes `voip_wholesaler` worth counting in `fraud_score` and worth nothing alone: when nothing else fired, the score stays below the medium band. The same goes for `spoofing_indicator`. A number that callers display and never ask to be called back on is usually somebody else's, being imitated.

**The default weights are starting points, not validated thresholds.** Nothing here has been calibrated against a labelled corpus, because that corpus is yours and not the project's. `calibrate` measures them against it.

### `calibrate` — Measure the weights against cases you have closed

```bash
ratecenter enrich -i closed_cases.txt -o enriched.jsonl
ratecenter calibrate enriched.jsonl labels.csv --model fraud
ratecenter calibrate enriched.jsonl labels.csv --model synthetic --toml weights.toml
```

`labels.csv` is `number,label`, one row per number whose answer you already know (`1`/`0`, `fraud`/`clean`, `true`/`false`). For each signal the report shows how often it fired on your positives and on your negatives, how often it could not be evaluated at all, and the weight that evidence supports:

The figures below are an illustration of the layout, not a measurement:

```
Signal                 Fired on positives  Fired on negatives  Unmeasured  Weight  Suggested
complaint_count              41/48 (85%)          3/52 (6%)            0       2       4.1
provider_enforcement         19/48 (40%)          1/52 (2%)            0       3       4.6
provider_foreign             12/48 (25%)         9/52 (17%)            0     1.5       0.7
sim_swap_recent                        -                  -          100       2      kept
```

It changes nothing. `--toml` writes the suggestion as a `config.toml` section for you to review and paste.

What it is and is not:

- **A signal is only re-weighted when there is evidence.** Below `--min-support` evaluated cases in each class (10 by default) the current weight is kept and the row says so. A signal that fires no more often on positives than negatives goes to zero.
- **The total weight is held fixed**, so scores stay comparable before and after: weight moves between signals rather than inflating.
- **It is not a trained model.** Each signal is weighed alone, as a log-likelihood ratio, as if signals were independent. They are not — a number with complaint velocity has a complaint count — so correlated signals are each credited with the same evidence.
- **The reported improvement is an upper bound.** AUC under the suggested weights is measured on the cases they were derived from. Hold cases back and score those before adopting anything.

### `mcp` — Give an AI agent the warehouse

`ratecenter mcp` serves the warehouse over the [Model Context Protocol](https://modelcontextprotocol.io), so an agent can ask it questions directly instead of driving the command line.

```bash
pip install 'ratecenter[mcp]'
ratecenter sync --prebuilt
```

Then point the agent's application at it. Most take this form:

```json
{
  "mcpServers": {
    "ratecenter": { "command": "ratecenter", "args": ["mcp"] }
  }
}
```

In Claude Code: `claude mcp add ratecenter -- ratecenter mcp`.

| Tool | Answers | Sends anything? |
|---|---|---|
| `lookup_numbers` | Who each number was assigned to, the company behind it, enforcement, complaints, both scores | No |
| `investigate_numbers` | What a list of up to 5,000 numbers has in common, and which carriers have an FCC record | No |
| `lookup_carrier` | A carrier by name, OCN, or FRN: registration, related companies, enforcement, numbers held | No |
| `database_status` | What is loaded and how old it is | No |
| `paid_lookup` | The carrier serving a number now, line type, caller name | **Yes**, to Telnyx or Twilio, for money |

The free tools have no way to go online: a prefix the warehouse does not hold is reported missing.

**Paid lookups are the operator's decision, not the agent's.** `paid_lookup` does not exist unless the server is started with it:

```json
"args": ["mcp", "--allow-paid", "--max-spend", "2.00"]
```

- `--max-spend` is a ceiling in dollars for as long as the server runs ($1.00 by default). The cost is reserved before anything is sent and is not handed back when a lookup fails, since a failure may still be billed. Restarting the server starts a new ceiling.
- The tool returns the price and who would receive the numbers unless it is called with `dry_run: false`, and its description tells the agent to get your agreement in between. It is marked as reaching outside, so most applications will also ask you themselves.
- Twilio's `line_status` and `sim_swap` have no published price and are left out here.
- Every number sent is in the answer's `disclosed_to`.

**A watchlist is shown one match at a time.** Start the server with `--watchlist known.csv` and an answer includes the entries for the numbers asked about and for their neighbours, never the whole list. It has to be named here: one set in `config.toml` is not used, because the agent's model may run somewhere else.

**What this does not change:** the agent reads every number it is given and every answer it gets. If its model runs in the cloud, so has its provider. For a subject whose number must not leave the machine, use a model that runs on it, or the command line.

### `graph` — Export an investigation as a graph

Flattens an investigation into nodes and edges for Gephi, Neo4j, Cytoscape, or anything else that reads GraphML.

```bash
ratecenter graph --report investigation.json -o case42
ratecenter graph --input targets.txt --format graphml
ratecenter graph --report investigation.json --no-callbacks
```

| Nodes | Edges |
|---|---|
| `number`, `block`, `ocn`, `entity`, `rate_center` | `assigned_to_block`, `block_operated_by`, `ocn_resolves_to`, `owned_by`, `located_at`, `shared_block`, `shared_parent`, `callback_pair` |

**Every edge carries the evidence that produced it** — the dataset and the field that matched — so a claim in a report traces back to a row in a government file:

```json
{
  "source": "ocn:153F",
  "target": "entity:Bandwidth.com CLEC, LLC.",
  "kind": "ocn_resolves_to",
  "evidence": {
    "dataset": "fcc_rmd+fcc_499",
    "matched_field": "normalized company name",
    "matched_value": "153F",
    "note": "name bridge: this RMD export carries no OCN column"
  },
  "resolution": "ocn_name"
}
```

That last point matters for defensibility: an edge resolved through the name bridge says so, and an edge resolved through a direct FRN join says that instead. `callback_pair` edges run from a spoofed caller ID to the number the caller actually read out, drawn from the FCC complaint corpus — the one edge in the graph that points at infrastructure the operation controls rather than at disposable ANI.

Relationships are deduplicated: ten numbers in one block produce ten `assigned_to_block` edges but a single `block_operated_by` edge, so degree centrality means what it looks like.

### `verify-sample` — Selective paid verification

Verifies the numbers the local joins flagged, not a stratified sample of everything scanned. `investigate` scores every target from warehouse data alone (no paid dip spent), and this command selects on those bands and shows the projected cost before spending anything.

```bash
ratecenter verify-sample --report investigation.json                 # high band
ratecenter verify-sample --report investigation.json -b high -b medium
ratecenter verify-sample --report investigation.json --max-cost 5.00
ratecenter verify-sample --report investigation.json --no-twilio     # LRN only
```

The projection is itemized per source and per package, and the run stops for confirmation before spending (`--yes` to skip, `--max-cost` to refuse outright). Numbers whose scores had no inputs at all are **excluded** by default rather than silently treated as low risk — `--include-unmeasured` opts them in.

The old stratified path is still there as a fallback:

```bash
ratecenter verify-sample --scan deep_scan.json --per-block 25
```

### `deep-scan` — Exhaustive block scanning

Scan every number in target thousands blocks (1000 per block) + neighbors via RoboKiller, then optionally Twilio-verify all hits. This sends thousands of full numbers to a third party, so without `--allow-network` it prints the plan and stops.

```bash
ratecenter deep-scan -i targets.txt                      # what it would send, and how long it takes
ratecenter deep-scan -i targets.txt -o scan.json --allow-network
ratecenter deep-scan -i targets.txt --no-neighbors --no-twilio --allow-network
```

### `verify-sample` — Cost-controlled Twilio verification

Stratified sampling from a deep-scan to verify carrier data without burning through Twilio credits.

```bash
ratecenter verify-sample --scan scan.json --per-block 25
```

### `config` — Show configuration

Display current config, cache status, and API key availability.

```bash
ratecenter config
ratecenter config -v  # verbose — show rate limits
```

## Data Sources

Per-number sources, in the order they run. The first four are answered from the warehouse and transmit nothing about the subject; the rest are opt-in. Everything works with zero API keys.

| # | Source | Data Returned | Auth Required | Free Tier | Cache |
|---|--------|--------------|---------------|-----------|-------|
| 1 | **phonenumbers** (local) | Carrier, geo, timezone, number type | None | Unlimited | N/A |
| 2 | **LocalCallingGuide** | Rate center, LATA, coordinates, OCN, blocks | None | Unlimited | 30 days |
| 3 | **Telcodata.us** | Block-level carrier, type (CLEC/WIRELESS/etc), FRN | None (scrape) | Unlimited | 30 days |
| 4 | **FTC DNC** | Complaint count, date range, subjects — from the local corpus | None per lookup (key for the sync) | Unlimited | N/A |
| 5 | **NumVerify** | Carrier validation, line type, location | API key | 100/month | 30 days |
| 6 | **IPQS** | Fraud score, VoIP, prepaid, active, leaked, abuse | API key | 5,000/month | 1 day |
| 7 | **Telnyx Number Lookup** | LRN, ported flag, current SPID | API key | ~$0.0015/lookup | None |
| 8 | **Twilio Lookup v2** | Carrier, line type, CNAM, line status, SIM swap, SMS pumping risk | SID + token | Per package — see below | None |
| 9 | **RoboKiller** | Spam reputation, call count, user reports | None (scrape) | Rate-limited | None |
| 10 | **DuckDuckGo** | Business listings, addresses | None | Rate-limited | None |

### What a paid lookup actually costs

Twilio Lookup v2 is priced **per package per request**, so the package list is the cost lever — there is no flat per-lookup rate.

| Package | Cost | Notes |
|---|---|---|
| Basic validation / formatting | free | |
| SMS Pumping Risk (North America) | free | always requested |
| Line Type Intelligence | ~$0.008 | US only without NPAC approval |
| Caller Name (CNAM) | ~$0.01 | US only |
| Line Status | no published rate | entitlement-gated |
| SIM Swap | no published rate | entitlement-gated |
| Identity Match | ~$0.10 | not requested by default |
| **Telnyx LRN** | **~$0.0015** | cheapest tier; porting and serving switch |

The default Twilio package set costs **~$0.018** per number, not the $0.04 this tool used to assume. Verifying 1,000 numbers is ~$18 of Twilio, or ~$1.50 if an LRN dip is all you need — which changes the strategy from "sample carefully" to "verify the whole flagged set".

Tiering, cheapest first:

```
Tier 0  free, always     local warehouse joins, phonenumbers
Tier 1  ~$0.0015/number  Telnyx LRN — porting and serving switch
Tier 2  ~$0.008/number   Twilio Line Type Intelligence, on the flagged subset
Tier 3  case-by-case     CNAM, sim_swap, identity_match
```

**Canadian numbers**: Line Type Intelligence on a CA number without separate NPAC approval returns Twilio error 60601. That is recorded per number in `sources_skipped` with the reason, and the remaining packages still run — it is not counted as a generic failure.

### Disclosure log

Every enrichment records which third party saw which identifier and when, in a `disclosures` list on the output record:

```json
{"party": "telnyx", "identifier": "+12252240001", "identifier_type": "e164",
 "at": "2026-08-15T18:04:11Z", "purpose": "LRN dip", "cost_usd": 0.0015}
```

Warehouse joins never appear — they disclose nothing, so a fully offline run (the default) produces an empty list. `identifier_type` distinguishes a prefix lookup (`npa_nxx`, which transmits `212-867` and not the subject's number) from a full-number dip (`e164`). That distinction is what makes the output defensible in a case file.

A request that failed or found nothing is on the list too, since it still went out. One answered from the cache of an earlier request says so.

Sources 2 and 3 are answered from the local warehouse, and online only for a prefix it does not hold and only with `--allow-prefix-lookups`, `--allow-network`, or by name. Two fields exist only upstream — `lata` comes from LocalCallingGuide and `frn` from Telcodata — so a warehouse-served prefix reports them as `None`. `rate_center_coords` used to be a third; it is now served locally once `import-coords` has run. Every enrichment records a `data_provenance` map showing whether each value came from a local join or a live fetch.

## Configuration

### Config file + environment variables

Create `~/.ratecenter/config.toml` for defaults:

```toml
[scoring]
# Every weight is tunable without a code change. These are STARTING POINTS.
recent_assignment_months = 12   # a block assigned within N months counts as recent
geo_distance_miles = 100.0      # rate centre further than this is inconsistent
fraud_band_medium = 35
fraud_band_high = 65
# Complaints about the number itself that are enough for a band on their own.
complaint_rate_medium = 6.0     # FTC complaints per 30 days
complaint_rate_high = 50.0
fcc_recent_medium = 10          # FCC complaints in the past year
fcc_recent_high = 25
# gazetteer_path = "~/data/2025_Gaz_place_national.txt"

[scoring.fraud_weights]
complaint_count = 2.0
complaint_velocity = 2.0
subject_concentration = 1.0
block_complaint_density = 2.5
provider_enforcement = 3.0
provider_foreign = 1.5
spoofing_indicator = 2.5
voip_wholesaler = 1.5            # cannot reach the medium band alone

[scoring.synthetic_weights]
non_fixed_voip = 3.0
geographic_inconsistency = 2.5
state_mismatch = 1.5
recent_assignment = 2.0
voip_wholesaler = 2.0
disposable_number = 3.0          # seen in the last disposable_recent_months
no_cnam = 1.0
no_business_listing = 1.0
no_complaint_history = 0.5
line_inactive = 1.0
reachable_but_inactive = 1.0

[sources.twilio]
# Lookup v2 is priced per package, so this list is the cost lever.
# line_status and sim_swap are entitlement-gated: if the account is not
# approved, they are dropped and the lookup is retried with the rest.
packages = ["line_type_intelligence", "caller_name", "line_status", "sim_swap", "sms_pumping_risk"]

[sources.twilio.package_costs]
line_type_intelligence = 0.008
caller_name = 0.01
sms_pumping_risk = 0.0
identity_match = 0.10

[sources.telnyx]
cost_per_lookup = 0.0015   # TELNYX_API_KEY for the key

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
- **LATA and rate-centre coordinates** are in neither NANPA bulk file. Both are
  filled by the opt-in `lcg_prefixes` crawl, or approximated for coordinates
  by `import-coords`. Without either, both are reported as uncollected rather
  than guessed.
- **`www.fcc.gov` refuses automated clients.** It answers httpx and curl alike
  with 403 whatever User-Agent they send. Documents themselves are unaffected —
  `docs.fcc.gov`, `apps.fcc.gov` and `opendata.fcc.gov` all serve normally, and
  the RMD export is fetched from the endpoint that actually serves it. What is
  affected is *discovery*: the index pages that list new enforcement orders and
  new cease-and-desist letters live on the blocked host. `discover-enforcement`
  works around it by walking document numbers instead of reading an index,
  which finds new documents but cannot tell you the FCC published one — there
  is no feed to watch.
- **Form 499 has to be loaded by hand.** `apps.fcc.gov` refuses automated
  clients, as `www.fcc.gov` does, so `sync` reports `fcc_499` as failed and
  keeps whatever filers the warehouse already holds. Save "Excel Dump of all
  499 filings" from the [filer page](https://apps.fcc.gov/cgb/form499/499a.cfm)
  in a browser and run `ratecenter sync --source fcc_499 --from-file
  RegistrationData.xlsx`. Without it, a provider still resolves through the
  Robocall Mitigation Database, and `provider_related_filers` shows much of its
  corporate family, but its holding company and agent are not named. For the
  published warehouse, attach the file to a release tagged `form-499`: the
  Warehouse workflow loads it on its next run.
- **`provider_enforcement` needs two RMD exports** before a disappearance can be
  detected. Until then it reports uncollected, never clean; `config` prints the
  snapshot count. Published orders fill the gap backwards.
- **Scoring weights are uncalibrated as shipped.** They are starting points, not
  thresholds validated against a labelled corpus. `calibrate` measures them
  against your own closed cases.
- **Carriers are linked to FCC filings by name.** The numbering files identify a
  carrier by OCN and the FCC by FRN, and nobody publishes a crosswalk. Two names
  match only when they are the same apart from legal form, punctuation, and
  spacing, or when exactly one filer lists the carrier's name as another of its
  own (`provider_declared_name`). That reaches about 83% of assigned US blocks
  through the Robocall Mitigation Database alone. A company that files under a different name is left
  unresolved, and when several filers share a name the record gives the count in
  `provider_same_name_filers`. An enforcement basis reached through a name says so.
- **Assignment is not service.** The warehouse knows who a block was assigned
  to. A number ported away is still shown under its original holder unless a
  paid LRN lookup says otherwise, and the record says which of the two it is
  reporting.
- **The FTC corpus is a window**, up to `backfill_days` deep and built over
  several syncs. The FTC also publishes daily CSV files of the same
  data, which this tool does not read: the host serving them refuses automated
  clients.
- **A clean answer about a disposable number is not one.** The list holds what
  public sites show. Services that rent a private number for one verification
  are the larger part of the trade and appear on no list.
- **Outside the US and Canada, only the area code resolves.** Caribbean and
  Pacific members of the numbering plan publish no assignment data NANPA
  carries, so `npa_country` is the whole local answer for them.

## Data and its terms

Everything in the warehouse is published by its source for public use. Nothing is redistributed in this repository beyond small test fixtures; `sync` fetches each file from its publisher.

| Dataset | Publisher | Terms |
|---|---|---|
| Thousands-block and CO code assignments, area code database, 5XX codes | [NANPA](https://www.nanpa.com/reports) (administrator under FCC contract) | Public reports |
| Canadian CO code status | [Canadian Numbering Administrator](https://cnac.ca/co_codes/co_code_status.htm) | Published "for the general public"; see CNA terms of use |
| Robocall Mitigation Database, Form 499 filers, consumer complaints, enforcement orders | [FCC](https://www.fcc.gov/) | US Government works |
| Do Not Call complaints | [FTC](https://www.ftc.gov/policy-notices/open-government/data-sets/do-not-call-data) via api.data.gov | US Government work; complaints are unverified consumer reports |
| Prefix LATA, switch, and coordinates | [LocalCallingGuide](https://localcallingguide.com/) | A free community service: crawl it monthly at most |
| Disposable numbers | [iP.1 Networks AB](https://www.npmjs.com/package/@ip1sms/disposable-phone-numbers) | MIT licence; notice in [THIRD_PARTY.md](THIRD_PARTY.md) |
| Place coordinates | [US Census gazetteer](https://www.census.gov/geographies/reference-files/time-series/geo/gazetteer-files.html) | US Government work |

A complaint is an allegation by a member of the public, not a finding; an enforcement order is a finding against a carrier, not against its customers. The tool reports what each source said and where it said it. What that amounts to about a person is the analyst's judgement and responsibility — including compliance with whatever law governs your use of it.

## Related tools

Checked in November 2026. This is where the tool sits, not a ranking.

| Tool | What it does | Where this differs |
|---|---|---|
| [PhoneInfoga](https://github.com/sundowndev/phoneinfoga) | The best-known phone OSINT scanner: local parse, Numverify, Google dork links, OVH ranges. Its README describes it as stable but unmaintained. | International and footprint-oriented. No carrier-of-record, OCN, rate centre, or regulatory data, and no offline mode beyond parsing. |
| [SpiderFoot](https://github.com/smicallef/spiderfoot) | General OSINT automation with phone modules that call Numverify, Twilio, and similar APIs. | A framework that forwards the number to third parties; this is a warehouse that answers without sending it. |
| [Ignorant](https://github.com/megadose/ignorant), [Moriarty](https://github.com/AzizKpln/Moriarty-Project) | Account-presence and caller-ID-app lookups (Instagram, Snapchat, Truecaller, Telegram). | They answer "who uses this number". This answers "who was it assigned to, by whom, and what has the regulator said about them". |
| [numint](https://github.com/whoamitang/numint) | A 2026 CLI aggregating validation and fraud APIs. | API aggregation; every lookup discloses the number. |
| [nanpa_lookup](https://github.com/evidlo/nanpa_lookup), [PhoneScoutNA](https://github.com/AmirAgassi/PhoneScoutNA) | Small projects that load NANPA or CNAC assignment files for local prefix lookups. | The closest in approach. Neither joins the assignment data to FCC filings, enforcement, or complaints, or scores and correlates a set. |
| Twilio Lookup, Telnyx Number Lookup, IPQS | Paid per-number lookups. | Used here as opt-in verification of what the local joins flagged. They see what bulk data cannot — the carrier after a port, line type, line status — and they are told the number to do it. |

What this project is for is the part nothing above does: a local, reproducible join from a number to its block holder, to that holder's corporate identity, to the enforcement record against it, across a whole list at once and with a log of every identifier that left the machine.

## Development

```bash
pip install -e ".[dev]"

# Run tests (mocked HTTP, no network)
pytest tests/ -v

# Lint (the rule set is pinned in pyproject.toml)
ruff check src/ tests/

# Run against real sources
ratecenter enrich -n "202-456-1414" -v
```

## License

MIT — see [LICENSE](LICENSE).
