# Capability gaps and what fills them

Findings from a source review on 2026-08-15, after Phases 1–2 landed. Each gap
is something the current data cannot answer; the fill is what would close it and
what it costs.

## 1. Rate-centre coordinates — the DPRK geographic signal

`rate_center_coords` comes only from LocalCallingGuide, one network call per
prefix. The NANPA bulk files carry rate-centre *names* but no coordinates, so a
warehouse-served prefix has none, and the geographic-inconsistency signal
reports itself missing.

| Option | Granularity | Cost | Notes |
|---|---|---|---|
| LocalCallingGuide XML | rate centre | free, network per prefix | what we use today; force it with `allow_local=False` |
| [djbelieny/geoinfo-dataset](https://github.com/djbelieny/geoinfo-dataset) | **NPA-NXX** | free, MIT | prefix-level lat/lon; community-maintained, provenance and update cadence unclear |
| [ravisorg/Area-Code-Geolocation-Database](https://github.com/ravisorg/Area-Code-Geolocation-Database) | NPA only | free, public domain | too coarse for a rate centre, but enough for "claims Denver, has a 718 number" |
| [US Census gazetteer](https://www.census.gov/geographies/reference-files/time-series/geo/gazetteer-files.html) | place name | free, authoritative | rate-centre names are mostly place names; fuzzy match, authoritative coordinates |
| NALENND / npanxxsource / Geografx | rate centre + V&H | commercial | the only sources with true rate-centre coordinates in bulk |

**Closed twice over.** The `lcg_prefixes` crawl (gap 2 below) carries the rate
centre's own coordinates, prefix-keyed, which is the real article and outranks
everything below. What follows is the fallback for anyone not running that
crawl, and it stands on its own.

**Closed offline, at 78.2% of assigned prefixes.** `phonenum-osint import-coords` loads coordinates the analyst
supplies into a `rate_center_coords` warehouse table, and `lookup_local` joins
against it, so a warehouse-served prefix now carries coordinates and the signal
scores offline. Two file shapes are accepted — prefix-keyed (NPA-NXX + lat/lon)
and place-keyed (a gazetteer place name matched against the rate-centre name on
a normalized key, so `Baton Rouge city` joins `BATONROUGE`). A prefix match wins
over a place match; files are additive, so a gazetteer and a prefix file can
both be loaded. Nothing is fetched and nothing is geocoded over the network.

Joining a Census place name to a NANPA rate centre needed three things beyond
a normalized key, measured against the real CO-code file (201,991 prefixes):

| Step | Rate centres | Prefixes |
|---|---|---|
| Single normalized key | 71.6% | 64.8% |
| + one key per designation-stripping step, + zone qualifiers stripped | 72.3% | 73.8% |
| + shipped LERG alias table (`data/rate_center_aliases.csv`) | 73.8% | 78.2% |

The first step's gap was a bug: stripping a designation word wherever it
appeared turned "Kansas City city" into KANSAS. The prefix-weighted number
moves far more than the rate-centre number because the unmatched names were
the largest metros — NWYRCYZN01 alone carries 2,217 prefixes.

What remains unmatched is LERG shorthand too squeezed for any rule
(HSTNSUBURB, OKLD MN-PD), plus NANPA's own XXXXXXXXXX placeholder rows, which
have no rate centre to find. Commercial NPA-NXX databases carry true
rate-centre coordinates and would take this to 100%.

Alongside it: a `state_mismatch` signal that needs no coordinates at all, plus
an optional analyst-supplied gazetteer (`scoring.gazetteer_path`) for resolving
the *claimed* side of the comparison from a ZIP or place name.

## 2. LATA — closed

Not published in either NANPA bulk file, and in bulk from LERG (iconectiv) only
for money. The `lcg_prefixes` dataset closes it: LocalCallingGuide publishes
LATA for every prefix through the same query interface the per-prefix source
already used, and crawling it **by area code** rather than by prefix turns
~205,000 requests into ~350. `switch_clli` and `ilec_ocn` come along with it.

The crawl is opt-in (`--source lcg_prefixes`), sequential, delayed between
requests, and robots-checked, because LCG is a free community service and the
data changes slowly enough that monthly is generous. Without it the
`investigate` report still declares the LATA distribution empty rather than
faking it.

## 3. OCN → FRN bridge

No free direct mapping exists. NECA assigns OCNs and does not publish a full
OCN↔FRN crosswalk; Form 499 carries FRN/CORESID but no OCN; the RMD export
carries FRN but no OCN.

- [NECA company codes](https://www.neca.org/business-solutions/company-codes) — the assigning authority
- [FCC rural/nonrural OCN lists](https://www.fcc.gov/document/new-neca-ocn-lists-rural-call-completion-reporting-available) — free, OCN + company name; would improve the *name* bridge, not give FRN

Current state: the normalized-name bridge resolves 45% of OCNs against the RMD,
64% against Form 499, and 79% either way. A real crosswalk would take that to
~100% and make `provider_resolution` say `frn` instead of `ocn_name`.

## 4. `provider_enforcement` — closed

The RMD export has no government-action column, and the enforcement record,
though fully public, is not machine-readable:

- [FCC "Robocall Facilitators Must Cease and Desist"](https://www.fcc.gov/robocall-facilitators-must-cease-and-desist) — named companies, HTML
- FCC Enforcement Bureau removal orders — e.g. [1,203 providers removed](https://www.fcc.gov/document/fcc-removes-additional-providers-robocall-mitigation-database) and [185 companies blocked](https://www.fcc.gov/document/fcc-orders-blocking-all-traffic-185-companies), published as PDF appendices
- USTelecom ITG non-responsive provider list — published, no API

**Filled by disappearance instead.** A provider the FCC removes stops appearing
in the export, so every `fcc_rmd` load records which FRNs were present
(`rmd_snapshots`, `rmd_presence`, `rmd_provider_identity`) and consecutive
exports are diffed. No PDF parsing, and no fuzzy name matching — the join is on
FRN, which sidesteps the weakness that makes the OCN→FRN bridge only 79%
reliable.

Three constraints keep it honest:

- **Two exports minimum.** One observation cannot show a disappearance, so
  `provider_enforcement` stays `None` until a second export lands. Unmeasured
  must not read as clean, and `config` prints the snapshot count.
- **A removed provider still resolves.** It is absent from `rmd_filings`
  entirely, so `resolve_provider` falls back to retained identity and reports
  `provider_resolution: "rmd_history"`.
- **The basis is an observation, not a verdict.** Removal follows an FCC order
  but can also reflect a re-filing, merger, or exit, so
  `provider_enforcement_basis` records what was seen and the analyst draws the
  conclusion.

Verified against the real 11,345-filing export: 40 simulated removals detected
exactly, no false positives, still-listed providers correctly `False`. Storage
is one row per listed FRN per export, ~11k rows a month.

**The appendices themselves are now read too** (`import-enforcement`), which
adds what disappearance cannot: actions from before the first snapshot, and
attribution to a dated document rather than an inference. A published order
outranks a disappearance in `provider_enforcement`.

Extraction from prose documents is noisy, so the design assumes it. Two
extractors merge per page (ruled tables; lines, for numbered lists and
whitespace columns), every row keeps its page and source line, boilerplate is
rejected by whole-line deny-list, and an extraction below the count the notice
states is a hard failure rather than a short list — a silently empty appendix
would read as "no providers were sanctioned".

Two subtleties worth recording, both found by testing at scale rather than by
reading the code:

- Running both extractors doubled every row on ruled tables, because line
  extraction reads the index column into the name and table extraction does
  not. Deduplication is by FRN where present, and the index is stripped during
  extraction instead.
- Stripping a leading number to reconcile them collapsed every company whose
  name begins with one: "301 Communications" and "302 Communications" became
  the same provider. An index is now identified by stepping up in ones, which
  no real set of numeric company names does.

Two corrections after reading real documents rather than reasoning about them:

- **The URL *is* derivable.** Every FCC document publishes a plain-text
  rendering at `docs.fcc.gov/public/attachments/<DOCUMENT_ID>A1.txt`. The
  manifest leaves `url` blank and derives it, and text is preferred over the
  PDF everywhere -- no layout to reconstruct, no `pdfplumber` dependency.
- **The identifier is an RMD filing ID, not an FRN.** DA 25-694's appendix is
  `RMD0007721 Voltexeo`, and carries no FRN at all. That ID joins directly to
  `rmd_filings.filing_id`, so it is an exact key rather than a name bridge --
  better than what the earlier design assumed it would get. Matching is tried
  RMD ID, then FRN, then company name, and each row records which hit.

Validated against DA 25-694 (committed as a fixture): 137 of 137 appendix
entries extracted, including three that carry an ID and no company name, with
no false positives. That document also exposed a failure mode synthetic
fixtures could not: FCC orders number their *paragraphs*, so
"1. By this Order, the Enforcement Bureau..." has the same shape as a numbered
provider entry. Grammar separates them -- prose leans on lowercase function
words, a company name does not.

The cease-and-desist letters are shipped as a reviewed transcription
(`data/fcc_cease_and_desist.csv`): 36 recipients across 15 notices, 2021-2024.
The FCC's index of them is an HTML page whose link text names each recipient,
and mining company names out of headlines automatically would produce guesses,
so the names were copied by hand and the source page recorded. Four 2024
notices name no recipient in their link text and are absent rather than
invented. Those letters carry no RMD filing ID and no FRN, so they match on
company name only, and every row reports that.

Two independent confirmations the approach is sound:

- Every provider named in DA 25-694's Appendix A is absent from the current RMD
  export, which is exactly what the order says should have happened.
- Five companies that received a cease-and-desist letter between 2021 and 2023
  -- Urth Access, Vultik, One Eye, Solid Double, CallWin -- appear in that same
  2025 removal appendix. Two sources compiled independently, agreeing on which
  providers escalated.

## 5. Complaint corpora — closed this session

The FCC unwanted-calls dataset ([`vakf-fz8e`](https://opendata.fcc.gov/Consumer/Consumer-Complaints-Data-Unwanted-Calls/vakf-fz8e),
~1.8M rows, nightly, USGOV_WORKS) is now ingested as `fcc_complaints`. It
carries both `caller_id_number` and `advertiser_business_phone_number`, which
supply two signals that were previously unfillable:

- **block complaint density** — distinct complained-about numbers per thousands block
- **spoofing indicator** — appears as a Caller ID number but never as a callback number

The FTC DNC daily bulk files remain un-ingested; they would add complaint
velocity at corpus scale rather than per-number via the API.

## 6. `line_status` / `sim_swap` — closed

`twilio_lookup.py` now requests `line_status` and `sim_swap` alongside
`line_type_intelligence` and `caller_name`, and the package list is configurable
under `[sources.twilio]`. The `line_inactive` absence signal is live.

Both new packages are entitlement-gated: an un-approved account has the *whole*
request rejected (error 60601 is the one Canadian numbers return without NPAC
approval), so a denied package is dropped and the lookup retried with the rest
rather than losing carrier and CNAM as collateral. Each record reports which
packages actually returned data.

`sim_swap` results are stored (`sim_swap_last_date`, `sim_swap_period`,
`sim_swap_in_period`) but not yet scored — SIM-swap recency is an
account-takeover signal and neither current scorer is the right home for it.

Still unrequested: `sms_pumping_risk` (free for North American numbers) and
`identity_match` (~$0.10, case-by-case).

`sms_pumping_risk` is now requested as well (free in North America).
`identity_match` (~$0.10) remains opt-in.

Cost: the flat `cost_per_lookup = 0.04` is gone. Cost is computed per package
from `sources.twilio.package_costs`, and Twilio publishes no flat rate for
`line_status` or `sim_swap`, so those are named as unpriced rather than counted
as free.

## 7. Paid-tier coverage — closed

`telnyx.py` adds LRN-only dips at ~$0.0015: the switch actually serving the
number today, plus a ported flag and the current SPID. Porting away from the
original block assignee is the discrepancy the warehouse cannot see on its own,
and this is the cheapest paid tier in the stack.

`freecnam.py` adds a free community CNAM dip, tried before any paid CNAM. A hit
drops `caller_name` from the Twilio request, saving ~$0.01 per number. It is
rate limited harder than anything else and never fails an enrichment.

## 8. Code-level findings from the review — closed

All four remaining items from Part 5 of the research doc are fixed:

- `ftc_dnc` used `lstrip("+1")`, which strips a character *set*: `'+11115551212'` became `'5551212'`. Now `removeprefix`, with a test that pins the old behaviour.
- `scan_thousands_block` stopped on the first blocked response and returned a
  list indistinguishable from a complete scan. It now returns
  `(hits, coverage)`, and the report carries the coverage.
- `enrich_batch` appended from concurrent tasks, so output order varied between
  runs. Results are preallocated by index; order matches input.
- `enrich_batch` built its own client instead of `create_client()`.

The remaining three from that section are now closed too:

- IPQS and FTC cached the *parsed* dict, so a parser change served stale shapes
  for the full TTL. Both now cache the raw response under a parser-versioned
  key (`ipqs:v{PARSER_VERSION}:...`), so bumping the version invalidates it.
- `telcodata._normalize_type()` mapped unknown carrier types to `None`, which
  is exactly the silent-drop this repo treats as a bug. It now logs the
  unmapped value and returns it uppercased; `block_type` widened from a
  `Literal` to `str | None` to hold it.
- `parse_phone` rejected on `is_valid_number`, but block scanning deliberately
  probes unassigned ranges. It takes `strict=` now, and `deep-scan` passes
  `strict=False` while every other caller keeps the strict default.

## Environment note

`reports.nanpa.com`, `www.fcc.gov`, `apps.fcc.gov`, and `opendata.fcc.gov` are
all blocked by the egress policy in the development sandbox. The bulk loaders
are written and tested against the real published files, but `sync` has to run
somewhere with outbound access to those hosts.
