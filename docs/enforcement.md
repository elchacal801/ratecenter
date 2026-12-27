# FCC enforcement records

## Where `provider_enforcement` gets its basis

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

## `rmd-changes` — Enforcement by disappearance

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

## `discover-enforcement` — Finding orders nobody told you about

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

### What the model does, and what it is not allowed to do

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

## `import-enforcement` — FCC orders from their PDF appendices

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
