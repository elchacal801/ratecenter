"""Warehouse schema, sync bookkeeping, and load-safety tests."""

from datetime import UTC, datetime, timedelta

import duckdb
import pytest

from ratecenter.bulk import Payload, nanpa_blocks
from ratecenter.exceptions import WarehouseUnavailable
from ratecenter.warehouse import (
    SCHEMA_VERSION,
    SyncStatus,
    Warehouse,
    _unavailable,
    open_for_reading,
    open_warehouse,
)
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
        with pytest.raises(WarehouseUnavailable, match="no database at"):
            wh.con
        assert not path.exists()


class TestOpenForReading:
    """Missing, empty and damaged are different problems with different fixes."""

    def test_missing(self, tmp_path):
        with pytest.raises(WarehouseUnavailable, match="no database at"):
            open_for_reading(tmp_path / "missing.duckdb")

    def test_nothing_in_it(self, warehouse):
        warehouse.con.execute("CHECKPOINT")
        warehouse.close()
        with pytest.raises(WarehouseUnavailable, match="holds no numbering data"):
            open_for_reading(warehouse.path)

    @pytest.mark.parametrize("content", [b"", b"not a database" * 500])
    def test_not_a_database(self, tmp_path, content):
        path = tmp_path / "junk.duckdb"
        path.write_bytes(content)
        with pytest.raises(WarehouseUnavailable, match="damaged, or is not"):
            open_for_reading(path)

    def test_damage_found_part_way_through_is_not_an_empty_answer(self, loaded_warehouse):
        # DuckDB checks each block as it is read, so the file opens.
        class Broken:
            def execute(self, *_):
                raise duckdb.Error("Corrupt database file: computed checksum 1 does not "
                                   "match stored checksum 2 in block at location 3")

            def close(self):
                pass

        loaded_warehouse.close()
        loaded_warehouse._con = Broken()
        with pytest.raises(WarehouseUnavailable, match="damaged"):
            loaded_warehouse.lookup_prefix("225", "224")
        with pytest.raises(WarehouseUnavailable, match="damaged"):
            loaded_warehouse.has_data("blocks")

    def test_a_locked_file_is_not_called_damaged(self, tmp_path):
        path = tmp_path / "t.duckdb"
        path.touch()
        told = _unavailable(path, duckdb.IOException(
            "IO Error: Could not set lock on file: Conflicting lock is held in python"))
        assert "in use by another program" in str(told)

    def test_a_table_an_older_file_lacks_counts_as_empty(self, warehouse):
        assert warehouse.table_count("no_such_table") == 0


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


class TestNameKeysAreRebuilt:
    """A dataset whose content has not changed is never reloaded, so a change
    to how name keys are built has to reach the ones already stored."""

    def test_a_warehouse_from_before_the_change_is_brought_forward(
        self, loaded_warehouse
    ):
        path = loaded_warehouse.path
        want = loaded_warehouse.query(
            "SELECT DISTINCT business_name, business_name_norm FROM rmd_filings ORDER BY ALL"
        )
        indexes = "SELECT index_name FROM duckdb_indexes() ORDER BY 1"
        had = loaded_warehouse.query(indexes)
        loaded_warehouse.con.execute("UPDATE rmd_filings SET business_name_norm = 'OLD KEY'")
        loaded_warehouse.con.execute("UPDATE blocks SET company_norm = 'OLD KEY'")
        loaded_warehouse.con.execute(
            "UPDATE warehouse_meta SET value = '8' WHERE key = 'schema_version'"
        )
        loaded_warehouse.close()

        with Warehouse(path) as wh:
            assert wh.query(
                "SELECT DISTINCT business_name, business_name_norm FROM rmd_filings ORDER BY ALL"
            ) == want
            assert wh.query("SELECT 1 FROM blocks WHERE company_norm = 'OLD KEY' LIMIT 1") == []
            assert wh.query(indexes) == had
            assert wh.query("SELECT value FROM warehouse_meta WHERE key = 'schema_version'")[0][
                "value"
            ] == str(SCHEMA_VERSION)

    def test_schema_10_is_filled_from_filings_already_held(self, loaded_warehouse):
        path = loaded_warehouse.path
        con = loaded_warehouse.con
        con.execute(
            "UPDATE rmd_filings SET other_dba_names = 'Declared Elsewhere LLC', "
            "contact_phone = '(212) 555-0123' WHERE filing_id = "
            "(SELECT min(filing_id) FROM rmd_filings WHERE frn IS NOT NULL)"
        )
        con.execute("DROP TABLE rmd_names")
        con.execute("DROP INDEX IF EXISTS idx_identity_frn")
        con.execute("DROP INDEX IF EXISTS idx_identity_norm")
        con.execute("ALTER TABLE rmd_provider_identity DROP COLUMN contact_phone")
        con.execute("UPDATE warehouse_meta SET value = '9' WHERE key = 'schema_version'")
        loaded_warehouse.close()

        with Warehouse(path) as wh:
            assert wh.query("SELECT 1 FROM rmd_names WHERE name = 'Declared Elsewhere LLC'")
            assert wh.query(
                "SELECT 1 FROM rmd_provider_identity WHERE contact_phone = '2125550123'"
            )

    def test_a_read_only_older_one_still_answers(self, loaded_warehouse):
        # `enrich` opens read-only and cannot add what is missing.
        path = loaded_warehouse.path
        frn = loaded_warehouse.query("SELECT frn FROM rmd_filings WHERE frn IS NOT NULL LIMIT 1")
        con = loaded_warehouse.con
        con.execute("DROP TABLE rmd_names")
        con.execute("DROP INDEX IF EXISTS idx_identity_frn")
        con.execute("DROP INDEX IF EXISTS idx_identity_norm")
        con.execute("ALTER TABLE rmd_provider_identity DROP COLUMN contact_phone")
        loaded_warehouse.close()
        with Warehouse(path, read_only=True) as wh:
            assert wh.resolve_provider(frn=frn[0]["frn"])["provider_rmd_id"]
            assert wh.resolve_provider(company_norm="NOBODYATALL") is None

    def test_a_current_one_is_left_alone(self, loaded_warehouse):
        path = loaded_warehouse.path
        loaded_warehouse.con.execute("UPDATE blocks SET company_norm = 'UNTOUCHED'")
        loaded_warehouse.close()
        with Warehouse(path) as wh:
            assert wh.query("SELECT DISTINCT company_norm AS k FROM blocks") == [
                {"k": "UNTOUCHED"}
            ]
