"""End-to-end sync tests. Every download is mocked — nothing touches the network."""

import pathlib

import httpx
import pytest
import respx

from ratecenter.bulk import (
    cnac_cocodes,
    fcc_499,
    fcc_rmd,
    nanpa_5xx,
    nanpa_blocks,
    nanpa_cocodes,
    nanpa_npas,
)
from ratecenter.config import Config, set_config
from ratecenter.sync import resolve_sources, sync_datasets
from tests.conftest import (
    BLOCKS_FIXTURE,
    CNAC_FIXTURE,
    COCODES_FIXTURE,
    CODES_5XX_FIXTURE,
    COMPLAINTS_FIXTURE,
    NPAS_FIXTURE,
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


def mock_disposable(router: respx.Router) -> None:
    from tests.test_disposable_numbers import mock_registry

    mock_registry(router)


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
    router.get(cnac_cocodes.URL).mock(
        return_value=httpx.Response(
            200, content=zip_bytes("COCodeStatus_ALL.csv", CNAC_FIXTURE.read_bytes())
        )
    )
    router.get(nanpa_npas.URL).mock(
        return_value=httpx.Response(200, content=NPAS_FIXTURE.read_bytes())
    )
    router.get(nanpa_5xx.URL).mock(
        return_value=httpx.Response(200, content=CODES_5XX_FIXTURE.read_bytes())
    )
    mock_disposable(router)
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
            "cnac_cocodes",
            "nanpa_5xx",
            "nanpa_npas",
            "disposable_numbers",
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

        assert [o.status for o in outcomes] == ["ok"] * 9
        assert warehouse.table_count("disposable_numbers") == 3
        assert warehouse.table_count("npas") > 10
        assert warehouse.table_count("codes_5xx") > 50
        assert warehouse.table_count("cnac_co_codes") > 100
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


def mock_manifest_documents(router):
    """Serve the two documents the shipped manifest lists, from the fixtures."""
    from ratecenter.bulk.fcc_enforcement import read_manifest, text_url_for

    fixtures = pathlib.Path(__file__).parent / "fixtures" / "enforcement"
    for doc in read_manifest():
        path = fixtures / f"{doc.document_id}A1.txt"
        router.get(text_url_for(doc.document_id)).mock(
            return_value=httpx.Response(200, text=path.read_text(encoding="utf-8"))
        )


class TestEnforcementDiscoveryInSync:
    """`sync --source fcc_enforcement` also looks for newly released documents.

    The walk is free -- fetch plus a keyword pass -- so it belongs in the sync
    that reads orders. Classification is not run here: it costs money, and
    money is spent only when asked for by `discover-enforcement --classify llm`.
    """

    @pytest.fixture(autouse=True)
    def in_2026(self, monkeypatch):
        # The documents mocked here are numbered DA-26-. Read off the clock,
        # these tests would start failing on the first of January.
        from ratecenter.bulk import fcc_enforcement
        from ratecenter.bulk import fcc_enforcement_discovery as disc

        monkeypatch.setattr(fcc_enforcement, "_current_year", lambda: 2026)
        monkeypatch.setattr(disc, "REQUEST_DELAY", 0)
        monkeypatch.setattr(disc, "RETRY_DELAYS", (0, 0, 0))

    def _walked(self, warehouse, year: int, number: int) -> None:
        warehouse.record_enforcement_document({
            "document_id": f"DA-{year % 100}-{number}", "prefix": "DA", "year": year,
            "number": number, "url": "u", "matched_keywords": None,
            "classification": "unclassified", "action": None, "action_date": None,
            "confidence": None, "reasoning": None, "basis": "keywords",
            "recipients_found": 0, "rows_imported": 0, "status": "not_relevant",
            "found_at": None,
        })

    @respx.mock
    async def test_a_walk_that_breaks_keeps_what_it_had_read(self, warehouse):
        # Read live: a 503 at document 193 threw away the 192 before it, so
        # every later sync would have started the year again.
        from ratecenter.bulk import fcc_enforcement_discovery as disc

        mock_all(respx.mock)
        mock_manifest_documents(respx.mock)
        for n in (1, 2, 3):
            respx.mock.get(disc.text_url_for(f"DA-26-{n}")).mock(
                return_value=httpx.Response(200, text=f"DA 26-{n}\nA broadcast licence.\n")
            )
        respx.mock.get(disc.text_url_for("DA-26-4")).mock(return_value=httpx.Response(503))

        outcomes = await sync_datasets(warehouse, ["fcc_enforcement"], discover=True)

        assert outcomes[0].status == "ok"
        assert warehouse.last_enforcement_document("DA", 2026) == 3

    @respx.mock
    async def test_january_finishes_the_year_that_was_being_walked(
        self, warehouse, monkeypatch
    ):
        from ratecenter.bulk import fcc_enforcement
        from ratecenter.bulk import fcc_enforcement_discovery as disc

        monkeypatch.setattr(fcc_enforcement, "_current_year", lambda: 2027)
        mock_all(respx.mock)
        mock_manifest_documents(respx.mock)
        self._walked(warehouse, 2026, 1300)
        for doc in ("DA-26-1301", "DA-27-1"):
            respx.mock.get(disc.text_url_for(doc)).mock(
                return_value=httpx.Response(200, text=f"{doc}\nA broadcast licence.\n")
            )
        respx.mock.get(url__startswith="https://docs.fcc.gov/").mock(
            return_value=httpx.Response(200, content=b"<!DOCTYPE HTML><html></html>")
        )

        await sync_datasets(warehouse, ["fcc_enforcement"], discover=True)

        assert warehouse.last_enforcement_document("DA", 2026) == 1301
        assert warehouse.last_enforcement_document("DA", 2027) == 1

    @respx.mock
    async def test_a_year_nobody_walked_is_not_started(self, warehouse):
        # A fresh warehouse begins with this year, not last year as well.
        mock_all(respx.mock)
        mock_manifest_documents(respx.mock)
        earlier = respx.mock.get(
            url__startswith="https://docs.fcc.gov/public/attachments/DA-25-1A1"
        )
        respx.mock.get(url__startswith="https://docs.fcc.gov/").mock(
            return_value=httpx.Response(200, content=b"<!DOCTYPE HTML><html></html>")
        )
        await sync_datasets(warehouse, ["fcc_enforcement"], discover=True)
        assert earlier.call_count == 0

    @respx.mock
    async def test_a_new_document_mentioning_robocalls_is_read(self, warehouse):
        from ratecenter.bulk import fcc_enforcement_discovery as disc

        mock_all(respx.mock)
        mock_manifest_documents(respx.mock)
        # A walk resumes from the last number it recorded rather than starting
        # at 1 every month, so the state has to be there for it to resume from.
        warehouse.record_enforcement_document({
            "document_id": "DA-26-499", "prefix": "DA", "year": 2026, "number": 499,
            "url": "u", "matched_keywords": None, "classification": "unclassified",
            "action": None, "action_date": None, "confidence": None, "reasoning": None,
            "basis": "keywords", "recipients_found": 0, "rows_imported": 0,
            "status": "not_relevant", "found_at": None,
        })
        order = (
            "Federal Communications Commission DA 26-500\n"
            "ORDER  Released: June 2, 2026\n"
            "1. By this Order, the Enforcement Bureau removes the certifications of "
            "the six companies identified in Appendix A from the Robocall Mitigation "
            "Database.\n"
            "APPENDIX A\n"
            "RMD0090001 Alpha Voice LLC\nRMD0090002 Beta Telecom Inc\n"
            "RMD0090003 Gamma Networks\nRMD0090004 Delta Comms LLC\n"
            "RMD0090005 Epsilon Voice\nRMD0090006 Zeta Telecom\n"
        )
        respx.mock.get(disc.text_url_for("DA-26-500")).mock(
            return_value=httpx.Response(200, text=order)
        )
        respx.mock.get(url__startswith="https://docs.fcc.gov/").mock(
            return_value=httpx.Response(200, content=b"<!DOCTYPE HTML><html></html>")
        )
        outcomes = await sync_datasets(
            warehouse, ["fcc_enforcement"], discover=True
        )
        assert outcomes[0].status == "ok"
        rows = warehouse.query(
            "SELECT count(*) AS n FROM fcc_enforcement WHERE document_id = 'DA-26-500'"
        )
        assert rows[0]["n"] == 6
        # And the walk remembers where it stopped, so the next run resumes.
        assert warehouse.last_enforcement_document("DA", 2026) >= 500

    async def _sync_with_discovered(self, warehouse, text: str):
        from ratecenter.bulk import fcc_enforcement_discovery as disc

        mock_all(respx.mock)
        mock_manifest_documents(respx.mock)
        warehouse.record_enforcement_document({
            "document_id": "DA-26-499", "prefix": "DA", "year": 2026, "number": 499,
            "url": "u", "matched_keywords": None, "classification": "unclassified",
            "action": None, "action_date": None, "confidence": None, "reasoning": None,
            "basis": "keywords", "recipients_found": 0, "rows_imported": 0,
            "status": "not_relevant", "found_at": None,
        })
        respx.mock.get(disc.text_url_for("DA-26-500")).mock(
            return_value=httpx.Response(200, text=text)
        )
        respx.mock.get(url__startswith="https://docs.fcc.gov/").mock(
            return_value=httpx.Response(200, content=b"<!DOCTYPE HTML><html></html>")
        )
        return await sync_datasets(warehouse, ["fcc_enforcement"], discover=True)

    @respx.mock
    async def test_a_document_that_only_mentions_robocalls_costs_nothing(self, warehouse):
        # Read live against 2026: a document like this aborted the whole
        # dataset, manifest orders included, because a short extraction is a
        # hard failure. It should be for a document a person listed. This one
        # is here because of a word.
        prose = (
            "Federal Communications Commission DA 26-500\n"
            "PUBLIC NOTICE  Released: June 2, 2026\n"
            "The Bureau seeks comment on robocall mitigation practices and on the "
            "Robocall Mitigation Database. Comments are due thirty days after "
            "publication. For further information contact the Bureau.\n"
        )
        outcomes = await self._sync_with_discovered(warehouse, prose)

        assert outcomes[0].status == "ok"
        assert warehouse.table_count("fcc_enforcement") > 0
        assert warehouse.query(
            "SELECT count(*) AS n FROM fcc_enforcement WHERE document_id = 'DA-26-500'"
        )[0]["n"] == 0
        # Still on the record, so a person can review it.
        assert warehouse.discovered_document("DA-26-500")["status"] == "seen"

    @respx.mock
    async def test_names_without_an_identifier_are_not_imported(self, warehouse):
        # The same run produced six "providers" from one document's prose,
        # none with an RMD ID or FRN. An exact identifier is what no sentence
        # carries, so it is the bar a discovered document has to clear.
        names_only = (
            "Federal Communications Commission DA 26-500\n"
            "ORDER  Released: June 2, 2026\n"
            "Robocall Mitigation Database. The following are noted.\n"
            "APPENDIX A\n"
            "1. Alpha Voice LLC\n2. Beta Telecom Inc\n3. Gamma Networks LLC\n"
            "4. Delta Comms LLC\n5. Epsilon Voice LLC\n6. Zeta Telecom Inc\n"
        )
        outcomes = await self._sync_with_discovered(warehouse, names_only)

        assert outcomes[0].status == "ok"
        assert warehouse.query(
            "SELECT count(*) AS n FROM fcc_enforcement WHERE document_id = 'DA-26-500'"
        )[0]["n"] == 0

    @respx.mock
    async def test_no_discover_walks_nothing(self, warehouse):
        mock_all(respx.mock)
        mock_manifest_documents(respx.mock)
        walked = respx.mock.get(url__startswith="https://docs.fcc.gov/public/attachments/DA-26-")
        await sync_datasets(warehouse, ["fcc_enforcement"], discover=False)
        assert walked.call_count == 0

    @respx.mock
    async def test_a_failing_walk_does_not_cost_the_manifest_documents(self, warehouse):
        # Discovery is an addition, not a dependency: if the walk breaks, the
        # documents the manifest lists must still load.

        mock_all(respx.mock)
        mock_manifest_documents(respx.mock)
        respx.mock.get(url__startswith="https://docs.fcc.gov/public/attachments/DA-26-").mock(
            side_effect=httpx.ConnectError("walk is down")
        )
        outcomes = await sync_datasets(warehouse, ["fcc_enforcement"], discover=True)
        assert outcomes[0].status == "ok"
        assert warehouse.table_count("fcc_enforcement") > 0
