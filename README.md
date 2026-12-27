# ratecenter

**Offline telecom intelligence for US and Canadian phone numbers.** Who a number was assigned to, the company behind that carrier, and what the FCC has on record about it, answered from public data on your own disk without sending the number anywhere.

[![CI](https://github.com/elchacal801/ratecenter/actions/workflows/ci.yml/badge.svg)](https://github.com/elchacal801/ratecenter/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/ratecenter.svg)](https://pypi.org/project/ratecenter/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

```bash
pip install ratecenter
ratecenter sync --prebuilt              # the finished database, about 100 MB
ratecenter enrich -n "202-456-1414"     # answered on your machine
ratecenter investigate -i numbers.txt   # what a list has in common
```

![Output of ratecenter investigate: numbers grouped by shared block, carrier and place, and one carrier with an FCC removal on record](https://raw.githubusercontent.com/elchacal801/ratecenter/master/docs/img/investigate.png)

*Real output for a made-up list, last digits hidden.*

## What it is for

Most phone lookup tools forward the number to somebody's API. That costs money for each one, and tells a third party who you are looking at. Much of the data underneath is public: the numbering administrators publish who holds each block of numbers, and the FCC publishes who those carriers are, which ones it has acted against, and the complaints it receives. `ratecenter` keeps a copy and joins it.

- **Triage a list.** Thousands of numbers in about a minute, free: carrier, company, place, complaints, and two scores that give their reasons.
- **Find what connects them.** Numbers from one block, one carrier, or one corporate family, and carriers registered under one contact number.
- **Follow a carrier past its name.** Number, block holder, FCC filing, holding company, enforcement record, each with the document it came from.
- **Keep the subject private.** Nothing is sent unless you ask for it, and every record lists what was sent, to whom, and when.
- **Put it behind an agent.** An [MCP server](docs/mcp.md) answers the same questions, offline.

It is a first pass. It narrows a list to the few numbers worth a paid lookup, a subpoena, or a phone call.

## What this cannot tell you

- **Who uses a number.** There are no subscriber names here.
- **Who carries it today.** You get the carrier it was *assigned* to. The FCC counts [27.5% of assigned US numbers](https://docs.fcc.gov/public/attachments/DA-26-321A1.pdf) as moved to another one by the end of 2024. A [paid lookup](docs/data.md#what-a-paid-lookup-costs) shows the current one.
- **Whether a call came from it.** Caller ID can be faked. Complaints about a number may be about somebody imitating it.
- **Where somebody lives.** A rate centre is where a number was issued. People move and keep their number.
- **That a number is clean.** Finding nothing is the usual result for good and bad numbers alike. FTC complaints are only as deep as the database has been reading them, a few weeks in the published copy so far; FCC complaints go back to October 2014. Of nearly 2,000 carriers holding US blocks, about ten have an FCC removal or cease-and-desist on record.
- **How likely fraud is.** The scores are starting points that nobody has checked against known cases. [`calibrate`](docs/scoring.md#calibrate) lets you check them against yours.
- **Much outside the US and Canada.** Other +1 countries resolve to the country only. Canadian numbers have a carrier and a place, and little else: the FCC and FTC deal mostly with US ones.

## Using this lawfully

This is general information, not legal advice.

- **Do not decide about a person on this output.** It is not a consumer report, and nobody involved is a consumer reporting agency. In the US, checks used for employment, credit, housing, or insurance fall under the Fair Credit Reporting Act and state law.
- **A number is not a nationality.** The identity score was written with fake remote-worker schemes in mind. A foreign carrier, a rented number, or an area code from another state is a reason to verify, never a reason to reject. Screening people by such things can be unlawful discrimination.
- **A complaint is an allegation, and an FCC order is about a carrier**, not about its customers.
- **Personal data has rules.** Phone numbers, and lists of them, are personal data in many places. Keep only what you need, and have a lawful reason to hold it.
- **Online sources have terms.** `deep-scan`, RoboKiller, Telcodata, and web search read other people's sites. Check that your use is allowed before you turn them on.
- **Do not use it to harass, stalk, or find somebody who does not want to be found.**

## One number

```bash
ratecenter enrich -n "202-456-1414"      # the White House switchboard
```

Some of the fields in the record:

```json
{
  "e164": "+12024561414",
  "rate_center": "WSHNGTNZN1",
  "rate_center_state": "DC",
  "block_carrier": "VERIZON WASHINGTON DC, INC.",
  "provider_entity": "Verizon- Washington, D.C. Inc.",
  "provider_parent": "VERIZON COMMUNICATIONS INC",
  "provider_resolution": "ocn_name",
  "provider_enforcement": false,
  "fcc_complaint_count": 0,
  "ftc_complaint_count": 0,
  "ftc_window_start": "2026-12-08",
  "ftc_window_end": "2026-12-21",
  "disclosures": []
}
```

`provider_resolution` says how the company was found, the window says how far back the zero reaches, and an empty `disclosures` means nothing left the machine.

## Going further

```bash
ratecenter enrich -i numbers.txt --claimed-location "Denver, CO"   # compare with a claimed place
ratecenter enrich -i numbers.txt --watchlist known.csv             # flag numbers you already know
ratecenter graph -i numbers.txt --format graphml                   # for Gephi or Neo4j
ratecenter enrich -n "202-456-1414" --source telnyx                # who serves it now; sends the number
```

| Guide | What is in it |
|---|---|
| [Commands](docs/usage.md) | Every command, input and output formats, watchlists, the disclosure log |
| [The data](docs/data.md) | Sources, terms, sizes, building your own database, paid lookups, limits |
| [Scoring](docs/scoring.md) | What the two scores mean, what cannot raise them alone, calibration |
| [FCC enforcement](docs/enforcement.md) | Where the orders come from and how a carrier is matched to one |
| [AI agents](docs/mcp.md) | The MCP server and its spending limit |
| [Configuration](docs/configuration.md) | Settings, API keys, rate limits |

## Related tools

| Tool | What it does | Where this differs |
|---|---|---|
| [PhoneInfoga](https://github.com/sundowndev/phoneinfoga) | The best-known phone OSINT scanner. Its author calls it stable and unmaintained. | International, and looks for a number's footprint online. No block, company, or FCC data. |
| [Ignorant](https://github.com/megadose/ignorant) | Whether a number has accounts on some sites. | Asks about the user; this asks about the carrier. |
| [SpiderFoot](https://github.com/smicallef/spiderfoot) | General OSINT automation with phone modules. | Sends the number to other services. |
| [nanpa_lookup](https://github.com/evidlo/nanpa_lookup), [PhoneScoutNA](https://github.com/AmirAgassi/PhoneScoutNA) | Local lookups in the numbering files. | The closest in approach. This adds companies, enforcement, complaints, and lists. |
| Twilio, Telnyx, IPQS | Paid lookups. | They know the current carrier and line type, which this does not. Use them on what this flags. |

Checked in November and December 2026. If you know of something closer, please open an issue.

## Contributing

Bug reports and corrections to the data are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md). To report a security problem, see [SECURITY.md](SECURITY.md).

## License

MIT, see [LICENSE](LICENSE). Data sources have [their own terms](docs/data.md#data-and-its-terms).
