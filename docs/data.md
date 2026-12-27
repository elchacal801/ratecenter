# The data: where it comes from, and its limits

## Building the database

```bash
ratecenter sync --prebuilt               # about 100 MB, published weekly by this project
```

Or build it yourself from the publishers:

```bash
ratecenter sync                          # nine bulk files, a few minutes
ratecenter sync --source fcc_enforcement # published removal orders and cease-and-desist letters
ratecenter sync --source lcg_prefixes    # LATA, switch, coordinates: ~16 minutes, monthly at most
```

A full database is about 400 MB. Two things are not in a routine build: [Form 499 filers](#form-499) are saved from a browser, and [FTC complaints](#the-ftc-complaint-corpus) need a free key.

## `sync` — Build the local warehouse

Downloads the files into one local DuckDB database, the *warehouse*. After that a lookup is a join on your own disk.

```bash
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
| `fcc_499` | FCC Form 499 filer database, [loaded by hand](#form-499) | ~21k | FRN (CORESID) |
| `fcc_complaints` | FCC consumer complaints about unwanted calls, since October 2014 | ~1.9M | number |
| `disposable_numbers` | US and Canadian numbers seen on sites that show incoming texts to anyone | ~37k | number |
| `lcg_prefixes` | LocalCallingGuide prefix data (opt-in crawl) | ~231k | NPA-NXX |
| `fcc_enforcement` | Published FCC orders + cease-and-desist list, and newly discovered orders (opt-in) | ~1.4k | RMD filing ID, FRN, name |

**Canada comes from its own administrator.** NANPA's bulk files stop at the border: Canadian codes are assigned by the Canadian Numbering Administrator, which publishes a nightly export. `cnac_cocodes` loads it — one request, about 46,400 codes of which some 28,800 have a holder — and a Canadian prefix then resolves locally to its holder, OCN, exchange area, and province, with `data_provenance` naming `warehouse:cnac_co_codes` as the table that answered. Three things differ from a US record, and the record does not paper over them:

- **There is no block-level holder.** Canada does not pool thousands-blocks beyond a trial, so the code holder is the holder of every number under the code and `investigate` reports no shared block for Canadian targets rather than inventing one.
- **The rate centre is CNAC's "exchange area"**, written in full (`Lac Du Bonnet`) rather than in LERG shorthand.
- **The FCC joins mostly do not apply.** A Canadian carrier appears in the Robocall Mitigation Database or Form 499 only if it also files in the US, so an unresolved `provider_entity` on a Canadian number is the expected result, not a gap in the sync.

### `--prebuilt`: start from a finished warehouse

The project's [Warehouse workflow](../.github/workflows/warehouse.yml) builds the database every week, adds the LocalCallingGuide crawl once a month, and publishes the result; `sync --prebuilt` downloads it. `ratecenter config` shows what the copy you have holds and how old each part is.

- **It is verified.** A SHA-256 is published beside the file. A download that does not match, or a release with no checksum, installs nothing.
- **It never replaces your warehouse** unless you pass `--force`. Yours holds things a download cannot give back: your own history of RMD snapshots, your FTC complaint window, your record of which enforcement documents have been read.
- **It is a head start, not a dependency.** The checksum proves the file arrived intact, not what is in it. The contents are public bulk data, and every table is rebuilt from the publisher the next time you `sync` that dataset.

To publish your own — for a team, or an air-gapped network — run the workflow in a fork, or host the gzipped warehouse and its `.sha256` anywhere and set `warehouse.prebuilt_url`.

### The whole numbering plan, not only US geographic numbers

Two small NANPA files cover what the CO code files leave out:

- **`nanpa_npas`** is the area code database for every member of the plan. It is what says `+1 876` — which dials like a domestic call — is Jamaica, that 800 is toll-free and 900 premium-rate, and that an area code is not in service at all. The record carries `npa_country`, `npa_location`, `npa_service`, and `npa_in_service`.
- **`nanpa_5xx`** is the non-geographic codes (500, 521–529, 532, 533, 538, 542–544, 566, 577, 588). They are assigned a prefix at a time and appear in neither the CO code nor the block file; they carry machine-to-machine and forwarding services. They resolve to their holder with no rate centre, because they have none.

### Disposable numbers

Some sites publish phone numbers together with every text sent to them, so anybody can pass a text-message check without owning a phone. [iP.1 Networks](https://www.npmjs.com/package/@ip1sms/disposable-phone-numbers) collects those numbers and publishes the list with the day each was last seen. `sync` checks the download against the checksum published with it. The record carries `disposable_listed` and `disposable_last_seen`.

- **The day matters.** A number is dropped by a site and later issued to somebody else. `synthetic_identity_score` counts a number seen in the last 12 months (`scoring.disposable_recent_months`), which is about one in seven of them. An older sighting is on the record and not in the score.
- **Not being listed says nothing.** Most numbers rented for a verification never appear on a public site, so the score treats an absence as unmeasured rather than clean.
- **It is not a sign of abuse by itself**, so `fraud_score` leaves it out. These numbers receive texts; they rarely place calls.

### The FTC complaint corpus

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

## `import-coords` — Rate-centre coordinates

Neither NANPA bulk file carries coordinates, so a warehouse-served prefix has a rate-centre *name* and nothing to measure a distance against. Without them the geographic-inconsistency signal reports itself as an uncollected input rather than as clean.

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

## Form 499

`apps.fcc.gov` refuses automated clients, so `sync` reports `fcc_499` as failed and keeps whatever filers the database already holds. Save "Excel Dump of all 499 filings" from the [filer page](https://apps.fcc.gov/cgb/form499/499a.cfm) in a browser, then:

```bash
ratecenter sync --source fcc_499 --from-file RegistrationData.xlsx
```

Without it, a provider still resolves through the Robocall Mitigation Database, and `provider_related_filers` shows much of its corporate family, but its holding company and agent are not named. The published database includes it. If you run the workflow in a fork, attach the file to a release tagged `form-499` and the next build loads it.

## Sources asked about one number

In the order they run. The first four are answered from the database and send nothing; the rest are opt-in. Everything works without an API key.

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

## What a paid lookup costs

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

The default Twilio packages cost about $0.018 a number, so 1,000 numbers cost about $18 at Twilio, or $1.50 at Telnyx if all you need is the current carrier.

**A working key is not permission to use a feature.** Telnyx answers `403` with code `10038` when an account may not do lookups; a bad key gets `401`. Twilio approves `line_status` and `sim_swap` separately, and an account without them has the whole request rejected, so a denied package is dropped and the lookup tried again with the rest.

**Canadian numbers**: Line Type Intelligence on a CA number without separate NPAC approval returns Twilio error 60601. That is recorded per number in `sources_skipped` with the reason, and the remaining packages still run — it is not counted as a generic failure.

## Limits of the data

What it cannot tell you about a number is in the [README](../README.md#what-this-cannot-tell-you). These are about the sources.

- **Telcodata.us and RoboKiller** may refuse automated requests or change their pages. A failure is recorded in `sources_failed` and the rest of the lookup goes on.
- **NumVerify** free tier is HTTP only (not HTTPS).
- **Web search** results vary; business listing extraction uses heuristics.
- **LATA and rate-centre coordinates** are in neither NANPA bulk file. Both are
  filled by the opt-in `lcg_prefixes` crawl, or approximated for coordinates
  by `import-coords`. Without either, both are reported as uncollected rather
  than guessed.
- **`provider_enforcement` needs two RMD exports** before a disappearance can be
  detected. Until then it reports uncollected, never clean; `config` prints the
  snapshot count. Published orders fill the gap backwards.
- **Carriers are linked to FCC filings by name.** The numbering files identify a
  carrier by OCN and the FCC by FRN, and nobody publishes a crosswalk. Two names
  match only when they are the same apart from legal form, punctuation, and
  spacing, or when exactly one filer lists the carrier's name as another of its
  own (`provider_declared_name`). That reaches about 83% of assigned US blocks
  through the Robocall Mitigation Database alone. A company that files under a different name is left
  unresolved, and when several filers share a name the record gives the count in
  `provider_same_name_filers`. An enforcement basis reached through a name says so.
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
- **`www.fcc.gov` and `apps.fcc.gov` refuse automated clients** with 403, whatever they call themselves. `docs.fcc.gov`, `opendata.fcc.gov`, and the endpoint serving the Robocall Mitigation Database export answer normally. What is lost is the pages that list new enforcement orders: `discover-enforcement` walks document numbers instead, which finds new documents but cannot say that one was published.

## Data and its terms

Everything in the warehouse is published by its source for public use. Nothing is redistributed in this repository beyond small test fixtures; `sync` fetches each file from its publisher.

| Dataset | Publisher | Terms |
|---|---|---|
| Thousands-block and CO code assignments, area code database, 5XX codes | [NANPA](https://www.nanpa.com/reports) (administrator under FCC contract) | Public reports |
| Canadian CO code status | [Canadian Numbering Administrator](https://cnac.ca/co_codes/co_code_status.htm) | Published "for the general public"; see CNA terms of use |
| Robocall Mitigation Database, Form 499 filers, consumer complaints, enforcement orders | [FCC](https://www.fcc.gov/) | US Government works |
| Do Not Call complaints | [FTC](https://www.ftc.gov/policy-notices/open-government/data-sets/do-not-call-data) via api.data.gov | US Government work; complaints are unverified consumer reports |
| Prefix LATA, switch, and coordinates | [LocalCallingGuide](https://localcallingguide.com/) | A free community service: crawl it monthly at most |
| Disposable numbers | [iP.1 Networks AB](https://www.npmjs.com/package/@ip1sms/disposable-phone-numbers) | MIT licence; notice in [THIRD_PARTY.md](../THIRD_PARTY.md) |
| Place coordinates | [US Census gazetteer](https://www.census.gov/geographies/reference-files/time-series/geo/gazetteer-files.html) | US Government work |

A complaint is an allegation by a member of the public, not a finding; an enforcement order is a finding against a carrier, not against its customers. The tool reports what each source said and where it said it. See [using this lawfully](../README.md#using-this-lawfully).
