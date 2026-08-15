"""Configuration system — TOML config file + env var overrides."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

if sys.version_info >= (3, 11):
    import tomllib
else:
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib  # type: ignore[no-redef]

_DEFAULT_CONFIG_DIR = Path.home() / ".phonenum-osint"
_CONFIG_FILENAME = "config.toml"


class TwilioConfig(BaseModel):
    """Twilio Lookup v2 credentials and the packages to request.

    Lookup v2 is priced à la carte, so the package list is the cost lever.
    `line_status` and `sim_swap` are entitlement-gated: an account without
    approval gets the request rejected outright, and the source drops them and
    retries rather than losing carrier and CNAM with them.
    """

    account_sid: str | None = None
    auth_token: str | None = None
    cost_per_lookup: float = 0.04
    packages: list[str] = [
        "line_type_intelligence",
        "caller_name",
        "line_status",
        "sim_swap",
    ]

    # Approximate published per-package cost, USD. None means Twilio does not
    # publish a flat rate (it is negotiated or entitlement-gated) — better an
    # honest gap in a cost estimate than an invented number.
    package_costs: dict[str, float | None] = {
        "line_type_intelligence": 0.008,
        "caller_name": 0.01,
        "sms_pumping_risk": 0.0,
        "line_status": None,
        "sim_swap": None,
        "identity_match": 0.10,
    }

    def is_available(self) -> bool:
        return bool(self.account_sid and self.auth_token)

    def estimated_cost_per_lookup(self) -> tuple[float, list[str]]:
        """Sum the known package costs; report which ones have no published rate."""
        known = 0.0
        unknown: list[str] = []
        for package in self.packages:
            cost = self.package_costs.get(package)
            if cost is None:
                unknown.append(package)
            else:
                known += cost
        return round(known, 4), unknown


class IpqsConfig(BaseModel):
    api_key: str | None = None

    def is_available(self) -> bool:
        return bool(self.api_key)


class NumverifyConfig(BaseModel):
    api_key: str | None = None

    def is_available(self) -> bool:
        return bool(self.api_key)


class FtcConfig(BaseModel):
    api_key: str | None = None

    def is_available(self) -> bool:
        return bool(self.api_key)


class SourcesConfig(BaseModel):
    twilio: TwilioConfig = Field(default_factory=TwilioConfig)
    ipqs: IpqsConfig = Field(default_factory=IpqsConfig)
    numverify: NumverifyConfig = Field(default_factory=NumverifyConfig)
    ftc: FtcConfig = Field(default_factory=FtcConfig)


class RateLimitsConfig(BaseModel):
    default_interval: float = 1.0
    robokiller_interval: float = 2.0


class CacheConfig(BaseModel):
    dir: Path = Path.home() / ".cache" / "phonenum-osint"
    ttl_days: int = 30


class WarehouseConfig(BaseModel):
    """Local DuckDB holding the NANPA/FCC bulk data."""

    db_path: Path = _DEFAULT_CONFIG_DIR / "telecom.duckdb"
    max_age_days: int = 30
    # Prefer local bulk data over a network lookup when the prefix is present.
    prefer_local: bool = True


class ScoringConfig(BaseModel):
    """Weights and thresholds for the two scorers.

    These are STARTING POINTS, not validated thresholds. Nothing here has been
    calibrated against a labelled corpus; tune them against known-good cases
    before treating a band as a conclusion.

    Fraud signals — evidence of abuse:
      complaint_count          FTC Do-Not-Call complaints exist for the number
      complaint_velocity       complaints per 30 days across the reported window
      subject_concentration    complaints cluster on one scam subject
      block_complaint_density  neighbours in the same thousands block also reported
      provider_enforcement     provider declared a robocall government action
      provider_foreign         provider filed as a foreign voice service provider
      spoofing_indicator       seen as Caller ID but never as a callback number

    Synthetic-identity signals — evidence of provisioning for deception:
      non_fixed_voip           line type obtainable online, no address, no SIM
      geographic_inconsistency rate centre far from the claimed residence
      state_mismatch           rate centre in a different state than claimed
      recent_assignment        the block was handed to the carrier recently
      voip_wholesaler          OCN belongs to a known VoIP wholesaler
      no_cnam                  no caller-name listing
      no_business_listing      no business listing anywhere
      no_complaint_history     no complaint history at all
      line_inactive            carrier reports the line inactive
      reachable_but_inactive   resolves, but IPQS reports it inactive
    """

    fraud_weights: dict[str, float] = {
        "complaint_count": 2.0,
        "complaint_velocity": 2.0,
        "subject_concentration": 1.0,
        "block_complaint_density": 2.5,
        "provider_enforcement": 3.0,
        "provider_foreign": 1.5,
        "spoofing_indicator": 2.5,
    }
    synthetic_weights: dict[str, float] = {
        "non_fixed_voip": 3.0,
        "geographic_inconsistency": 2.5,
        "state_mismatch": 1.5,
        "recent_assignment": 2.0,
        "voip_wholesaler": 2.0,
        "no_cnam": 1.0,
        "no_business_listing": 1.0,
        "no_complaint_history": 0.5,
        "line_inactive": 1.0,
        "reachable_but_inactive": 1.0,
    }

    # Band cutoffs (score >= value)
    fraud_band_medium: int = 35
    fraud_band_high: int = 65
    synthetic_band_medium: int = 35
    synthetic_band_high: int = 65

    # Saturation points: the value at which a graded signal counts in full.
    complaint_count_saturation: int = 25
    complaint_velocity_saturation: float = 10.0
    block_density_saturation: float = 0.05
    subject_concentration_threshold: float = 0.5

    # A block assigned within this many months counts as recently provisioned.
    recent_assignment_months: int = 12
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
    if v := os.environ.get("PHONENUM_OSINT_DB_PATH"):
        cfg.warehouse.db_path = Path(v).expanduser()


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
