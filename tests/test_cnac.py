"""Canadian CO codes: the half of the numbering plan NANPA does not publish."""

from datetime import date
from pathlib import Path

import pytest

from phonenum_osint.analysis import run_warehouse_correlation
from phonenum_osint.bulk import DATASETS, DEFAULT_DATASETS, Payload, cnac_cocodes
from phonenum_osint.exceptions import BulkSchemaError
from phonenum_osint.sources import localcallingguide
from phonenum_osint.warehouse import Warehouse

FIXTURE = Path(__file__).parent / "fixtures" / "bulk" / "cnac_cocodes_sample.csv"


@pytest.fixture
def canada(loaded_warehouse):
    cnac_cocodes.load(loaded_warehouse, Payload(url="test://cnac", content=FIXTURE.read_bytes()))
    return loaded_warehouse


class TestLoad:
    def test_it_is_registered_and_runs_by_default(self):
        assert DATASETS["cnac_cocodes"] is cnac_cocodes
        assert "cnac_cocodes" in DEFAULT_DATASETS

    def test_every_code_is_loaded_and_the_date_line_is_not_one(self, warehouse):
        result = cnac_cocodes.load(warehouse, Payload(url="t", content=FIXTURE.read_bytes()))
        data_lines = len(FIXTURE.read_text().splitlines()) - 2
        assert result.row_count == data_lines == warehouse.table_count("cnac_co_codes")
        assert result.source_as_of == date(2026, 11, 19)
        assert result.unmapped == []

    def test_a_held_code_carries_its_holder(self, canada):
        row = canada.query("SELECT * FROM cnac_co_codes WHERE npa='204' AND nxx='200'")[0]
        assert row["company"] == "ISP Telecom Inc."
        assert row["ocn"] == "4727"
        assert row["rate_center"] == "Winnipeg"
        assert row["state"] == "MB"
        assert row["assign_date"] == date(2014, 9, 12)
        assert row["in_service"] is True
        assert row["pooled_code"] is False

    def test_an_alphanumeric_ocn_survives(self, canada):
        row = canada.query("SELECT ocn FROM cnac_co_codes WHERE npa='204' AND nxx='202'")[0]
        assert row["ocn"] == "464D"

    def test_a_dash_is_not_a_rate_centre(self, canada):
        # 514-200 is a routing code: CNAC writes its exchange area as "-".
        row = canada.query("SELECT * FROM cnac_co_codes WHERE npa='514' AND nxx='200'")[0]
        assert row["rate_center"] is None
        assert row["company"] == "Bell Canada"

    def test_assigned_is_not_in_service(self, canada):
        row = canada.query("SELECT * FROM cnac_co_codes WHERE npa='257' AND nxx='227'")[0]
        assert row["status"] == "Assigned"
        assert row["in_service"] is False
        assert row["company"] == "TELUS Mobility"

    def test_an_unheld_code_is_kept_with_its_status(self, canada):
        row = canada.query("SELECT * FROM cnac_co_codes WHERE npa='204' AND nxx='204'")[0]
        assert row["status"] == "Not Available"
        assert row["company"] is None and row["ocn"] is None
        assert row["remarks"] == "Home NPA"

    def test_the_archive_itself_can_be_handed_over(self, warehouse):
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("COCodeStatus_ALL.csv", FIXTURE.read_bytes())
        result = cnac_cocodes.load(warehouse, Payload(url="t", content=buf.getvalue()))
        assert result.row_count > 100

    def test_a_renamed_required_column_is_a_hard_failure(self, warehouse):
        broken = FIXTURE.read_bytes().replace(b'"OCN"', b'"Carrier Code"', 1)
        with pytest.raises(BulkSchemaError, match="ocn"):
            cnac_cocodes.load(warehouse, Payload(url="t", content=broken))

    def test_a_file_of_headers_only_is_a_hard_failure(self, warehouse):
        header = FIXTURE.read_bytes().splitlines(keepends=True)[0]
        with pytest.raises(BulkSchemaError, match="no data rows"):
            cnac_cocodes.load(warehouse, Payload(url="t", content=header))

    def test_dry_run_writes_nothing(self, warehouse):
        result = cnac_cocodes.load(
            warehouse, Payload(url="t", content=FIXTURE.read_bytes()), dry_run=True
        )
        assert result.row_count == 0
        assert warehouse.table_count("cnac_co_codes") == 0


class TestLookup:
    def test_a_canadian_prefix_is_not_covered_without_the_dataset(self, loaded_warehouse):
        assert loaded_warehouse.lookup_prefix("416", "201") is None
        assert loaded_warehouse.covers_prefix("416", "201") is False

    def test_it_resolves_once_loaded(self, canada):
        prefix = canada.lookup_prefix("416", "201")
        assert prefix["company"] == "Bell Canada"
        assert prefix["ocn"] == "8051"
        assert prefix["rate_center"] == "Toronto"
        assert prefix["state"] == "ON"
        assert prefix["blocks"] == []
        assert canada.covers_prefix("416", "201") is True

    def test_an_unheld_code_does_not_answer(self, canada):
        assert canada.lookup_prefix("204", "204") is None
        assert canada.covers_prefix("204", "204") is False

    def test_a_us_prefix_is_still_answered_by_nanpa(self, canada):
        prefix = canada.lookup_prefix("225", "224")
        assert prefix["state"] == "LA"
        assert "_table" not in prefix

    def test_the_record_says_which_table_answered(self, canada):
        record = localcallingguide.lookup_local(canada, "416", "201")
        assert record["_provenance"] == "warehouse:cnac_co_codes"
        assert record["company"] == "Bell Canada"
        assert record["rate_center_state"] == "ON"

    def test_a_warehouse_from_before_the_dataset_still_answers(self, tmp_path):
        path = tmp_path / "old.duckdb"
        with Warehouse(path) as wh:
            wh.ensure_schema()
            wh.con.execute("DROP TABLE cnac_co_codes")
        with Warehouse(path, read_only=True) as old:
            assert old.lookup_prefix("416", "201") is None
            target = {"e164": "+14162015555", "npa": "416", "nxx": "201"}
            result = run_warehouse_correlation(old, [target | {"block": "5", "xxxx": "5555"}])
            assert result["resolved_targets"][0]["company"] is None


class TestInvestigation:
    TARGETS = [
        {"e164": "+14162015555", "npa": "416", "nxx": "201", "block": "5", "xxxx": "5555"},
        {"e164": "+14162021234", "npa": "416", "nxx": "202", "block": "1", "xxxx": "1555"},
        {"e164": "+12042005555", "npa": "204", "nxx": "200", "block": "5", "xxxx": "5555"},
    ]

    def test_canadian_targets_resolve_to_their_code_holder(self, canada):
        resolved = run_warehouse_correlation(canada, self.TARGETS)["resolved_targets"]
        rows = {r["e164"]: r for r in resolved}
        bell = rows["+14162015555"]
        assert bell["company"] == "Bell Canada"
        assert bell["ocn"] == "8051"
        assert bell["rate_center"] == "Toronto"
        assert bell["state"] == "ON"
        assert bell["in_service"] is True

    def test_two_numbers_under_one_holder_correlate(self, canada):
        shared = run_warehouse_correlation(canada, self.TARGETS)["correlations"]["shared_ocn"]
        assert any(
            r["ocn"] == "8051" and set(r["numbers"]) == {"+14162015555", "+14162021234"}
            for r in shared
        )

    def test_no_block_is_invented_for_a_plan_that_does_not_pool(self, canada):
        result = run_warehouse_correlation(canada, self.TARGETS)
        assert result["correlations"]["shared_block"] == []
        assert all(r["npa_nxx_x"] is None for r in result["resolved_targets"])


class TestEnrichment:
    async def test_a_canadian_number_is_answered_without_a_request(self, canada, tmp_cache):
        import respx

        from phonenum_osint.enricher import DEFAULT_SOURCES, enrich_batch

        # No routes: any request at all fails the test.
        with respx.mock(assert_all_called=False):
            results = await enrich_batch(
                ["+14162015555"],
                tmp_cache,
                warehouse=canada,
                enabled_sources=set(DEFAULT_SOURCES),
            )

        record = results[0]
        assert record.block_carrier == "Bell Canada"
        assert record.block_ocn == "8051"
        assert record.rate_center == "Toronto"
        assert record.rate_center_state == "ON"
        assert record.data_provenance["block_carrier"] == "warehouse:cnac_co_codes"
        assert record.disclosures == []
        assert "telcodata" not in record.sources_failed
