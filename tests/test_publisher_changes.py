"""Two FCC publishers changed in December 2026, and a build must survive it.

The complaints export was retired by its platform and answers 410; the data
moved to the resource endpoint, with different header names and timestamps
where there were dates. The Form 499 host began refusing automated clients
outright, and from a hosted network refuses a browser too.
"""

from datetime import date
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from ratecenter.bulk import Payload, fcc_499, fcc_complaints
from ratecenter.cli import app
from ratecenter.exceptions import BulkFetchError, BulkSchemaError
from ratecenter.sync import sync_datasets
from tests.conftest import COCODES_FIXTURE, zip_bytes

API_FIXTURE = Path(__file__).parent / "fixtures" / "bulk" / "fcc_complaints_api_sample.csv"


class TestComplaintsFromTheResourceEndpoint:
    def test_the_retired_export_is_not_what_is_requested(self):
        assert "/resource/vakf-fz8e.csv" in fcc_complaints.URL
        assert "accessType=DOWNLOAD" not in fcc_complaints.URL
        # Without a limit the endpoint returns a thousand rows and says nothing.
        assert f"$limit={fcc_complaints.ROW_LIMIT}" in fcc_complaints.URL

    def test_api_field_names_map_with_nothing_left_over(self, warehouse):
        result = fcc_complaints.load(warehouse, Payload(url="t", content=API_FIXTURE.read_bytes()))
        assert result.row_count == len(API_FIXTURE.read_text().splitlines()) - 1
        assert result.unmapped == []
        assert result.column_map["ticket_id"] == "id"
        assert result.column_map["caller_id_number"] == "caller_id_number"

    def test_a_timestamp_is_read_as_its_date(self, warehouse):
        fcc_complaints.load(warehouse, Payload(url="t", content=API_FIXTURE.read_bytes()))
        row = warehouse.query(
            "SELECT issue_date, caller_id_number, caller_npa FROM fcc_complaints "
            "WHERE ticket_id = '535'"
        )[0]
        assert row["issue_date"] == date(2014, 10, 31)
        assert row["caller_id_number"] == "9789574464"
        assert row["caller_npa"] == "978"
        undated = warehouse.query(
            "SELECT count(*) AS n FROM fcc_complaints WHERE issue_date IS NULL"
        )[0]["n"]
        # The publisher's own data has a few complaints with no date at all
        # (about 9,300 of 1.89 million); the fixture is real and has one.
        assert undated <= 1

    def test_dates_nobody_can_read_are_a_hard_failure(self, warehouse):
        # Every row loading with a null date is what the format change would
        # have done silently: complaint recency would have vanished from the
        # scores with nothing to say why.
        broken = API_FIXTURE.read_bytes().replace(b"T00:00:00.000", b" at midnight")
        with pytest.raises(BulkSchemaError, match="date format"):
            fcc_complaints.load(warehouse, Payload(url="t", content=broken))

    def test_a_file_exactly_as_long_as_the_limit_is_truncated(self, warehouse, monkeypatch):
        rows = len(API_FIXTURE.read_text().splitlines()) - 1
        monkeypatch.setattr(fcc_complaints, "ROW_LIMIT", rows)
        with pytest.raises(BulkSchemaError, match="truncated"):
            fcc_complaints.load(warehouse, Payload(url="t", content=API_FIXTURE.read_bytes()))

    def test_a_date_with_a_t_in_its_month_is_untouched(self, warehouse):
        from ratecenter.bulk.columns import sql_date

        got = warehouse.con.execute(
            f"SELECT {sql_date('a')}, {sql_date('b')} FROM (SELECT '01-OCT-93' a, '10/01/1993' b)"
        ).fetchone()
        assert got == (date(1993, 10, 1), date(1993, 10, 1))


class TestForm499Refused:
    @respx.mock
    async def test_a_403_says_how_to_load_the_file_by_hand(self):
        respx.get(fcc_499.PAGE_URL).mock(return_value=httpx.Response(403, text="Access Denied"))
        async with httpx.AsyncClient() as client:
            with pytest.raises(BulkFetchError) as caught:
                await fcc_499.resolve_url(client)
        message = str(caught.value)
        assert "--from-file" in message
        assert "browser" in message

    @respx.mock
    async def test_a_refusal_leaves_the_filers_already_held(self, loaded_warehouse):
        before = loaded_warehouse.table_count("form499")
        assert before > 50
        respx.get(fcc_499.PAGE_URL).mock(return_value=httpx.Response(403))
        outcome = (await sync_datasets(loaded_warehouse, ["fcc_499"], force=True))[0]
        assert outcome.status == "failed"
        assert loaded_warehouse.table_count("form499") == before


class TestTolerate:
    """One publisher refusing must not cost a scheduled build the rest."""

    def _mock(self):
        from ratecenter.bulk import nanpa_cocodes

        respx.get(nanpa_cocodes.URL).mock(
            return_value=httpx.Response(
                200, content=zip_bytes("cocodes.txt", COCODES_FIXTURE.read_bytes())
            )
        )
        respx.get(fcc_499.PAGE_URL).mock(return_value=httpx.Response(403))

    @respx.mock
    def test_an_untolerated_failure_fails_the_command(self, tmp_path):
        self._mock()
        result = CliRunner().invoke(
            app, ["sync", "-s", "nanpa_cocodes,fcc_499", "--db-path", str(tmp_path / "w.duckdb")]
        )
        assert result.exit_code == 1
        # The full reason, not the table's truncation of it.
        assert "--from-file" in result.output.replace("\n", " ")

    @respx.mock
    def test_a_tolerated_failure_is_reported_and_the_rest_stands(self, tmp_path):
        self._mock()
        db = tmp_path / "w.duckdb"
        result = CliRunner().invoke(
            app,
            ["sync", "-s", "nanpa_cocodes,fcc_499", "--tolerate", "fcc_499", "--db-path", str(db)],
        )
        assert result.exit_code == 0, result.output
        assert "tolerated" in result.output
        from ratecenter.warehouse import Warehouse

        with Warehouse(db, read_only=True) as wh:
            assert wh.table_count("co_codes") > 100

    @respx.mock
    def test_tolerating_one_source_does_not_forgive_another(self, tmp_path):
        from ratecenter.bulk import nanpa_cocodes

        respx.get(nanpa_cocodes.URL).mock(return_value=httpx.Response(500))
        respx.get(fcc_499.PAGE_URL).mock(return_value=httpx.Response(403))
        result = CliRunner().invoke(
            app,
            ["sync", "-s", "nanpa_cocodes,fcc_499", "--tolerate", "fcc_499",
             "--db-path", str(tmp_path / "w.duckdb")],
        )
        assert result.exit_code == 1
