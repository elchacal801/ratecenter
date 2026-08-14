# phonenum-osint: Research Findings & Upgrade Path

**Repo reviewed:** `elchacal801/phonenum-osint` @ v0.2.0 (3,392 LOC, 9 sources)
**Reviewed:** 2026-08-14
**Target use:** fraud investigations + DPRK IT worker detection

---

## Verdict

The tool is well-built for what it is: a per-number enrichment CLI. Clean async pipeline, graceful degradation, sane caching, real tests. It's already deeper than most of what's on GitHub under `osint-phonenumbers` — the majority of those are libphonenumber wrappers with ASCII art.

But it's the wrong *shape* for the two jobs you want it to do.

Enrichment answers "what is this number?" Investigation answers "**which of these numbers are the same operation?**" — and that is a join problem, not a lookup problem. Right now `investigate` approximates joins with Python dicts over data you fetched one number at a time, over the network, from sources that can rate-limit or CAPTCHA you mid-run. Every correlation you can compute is bounded by what you happened to fetch.

The fix is to stop treating authoritative telecom data as something you query and start treating it as something you *hold*. Nearly all of it is free bulk download. Once it's local, the correlation questions become SQL, they're instant, they're reproducible, and — importantly for your day job — they leak nothing.

Three structural changes, in order of payoff:

1. **Bulk-first data layer.** Replace scraped per-prefix lookups with local NANPA/FCC bulk files in DuckDB.
2. **Entity resolution on OCN/FRN.** You already collect `block_ocn` and `block_frn` and do nothing with them. They join to FCC datasets that name the corporate entity, its parents, its officers, and whether it's under government investigation.
3. **Two scoring models, not one.** Fraud and DPRK want *opposite* signals from the same fields. One `fraud_score` can't serve both.

---

## Part 1 — The architecture change

### The problem with the current shape

```
for each number:
    → LCG (network, 30d cache)
    → Telcodata scrape (network, fragile, robots-gated)
    → FTC API (network, per-number)
    → NumVerify (network, 100/mo quota)
    → IPQS (network, 5k/mo quota)
    → Twilio (network, paid)
    → RoboKiller scrape (network, CAPTCHAs)
    → DuckDuckGo scrape (network, varies)
```

Eight of nine sources are network calls. On a 400-number target list that's thousands of requests, three of them against sources that actively don't want to be scraped. `deep-scan` is worse — it enumerates whole thousands-blocks through RoboKiller, and `scan_thousands_block` breaks out of the loop entirely on the first block/failure, so a partial scan looks identical to a clean one in the output.

### The replacement

Three of your nine sources (LCG, Telcodata, and most of what FTC gives you) are re-derivable from bulk files that are free, authoritative, and updated on a schedule. Download them once a month; join locally forever.

**DuckDB is the right substrate.** Single file, no server, reads CSV/Parquet/Excel natively, can query remote files without downloading them, and does the columnar joins you need. It replaces `diskcache` for everything except live API responses.

```python
import duckdb

con = duckdb.connect("~/.phonenum-osint/telecom.duckdb")

# NANPA thousands-block assignments — every block in the country
con.execute("""
  CREATE OR REPLACE TABLE blocks AS
  SELECT * FROM read_csv_auto('nanpa/ThousandsBlockAssignment_All_Augmented.txt')
""")

# FCC Robocall Mitigation Database
con.execute("""
  CREATE OR REPLACE TABLE rmd AS
  SELECT * FROM read_csv_auto('fcc/rmd.csv')
""")
```

Then the investigative questions become one query instead of a pipeline:

```sql
-- Which target numbers sit in blocks held by the same corporate entity?
SELECT r.business_name, r.foreign_provider, COUNT(*) AS n,
       LIST(t.e164) AS numbers
FROM targets t
JOIN blocks b ON b.npa = t.npa AND b.nxx = t.nxx AND b.block = t.block
JOIN rmd    r ON r.ocn = b.ocn
GROUP BY 1,2
HAVING COUNT(*) > 1
ORDER BY n DESC;
```

That query is the whole `investigate` command, done properly, offline, in milliseconds.

**Keep the network layer** — but demote it. Twilio/IPQS/Telnyx become *selective verification* applied to numbers the local joins already flagged, not a blanket first pass. That's what `verify-sample` is groping toward; the bulk layer makes it principled instead of a sampling heuristic.

---

## Part 2 — The data sources you're missing

Ranked by investigative value per unit of effort. All free unless noted.

### Tier 1 — Get these first

#### 1. NANPA Thousands-Block Assignments ★ highest value

Replaces the Telcodata scrape entirely, with authoritative data.

```
https://reports.nanpa.com/public/ThousandsBlockAssignment_All_Augmented.zip
```

One file, entire country, comma-delimited. The "Augmented" version adds Region and State columns. Block statuses are coded: `AS` assigned, `RT` retained, `AV`/`AP`/`AF` available.

Why it matters: Telcodata is a scrape of this data. You're scraping a mirror of a file you can just download. It's rate-limited, robots-gated, HTML-structure-dependent, and your `_normalize_type()` silently maps anything outside its six known strings to `None` — so PCS, cellular, and other real types disappear from your output without a log line. Going to source removes the fragility *and* the data loss.

#### 2. NANPA CO Code Assignment Records

```
https://reports.nanpa.com/public/CoCodeAssignment_Utilized_AllStates_Public.zip
```

NPA-NXX → OCN, company name, rate center, and two fields you currently have no access to:

- **AssignDate** — when NANPA assigned the code to the provider (populated from Jan 2001 forward)
- **Initial/Growth** — whether this was a provider's first code at a switch or a subsequent one

`AssignDate` is a fraud signal in its own right. A number in a block assigned to a VoIP wholesaler six weeks ago behaves very differently from one in a 2003 ILEC block. You currently capture `block_assign_date` from Telcodata but never score on it.

#### 3. FCC Robocall Mitigation Database ★ the fraud goldmine

Downloadable CSV of every filing, no registration required, from the RMD welcome page (`fcc.gov/robocall-mitigation-database`). Every provider carrying voice traffic must file; MVNOs were explicitly reminded of this in a Feb 2026 enforcement advisory, with annual recertification now due each March 1.

Fields that matter to you:

| Field | Why |
|---|---|
| **OCN** | Direct join to your `block_ocn` |
| **FRN** | Direct join to your `block_frn` |
| **Foreign Voice Service Provider** (Y/N + country) | Foreign-originated traffic is a first-order fraud signal |
| **Robocall-related government action or investigation** | The provider self-declares prior enforcement exposure |
| **Principals, Affiliates, Subsidiaries, Parent Companies** | Free-text corporate graph |
| **Business name / address** (from CORES) | Entity resolution anchor |
| **Role in the call chain** | Originating vs intermediate vs gateway |

You are already collecting the join keys and throwing them away. This is the single highest-return addition in the whole report.

#### 4. FCC Form 499 Filer Database

```
https://apps.fcc.gov/cgb/form499/499a.cfm   → "Excel Dump of all 499 filings"
```

Also has a RESTful API returning HTML or XML. Joins on FRN/CORES ID. Gives you: legal name, DBAs, **holding company**, senior officers, headquarters address, agent for service of process, operational status, historical names, and jurisdictions served.

Combined with RMD, this turns an OCN into a corporate entity with a parent, an address, and named humans. That's the pivot from telecom metadata into the shell-company and registered-agent territory you're already working in on the sponsor-bank and mass-registration-address projects. Same join keys, same tradecraft.

#### 5. FTC DNC bulk daily files

You're calling `api.ftc.gov/v0/dnc-complaints` per number. The same data publishes as **daily CSV files, every weekday by about noon Eastern**, roughly 1–1.7 MB each, from `ftc.gov/policy-notices/open-government/data-sets/do-not-call-data`. Fields: originating number, created date, call time, consumer city/state, subject, robocall flag.

Ingesting the daily files instead of per-number querying unlocks three things you can't do now:

- **Velocity** — complaints per number per day, and the shape of the ramp
- **Subject clustering** — numbers reported for the same scam subject on the same days
- **Reverse pivots** — start from a *campaign* and find its numbers, instead of starting from a number

That last one is the real unlock. Right now the tool can only answer questions about numbers you already have.

#### 6. FCC Consumer Complaints — Unwanted Calls ★ underrated

Socrata dataset, nightly updates, API access:

```
https://opendata.fcc.gov/Consumer/Consumer-Complaints-Data-Unwanted-Calls/vakf-fz8e
```

The critical field: **Advertiser Business Number** — the number the consumer says the *caller gave them during the call*, alongside **Caller ID Number** — the number that appeared on the display.

That pair is a graph edge from spoofed ANI to real callback infrastructure. Spoofed caller IDs are disposable and worthless for attribution; the callback number has to actually terminate somewhere the operation controls. This dataset hands you thousands of those edges for free, and nothing else in your source list produces them.

### Tier 2 — Worth adding

**freecnam.org** — free CNAM dip, no API key: `GET https://freecnam.org/dip?q=<number>`, returns a 15-character CNAM string. Community service with rate limits, so treat it as best-effort and don't hammer it. Worth having as a zero-cost first pass before you spend a paid CNAM dip.

**Telnyx Number Lookup** — LRN-only lookups start at **$0.0015**. LRN (Location Routing Number) identifies the switch actually serving the number *today*, post-porting. This is materially better for your purposes than a carrier name string: LRN reveals porting, and porting away from the original assignee is exactly the discrepancy that matters. Carrier detail and CNAM are separate add-on dips, so you pay only for what you take.

**Twilio packages you're not requesting** — your `twilio_lookup.py` asks only for `line_type_intelligence,caller_name`. Available and relevant:

- `sms_pumping_risk` — **free for North American numbers**
- `line_status` — is the line actually active
- `sim_swap` — last SIM change date (directly relevant to the ATO work in Hunt 3)
- `reassigned_number`, `phone_number_quality_score`

Note: Canadian numbers require separate NPAC approval and will return error 60601 without it. Worth handling explicitly since you advertise US/CA support.

### Tier 3 — Deprecate

**RoboKiller and DuckDuckGo scraping.** Both are fragile, both are ToS-adjacent, and both are the only sources in your stack that will get your IP blocked mid-investigation. The FTC + FCC complaint corpora give you better reputation data with provenance you can cite in a report. Keep the scrapers behind `--no-scrape` (already the default posture) but stop treating them as core.

---

## Part 3 — Fraud and DPRK want opposite signals

This is the conceptual point I'd most want you to take from this.

Your current model has one axis: `ipqs_fraud_score`, spam reputation, complaint count. High = bad. That is correct for robocall/scam infrastructure and **backwards for DPRK IT worker detection**.

A DPRK IT worker's number is not a scam number. It is a *clean* number — recently provisioned, no call history, no complaints, no CNAM, no business listing. It has to be clean, because it has to survive an employer's verification check. The tells are absence and inconsistency, not reputation.

**Two scorers, sharing one enrichment layer:**

### `fraud_score` — evidence of abuse
- FTC/FCC complaint count and velocity
- Complaint-subject concentration
- Block-level complaint density (neighboring numbers also reported)
- OCN belongs to a provider with a declared government action in RMD
- Foreign provider flag
- Spoofing indicator: number appears as Caller ID but never as Advertiser Business Number

### `synthetic_identity_score` — evidence of provisioning for deception
- Line type is `nonFixedVoip` (the primary signal — obtainable online, no address, no SIM)
- **Geographic inconsistency**: rate center coordinates vs. claimed residence. You already pull `rate_center_coords` from LCG and never use them. A candidate claiming Denver with a 718 rate center is the cheapest DPRK tell you can compute, and it's free.
- Block assigned recently (`AssignDate` within N months)
- OCN is a known VoIP wholesaler
- **Absence signals**: no CNAM, no business listing, no complaint history, `line_status` inactive
- Number reachable but `active=false` in IPQS

### The OCN → VoIP wholesaler mapping

Worth maintaining as a curated CSV, same pattern as your `abuse_asn_lookup.csv` in Hunt 3. The wholesalers behind consumer VoIP services:

| Wholesaler | Fronts |
|---|---|
| Bandwidth.com | Google Voice, voip.ms |
| Onvoy / Onvoy Spectrum / Sinch | TextNow, Viber |
| Twilio | programmable numbers |
| Telnyx | programmable numbers |
| Peerless, Inteliquent, Level 3 | wholesale VoIP generally |

Classification logic used by commercial lookup providers, worth replicating locally: if the current SPID type indicates VoIP → VoIP (ported to VoIP); else if OCN type is WIRELESS → mobile; else if OCN type is VOIP → VoIP (never ported); else ILEC/CLEC/CABLE → landline. The fixed vs. non-fixed distinction is the one that matters — `fixedVoip` requires a physical premises install (Comcast Business, enterprise PBX), `nonFixedVoip` does not. Mandiant's guidance on UNC5267 is explicit that VoIP number use is a common tactic, and the Skadden and DOJ material through 2026 keeps listing VoIP numbers alongside stolen identities and reused résumés as the standing TTP set.

### The cohort signal

You already do cohort-level cluster detection on the Entra/ServiceNow contractor pull. The same logic applies here and is stronger in telecom than in most domains: **multiple candidate numbers from the same NPA-NXX-X block is a very high-confidence cohort indicator.** A thousands-block is 1,000 numbers assigned to one carrier at one rate center. Two unrelated applicants landing in the same block by chance is unlikely; three is not chance.

This is the one correlation your current `investigate` command already gestures at (`block_reputation_density`) but computes from RoboKiller samples rather than from block assignment. Once blocks are local, it's exact rather than sampled.

---

## Part 4 — Your cost model is wrong by ~5x

`config.toml` and `twilio_sample.py` assume `cost_per_lookup = 0.04`. Current Twilio Lookup v2 pricing is à la carte per package:

| Package | Approx. cost |
|---|---|
| Basic validation / formatting | free |
| SMS Pumping Risk (North America) | free |
| Line Type Intelligence | ~$0.008 |
| Caller Name (CNAM, US only) | ~$0.01 |
| Identity Match | ~$0.10 |

So your current `line_type_intelligence,caller_name` request is roughly **$0.018**, not $0.04. And a line-type-only pass is $0.008.

Practical consequence: `verify-sample --per-block 25` is rationing against a budget twice as tight as reality. At $0.008, verifying 1,000 numbers is $8. That changes the strategy from "sample carefully" to "verify the whole flagged set." Compare against Telnyx at $0.0015 for LRN-only — 1,000 LRN dips is $1.50, and LRN tells you about porting, which Twilio's carrier string doesn't.

Recommended tiering:

```
Tier 0 (free, always):    NANPA + FCC bulk joins, phonenumbers, freecnam
Tier 1 ($0.0015/number):  Telnyx LRN — porting + serving switch
Tier 2 ($0.008/number):   Twilio LTI — line type on flagged subset only
Tier 3 (case-by-case):    CNAM, sim_swap, identity_match
```

Also worth knowing: Anthropic's own model naming aside, several vendors advertise free tiers useful for spot checks — AbstractAPI at 250 validations/month, Telnyx's free allowance, NumVerify's 100/month (which you already wire, though note their free tier is HTTP-only, which you correctly document as a limitation and should probably treat as disqualifying for investigative traffic).

---

## Part 5 — Code-level findings

Ordered by severity. None are catastrophic; the architecture matters more.

**1. `telcodata._normalize_type()` silently drops data.** `mapping.get(raw)` returns `None` for anything not in its six-key dict. Real Telcodata values outside that set (PCS, cellular variants, etc.) vanish with no log line and no entry in `sources_failed`. At minimum log the unmapped value; better, widen `models.PhoneEnrichment.block_type` from a `Literal` to a validated `str` and preserve the raw.

**2. `ftc_dnc.lookup()` uses `str.lstrip("+1")`.** `lstrip` strips a *character set*, not a prefix — `'+11115551212'.lstrip('+1')` yields `'5551212'`. This is currently latent rather than live, because valid NANP area codes never begin with 1, so the strip always halts on the NPA's first digit. It's still wrong, and it will bite the moment you extend beyond NANP or feed it unvalidated input. Use `e164.removeprefix("+1")`.

**3. Inconsistent cache semantics.** LCG and Telcodata cache the *raw response* (good — reparse on logic change). IPQS and FTC cache the *parsed dict* (bad — a schema change silently serves old shapes for the full TTL). Standardize on caching raw, and add a schema-version prefix to cache keys so a parser change invalidates cleanly.

**4. Nondeterministic output ordering.** `enrich_batch` appends from concurrent tasks, so result order varies run to run. For investigative work you want reproducible artifacts — preallocate by index and fill.

**5. `scan_thousands_block` breaks silently on failure.** It `break`s out of the loop on the first blocked/failed RoboKiller response, so a scan that covered 3 of 20 samples produces output structurally identical to a complete one. Record coverage in the result so a partial scan is visibly partial.

**6. `enrich_batch` builds its own client** rather than calling `http_client.create_client()`. Minor duplication, but it means client config drifts in two places.

**7. `parse_phone` rejects on `is_valid_number`.** Correct for enrichment; wrong for block scanning, where you specifically want to probe unassigned ranges. Consider `is_possible_number` on the scan paths.

---

## Part 6 — The OPSEC problem

This one isn't in the code, and it's the thing worth flagging loudest for anyone running this against live case data.

As built, enriching a number sends it to **five third parties**: NumVerify, IPQS, Twilio, RoboKiller, and DuckDuckGo. Two of those are scrapes with no data-handling agreement at all.

That has two separate consequences:

**In a regulated environment.** Running lookups on numbers tied to a live case means disclosing case-associated identifiers to third-party processors. Where compliance obligations attach to an active investigation, that's a question for someone other than the tool's author — and it's a question that's much easier to answer *before* the tool is in the workflow than after. The bulk-data architecture sidesteps it entirely: a local join against NANPA and FCC files discloses nothing to anyone.

**On the research side.** Querying attacker-adjacent infrastructure from your own IP tells the operator someone is looking. RoboKiller and consumer lookup sites are not adversary infrastructure, but the pattern of what you look up is itself signal, and IPQS in particular is a commercial fraud vendor whose customers include the platforms these operations are abusing.

Concrete mitigations, in order:
- Bulk-first means most enrichment never touches a third party
- Gate paid/third-party sources behind an explicit `--online` flag rather than having them on by default
- Log every external disclosure per number, so the JSONL record shows exactly which third parties saw which identifier — that's also what makes the output defensible in a case file
- Separate cache/config profiles for work vs. research so the two never share a DuckDB or a key

---

## Part 7 — Suggested build sequence

**Phase 1 — Data layer (biggest payoff, least risk)**
1. `phonenum-osint sync` command: download NANPA blocks + CO codes, FCC RMD, Form 499 dump, FTC daily DNC files
2. Load into DuckDB with a documented schema
3. Rewrite LCG/Telcodata sources as local lookups against the warehouse; keep LCG as a live fallback for prefixes missing from the bulk file

**Phase 2 — Entity resolution**
4. Join `block_ocn` / `block_frn` → RMD → Form 499
5. Add `provider_entity`, `provider_parent`, `provider_foreign`, `provider_enforcement_flag` to `PhoneEnrichment`
6. Rewrite `investigate` as SQL over the warehouse

**Phase 3 — Dual scoring**
7. Split `fraud_score` and `synthetic_identity_score`
8. Add the geographic-inconsistency check (rate center coords vs. claimed location) — cheapest DPRK signal available, and it's already-collected data
9. Build and version the OCN → VoIP-wholesaler CSV, same pattern as `abuse_asn_lookup.csv`

**Phase 4 — Selective verification**
10. Fix the cost model; add Telnyx LRN as a cheap tier
11. Add `line_status`, `sim_swap`, `sms_pumping_risk` to the Twilio call
12. Rework `verify-sample` to verify what the local joins flagged, not a stratified sample

**Phase 5 — Output**
13. Graph export (numbers, blocks, OCNs, entities as nodes; shared-block / shared-parent / callback-pair as edges)
14. Per-number disclosure log for case-file defensibility

---

## Source index

| Source | URL | Cost | Join key |
|---|---|---|---|
| NANPA thousands blocks | `reports.nanpa.com/public/ThousandsBlockAssignment_All_Augmented.zip` | free | NPA-NXX-X |
| NANPA CO codes | `reports.nanpa.com/public/CoCodeAssignment_Utilized_AllStates_Public.zip` | free | NPA-NXX |
| FCC Robocall Mitigation DB | `fcc.gov/robocall-mitigation-database` | free | OCN, FRN |
| FCC Form 499 filers | `apps.fcc.gov/cgb/form499/499a.cfm` | free | FRN |
| FCC unwanted-call complaints | `opendata.fcc.gov/Consumer/Consumer-Complaints-Data-Unwanted-Calls/vakf-fz8e` | free | number |
| FTC DNC daily files | `ftc.gov/policy-notices/open-government/data-sets/do-not-call-data` | free | number |
| freecnam | `freecnam.org/dip?q=` | free | number |
| Telnyx Number Lookup | `telnyx.com/products/number-lookup` | $0.0015+ | number |
| Twilio Lookup v2 | `twilio.com/docs/lookup/v2-api` | free–$0.10 | number |
