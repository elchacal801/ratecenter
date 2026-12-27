# Configuration

Nothing needs configuring: every setting has a default. To change one, create `~/.ratecenter/config.toml`. `ratecenter config` shows what is in force, which keys were found (never the keys), and how old each dataset is.

```toml
# A CSV of numbers you already know about, used on every run
# watchlist = "~/cases/known.csv"

[warehouse]
# db_path = "~/.ratecenter/telecom.duckdb"
max_age_days = 30               # `sync` skips a dataset newer than this

[cache]
ttl_days = 30

[rate_limits]
default_interval = 1.0          # seconds between requests to one site
robokiller_interval = 2.0

[scoring]
recent_assignment_months = 12   # a block assigned within this many months is recent
geo_distance_miles = 100.0      # farther than this from the claimed place is reported
disposable_recent_months = 12   # an older sighting is shown and not scored
fraud_band_medium = 35
fraud_band_high = 65
synthetic_band_medium = 35
synthetic_band_high = 65
# Complaints about the number itself that are enough for a band on their own
complaint_rate_medium = 6.0     # FTC complaints in the last 30 days of data
complaint_rate_high = 50.0
fcc_recent_medium = 10          # FCC complaints in the past year
fcc_recent_high = 25
# gazetteer_path = "~/data/2025_Gaz_place_national.txt"

[scoring.fraud_weights]
complaint_count = 2.0
complaint_velocity = 2.0
subject_concentration = 1.0
block_complaint_density = 2.5
provider_enforcement = 3.0
provider_foreign = 1.5
spoofing_indicator = 2.5
voip_wholesaler = 1.5
sim_swap_recent = 2.0
line_unreachable = 1.0
sms_pumping_risk = 1.5

[scoring.synthetic_weights]
non_fixed_voip = 3.0
geographic_inconsistency = 2.5
state_mismatch = 1.5
recent_assignment = 2.0
voip_wholesaler = 2.0
disposable_number = 3.0
no_cnam = 1.0
no_business_listing = 1.0
no_complaint_history = 0.5
line_inactive = 1.0
reachable_but_inactive = 1.0
no_sim_history = 1.0

[sources.twilio]
# Priced per package, so this list decides the cost.
packages = ["line_type_intelligence", "caller_name", "line_status", "sim_swap", "sms_pumping_risk"]

[sources.twilio.package_costs]
line_type_intelligence = 0.008
caller_name = 0.01
sms_pumping_risk = 0.0
identity_match = 0.10

[sources.telnyx]
cost_per_lookup = 0.0015
```

A table you leave out keeps its defaults, and so does a weight.

## API keys

All optional. Set them in the environment, which wins over the file:

```bash
export TELNYX_API_KEY=...           # who serves a number now, and whether it was ported
export TWILIO_ACCOUNT_SID=...       # line type, caller name
export TWILIO_AUTH_TOKEN=...
export IPQS_API_KEY=...
export NUMVERIFY_API_KEY=...
export FTC_DATA_GOV_API_KEY=...     # for `sync --source ftc_complaints`; free
export ANTHROPIC_API_KEY=...        # for `discover-enforcement --classify llm`
```

[.env.example](../.env.example) lists them with links. **The tool does not read a `.env` file**: load it with your shell or process manager. Keys can also go in `config.toml`, in plain text, so make that file readable only by you.

A key changes nothing by itself. `enrich` stays offline until you add `--source` or `--allow-network`. What each lookup costs is in [the data guide](data.md#what-a-paid-lookup-costs).

`RATECENTER_DB_PATH` points at another database.

## How online sources are asked

- One request a second to any one site, RoboKiller one every two seconds, five at a time over all sites.
- `robots.txt` is read before the first request to a site this tool scrapes, and followed.
- An answer is kept for `cache.ttl_days`. Paid answers are not cached.
