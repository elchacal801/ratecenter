"""Disclosure logging, determinism, and the long-standing code-level bugs."""

from datetime import UTC, datetime

import httpx
import pytest
import respx

from phonenum_osint.analysis import scan_thousands_block
from phonenum_osint.config import Config, ScoringConfig, set_config
from phonenum_osint.enricher import enrich_batch
from phonenum_osint.models import PhoneEnrichment
from phonenum_osint.scoring import score_fraud
from phonenum_osint.sources import ftc_dnc

LCG_XML = """<?xml version="1.0"?>
<root><prefixdata><rc>NOWHERE</rc><region>ZZ</region><lata>999</lata>
<ocn>0000</ocn><company-name>TEST</company-name></prefixdata></root>"""


@pytest.fixture(autouse=True)
def fast_config():
    cfg = Config()
    cfg.rate_limits.default_interval = 0.0
    cfg.rate_limits.freecnam_interval = 0.0
    cfg.sources.freecnam.min_interval = 0.0
    set_config(cfg)
    yield cfg
    set_config(Config())


class TestDisclosureLog:
    """Operational security: the output must show who saw which identifier."""

    @respx.mock
    async def test_warehouse_served_prefix_discloses_nothing(
        self, loaded_warehouse, tmp_cache
    ):
        results = await enrich_batch(
            ["+12252240001"],
            tmp_cache,
            enable_twilio=False,
            enable_scrape=False,
            enabled_sources={"phonenumbers", "localcallingguide", "telcodata"},
            warehouse=loaded_warehouse,
        )
        assert results[0].disclosures == []

    @respx.mock
    async def test_network_prefix_lookup_discloses_only_the_prefix(
        self, loaded_warehouse, tmp_cache
    ):
        """A prefix lookup transmits NPA-NXX, not the subject's number."""
        respx.get(url__startswith="https://localcallingguide.com").mock(
            return_value=httpx.Response(200, text=LCG_XML)
        )
        results = await enrich_batch(
            ["+12128675309"],  # valid, but not in the truncated fixture warehouse
            tmp_cache,
            enable_twilio=False,
            enable_scrape=False,
            enabled_sources={"phonenumbers", "localcallingguide"},
            warehouse=loaded_warehouse,
        )
        disclosures = results[0].disclosures
        assert [d.party for d in disclosures] == ["localcallingguide"]
        assert disclosures[0].identifier == "212-867"
        assert disclosures[0].identifier_type == "npa_nxx"
        assert "+12128675309" not in disclosures[0].identifier

    @respx.mock
    async def test_paid_dip_records_party_identifier_time_and_cost(
        self, loaded_warehouse, tmp_cache, fast_config
    ):
        fast_config.sources.telnyx.api_key = "KEY"
        set_config(fast_config)
        respx.get(url__startswith="https://api.telnyx.com").mock(
            return_value=httpx.Response(200, json={"data": {"portability": {}}})
        )
        results = await enrich_batch(
            ["+12252240001"],
            tmp_cache,
            enable_twilio=False,
            enable_scrape=False,
            enabled_sources={"phonenumbers", "telnyx"},
            warehouse=loaded_warehouse,
        )
        telnyx_disclosure = next(
            d for d in results[0].disclosures if d.party == "telnyx"
        )
        assert telnyx_disclosure.identifier == "+12252240001"
        assert telnyx_disclosure.identifier_type == "e164"
        assert telnyx_disclosure.cost_usd == pytest.approx(0.0015)
        assert isinstance(telnyx_disclosure.at, datetime)
        assert "LRN" in telnyx_disclosure.purpose

    @respx.mock
    async def test_disclosures_serialize_into_the_output_record(
        self, loaded_warehouse, tmp_cache
    ):
        respx.get(url__startswith="https://freecnam.org").mock(
            return_value=httpx.Response(200, text="ACME")
        )
        results = await enrich_batch(
            ["+12252240001"],
            tmp_cache,
            enable_twilio=False,
            enable_scrape=False,
            enabled_sources={"phonenumbers", "freecnam"},
            warehouse=loaded_warehouse,
        )
        record = results[0].model_dump(mode="json")
        assert record["disclosures"][0]["party"] == "freecnam"
        assert record["disclosures"][0]["at"]


class TestDeterministicOutput:
    @respx.mock
    async def test_order_matches_input_order(self, loaded_warehouse, tmp_cache):
        numbers = [
            "+12252240001", "+15042943100", "+19852002500",
            "+12252240777", "+15042242500",
        ]
        results = await enrich_batch(
            numbers,
            tmp_cache,
            enable_twilio=False,
            enable_scrape=False,
            enabled_sources={"phonenumbers", "localcallingguide", "telcodata"},
            warehouse=loaded_warehouse,
        )
        assert [r.e164 for r in results] == numbers

    @respx.mock
    async def test_repeat_runs_produce_the_same_order(self, loaded_warehouse, tmp_cache):
        numbers = ["+12252240001", "+15042943100", "+19852002500"]
        runs = []
        for _ in range(3):
            results = await enrich_batch(
                numbers, tmp_cache, enable_twilio=False, enable_scrape=False,
                enabled_sources={"phonenumbers", "localcallingguide"},
                warehouse=loaded_warehouse,
            )
            runs.append([r.e164 for r in results])
        assert runs[0] == runs[1] == runs[2] == numbers


class TestFtcPrefixStripping:
    """lstrip() strips a character set, not a prefix."""

    def test_lstrip_would_have_mangled_this_number(self):
        mangled = "+11115551212".lstrip("+1")
        assert mangled == "5551212", "documents the old behaviour"
        assert "+11115551212".removeprefix("+1") == "1115551212"

    @respx.mock
    async def test_lookup_sends_the_full_ten_digits(self, tmp_cache, fast_config):
        fast_config.sources.ftc.api_key = "KEY"
        set_config(fast_config)
        route = respx.get(url__startswith="https://api.ftc.gov").mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        async with httpx.AsyncClient() as client:
            await ftc_dnc.lookup(client, tmp_cache, "+11115551212")
        assert route.calls[0].request.url.params["phone_number"] == "1115551212"

    @respx.mock
    async def test_normal_number_is_unaffected(self, tmp_cache, fast_config):
        fast_config.sources.ftc.api_key = "KEY"
        set_config(fast_config)
        route = respx.get(url__startswith="https://api.ftc.gov").mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        async with httpx.AsyncClient() as client:
            await ftc_dnc.lookup(client, tmp_cache, "+12252240001")
        assert route.calls[0].request.url.params["phone_number"] == "2252240001"


class TestScanCoverage:
    """A partial scan must not look identical to a complete one."""

    @respx.mock
    async def test_complete_scan_reports_full_coverage(self):
        respx.get(url__startswith="https://lookup.robokiller.com").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        async with httpx.AsyncClient() as client:
            _, coverage = await scan_thousands_block(
                client, "225", "224", "0", sample_suffixes=["0000", "0100"]
            )
        assert coverage["complete"] is True
        assert coverage["attempted"] == coverage["planned"] == 2
        assert coverage["stopped_early"] is None

    @respx.mock
    async def test_blocked_scan_reports_partial_coverage(self):
        ok = httpx.Response(200, text="<html></html>")
        blocked = httpx.Response(429, text="rate limited")
        respx.get(url__startswith="https://lookup.robokiller.com").mock(
            side_effect=[ok, blocked, ok, ok]
        )
        async with httpx.AsyncClient() as client:
            _, coverage = await scan_thousands_block(
                client, "225", "224", "0",
                sample_suffixes=["0000", "0100", "0200", "0300"],
            )
        assert coverage["complete"] is False
        assert coverage["attempted"] == 1
        assert coverage["planned"] == 4
        assert coverage["stopped_early"] in ("blocked", "failed")


class TestSmsPumpingSignal:
    def _record(self, **kwargs) -> PhoneEnrichment:
        return PhoneEnrichment(
            e164="+12252240001", npa="225", nxx="224", block="0",
            fetched_at=datetime.now(UTC), **kwargs,
        )

    def test_high_risk_fires(self):
        result = score_fraud(self._record(sms_pumping_risk_score=90))
        assert "sms_pumping_risk" in {c.signal for c in result.contributions}

    def test_low_risk_is_collected_and_clean(self):
        result = score_fraud(self._record(sms_pumping_risk_score=5))
        assert "sms_pumping_risk" not in {c.signal for c in result.contributions}
        assert not [m for m in result.missing_inputs if m.startswith("sms_pumping_risk")]

    def test_absent_package_is_reported_missing(self):
        result = score_fraud(self._record())
        assert [m for m in result.missing_inputs if m.startswith("sms_pumping_risk")]

    def test_threshold_is_configurable(self):
        cfg = ScoringConfig()
        cfg.sms_pumping_threshold = 95
        result = score_fraud(self._record(sms_pumping_risk_score=90), config=cfg)
        assert "sms_pumping_risk" not in {c.signal for c in result.contributions}


class TestSharedHttpClient:
    def test_enricher_uses_the_shared_client_factory(self):
        """Client config must not drift between two construction sites."""
        source = (
            __import__("pathlib").Path("src/phonenum_osint/enricher.py").read_text()
        )
        assert "create_client()" in source
        assert "httpx.AsyncClient(" not in source
