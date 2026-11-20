# Changelog

Notable changes, newest first. Versions follow [semantic versioning](https://semver.org/);
until 1.0 a minor version may change the output record or the warehouse schema, and
this file says when it does.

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
