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

**Measured on a full crawl, 21 August 2026:** 231,354 prefixes, of which
196,987 of the 197,223 in-service prefixes in the CO code file carry a
coordinate -- **99.9%**. Against every prefix NANPA lists, assigned or not,
it is 96.7%; the 6,655 with no coordinate are 6,405 unassigned codes and 250
in `AS` status, which LCG does not publish because there is nothing to
publish. The gazetteer path below reaches 78.2% and is what to run when the
crawl is not.

The first crawl returned 83.2%, and the missing 16.8% was not a data gap: the
area-code index is paginated by leading digit and the crawl read eight of its
nine pages, so 65 area codes from 901 up -- 903, 909, 917, 919, 972 among
them, 28,686 assigned prefixes -- were never requested. A section number past
the end wraps to the first page rather than erroring, so nothing complained.

**Closed offline, at 78.2% of assigned prefixes.** `ratecenter import-coords` loads coordinates the analyst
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
~205,000 requests into ~350. `switch_clli` and `ilec_ocn` come along with it,
and all three are fields on the record -- the first two were being collected,
stored and then dropped for want of somewhere to put them.

The crawl is opt-in (`--source lcg_prefixes`), sequential, delayed between
requests, and robots-checked, because LCG is a free community service and the
data changes slowly enough that monthly is generous. Without it the
`investigate` report still declares the LATA distribution empty rather than
faking it.

**Confirmed against the live endpoint.** An NPA-only query returns every
prefix in the area code: NPA 201 answers in 1.5 seconds with 3.2 MB covering
779 prefixes, each carrying LATA and coordinates. A full crawl is 455 requests
and about fifteen minutes, and all 231,354 prefixes it returns carry a LATA.

Two things the fixture could not have shown. The response also contains a row
per thousands block, whether or not `blocks=1` is asked for -- 5,505 records
for NPA 201's 779 prefixes -- and 432 of those prefixes have blocks held by
different carriers, so storing block rows alongside prefix rows left a prefix
lookup choosing arbitrarily between contradictory carriers. Only the
prefix-level row is stored now; block-level assignment comes from the NANPA
block file, which is the authority for it.

## 3. OCN → FRN bridge

No free direct mapping exists. NECA assigns OCNs and does not publish a full
OCN↔FRN crosswalk; Form 499 carries FRN/CORESID but no OCN; the RMD export
carries FRN but no OCN.

- [NECA company codes](https://www.neca.org/business-solutions/company-codes) — the assigning authority
- [FCC rural/nonrural OCN lists](https://www.fcc.gov/document/new-neca-ocn-lists-rural-call-completion-reporting-available) — free, OCN + company name; would improve the *name* bridge, not give FRN

Current state: the normalized-name bridge resolves 45% of OCNs against the RMD,
64% against Form 499, and 79% either way. A real crosswalk would take that to
~100% and make `provider_resolution` say `frn` instead of `ocn_name`.

**The name rule was tightened in December 2026**, and the figures around it
predate that. It used to ignore industry words, so "Communications Corp. of
Indiana" and "Indiana Telephone Company" were one company and the first carried
the second's removal order. Of 26 carriers flagged for enforcement in the
published warehouse, 16 were flagged through a name that was not theirs. Names
now have to match apart from legal form, punctuation, and spacing. Against the
Robocall Mitigation Database that reaches 1,051 carriers and 80.4% of assigned
blocks, where the old rule reached 1,069 and 80.8%. Adding the other names each
filer declares for itself brings it to 1,120 and 83.2%, on the filers' own word.

**Holding companies without Form 499**, looked at in December 2026. The FCC's
broadband deployment data carries FRN and holding company, but it stops at June
2021 and its 75 million rows cannot be summarised through the portal in any
reasonable time. The contact number on each robocall filing serves instead: 532
numbers are shared by 1,949 companies, and the largest groups are Verizon,
Windstream, TDS and Lumen.

Measured against the full live warehouse on 22 August 2026: **1,626 of 2,132
distinct OCNs (76%)** bridge to a corporate identity, and **1,213,095 of
1,442,848 block assignments (84%)** — the block-weighted figure is the one an
investigation actually meets, because the OCNs that fail to bridge are mostly
small holders of few blocks.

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
entries extracted, including three that carry an ID and no company name. That document also exposed a failure mode synthetic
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

**Read live, 21 August 2026, and three things came back.**

*The URL rule holds.* All six documents the manifest then listed answered at
`docs.fcc.gov/public/attachments/<ID>A1.txt` as plain text.

*A second real order parses with no code change.* DA 25-737, the 25 August
2025 removal, yields 1,190 rows from 1,190 RMD filing IDs.

*Three of six manifest entries named documents with no provider list*, and
each failed loudly rather than importing anything. DA 24-1082 and DA 23-1047
are Satellite Licensing Division public notices -- SpaceX and Intelsat,
SES Americom and Maxar -- which is what those document numbers actually are;
had extraction been tolerant, satellite licensees would be enforcement
records now. DOC-414073 is a press release, and DA 24-1081 names one provider
in prose and is already carried in the cease-and-desist list. All four were
dropped, and the manifest records why so they are not added back.

The extractor did produce nine false positives across the two real orders,
all of them body text with no identifier: `Id.`, `See id.`,
`See 47 CFR § 64.6305(g).`, `Sixth Caller ID Authentication Order, supra note
5, at 2604, para. 60.`, and numbered paragraphs like `Under the amended rule,
voice service providers, gateway providers, and non-gateway`. The grammar
test meant to catch them was case sensitive, so a capitalised first word
slipped past, and a citation carries no function words at all. Citation
vocabulary, sentence boundaries and comma-heavy long lines are now rejected
too, with the reason logged; a row carrying an RMD ID or FRN is exempt,
because an exact key settles what grammar cannot. The published documents now
give 137 and 1,190 rows, all identified, none unattributed.

One number does not reconcile and is recorded rather than resolved: DA 25-737
and the 25 August press release both describe the 6 August action as removing
185 providers, while DA 25-694's Appendix A lists 137 entries in the `.txt`
and in the PDF alike.

**Discovery, added afterwards.** Everything above depends on somebody noticing
that a document exists and adding it to the manifest. There is no feed to
watch: the FCC pages listing new releases answer an automated client with 403.

Document numbers are the way in. They run sequentially within a year and each
one publishes at a derivable address, so `discover-enforcement` walks upward
from the last number already seen. A number that was never released answers
200 with a short HTML stub rather than 404 -- recognised by shape, because
reading it as a document would file an error page as an enforcement order.
Live against 2025: twelve numbers from DA-25-690 returned nine documents, two
mentioning robocalls, one of them DA 25-694.

The keyword pass that decides what is worth reading is free and
over-inclusive: on that same run it also flagged a broadcast licensing order
whose only connection was a citation to a cease-and-desist case. Resolving
that is what classification is for, and it is opt-in behind `--classify llm`.

**Why a model, when the earlier answer was that automation would produce
guesses.** That objection was about the FCC's index page, where the only
evidence is anchor text like "Vultik Letter" and four 2024 entries name nobody
at all. It does not transfer to the letters themselves, where the recipient is
named in the opening sentence with a date and a file number. The appendix
tables stay deterministic -- an exact RMD filing ID beats any reading of prose
-- and a model is asked only for what no table extractor can reach: what a
document is, and who a prose notice names. Every such row keeps the sentence
that named it, is marked `llm` rather than `appendix`, and is discarded if
that sentence is not in the document.

## 5. Complaint corpora — closed

The FCC unwanted-calls dataset ([`vakf-fz8e`](https://opendata.fcc.gov/Consumer/Consumer-Complaints-Data-Unwanted-Calls/vakf-fz8e),
~1.8M rows, nightly, USGOV_WORKS) is now ingested as `fcc_complaints`. It
carries both `caller_id_number` and `advertiser_business_phone_number`, which
supply two signals that were previously unfillable:

- **block complaint density** — distinct complained-about numbers per thousands block
- **spoofing indicator** — appears as a Caller ID number but never as a callback number

**The FTC corpus is ingested as of 0.5.0**, and the reason it had to be is
worse than the gap recorded here. The per-number FTC lookup never worked: the
API accepts a `phone_number` parameter and ignores it, so every lookup
reported a page of unrelated complaints as the subject's count. `ftc_complaints`
pulls the corpus by date into the warehouse and the count is a local join.
The API also returns nearly every complaint twice under two ids, so records are
compared by content and kept once.

The daily CSV files remain unread. `www.ftc.gov` refuses automated clients the
way `www.fcc.gov` does, so the API -- 50 complaints a request -- is the only
route, and the corpus is a window that grows with each sync rather than the
full history.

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
`sim_swap_in_period`) and scored: `sim_swap_recent` is a fraud signal, true
when the carrier reports a swap inside the queried window or within
`scoring.sim_swap_recent_days`. It sits with fraud rather than with synthetic
identity because a swap is an account-takeover tell — evidence of interference
with a real line, not of a line built to look new. When the package returns
nothing, the signal reports `missing_inputs` rather than a clean zero.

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

A free community caller-name source, freecnam.org, was here until 0.5.0. By
December 2026 it answered every request with `402 Payment Required`, so all it
did was send numbers to a site that no longer replied. It was removed, and
caller name comes from Twilio only.

## 8. Code-level findings from the review — closed

Findings from a code review in August 2026, all fixed:

- `ftc_dnc` used `lstrip("+1")`, which strips a character *set*: `'+11115551212'` became `'5551212'`. Now `removeprefix`, with a test that pins the old behaviour.
- `scan_thousands_block` stopped on the first blocked response and returned a
  list indistinguishable from a complete scan. It now returns
  `(hits, coverage)`, and the report carries the coverage.
- `enrich_batch` appended from concurrent tasks, so output order varied between
  runs. Results are preallocated by index; order matches input.
- `enrich_batch` built its own client instead of `create_client()`.

And three more:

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

The loaders were first written against saved copies of the publishers' files. A
full sync has since run against the publishers themselves, and one host turned
out to be a problem that the copies had hidden.

**`www.fcc.gov` refuses automated clients.** It answers httpx and curl alike
with 403 whatever User-Agent is sent -- bot protection in front of the site,
not a block on this network. `fcc_rmd` resolved its download link by scraping
a page there, so the first live sync failed at the first step while the
parser had been proven against a hand-supplied export. The database itself is
hosted on the FCC's ServiceNow instance, which serves the CSV to an ordinary
client, and that endpoint is what the welcome page's own download link points
at. `sync --from-file` exists for the next publisher that does this.

Reachable without trouble: `reports.nanpa.com`, `docs.fcc.gov`,
`apps.fcc.gov`, `opendata.fcc.gov`, `fccprod.servicenowservices.com`,
`localcallingguide.com`, `www2.census.gov`.

The Census gazetteer, which the refresh workflow fetches by year with a
fallback to the previous one, resolves on the fallback: the 2026 directory is
a genuine 404 and 2025 serves both the place and county-subdivision files.

## 9. Beyond US geographic numbers — closed in 0.4.0 and 0.5.0

Measured on a full live sync, 20 November 2026 (412 MB of warehouse, 98 MB
gzipped): the NANPA CO code and block files contain no Canadian prefix and no
5XX code at all. Of 46,400 CNAC codes and 30,400 5XX codes, none appears in
`co_codes` or `blocks`, so before these datasets a Canadian or non-geographic
number resolved to nothing locally.

- `cnac_cocodes` — Canadian CO codes from the Canadian Numbering Administrator.
- `nanpa_5xx` — the non-geographic codes.
- `nanpa_npas` — the area code database for the whole plan. Every NPA in the
  CO code file is present in it and in service, which is the cross-check that
  the two NANPA files agree.

Still open: the Caribbean and Pacific members of the plan. NANPA publishes
their area codes and nothing below that, so `npa_country` is the whole local
answer for them.

## 10. Looked at and left out

- **STI-PA authorized provider list** (STIR/SHAKEN): an HTML list of company
  names with no identifier and no download. It could only ever join by name,
  and `provider_stir_shaken` already comes from each provider's own RMD filing.
- **Toll-free ownership** (RespOrg): Somos sells it; there is no free bulk file.
- **NANPA Part 3 disconnects**: about 130 upcoming code disconnects. Real, but
  too small to change an answer.
- **Reassigned Numbers Database**: per-query, paid, and its terms are aimed at
  callers checking their own lists.
