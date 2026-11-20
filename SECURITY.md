# Security

## Reporting a vulnerability

Report it privately through GitHub's
[security advisory form](https://github.com/elchacal801/phonenum-osint/security/advisories/new)
rather than a public issue.

## What counts

This tool handles identifiers that can belong to a live investigation, so the
following are treated as vulnerabilities, not ordinary bugs:

- A subject's number reaching a third party without the opt-in the
  documentation says is required, or without a matching entry in the record's
  `disclosures`.
- An API key appearing in a log line, an output file, the cache, or the
  warehouse.
- A crafted bulk file, enforcement document, or API response causing code
  execution, or a write outside the warehouse and cache directories.

A source returning wrong data, or a parser misreading a published file, is a
correctness bug: open a normal issue.

## What the tool does not protect

- `~/.phonenum-osint/config.toml` holds API keys in plain text. Restrict it to
  your own user.
- The warehouse and the response cache are unencrypted. The cache holds
  responses keyed by the numbers you looked up, so it is a record of who you
  investigated. Keep both on storage you trust, and clear the cache when a
  case closes.
- Output files contain everything the run learned. Handling them is yours.
