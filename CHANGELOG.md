# Changelog

Notable changes, newest first. Versions follow [semantic versioning](https://semver.org/);
until 1.0 a minor version may change the output record or the warehouse schema, and
this file says when it does.

## 0.5.0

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

### Fixed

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
  `Limitation of Liability`), and another aborted the whole dataset. A
  discovered document is now imported only when every row carries an RMD
  filing ID or an FRN; anything else stays recorded for review with
  `discover-enforcement`. If you synced `fcc_enforcement` with discovery on
  0.3.0 or 0.4.0, check for rows with `action = 'other'` and no identifier.

### Added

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
- A workflow that publishes the package to PyPI on a version tag, and one that
  publishes the warehouse as a release asset.

### Changed

- `ftc_dnc` transmits nothing and now runs by default. Four sources run by
  default; seven disclose an identifier and are opt-in.
- A zero FTC complaint count is reported *unmeasured* in both scores until the
  corpus spans `scoring.complaint_window_min_days` (90).
- The FTC key is sent in a header rather than the query string.
- Warehouse schema: new tables `ftc_complaints`, `npas`, `codes_5xx`.
- The published warehouse is gzip-compressed (was zstd), so installing it
  needs nothing outside the standard library, and each build continues from
  the previous one so RMD snapshot history accumulates.

## 0.4.0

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

## 0.3.0

The local warehouse, the LocalCallingGuide crawl, FCC enforcement import and
discovery, graph export, dual scoring, and selective paid verification. See
the commit history for detail.
