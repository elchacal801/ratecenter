"""Telnyx LRN, freecnam, and the selective verification flow."""

import json

import httpx
import pytest
import respx

from phonenum_osint.config import Config, set_config
from phonenum_osint.sources import freecnam, telnyx
from phonenum_osint.verify import (
    load_candidates,
    project_cost,
    select_by_band,
    summarize,
    verify_targets,
)

TELNYX_URL = "https://api.telnyx.com/v2/number_lookup/+12252240001"

TELNYX_RESPONSE = {
    "data": {
        "phone_number": "+12252240001",
        "carrier": {"name": "Bandwidth", "type": "voip"},
        "portability": {
            "lrn": "2252240000",
            "spid": "153F",
            "spid_carrier_name": "BANDWIDTH.COM CLEC LLC",
            "ported_status": "Y",
            "ported_date": "2024-03-11",
            "ocn": "153F",
            "line_type": "voip",
        },
    }
}


@pytest.fixture(autouse=True)
def fast_config():
    cfg = Config()
    cfg.rate_limits.default_interval = 0.0
    cfg.rate_limits.freecnam_interval = 0.0
    cfg.sources.freecnam.min_interval = 0.0
    cfg.sources.telnyx.api_key = "KEY123"
    set_config(cfg)
    yield cfg
    set_config(Config())


class TestTelnyx:
    @respx.mock
    async def test_parses_lrn_and_porting(self):
        respx.get(url__startswith=TELNYX_URL).mock(
            return_value=httpx.Response(200, json=TELNYX_RESPONSE)
        )
        async with httpx.AsyncClient() as client:
            result = await telnyx.lookup(client, "+12252240001")

        assert result["lrn"] == "2252240000"
        assert result["ported"] is True
        assert result["ported_date"] == "2024-03-11"
        assert result["current_spid"] == "153F"
        assert result["current_spid_carrier"] == "BANDWIDTH.COM CLEC LLC"

    @respx.mock
    async def test_sends_bearer_auth(self):
        route = respx.get(url__startswith=TELNYX_URL).mock(
            return_value=httpx.Response(200, json=TELNYX_RESPONSE)
        )
        async with httpx.AsyncClient() as client:
            await telnyx.lookup(client, "+12252240001")
        assert route.calls[0].request.headers["Authorization"] == "Bearer KEY123"

    @respx.mock
    async def test_not_ported_is_false_not_none(self):
        payload = json.loads(json.dumps(TELNYX_RESPONSE))
        payload["data"]["portability"]["ported_status"] = "N"
        respx.get(url__startswith=TELNYX_URL).mock(
            return_value=httpx.Response(200, json=payload)
        )
        async with httpx.AsyncClient() as client:
            result = await telnyx.lookup(client, "+12252240001")
        assert result["ported"] is False

    @respx.mock
    async def test_unmapped_ported_status_is_logged_not_guessed(self, caplog):
        payload = json.loads(json.dumps(TELNYX_RESPONSE))
        payload["data"]["portability"]["ported_status"] = "MAYBE"
        respx.get(url__startswith=TELNYX_URL).mock(
            return_value=httpx.Response(200, json=payload)
        )
        with caplog.at_level("WARNING"):
            async with httpx.AsyncClient() as client:
                result = await telnyx.lookup(client, "+12252240001")

        assert result["ported"] is None
        assert "unmapped ported_status" in caplog.text

    @respx.mock
    async def test_reports_its_own_cost(self):
        respx.get(url__startswith=TELNYX_URL).mock(
            return_value=httpx.Response(200, json=TELNYX_RESPONSE)
        )
        async with httpx.AsyncClient() as client:
            result = await telnyx.lookup(client, "+12252240001")
        assert result["cost_usd"] == pytest.approx(0.0015)

    async def test_skips_without_api_key(self):
        cfg = Config()
        set_config(cfg)
        async with httpx.AsyncClient() as client:
            result = await telnyx.lookup(client, "+12252240001")
        assert result["_skipped"] is True

    @respx.mock
    async def test_http_error_is_a_failure_with_detail(self):
        respx.get(url__startswith=TELNYX_URL).mock(
            return_value=httpx.Response(
                401, json={"errors": [{"detail": "Invalid API key"}]}
            )
        )
        async with httpx.AsyncClient() as client:
            result = await telnyx.lookup(client, "+12252240001")
        assert result["_failed"] is True
        assert "Invalid API key" in result["_reason"]


class TestFreecnam:
    @respx.mock
    async def test_returns_the_cnam_string(self, tmp_cache):
        respx.get(url__startswith="https://freecnam.org/dip").mock(
            return_value=httpx.Response(200, text="ACME PLUMBING")
        )
        async with httpx.AsyncClient() as client:
            result = await freecnam.lookup(client, tmp_cache, "+12252240001")
        assert result["cnam"] == "ACME PLUMBING"

    @respx.mock
    async def test_strips_the_plus_from_the_query(self, tmp_cache):
        route = respx.get(url__startswith="https://freecnam.org/dip").mock(
            return_value=httpx.Response(200, text="ACME")
        )
        async with httpx.AsyncClient() as client:
            await freecnam.lookup(client, tmp_cache, "+12252240001")
        assert route.calls[0].request.url.params["q"] == "12252240001"

    @respx.mock
    async def test_rejects_anything_longer_than_a_cnam_field(self, tmp_cache):
        respx.get(url__startswith="https://freecnam.org/dip").mock(
            return_value=httpx.Response(200, text="<html>rate limit exceeded</html>")
        )
        async with httpx.AsyncClient() as client:
            result = await freecnam.lookup(client, tmp_cache, "+12252240001")
        assert result["cnam"] is None

    @pytest.mark.parametrize("body", ["", "UNKNOWN", "not found", "n/a"])
    @respx.mock
    async def test_empty_sentinels_are_none(self, tmp_cache, body):
        respx.get(url__startswith="https://freecnam.org/dip").mock(
            return_value=httpx.Response(200, text=body)
        )
        async with httpx.AsyncClient() as client:
            result = await freecnam.lookup(client, tmp_cache, "+12252240001")
        assert result["cnam"] is None

    @respx.mock
    async def test_outage_is_a_skip_not_a_failure(self, tmp_cache):
        respx.get(url__startswith="https://freecnam.org/dip").mock(
            return_value=httpx.Response(503, text="down")
        )
        async with httpx.AsyncClient() as client:
            result = await freecnam.lookup(client, tmp_cache, "+12252240001")
        assert result["_skipped"] is True
        assert "_failed" not in result

    @respx.mock
    async def test_response_is_cached(self, tmp_cache):
        route = respx.get(url__startswith="https://freecnam.org/dip").mock(
            return_value=httpx.Response(200, text="ACME")
        )
        async with httpx.AsyncClient() as client:
            await freecnam.lookup(client, tmp_cache, "+12252240001")
            await freecnam.lookup(client, tmp_cache, "+12252240001")
        assert route.call_count == 1

    async def test_disabled_in_config(self, tmp_cache, fast_config):
        fast_config.sources.freecnam.enabled = False
        set_config(fast_config)
        async with httpx.AsyncClient() as client:
            result = await freecnam.lookup(client, tmp_cache, "+12252240001")
        assert result["_skipped"] is True

    def test_rate_limited_more_conservatively_than_other_sources(self, fast_config):
        from phonenum_osint.http_client import _get_interval

        cfg = Config()
        set_config(cfg)
        assert _get_interval("freecnam.org") > _get_interval("example.com")


def _scored(e164: str, fraud: str, synth: str, evaluated: int = 5) -> dict:
    def score(band: str) -> dict:
        return {
            "score": {"high": 80, "medium": 50, "low": 10}[band],
            "band": band,
            "contributions": [],
            "missing_inputs": [],
            "coverage": {"signals_evaluated": evaluated, "signals_total": 10},
        }

    return {"e164": e164, "fraud_score": score(fraud), "synthetic_identity_score": score(synth)}


class TestSelection:
    def test_selects_high_band_by_default(self):
        candidates = [
            _scored("+15551110001", "high", "low"),
            _scored("+15551110002", "low", "low"),
        ]
        selected = select_by_band(candidates)
        assert [r["e164"] for r in selected] == ["+15551110001"]

    def test_either_score_can_select_a_number(self):
        candidates = [_scored("+15551110003", "low", "high")]
        assert len(select_by_band(candidates)) == 1

    def test_records_why_each_number_was_selected(self):
        selected = select_by_band([_scored("+15551110001", "high", "high")])
        assert "fraud_score=80 (high)" in selected[0]["selected_because"]
        assert "synthetic_identity_score=80 (high)" in selected[0]["selected_because"]

    def test_multiple_bands(self):
        candidates = [
            _scored("+15551110001", "high", "low"),
            _scored("+15551110002", "medium", "low"),
            _scored("+15551110003", "low", "low"),
        ]
        selected = select_by_band(candidates, bands=["high", "medium"])
        assert len(selected) == 2

    def test_unmeasured_is_excluded_by_default(self):
        """An unmeasured score must not be silently treated as low or high."""
        candidates = [_scored("+15551110004", "low", "low", evaluated=0)]
        assert select_by_band(candidates, bands=["low"]) == []
        assert len(select_by_band(candidates, bands=["low"], include_unmeasured=True)) == 1

    def test_unscored_records_are_ignored(self):
        assert select_by_band([{"e164": "+15551110005"}]) == []


class TestCandidateLoading:
    def test_reads_an_investigation_report(self, tmp_path):
        path = tmp_path / "investigation.json"
        path.write_text(json.dumps({"providers": [_scored("+15551110001", "high", "low")]}))
        assert len(load_candidates(path)) == 1

    def test_reads_enrich_jsonl(self, tmp_path):
        path = tmp_path / "enriched.jsonl"
        path.write_text("\n".join(json.dumps(_scored(f"+155511100{i}", "high", "low"))
                                  for i in range(3)))
        assert len(load_candidates(path)) == 3

    def test_empty_file_is_empty(self, tmp_path):
        path = tmp_path / "empty.json"
        path.write_text("")
        assert load_candidates(path) == []


class TestCostProjection:
    def test_projects_from_per_package_pricing(self, fast_config):
        plan = project_cost(100, use_telnyx=True, use_twilio=True)
        # Telnyx 100 x 0.0015 = 0.15; Twilio 100 x 0.018 = 1.80
        assert plan["total_usd"] == pytest.approx(1.95, abs=0.01)
        assert plan["numbers"] == 100

    def test_lrn_only_is_the_cheap_tier(self, fast_config):
        plan = project_cost(1000, use_telnyx=True, use_twilio=False)
        assert plan["total_usd"] == pytest.approx(1.50, abs=0.01)

    def test_old_flat_rate_would_have_been_five_times_higher(self, fast_config):
        """1,000 numbers: $18 at real pricing, $40 under the old assumption."""
        plan = project_cost(1000, use_telnyx=False, use_twilio=True)
        assert plan["total_usd"] == pytest.approx(18.0, abs=0.01)
        assert plan["total_usd"] < 1000 * 0.04

    def test_unpriced_packages_are_declared(self, fast_config):
        plan = project_cost(10, use_telnyx=False, use_twilio=True)
        assert set(plan["unpriced_packages"]) == {"line_status", "sim_swap"}


class TestVerifyTargets:
    @respx.mock
    async def test_runs_both_tiers_and_records_cost(self, fast_config):
        fast_config.sources.twilio.account_sid = "AC"
        fast_config.sources.twilio.auth_token = "tok"
        set_config(fast_config)

        respx.get(url__startswith="https://api.telnyx.com").mock(
            return_value=httpx.Response(200, json=TELNYX_RESPONSE)
        )
        respx.get(url__startswith="https://lookups.twilio.com").mock(
            return_value=httpx.Response(
                200,
                json={"line_type_intelligence": {"carrier_name": "Bandwidth",
                                                 "type": "nonFixedVoip"}},
            )
        )
        targets = [dict(_scored("+12252240001", "high", "high"), selected_because="fraud=high")]
        results = await verify_targets(targets)

        assert results[0]["verify_status"] == "ok"
        assert results[0]["lrn"] == "2252240000"
        assert results[0]["line_type"] == "nonFixedVoip"
        assert results[0]["lookup_costs"]["telnyx"] == pytest.approx(0.0015)

    @respx.mock
    async def test_summary_reports_projected_and_actual_spend(self, fast_config, tmp_path):
        respx.get(url__startswith="https://api.telnyx.com").mock(
            return_value=httpx.Response(200, json=TELNYX_RESPONSE)
        )
        targets = [dict(_scored("+12252240001", "high", "low"))]
        plan = project_cost(1, use_telnyx=True, use_twilio=False)
        results = await verify_targets(targets, use_twilio=False)
        summary = summarize(results, plan, tmp_path / "report.json")

        assert summary["results"]["verified"] == 1
        assert summary["results"]["ported_count"] == 1
        assert summary["actual_cost_usd"] == pytest.approx(0.0015)
        assert summary["projected_cost"]["total_usd"] == pytest.approx(0.0)

    async def test_record_without_a_number_is_skipped(self, fast_config):
        results = await verify_targets([{"selected_because": "fraud=high"}])
        assert results[0]["verify_status"] == "skipped"
