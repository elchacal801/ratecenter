"""End-to-end sync tests. Every download is mocked — nothing touches the network."""

import httpx
import pytest
import respx

from phonenum_osint.bulk import fcc_499, fcc_rmd, nanpa_blocks, nanpa_cocodes
from phonenum_osint.config import Config, set_config
from phonenum_osint.sync import resolve_sources, sync_datasets
from tests.conftest import (
    BLOCKS_FIXTURE,
    COCODES_FIXTURE,
    COMPLAINTS_FIXTURE,
    RMD_FIXTURE,
    xlsx_bytes,
    zip_bytes,
)

RMD_CSV_URL = "https://fccprod.servicenowservices.com/rmd_export.csv"
FORM499_URL = "https://apps.fcc.gov/cgb/form499/RegistrationData.xlsx"

RMD_PAGE_HTML = f"""
<html><body>
  <h1>Robocall Mitigation Database</h1>
  <a href="/general/about">About</a>
  <a href="{RMD_CSV_URL}">Download the full database (CSV)</a>
</body></html>
"""

FORM499_PAGE_HTML = f"""
<html><body>
  <a href="{FORM499_URL}">Excel Dump of all 499 filings</a>
</body></html>
"""


@pytest.fixture(autouse=True)
def _no_rate_limit_delay():
    """Keep the per-domain limiter from adding a second to every request."""
    cfg = Config()
    cfg.rate_limits.default_interval = 0.0
    set_config(cfg)
    yield
    set_config(Config())


def mock_all(router: respx.Router, *, rmd_status: int = 200) -> None:
    router.get(nanpa_blocks.URL).mock(
        return_value=httpx.Response(
            200, content=zip_bytes("ThousandsBlockAssignment_All_Augmented.txt", BLOCKS_FIXTURE.read_bytes())
        )
    )
    router.get(nanpa_cocodes.URL).mock(
        return_value=httpx.Response(
            200,
            content=zip_bytes(
                "CoCodeAssignment_Utilized_AllStates_Public.txt", COCODES_FIXTURE.read_bytes()
            ),
        )
    )
    router.head(fcc_rmd.EXPORT_URL).mock(return_value=httpx.Response(200))
    router.get(fcc_rmd.EXPORT_URL).mock(
        return_value=httpx.Response(rmd_status, content=RMD_FIXTURE.read_bytes())
    )
    router.get(fcc_rmd.PAGE_URL).mock(return_value=httpx.Response(200, text=RMD_PAGE_HTML))
    router.get(RMD_CSV_URL).mock(
        return_value=httpx.Response(rmd_status, content=RMD_FIXTURE.read_bytes())
    )
    router.get(fcc_499.PAGE_URL).mock(return_value=httpx.Response(200, text=FORM499_PAGE_HTML))
    router.get(FORM499_URL).mock(return_value=httpx.Response(200, content=xlsx_bytes()))
    router.get(url__startswith="https://opendata.fcc.gov").mock(
        return_value=httpx.Response(200, content=COMPLAINTS_FIXTURE.read_bytes())
    )


class TestSourceSelection:
    def test_defaults_to_all(self):
        assert set(resolve_sources(None)) == {
            "nanpa_blocks",
            "nanpa_cocodes",
            "fcc_rmd",
            "fcc_499",
            "fcc_complaints",
        }

    def test_comma_separated_and_repeatable(self):
        assert resolve_sources(["nanpa_blocks,fcc_rmd"]) == ["nanpa_blocks", "fcc_rmd"]
        assert resolve_sources(["fcc_rmd", "fcc_rmd"]) == ["fcc_rmd"]

    def test_unknown_source_rejected(self):
        with pytest.raises(ValueError, match="unknown source"):
            resolve_sources(["nanpa_blox"])


class TestSyncAll:
    @respx.mock
    async def test_loads_every_dataset(self, warehouse):
        mock_all(respx.mock)
        outcomes = await sync_datasets(warehouse, resolve_sources(None))

        assert [o.status for o in outcomes] == ["ok"] * 5
        assert warehouse.table_count("blocks") > 200
        assert warehouse.table_count("co_codes") > 100
        assert warehouse.table_count("rmd_filings") > 100
        assert warehouse.table_count("form499") > 50
        assert warehouse.table_count("rmd_frn") > 0
        assert warehouse.table_count("fcc_complaints") > 100

    @respx.mock
    async def test_discovers_download_urls_from_pages(self, warehouse):
        mock_all(respx.mock)
        outcomes = {o.source: o for o in await sync_datasets(warehouse, ["fcc_rmd", "fcc_499"])}
        # The RMD export is taken from the endpoint that serves it. Its welcome
        # page sits behind bot protection that answers 403 to any automated
        # client, so discovering the link through the page cannot be the
        # primary path.
        assert outcomes["fcc_rmd"].url == fcc_rmd.EXPORT_URL
        assert outcomes["fcc_499"].url == FORM499_URL

    @respx.mock
    async def test_falls_back_to_the_welcome_page_if_the_endpoint_is_down(self, warehouse):
        mock_all(respx.mock)
        respx.mock.head(fcc_rmd.EXPORT_URL).mock(return_value=httpx.Response(503))
        outcomes = await sync_datasets(warehouse, ["fcc_rmd"])
        assert outcomes[0].status == "ok"
        assert outcomes[0].url == RMD_CSV_URL

    @respx.mock
    async def test_both_routes_failing_says_so_and_names_the_file_option(self, warehouse):
        mock_all(respx.mock)
        respx.mock.head(fcc_rmd.EXPORT_URL).mock(return_value=httpx.Response(503))
        respx.mock.get(fcc_rmd.PAGE_URL).mock(return_value=httpx.Response(403))
        outcomes = await sync_datasets(warehouse, ["fcc_rmd"])
        assert outcomes[0].status == "failed"
        assert "--from-file" in outcomes[0].error


class TestSyncFromFile:
    """Loading a dataset from a copy on disk.

    The RMD export is reached through a host that refuses automated clients,
    so an operator has to be able to save the file and load it. What lands in
    the warehouse must be identical to a download, and sync_log has to record
    where it came from.
    """

    @respx.mock
    async def test_a_local_file_loads_without_the_network(self, warehouse, tmp_path):
        path = tmp_path / "rmd.csv"
        path.write_bytes(RMD_FIXTURE.read_bytes())
        outcomes = await sync_datasets(warehouse, ["fcc_rmd"], from_file=path)
        assert outcomes[0].status == "ok"
        assert warehouse.table_count("rmd_filings") > 100

    @respx.mock
    async def test_the_file_it_read_is_recorded(self, warehouse, tmp_path):
        path = tmp_path / "rmd.csv"
        path.write_bytes(RMD_FIXTURE.read_bytes())
        await sync_datasets(warehouse, ["fcc_rmd"], from_file=path)
        assert warehouse.last_sync("fcc_rmd").url.startswith("file:")

    @respx.mock
    async def test_a_missing_file_fails_loudly(self, warehouse, tmp_path):
        outcomes = await sync_datasets(warehouse, ["fcc_rmd"], from_file=tmp_path / "nope.csv")
        assert outcomes[0].status == "failed"
        assert "no such file" in outcomes[0].error

    @respx.mock
    async def test_an_empty_file_is_not_an_empty_dataset(self, warehouse, tmp_path):
        path = tmp_path / "rmd.csv"
        path.write_bytes(b"   ")
        outcomes = await sync_datasets(warehouse, ["fcc_rmd"], from_file=path)
        assert outcomes[0].status == "failed"

    async def test_it_refuses_to_guess_which_dataset_a_file_is(self, warehouse, tmp_path):
        path = tmp_path / "rmd.csv"
        path.write_bytes(b"x")
        with pytest.raises(ValueError, match="single dataset"):
            await sync_datasets(warehouse, ["fcc_rmd", "fcc_499"], from_file=path)

    @respx.mock
    async def test_writes_sync_log_entries(self, warehouse):
        mock_all(respx.mock)
        await sync_datasets(warehouse, ["nanpa_blocks"])
        status = warehouse.last_sync("nanpa_blocks")
        assert status.status == "ok"
        assert status.row_count == warehouse.table_count("blocks")
        assert warehouse.last_content_hash("nanpa_blocks")

    @respx.mock
    async def test_records_source_as_of_dates(self, warehouse):
        mock_all(respx.mock)
        await sync_datasets(warehouse, ["nanpa_cocodes", "fcc_499"])
        assert warehouse.last_sync("nanpa_cocodes").source_as_of is not None
        assert warehouse.last_sync("fcc_499").source_as_of is not None


class TestFreshnessAndForce:
    @respx.mock
    async def test_skips_fresh_source(self, warehouse):
        mock_all(respx.mock)
        await sync_datasets(warehouse, ["nanpa_blocks"])
        again = await sync_datasets(warehouse, ["nanpa_blocks"])
        assert again[0].status == "skipped_fresh"

    @respx.mock
    async def test_force_reloads_fresh_source(self, warehouse):
        mock_all(respx.mock)
        await sync_datasets(warehouse, ["nanpa_blocks"])
        again = await sync_datasets(warehouse, ["nanpa_blocks"], force=True)
        assert again[0].status == "ok"

    @respx.mock
    async def test_unchanged_content_skips_reload(self, warehouse):
        mock_all(respx.mock)
        await sync_datasets(warehouse, ["nanpa_blocks"])
        # Stale by age, but the bytes are identical: no reason to reload.
        warehouse.con.execute(
            "UPDATE sync_log SET fetched_at = fetched_at - INTERVAL 90 DAY"
        )
        again = await sync_datasets(warehouse, ["nanpa_blocks"])
        assert again[0].status == "unchanged"
        assert warehouse.table_count("blocks") > 200


class TestDryRun:
    @respx.mock
    async def test_reports_mapping_without_writing(self, warehouse):
        mock_all(respx.mock)
        outcomes = await sync_datasets(warehouse, ["nanpa_blocks"], dry_run=True)
        outcome = outcomes[0]
        assert outcome.status == "dry_run"
        assert outcome.column_map["ocn"] == "OCN"
        assert warehouse.table_count("blocks") == 0
        assert warehouse.last_sync("nanpa_blocks") is None


class TestFailureIsolation:
    @respx.mock
    async def test_one_failing_source_does_not_stop_the_others(self, warehouse):
        mock_all(respx.mock, rmd_status=500)
        outcomes = {o.source: o for o in await sync_datasets(warehouse, resolve_sources(None))}

        assert outcomes["fcc_rmd"].status == "failed"
        assert outcomes["fcc_rmd"].error
        assert outcomes["nanpa_blocks"].status == "ok"
        assert outcomes["fcc_499"].status == "ok"
        assert warehouse.table_count("blocks") > 200

    @respx.mock
    async def test_failure_is_recorded_in_sync_log(self, warehouse):
        mock_all(respx.mock, rmd_status=500)
        await sync_datasets(warehouse, ["fcc_rmd"])
        failed = warehouse.last_sync("fcc_rmd", successful_only=False)
        assert failed.status == "failed"
        assert warehouse.last_sync("fcc_rmd") is None

    @respx.mock
    async def test_missing_download_link_fails_loudly(self, warehouse):
        respx.mock.get(fcc_rmd.PAGE_URL).mock(
            return_value=httpx.Response(200, text="<html><a href='/help'>Help</a></html>")
        )
        outcomes = await sync_datasets(warehouse, ["fcc_rmd"])
        assert outcomes[0].status == "failed"
        assert "no CSV download link" in outcomes[0].error

    @respx.mock
    async def test_renamed_required_column_fails_the_source(self, warehouse):
        content = BLOCKS_FIXTURE.read_bytes().replace(b"OCN,", b"CARRIER_CODE,", 1)
        respx.mock.get(nanpa_blocks.URL).mock(
            return_value=httpx.Response(
                200, content=zip_bytes("ThousandsBlockAssignment_All_Augmented.txt", content)
            )
        )
        outcomes = await sync_datasets(warehouse, ["nanpa_blocks"])
        assert outcomes[0].status == "failed"
        assert "ocn" in outcomes[0].error
        assert warehouse.table_count("blocks") == 0
