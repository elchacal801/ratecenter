# Contributing to ratecenter

Thanks for your interest in contributing! This tool is built for OSINT investigators and fraud analysts who need reliable phone number intelligence.

## Development Setup

```bash
git clone https://github.com/elchacal801/ratecenter.git
cd ratecenter
python -m venv .venv
source .venv/bin/activate  # or .venv\Scripts\activate on Windows
pip install -e ".[dev]"
```

## Running Tests

```bash
pytest tests/ -v
```

Tests use `respx` to mock HTTP requests — no API keys needed for the test suite.

## Linting

```bash
ruff check src/ tests/
ruff format src/ tests/
```

## Adding a New Data Source

1. Create `src/ratecenter/sources/your_source.py`
2. Implement an async function that takes `(client, cache, ...)` and returns a dict
3. Add fields to `PhoneEnrichment` model in `models.py`
4. Wire it into the pipeline in `enricher.py`
5. Add mock-based tests in `tests/test_your_source.py`
6. Document the source in docs/data.md

## Adding a Bulk Dataset

A dataset is one module in `src/ratecenter/bulk/` exposing `NAME`, `TABLE`,
`resolve_url()`, `fetch_payload()`, and `load()`, registered in
`bulk/__init__.py`. `cnac_cocodes.py` is the shortest complete example.

1. **Read the real file first.** Download it, look at the header, the line
   endings, the rows that are not data, and the values that are not what the
   column name promises. Every loader here encodes something learned that way.
2. Match columns with `match_columns`, so a renamed required column is a hard
   failure and a new one is reported instead of silently ignored.
3. Add the table to `_SCHEMA_SQL` in `warehouse.py`.
4. Commit a fixture cut from the real file — a few hundred rows, including the
   awkward ones — and test against that, not against rows you typed.
5. Decide whether it belongs in a bare `sync`. A single bulk file from an
   official publisher does. Anything that needs a key, makes many requests, or
   can fail on a layout it does not understand is asked for by name.
6. Run it against the live publisher once before opening the pull request, and
   say in the description what you saw.

## Releasing

1. Move the changelog's entries under a new version heading and set the same
   version in `pyproject.toml`.
2. Merge to `master` and wait for CI.
3. Tag it: `git tag v0.5.0 && git push origin v0.5.0`, or publish a release with
   a new tag of that name on GitHub's Releases page.

The Release workflow checks that the tag matches the package version, runs the
tests, publishes to PyPI by trusted publishing, and creates the GitHub release
from that version's changelog entry. No token is stored in the repository.

## Guidelines

- All sources must degrade gracefully — never crash the pipeline
- Respect robots.txt and rate limits for scraped sources
- Cache responses where appropriate (use `ResponseCache`)
- Use the custom exception types in `exceptions.py`
- Keep CLI output clean — use `logger.debug()` for verbose info

## Constraints this project is built under

These are not style preferences. Each one exists because breaking it produced a
wrong answer in a case file, and a change that breaks one is a regression
regardless of what it adds.

### Disclosure is a compliance concern, not a performance one

The identifiers this tool handles can be tied to live investigations, so where
they have been sent is part of the record.

- Every source that transmits a subject's number off-box is gated behind an
  explicit opt-in flag. The default posture is offline.
- Every external disclosure is recorded per number in the output — which third
  party saw which identifier, when, and what it cost. A prefix lookup
  transmits NPA-NXX, which is shared with up to ten thousand subscribers and
  is not the subject's identifier; the record says which of the two happened.
- API keys are never logged, never committed, and never written into the
  warehouse or the cache.

### Unmeasured is not clean

Two scorers share one record and report `missing_inputs` separately from a low
score. A synthetic-identity number is scored on *absence*, so "came back clean"
and "was never checked" must stay distinguishable everywhere they surface —
including the serialised JSONL and CSV, not only the summary table.

### Fail loudly rather than quietly

A short extraction, an unmapped column, or an unknown enum is logged or raised,
never dropped. A source that silently discards unparseable data is a bug: log
the unmapped value. A wrong provider in an enforcement table is worse than a
missing one, and a silently short extraction is worse than a loud failure.

### Sources fail independently

One source failing never kills an enrichment. Failures land in
`sources_failed`, and the record still carries everything else.

### Tests never touch the network, or the machine

`respx` for HTTP, small committed fixtures for bulk files, truncated to a few
hundred rows. Tests also start from stock configuration pointed at a warehouse
that does not exist — otherwise a machine that has actually run `sync` answers
mocked lookups from real data, and configured API keys change what passes.

### Conventions worth knowing

- Async throughout; keep the semaphore-based concurrency model.
- Prefer `pathlib` over string paths.
- Prefer `str.removeprefix`/`removesuffix` over `lstrip`/`rstrip` for prefix
  and suffix work — `lstrip` strips a character *set*, not a prefix, and that
  distinction has already caused one latent bug here (`'+11115551212'` became
  `'5551212'`).
- Bulk data files, the DuckDB file, and the cache are gitignored. Commit
  truncated fixtures, never full datasets.
- Existing commands and flags keep working; say so explicitly when the CLI
  surface changes.

## Reporting Issues

If a data source changes its format or blocks requests, please open an issue with:
- The command you ran
- The error output (with `--verbose`)
- When it last worked (if known)
