# Commands

Every command prints its options with `--help`. [Getting the database](data.md#building-the-database) comes first; everything here reads it.

## `enrich` — Core enrichment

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

# Compare each number with where somebody says they live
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

### Assigned is not current

The table's **Assigned to** column is the carrier that was first given the number. When a number has moved since, only a paid lookup knows: with `--source telnyx` or `twilio` the table gains a **Carrier now** column beside it, and the record has `current_carrier`, `current_spid_carrier`, and `ported`. The FCC counts [27.5% of assigned US numbers](https://docs.fcc.gov/public/attachments/DA-26-321A1.pdf) as ported at the end of 2024 (table 20).

### `--claimed-location`

Takes `lat,lon`, a ZIP, or a place name. Coordinates allow a distance check; "City, ST" allows a check of the state. ZIP and place-name distances need a local gazetteer (`scoring.gazetteer_path`; the US Census places file works). Nothing is geocoded over the network.

**People move and keep their number.** A number from another state is reported and is not enough to raise a band by itself. See [Scoring](scoring.md#common-facts-do-not-decide).

### `--watchlist`: numbers you already know about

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

## `investigate` — IOC correlation

Correlate a set of target numbers over the local warehouse: shared thousands block, shared OCN, shared carrier, shared corporate parent, carriers registered with one contact number, carriers with an FCC enforcement record, rate-center distribution, and provider entity resolution (OCN → RMD → Form 499).

```bash
ratecenter investigate -i target_numbers.txt -o report.json
```

A shared thousands block is the strongest link in the set. A block is 1,000 consecutive numbers given to one carrier in one place, so unrelated people rarely share one. How rarely depends on your list: a list drawn from one town, one employer, or one carrier's customers will share blocks for ordinary reasons, and a long enough list will do so by chance. Numbers bought together also land together. Treat it as a reason to look, and say in a report how the list was put together.

`enforcement_providers` lists each carrier named in an FCC order once, with every one of your numbers under it. It resolves carriers the same way `enrich` does, so a carrier that was removed and is gone from every current table is still found, and the two commands cannot disagree. An empty list with no orders loaded says so in `notes` rather than reading as clean.

`shared_registration` ties together carriers that look unrelated and register with the FCC under one contact number. Usually that is a corporate family: 107 Verizon companies give the same number. It is also how somebody who files again under a new name shows up. The warehouse keeps the contact number of a company after it leaves the Robocall Mitigation Database, so `provider_related_on_record` can say that a live filer shares its number with one that was removed. That history starts with your first sync. A shared lawyer or compliance firm looks the same, so it is reported and never scored.

The command runs entirely offline, and without a database it stops. `--allow-network` lets it ask online in that case only: it sends each number's first six digits to LocalCallingGuide and Telcodata, and twenty numbers from its thousands block to RoboKiller. What was sent is listed under `disclosures` in the report. Its scores are the ones `enrich` gives, complaints included.

## `graph` — Export an investigation as a graph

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

That last point matters for defensibility: an edge resolved through the name bridge says so, and an edge resolved through a direct FRN join says that instead. `callback_pair` edges run from a spoofed caller ID to the number the caller actually read out, drawn from the FCC complaint corpus — the one edge that points at a number somebody was asked to call, not at one shown on a screen.

Relationships are deduplicated: ten numbers in one block produce ten `assigned_to_block` edges but a single `block_operated_by` edge, so degree centrality means what it looks like.

## `verify-sample` — Selective paid verification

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

See [what a paid lookup costs](data.md#what-a-paid-lookup-costs).

## `deep-scan` — Exhaustive block scanning

RoboKiller has no public API: this reads its web pages. Check that its terms allow your use before you run it.

Scan every number in target thousands blocks (1000 per block) + neighbors via RoboKiller, then optionally Twilio-verify all hits. This sends thousands of full numbers to a third party, so without `--allow-network` it prints the plan and stops.

```bash
ratecenter deep-scan -i targets.txt                      # what it would send, and how long it takes
ratecenter deep-scan -i targets.txt -o scan.json --allow-network
ratecenter deep-scan -i targets.txt --no-neighbors --no-twilio --allow-network
```

## `config` — Show configuration

Display current config, cache status, and API key availability.

```bash
ratecenter config
ratecenter config -v  # verbose — show rate limits
```

## Disclosure log

Every enrichment records which third party saw which identifier and when, in a `disclosures` list on the output record:

```json
{"party": "telnyx", "identifier": "+12252240001", "identifier_type": "e164",
 "at": "2026-08-15T18:04:11Z", "purpose": "LRN dip", "cost_usd": 0.0015}
```

Warehouse joins never appear — they disclose nothing, so a fully offline run (the default) produces an empty list. `identifier_type` distinguishes a prefix lookup (`npa_nxx`, which transmits `212-867` and not the subject's number) from a full-number dip (`e164`). That distinction is what makes the output defensible in a case file.

A request that failed or found nothing is on the list too, since it still went out. One answered from the cache of an earlier request says so.

LocalCallingGuide and Telcodata are asked online only for a prefix the database does not hold, and only with `--allow-prefix-lookups`, `--allow-network`, or by name. `lata` needs the [`lcg_prefixes`](data.md#sync--build-the-local-warehouse) dataset, and `block_frn` only ever comes from Telcodata. Every enrichment records a `data_provenance` map showing whether each value came from a local join or a live fetch.
