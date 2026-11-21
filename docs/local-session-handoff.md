# Local session handoff

> Historical: written in August 2026, before the rename from `phonenum-osint`
> and before 0.4.0 and 0.5.0. `CHANGELOG.md` has what changed since.

Written at the end of the remote session that produced commits through
`30d1146`. Read this first if you are picking the project up locally; it says
what is proven, what is assumed, and what to do about the difference.

## Repository state

- Every commit authored and committed by the repo owner. No AI co-author
  trailers.
- 530 tests pass; `ruff check src/ tests/` is clean.
- Python 3.11+. Install with `pip install -e '.[pdf,dev]'` — the `pdf` extra
  (pdfplumber) is only needed to read enforcement notices published as PDF.

**History was rewritten** during that session to fix authorship. A local clone
from before then has commits that no longer exist. `git reset --hard
origin/master` is the fix; merging would resurrect them.

## What is verified, and what is not

The remote session ran behind an egress policy that blocked `fcc.gov`,
`docs.fcc.gov`, `reports.nanpa.com`, `localcallingguide.com`, and
`www2.census.gov`. Everything was built against committed fixtures and real
files supplied by hand. **All of it has since been run with real access, on
21 August 2026**, and what that found is below.

### Verified against real data

| Thing | Evidence |
|---|---|
| NANPA bulk loaders | Live sync: 1,420,515 blocks, 204,685 CO codes |
| FCC RMD loader | Live export: 11,363 filings, 14,535 FRN links |
| FCC complaint corpus | Live: 1,812,688 rows, 992,122 with a usable caller ID |
| Form 499 | Live: 20,670 filers |
| LCG bulk crawl | Live: 455 area codes, 231,354 prefixes, every one with a LATA |
| Rate-centre coordinates | **99.9% of in-service prefixes** (196,987 of 197,223) |
| Enforcement extraction | DA 25-694: 137 of 137. DA 25-737: 1,190 of 1,190 |
| Enforcement, cross-checked | Every provider DA 25-694 names is absent from the current RMD export |
| Escalation trail | 5 cease-and-desist recipients (2021–23) appear in the 2025 removal appendix |
| Census gazetteer URLs | 2026 is a real 404; 2025 serves both files, and they unzip |

### What the three unverified assumptions turned out to be

1. **The LCG NPA-wide query holds.** `xmlprefix.php?npa=201` returns 3.2 MB
   covering all 779 prefixes in 1.5 seconds, each with LATA and coordinates.
   The ~350-request crawl is viable exactly as designed.

   Two things the fixtures could not show. `blocks=1` is a no-op -- the
   response carries a row per thousands block either way, 5,505 records for
   201's 779 prefixes -- and 432 of those prefixes have blocks held by
   different carriers, so storing them all made `lookup_lcg` return an
   arbitrary carrier. Only the prefix-level row is stored now.

   And the crawl was reading eight of the index's nine pages, so 65 area
   codes from 901 up were never requested: 28,686 assigned prefixes, which is
   why coverage first measured 83.2% rather than 99.9%.

2. **The URL rule holds; the manifest did not.** All six documents answered
   as text at the derived address, and DA 25-737 parsed with no code change.
   But three of the six entries named documents with no provider list -- two
   are Satellite Licensing notices, one a press release -- and a fourth names
   a single provider in prose. All four are dropped, with the reason recorded
   in the manifest. The parser refusing them is what surfaced it.

   Nine body-text lines were being extracted as providers across the two real
   orders (`Id.`, `See 47 CFR § 64.6305(g).`, numbered order paragraphs).
   Fixed, with the real documents committed as fixtures so prose is part of
   what the tests see.

3. **The gazetteer URLs resolve on the fallback branch.** The current year
   404s, the previous year serves both files. That is the branch that runs.

### Found while running the sequence, not on the list

- **`ratecenter config` crashed unconditionally.** It called a method
  that does not exist. No test invoked the command, so a full green run said
  nothing about it.
- **`fcc_rmd` could not download at all.** It resolved its link from
  `www.fcc.gov`, which answers automated clients with 403 whatever
  User-Agent they send. It now uses the FCC ServiceNow endpoint the page's
  own download link points at, and `sync --from-file` loads a hand-saved copy
  when a publisher refuses automation.
- **`sync --source fcc_enforcement` was not a valid source.** The module
  implemented the whole dataset protocol but was never registered, so the
  command this document told you to run answered "unknown source".
- **`switch_clli` and `ilec_ocn` never reached the output.** The crawl stored
  them and `lookup_lcg` returned them, but `PhoneEnrichment` had no field for
  either, so pydantic discarded them on the way into the model and the
  enricher never copied them across either. Both are on the record now, with
  the same provenance as `lata`.

## Build the warehouse

```bash
ratecenter sync                          # ~3 min, government bulk files
ratecenter sync --source lcg_prefixes    # ~16 min, opt-in; LATA + real coordinates
ratecenter sync --source fcc_enforcement -v   # published orders + letter list
ratecenter config                        # confirm what loaded
```

Measured end to end on 21 August 2026: 399 MB of warehouse, and the two long
steps are the 1.8M-row complaint corpus (143s) and the LCG crawl (937s). The
government bulk step is minutes, not the half hour first estimated.

`import-enforcement` with no arguments loads only the shipped
cease-and-desist list; `sync --source fcc_enforcement` loads that *and* the
published orders, so it is the one to run.

If `lcg_prefixes` fails, fall back to the gazetteer path. It reaches 78.2% of
prefixes where the crawl reaches 99.9% of the in-service ones, and the two are
additive -- a prefix-keyed coordinate wins over a place-name match:

```bash
curl -O https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2025_Gazetteer/2025_Gaz_place_national.zip
curl -O https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2025_Gazetteer/2025_Gaz_cousubs_national.zip
unzip -o '2025_Gaz_*.zip'
ratecenter import-coords 2025_Gaz_place_national.txt 2025_Gaz_cousubs_national.txt
```

## Known open work, roughly by value

1. **`provider_enforcement` needs a second RMD snapshot.** It reports itself
   uncollected until two exports have been observed. Sync `fcc_rmd` monthly;
   `rmd-changes` shows what moved. Nothing to build — it fills itself in.
2. **OCN → FRN bridge resolves 79%** via normalized company name (45% against
   the RMD, 64% against Form 499). A real crosswalk would take it to ~100% and
   make `provider_resolution` report `frn` instead of `ocn_name`. NECA assigns
   OCNs and publishes no full crosswalk; the FCC rural/nonrural OCN lists would
   improve the *name* bridge but not give FRNs.
3. **The FTC corpus is ingested through the API, not the daily files**
   (`sync --source ftc_complaints`). It is a window that grows with each sync;
   the daily CSVs would give full history, but their host refuses automated
   clients.
4. **Enforcement notices before 2021** are not in the manifest.
   `discover-enforcement --year 2020` and earlier will walk them; the `.txt`
   URL derives from the document number.
5. **Four 2024 cease-and-desist notices name no recipient** in the FCC index
   link text and are deliberately absent from
   `data/fcc_cease_and_desist.csv` rather than guessed. The letters themselves
   do name them, and `discover-enforcement --classify llm` is the path to
   reading them: the index was the problem, not the prose.

## Ground rules that shaped the code

These are in `CONTRIBUTING.md` and the code assumes them. Breaking one is a
real regression, not a style choice.

- **Offline by default.** `enrich` runs local joins only; anything that
  transmits the subject's number is opt-in behind `--allow-network` or by being
  named in `--source`. Prefix-level lookups stay on: NPA-NXX is shared with up
  to ten thousand subscribers and is not the subject's identifier.
- **Every disclosure is recorded** per number, with which third party saw which
  identifier and when.
- **Unmeasured is not clean.** Two scorers share one record and report
  `missing_inputs` separately from a low score. A DPRK number is scored on
  *absence*, so "clean" and "never checked" must stay distinguishable.
- **Fail loudly on unparseable data.** A short extraction, an unmapped column,
  or an unknown enum is logged or raised, never silently dropped.
- **Tests never hit the network.** respx for HTTP, committed fixtures for bulk
  files, truncated to a few hundred rows.
- **Attribution.** No AI co-author trailers, footers, or references in commits,
  PR bodies, code comments, or docs.
