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
    account_sid: str | None = None
    auth_token: str | None = None
    cost_per_lookup: float = 0.04

    def is_available(self) -> bool:
        return bool(self.account_sid and self.auth_token)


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


class Config(BaseModel):
    sources: SourcesConfig = Field(default_factory=SourcesConfig)
    rate_limits: RateLimitsConfig = Field(default_factory=RateLimitsConfig)
    cache: CacheConfig = Field(default_factory=CacheConfig)
    warehouse: WarehouseConfig = Field(default_factory=WarehouseConfig)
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
