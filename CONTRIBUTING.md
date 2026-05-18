# Contributing to phonenum-osint

Thanks for your interest in contributing! This tool is built for OSINT investigators and fraud analysts who need reliable phone number intelligence.

## Development Setup

```bash
git clone https://github.com/YOUR_USERNAME/phonenum-osint.git
cd phonenum-osint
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

1. Create `src/phonenum_osint/sources/your_source.py`
2. Implement an async function that takes `(client, cache, ...)` and returns a dict
3. Add fields to `PhoneEnrichment` model in `models.py`
4. Wire it into the pipeline in `enricher.py`
5. Add mock-based tests in `tests/test_your_source.py`
6. Document the source in README.md

## Guidelines

- All sources must degrade gracefully — never crash the pipeline
- Respect robots.txt and rate limits for scraped sources
- Cache responses where appropriate (use `ResponseCache`)
- Use the custom exception types in `exceptions.py`
- Keep CLI output clean — use `logger.debug()` for verbose info

## Reporting Issues

If a data source changes its format or blocks requests, please open an issue with:
- The command you ran
- The error output (with `--verbose`)
- When it last worked (if known)
