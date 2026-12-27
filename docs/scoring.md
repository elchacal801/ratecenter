# Scoring

Every record has two scores from 0 to 100, each with a band, the reasons, and what could not be checked.

- **`fraud_score`** asks whether a number is being used for abuse: complaints about it, how many are recent, whether they agree on a subject, complaints about its neighbours, an FCC order against its carrier, a foreign carrier.
- **`synthetic_identity_score`** asks whether a number looks set up for an identity that is not real: a number rented online, a block opened lately, a public site that shows its texts, a place that does not fit the claimed one, and no trace anywhere else.

They pull in opposite directions. A long complaint history raises the first and lowers the second, so one combined score would make a clean number bought for a scheme look good.

**The weights are starting points.** They have not been measured against a set of known cases, because none is public. Use a band to decide what to look at first, never as a finding. [`calibrate`](#calibrate) measures them against cases you have closed.

## Read the band with its coverage

```json
{
  "score": 34, "band": "low",
  "contributions": [
    {"signal": "voip_wholesaler", "weight": 2.0, "value": "Bandwidth.com",
     "note": "OCN belongs to Bandwidth.com (Google Voice; voip.ms)"}
  ],
  "missing_inputs": ["non_fixed_voip: line type unknown (needs Twilio Line Type Intelligence or IPQS)"],
  "coverage": {"signals_evaluated": 3, "signals_total": 12}
}
```

A score is worked out over the signals that could be checked. "Low, 3 of 12" means nine were never looked at, and `missing_inputs` says which and why. When none could be checked the band is `unmeasured` and the score is empty, in the file as well as on screen, so a spreadsheet filter cannot read an unexamined number as a clean one.

## Enough complaints decide by themselves

A clean carrier must not talk down a number that hundreds of people reported, so these counts set a band whatever else is known, and `floor_reason` says so:

| Band | FTC complaints, last 30 days | FCC complaints, past year |
|---|---|---|
| at least medium | 6 | 10 |
| high | 50 | 25 |

They are counts, not rates worked out from less: three complaints in a week are three, not twelve a month. "Last 30 days" is measured from the newest day in the database, so an old burst stops counting. If the database holds fewer than 30 days, the count is of what it holds.

Checked in December 2026 against numbers known to be legitimate, none of 5,391 hospital numbers reached medium, and one of 35 public lines scammers like to imitate did: American Express, with 10 FTC complaints in two weeks. That is the limit of this evidence. **Caller ID can be faked**, and complaints about a famous number may be about somebody imitating it.

## Common facts do not decide

Some facts are true of too many ordinary numbers to mean anything alone. They are reported and counted, and there is a ceiling on what they can do by themselves:

| Score | Common facts | If nothing rarer fired |
|---|---|---|
| fraud | carrier rents numbers to online services; number shown to people and never given out as one to call | stays below medium |
| synthetic identity | **1.** number is from somewhere else (by distance, state, or both) **2.** carrier rents numbers to online services **3.** block opened lately **4.** no caller name, listing, or complaint anywhere | one stays below medium, two stay below high |

**People move and keep their number.** In a test of 1,181 numbers from outside Colorado, held against an address in Denver, 81% used to come out medium or high when the address was given as coordinates. 4% do now, all of them in newly opened blocks as well.

About a quarter of US numbers are held by a carrier that rents them to online services. So are 73% of the numbers people first complained about to the FCC after October 2025, and 3% of hospital and nursing-home numbers. That makes the fact worth counting, and worth nothing alone.

## The age of a complaint

- **FTC** complaints reach back as far as the database has been reading them, at most about a year. `ftc_window_start` and `ftc_window_end` are on every record.
- **FCC** complaints reach back to October 2014. A number may have had several holders since, so only the past year can set a band; `fcc_last_complaint` gives the date of the newest.
- **Neighbours.** `block_complaint_density` counts how many of the thousand numbers around this one were ever complained about. All years count, on purpose: in a comparison of complained-about and random numbers, leaving out the older years made the two harder to tell apart.

## `calibrate`

Measures the weights against cases you have closed.

```bash
ratecenter enrich -i closed_cases.txt -o enriched.jsonl
ratecenter calibrate enriched.jsonl labels.csv --model fraud
ratecenter calibrate enriched.jsonl labels.csv --model synthetic --toml weights.toml
```

`labels.csv` is `number,label`, one row per number whose answer you already know (`1`/`0`, `fraud`/`clean`, `true`/`false`). For each signal the report shows how often it fired on your positives and on your negatives, how often it could not be evaluated at all, and the weight that evidence supports:

The figures below are an illustration of the layout, not a measurement:

```
Signal                 Fired on positives  Fired on negatives  Unmeasured  Weight  Suggested
complaint_count              41/48 (85%)          3/52 (6%)            0       2       4.1
provider_enforcement         19/48 (40%)          1/52 (2%)            0       3       4.6
provider_foreign             12/48 (25%)         9/52 (17%)            0     1.5       0.7
sim_swap_recent                        -                  -          100       2      kept
```

It changes nothing. `--toml` writes the suggestion as a `config.toml` section for you to review and paste.

What it is and is not:

- **A signal is only re-weighted when there is evidence.** Below `--min-support` evaluated cases in each class (10 by default) the current weight is kept and the row says so. A signal that fires no more often on positives than negatives goes to zero.
- **The total weight is held fixed**, so scores stay comparable before and after: weight moves between signals rather than inflating.
- **It is not a trained model.** Each signal is weighed alone, as a log-likelihood ratio, as if signals were independent. They are not — a number with complaint velocity has a complaint count — so correlated signals are each credited with the same evidence.
- **The reported improvement is an upper bound.** AUC under the suggested weights is measured on the cases they were derived from. Hold cases back and score those before adopting anything.
