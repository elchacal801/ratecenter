"""`sync --prebuilt`: a head start that is verified and never clobbers history."""

import gzip
import hashlib

import httpx
import pytest
import respx
from typer.testing import CliRunner

from ratecenter.bulk import Payload, nanpa_blocks
from ratecenter.cli import app
from ratecenter.exceptions import BulkFetchError
from ratecenter.prebuilt import fetch_prebuilt
from ratecenter.warehouse import Warehouse
from tests.conftest import BLOCKS_FIXTURE

URL = "https://example.test/wh/telecom.duckdb.gz"


@pytest.fixture
def published(tmp_path):
    """A real, small warehouse, gzipped the way the workflow publishes it."""
    src = tmp_path / "build" / "telecom.duckdb"
    with Warehouse(src) as wh:
        wh.ensure_schema()
        rows = nanpa_blocks.load(wh, Payload(url="t", content=BLOCKS_FIXTURE.read_bytes()))
        wh.record_sync("nanpa_blocks", url="t", row_count=rows.row_count, content_hash="h",
                       status="ok")
    blob = gzip.compress(src.read_bytes())
    return blob, hashlib.sha256(blob).hexdigest()


def serve(blob: bytes, digest: str | None) -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, content=blob))
    if digest is None:
        respx.get(URL + ".sha256").mock(return_value=httpx.Response(404))
    else:
        respx.get(URL + ".sha256").mock(
            return_value=httpx.Response(200, text=f"{digest}  telecom.duckdb.gz\n")
        )


class TestFetch:
    @respx.mock
    async def test_a_verified_download_is_installed_and_usable(self, tmp_path, published):
        blob, digest = published
        serve(blob, digest)
        target = tmp_path / "home" / "telecom.duckdb"

        summary = await fetch_prebuilt(target, url=URL)

        assert summary["sha256"] == digest
        assert [d["source"] for d in summary["datasets"]] == ["nanpa_blocks"]
        with Warehouse(target, read_only=True) as wh:
            assert wh.table_count("blocks") > 200
        assert sorted(p.name for p in target.parent.iterdir()) == ["telecom.duckdb"]

    @respx.mock
    async def test_the_summary_gives_the_latest_count_not_the_largest(self, tmp_path):
        # A build continues from the last one, so its log holds every build.
        from datetime import datetime

        src = tmp_path / "build.duckdb"
        with Warehouse(src) as wh:
            wh.ensure_schema()
            nanpa_blocks.load(wh, Payload(url="t", content=BLOCKS_FIXTURE.read_bytes()))
            for count in (1429, 1385):
                wh.record_sync("fcc_enforcement", url="t", row_count=count,
                               content_hash=str(count), status="ok")
            wh.con.execute(
                "UPDATE sync_log SET fetched_at = ? WHERE row_count = 1429",
                [datetime(2026, 1, 1)],
            )
        blob = gzip.compress(src.read_bytes())
        serve(blob, hashlib.sha256(blob).hexdigest())
        summary = await fetch_prebuilt(tmp_path / "home" / "telecom.duckdb", url=URL)
        assert {d["source"]: d["row_count"] for d in summary["datasets"]} == {
            "fcc_enforcement": 1385
        }

    @respx.mock
    async def test_a_wrong_checksum_installs_nothing(self, tmp_path, published):
        blob, _ = published
        serve(blob, "0" * 64)
        target = tmp_path / "telecom.duckdb"
        with pytest.raises(BulkFetchError, match="checksum mismatch"):
            await fetch_prebuilt(target, url=URL)
        assert list(tmp_path.glob("telecom.duckdb*")) == []

    @respx.mock
    async def test_no_published_checksum_means_no_install(self, tmp_path, published):
        blob, _ = published
        serve(blob, None)
        with pytest.raises(BulkFetchError, match="unverified"):
            await fetch_prebuilt(tmp_path / "telecom.duckdb", url=URL)
        assert not (tmp_path / "telecom.duckdb").exists()

    @respx.mock
    async def test_an_existing_warehouse_is_not_replaced(self, tmp_path, published):
        blob, digest = published
        route = respx.get(URL).mock(return_value=httpx.Response(200, content=blob))
        target = tmp_path / "telecom.duckdb"
        target.write_bytes(b"the operator's own history")
        with pytest.raises(BulkFetchError, match="--force"):
            await fetch_prebuilt(target, url=URL)
        assert target.read_bytes() == b"the operator's own history"
        assert route.call_count == 0

    @respx.mock
    async def test_force_replaces_it(self, tmp_path, published):
        blob, digest = published
        serve(blob, digest)
        target = tmp_path / "telecom.duckdb"
        target.write_bytes(b"old")
        await fetch_prebuilt(target, url=URL, force=True)
        with Warehouse(target, read_only=True) as wh:
            assert wh.table_count("blocks") > 200

    @respx.mock
    async def test_a_file_that_is_not_a_warehouse_is_refused(self, tmp_path):
        blob = gzip.compress(b"not a database at all")
        serve(blob, hashlib.sha256(blob).hexdigest())
        target = tmp_path / "telecom.duckdb"
        with pytest.raises(BulkFetchError, match="not a"):
            await fetch_prebuilt(target, url=URL)
        assert list(tmp_path.glob("telecom.duckdb*")) == []

    @respx.mock
    async def test_a_failed_install_leaves_the_old_warehouse(self, tmp_path, published):
        blob, _ = published
        serve(blob, "0" * 64)
        target = tmp_path / "telecom.duckdb"
        target.write_bytes(b"old")
        with pytest.raises(BulkFetchError):
            await fetch_prebuilt(target, url=URL, force=True)
        assert target.read_bytes() == b"old"


class TestCommand:
    @respx.mock
    def test_the_flag_installs_and_reports(self, tmp_path, published, isolated_config):
        blob, digest = published
        serve(blob, digest)
        isolated_config.warehouse.prebuilt_url = URL
        target = tmp_path / "cli.duckdb"
        result = CliRunner().invoke(app, ["sync", "--prebuilt", "--db-path", str(target)])
        assert result.exit_code == 0, result.output
        assert "nanpa_blocks" in result.output
        assert target.exists()

    def test_it_does_not_combine_with_a_source(self, tmp_path):
        result = CliRunner().invoke(
            app, ["sync", "--prebuilt", "--source", "fcc_rmd", "--db-path", str(tmp_path / "x")]
        )
        assert result.exit_code == 1
        assert "does not combine" in result.output
