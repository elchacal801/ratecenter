## What this changes

## Why

## How it was checked

<!-- Tests added or changed. For a data source: what you saw running it against
     the live publisher, and that the fixture is cut from the real file. -->

## Checklist

- [ ] `ruff check src/ tests/` and `pytest` pass
- [ ] Nothing new transmits a subject's number without an opt-in and a `disclosures` entry
- [ ] Unparseable or missing data is logged or raised, never dropped
- [ ] Existing commands, flags, and output fields still work, or `CHANGELOG.md` says what changed
- [ ] `CHANGELOG.md` updated
