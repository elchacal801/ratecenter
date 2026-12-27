# Changelog

Notable changes, newest first. Versions follow [semantic versioning](https://semver.org/);
until 1.0 a minor version may change the output record or the warehouse schema, and
this file says when it does.

0.5.0 was the first version published. The ones before it were developed in an
earlier repository, now archived, and their history was not carried over.

## 0.5.1 (2026-12-27)

Scores change in this version. Compare results only within one version.

### Fixed

- **Somebody who moved and kept their number could look like a false identity.**
  With `--claimed-location` given as coordinates, distance alone put a number in
  the medium band: 957 of 1,181 numbers from outside Colorado, held against an
  address in Denver. It is 42 now, all in newly opened blocks as well. A fact
  true of many ordinary numbers (from somewhere else, rented online, newly
  opened, no trace elsewhere) no longer reaches medium by itself, and two of them
  no longer reach high. Distance and state count as one fact.
- **Three FTC complaints were enough for the medium band** when they fell within
  two weeks, because the rate was worked out from less than a month. The bars, 6
  and 50, now count complaints in the last 30 days of data.
- **An old burst of FTC complaints never stopped counting.** The rate ran from
  the first complaint to the last, however long ago that was.
- **The Carrier column showed the original holder after a paid lookup had found
  the current one.** The column is now "Assigned to", and "Carrier now" appears
  beside it when a lookup answered. Without one, the table says that about one US
  number in four has moved.
- `config` did not list Telnyx.
- `investigate` headed its own data "Telcodata Blocks", and cut long text without
  saying so. The Spam and IPQS columns appear only when those sources were asked.

### Added

- `ftc_complaint_recent` on the record, and `ftc_complaints_last_30_days` in the
  MCP server's answers.
- What the tool cannot tell you, and how to use it lawfully, near the top of the
  README. The MCP server tells agents that a number from another state is
  ordinary.

### Changed

- The README is one page. The rest is in `docs/`, where contradictions between
  sections were resolved. The sample configuration did not load: it had one table
  twice. Settings, commands, options, and links in the documentation are now
  tested against the code.
- The setting `scoring.complaint_rate_min_days` is gone. A config file that has
  it still loads.

## 0.5.0 (2026-12-27)

### Renamed

- **The project is now `ratecenter`** (was `phonenum-osint`). The package, the
  command, the config directory, and the environment variable all change, and
  an existing install keeps working:
  - `~/.phonenum-osint` and its cache are used for as long as `~/.ratecenter`
    does not exist. Move the directory to adopt the new name; nothing needs
    re-syncing.
  - `PHONENUM_OSINT_DB_PATH` is still read, after `RATECENTER_DB_PATH`.
  - The `phonenum-osint` command is still installed.
  - Python imports change from `phonenum_osint` to `ratecenter`.

### Nothing is sent unless you ask

0.4.0 kept the subject's full number at home by default, and still sent things
that a reader of the documentation would not expect. These all change what a
command or a library call does:

- **A bare `enrich` sends nothing at all.** It used to send the first six digits
  to LocalCallingGuide or Telcodata for a prefix the database did not hold, and
  to Telcodata for the three US prefixes in ten that it does hold but that have
  no block detail to find. Add `--allow-prefix-lookups` to allow it, or name the
  source. Toll-free prefixes are never sent.
- **`enrich_batch()` called without `enabled_sources` uses the sources that send
  nothing.** It used every source, including the ones that transmit the full
  number, and so did an empty set. `prefix_network` is now off unless passed.
- **No database means stop.** `investigate` went online by itself when the
  database was missing or damaged, and sent twenty numbers from each target's
  block to RoboKiller. It now needs `--allow-network`, and lists what it sent.
  `enrich` produced empty records that looked like clean ones.
- **`deep-scan` needs `--allow-network`.** Without it, it shows the plan.
- **Prefix requests that failed or found nothing are in the disclosure log.**
- The lines printed before a run say what will be sent and to whom. They used
  to say "Twilio: enabled" and "Scraping: enabled" on a run that did neither.
- **freecnam is removed.** The site answers `402 Payment Required`. A config
  file that still has `[sources.freecnam]` loads as before.

### Fixed

- **Every FTC complaint was counted twice.** The API returns nearly every
  complaint two times, under two ids. Each is now kept once, by content. A
  database from an earlier build is read correctly as it is, and loses the
  repeats the next time it is written to or installed with `--prebuilt`.
  Schema 12.
- **A heavily reported number could score "low".** The score is divided by every
  signal checked, so a carrier with a clean record outweighed any number of
  complaints. Enough complaints about the number itself now put it in a band on
  their own, with the reason in `floor_reason`. The thresholds are in
  `config.toml`.
- **One complaint was read as thirty a month**, because the rate was taken over
  the single day it arrived on. It is now taken over at least two weeks.
- **The spoofing signal fired on one complaint**, which put one hospital in a
  hundred in the medium band. It takes three, and by itself it no longer reaches
  a band, since the number's owner is often the one being imitated. Agreement on a subject also takes
  three complaints, and "Other" is not a subject. Toll-free numbers are no
  longer scored on their neighbours, which belong to other companies.
- **`investigate` ignored FTC complaints** and could disagree with `enrich` about
  the same number. Both now score alike.
- **`investigate` listed the same findings in a different order each run**, as
  did ties between two filings under one name. Two runs now match exactly.
- **An extension made a number unreadable.** `202-456-1414 x12` was dropped.
- **A spreadsheet, UTF-16 file or damaged database ended in a traceback**, and a
  damaged database was reported as an empty one. Each now says what is wrong
  and what to do. So does an output path that cannot be written, before any
  work is done.
- **Running `enrich` twice to one JSONL file doubled its rows.** The file is now
  started afresh, as the other formats always were.
- **Text in a CSV can no longer run as a spreadsheet formula.** A carrier name or
  watchlist label beginning with `=`, `+`, `-` or `@` is written with a leading
  apostrophe. Phone numbers and coordinates are unchanged.
- `graph` no longer links a number to itself as its own callback.
- **`enrich` is about nine times faster**: 5,000 numbers in about a minute.
  `investigate` takes about half a minute for the same list.
- A legal name shared by several registered companies is matched to the one with
  the newest Form 499 filing. It could be a company that closed years ago.
- The setting `prefer_local` is gone, as nothing used it. A config file that has
  it still loads.

- **The FTC complaint count was wrong for every number.** The FTC API accepts
  a `phone_number` parameter and ignores it, returning the newest complaints
  about anyone, so `ftc_complaint_count` was the size of a page of unrelated
  complaints — and the subject's number was sent to obtain it. Dates were
  never populated either: the parser read `created_date` where the API writes
  `created-date`. Complaint counts now come from a local corpus (below), and
  any `ftc_*` field in output produced by 0.4.0 or earlier should be
  disregarded.

- **A plain `sync --source fcc_enforcement` could record prose as sanctioned
  providers.** The walk for newly released documents imported anything that
  mentioned robocalls. Read against 2026, one document yielded six
  "providers" that were section headings (`Disclaimer of Warranties`,
  `Limitation of Liability`), and another aborted the whole dataset. A third,
  DA 26-282, lists 35 companies by filing ID and orders them to correct their
  filings, which is not a sanction and was recorded like one. A discovered
  document is now imported only when its
  first sentence says it removes certifications, and then only the companies
  in its Appendix A, each with an exact identifier. Anything else stays
  recorded for review with `discover-enforcement`. The next
  `sync --source fcc_enforcement` drops rows imported the old way.
- **Two 2026 removal orders are in the manifest**: DA 26-872 (14 companies)
  and DA 26-1226 (8). Their text puts each name on the line below its ID,
  which the extractor now reads, so the companies are named.

- **`fcc_complaints` stopped downloading in December 2026.** The export it
  read was retired by the publisher's platform and answers 410 Gone. It now
  reads the resource endpoint, which names its columns differently and writes
  timestamps where the export wrote dates. A load in which most complaints
  have no readable date, or which comes back exactly as long as the request's
  limit, is now a hard failure.
- **`fcc_499` cannot be downloaded automatically any more.** `apps.fcc.gov`
  now answers 403 to automated clients, and to a browser on a hosted network.
  The failure says so and gives the fix: save the file in a browser and load
  it with `sync --source fcc_499 --from-file`. Filers already in the warehouse
  are kept.
- **One `503` threw away an entire enforcement walk.** Nothing read before the
  error was recorded, so each `sync` started the year again. Gateway errors
  are retried, and a walk that still stops keeps what it read and resumes
  there. `discover-enforcement` does the same and exits 1, where it used to
  end in a traceback.
- **Documents released between the last walk of a year and 1 January were
  never read**, because the walk followed the calendar to the new year's
  numbering. `sync` now finishes the year it was walking first.

- **A provider removed from the Robocall Mitigation Database and listed again
  now says so.** `provider_enforcement_basis` gave the removal and stopped
  there, which read as "not registered". Of the 1,335 companies removed by the
  orders this ships with, 245 were registered again in December 2026.
- **One removal, since reversed, counts half in `fraud_score`.** Applies when
  a single removal is all there is on record and the provider is registered
  again; a second removal or a cease-and-desist keeps the full weight. The
  record says so in `provider_reinstated`, and `scoring.reinstated_scale`
  changes the share.

- **Carriers could be given another company's FCC record.** Names were compared
  after dropping words like "Communications", "Telecom" and "Telephone", so
  MOBI, Inc. carried a cease-and-desist sent to Mobi Telecom LLC. In the
  published warehouse 16 of the 26 carriers flagged for enforcement were flagged
  that way. Names now have to match apart from legal form, punctuation, and
  spacing, which costs 0.6% of matched blocks. An existing warehouse is brought
  forward the next time it is opened for writing, by any `sync`.
- `provider_enforcement_basis` says when the carrier was linked to its filing by
  name, and how many registered companies share that name
  (`provider_same_name_filers`).
- **`investigate` said nothing about enforcement.** `enforcement_providers` was
  always empty and the fraud score never counted it. It now lists each carrier on
  record with every number under it, ranks it among the signals, and scores it.
  `graph` carries it on the entity node.
- The `sync --prebuilt` summary showed the largest row count a dataset had
  ever had rather than its latest.

- **The FTC corpus could lose days for good.** A sync looked back seven days at
  most, and the FTC publishes days late, so a weekly one would step over any day
  that appeared more than a week after it was dated. A sync now reads forward
  from the last day held however old it is, then backward until it holds
  `backfill_days`, now 100. A key that runs out part way no longer costs the days
  already read.
- **The FTC corpus could stop growing.** A day only part read was thrown away
  and begun again by the next sync, so one with more complaints than a key may
  read in an hour was never passed. A sync now resumes inside the day where the
  last one stopped, leaves that day out of the counts until it is whole, and no
  longer spends requests on re-reading the newest day an hour after reading it.
- **A foreign number could be given a US carrier.** Several countries write
  theirs with ten digits, and those were split as if they were +1 numbers: one
  from Mexico City came back as New Jersey's MetroPCS. Only +1 numbers are
  looked up now; any other is skipped with a warning.
- **Three signals counted twice in `fraud_score`.** `sim_swap_recent`,
  `sms_pumping_risk` and `line_unreachable` were each added a second time. Only
  records with a paid Twilio lookup were affected.
- **`investigate` could not place most landlines.** It looked for a carrier in the
  block file only, which lists pooled prefixes. Of 600 hospital and nursing-home
  numbers it found a carrier for 185. It now uses the holder of the whole prefix
  where there is no pooling, as `enrich` always has, and finds all 600.

### Added

- **FCC complaints are on the `enrich` record**: `fcc_complaint_count`,
  `fcc_complaint_recent` (the past year), `fcc_last_complaint`,
  `fcc_complaint_block_numbers`, `fcc_callback_count` and
  `fcc_complaints_as_of`. Dates that cannot be right, such as the year 9999, are
  left out.
- `disposable_in_block`: how many numbers in the same thousand are on the
  disposable list. Reported, not scored.
- Input files can be a CSV with a `number` or `phone` column. Lines that cannot
  be used are named, and repeats counted.
- `--claimed-location` understands Canadian provinces and US territories.
- **`fraud_score` counts a carrier that wholesales numbers to online services**
  (`voip_wholesaler`, weight 1.5), as `synthetic_identity_score` already did.
  About a quarter of US numbers qualify, so it cannot reach the medium band when
  nothing else fired. Scores from earlier versions are not comparable. Commio is
  added to the list of wholesalers.
- **`disposable_numbers`**: 37,000 US and Canadian numbers seen on sites that show
  incoming texts to anyone, part of a plain `sync`. The record gains
  `disposable_listed` and `disposable_last_seen`, and `synthetic_identity_score`
  counts one seen in the last 12 months.
- **`--watchlist`** for `enrich`, `investigate` and `mcp`: match against numbers you
  already know about. Local, never stored in the warehouse, reported and never
  scored. The record gains `watchlist_matches` and `watchlist_nearby`.
- **`ratecenter mcp`**: the warehouse as tools for an AI agent, over the Model
  Context Protocol. Needs `pip install 'ratecenter[mcp]'`. The free tools send
  nothing anywhere. Paid lookups are offered only with `--allow-paid`, up to
  `--max-spend`.
- **Carriers link through the names filers declare.** Each filing in the Robocall
  Mitigation Database lists the company's other and previous names. A carrier
  whose name exactly one filer claims now resolves to that filing, with
  `provider_resolution: "ocn_declared_name"` and the name in
  `provider_declared_name`. That adds 69 carriers and 28,561 blocks, among them
  IDT America through IDT Telecom's own filing.
- **Companies registered with one contact number.** `provider_related_count` and
  `provider_related_filers` name them; `investigate` ties carriers together on it
  (`shared_registration`). The number is kept when a company leaves the database,
  so `provider_related_on_record` can show a new filer sharing one with a company
  that was removed. Reported, not scored.
- The Warehouse workflow loads a Form 499 file attached to a release tagged
  `form-499`, under the name the FCC gives it (`RegistrationData.xlsx.xls`) or
  any other Excel name.
- **`sync --source ftc_complaints`**: the FTC Do Not Call complaint corpus,
  pulled by date and accumulated across syncs. Needs a free api.data.gov key.
  The record gains `ftc_window_start` and `ftc_window_end`.
- **`sync --prebuilt`**: download the warehouse the project publishes weekly,
  verified against a published SHA-256. Never replaces an existing warehouse
  without `--force`. `warehouse.prebuilt_url` points it at your own build.
- **`nanpa_npas`**: the area code database for the whole numbering plan. The
  record gains `npa_country`, `npa_location`, `npa_service`, and
  `npa_in_service`, so a Caribbean number is identified as one and a number in
  an area code that is not in service says so.
- **`nanpa_5xx`**: the non-geographic 5XX codes, which resolve to their holder.
- **`calibrate`**: measure the scoring weights against labelled cases and
  write out the weights the evidence supports.
- **`sync --tolerate SOURCE`**: a source whose failure is reported without
  failing the command, for a scheduled build where one publisher refusing must
  not cost the rest. `sync` also prints each failure's full reason now, not
  only the table's truncation of it.
- A workflow that publishes the package to PyPI on a version tag, and one that
  publishes the warehouse as a release asset.

### Changed

- `ftc_dnc` transmits nothing and now runs by default. Four sources run by
  default; six transmit the number and are opt-in.
- A zero FTC complaint count is reported *unmeasured* in both scores until the
  corpus spans `scoring.complaint_window_min_days` (90).
- The FTC key is sent in a header rather than the query string.
- Warehouse schema: new tables `ftc_complaints`, `npas`, `codes_5xx`,
  `rmd_names`, and `rmd_provider_identity.contact_phone`.
- The published warehouse is gzip-compressed (was zstd), so installing it
  needs nothing outside the standard library, and each build continues from
  the previous one so RMD snapshot history accumulates.

## 0.4.0 (November 2026, not published)

### Added

- **Canadian numbering data.** `cnac_cocodes` loads the Canadian Numbering
  Administrator's nightly CO code export (about 46,400 codes) and is part of a
  bare `sync`. A Canadian prefix now resolves offline to its holder, OCN,
  exchange area, and province in `enrich`, `investigate`, and `graph`. Before
  this a Canadian number had no local record: NANPA's bulk files cover the
  United States only.
- A test and lint workflow, on Python 3.11, 3.12, and 3.13.
- This changelog, a security policy, and a comparison with related tools in
  the README.

### Changed

- `data_provenance` records where `block_carrier` and `block_ocn` came from
  when a prefix record supplied them. They were previously left without an
  origin unless a block table answered.
- The investigation report's `warehouse` freshness section includes
  `cnac_cocodes`.
- Warehouse schema: new table `cnac_co_codes`. Existing warehouses pick it up
  on the next `sync`; a warehouse that has not been synced since still answers
  everything it answered before.
- The lint rule set is named in `pyproject.toml` rather than left to ruff's
  defaults, which change between ruff releases.

### Fixed

- The `User-Agent` sent to every source said `0.2` through the 0.3.0 release.
  The package version now has one source.
- The rate limiter called `asyncio.get_event_loop()`, which is deprecated
  inside a coroutine; one test relied on the same call outside one and failed
  on Python 3.13 whenever it did not run first.
- The test suite waited a real second between mocked requests.

## 0.3.0 (2026-08-22, not published)

The local warehouse, the LocalCallingGuide crawl, FCC enforcement import and
discovery, graph export, dual scoring, and selective paid verification.
