"""Configuration system — TOML config file + env var overrides."""

from __future__ import annotations

import logging
import os
import tomllib
from collections.abc import Iterable
from pathlib import Path

from pydantic import BaseModel, Field

from ratecenter import paths

logger = logging.getLogger(__name__)


_DEFAULT_CONFIG_DIR = paths.config_dir()
_CONFIG_FILENAME = "config.toml"


class TwilioConfig(BaseModel):
    """Twilio Lookup v2 credentials, packages, and per-package pricing.

    Lookup v2 is priced per package per request, so cost is a property of the
    package list, not a flat per-lookup number. The old single
    `cost_per_lookup = 0.04` was roughly 5x too pessimistic and made
    verify-sample ration against a budget that did not exist.

    `line_status` and `sim_swap` are entitlement-gated: an account without
    approval gets the request rejected outright, and the source drops them and
    retries rather than losing carrier and CNAM with them.
    """

    account_sid: str | None = None
    auth_token: str | None = None
    packages: list[str] = [
        "line_type_intelligence",
        "caller_name",
        "line_status",
        "sim_swap",
        # Free in North America — there is no reason not to ask.
        "sms_pumping_risk",
    ]

    # Published per-package cost, USD per request. Basic validation and
    # SMS Pumping Risk (North America) are free.
    package_costs: dict[str, float] = {
        "validation": 0.0,
        "sms_pumping_risk": 0.0,
        "line_type_intelligence": 0.008,
        "caller_name": 0.01,
        "identity_match": 0.10,
        # line_status and sim_swap are deliberately absent: Twilio publishes no
        # flat rate for them, so unpriced() names them rather than cost_for()
        # counting them as free.
    }

    def is_available(self) -> bool:
        return bool(self.account_sid and self.auth_token)

    def cost_for(self, packages: Iterable[str] | None = None) -> float:
        """Cost of one request for the given packages (default: configured)."""
        selected = list(packages) if packages is not None else self.packages
        return round(sum(self.package_costs.get(p, 0.0) for p in selected), 5)

    def unpriced(self, packages: Iterable[str] | None = None) -> list[str]:
        """Packages with no entry in the price table — cost is unknown, not zero."""
        selected = list(packages) if packages is not None else self.packages
        return [p for p in selected if p not in self.package_costs]


class TelnyxConfig(BaseModel):
    """Telnyx Number Lookup — LRN-only dips.

    LRN identifies the switch actually serving the number today, after any
    porting. That is a better signal than a carrier-name string: porting away
    from the original block assignee is exactly the discrepancy that matters.
    """

    api_key: str | None = None
    cost_per_lookup: float = 0.0015

    def is_available(self) -> bool:
        return bool(self.api_key)


class IpqsConfig(BaseModel):
    api_key: str | None = None

    def is_available(self) -> bool:
        return bool(self.api_key)


class NumverifyConfig(BaseModel):
    api_key: str | None = None

    def is_available(self) -> bool:
        return bool(self.api_key)


class FtcConfig(BaseModel):
    """The FTC Do Not Call complaint API, read by `sync --source ftc_complaints`.

    The key is a free api.data.gov key. It is used to pull the complaint
    corpus by date; no subject's number is ever part of a request.
    """

    api_key: str | None = None
    # How deep a corpus to build. Past complaint_window_min_days, so that no
    # complaints comes to mean something. A weekday is 150 to 330 requests, so
    # this takes dozens of syncs; each carries on from where the last stopped.
    backfill_days: int = 100
    # Stop before the key's hourly limit does. That is 1,000 on a standard key
    # by the published rule; in practice keys have been cut off after 220 to 500.
    max_requests: int = 900

    def is_available(self) -> bool:
        return bool(self.api_key)


class AnthropicConfig(BaseModel):
    """Reading published documents that are prose rather than tables.

    Used only by enforcement discovery, only when asked for by flag, and only
    ever on public government documents. No subject identifier is sent to it:
    the appendix extractor is deterministic and stays that way, and what a
    model is asked to do is classify a document and read a recipient out of a
    sentence.

    The model default is the current flagship rather than the cheapest option,
    because a wrong provider in an enforcement table is worse than a slow one.
    Both the model and the effort level are here to be changed.
    """

    api_key: str | None = None
    model: str = "claude-opus-5"
    # These documents are short and the questions are narrow, so the depth that
    # matters for hard reasoning buys little here. Raise it if extraction on an
    # unusual layout starts disagreeing with the document.
    effort: str = "low"
    max_tokens: int = 4096
    # Published rates, USD per million tokens, so a run can report its cost
    # rather than leaving it unmeasured. Update when pricing changes.
    input_cost_per_mtok: float = 5.00
    output_cost_per_mtok: float = 25.00

    def is_available(self) -> bool:
        import os

        return bool(self.api_key or os.environ.get("ANTHROPIC_API_KEY"))


class SourcesConfig(BaseModel):
    twilio: TwilioConfig = Field(default_factory=TwilioConfig)
    telnyx: TelnyxConfig = Field(default_factory=TelnyxConfig)
    ipqs: IpqsConfig = Field(default_factory=IpqsConfig)
    numverify: NumverifyConfig = Field(default_factory=NumverifyConfig)
    ftc: FtcConfig = Field(default_factory=FtcConfig)
    anthropic: AnthropicConfig = Field(default_factory=AnthropicConfig)


class RateLimitsConfig(BaseModel):
    default_interval: float = 1.0
    robokiller_interval: float = 2.0


class CacheConfig(BaseModel):
    dir: Path = Field(default_factory=paths.cache_dir)
    ttl_days: int = 30


class WarehouseConfig(BaseModel):
    """Local DuckDB holding the NANPA/FCC bulk data."""

    db_path: Path = _DEFAULT_CONFIG_DIR / "telecom.duckdb"
    max_age_days: int = 30
    # Where `sync --prebuilt` fetches a finished warehouse from. A `.sha256`
    # file must sit beside it. None means the project's own published build.
    prebuilt_url: str | None = None


class ScoringConfig(BaseModel):
    """Weights and thresholds for the two scorers.

    These are STARTING POINTS, not validated thresholds. Nothing here has been
    calibrated against a labelled corpus; tune them against known-good cases
    before treating a band as a conclusion.

    Fraud signals — evidence of abuse:
      complaint_count          FTC Do-Not-Call complaints exist for the number
      complaint_velocity       complaints per 30 days, over at least two weeks
      subject_concentration    complaints cluster on one scam subject
      block_complaint_density  neighbours in the same thousands block also reported
      provider_enforcement     provider declared a robocall government action
      provider_foreign         provider filed as a foreign voice service provider
      spoofing_indicator       seen as Caller ID but never as a callback number
      sms_pumping_risk         Twilio rates the number high-risk for SMS pumping
      sim_swap_recent          the SIM behind the number changed recently (ATO)
      line_unreachable         carrier says the line is not live, yet it is in
                               complaint traffic — consistent with spoof-only use
      voip_wholesaler          held by a wholesaler whose numbers anyone can rent
                               online. 73% of numbers first complained about after
                               October 2025, and 24% of all US numbers, so it
                               supports other evidence and never makes a medium
                               band by itself

    Synthetic-identity signals — evidence of provisioning for deception:
      non_fixed_voip           line type obtainable online, no address, no SIM
      geographic_inconsistency rate centre far from the claimed residence
      state_mismatch           rate centre in a different state than claimed
      recent_assignment        the block was handed to the carrier recently
      voip_wholesaler          OCN belongs to a known VoIP wholesaler
      disposable_number        recently on a site that shows its texts to anyone
      no_cnam                  no caller-name listing
      no_business_listing      no business listing anywhere
      no_complaint_history     no complaint history at all
      line_inactive            carrier reports the line inactive
      reachable_but_inactive   resolves, but IPQS reports it inactive
      no_sim_history           the SIM-swap dip ran and found no SIM history at
                               all, consistent with a number that never had one
    """

    fraud_weights: dict[str, float] = {
        "complaint_count": 2.0,
        "complaint_velocity": 2.0,
        "subject_concentration": 1.0,
        "block_complaint_density": 2.5,
        "provider_enforcement": 3.0,
        "provider_foreign": 1.5,
        "spoofing_indicator": 2.5,
        "sim_swap_recent": 2.0,
        "line_unreachable": 1.0,
        "sms_pumping_risk": 1.5,
        "voip_wholesaler": 1.5,
    }
    synthetic_weights: dict[str, float] = {
        "non_fixed_voip": 3.0,
        "geographic_inconsistency": 2.5,
        "state_mismatch": 1.5,
        "recent_assignment": 2.0,
        "voip_wholesaler": 2.0,
        "disposable_number": 3.0,
        "no_cnam": 1.0,
        "no_business_listing": 1.0,
        "no_complaint_history": 0.5,
        "line_inactive": 1.0,
        "reachable_but_inactive": 1.0,
        "no_sim_history": 1.0,
    }

    # Band cutoffs (score >= value)
    fraud_band_medium: int = 35
    fraud_band_high: int = 65
    synthetic_band_medium: int = 35
    synthetic_band_high: int = 65

    # Saturation points: the value at which a graded signal counts in full.
    complaint_count_saturation: int = 25
    # A zero from the FTC corpus only counts as "no complaints" once the
    # corpus spans at least this many days. Below it the signal is reported
    # as unmeasured: a week without complaints is not a clean history.
    complaint_window_min_days: int = 90
    # What a removal still counts for once the provider is registered again,
    # as a share of the provider_enforcement weight. Only when that one removal
    # is all there is on record.
    reinstated_scale: float = 0.5
    complaint_velocity_saturation: float = 10.0
    # A rate of complaints is never worked out over fewer days than this, so
    # that one complaint is not read as thirty a month.
    complaint_rate_min_days: int = 14
    # Complaints about the number itself that put it in a band on their own,
    # whatever is known about its carrier: FTC complaints per 30 days, and FCC
    # complaints in a year. Checked against 19,825 hospital and nursing-home
    # numbers (at most 2 a month) and 35 public lines that scammers imitate (at
    # most 17 a month from the FTC, 6 a year from the FCC).
    complaint_rate_medium: float = 6.0
    complaint_rate_high: float = 50.0
    fcc_recent_medium: int = 10
    fcc_recent_high: int = 25
    block_density_saturation: float = 0.05
    subject_concentration_threshold: float = 0.5
    # Complaints naming a subject before they can be said to agree on one.
    subject_concentration_min: int = 3
    # FCC complaints about a number before "never given as the number to call
    # back" says anything. After one or two it is only what most complaints
    # leave out, and it put one hospital in a hundred in the medium band.
    spoofing_min_complaints: int = 3

    # A block assigned within this many months counts as recently provisioned.
    recent_assignment_months: int = 12
    # A disposable number last seen longer ago than this is reported and not
    # scored: it has probably been issued to somebody else since.
    disposable_recent_months: int = 12
    # A SIM swap this recent counts as an account-takeover signal.
    sim_swap_recent_days: int = 30
    # Twilio SMS-pumping score at or above this counts as high risk (0-100).
    sms_pumping_threshold: int = 50
    # Rate centre further than this from the claimed location is inconsistent.
    geo_distance_miles: float = 100.0

    # Optional local gazetteer for turning a place name or ZIP into coordinates
    # (e.g. the US Census national places gazetteer). No network geocoding.
    gazetteer_path: Path | None = None


class Config(BaseModel):
    sources: SourcesConfig = Field(default_factory=SourcesConfig)
    rate_limits: RateLimitsConfig = Field(default_factory=RateLimitsConfig)
    cache: CacheConfig = Field(default_factory=CacheConfig)
    warehouse: WarehouseConfig = Field(default_factory=WarehouseConfig)
    scoring: ScoringConfig = Field(default_factory=ScoringConfig)
    default_concurrency: int = 5
    # A CSV of numbers you already know about, matched locally. See watchlist.py.
    watchlist: Path | None = None


def _env_overrides(cfg: Config) -> None:
    """Override config values with environment variables (secrets)."""
    if v := os.environ.get("TWILIO_ACCOUNT_SID"):
        cfg.sources.twilio.account_sid = v
    if v := os.environ.get("TWILIO_AUTH_TOKEN"):
        cfg.sources.twilio.auth_token = v
    if v := os.environ.get("IPQS_API_KEY"):
        cfg.sources.ipqs.api_key = v
    if v := os.environ.get("NUMVERIFY_API_KEY"):
        cfg.sources.numverify.api_key = v
    if v := os.environ.get("FTC_DATA_GOV_API_KEY"):
        cfg.sources.ftc.api_key = v
    if v := os.environ.get("TELNYX_API_KEY"):
        cfg.sources.telnyx.api_key = v
    if (db_path := paths.db_path_from_env()) is not None:
        cfg.warehouse.db_path = db_path


def load_config(config_path: Path | None = None) -> Config:
    """Load config from TOML file, then overlay environment variables."""
    if config_path is None:
        config_path = _DEFAULT_CONFIG_DIR / _CONFIG_FILENAME

    raw: dict = {}
    if config_path.exists():
        logger.debug("Loading config from %s", config_path)
        with open(config_path, "rb") as f:
            raw = tomllib.load(f)
    else:
        logger.debug("No config file at %s, using defaults", config_path)

    cfg = Config(**raw)
    _env_overrides(cfg)
    return cfg


# Module-level singleton, lazily loaded
_config: Config | None = None


def get_config() -> Config:
    """Get the global config singleton."""
    global _config
    if _config is None:
        _config = load_config()
    return _config


def set_config(cfg: Config) -> None:
    """Replace the global config (for testing or CLI override)."""
    global _config
    _config = cfg
