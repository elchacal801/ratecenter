"""Warehouse-first prefix lookups and OCN/FRN → RMD → Form 499 resolution."""

import httpx
import pytest
import respx

from phonenum_osint.sources import localcallingguide, telcodata

# From the fixtures: 225-224-0 is a Bandwidth block that resolves all the way
# to a Form 499 filer; 504-224-3 is MetroPCS, which has no matching filing.
RESOLVING_BLOCK = ("225", "224", "0")
UNRESOLVED_BLOCK = ("504", "224", "3")
ONVOY_FRN = "0004323028"

LCG_XML = """<?xml version="1.0"?>
<root><prefixdata>
  <rc>NOWHERE</rc><region>ZZ</region><lata>999</lata>
  <rc-lat>1.5</rc-lat><rc-lon>-2.5</rc-lon>
  <ocn>0000</ocn><company-name>TEST CARRIER</company-name>
</prefixdata></root>"""


class TestWarehouseFirstPrefixLookup:
    @respx.mock
    async def test_lcg_served_from_warehouse_without_network(
        self, loaded_warehouse, tmp_cache
    ):
        route = respx.get(url__startswith="https://localcallingguide.com").mock(
            return_value=httpx.Response(200, text=LCG_XML)
        )
        async with httpx.AsyncClient() as client:
            result = await localcallingguide.lookup(
                client, tmp_cache, "225", "224", warehouse=loaded_warehouse
            )

        assert result["_source_path"] == "warehouse"
        assert result["rate_center"] == "BATONROUGE"
        assert result["rate_center_state"] == "LA"
        assert result["blocks"]
        assert not route.called, "warehouse hit must not touch the network"

    async def test_lcg_reports_fields_the_bulk_data_cannot_supply(
        self, loaded_warehouse, tmp_cache
    ):
        async with httpx.AsyncClient() as client:
            result = await localcallingguide.lookup(
                client, tmp_cache, "225", "224", warehouse=loaded_warehouse
            )
        # LATA and rate-center coordinates are not in the NANPA bulk files.
        assert result["lata"] is None
        assert result["rate_center_coords"] is None
        assert "lata" in result["_unavailable_locally"]

    @respx.mock
    async def test_lcg_falls_back_to_network_for_uncovered_prefix(
        self, loaded_warehouse, tmp_cache
    ):
        route = respx.get(url__startswith="https://localcallingguide.com").mock(
            return_value=httpx.Response(200, text=LCG_XML)
        )
        async with httpx.AsyncClient() as client:
            result = await localcallingguide.lookup(
                client, tmp_cache, "999", "999", warehouse=loaded_warehouse
            )

        assert route.called
        assert result["_source_path"] == "network"
        assert result["lata"] == "999"
        assert result["rate_center_coords"] == (1.5, -2.5)

    async def test_offline_mode_does_not_fetch_uncovered_prefix(
        self, loaded_warehouse, tmp_cache
    ):
        async with httpx.AsyncClient() as client:
            result = await localcallingguide.lookup(
                client,
                tmp_cache,
                "999",
                "999",
                warehouse=loaded_warehouse,
                allow_network=False,
            )
        assert result["_failed"] is True
        assert result["_reason"] == "offline"

    @respx.mock
    async def test_telcodata_served_from_warehouse(self, loaded_warehouse, tmp_cache):
        route = respx.get(url__startswith="https://www.telcodata.us").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        async with httpx.AsyncClient() as client:
            blocks = await telcodata.lookup(
                client, tmp_cache, "225", "224", warehouse=loaded_warehouse
            )

        assert not route.called
        assert len(blocks) == 10, "a full NPA-NXX has ten thousands blocks"
        first = next(b for b in blocks if b["block_id"] == "0")
        assert first["ocn"] == "153F"
        assert first["_provenance"] == "warehouse:blocks"
        # FRN only comes from the scrape.
        assert first["frn"] is None

    async def test_no_warehouse_keeps_original_signature_working(self, tmp_cache):
        """The enricher calls these positionally; that must keep working."""
        with respx.mock:
            respx.get(url__startswith="https://localcallingguide.com").mock(
                return_value=httpx.Response(200, text=LCG_XML)
            )
            async with httpx.AsyncClient() as client:
                result = await localcallingguide.lookup(client, tmp_cache, "225", "224")
        assert result["rate_center"] == "NOWHERE"


class TestProviderResolution:
    def test_resolves_ocn_through_the_name_bridge(self, loaded_warehouse):
        block = loaded_warehouse.lookup_block(*RESOLVING_BLOCK)
        provider = loaded_warehouse.resolve_provider(ocn=block["ocn"])

        assert provider["provider_resolution"] == "ocn_name"
        assert "Bandwidth" in provider["provider_entity"]
        assert provider["provider_parent"] == "Bandwidth Inc."
        assert provider["provider_address"]
        assert provider["provider_foreign"] is False

    def test_resolves_frn_directly(self, loaded_warehouse):
        provider = loaded_warehouse.resolve_provider(frn=ONVOY_FRN)

        assert provider["provider_resolution"] == "frn"
        assert provider["provider_entity"] == "Onvoy, LLC"
        assert provider["provider_parent"] == "Sinch US Holding, Inc."
        assert provider["provider_frn"] == ONVOY_FRN

    def test_frn_wins_over_ocn_when_both_are_present(self, loaded_warehouse):
        block = loaded_warehouse.lookup_block(*RESOLVING_BLOCK)
        provider = loaded_warehouse.resolve_provider(ocn=block["ocn"], frn=ONVOY_FRN)
        assert provider["provider_resolution"] == "frn"
        assert provider["provider_entity"] == "Onvoy, LLC"

    def test_unresolvable_ocn_returns_none(self, loaded_warehouse):
        block = loaded_warehouse.lookup_block(*UNRESOLVED_BLOCK)
        assert block["ocn"] is not None
        assert loaded_warehouse.resolve_provider(ocn=block["ocn"]) is None

    def test_unknown_keys_return_none(self, loaded_warehouse):
        assert loaded_warehouse.resolve_provider(ocn="ZZZZ") is None
        assert loaded_warehouse.resolve_provider(frn="9999999999") is None
        assert loaded_warehouse.resolve_provider() is None

    def test_call_role_is_derived_from_the_three_flags(self, loaded_warehouse):
        provider = loaded_warehouse.resolve_provider(frn=ONVOY_FRN)
        roles = provider["provider_call_role"].split("/")
        assert "originating" in roles
        assert set(roles) <= {"originating", "intermediate", "gateway"}

    def test_enforcement_is_none_because_the_export_lacks_the_field(
        self, loaded_warehouse
    ):
        provider = loaded_warehouse.resolve_provider(frn=ONVOY_FRN)
        assert provider["provider_enforcement"] is None

    def test_foreign_na_is_not_reported_as_domestic(self, loaded_warehouse):
        row = loaded_warehouse.query(
            "SELECT frn FROM rmd_filings WHERE foreign_provider = 'N/A' LIMIT 1"
        )
        assert row, "fixture should contain an N/A foreign flag"
        provider = loaded_warehouse.resolve_provider(frn=row[0]["frn"])
        assert provider["provider_foreign"] is None

    def test_foreign_provider_keeps_its_country(self, loaded_warehouse):
        row = loaded_warehouse.query(
            "SELECT frn FROM rmd_filings WHERE foreign_provider = 'Yes' LIMIT 1"
        )
        provider = loaded_warehouse.resolve_provider(frn=row[0]["frn"])
        assert provider["provider_foreign"] is True
        assert provider["provider_foreign_country"]


class TestBlockLookup:
    def test_returns_assignee_and_code_holder(self, loaded_warehouse):
        block = loaded_warehouse.lookup_block(*RESOLVING_BLOCK)
        assert block["ocn"] == "153F"
        assert block["status_desc"] == "assigned"
        assert block["rate_center"] == "BATONROUGE"
        # Pooled code: the NXX belongs to a different carrier than the block.
        assert block["code_holder_ocn"] != block["ocn"]

    def test_unknown_block_returns_none(self, loaded_warehouse):
        assert loaded_warehouse.lookup_block("999", "999", "0") is None

    def test_covers_prefix(self, loaded_warehouse):
        assert loaded_warehouse.covers_prefix("225", "224") is True
        assert loaded_warehouse.covers_prefix("999", "999") is False


class TestEnrichmentIntegration:
    @respx.mock
    async def test_enrichment_fills_provider_fields_offline(
        self, loaded_warehouse, tmp_cache
    ):
        from phonenum_osint.enricher import enrich_batch

        results = await enrich_batch(
            ["+12252240001"],
            tmp_cache,
            enable_twilio=False,
            enable_scrape=False,
            enabled_sources={"phonenumbers", "localcallingguide", "telcodata"},
            warehouse=loaded_warehouse,
        )

        assert len(results) == 1
        record = results[0]
        assert record.block_ocn == "153F"
        assert record.rate_center == "BATONROUGE"
        assert "Bandwidth" in record.provider_entity
        assert record.provider_parent == "Bandwidth Inc."
        assert record.provider_resolution == "ocn_name"
        assert "warehouse_entity" in record.sources_consulted

    @respx.mock
    async def test_provenance_records_where_each_value_came_from(
        self, loaded_warehouse, tmp_cache
    ):
        from phonenum_osint.enricher import enrich_batch

        results = await enrich_batch(
            ["+12252240001"],
            tmp_cache,
            enable_twilio=False,
            enable_scrape=False,
            warehouse=loaded_warehouse,
        )
        provenance = results[0].data_provenance
        assert provenance["rate_center"].startswith("warehouse:")
        assert provenance["block_ocn"] == "warehouse:blocks"
        assert provenance["provider_entity"] == "warehouse:rmd+form499"

    @respx.mock
    async def test_unresolved_provider_leaves_fields_none(
        self, loaded_warehouse, tmp_cache
    ):
        from phonenum_osint.enricher import enrich_batch

        results = await enrich_batch(
            ["+15042243001"],  # 504-224-3, MetroPCS: no matching FCC filing
            tmp_cache,
            enable_twilio=False,
            enable_scrape=False,
            warehouse=loaded_warehouse,
        )
        record = results[0]
        assert record.block_ocn is not None
        assert record.provider_entity is None
        assert record.provider_resolution is None

    @pytest.mark.parametrize("field", ["provider_entity", "provider_parent"])
    async def test_fields_default_to_none_without_a_warehouse(self, field, tmp_cache):
        from datetime import UTC, datetime

        from phonenum_osint.models import PhoneEnrichment

        record = PhoneEnrichment(
            e164="+12252240001", npa="225", nxx="224", block="0",
            fetched_at=datetime.now(UTC),
        )
        assert getattr(record, field) is None
