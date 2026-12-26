"""Tests for the configuration system."""

from pathlib import Path

from ratecenter.config import Config, get_config, load_config, set_config


class TestConfigDefaults:
    def test_default_config(self):
        cfg = Config()
        assert cfg.default_concurrency == 5
        assert cfg.rate_limits.default_interval == 1.0
        assert cfg.rate_limits.robokiller_interval == 2.0
        assert cfg.cache.ttl_days == 30
        # Twilio is priced per package, not per lookup.
        assert cfg.sources.twilio.cost_for() == 0.018
        assert cfg.sources.telnyx.cost_per_lookup == 0.0015

    def test_twilio_not_available_by_default(self):
        cfg = Config()
        assert cfg.sources.twilio.is_available() is False

    def test_ipqs_not_available_by_default(self):
        cfg = Config()
        assert cfg.sources.ipqs.is_available() is False

    def test_numverify_not_available_by_default(self):
        cfg = Config()
        assert cfg.sources.numverify.is_available() is False

    def test_ftc_not_available_by_default(self):
        cfg = Config()
        assert cfg.sources.ftc.is_available() is False


class TestConfigEnvOverrides:
    def test_twilio_env_override(self, monkeypatch):
        monkeypatch.setenv("TWILIO_ACCOUNT_SID", "test_sid")
        monkeypatch.setenv("TWILIO_AUTH_TOKEN", "test_token")
        # Reset singleton
        set_config(None)
        cfg = load_config(Path("/nonexistent/path.toml"))
        assert cfg.sources.twilio.is_available() is True
        assert cfg.sources.twilio.account_sid == "test_sid"
        assert cfg.sources.twilio.auth_token == "test_token"

    def test_ipqs_env_override(self, monkeypatch):
        monkeypatch.setenv("IPQS_API_KEY", "test_key")
        cfg = load_config(Path("/nonexistent/path.toml"))
        assert cfg.sources.ipqs.is_available() is True
        assert cfg.sources.ipqs.api_key == "test_key"

    def test_numverify_env_override(self, monkeypatch):
        monkeypatch.setenv("NUMVERIFY_API_KEY", "test_key")
        cfg = load_config(Path("/nonexistent/path.toml"))
        assert cfg.sources.numverify.is_available() is True

    def test_ftc_env_override(self, monkeypatch):
        monkeypatch.setenv("FTC_DATA_GOV_API_KEY", "test_key")
        cfg = load_config(Path("/nonexistent/path.toml"))
        assert cfg.sources.ftc.is_available() is True


class TestConfigFile:
    def test_load_toml(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text("""
[cache]
ttl_days = 7

[rate_limits]
robokiller_interval = 3.0

[sources.twilio]
packages = ["line_type_intelligence"]

[sources.telnyx]
cost_per_lookup = 0.002
""")
        cfg = load_config(config_file)
        assert cfg.cache.ttl_days == 7
        assert cfg.rate_limits.robokiller_interval == 3.0
        assert cfg.sources.twilio.packages == ["line_type_intelligence"]
        assert cfg.sources.twilio.cost_for() == 0.008
        assert cfg.sources.telnyx.cost_per_lookup == 0.002

    def test_missing_config_file_uses_defaults(self, tmp_path):
        cfg = load_config(tmp_path / "nonexistent.toml")
        assert cfg.default_concurrency == 5


class TestSetConfig:
    def test_set_and_get(self):
        custom = Config(default_concurrency=10)
        set_config(custom)
        assert get_config().default_concurrency == 10
        # Reset
        set_config(None)


class TestConfigCommand:
    """The `config` command itself.

    It reports what is configured and how much a lookup costs, and it is the
    last step of the documented setup sequence, so a crash here is the first
    thing an operator meets. Nothing exercised the command end to end, which
    is how a call to a method that does not exist survived.
    """

    def test_config_command_runs(self, tmp_path, monkeypatch):
        from typer.testing import CliRunner

        from ratecenter.cli import app

        monkeypatch.setenv("RATECENTER_DB_PATH", str(tmp_path / "t.duckdb"))
        result = CliRunner().invoke(app, ["config"])
        assert result.exit_code == 0, result.output

    def test_config_command_reports_the_twilio_package_cost(self, tmp_path, monkeypatch):
        from typer.testing import CliRunner

        from ratecenter.cli import app

        monkeypatch.setenv("RATECENTER_DB_PATH", str(tmp_path / "t.duckdb"))
        result = CliRunner().invoke(app, ["config"])
        assert result.exit_code == 0, result.output
        # Priced packages are summed; the ones Twilio publishes no rate for are
        # named rather than counted as free.
        assert "0.018" in result.output
        assert "line_status" in result.output
        assert "sim_swap" in result.output


class TestRename:
    """The project was `phonenum-osint`; an existing install must keep working."""

    def test_the_old_directory_is_used_while_it_is_the_only_one(self, tmp_path, monkeypatch):
        from ratecenter import paths

        monkeypatch.setattr(paths.Path, "home", lambda: tmp_path)
        (tmp_path / ".phonenum-osint").mkdir()
        assert paths.config_dir() == tmp_path / ".phonenum-osint"

    def test_the_new_directory_wins_once_it_exists(self, tmp_path, monkeypatch):
        from ratecenter import paths

        monkeypatch.setattr(paths.Path, "home", lambda: tmp_path)
        (tmp_path / ".phonenum-osint").mkdir()
        (tmp_path / ".ratecenter").mkdir()
        assert paths.config_dir() == tmp_path / ".ratecenter"

    def test_a_fresh_machine_gets_the_new_name(self, tmp_path, monkeypatch):
        from ratecenter import paths

        monkeypatch.setattr(paths.Path, "home", lambda: tmp_path)
        assert paths.config_dir() == tmp_path / ".ratecenter"
        assert paths.cache_dir() == tmp_path / ".cache" / "ratecenter"

    def test_the_old_environment_variable_still_points_at_the_warehouse(
        self, tmp_path, monkeypatch
    ):
        from ratecenter import paths

        monkeypatch.setenv("PHONENUM_OSINT_DB_PATH", str(tmp_path / "old.duckdb"))
        assert paths.db_path_from_env() == tmp_path / "old.duckdb"
        monkeypatch.setenv("RATECENTER_DB_PATH", str(tmp_path / "new.duckdb"))
        assert paths.db_path_from_env() == tmp_path / "new.duckdb"
