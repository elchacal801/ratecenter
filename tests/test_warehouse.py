"""Warehouse schema, sync bookkeeping, and load-safety tests."""

from datetime import UTC, datetime, timedelta

import duckdb
import pytest

from phonenum_osint.bulk import Payload, nanpa_blocks
from phonenum_osint.warehouse import SCHEMA_VERSION, SyncStatus, Warehouse, open_warehouse
from tests.conftest import BLOCKS_FIXTURE


class TestSchema:
    def test_creates_all_tables(self, warehouse):
        tables = {
            r["name"]
            for r in warehouse.query("SELECT table_name AS name FROM duckdb_tables()")
        }
        assert {
            "blocks",
            "co_codes",
            "rmd_filings",
            "rmd_frn",
            "form499",
            "sync_log",
            "warehouse_meta",
        } <= tables

    def test_records_schema_version(self, warehouse):
        row = warehouse.query("SELECT value FROM warehouse_meta WHERE key = 'schema_version'")
        assert row[0]["value"] == str(SCHEMA_VERSION)

    def test_reopening_is_idempotent(self, tmp_path):
        path = tmp_path / "w.duckdb"
        with open_warehouse(path) as wh:
            wh.ensure_schema()
        with open_warehouse(path) as wh:
            wh.ensure_schema()
            assert wh.table_count("blocks") == 0

    def test_indexes_exist_for_join_keys(self, warehouse):
        indexes = {
            r["index_name"] for r in warehouse.query("SELECT index_name FROM duckdb_indexes()")
        }
        assert {"idx_blocks_prefix", "idx_blocks_ocn", "idx_rmd_frn", "idx_499_coresid"} <= indexes

    def test_read_only_open_does_not_create_file(self, tmp_path):
        path = tmp_path / "missing.duckdb"
        wh = Warehouse(path, read_only=True)
        with pytest.raises(duckdb.Error):
            wh.con
        assert not path.exists()


class TestSyncLog:
    def test_records_and_reads_back_latest(self, warehouse):
        warehouse.record_sync(
            "nanpa_blocks",
            url="https://example.test/a.zip",
            row_count=10,
            content_hash="abc",
            status="ok",
        )
        status = warehouse.last_sync("nanpa_blocks")
        assert status.row_count == 10
        assert status.status == "ok"
        assert status.url == "https://example.test/a.zip"

    def test_is_append_only_history(self, warehouse):
        for i in range(3):
            warehouse.record_sync(
                "fcc_rmd", url=None, row_count=i, content_hash=str(i), status="ok"
            )
        rows = warehouse.query("SELECT count(*) c FROM sync_log WHERE source = 'fcc_rmd'")
        assert rows[0]["c"] == 3
        assert warehouse.last_sync("fcc_rmd").row_count == 2

    def test_failed_sync_is_not_treated_as_success(self, warehouse):
        warehouse.record_sync(
            "fcc_499", url=None, row_count=None, content_hash=None, status="failed", error="boom"
        )
        assert warehouse.last_sync("fcc_499") is None
        assert warehouse.last_sync("fcc_499", successful_only=False).status == "failed"

    def test_content_hash_lookup(self, warehouse):
        warehouse.record_sync(
            "nanpa_cocodes", url=None, row_count=1, content_hash="deadbeef", status="ok"
        )
        assert warehouse.last_content_hash("nanpa_cocodes") == "deadbeef"

    def test_freshness_lists_never_synced_sources(self, warehouse):
        statuses = {s.source: s for s in warehouse.freshness(["nanpa_blocks", "fcc_rmd"])}
        assert statuses["fcc_rmd"].fetched_at is None
        assert statuses["fcc_rmd"].is_stale(30) is True

    def test_column_map_and_drift_are_persisted(self, warehouse):
        warehouse.record_sync(
            "nanpa_blocks",
            url=None,
            row_count=1,
            content_hash="x",
            status="ok",
            column_map={"ocn": "OCN"},
            unmapped_columns=["Surprise"],
        )
        row = warehouse.query(
            "SELECT column_map, unmapped_columns FROM sync_log ORDER BY fetched_at DESC LIMIT 1"
        )[0]
        assert "OCN" in row["column_map"]
        assert "Surprise" in row["unmapped_columns"]


class TestSyncStatus:
    def test_age_and_staleness(self):
        status = SyncStatus(
            source="x", fetched_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=45)
        )
        assert status.age_days == pytest.approx(45, abs=0.1)
        assert status.is_stale(30) is True
        assert status.is_stale(60) is False

    def test_never_synced_is_stale(self):
        assert SyncStatus(source="x").is_stale(30) is True


class TestLoadSafety:
    def test_failed_load_leaves_previous_data_intact(self, warehouse):
        nanpa_blocks.load(
            warehouse, Payload(url="test://blocks", content=BLOCKS_FIXTURE.read_bytes())
        )
        before = warehouse.table_count("blocks")
        assert before > 0

        with pytest.raises(Exception):
            warehouse.load_delimited(
                "blocks",
                BLOCKS_FIXTURE.with_name("does_not_exist.txt"),
                {"npa": "col0"},
                field_count=1,
                delimiter=",",
            )
        assert warehouse.table_count("blocks") == before

    def test_reload_replaces_rather_than_appends(self, warehouse):
        payload = Payload(url="test://blocks", content=BLOCKS_FIXTURE.read_bytes())
        first = nanpa_blocks.load(warehouse, payload).row_count
        second = nanpa_blocks.load(warehouse, payload).row_count
        assert first == second == warehouse.table_count("blocks")

    def test_loaded_at_is_stamped(self, warehouse):
        nanpa_blocks.load(
            warehouse, Payload(url="test://blocks", content=BLOCKS_FIXTURE.read_bytes())
        )
        row = warehouse.query("SELECT loaded_at FROM blocks LIMIT 1")[0]
        assert row["loaded_at"] is not None

    def test_table_count_of_missing_table_is_zero(self, warehouse):
        assert warehouse.table_count("no_such_table") == 0
