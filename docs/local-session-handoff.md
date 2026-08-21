# Local session handoff

Written at the end of the remote session that produced commits through
`30d1146`. Read this first if you are picking the project up locally; it says
what is proven, what is assumed, and what to do about the difference.

## Repository state

- `master` and `claude/add-claude-md-context-x2g40r` point at the same commit.
- 20 commits, every one authored and committed by the repo owner. No AI
  co-author trailers, no employer references in the tree or in history.
- 485 tests pass; `ruff check src/ tests/` is clean.
- Python 3.11+. Install with `pip install -e '.[pdf,dev]'` — the `pdf` extra
  (pdfplumber) is only needed to read enforcement notices published as PDF.

**History was rewritten** during that session to fix authorship and remove an
employer reference from every historical tree. A local clone from before then
has commits that no longer exist. `git reset --hard origin/master` is the fix;
merging would resurrect them.

## What is verified, and what is not

The remote session ran behind an egress policy that blocked `fcc.gov`,
`docs.fcc.gov`, `reports.nanpa.com`, `localcallingguide.com`, and
`www2.census.gov`. Everything below was built against committed fixtures and
real files supplied by hand. Three things could not be exercised against a live
host and are the first thing to check locally.

### Verified against real data

| Thing | Evidence |
|---|---|
| NANPA bulk loaders | Real files: 1,419,940 blocks, 204,637 CO codes |
| FCC RMD loader | Real export: 11,345 filings |
| Rate-centre coordinates | Real Census gazetteers vs real CO codes: 78.2% of assigned prefixes |
| Enforcement extraction | Real order DA 25-694: 137 of 137 appendix entries, no false positives |
| Enforcement, cross-checked | Every provider DA 25-694 names is absent from the current RMD export |
| Escalation trail | 5 cease-and-desist recipients (2021–23) appear in the 2025 removal appendix |

### Unverified — check these first

1. **The LocalCallingGuide bulk crawl assumes `xmlprefix.php?npa=NNN` returns
   every prefix in the area code.** The per-prefix form is what the tool has
   always used; the NPA-only form is the assumption that makes a ~350-request
   crawl viable instead of ~205,000. If it is wrong, `sync --source
   lcg_prefixes` will return almost nothing and `bulk/lcg_prefixes.py` needs
   rethinking.

2. **Five of the six enforcement manifest URLs are untested.** `DA-25-694`
   parses (it is the committed fixture). `DA-25-737`, `DOC-414073`,
   `DA-24-1081`, `DA-24-1082`, and `DA-23-1047` have derived `.txt` URLs that
   were never fetched. A layout the parser does not understand raises with the
   document ID rather than importing garbage, so a failure is informative.

3. **The Census gazetteer URLs in `.github/workflows/refresh-telecom-data.yml`
   were never fetched.** The workflow falls back to the previous year if the
   current one 404s, but neither path has run.

## Do this first

```bash
git fetch origin && git reset --hard origin/master
pip install -e '.[pdf,dev]'
pytest tests/ -q && ruff check src/ tests/     # expect 485 passed, clean
```

Then the three checks, in order of how much rides on them:

```bash
# 1. LCG NPA-wide query. Expect a few hundred; 0 or 1 means the assumption is wrong.
curl -s "https://localcallingguide.com/xmlprefix.php?npa=201&blocks=1" | grep -c "<prefixdata>"

# 2. An untested enforcement notice.
curl -sO https://docs.fcc.gov/public/attachments/DA-25-737A1.txt
phonenum-osint import-enforcement DA-25-737A1.txt --document-id DA-25-737 -v

# 3. Gazetteer availability.
curl -sI https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2025_Gazetteer/2025_Gaz_place_national.zip | head -1
```

## Build the warehouse

```bash
phonenum-osint sync                          # ~30 min, government bulk files
phonenum-osint sync --source lcg_prefixes    # ~10 min, opt-in; LATA + real coordinates
phonenum-osint import-enforcement            # cease-and-desist list, no network
phonenum-osint sync --source fcc_enforcement -v
phonenum-osint config                        # confirm what loaded
```

If `lcg_prefixes` fails, fall back to the gazetteer path — it reaches 78.2% of
prefixes instead of ~100%:

```bash
curl -O https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2025_Gazetteer/2025_Gaz_place_national.zip
curl -O https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2025_Gazetteer/2025_Gaz_cousubs_national.zip
unzip -o '2025_Gaz_*.zip'
phonenum-osint import-coords 2025_Gaz_place_national.txt 2025_Gaz_cousubs_national.txt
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
3. **FTC DNC daily bulk files are not ingested.** They would add complaint
   velocity at corpus scale rather than per-number through the API.
4. **`sim_swap` results are stored but not scored.** SIM-swap recency is an
   account-takeover signal and neither current scorer is the right home for it.
5. **Enforcement notices before 2021** are not in the manifest. Add rows as you
   find them; the `.txt` URL derives from the document number.
6. **Four 2024 cease-and-desist notices name no recipient** in the FCC index
   link text and are deliberately absent from
   `data/fcc_cease_and_desist.csv` rather than guessed. The individual letters
   would name them.

## Ground rules that shaped the code

These are in `CLAUDE.md` and the code assumes them. Breaking one is a real
regression, not a style choice.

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
