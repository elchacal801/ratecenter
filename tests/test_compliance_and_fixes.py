"""Disclosure logging, determinism, and the long-standing code-level bugs."""

from datetime import UTC, datetime

import httpx
import pytest
import respx

from ratecenter.analysis import scan_thousands_block
from ratecenter.config import Config, ScoringConfig, set_config
from ratecenter.enricher import enrich_batch
from ratecenter.exceptions import WarehouseUnavailable
from ratecenter.models import PhoneEnrichment
from ratecenter.scoring import score_fraud

LCG_XML = """<?xml version="1.0"?>
<root><prefixdata><rc>NOWHERE</rc><region>ZZ</region><lata>999</lata>
<ocn>0000</ocn><company-name>TEST</company-name></prefixdata></root>"""


@pytest.fixture(autouse=True)
def fast_config():
    cfg = Config()
    cfg.rate_limits.default_interval = 0.0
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
            prefix_network=True,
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
        respx.get(url__startswith="https://localcallingguide.com").mock(
            return_value=httpx.Response(200, text=LCG_XML)
        )
        results = await enrich_batch(
            ["+12128675309"],
            tmp_cache,
            enabled_sources={"phonenumbers", "localcallingguide"},
            warehouse=loaded_warehouse,
            prefix_network=True,
        )
        record = results[0].model_dump(mode="json")
        assert record["disclosures"][0]["party"] == "localcallingguide"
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
        respx.get("https://lookup.robokiller.com/robots.txt").respond(200, text="")
        respx.get(url__startswith="https://lookup.robokiller.com/p/").mock(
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
            __import__("pathlib").Path("src/ratecenter/enricher.py").read_text()
        )
        assert "create_client()" in source
        assert "httpx.AsyncClient(" not in source


class TestCacheKeysAreParserVersioned:
    """A parser change must not keep serving the shape the old parser produced.

    Both sources used to cache the *parsed* dict, so a field rename served the
    old shape for the full 7-day TTL. They now cache the raw response body
    under a key carrying the parser version.
    """

    @respx.mock
    async def test_ipqs_caches_the_raw_body_under_a_versioned_key(self, tmp_cache):
        from ratecenter.sources import ipqs

        cfg = Config()
        cfg.sources.ipqs.api_key = "k"
        set_config(cfg)
        body = {"success": True, "fraud_score": 91, "active": True, "VOIP": True}
        route = respx.get(url__startswith="https://ipqualityscore.com/api/json/phone/").mock(
            return_value=httpx.Response(200, json=body)
        )

        async with httpx.AsyncClient() as client:
            first = await ipqs.lookup(client, tmp_cache, "+12128675309")
            second = await ipqs.lookup(client, tmp_cache, "+12128675309")

        assert route.call_count == 1
        assert first["ipqs_fraud_score"] == second["ipqs_fraud_score"] == 91

        raw = tmp_cache.get(f"ipqs:v{ipqs.PARSER_VERSION}:12128675309")
        assert raw is not None
        # Raw JSON, not the parsed dict: it still carries IPQS's own key names.
        assert "VOIP" in raw
        # A parser bump misses the old entry rather than reusing it.
        assert tmp_cache.get(f"ipqs:v{ipqs.PARSER_VERSION + 1}:12128675309") is None

    @respx.mock
    async def test_ipqs_never_caches_the_api_key(self, tmp_cache):
        from ratecenter.sources import ipqs

        cfg = Config()
        cfg.sources.ipqs.api_key = "SUPERSECRET"
        set_config(cfg)
        respx.get(url__startswith="https://ipqualityscore.com/api/json/phone/").mock(
            return_value=httpx.Response(200, json={"success": True, "fraud_score": 1})
        )
        async with httpx.AsyncClient() as client:
            await ipqs.lookup(client, tmp_cache, "+12128675309")

        raw = tmp_cache.get(f"ipqs:v{ipqs.PARSER_VERSION}:12128675309")
        assert "SUPERSECRET" not in raw


class TestUnmappedBlockTypeIsKept:
    """Silently dropping an unparseable value hides a real carrier type."""

    def test_known_type_is_canonicalized(self):
        from ratecenter.sources.telcodata import _normalize_type

        assert _normalize_type("cap") == "CLEC"

    def test_unknown_type_survives_as_the_raw_value(self, caplog):
        from ratecenter.sources.telcodata import _normalize_type

        with caplog.at_level("INFO"):
            assert _normalize_type("PCS") == "PCS"
        assert "unmapped block type" in caplog.text

    def test_empty_is_still_none(self):
        from ratecenter.sources.telcodata import _normalize_type

        assert _normalize_type("  ") is None

    def test_the_model_accepts_a_non_canonical_type(self):
        record = PhoneEnrichment(
            e164="+12128675309",
            npa="212",
            nxx="867",
            block="5",
            block_type="PCS",
            fetched_at=datetime.now(UTC),
        )
        assert record.block_type == "PCS"


class TestParsePhoneStrictness:
    """Block scanning deliberately probes ranges that are not assigned yet."""

    def test_strict_rejects_an_unassigned_prefix(self):
        from ratecenter.enricher import parse_phone

        assert parse_phone("+19999991234") is None

    def test_non_strict_accepts_it(self):
        from ratecenter.enricher import parse_phone

        assert parse_phone("+19999991234", strict=False) == (
            "+19999991234",
            "999",
            "999",
            "1234",
        )

    def test_non_strict_still_rejects_an_impossible_number(self):
        from ratecenter.enricher import parse_phone

        assert parse_phone("+1212", strict=False) is None


class TestOfflineByDefault:
    """The default posture is offline: no source gets the subject's number
    unless the analyst opts in, either with --allow-network or by naming it."""

    def test_the_default_set_excludes_every_disclosing_source(self):
        from ratecenter.enricher import DEFAULT_SOURCES, DISCLOSING_SOURCES

        assert not (DEFAULT_SOURCES & DISCLOSING_SOURCES)

    def test_the_keyless_scrapers_are_gated_too(self):
        # These need no API key, so nothing else would have stopped them.
        from ratecenter.enricher import DISCLOSING_SOURCES

        assert {"robokiller", "web_search"} <= DISCLOSING_SOURCES

    def test_prefix_only_sources_stay_on(self):
        # On, and answered from the warehouse. Asking online about a prefix it
        # does not hold is `prefix_network`, and that is off.
        from ratecenter.enricher import DEFAULT_SOURCES, PREFIX_ONLY_SOURCES

        assert PREFIX_ONLY_SOURCES <= DEFAULT_SOURCES

    def test_every_source_is_classified(self):
        from ratecenter.enricher import (
            ALL_SOURCES,
            DISCLOSING_SOURCES,
            PREFIX_ONLY_SOURCES,
        )

        # ftc_dnc reads the complaint corpus in the warehouse and sends nothing.
        local = {"phonenumbers", "ftc_dnc"}
        assert set(ALL_SOURCES) == DISCLOSING_SOURCES | PREFIX_ONLY_SOURCES | local

    @respx.mock
    async def test_a_default_run_sends_nothing(self, loaded_warehouse, tmp_cache):
        """Called with numbers and a cache and nothing else.

        respx has no routes, so any request at all is an error. The numbers are
        a prefix the database holds, one it does not, and a toll-free one.
        """
        records = await enrich_batch(
            ["+12252240001", "+12128675309", "+18008291040"], tmp_cache,
            warehouse=loaded_warehouse,
        )
        assert [r.disclosures for r in records] == [[], [], []]
        assert not respx.calls
        assert not any(r.sources_failed for r in records)
        assert "not looked up online" in records[1].sources_skipped["localcallingguide"]
        assert "toll-free" in records[2].sources_skipped["telcodata"]

    @respx.mock
    async def test_naming_no_sources_is_not_naming_them_all(self, loaded_warehouse, tmp_cache):
        [record] = await enrich_batch(
            ["+12128675309"], tmp_cache, warehouse=loaded_warehouse, enabled_sources=set(),
            prefix_network=True,
        )
        assert record.sources_consulted == []
        assert not respx.calls

    async def test_nothing_to_answer_from_is_an_error_and_not_an_empty_record(self, tmp_cache):
        with pytest.raises(WarehouseUnavailable, match="sync --prebuilt"):
            await enrich_batch(["+12128675309"], tmp_cache)


class TestPrefixLookupsOnline:
    """Six digits of ten is still something about the subject."""

    ONLINE = {"phonenumbers", "localcallingguide", "telcodata"}

    async def ask(self, warehouse, cache, *numbers, sources=None):
        return await enrich_batch(
            list(numbers), cache, warehouse=warehouse,
            enabled_sources=sources or self.ONLINE, prefix_network=True,
        )

    @respx.mock
    async def test_a_request_that_fails_is_on_the_record(self, loaded_warehouse, tmp_cache):
        respx.get(url__startswith="https://localcallingguide.com").mock(
            return_value=httpx.Response(404)
        )
        respx.get("https://www.telcodata.us/robots.txt").respond(200, text="")
        respx.get(url__startswith="https://www.telcodata.us/search").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        [record] = await self.ask(loaded_warehouse, tmp_cache, "+12128675309")
        assert "localcallingguide" in record.sources_failed
        assert {(d.party, d.identifier) for d in record.disclosures} == {
            ("localcallingguide", "212-867"), ("telcodata", "212-867"),
        }

    @respx.mock
    async def test_one_stopped_by_robots_txt_never_went_out(self, loaded_warehouse, tmp_cache):
        respx.get("https://www.telcodata.us/robots.txt").respond(
            200, text="User-agent: *\nDisallow: /search"
        )
        [record] = await self.ask(
            loaded_warehouse, tmp_cache, "+12128675309", sources={"telcodata"}
        )
        assert record.disclosures == []

    @respx.mock
    async def test_only_the_site_that_was_named_is_asked(self, loaded_warehouse, tmp_cache):
        respx.get(url__startswith="https://localcallingguide.com").respond(200, text=LCG_XML)
        [record] = await self.ask(
            loaded_warehouse, tmp_cache, "+12128675309", sources={"localcallingguide"}
        )
        assert [d.party for d in record.disclosures] == ["localcallingguide"]

    @respx.mock
    async def test_every_number_sharing_the_prefix_carries_it(self, loaded_warehouse, tmp_cache):
        route = respx.get(url__startswith="https://localcallingguide.com").respond(
            200, text=LCG_XML
        )
        records = await self.ask(
            loaded_warehouse, tmp_cache, "+12128675309", "+12128675310",
            sources={"localcallingguide"},
        )
        assert route.call_count == 1
        assert all(len(r.disclosures) == 1 for r in records)
        [again] = await self.ask(
            loaded_warehouse, tmp_cache, "+12128675309", sources={"localcallingguide"}
        )
        assert route.call_count == 1
        assert "cache" in again.disclosures[0].purpose

    @respx.mock
    async def test_toll_free_numbers_are_never_asked_about(self, loaded_warehouse, tmp_cache):
        [record] = await self.ask(loaded_warehouse, tmp_cache, "+18008291040")
        assert record.disclosures == []
        assert not respx.calls

    @respx.mock
    async def test_a_prefix_with_no_block_detail_is_not_asked_about(
        self, loaded_warehouse, tmp_cache
    ):
        # Three US prefixes in ten are not pooled: the database holds the
        # carrier, and has no blocks because there are none.
        loaded_warehouse.con.execute("DELETE FROM blocks WHERE npa = '225' AND nxx = '224'")
        assert loaded_warehouse.lookup_prefix("225", "224")["blocks"] == []
        [record] = await self.ask(loaded_warehouse, tmp_cache, "+12252240001")
        assert record.block_carrier
        assert record.disclosures == []


class TestDisclosedCostIsWhatWasSpent:
    """A disclosure records what a third party saw. Its cost must be real.

    The number is disclosed before the request goes out, because a call that
    throws still transmitted it. But a rejected dip is not billed, and a case
    file that totals disclosure costs would overstate the spend. Found against
    a live Telnyx key whose account lacks the Number Lookup entitlement: the
    dip 403s, Telnyx charges nothing, and the record claimed $0.0015.
    """

    @respx.mock
    async def test_a_rejected_paid_dip_records_the_disclosure_but_no_charge(
        self, loaded_warehouse, tmp_cache, monkeypatch
    ):
        from ratecenter.config import get_config

        cfg = get_config()
        cfg.sources.telnyx.api_key = "test-key"
        respx.get(url__startswith="https://api.telnyx.com").mock(
            return_value=httpx.Response(
                403, json={"errors": [{"code": "10038", "title": "Feature not permitted"}]}
            )
        )
        results = await enrich_batch(
            ["+12252240001"],
            tmp_cache,
            enable_twilio=False,
            enable_scrape=False,
            enabled_sources={"telnyx"},
            warehouse=loaded_warehouse,
        )
        disclosures = [d for d in results[0].disclosures if d.party == "telnyx"]
        # The number went to Telnyx, so the disclosure stands...
        assert len(disclosures) == 1
        assert disclosures[0].identifier == "+12252240001"
        # ...but nothing was billed for a request that was refused.
        assert disclosures[0].cost_usd == 0.0
        assert "telnyx" in results[0].sources_failed
