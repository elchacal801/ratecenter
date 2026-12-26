"""Warehouse-first prefix lookups and OCN/FRN → RMD → Form 499 resolution."""

import httpx
import pytest
import respx

from ratecenter.sources import localcallingguide, telcodata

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
        from ratecenter.enricher import enrich_batch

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
        from ratecenter.enricher import enrich_batch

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
        from ratecenter.enricher import enrich_batch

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

        from ratecenter.models import PhoneEnrichment

        record = PhoneEnrichment(
            e164="+12252240001", npa="225", nxx="224", block="0",
            fetched_at=datetime.now(UTC),
        )
        assert getattr(record, field) is None


def file_rmd(wh, filing_id, frn, name, *, other=None, previous=None, phone=None):
    from ratecenter.bulk.columns import normalize_company

    wh.con.execute(
        "INSERT INTO rmd_filings (filing_id, frn, business_name, business_name_norm, "
        "other_dba_names, previous_dba_names, contact_phone) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [filing_id, frn, name, normalize_company(name), other, previous, phone],
    )
    wh.rebuild_rmd_names()


def resolve_name(wh, name):
    from ratecenter.bulk.columns import normalize_company

    return wh.resolve_provider(company_norm=normalize_company(name))


class TestNamesAFilerDeclares:
    """A filing lists the other names its company goes by. That is the filer's
    own statement, and better than comparing names that merely look alike."""

    def test_a_declared_name_leads_to_the_filing(self, loaded_warehouse):
        file_rmd(
            loaded_warehouse, "RMD0900001", "0900000001", "IDT Telecom, Inc.",
            other="IDT America, Corp.; Net2Phone Global Services, LLC;  IDT Corporation",
        )
        got = resolve_name(loaded_warehouse, "IDT AMERICA, CORP. - NY")
        assert got["provider_rmd_id"] == "RMD0900001"
        assert got["provider_resolution"] == "declared_name"
        assert got["provider_declared_name"] == "IDT America, Corp."

    def test_a_previous_name_counts_and_line_breaks_separate(self, loaded_warehouse):
        file_rmd(
            loaded_warehouse, "RMD0900002", "0900000002", "Renamed Carrier, Inc.",
            previous="Formerly Called This\nAnd This Before",
        )
        assert resolve_name(loaded_warehouse, "AND THIS BEFORE, INC. - PR")["provider_rmd_id"] == (
            "RMD0900002"
        )

    def test_a_name_two_filers_claim_links_to_neither(self, loaded_warehouse):
        for n in (3, 4):
            file_rmd(
                loaded_warehouse, f"RMD090000{n}", f"090000000{n}", f"Claimant {n} LLC",
                other="Contested Voice",
            )
        assert resolve_name(loaded_warehouse, "CONTESTED VOICE, INC.") is None

    def test_the_filers_own_name_wins_over_anothers_claim(self, loaded_warehouse):
        file_rmd(loaded_warehouse, "RMD0900005", "0900000005", "Plainly Named LLC")
        file_rmd(
            loaded_warehouse, "RMD0900006", "0900000006", "Somebody Else LLC",
            other="Plainly Named",
        )
        got = resolve_name(loaded_warehouse, "PLAINLY NAMED, LLC - TX")
        assert got["provider_rmd_id"] == "RMD0900005"
        assert got["provider_resolution"] == "name"

    def test_none_is_not_a_name(self, loaded_warehouse):
        file_rmd(
            loaded_warehouse, "RMD0900007", "0900000007", "Says None LLC",
            other="None", previous="N/A",
        )
        assert loaded_warehouse.query(
            "SELECT count(*) AS n FROM rmd_names WHERE filing_id = 'RMD0900007'"
        )[0]["n"] == 0

    def test_an_order_reached_this_way_says_so(self, loaded_warehouse):
        from datetime import date

        from ratecenter.bulk import fcc_enforcement as fe

        file_rmd(
            loaded_warehouse, "RMD0900008", "0900000008", "Parent Telecom LLC",
            other="Subsidiary Voice",
        )
        fe.store(loaded_warehouse, fe._accept(
            [fe._Candidate("RMD0900008", None, "Parent Telecom LLC", "x")],
            fe.Document("DA-25-737", "removal", date(2025, 8, 25)), 0, None, set(),
        ))
        basis = resolve_name(loaded_warehouse, "SUBSIDIARY VOICE, INC.")[
            "provider_enforcement_basis"
        ]
        assert 'gives "Subsidiary Voice" as another name of its own' in basis


class TestSharedRegistration:
    """Who else answers the phone number a company registered with."""

    def test_companies_on_one_number_are_named(self, loaded_warehouse):
        file_rmd(loaded_warehouse, "RMD0910001", "0910000001", "First Co LLC",
                   phone="+1 (212) 555-0147")
        file_rmd(loaded_warehouse, "RMD0910002", "0910000002", "Second Co LLC",
                   phone="2125550147")
        got = resolve_name(loaded_warehouse, "First Co LLC")
        assert got["provider_related_count"] == 1
        assert got["provider_related_filers"] == ["Second Co LLC"]
        assert got["provider_related_on_record"] == []

    @pytest.mark.parametrize("filler", ["0000000000", "9999999999", "1234567890", "555-1234", ""])
    def test_a_made_up_number_ties_nobody_together(self, loaded_warehouse, filler):
        file_rmd(loaded_warehouse, "RMD0910003", "0910000003", "Third Co LLC", phone=filler)
        file_rmd(loaded_warehouse, "RMD0910004", "0910000004", "Fourth Co LLC", phone=filler)
        assert not resolve_name(loaded_warehouse, "Third Co LLC").get("provider_related_count")

    def test_a_removed_company_on_the_same_number_is_still_found(self, loaded_warehouse):
        # The number leaves the export with the company, so it has to have been
        # kept: this is a removed operator filing again under a new name.
        file_rmd(loaded_warehouse, "RMD0910005", "0910000005", "Gone Voice LLC",
                   phone="2125550123")
        loaded_warehouse.record_rmd_snapshot(content_hash="before")
        loaded_warehouse.con.execute("DELETE FROM rmd_filings WHERE filing_id = 'RMD0910005'")
        file_rmd(loaded_warehouse, "RMD0910006", "0910000006", "Fresh Start Voice LLC",
                   phone="212-555-0123")
        loaded_warehouse.record_rmd_snapshot(content_hash="after")

        [line] = resolve_name(loaded_warehouse, "Fresh Start Voice LLC")[
            "provider_related_on_record"
        ]
        assert line.startswith("Gone Voice LLC: no longer in the Robocall Mitigation Database")
