"""Area codes and the non-geographic 5XX codes: the plan beyond US CO codes."""

from datetime import date
from pathlib import Path

import pytest
import respx

from ratecenter.analysis import run_warehouse_correlation
from ratecenter.bulk import DEFAULT_DATASETS, Payload, nanpa_5xx, nanpa_npas
from ratecenter.enricher import DEFAULT_SOURCES, enrich_batch
from ratecenter.exceptions import BulkSchemaError

FIXTURES = Path(__file__).parent / "fixtures" / "bulk"
NPAS = FIXTURES / "nanpa_npas_sample.csv"
CODES = FIXTURES / "nanpa_5xx_sample.txt"


@pytest.fixture(autouse=True)
def small_file_allowed(monkeypatch):
    # The fixture is cut down from the real 800 rows.
    monkeypatch.setattr(nanpa_npas, "MIN_ROWS", 10)


@pytest.fixture
def plan(loaded_warehouse):
    nanpa_npas.load(loaded_warehouse, Payload(url="t", content=NPAS.read_bytes()))
    nanpa_5xx.load(loaded_warehouse, Payload(url="t", content=CODES.read_bytes()))
    return loaded_warehouse


class TestAreaCodes:
    def test_both_run_by_default(self):
        assert {"nanpa_npas", "nanpa_5xx"} <= set(DEFAULT_DATASETS)

    def test_the_date_line_is_the_as_of_and_not_a_header(self, warehouse):
        result = nanpa_npas.load(warehouse, Payload(url="t", content=NPAS.read_bytes()))
        assert result.source_as_of == date(2026, 11, 20)
        assert result.row_count == len(NPAS.read_text().splitlines()) - 2
        assert result.unmapped == []

    def test_a_us_code(self, plan):
        row = plan.lookup_npa("201")
        assert row["country"] == "US" and row["location"] == "NJ"
        assert row["in_service"] is True
        assert row["in_service_date"] == date(1947, 1, 1)
        assert row["overlay_complex"] == "201/551"
        assert row["service"] is None

    def test_a_caribbean_code_names_its_country(self, plan):
        row = plan.lookup_npa("876")
        assert row["country"] == "JAMAICA"
        assert row["parent_npa"] == "809"

    def test_toll_free_and_premium_are_services_not_places(self, plan):
        assert plan.lookup_npa("800")["service"] == "Toll-Free"
        assert plan.lookup_npa("900")["service"] == "Premium Services"

    def test_an_unassigned_code_is_known_and_not_in_service(self, plan):
        row = plan.lookup_npa("456")
        assert row["assigned"] is False and row["in_service"] is False

    def test_a_truncated_file_is_refused(self, warehouse, monkeypatch):
        monkeypatch.setattr(nanpa_npas, "MIN_ROWS", 500)
        with pytest.raises(BulkSchemaError, match="expected about 800"):
            nanpa_npas.load(warehouse, Payload(url="t", content=NPAS.read_bytes()))

    def test_a_renamed_column_is_a_hard_failure(self, warehouse):
        broken = NPAS.read_bytes().replace(b",COUNTRY,", b",NATION,", 1)
        with pytest.raises(BulkSchemaError, match="country"):
            nanpa_npas.load(warehouse, Payload(url="t", content=broken))

    def test_none_before_the_dataset_is_loaded(self, loaded_warehouse):
        assert loaded_warehouse.lookup_npa("201") is None

    async def test_the_record_carries_the_area_code(self, plan, tmp_cache):
        with respx.mock(assert_all_called=False):
            record = (
                await enrich_batch(
                    ["+18765551234"], tmp_cache, warehouse=plan,
                    enabled_sources={"phonenumbers"},
                )
            )[0]
        assert record.npa_country == "JAMAICA"
        assert record.npa_in_service is True
        assert record.data_provenance["npa_country"] == "warehouse:npas"


class TestNonGeographic:
    def test_load(self, warehouse):
        result = nanpa_5xx.load(warehouse, Payload(url="t", content=CODES.read_bytes()))
        assert result.source_as_of == date(2026, 11, 20)
        assert result.row_count == len(CODES.read_text().splitlines()) - 2
        assert result.unmapped == []

    def test_an_assigned_code_resolves_to_its_holder(self, plan):
        prefix = plan.lookup_prefix("500", "200")
        assert prefix["company"] == "NEW CINGULAR WIRELESS PCS, LLC"
        assert prefix["ocn"] == "6010"
        assert prefix["rate_center"] is None and prefix["state"] is None
        assert prefix["blocks"] == []
        assert prefix["_table"] == "codes_5xx"

    def test_a_vacant_code_does_not_answer(self, plan):
        vacant = plan.query("SELECT npa, nxx FROM codes_5xx WHERE use_code = 'VC' LIMIT 1")[0]
        assert plan.lookup_prefix(vacant["npa"], vacant["nxx"]) is None
        assert plan.covers_prefix(vacant["npa"], vacant["nxx"]) is False

    def test_a_missing_header_is_a_hard_failure(self, warehouse):
        body = b"\n".join(CODES.read_bytes().splitlines()[2:])
        with pytest.raises(BulkSchemaError, match="no header row"):
            nanpa_5xx.load(warehouse, Payload(url="t", content=body))

    async def test_enrichment_answers_offline(self, plan, tmp_cache):
        with respx.mock(assert_all_called=False):
            record = (
                await enrich_batch(
                    ["+15002015555"], tmp_cache, warehouse=plan,
                    enabled_sources=set(DEFAULT_SOURCES),
                )
            )[0]
        assert record.block_carrier == "CELLCO PARTNERSHIP DBA VERIZON WIRELESS"
        assert record.data_provenance["block_carrier"] == "warehouse:codes_5xx"
        assert record.npa_service == "Non-Geographic Services"
        assert record.disclosures == []

    def test_investigation_resolves_the_holder(self, plan):
        targets = [
            {"e164": "+15002015555", "npa": "500", "nxx": "201", "block": "5", "xxxx": "5555"},
            {"e164": "+15002021234", "npa": "500", "nxx": "202", "block": "1", "xxxx": "1234"},
        ]
        result = run_warehouse_correlation(plan, targets)
        assert {r["ocn"] for r in result["resolved_targets"]} == {"9148"}
        assert any(r["ocn"] == "9148" for r in result["correlations"]["shared_ocn"])
