"""Twilio Lookup v2 package handling, with mocked HTTP."""

import httpx
import pytest
import respx

from phonenum_osint.config import Config, set_config
from phonenum_osint.sources import twilio_lookup

LOOKUP_URL = "https://lookups.twilio.com/v2/PhoneNumbers/+12252240001"

FULL_RESPONSE = {
    "phone_number": "+12252240001",
    "line_type_intelligence": {"carrier_name": "Bandwidth", "type": "nonFixedVoip"},
    "caller_name": {"caller_name": None, "caller_type": None},
    "line_status": {"status": "inactive"},
    "sim_swap": {
        "carrier_name": "Bandwidth",
        "last_sim_swap": {
            "last_sim_swap_date": "2026-08-01T12:00:00Z",
            "swapped_period": "PT24H",
            "swapped_in_period": True,
        },
    },
}


@pytest.fixture(autouse=True)
def twilio_config():
    cfg = Config()
    cfg.sources.twilio.account_sid = "AC_test"
    cfg.sources.twilio.auth_token = "token"
    cfg.rate_limits.default_interval = 0.0
    set_config(cfg)
    yield cfg
    set_config(Config())


class TestPackageRequest:
    @respx.mock
    async def test_requests_all_four_packages_by_default(self):
        route = respx.get(url__startswith=LOOKUP_URL).mock(
            return_value=httpx.Response(200, json=FULL_RESPONSE)
        )
        async with httpx.AsyncClient() as client:
            await twilio_lookup.lookup(client, "+12252240001")

        fields = route.calls[0].request.url.params["Fields"].split(",")
        assert fields == [
            "line_type_intelligence",
            "caller_name",
            "line_status",
            "sim_swap",
        ]

    @respx.mock
    async def test_package_list_is_configurable(self, twilio_config):
        twilio_config.sources.twilio.packages = ["line_type_intelligence"]
        set_config(twilio_config)
        route = respx.get(url__startswith=LOOKUP_URL).mock(
            return_value=httpx.Response(200, json=FULL_RESPONSE)
        )
        async with httpx.AsyncClient() as client:
            await twilio_lookup.lookup(client, "+12252240001")
        assert route.calls[0].request.url.params["Fields"] == "line_type_intelligence"


class TestParsing:
    @respx.mock
    async def test_parses_line_status_and_sim_swap(self):
        respx.get(url__startswith=LOOKUP_URL).mock(
            return_value=httpx.Response(200, json=FULL_RESPONSE)
        )
        async with httpx.AsyncClient() as client:
            result = await twilio_lookup.lookup(client, "+12252240001")

        assert result["line_status"] == "inactive"
        assert result["sim_swap_last_date"] == "2026-08-01T12:00:00Z"
        assert result["sim_swap_period"] == "PT24H"
        assert result["sim_swap_in_period"] is True
        assert result["line_type"] == "nonFixedVoip"

    @respx.mock
    async def test_records_which_packages_returned(self):
        respx.get(url__startswith=LOOKUP_URL).mock(
            return_value=httpx.Response(200, json=FULL_RESPONSE)
        )
        async with httpx.AsyncClient() as client:
            result = await twilio_lookup.lookup(client, "+12252240001")

        assert set(result["_packages_returned"]) == {
            "line_type_intelligence",
            "caller_name",
            "line_status",
            "sim_swap",
        }

    @respx.mock
    async def test_absent_package_is_not_reported_as_returned(self):
        payload = {k: v for k, v in FULL_RESPONSE.items() if k != "sim_swap"}
        respx.get(url__startswith=LOOKUP_URL).mock(
            return_value=httpx.Response(200, json=payload)
        )
        async with httpx.AsyncClient() as client:
            result = await twilio_lookup.lookup(client, "+12252240001")

        assert "sim_swap" not in result["_packages_returned"]
        assert result.get("sim_swap_last_date") is None

    @respx.mock
    async def test_sim_swap_carrier_backfills_when_lti_absent(self):
        payload = {
            "sim_swap": FULL_RESPONSE["sim_swap"],
            "line_status": {"status": "active"},
        }
        respx.get(url__startswith=LOOKUP_URL).mock(
            return_value=httpx.Response(200, json=payload)
        )
        async with httpx.AsyncClient() as client:
            result = await twilio_lookup.lookup(client, "+12252240001")
        assert result["current_carrier"] == "Bandwidth"


class TestEntitlementFallback:
    @respx.mock
    async def test_denied_package_is_dropped_and_lookup_retried(self):
        """One un-entitled package must not take carrier and CNAM with it."""
        denied = httpx.Response(
            400, json={"code": 60601, "message": "Not authorized for package"}
        )
        base_ok = httpx.Response(
            200,
            json={
                "line_type_intelligence": {"carrier_name": "Bandwidth", "type": "mobile"},
                "caller_name": {"caller_name": "ACME"},
            },
        )
        route = respx.get(url__startswith=LOOKUP_URL).mock(
            side_effect=[denied, base_ok]
        )
        async with httpx.AsyncClient() as client:
            result = await twilio_lookup.lookup(client, "+12252240001")

        assert route.call_count == 2
        assert result["current_carrier"] == "Bandwidth"
        assert result["cnam"] == "ACME"
        assert set(result["_packages_denied"]) == {"line_status", "sim_swap"}
        # The retry asks only for the base packages.
        retry_fields = route.calls[1].request.url.params["Fields"].split(",")
        assert retry_fields == ["line_type_intelligence", "caller_name"]

    @respx.mock
    async def test_non_package_error_is_not_retried(self):
        route = respx.get(url__startswith=LOOKUP_URL).mock(
            return_value=httpx.Response(404, json={"code": 20404, "message": "Not found"})
        )
        async with httpx.AsyncClient() as client:
            result = await twilio_lookup.lookup(client, "+12252240001")

        assert route.call_count == 1
        assert result["_failed"] is True
        assert result["_error_code"] == 20404

    @respx.mock
    async def test_per_package_error_object_is_ignored(self):
        payload = {
            "line_type_intelligence": {"carrier_name": "Bandwidth", "type": "mobile"},
            "sim_swap": {"code": 60601, "message": "not authorized"},
        }
        respx.get(url__startswith=LOOKUP_URL).mock(
            return_value=httpx.Response(200, json=payload)
        )
        async with httpx.AsyncClient() as client:
            result = await twilio_lookup.lookup(client, "+12252240001")

        assert result.get("sim_swap_last_date") is None
        assert "sim_swap" not in result["_packages_returned"]


class TestNoCredentials:
    async def test_skips_without_credentials(self):
        cfg = Config()
        set_config(cfg)
        async with httpx.AsyncClient() as client:
            result = await twilio_lookup.lookup(client, "+12252240001")
        assert result["_skipped"] is True


class TestCostEstimate:
    def test_sums_known_package_costs_and_names_unpriced_ones(self, twilio_config):
        cost, unknown = twilio_config.sources.twilio.estimated_cost_per_lookup()
        # line_type_intelligence + caller_name have published rates.
        assert cost == pytest.approx(0.018)
        assert set(unknown) == {"line_status", "sim_swap"}

    def test_trimming_packages_lowers_the_estimate(self, twilio_config):
        twilio_config.sources.twilio.packages = ["line_type_intelligence"]
        cost, unknown = twilio_config.sources.twilio.estimated_cost_per_lookup()
        assert cost == pytest.approx(0.008)
        assert unknown == []
