"""Local DuckDB warehouse holding the authoritative telecom bulk data.

Owns the connection, the schema, and the load/read paths. Knows nothing about
HTTP — the bulk modules fetch, this module stores and answers questions.

Nearly all US telecom assignment data is free bulk download, so correlation is
a local join rather than a network pipeline: faster, reproducible, and it
discloses nothing to a third party.
"""

from __future__ import annotations

import copy
import logging
import tempfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import EllipsisType
from typing import Any

import duckdb

from ratecenter import paths
from ratecenter.exceptions import WarehouseUnavailable

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = paths.config_dir() / "telecom.duckdb"
SCHEMA_VERSION = 12

# warehouse_meta key: the day an FTC sync stopped inside, and how far it got.
_FTC_UNFINISHED = "ftc_complaints_unfinished"

# What makes two FTC records the same complaint. The API publishes each one
# twice, a moment apart in its own sequence, under two ids: on every day
# sampled from February to December 2026 a page of 50 held 26 complaints. The
# id therefore cannot be the key, and counting rows counts everything double.
_FTC_SAME_COMPLAINT = (
    "company_number", "created_at", "violation_at", "consumer_city",
    "consumer_state", "consumer_area_code", "subject", "robocall",
)
# The FCC's consumer complaint data starts in October 2014.
_FCC_CORPUS_BEGAN = date(2014, 10, 1)
_FTC_DISTINCT = f"(SELECT DISTINCT {', '.join(_FTC_SAME_COMPLAINT)} FROM ftc_complaints)"

# Thousands-block status codes, per the NANPA report legend.
BLOCK_STATUS = {
    "AS": "assigned",
    "RT": "retained",
    "AV": "available",
    "AP": "available-pending",
    "AF": "available-future",
}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS blocks (
    npa VARCHAR, nxx VARCHAR, block VARCHAR, npa_nxx_x VARCHAR,
    status VARCHAR, status_desc VARCHAR,
    ocn VARCHAR, company VARCHAR, company_norm VARCHAR, code_holder VARCHAR,
    contaminated VARCHAR, contaminated_tns VARCHAR,
    rate_center VARCHAR, state VARCHAR, region VARCHAR,
    block_effective_date DATE, block_available_date DATE, date_assigned DATE,
    loaded_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS co_codes (
    npa VARCHAR, nxx VARCHAR, npa_nxx VARCHAR,
    ocn VARCHAR, company VARCHAR, company_norm VARCHAR,
    rate_center VARCHAR, state VARCHAR, use_code VARCHAR,
    effective_date DATE, assign_date DATE, initial_growth VARCHAR,
    pooled_code BOOLEAN, in_service BOOLEAN,
    loaded_at TIMESTAMP
);

-- Canadian CO codes, from the CNA. Kept apart from co_codes because a NANPA
-- reload replaces that table wholesale; a lookup falls through to this one.
CREATE TABLE IF NOT EXISTS cnac_co_codes (
    npa VARCHAR, nxx VARCHAR, npa_nxx VARCHAR,
    ocn VARCHAR, company VARCHAR, company_norm VARCHAR,
    rate_center VARCHAR, state VARCHAR, status VARCHAR,
    assign_date DATE, pooled_code BOOLEAN, in_service BOOLEAN,
    remarks VARCHAR, loaded_at TIMESTAMP
);

-- Non-geographic 5XX codes: assigned a prefix at a time, belonging to no place.
CREATE TABLE IF NOT EXISTS codes_5xx (
    npa VARCHAR, nxx VARCHAR, npa_nxx VARCHAR, use_code VARCHAR,
    ocn VARCHAR, company VARCHAR, company_norm VARCHAR, in_service BOOLEAN,
    loaded_at TIMESTAMP
);

-- One row per area code across the whole numbering plan, including the
-- members the CO code files do not cover.
CREATE TABLE IF NOT EXISTS npas (
    npa VARCHAR, type_of_code VARCHAR, assigned BOOLEAN, assignment_date DATE,
    use_code VARCHAR, location VARCHAR, country VARCHAR,
    in_service BOOLEAN, in_service_date DATE,
    overlay_complex VARCHAR, parent_npa VARCHAR, service VARCHAR, time_zone VARCHAR,
    loaded_at TIMESTAMP
);

-- FTC Do Not Call complaints, accumulated a day at a time from the API and
-- keyed by its complaint id. A window, not all time: see ftc_window().
CREATE TABLE IF NOT EXISTS ftc_complaints (
    complaint_id VARCHAR, company_number VARCHAR,
    npa VARCHAR, nxx VARCHAR, block VARCHAR,
    created_at TIMESTAMP, violation_at TIMESTAMP,
    consumer_city VARCHAR, consumer_state VARCHAR, consumer_area_code VARCHAR,
    subject VARCHAR, robocall BOOLEAN, loaded_at TIMESTAMP
);

-- Numbers seen on sites that show incoming texts to anyone, with the day each
-- was last seen there.
CREATE TABLE IF NOT EXISTS disposable_numbers (
    number VARCHAR, npa VARCHAR, nxx VARCHAR, block VARCHAR,
    last_seen DATE, loaded_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS rmd_filings (
    filing_id VARCHAR, frn VARCHAR,
    business_name VARCHAR, business_name_norm VARCHAR, business_address VARCHAR,
    foreign_provider VARCHAR, country VARCHAR,
    other_frns_raw VARCHAR, other_dba_names VARCHAR, previous_dba_names VARCHAR,
    implementation VARCHAR,
    role_voice_service BOOLEAN, role_gateway BOOLEAN, role_intermediate BOOLEAN,
    contact_name VARCHAR, contact_title VARCHAR, contact_department VARCHAR,
    contact_address VARCHAR, contact_country VARCHAR, contact_phone VARCHAR,
    filing_url VARCHAR, last_updated DATE, last_recertified DATE,
    extra JSON, loaded_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS rmd_frn (
    frn VARCHAR, filing_id VARCHAR, is_primary BOOLEAN
);

CREATE TABLE IF NOT EXISTS form499 (
    coresid VARCHAR, filer_499_id VARCHAR,
    legal_name VARCHAR, legal_name_norm VARCHAR,
    dba VARCHAR, holding_company VARCHAR, holding_company_norm VARCHAR,
    management_company VARCHAR, principal_comm_type VARCHAR,
    usf_contributor VARCHAR, last_filing DATE,
    hq_address VARCHAR, hq_city VARCHAR, hq_state VARCHAR, hq_zip VARCHAR,
    other_trade_names VARCHAR,
    dc_agent VARCHAR, dc_agent_address VARCHAR, dc_agent_city VARCHAR,
    dc_agent_state VARCHAR, dc_agent_email VARCHAR, dc_agent_phone VARCHAR,
    jurisdictions VARCHAR, jurisdiction_count INTEGER,
    extra JSON, loaded_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS fcc_complaints (
    ticket_id VARCHAR, issue_date DATE, issue_time VARCHAR, issue_type VARCHAR,
    method VARCHAR, issue VARCHAR, call_type VARCHAR,
    caller_id_number VARCHAR, caller_npa VARCHAR, caller_nxx VARCHAR, caller_block VARCHAR,
    advertiser_number VARCHAR, advertiser_npa VARCHAR, advertiser_nxx VARCHAR,
    advertiser_block VARCHAR,
    consumer_state VARCHAR, consumer_zip VARCHAR, loaded_at TIMESTAMP
);

-- FCC enforcement actions read out of the PDF appendices that publish them.
-- Extraction from prose documents is inherently noisy, so every row keeps the
-- page and the verbatim line it came from: a claim in a case file has to trace
-- back to a spot in the document.
CREATE TABLE IF NOT EXISTS fcc_enforcement (
    rmd_id VARCHAR, frn VARCHAR, company VARCHAR, company_norm VARCHAR,
    action VARCHAR, action_date DATE,
    document_id VARCHAR, document_title VARCHAR, source_url VARCHAR,
    page INTEGER, source_line VARCHAR, loaded_at TIMESTAMP
);

-- RMD history. Providers removed from the Robocall Mitigation Database simply
-- disappear from the next export, and the FCC publishes removal orders only as
-- PDF appendices. Retaining which FRNs were present at each observed export
-- turns that disappearance into a detectable event with no scraping at all.
-- Identity is kept separately because a removed provider is, by definition, no
-- longer in rmd_filings to look its name up in.
CREATE TABLE IF NOT EXISTS rmd_snapshots (
    snapshot_at TIMESTAMP, content_hash VARCHAR,
    row_count BIGINT, source_as_of DATE
);

CREATE TABLE IF NOT EXISTS rmd_presence (
    frn VARCHAR, snapshot_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS rmd_provider_identity (
    frn VARCHAR, filing_id VARCHAR,
    business_name VARCHAR, business_name_norm VARCHAR,
    first_seen TIMESTAMP, last_seen TIMESTAMP,
    contact_phone VARCHAR
);

-- The other names a filer gives for itself, current and previous, one a row.
CREATE TABLE IF NOT EXISTS rmd_names (
    name_norm VARCHAR, name VARCHAR, kind VARCHAR, filing_id VARCHAR, frn VARCHAR
);

-- LocalCallingGuide prefix data: the only free source carrying LATA and true
-- rate-centre coordinates, neither of which is in any NANPA bulk file.
CREATE TABLE IF NOT EXISTS lcg_prefixes (
    npa VARCHAR, nxx VARCHAR, rate_center VARCHAR, state VARCHAR, lata VARCHAR,
    latitude DOUBLE, longitude DOUBLE, ocn VARCHAR, company VARCHAR,
    switch_clli VARCHAR, ilec_ocn VARCHAR, effective_date DATE,
    loaded_at TIMESTAMP
);

-- One row per join key, not per place: a gazetteer name yields several
-- candidate keys (see bulk.rate_center_coords.place_keys) and any of them may
-- be the one a NANPA rate-centre name is written as.
CREATE TABLE IF NOT EXISTS rate_center_coords (
    npa VARCHAR, nxx VARCHAR, place VARCHAR, place_key VARCHAR, state VARCHAR,
    latitude DOUBLE, longitude DOUBLE, source VARCHAR, loaded_at TIMESTAMP
);

-- Documents the enforcement walk has looked at, so a later run starts where
-- the last one stopped and so a decision about a document is auditable rather
-- than repeated. One row per document number actually released.
CREATE TABLE IF NOT EXISTS enforcement_documents (
    document_id VARCHAR, prefix VARCHAR, year INTEGER, number INTEGER,
    url VARCHAR, matched_keywords VARCHAR,
    classification VARCHAR, action VARCHAR, action_date DATE,
    confidence DOUBLE, reasoning VARCHAR, basis VARCHAR,
    recipients_found INTEGER, rows_imported INTEGER,
    status VARCHAR, found_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS sync_log (
    source VARCHAR, url VARCHAR, fetched_at TIMESTAMP,
    row_count BIGINT, content_hash VARCHAR, bytes BIGINT, duration_ms BIGINT,
    source_as_of DATE, column_map JSON, unmapped_columns JSON,
    status VARCHAR, error VARCHAR, schema_version INTEGER
);

CREATE TABLE IF NOT EXISTS warehouse_meta (
    key VARCHAR PRIMARY KEY, value VARCHAR
);
"""

_INDEXES: dict[str, tuple[str, ...]] = {
    "blocks": (
        "CREATE INDEX IF NOT EXISTS idx_blocks_prefix ON blocks (npa, nxx, block)",
        "CREATE INDEX IF NOT EXISTS idx_blocks_ocn ON blocks (ocn)",
        "CREATE INDEX IF NOT EXISTS idx_blocks_norm ON blocks (company_norm)",
    ),
    "co_codes": (
        "CREATE INDEX IF NOT EXISTS idx_cocodes_prefix ON co_codes (npa, nxx)",
        "CREATE INDEX IF NOT EXISTS idx_cocodes_ocn ON co_codes (ocn)",
        "CREATE INDEX IF NOT EXISTS idx_cocodes_norm ON co_codes (company_norm)",
    ),
    "cnac_co_codes": (
        "CREATE INDEX IF NOT EXISTS idx_cnac_prefix ON cnac_co_codes (npa, nxx)",
        "CREATE INDEX IF NOT EXISTS idx_cnac_ocn ON cnac_co_codes (ocn)",
    ),
    "codes_5xx": ("CREATE INDEX IF NOT EXISTS idx_5xx_prefix ON codes_5xx (npa, nxx)",),
    "npas": ("CREATE INDEX IF NOT EXISTS idx_npas_npa ON npas (npa)",),
    "ftc_complaints": (
        "CREATE INDEX IF NOT EXISTS idx_ftc_number ON ftc_complaints (company_number)",
        "CREATE INDEX IF NOT EXISTS idx_ftc_block ON ftc_complaints (npa, nxx, block)",
        "CREATE INDEX IF NOT EXISTS idx_ftc_id ON ftc_complaints (complaint_id)",
    ),
    "disposable_numbers": (
        "CREATE INDEX IF NOT EXISTS idx_disposable_number ON disposable_numbers (number)",
    ),
    "rmd_filings": (
        "CREATE INDEX IF NOT EXISTS idx_rmd_frn ON rmd_filings (frn)",
        "CREATE INDEX IF NOT EXISTS idx_rmd_norm ON rmd_filings (business_name_norm)",
    ),
    "rmd_frn": ("CREATE INDEX IF NOT EXISTS idx_rmdfrn_frn ON rmd_frn (frn)",),
    "fcc_complaints": (
        "CREATE INDEX IF NOT EXISTS idx_cmp_caller ON fcc_complaints (caller_id_number)",
        "CREATE INDEX IF NOT EXISTS idx_cmp_block ON fcc_complaints "
        "(caller_npa, caller_nxx, caller_block)",
        "CREATE INDEX IF NOT EXISTS idx_cmp_adv ON fcc_complaints (advertiser_number)",
    ),
    "fcc_enforcement": (
        "CREATE INDEX IF NOT EXISTS idx_enf_rmd ON fcc_enforcement (rmd_id)",
        "CREATE INDEX IF NOT EXISTS idx_enf_frn ON fcc_enforcement (frn)",
        "CREATE INDEX IF NOT EXISTS idx_enf_norm ON fcc_enforcement (company_norm)",
        "CREATE INDEX IF NOT EXISTS idx_enf_doc ON fcc_enforcement (document_id)",
    ),
    "rmd_presence": (
        "CREATE INDEX IF NOT EXISTS idx_presence_frn ON rmd_presence (frn)",
        "CREATE INDEX IF NOT EXISTS idx_presence_at ON rmd_presence (snapshot_at)",
    ),
    "rmd_provider_identity": (
        "CREATE INDEX IF NOT EXISTS idx_identity_frn ON rmd_provider_identity (frn)",
        "CREATE INDEX IF NOT EXISTS idx_identity_norm "
        "ON rmd_provider_identity (business_name_norm)",
    ),
    "lcg_prefixes": (
        "CREATE INDEX IF NOT EXISTS idx_lcg_prefix ON lcg_prefixes (npa, nxx)",
        "CREATE INDEX IF NOT EXISTS idx_lcg_rc ON lcg_prefixes (rate_center, state)",
    ),
    "rate_center_coords": (
        "CREATE INDEX IF NOT EXISTS idx_rcc_prefix ON rate_center_coords (npa, nxx)",
        "CREATE INDEX IF NOT EXISTS idx_rcc_place ON rate_center_coords (place_key, state)",
    ),
    "form499": (
        "CREATE INDEX IF NOT EXISTS idx_499_coresid ON form499 (coresid)",
        "CREATE INDEX IF NOT EXISTS idx_499_filer ON form499 (filer_499_id)",
        "CREATE INDEX IF NOT EXISTS idx_499_norm ON form499 (legal_name_norm)",
    ),
}


@dataclass
class SyncStatus:
    """Latest ingest state for one dataset, as shown by `config`."""

    source: str
    fetched_at: datetime | None = None
    row_count: int | None = None
    status: str | None = None
    source_as_of: date | None = None
    url: str | None = None

    @property
    def age_days(self) -> float | None:
        if self.fetched_at is None:
            return None
        fetched = self.fetched_at
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=UTC)
        return (datetime.now(UTC) - fetched).total_seconds() / 86400

    def is_stale(self, max_age_days: int) -> bool:
        age = self.age_days
        return age is None or age > max_age_days


# Every stored name key, and the name it is built from.
_NAME_KEYS = {
    "blocks": (("company", "company_norm"),),
    "co_codes": (("company", "company_norm"),),
    "cnac_co_codes": (("company", "company_norm"),),
    "codes_5xx": (("company", "company_norm"),),
    "rmd_filings": (("business_name", "business_name_norm"),),
    "rmd_provider_identity": (("business_name", "business_name_norm"),),
    "form499": (
        ("legal_name", "legal_name_norm"),
        ("holding_company", "holding_company_norm"),
    ),
    "fcc_enforcement": (("company", "company_norm"),),
}


def _rebuild_name_keys(con: duckdb.DuckDBPyConnection) -> None:
    """Recompute stored name keys after the rule that builds them changed.

    A dataset whose content has not changed is not reloaded, so without this a
    warehouse would hold keys built two ways and join some tables to nothing.
    """
    from ratecenter.bulk.columns import sql_company_norm

    logger.info("Rebuilding company name keys for schema 9")
    for table, pairs in _NAME_KEYS.items():
        # An index on the column being rewritten turns this from a second into
        # minutes. They are recreated straight after.
        for (name,) in con.execute(
            "SELECT index_name FROM duckdb_indexes() WHERE table_name = ?", [table]
        ).fetchall():
            con.execute(f"DROP INDEX IF EXISTS {name}")
        assignments = ", ".join(f"{key} = {sql_company_norm(raw)}" for raw, key in pairs)
        con.execute(f"UPDATE {table} SET {assignments}")


def _add_declared_names_and_contacts(con: duckdb.DuckDBPyConnection) -> None:
    """Fill what schema 10 adds from filings the warehouse already holds."""
    from ratecenter.bulk.columns import sql_contact_phone

    con.execute(
        "ALTER TABLE rmd_provider_identity ADD COLUMN IF NOT EXISTS contact_phone VARCHAR"
    )
    con.execute(
        f"UPDATE rmd_provider_identity AS i SET contact_phone = r.phone FROM ("
        f"SELECT frn, any_value({sql_contact_phone('contact_phone')}) AS phone "
        f"FROM rmd_filings WHERE frn IS NOT NULL GROUP BY frn) r WHERE r.frn = i.frn"
    )
    _fill_declared_names(con)


def _drop_repeated_ftc_complaints(con: duckdb.DuckDBPyConnection) -> None:
    """Schema 12: keep one row for each complaint the FTC published twice."""
    con.execute(
        "DELETE FROM ftc_complaints WHERE complaint_id IN ("
        "  SELECT complaint_id FROM ftc_complaints QUALIFY row_number() OVER ("
        f"    PARTITION BY {', '.join(_FTC_SAME_COMPLAINT)} ORDER BY complaint_id) > 1)"
    )


def _fill_declared_names(con: duckdb.DuckDBPyConnection) -> int:
    """One row per other or previous name on each RMD filing.

    The fields are free text holding a list, separated by semicolons or line
    breaks. Commas are left alone, because they are inside "IDT America,
    Corp." more often than between two names; a list written with them stays
    one long name and matches nobody.
    """
    from ratecenter.bulk.columns import sql_company_norm

    parts = " UNION ALL ".join(
        f"SELECT filing_id, frn, '{kind}' AS kind, "
        f"trim(unnest(regexp_split_to_array(coalesce({column}, ''), '[;|\\n\\r]+'))) AS name "
        f"FROM rmd_filings"
        for kind, column in (("other", "other_dba_names"), ("previous", "previous_dba_names"))
    )
    con.execute("DELETE FROM rmd_names")
    con.execute(
        f"INSERT INTO rmd_names SELECT * FROM ("
        f"SELECT {sql_company_norm('name')} AS name_norm, name, kind, filing_id, frn "
        f"FROM ({parts})) WHERE length(name_norm) >= 3 "
        f"AND name_norm NOT IN ('NONE', 'NULL', 'NOTAPPLICABLE', 'SAME', 'SAMEASABOVE')"
    )
    return int(con.execute("SELECT count(*) FROM rmd_names").fetchone()[0])


class Warehouse:
    """Thin wrapper over a DuckDB file holding the bulk telecom datasets."""

    def __init__(self, path: Path | str | None = None, *, read_only: bool = False):
        self.path = Path(path) if path is not None else DEFAULT_DB_PATH
        self.path = self.path.expanduser()
        self._read_only = read_only
        self._con: duckdb.DuckDBPyConnection | None = None
        self._answers: dict[Any, Any] = {}

    # --- lifecycle ---

    @property
    def con(self) -> duckdb.DuckDBPyConnection:
        if self._con is None:
            if not self._read_only:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                self._con = duckdb.connect(str(self.path), read_only=self._read_only)
            except duckdb.Error as exc:
                raise _unavailable(self.path, exc) from exc
            # Everything is stored as naive UTC: a TIMESTAMPTZ round-trip needs
            # pytz, which is not a dependency of this tool.
            self._con.execute("SET TimeZone='UTC'")
            if not self._read_only:
                self._apply_schema(self._con)
        return self._con

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None
        self._answers.clear()

    def prepare(self, numbers: Iterable[str]) -> None:
        """Look up a list of ten-digit numbers and their prefixes all at once.

        Changes nothing about the answers. One query for five thousand numbers
        takes about as long as one for a single number, so a caller with a list
        says so first and each lookup then finds its answer waiting.
        """
        if not self._read_only:
            return
        numbers = list(dict.fromkeys(numbers))
        self._each("prefix", list(dict.fromkeys(n[:6] for n in numbers)), self._lookup_prefixes)
        self._each("fcc", numbers, self._fcc_profiles)
        self._each("ftc", numbers, self._ftc_profiles)
        self._each("disposable", numbers, self._disposable_last_seen)

    def _each(
        self, kind: str, keys: list[str], look_up: Callable[[list[str]], dict[str, Any]]
    ) -> dict[str, Any]:
        """One answer for each key, from a single query for those not yet known."""
        missing = [k for k in keys if (kind, k) not in self._answers]
        found = look_up(missing) if missing else {}
        if self._read_only:
            self._answers.update({(kind, k): v for k, v in found.items()})
            return {k: self._answers[(kind, k)] for k in keys}
        return found

    def _remember(self, key: Any, answer: Callable[[], Any]) -> Any:
        """An answer that repeats down a list, worked out once.

        Only while the file is open read-only, when nothing can change it: a
        list of 5,000 numbers asks about a few hundred carriers, and asks
        whether each table has rows tens of thousands of times.
        """
        if not self._read_only:
            return answer()
        if key not in self._answers:
            self._answers[key] = answer()
        return self._answers[key]

    def __enter__(self) -> Warehouse:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def exists(self) -> bool:
        return self.path.exists()

    def ensure_schema(self) -> None:
        """Create tables and indexes if they are not already present."""
        self._apply_schema(self.con)

    @staticmethod
    def _apply_schema(con: duckdb.DuckDBPyConnection) -> None:
        con.execute(_SCHEMA_SQL)
        built = con.execute(
            "SELECT value FROM warehouse_meta WHERE key = 'schema_version'"
        ).fetchone()
        if built and int(built[0]) < 9:
            _rebuild_name_keys(con)
        if built and int(built[0]) < 10:
            _add_declared_names_and_contacts(con)
        if built and int(built[0]) < 12:
            _drop_repeated_ftc_complaints(con)
        for statements in _INDEXES.values():
            for stmt in statements:
                con.execute(stmt)
        con.execute(
            "INSERT INTO warehouse_meta (key, value) VALUES ('schema_version', ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            [str(SCHEMA_VERSION)],
        )

    # --- loading ---

    def load_delimited(
        self,
        table: str,
        source_path: Path,
        column_exprs: dict[str, str],
        *,
        field_count: int,
        delimiter: str,
        quote: str = '"',
        escape: str | None = None,
        skip_rows: int = 1,
    ) -> int:
        """Load a delimited file into `table` via a staged, positional read.

        Columns are read by position with the header skipped: the CO code file
        publishes 12 headers for 11 data fields, so trusting the header row
        would shift every column.
        """
        columns = ", ".join(f"'col{i}': 'VARCHAR'" for i in range(field_count))
        projection = ",\n            ".join(
            f"{expr} AS {name}" for name, expr in column_exprs.items()
        )
        staging = f"{table}_staging"
        # An empty quote char means "no quoting"; the escape char has to match
        # or DuckDB's sniffer rejects the file outright.
        escape_char = quote if escape is None else escape
        read = (
            f"read_csv('{source_path.as_posix()}', "
            f"delim={_sql_literal(delimiter)}, quote={_sql_literal(quote)}, "
            f"escape={_sql_literal(escape_char)}, header=false, skip={skip_rows}, "
            f"columns={{{columns}}}, null_padding=true, ignore_errors=false, "
            # RMD wraps newlines inside quoted address fields; the parallel
            # scanner cannot combine that with null_padding for short rows.
            f"parallel=false)"
        )
        self.con.execute(f"DROP TABLE IF EXISTS {staging}")
        self.con.execute(
            f"CREATE TABLE {staging} AS SELECT\n            {projection}\n        FROM {read}"
        )
        return self._swap_in(table, staging)

    def load_rows(self, table: str, columns: list[str], rows: Iterable[tuple]) -> int:
        """Load pre-normalized Python rows (used for the Form 499 workbook)."""
        return self._swap_in(table, self._stage_rows(table, columns, rows))

    def append_rows_for_source(
        self,
        table: str,
        columns: list[str],
        rows: Iterable[tuple],
        *,
        source: str,
        source_column: str = "source",
    ) -> int:
        """Insert rows, replacing whatever the same `source` loaded before.

        Additive where `load_rows` is wholesale. Analyst-supplied coordinate
        files complement rather than supersede each other -- a prefix-keyed
        file and a place-name gazetteer both carry rate centres the other does
        not -- so loading one must not discard the other. Re-loading the same
        file replaces only its own rows.
        """
        staging = self._stage_rows(table, columns, rows)
        try:
            count = int(self.con.execute(f"SELECT count(*) FROM {staging}").fetchone()[0])
            self.con.execute("BEGIN TRANSACTION")
            try:
                self.con.execute(
                    f"DELETE FROM {table} WHERE {source_column} = ?", [source]
                )
                self.con.execute(
                    f"INSERT INTO {table} ({', '.join(columns)}) "
                    f"SELECT {', '.join(columns)} FROM {staging}"
                )
                self.con.execute("COMMIT")
            except Exception:
                self.con.execute("ROLLBACK")
                raise
        finally:
            self.con.execute(f"DROP TABLE IF EXISTS {staging}")
        for stmt in _INDEXES.get(table, ()):
            self.con.execute(stmt)
        return count

    def _stage_rows(self, table: str, columns: list[str], rows: Iterable[tuple]) -> str:
        """Write rows into a staging table shaped like `table`; return its name.

        Staged through a temporary CSV rather than executemany: DuckDB spends
        milliseconds per parameterized INSERT, which turns 20k filers into a
        minute and a half of wall clock.
        """
        import csv as _csv

        types = {
            r["column_name"]: r["data_type"]
            for r in self.query(
                "SELECT column_name, data_type FROM duckdb_columns() WHERE table_name = ?",
                [table],
            )
        }
        staging = f"{table}_staging"
        self.con.execute(f"DROP TABLE IF EXISTS {staging}")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / f"{table}.csv"
            count = 0
            with path.open("w", newline="", encoding="utf-8") as handle:
                writer = _csv.writer(handle)
                for row in rows:
                    writer.writerow(["" if v is None else v for v in row])
                    count += 1
            if count == 0:
                self.con.execute(
                    f"CREATE TABLE {staging} AS SELECT {', '.join(columns)} FROM {table} LIMIT 0"
                )
                return staging

            read_columns = ", ".join(f"'col{i}': 'VARCHAR'" for i in range(len(columns)))
            projection = ",\n            ".join(
                f"try_cast(nullif(col{i}, '') AS {types.get(name, 'VARCHAR')}) AS {name}"
                for i, name in enumerate(columns)
            )
            self.con.execute(
                f"CREATE TABLE {staging} AS SELECT\n            {projection}\n"
                f"        FROM read_csv('{path.as_posix()}', header=false, "
                f"columns={{{read_columns}}}, null_padding=true, parallel=false)"
            )
        return staging

    def _swap_in(self, table: str, staging: str) -> int:
        """Atomically replace `table` with `staging`, then rebuild its indexes.

        A failed load leaves the previous data in place rather than truncating
        the warehouse mid-sync.
        """
        count = self.con.execute(f"SELECT count(*) FROM {staging}").fetchone()[0]
        self.con.execute("BEGIN TRANSACTION")
        try:
            self.con.execute(f"DROP TABLE IF EXISTS {table}")
            self.con.execute(f"ALTER TABLE {staging} RENAME TO {table}")
            self.con.execute("COMMIT")
        except Exception:
            self.con.execute("ROLLBACK")
            raise
        self.con.execute(
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS loaded_at TIMESTAMP"
        )
        self.con.execute(
            f"UPDATE {table} SET loaded_at = ? WHERE loaded_at IS NULL",
            [_utcnow()],
        )
        for stmt in _INDEXES.get(table, ()):
            self.con.execute(stmt)
        return int(count)

    def rebuild_rmd_names(self) -> int:
        """Index the other names each filer declares for itself."""
        return _fill_declared_names(self.con)

    def rebuild_rmd_frn(self) -> int:
        """Explode RMD primary + other FRNs into the join table.

        `other_frns` is free text: 'none', 'None', '0003742715',
        '##########; ##########', and prose like 'see list in attached RMP'.
        Only 10-digit tokens are kept; anything else is counted and logged
        rather than silently dropped.
        """
        self.con.execute("DELETE FROM rmd_frn")
        self.con.execute(
            """
            INSERT INTO rmd_frn (frn, filing_id, is_primary)
            SELECT DISTINCT frn, filing_id, TRUE
            FROM rmd_filings WHERE frn IS NOT NULL
            """
        )
        self.con.execute(
            """
            INSERT INTO rmd_frn (frn, filing_id, is_primary)
            SELECT DISTINCT tok AS frn, filing_id, FALSE
            FROM (
                SELECT filing_id,
                       unnest(regexp_extract_all(coalesce(other_frns_raw, ''), '\\d{10}')) AS tok
                FROM rmd_filings
            )
            WHERE tok IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM rmd_frn r
                  WHERE r.frn = tok AND r.filing_id = filing_id
              )
            """
        )
        unparsed = self.con.execute(
            """
            SELECT count(*) FROM rmd_filings
            WHERE other_frns_raw IS NOT NULL
              AND lower(trim(other_frns_raw)) NOT IN ('', 'none', 'n/a', 'no')
              AND regexp_extract_all(other_frns_raw, '\\d{10}') = []
            """
        ).fetchone()[0]
        if unparsed:
            logger.warning(
                "RMD: %d filings have other_frns text with no parseable FRN "
                "(e.g. 'see list in attached RMP')",
                unparsed,
            )
        return int(self.con.execute("SELECT count(*) FROM rmd_frn").fetchone()[0])

    # --- sync bookkeeping ---

    def record_sync(
        self,
        source: str,
        *,
        url: str | None,
        row_count: int | None,
        content_hash: str | None,
        status: str,
        bytes_downloaded: int | None = None,
        duration_ms: int | None = None,
        source_as_of: date | None = None,
        column_map: dict | None = None,
        unmapped_columns: list[str] | None = None,
        error: str | None = None,
    ) -> None:
        import json

        self.con.execute(
            """
            INSERT INTO sync_log (
                source, url, fetched_at, row_count, content_hash, bytes,
                duration_ms, source_as_of, column_map, unmapped_columns,
                status, error, schema_version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                source,
                url,
                _utcnow(),
                row_count,
                content_hash,
                bytes_downloaded,
                duration_ms,
                source_as_of,
                json.dumps(column_map or {}),
                json.dumps(unmapped_columns or []),
                status,
                error,
                SCHEMA_VERSION,
            ],
        )

    def last_sync(self, source: str, *, successful_only: bool = True) -> SyncStatus | None:
        clause = "AND status IN ('ok', 'unchanged')" if successful_only else ""
        row = self.con.execute(
            f"""
            SELECT source, fetched_at, row_count, status, source_as_of, url
            FROM sync_log WHERE source = ? {clause}
            ORDER BY fetched_at DESC LIMIT 1
            """,
            [source],
        ).fetchone()
        if row is None:
            return None
        return SyncStatus(*row)

    def last_content_hash(self, source: str) -> str | None:
        row = self.con.execute(
            """
            SELECT content_hash FROM sync_log
            WHERE source = ? AND status IN ('ok', 'unchanged') AND content_hash IS NOT NULL
            ORDER BY fetched_at DESC LIMIT 1
            """,
            [source],
        ).fetchone()
        return row[0] if row else None

    def freshness(self, sources: Iterable[str]) -> list[SyncStatus]:
        return [self.last_sync(s) or SyncStatus(source=s) for s in sources]

    def table_count(self, table: str) -> int:
        """Rows in a table, or 0 where an older warehouse does not have it.

        Only a missing table counts as empty. A file that cannot be read is
        not an empty one, and saying so sent people to re-download data they
        already had while hiding that the file was damaged.
        """
        def count() -> int:
            try:
                return int(self.con.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
            except duckdb.CatalogException:
                return 0
            except duckdb.Error as exc:
                raise _unavailable(self.path, exc) from exc

        return self._remember(("count", table), count)

    def has_data(self, table: str = "blocks") -> bool:
        return self.table_count(table) > 0

    def query(self, sql: str, params: list | None = None) -> list[dict[str, Any]]:
        try:
            cur = self.con.execute(sql, params or [])
        except duckdb.Error as exc:
            if _is_damage(exc):
                raise _unavailable(self.path, exc) from exc
            raise
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


    # --- prefix / block lookups (replace the per-prefix network calls) ---

    def lookup_block(self, npa: str, nxx: str, block: str) -> dict[str, Any] | None:
        """Assignment record for one thousands block, plus its NXX code holder.

        For a pooled code the block assignee and the code holder are different
        carriers, so both are returned rather than collapsed.
        """
        rows = self.query(
            """
            SELECT
                b.npa, b.nxx, b.block, b.npa_nxx_x,
                b.status, b.status_desc, b.ocn, b.company, b.company_norm,
                b.code_holder, b.contaminated,
                coalesce(b.rate_center, c.rate_center) AS rate_center,
                coalesce(b.state, c.state) AS state,
                b.region, b.block_effective_date, b.date_assigned,
                c.ocn AS code_holder_ocn, c.company AS code_holder_company,
                c.assign_date AS code_assign_date, c.use_code,
                c.initial_growth, c.pooled_code, c.in_service
            FROM blocks b
            LEFT JOIN co_codes c ON c.npa = b.npa AND c.nxx = b.nxx
            WHERE b.npa = ? AND b.nxx = ? AND b.block = ?
            LIMIT 1
            """,
            [npa, nxx, block],
        )
        return rows[0] if rows else None

    def lookup_prefix(self, npa: str, nxx: str) -> dict[str, Any] | None:
        """NXX-level record plus every thousands block under it."""
        key = npa + nxx
        return copy.deepcopy(self._each("prefix", [key], self._lookup_prefixes)[key])

    def _lookup_prefixes(self, prefixes: list[str]) -> dict[str, dict[str, Any] | None]:
        # The area codes narrow it to a small part of the table for a single one.
        areas = list({p[:3] for p in prefixes})
        codes: dict[str, dict[str, Any]] = {}
        for row in self.query(
            """
            SELECT npa, nxx, npa_nxx, ocn, company, company_norm, rate_center, state,
                   use_code, assign_date, initial_growth, pooled_code, in_service
            FROM co_codes
            WHERE npa IN (SELECT unnest($1)) AND npa || nxx IN (SELECT unnest($2))
            ORDER BY npa, nxx, in_service DESC NULLS LAST, ocn
            """,
            [areas, prefixes],
        ):
            codes.setdefault(row["npa"] + row["nxx"], row)
        blocks: dict[str, list[dict[str, Any]]] = {}
        for row in self.query(
            """
            SELECT npa || nxx AS prefix, block, ocn, company, company_norm, status, status_desc,
                   rate_center, state, region, date_assigned, block_effective_date
            FROM blocks
            WHERE npa IN (SELECT unnest($1)) AND npa || nxx IN (SELECT unnest($2))
            ORDER BY prefix, block
            """,
            [areas, prefixes],
        ):
            blocks.setdefault(row.pop("prefix"), []).append(row)

        def record(key: str) -> dict[str, Any] | None:
            npa, nxx, held = key[:3], key[3:], blocks.get(key, [])
            if key not in codes and not held:
                return self._lookup_canadian_prefix(npa, nxx) or self._lookup_5xx_prefix(npa, nxx)
            prefix = codes.get(key) or {"npa": npa, "nxx": nxx, "npa_nxx": f"{npa}-{nxx}"}
            if key not in codes:
                # No CO code record, but the blocks file covers the prefix.
                prefix |= {
                    k: held[0][k]
                    for k in ("ocn", "company", "company_norm", "rate_center", "state")
                }
            prefix["blocks"] = held
            return prefix

        return {key: record(key) for key in prefixes}

    def _lookup_canadian_prefix(self, npa: str, nxx: str) -> dict[str, Any] | None:
        """A Canadian code from the CNA export, shaped like a NANPA one.

        Only a code somebody holds is returned. An unheld code has no carrier
        to report, and answering with an empty record would stop a caller
        looking anywhere else.

        `blocks` is empty rather than synthesised: Canada does not pool, so
        there is no block-level assignment to report and the code holder is
        the holder throughout. `use_code` and `initial_growth` are NANPA
        columns with no CNA counterpart.
        """
        if not self.has_data("cnac_co_codes"):
            return None
        rows = self.query(
            """
            SELECT npa, nxx, npa_nxx, ocn, company, company_norm, rate_center, state,
                   NULL AS use_code, assign_date, NULL AS initial_growth,
                   pooled_code, in_service, status AS code_status
            FROM cnac_co_codes
            WHERE npa = ? AND nxx = ? AND company IS NOT NULL LIMIT 1
            """,
            [npa, nxx],
        )
        if not rows:
            return None
        prefix = rows[0]
        prefix["blocks"] = []
        prefix["_table"] = "cnac_co_codes"
        return prefix

    def _lookup_5xx_prefix(self, npa: str, nxx: str) -> dict[str, Any] | None:
        """An assigned non-geographic 5XX code, shaped like a NANPA one.

        There is no rate centre and no state to report: these codes belong to
        no place, and the absence is the fact.
        """
        if not self.has_data("codes_5xx"):
            return None
        rows = self.query(
            """
            SELECT npa, nxx, npa_nxx, ocn, company, company_norm,
                   NULL AS rate_center, NULL AS state, use_code,
                   NULL AS assign_date, NULL AS initial_growth,
                   NULL AS pooled_code, in_service
            FROM codes_5xx
            WHERE npa = ? AND nxx = ? AND company IS NOT NULL LIMIT 1
            """,
            [npa, nxx],
        )
        if not rows:
            return None
        prefix = rows[0]
        prefix["blocks"] = []
        prefix["_table"] = "codes_5xx"
        return prefix

    def lookup_npa(self, npa: str) -> dict[str, Any] | None:
        """What an area code is: country, location, service, and whether it is live."""
        return self._remember(("npa", npa), lambda: self._lookup_npa(npa))

    def _lookup_npa(self, npa: str) -> dict[str, Any] | None:
        if not self.has_data("npas"):
            return None
        rows = self.query(
            "SELECT npa, type_of_code, assigned, use_code, location, country, in_service, "
            "in_service_date, overlay_complex, parent_npa, service, time_zone "
            "FROM npas WHERE npa = ? LIMIT 1",
            [npa],
        )
        return rows[0] if rows else None

    def covers_prefix(self, npa: str, nxx: str) -> bool:
        row = self.query(
            "SELECT 1 AS hit FROM blocks WHERE npa = ? AND nxx = ? LIMIT 1", [npa, nxx]
        )
        if row:
            return True
        if self.query(
            "SELECT 1 AS hit FROM co_codes WHERE npa = ? AND nxx = ? LIMIT 1", [npa, nxx]
        ):
            return True
        return (
            self._lookup_canadian_prefix(npa, nxx) is not None
            or self._lookup_5xx_prefix(npa, nxx) is not None
        )

    # --- entity resolution: OCN / FRN -> RMD -> Form 499 ---

    def resolve_provider(
        self,
        *,
        ocn: str | None = None,
        frn: str | None = None,
        company_norm: str | None = None,
    ) -> dict[str, Any] | None:
        """Resolve a carrier to its corporate entity.

        FRN is the reliable key: it joins RMD to Form 499 directly. This
        export of the RMD carries no OCN, so an OCN is resolved through the
        normalized company name instead — a weaker bridge, and the returned
        `provider_resolution` says which path was taken so a case file can
        show the difference.
        """
        found = self._remember(
            ("provider", ocn, frn, company_norm),
            lambda: self._resolve_provider(ocn=ocn, frn=frn, company_norm=company_norm),
        )
        return None if found is None else copy.deepcopy(found)

    def _resolve_provider(
        self, *, ocn: str | None, frn: str | None, company_norm: str | None
    ) -> dict[str, Any] | None:
        if frn:
            resolved = self._resolve_by_frn(frn)
            if resolved:
                resolved["provider_resolution"] = "frn"
                return self._attach_related(self._attach_enforcement(resolved, frn=frn))

        if company_norm is None and ocn:
            company_norm = self._company_norm_for_ocn(ocn)

        if company_norm:
            resolved = self._resolve_by_name(company_norm)
            if resolved:
                link = "declared_name" if resolved.get("provider_declared_name") else "name"
                resolved["provider_resolution"] = f"ocn_{link}" if ocn else link
                return self._attach_related(
                    self._attach_enforcement(resolved, company_norm=company_norm)
                )

        # Nothing in the current data. A provider the FCC has removed from the
        # Robocall Mitigation Database disappears from the export entirely, so
        # this is exactly where a removal shows up: the retained history still
        # knows the name, and knows it used to be there.
        return self._resolve_from_history(frn=frn, company_norm=company_norm)

    def _attach_enforcement(
        self, resolved: dict[str, Any], *, frn=None, company_norm=None
    ) -> dict[str, Any]:
        """Attach what is known about enforcement against this provider.

        A published order outranks an inferred disappearance: it is dated, it
        is attributable to a document, and it does not depend on having
        observed two exports. Disappearance is the fallback.
        """
        effective_frn = frn or resolved.get("provider_frn")
        actions = self.enforcement_actions(
            rmd_id=resolved.get("provider_rmd_id"),
            frn=effective_frn,
            company_norm=company_norm,
        )
        if actions:
            enforcement = _enforcement_from_actions(
                actions,
                linked_by_name=frn is None,
                same_name=resolved.get("provider_same_name_filers") or 1,
                declared_name=resolved.get("provider_declared_name"),
            )
            if actions[0]["action"] == "removal" and resolved.get("provider_rmd_id"):
                # Resolved from the current export, so the provider is back in
                # the database it was removed from. The removal happened and
                # stays on the record; leaving it at that would read as "is
                # not registered", which is false.
                snapshot = self.latest_rmd_snapshot()
                as_of = f" as of {_day(snapshot['snapshot_at'])}" if snapshot else ""
                enforcement["provider_enforcement_basis"] += f"; listed there again{as_of}"
                enforcement["provider_reinstated"] = len(actions) == 1
            return {**resolved, **enforcement}

        status = self.rmd_provider_status(
            frn=frn or resolved.get("provider_frn"), company_norm=company_norm
        )
        if not resolved.get("provider_rmd_id"):
            # Resolved through Form 499 alone. Never having been an RMD filer
            # is not the same as having been removed from it.
            return resolved
        if status is None:
            # Fewer than two exports observed, so a disappearance could not
            # have been seen. Absence of evidence, not evidence of absence.
            return resolved
        resolved["provider_enforcement"] = not status["present"]
        if status["present"]:
            resolved["provider_enforcement_basis"] = (
                f"still listed in the Robocall Mitigation Database as of "
                f"{_day(status['checked_at'])} "
                f"({status['snapshots']} exports observed)"
            )
        else:
            resolved["provider_rmd_removed_at"] = status["checked_at"]
            resolved["provider_enforcement_basis"] = _removal_basis(status)
        resolved["provider_rmd_first_seen"] = status["first_seen"]
        return resolved

    def _attach_related(self, resolved: dict[str, Any]) -> dict[str, Any]:
        """Other filers registered with the same contact phone number.

        A corporate family registers its carriers one by one and answers for
        all of them on one line: 107 Verizon companies give the same number.
        So does somebody who files again under a new name. It can also be a
        lawyer or a compliance firm acting for strangers, which is why this is
        reported as what it is, a shared number, and scored as nothing.
        """
        filing_id = resolved.get("provider_rmd_id")
        if not filing_id:
            return resolved
        from ratecenter.bulk.columns import sql_contact_phone

        phone = sql_contact_phone("contact_phone")
        rows = self.query(
            f"SELECT {phone} AS phone, frn FROM rmd_filings WHERE filing_id = ?", [filing_id]
        )
        if not rows or not rows[0]["phone"]:
            return resolved
        others = self.query(
            f"SELECT business_name AS name, any_value(filing_id) AS filing_id FROM rmd_filings "
            f"WHERE {phone} = ? AND filing_id <> ? AND frn IS DISTINCT FROM ? "
            f"GROUP BY business_name ORDER BY business_name",
            [rows[0]["phone"], filing_id, rows[0]["frn"]],
        )
        resolved["provider_related_count"] = len(others)
        resolved["provider_related_filers"] = [o["name"] for o in others[:10]]

        on_record = []
        for other in others:
            actions = self.enforcement_actions(rmd_id=other["filing_id"])
            if actions:
                on_record.append(f"{other['name']}: {_describe_action(actions[0])}")
        if self._has_column("rmd_provider_identity", "contact_phone"):
            for gone in self.query(
                "SELECT i.filing_id, i.business_name, i.last_seen FROM rmd_provider_identity i "
                "WHERE i.contact_phone = ? AND i.frn IS DISTINCT FROM ? "
                "AND NOT EXISTS (SELECT 1 FROM rmd_filings r WHERE r.frn = i.frn) "
                "ORDER BY i.last_seen DESC, i.business_name",
                [rows[0]["phone"], rows[0]["frn"]],
            ):
                actions = self.enforcement_actions(rmd_id=gone["filing_id"])
                what = (
                    _describe_action(actions[0])
                    if actions
                    else "no longer in the Robocall Mitigation Database, last seen "
                    f"{_day(gone['last_seen'])}"
                )
                on_record.append(f"{gone['business_name']}: {what}")
        resolved["provider_related_on_record"] = on_record
        return resolved

    def _has_column(self, table: str, column: str) -> bool:
        return bool(
            self.query(
                "SELECT 1 FROM duckdb_columns() WHERE table_name = ? AND column_name = ?",
                [table, column],
            )
        )

    def _resolve_from_history(
        self, *, frn: str | None, company_norm: str | None
    ) -> dict[str, Any] | None:
        """A provider named in an order, or one that has left the RMD."""
        # A removed provider is in no current table, so its filing ID has to
        # come from retained identity -- which is exactly the case the removal
        # orders describe.
        rmd_id = self.filing_id_for_frn(frn) if frn else None
        actions = self.enforcement_actions(
            rmd_id=rmd_id, frn=frn, company_norm=company_norm
        )
        if actions:
            return {
                "provider_entity": actions[0]["company"],
                "provider_frn": actions[0]["frn"] or frn,
                "provider_rmd_id": actions[0]["rmd_id"],
                "provider_resolution": "fcc_enforcement",
                **_enforcement_from_actions(actions),
            }

        status = self.rmd_provider_status(frn=frn, company_norm=company_norm)
        if status is None or status["present"]:
            return None
        return {
            "provider_entity": status["business_name"],
            "provider_frn": status["frn"],
            "provider_enforcement": True,
            "provider_enforcement_basis": _removal_basis(status),
            "provider_rmd_removed_at": status["checked_at"],
            "provider_rmd_first_seen": status["first_seen"],
            "provider_resolution": "rmd_history",
        }

    def _company_norm_for_ocn(self, ocn: str) -> str | None:
        rows = self.query(
            """
            SELECT company_norm FROM (
                SELECT company_norm, 0 AS place, count(*) AS uses FROM co_codes
                WHERE ocn = ? AND company_norm IS NOT NULL GROUP BY company_norm
                UNION ALL
                SELECT company_norm, 1, count(*) FROM blocks
                WHERE ocn = ? AND company_norm IS NOT NULL GROUP BY company_norm
            ) ORDER BY place, uses DESC, company_norm LIMIT 1
            """,
            [ocn, ocn],
        )
        return rows[0]["company_norm"] if rows else None

    def _resolve_by_frn(self, frn: str) -> dict[str, Any] | None:
        rows = self.query(
            """
            SELECT r.*, f.legal_name, f.dba AS f499_dba, f.holding_company,
                   f.hq_address, f.hq_city, f.hq_state, f.hq_zip,
                   f.principal_comm_type, f.filer_499_id, f.dc_agent
            FROM rmd_frn l
            JOIN rmd_filings r ON r.filing_id = l.filing_id
            LEFT JOIN form499 f ON f.coresid = ?
            WHERE l.frn = ?
            ORDER BY l.is_primary DESC, r.last_updated DESC NULLS LAST, r.filing_id
            LIMIT 1
            """,
            [frn, frn],
        )
        if rows:
            return _provider_record(rows[0])
        # Filed with the FCC but not in the RMD (or vice versa).
        rows = self.query(
            """
            SELECT NULL AS filing_id, coresid AS frn, legal_name AS business_name,
                   NULL AS foreign_provider, NULL AS country, NULL AS implementation,
                   NULL AS role_voice_service, NULL AS role_gateway,
                   NULL AS role_intermediate, other_trade_names AS other_dba_names,
                   legal_name, dba AS f499_dba, holding_company, hq_address, hq_city,
                   hq_state, hq_zip, principal_comm_type, filer_499_id, dc_agent
            FROM form499 WHERE coresid = ? LIMIT 1
            """,
            [frn],
        )
        return _provider_record(rows[0]) if rows else None

    def _resolve_by_name(self, company_norm: str) -> dict[str, Any] | None:
        rows = self.query(
            """
            SELECT r.*, f.legal_name, f.dba AS f499_dba, f.holding_company,
                   f.hq_address, f.hq_city, f.hq_state, f.hq_zip,
                   f.principal_comm_type, f.filer_499_id, f.dc_agent
            FROM rmd_filings r
            LEFT JOIN form499 f ON f.coresid = r.frn
            WHERE r.business_name_norm = ?
            ORDER BY r.last_updated DESC NULLS LAST, r.filing_id
            LIMIT 1
            """,
            [company_norm],
        )
        if rows:
            record = _provider_record(rows[0])
            # Two companies can carry the same name. One has to be shown, and
            # the record says it was a choice.
            record["provider_same_name_filers"] = self.query(
                "SELECT count(DISTINCT frn) AS n FROM rmd_filings WHERE business_name_norm = ?",
                [company_norm],
            )[0]["n"]
            return record
        declared = self._resolve_by_declared_name(company_norm)
        if declared:
            return declared
        rows = self.query(
            """
            SELECT NULL AS filing_id, coresid AS frn, legal_name AS business_name,
                   NULL AS foreign_provider, NULL AS country, NULL AS implementation,
                   NULL AS role_voice_service, NULL AS role_gateway,
                   NULL AS role_intermediate, other_trade_names AS other_dba_names,
                   legal_name, dba AS f499_dba, holding_company, hq_address, hq_city,
                   hq_state, hq_zip, principal_comm_type, filer_499_id, dc_agent
            FROM form499
            WHERE legal_name_norm = ? OR holding_company_norm = ?
            ORDER BY legal_name_norm IS DISTINCT FROM ?, last_filing DESC NULLS LAST,
                     filer_499_id
            LIMIT 1
            """,
            [company_norm, company_norm, company_norm],
        )
        return _provider_record(rows[0]) if rows else None

    def _resolve_by_declared_name(self, company_norm: str) -> dict[str, Any] | None:
        """A filer that gives this as another name of its own.

        IDT Telecom's filing lists "IDT America, Corp.", which is who the
        numbering plan says holds the blocks. The link is the filer's own
        statement, so it is taken only where exactly one filer makes it.
        """
        if not self.has_data("rmd_names"):
            return None
        claims = self.query(
            "SELECT any_value(filing_id) AS filing_id, any_value(name) AS name "
            "FROM rmd_names WHERE name_norm = ? HAVING count(DISTINCT frn) = 1",
            [company_norm],
        )
        if not claims:
            return None
        rows = self.query(
            """
            SELECT r.*, f.legal_name, f.dba AS f499_dba, f.holding_company,
                   f.hq_address, f.hq_city, f.hq_state, f.hq_zip,
                   f.principal_comm_type, f.filer_499_id, f.dc_agent
            FROM rmd_filings r
            LEFT JOIN form499 f ON f.coresid = r.frn
            WHERE r.filing_id = ? LIMIT 1
            """,
            [claims[0]["filing_id"]],
        )
        if not rows:
            return None
        record = _provider_record(rows[0])
        record["provider_declared_name"] = claims[0]["name"]
        return record

    # --- FCC enforcement actions (published orders) ---

    def enforcement_actions(
        self,
        *,
        rmd_id: str | None = None,
        frn: str | None = None,
        company_norm: str | None = None,
    ) -> list[dict[str, Any]]:
        """Published FCC actions naming this provider, newest first.

        Tried strongest first. The RMD filing ID is what the removal orders
        actually list and joins straight to rmd_filings; the FRN is equally
        exact where a document carries one; a company name is the same weak
        bridge that limits OCN resolution. Each row says which matched, because
        naming the wrong company in an enforcement finding is worse than
        naming none.
        """
        by_key = self._remember("enforcement", self._enforcement_by_key)
        matches: list[dict[str, Any]] = []
        seen: set[str] = set()

        for column, value, label in (
            ("rmd_id", rmd_id, "rmd_id"),
            ("frn", frn, "frn"),
            ("company_norm", company_norm, "company_name"),
        ):
            if not value:
                continue
            for row in by_key.get((column, value), ()):
                if row["document_id"] in seen:
                    continue
                seen.add(row["document_id"])
                matches.append({**row, "match": label})
        return matches

    def _enforcement_by_key(self) -> dict[tuple[str, str], list[dict[str, Any]]]:
        """Every published action, under each thing it can be looked up by."""
        found: dict[tuple[str, str], list[dict[str, Any]]] = {}
        if not self.has_data("fcc_enforcement"):
            return found
        for row in self.query(
            "SELECT * FROM fcc_enforcement ORDER BY action_date DESC NULLS LAST, document_id DESC"
        ):
            for column in ("rmd_id", "frn", "company_norm"):
                if row[column]:
                    found.setdefault((column, row[column]), []).append(row)
        return found

    def filing_id_for_frn(self, frn: str) -> str | None:
        """The provider's RMD filing ID, so an order keyed by it can be found."""
        for table in ("rmd_filings", "rmd_provider_identity"):
            if not self.has_data(table):
                continue
            column = "filing_id" if table == "rmd_filings" else "filing_id"
            rows = self.query(
                f"SELECT {column} AS filing_id FROM {table} "
                f"WHERE frn = ? AND {column} IS NOT NULL LIMIT 1",
                [frn],
            )
            if rows:
                return rows[0]["filing_id"]
        return None

    def enforcement_documents(self) -> list[dict[str, Any]]:
        """Which notices have been imported, and how much came out of each."""
        if not self.has_data("fcc_enforcement"):
            return []
        return self.query(
            "SELECT document_id, any_value(document_title) AS title, "
            "any_value(action) AS action, any_value(action_date) AS action_date, "
            "count(*) AS providers, count(frn) AS with_frn "
            "FROM fcc_enforcement GROUP BY document_id "
            "ORDER BY any_value(action_date) DESC NULLS LAST"
        )

    # --- RMD history (enforcement by disappearance) ---

    def record_rmd_snapshot(
        self, *, content_hash: str | None = None, source_as_of: date | None = None
    ) -> dict[str, Any]:
        """Record which FRNs the freshly loaded RMD export contains.

        Called after every `fcc_rmd` load. An export whose content hash matches
        the newest snapshot is not recorded again, so re-running `sync --force`
        does not manufacture a history of identical observations.

        Returns a summary including what changed against the previous snapshot,
        so a sync run can report removals as they are detected.
        """
        from ratecenter.bulk.columns import sql_contact_phone

        rows = self.query(
            "SELECT frn, filing_id, business_name, business_name_norm, "
            f"{sql_contact_phone('contact_phone')} AS phone "
            "FROM rmd_filings WHERE frn IS NOT NULL"
        )
        if not rows:
            logger.info("No RMD filings loaded; nothing to snapshot")
            return {"recorded": False, "reason": "no filings loaded"}

        previous = self.latest_rmd_snapshot()
        if previous and content_hash and previous["content_hash"] == content_hash:
            logger.info("RMD export unchanged since %s; snapshot not recorded",
                        previous["snapshot_at"])
            return {"recorded": False, "reason": "content unchanged", **previous}

        stamp = _utcnow()
        current = {r["frn"] for r in rows}
        prior = (
            {
                r["frn"]
                for r in self.query(
                    "SELECT frn FROM rmd_presence WHERE snapshot_at = ?",
                    [previous["snapshot_at"]],
                )
            }
            if previous
            else set()
        )

        self.con.execute("BEGIN TRANSACTION")
        try:
            self.con.execute(
                "INSERT INTO rmd_snapshots VALUES (?, ?, ?, ?)",
                [stamp, content_hash, len(current), source_as_of],
            )
            self.con.executemany(
                "INSERT INTO rmd_presence VALUES (?, ?)",
                [(frn, stamp) for frn in sorted(current)],
            )
            # Identity is upserted, never deleted: the name of a provider that
            # has since been removed is the whole point of keeping it.
            self.con.executemany(
                """
                UPDATE rmd_provider_identity
                   SET filing_id = ?, business_name = ?,
                       business_name_norm = ?, last_seen = ?, contact_phone = ?
                 WHERE frn = ?
                """,
                [(r["filing_id"], r["business_name"], r["business_name_norm"],
                  stamp, r["phone"], r["frn"]) for r in rows],
            )
            self.con.executemany(
                """
                INSERT INTO rmd_provider_identity (frn, filing_id, business_name,
                       business_name_norm, first_seen, last_seen, contact_phone)
                SELECT ?, ?, ?, ?, ?, ?, ?
                 WHERE NOT EXISTS (
                    SELECT 1 FROM rmd_provider_identity WHERE frn = ?
                 )
                """,
                [(r["frn"], r["filing_id"], r["business_name"],
                  r["business_name_norm"], stamp, stamp, r["phone"], r["frn"])
                 for r in rows],
            )
            self.con.execute("COMMIT")
        except Exception:
            self.con.execute("ROLLBACK")
            raise
        for stmt in _INDEXES.get("rmd_presence", ()):
            self.con.execute(stmt)
        for stmt in _INDEXES.get("rmd_provider_identity", ()):
            self.con.execute(stmt)

        removed, added = sorted(prior - current), sorted(current - prior)
        if previous and removed:
            logger.warning(
                "RMD: %d provider(s) present on %s are absent from this export",
                len(removed), previous["snapshot_at"],
            )
        return {
            "recorded": True,
            "snapshot_at": stamp,
            "total": len(current),
            "removed": removed,
            "added": added if previous else [],
            "is_first": previous is None,
        }

    def latest_rmd_snapshot(self) -> dict[str, Any] | None:
        if not self.has_data("rmd_snapshots"):
            return None
        rows = self.query(
            "SELECT snapshot_at, content_hash, row_count, source_as_of "
            "FROM rmd_snapshots ORDER BY snapshot_at DESC LIMIT 1"
        )
        return rows[0] if rows else None

    def rmd_snapshot_count(self) -> int:
        if not self.has_data("rmd_snapshots"):
            return 0
        return int(self.con.execute("SELECT count(*) FROM rmd_snapshots").fetchone()[0])

    def rmd_changes(self, *, limit: int | None = None) -> dict[str, Any]:
        """What changed between the two most recent RMD snapshots.

        Returns empty lists rather than guesses when only one snapshot exists:
        a single observation cannot show a disappearance, and the caller has to
        be able to tell "nothing was removed" from "we have not looked twice".
        """
        snapshots = self.query(
            "SELECT snapshot_at, row_count FROM rmd_snapshots "
            "ORDER BY snapshot_at DESC LIMIT 2"
        ) if self.has_data("rmd_snapshots") else []

        if len(snapshots) < 2:
            return {
                "comparable": False,
                "snapshots": len(snapshots),
                "removed": [],
                "added": [],
            }

        current, previous = snapshots[0], snapshots[1]
        clause = f"LIMIT {int(limit)}" if limit else ""

        removed = self.query(
            f"""
            SELECT i.frn, i.business_name, i.business_name_norm, i.first_seen, i.last_seen
              FROM rmd_presence p
              JOIN rmd_provider_identity i ON i.frn = p.frn
             WHERE p.snapshot_at = ?
               AND NOT EXISTS (
                   SELECT 1 FROM rmd_presence c
                    WHERE c.frn = p.frn AND c.snapshot_at = ?
               )
             ORDER BY i.business_name
             {clause}
            """,
            [previous["snapshot_at"], current["snapshot_at"]],
        )
        added = self.query(
            f"""
            SELECT i.frn, i.business_name, i.first_seen
              FROM rmd_presence p
              JOIN rmd_provider_identity i ON i.frn = p.frn
             WHERE p.snapshot_at = ?
               AND NOT EXISTS (
                   SELECT 1 FROM rmd_presence q
                    WHERE q.frn = p.frn AND q.snapshot_at = ?
               )
             ORDER BY i.business_name
             {clause}
            """,
            [current["snapshot_at"], previous["snapshot_at"]],
        )
        return {
            "comparable": True,
            "snapshots": self.rmd_snapshot_count(),
            "previous_at": previous["snapshot_at"],
            "current_at": current["snapshot_at"],
            "previous_rows": previous["row_count"],
            "current_rows": current["row_count"],
            "removed": removed,
            "added": added,
        }

    def rmd_provider_status(
        self, *, frn: str | None = None, company_norm: str | None = None
    ) -> dict[str, Any] | None:
        """Whether a provider is still in the RMD, and since when.

        `None` means the question cannot be answered -- either the provider was
        never observed, or only one export has ever been seen, in which case a
        disappearance is undetectable and must not be reported as absence of
        one.
        """
        if self.rmd_snapshot_count() < 2:
            return None
        if frn:
            rows = self.query(
                "SELECT * FROM rmd_provider_identity WHERE frn = ? LIMIT 1", [frn]
            )
        elif company_norm:
            rows = self.query(
                "SELECT * FROM rmd_provider_identity WHERE business_name_norm = ? "
                "ORDER BY last_seen DESC LIMIT 1",
                [company_norm],
            )
        else:
            return None
        if not rows:
            return None

        identity = rows[0]
        latest = self.latest_rmd_snapshot()
        present = bool(self.query(
            "SELECT 1 FROM rmd_presence WHERE frn = ? AND snapshot_at = ? LIMIT 1",
            [identity["frn"], latest["snapshot_at"]],
        ))
        return {
            "frn": identity["frn"],
            "business_name": identity["business_name"],
            "present": present,
            "first_seen": identity["first_seen"],
            "last_seen": identity["last_seen"],
            "checked_at": latest["snapshot_at"],
            "snapshots": self.rmd_snapshot_count(),
        }

    # --- enforcement document discovery ---

    def record_enforcement_document(self, row: dict) -> None:
        """Record what a walk found, replacing any earlier verdict on it.

        Re-recorded rather than appended, so re-running a walk with
        classification turned on upgrades the row instead of leaving two
        disagreeing verdicts about one document.
        """
        self.con.execute(
            "DELETE FROM enforcement_documents WHERE document_id = ?",
            [row["document_id"]],
        )
        self.con.execute(
            "INSERT INTO enforcement_documents (document_id, prefix, year, number, "
            "url, matched_keywords, classification, action, action_date, confidence, "
            "reasoning, basis, recipients_found, rows_imported, status, found_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                row["document_id"], row.get("prefix"), row.get("year"), row.get("number"),
                row.get("url"), row.get("matched_keywords"), row.get("classification"),
                row.get("action"), row.get("action_date"), row.get("confidence"),
                row.get("reasoning"), row.get("basis"), row.get("recipients_found", 0),
                row.get("rows_imported", 0), row.get("status", "seen"), row.get("found_at"),
            ],
        )

    def last_enforcement_document(self, prefix: str, year: int) -> int:
        """The highest document number already walked for this prefix and year.

        Zero when none has been, so a first walk starts at the beginning and a
        later one resumes rather than re-fetching what it already read.
        """
        rows = self.query(
            "SELECT max(number) AS n FROM enforcement_documents "
            "WHERE prefix = ? AND year = ?",
            [prefix, year],
        )
        return int(rows[0]["n"]) if rows and rows[0]["n"] is not None else 0

    def discovered_document(self, document_id: str) -> dict | None:
        """What the walk decided about one document, if it has seen it."""
        rows = self.query(
            "SELECT * FROM enforcement_documents WHERE document_id = ?", [document_id]
        )
        return rows[0] if rows else None

    def discovered_documents(
        self, *, classification: str | None = None, limit: int = 100
    ) -> list[dict]:
        """What the walk has looked at, newest first.

        Distinct from `enforcement_documents()`, which reports the notices
        whose providers have been imported: this is the walk's own record of
        which document numbers were fetched and what was decided about them.
        """
        sql = "SELECT * FROM enforcement_documents"
        params: list = []
        if classification:
            sql += " WHERE classification = ?"
            params.append(classification)
        sql += " ORDER BY year DESC, number DESC LIMIT ?"
        params.append(limit)
        return self.query(sql, params)

    # --- LocalCallingGuide prefix data ---

    def lookup_lcg(self, npa: str, nxx: str) -> dict[str, Any] | None:
        """LATA, switch, and true rate-centre coordinates for one prefix."""
        if not self.has_data("lcg_prefixes"):
            return None
        rows = self.query(
            "SELECT rate_center, state, lata, latitude, longitude, ocn, company, "
            "switch_clli, ilec_ocn, effective_date FROM lcg_prefixes "
            "WHERE npa = ? AND nxx = ? LIMIT 1",
            [npa, nxx],
        )
        return rows[0] if rows else None

    def rebuild_lcg_coords(self) -> int:
        """Feed LCG's rate-centre coordinates into the coordinate table.

        These are the real thing -- a coordinate for the rate centre itself,
        keyed by prefix -- where a gazetteer only ever offers the coordinates
        of a place whose name happens to match. They are loaded under their own
        source label so re-running replaces them and leaves any analyst-supplied
        file alone, and because they are prefix-keyed they win every lookup.
        """
        rows = self.query(
            "SELECT DISTINCT npa, nxx, rate_center, state, latitude, longitude "
            "FROM lcg_prefixes "
            "WHERE latitude IS NOT NULL AND longitude IS NOT NULL"
        )
        if not rows:
            logger.info("No LCG coordinates to bridge into rate_center_coords")
            return 0
        stamp = _utcnow()
        return self.append_rows_for_source(
            "rate_center_coords",
            ["npa", "nxx", "place", "place_key", "state",
             "latitude", "longitude", "source", "loaded_at"],
            [
                (r["npa"], r["nxx"], r["rate_center"], None, r["state"],
                 r["latitude"], r["longitude"], "lcg", stamp)
                for r in rows
            ],
            source="lcg",
        )

    # --- rate-centre coordinates (analyst-supplied, see bulk/rate_center_coords) ---

    def rate_center_coords(
        self, npa: str, nxx: str, rate_center: str | None, state: str | None
    ) -> tuple[float, float] | None:
        """Coordinates for a prefix's rate centre, or None if not loaded.

        A prefix-keyed match wins over a place-name match: it is exact, where
        the name match relies on a rate centre being named after a place.
        """
        if not self.has_data("rate_center_coords"):
            return None

        by_prefix = self._remember("coords_by_prefix", lambda: self.query(
            "SELECT 1 FROM rate_center_coords WHERE npa IS NOT NULL LIMIT 1"
        ))
        if by_prefix:
            rows = self.query(
                "SELECT latitude, longitude FROM rate_center_coords "
                "WHERE npa = ? AND nxx = ? ORDER BY source, place, latitude LIMIT 1",
                [npa, nxx],
            )
            if rows:
                return rows[0]["latitude"], rows[0]["longitude"]

        if not rate_center:
            return None
        return self._remember(
            ("coords", rate_center, state), lambda: self._place_coords(rate_center, state)
        )

    def _place_coords(self, rate_center: str, state: str | None) -> tuple[float, float] | None:
        from ratecenter.bulk.rate_center_coords import lookup_keys

        clause = "AND state = ?" if state else ""
        tail = [state.upper()] if state else []
        # Keys are tried most-specific first, and the SQL is ordered so a given
        # warehouse always answers a given prefix the same way -- a case file
        # cannot cite a coordinate that moves between runs.
        for key in lookup_keys(rate_center, state):
            rows = self.query(
                f"SELECT latitude, longitude FROM rate_center_coords "
                f"WHERE place_key = ? {clause} "
                f"ORDER BY source, place, latitude LIMIT 1",
                [key, *tail],
            )
            if rows:
                return rows[0]["latitude"], rows[0]["longitude"]
        return None

    # --- complaint corpus (FTC Do Not Call) ---

    def append_ftc_complaints(
        self,
        columns: list[str],
        rows: Iterable[tuple],
        *,
        unfinished: tuple[date, int] | None | EllipsisType = ...,
    ) -> int:
        """Add complaints not already held; return how many were new.

        Additive, because the corpus is built a day at a time and a day is
        re-read on the next sync. A complaint is known by what it says and not
        by its id, because the API gives each one two (see _FTC_SAME_COMPLAINT).

        `unfinished` is the day a sync stopped part way through and how far it
        got, or None when it left no such day. It is written with the rows or
        not at all: half a day held with nothing saying so would pass for a
        whole one.
        """
        staging = self._stage_rows("ftc_complaints", columns, rows)
        self.con.execute("BEGIN TRANSACTION")
        try:
            before = self.table_count("ftc_complaints")
            self.con.execute(
                f"INSERT INTO ftc_complaints ({', '.join(columns)}, loaded_at) "
                f"SELECT {', '.join('s.' + c for c in columns)}, ? FROM ("
                f"  SELECT * FROM {staging} QUALIFY row_number() OVER ("
                f"    PARTITION BY {', '.join(_FTC_SAME_COMPLAINT)} ORDER BY complaint_id) = 1"
                f") s WHERE NOT EXISTS (SELECT 1 FROM ftc_complaints f WHERE "
                + " AND ".join(f"f.{c} IS NOT DISTINCT FROM s.{c}" for c in _FTC_SAME_COMPLAINT)
                + ")",
                [_utcnow()],
            )
            if unfinished is not ...:
                self.con.execute("DELETE FROM warehouse_meta WHERE key = ?", [_FTC_UNFINISHED])
                if unfinished:
                    self.con.execute(
                        "INSERT INTO warehouse_meta (key, value) VALUES (?, ?)",
                        [_FTC_UNFINISHED, f"{unfinished[0].isoformat()} {unfinished[1]}"],
                    )
            added = self.table_count("ftc_complaints") - before
            self.con.execute("COMMIT")
            return added
        except Exception:
            self.con.execute("ROLLBACK")
            raise
        finally:
            self.con.execute(f"DROP TABLE IF EXISTS {staging}")

    def ftc_unfinished_day(self) -> tuple[date, int] | None:
        """The day the last FTC sync stopped inside, and how many it had read."""
        row = self.con.execute(
            "SELECT value FROM warehouse_meta WHERE key = ?", [_FTC_UNFINISHED]
        ).fetchone()
        if row is None:
            return None
        day, offset = row[0].split()
        return date.fromisoformat(day), int(offset)

    def ftc_window(self) -> dict[str, Any] | None:
        """The span of complaint dates held, or None when there are none.

        Every count drawn from this table is a count *within this window*, and
        the window is what makes a zero mean anything. So a day only half read
        does not extend it, unless it is the only day there is.
        """
        return self._remember("ftc_window", self._ftc_window)

    def _ftc_window(self) -> dict[str, Any] | None:
        if not self.has_data("ftc_complaints"):
            return None
        unfinished = self.ftc_unfinished_day()
        sql = (
            "SELECT min(created_at)::DATE AS first_day, max(created_at)::DATE AS last_day, "
            f"count(*) AS complaints FROM {_FTC_DISTINCT}"
        )
        row = None
        if unfinished:
            row = self.query(sql + " WHERE created_at::DATE <> ?", [unfinished[0]])[0]
        if row is None or not row["complaints"]:
            row = self.query(sql)[0]
        row["days"] = (row["last_day"] - row["first_day"]).days + 1
        return row

    def ftc_profile(self, npa: str, nxx: str, xxxx: str) -> dict[str, Any] | None:
        """FTC complaints naming one number, with the window they were counted in.

        None when the corpus has not been synced, so the caller reports the
        signal as uncollected rather than as zero.
        """
        number = f"{npa}{nxx}{xxxx}"
        return self._each("ftc", [number], self._ftc_profiles)[number]

    def _ftc_profiles(self, numbers: list[str]) -> dict[str, dict[str, Any] | None]:
        window = self.ftc_window()
        if window is None:
            return dict.fromkeys(numbers)
        span = [window["first_day"], window["last_day"]]
        # DISTINCT, because a warehouse opened read-only may date from before
        # repeated complaints were removed from it.
        own: dict[str, list[dict[str, Any]]] = {}
        for row in self.query(
            f"SELECT DISTINCT {', '.join(_FTC_SAME_COMPLAINT)} FROM ftc_complaints "
            "WHERE company_number IN (SELECT unnest(?)) AND created_at::DATE BETWEEN ? AND ? "
            "ORDER BY created_at, subject, consumer_city, violation_at",
            [numbers, *span],
        ):
            own.setdefault(row["company_number"], []).append(row)
        density = {
            row["place"]: row["numbers"]
            for row in self.query(
                "SELECT left(company_number, 7) AS place, count(DISTINCT company_number) AS "
                "numbers FROM ftc_complaints WHERE left(company_number, 7) IN (SELECT unnest(?)) "
                "AND created_at::DATE BETWEEN ? AND ? GROUP BY place",
                [[n[:7] for n in numbers], *span],
            )
        }

        def profile(number: str) -> dict[str, Any]:
            rows = own.get(number, [])
            month = window["last_day"] - timedelta(days=30)
            return {
                "complaints": len(rows),
                "recent_complaints": sum(1 for r in rows if r["created_at"].date() > month),
                "first_seen": rows[0]["created_at"].date() if rows else None,
                "last_seen": rows[-1]["created_at"].date() if rows else None,
                "robocalls": sum(1 for r in rows if r["robocall"]),
                # One entry per complaint, not per distinct subject:
                # concentration is a share of complaints, and a de-duplicated
                # list cannot express one.
                "subjects": [r["subject"] for r in rows if r["subject"] is not None],
                "block_numbers_complained": density.get(number[:7], 0),
                "window_start": window["first_day"],
                "window_end": window["last_day"],
                "window_days": window["days"],
            }

        return {number: profile(number) for number in numbers}

    # --- disposable numbers ---

    def disposable_listings(self, numbers: Iterable[str]) -> dict[str, date | None] | None:
        """The +1 numbers among these that are on the list, with the day last seen.

        None when the list has not been synced, so a caller can tell "not on
        it" from "nobody looked".
        """
        if not self.has_data("disposable_numbers"):
            return None
        wanted = {n.removeprefix("+1"): n for n in numbers}
        seen = self._each("disposable", list(wanted), self._disposable_last_seen)
        return {wanted[n]: day for n, (listed, day) in seen.items() if listed}

    def _disposable_last_seen(self, numbers: list[str]) -> dict[str, tuple[bool, date | None]]:
        rows = self.query(
            "SELECT number, max(last_seen) AS last_seen FROM disposable_numbers "
            "WHERE number IN (SELECT unnest(?)) GROUP BY number",
            [numbers],
        )
        listed = {r["number"]: (True, r["last_seen"]) for r in rows}
        return {n: listed.get(n, (False, None)) for n in numbers}

    def disposable_in_block(self, npa: str, nxx: str, block: str) -> int | None:
        """How many numbers in one thousands block are on the list."""
        if not self.has_data("disposable_numbers"):
            return None
        counts = self._remember("disposable_blocks", lambda: {
            r["place"]: r["n"] for r in self.query(
                "SELECT npa || nxx || block AS place, count(DISTINCT number) AS n "
                "FROM disposable_numbers GROUP BY place"
            )
        })
        return counts.get(f"{npa}{nxx}{block}", 0)

    # --- complaint corpus (FCC unwanted-call complaints) ---

    def complaint_profile(self, npa: str, nxx: str, xxxx: str) -> dict[str, Any] | None:
        """Complaint history for one number, plus its thousands block.

        Returns None when the complaints dataset has not been synced, so the
        caller can report the signal as uncollected rather than as clean.
        """
        number = f"{npa}{nxx}{xxxx}"
        return self._each("fcc", [number], self._fcc_profiles)[number]

    def _fcc_profiles(self, numbers: list[str]) -> dict[str, dict[str, Any] | None]:
        if not self.has_data("fcc_complaints"):
            return dict.fromkeys(numbers)

        # The date is what the consumer typed. The corpus holds the years 1 and
        # 9999, so a first or last date counts only if it can have happened.
        as_of = self._remember("fcc_as_of", self._fcc_as_of)
        own = {
            row["number"]: row
            for row in self.query(
                """
                SELECT caller_id_number AS number, count(*) AS complaints,
                       count(*) FILTER (WHERE issue_date BETWEEN $2 - 365 AND $2) AS recent,
                       min(issue_date) FILTER (WHERE issue_date BETWEEN $3 AND $2) AS first_seen,
                       max(issue_date) FILTER (WHERE issue_date BETWEEN $3 AND $2) AS last_seen
                FROM fcc_complaints WHERE caller_id_number IN (SELECT unnest($1)) GROUP BY number
                """,
                [numbers, as_of, _FCC_CORPUS_BEGAN],
            )
        }
        # Density is over distinct complained-about numbers, not raw complaint
        # rows: one furious consumer filing forty times is not forty numbers.
        density = {
            row["place"]: row["numbers"]
            for row in self.query(
                "SELECT left(caller_id_number, 7) AS place, "
                "count(DISTINCT caller_id_number) AS numbers FROM fcc_complaints "
                "WHERE left(caller_id_number, 7) IN (SELECT unnest(?)) GROUP BY place",
                [[n[:7] for n in numbers]],
            )
        }
        advertised = {
            row["number"]: row["n"]
            for row in self.query(
                "SELECT advertiser_number AS number, count(*) AS n FROM fcc_complaints "
                "WHERE advertiser_number IN (SELECT unnest(?)) GROUP BY number",
                [numbers],
            )
        }

        def profile(number: str) -> dict[str, Any]:
            row = own.get(number, {})
            complaints, as_advertiser = row.get("complaints", 0), advertised.get(number, 0)
            return {
                "complaints": complaints,
                "recent_complaints": row.get("recent", 0),
                "as_of": as_of,
                "first_seen": row.get("first_seen"),
                "last_seen": row.get("last_seen"),
                "block_numbers_complained": density.get(number[:7], 0),
                "seen_as_advertiser": as_advertiser,
                # Spoofing indicator: shows up on caller ID but never as the
                # callback number the operation actually controls.
                "caller_id_only": bool(complaints) and as_advertiser == 0,
            }

        return {number: profile(number) for number in numbers}

    def _fcc_as_of(self) -> date:
        """The newest complaint date that is not in the future of its own load."""
        found = self.query(
            "SELECT max(issue_date) AS newest FROM fcc_complaints "
            "WHERE issue_date <= loaded_at::DATE"
        )[0]["newest"]
        return found or _utcnow().date()

    def callback_partners(self, npa: str, nxx: str, xxxx: str) -> list[dict[str, Any]]:
        """Other numbers people were told to call back when this one was shown."""
        if not self.has_data("fcc_complaints"):
            return []
        return self.query(
            """
            SELECT advertiser_number, count(*) AS complaints
            FROM fcc_complaints
            WHERE caller_id_number = ? AND advertiser_number <> caller_id_number
            GROUP BY 1 ORDER BY complaints DESC, 1 LIMIT 25
            """,
            [f"{npa}{nxx}{xxxx}"],
        )


def open_for_reading(path: Path | str | None = None) -> Warehouse:
    """The configured warehouse, read-only and holding numbering data.

    Raises WarehouseUnavailable, saying which of the four things is wrong and
    what to do about it. Every command that answers questions opens the
    database here, so none of them can carry on without one unawares.
    """
    from ratecenter.config import get_config

    path = Path(path or get_config().warehouse.db_path).expanduser()
    if not path.exists():
        raise WarehouseUnavailable(_no_database(path))
    wh = Warehouse(path, read_only=True)
    try:
        if not wh.has_data("blocks"):
            raise WarehouseUnavailable(
                f"The database at {path} holds no numbering data. Run `ratecenter sync` to "
                "fill it, or `ratecenter sync --prebuilt --force` to replace it."
            )
    except Exception:
        wh.close()
        raise
    return wh


def _no_database(path: Path) -> str:
    return (
        f"There is no database at {path}. Run `ratecenter sync --prebuilt` to download "
        "one, or `ratecenter sync` to build it."
    )


def _is_damage(exc: duckdb.Error) -> bool:
    return "corrupt" in str(exc).lower() or isinstance(
        exc, (duckdb.IOException, duckdb.FatalException, duckdb.InternalException)
    )


def _unavailable(path: Path, exc: duckdb.Error) -> WarehouseUnavailable:
    if not path.exists():
        return WarehouseUnavailable(_no_database(path))
    detail = str(exc).strip().splitlines()[0][:200]
    # DuckDB's own words. A damaged file is reported by "block", so not just "lock".
    if "conflicting lock" in detail.lower() or "could not set lock" in detail.lower():
        return WarehouseUnavailable(
            f"The database at {path} is in use by another program, probably a "
            f"`ratecenter sync`. Try again when it finishes. ({detail})"
        )
    return WarehouseUnavailable(
        f"The database at {path} is damaged, or is not a ratecenter database. Move it "
        f"aside and run `ratecenter sync --prebuilt` for a fresh one. ({detail})"
    )


def _day(value: Any) -> str:
    """Date part of a snapshot timestamp, for a human-readable basis string."""
    return str(value)[:10]


_ACTION_WORDS = {
    "removal": "removed from the Robocall Mitigation Database",
    "cease_and_desist": "issued a cease-and-desist",
    "blocking_order": "subject to a call-blocking order",
    "other": "named in an enforcement action",
}


def _describe_action(action: dict[str, Any]) -> str:
    """What an order did, when, and which one."""
    described = _ACTION_WORDS.get(action["action"], _ACTION_WORDS["other"])
    when = f" on {action['action_date']}" if action.get("action_date") else ""
    # Page 0 means the text rendering, which has no page breaks -- citing
    # "page 0" in a case file would read as a parsing error.
    where = f" (page {action['page']})" if action.get("page") else ""
    return f"{described}{when} per FCC {action['document_id']}{where}"


def _enforcement_from_actions(
    actions: list[dict[str, Any]],
    *,
    linked_by_name: bool = False,
    same_name: int = 1,
    declared_name: str | None = None,
) -> dict[str, Any]:
    """Turn matched orders into the provider_enforcement fields.

    The basis names the document, the date, and how the provider was matched.
    An FRN match is exact; a name match is the weak bridge, and saying so is
    what lets an analyst decide whether to rely on it.

    `linked_by_name` is the other half of that. An order can match a filing
    exactly while the carrier was only ever connected to that filing by its
    name, and "matched by RMD filing ID" on its own hides the weaker step.
    """
    newest = actions[0]
    match = {
        "rmd_id": f"matched by RMD filing ID {newest['rmd_id']}",
        "frn": "matched by FRN",
    }.get(
        newest.get("match"),
        "matched by company name, which is not an exact identifier",
    )
    if linked_by_name and newest.get("match") in ("rmd_id", "frn"):
        match += (
            f"; that filing gives \"{declared_name}\" as another name of its own"
            if declared_name
            else "; the carrier was linked to that filing by company name"
        )
        if same_name > 1:
            match += f", which {same_name} registered companies share"
    extra = (
        f"; {len(actions) - 1} further action(s) on record" if len(actions) > 1 else ""
    )
    return {
        "provider_enforcement": True,
        "provider_enforcement_basis": f"{_describe_action(newest)}, {match}{extra}",
        "provider_enforcement_actions": [
            {
                "action": a["action"],
                "date": str(a["action_date"]) if a.get("action_date") else None,
                "document_id": a["document_id"],
                "document_title": a.get("document_title"),
                "source_url": a.get("source_url"),
                "page": a.get("page"),
                "matched_by": a.get("match"),
            }
            for a in actions
        ],
    }


def _removal_basis(status: dict[str, Any]) -> str:
    """Why this provider is flagged, stated as the observation it actually is.

    Removal from the RMD is not the same as a published enforcement action: a
    provider can also drop out by re-filing under a new FRN, merging, or
    ceasing to operate. The wording says what was observed and leaves the
    inference to the analyst, because a case file cannot carry a claim the
    data does not support.
    """
    return (
        f"present in the Robocall Mitigation Database on "
        f"{_day(status['last_seen'])}, absent from the export of "
        f"{_day(status['checked_at'])}; removal from the RMD follows an FCC "
        f"order but can also reflect a re-filing, merger, or exit"
    )


def _provider_record(row: dict[str, Any]) -> dict[str, Any]:
    """Shape a joined RMD/499 row into the provider_* fields."""
    address_parts = [
        row.get("hq_address"),
        row.get("hq_city"),
        row.get("hq_state"),
        row.get("hq_zip"),
    ]
    address = ", ".join(p for p in address_parts if p) or row.get("business_address")

    foreign_raw = (row.get("foreign_provider") or "").strip().upper()
    foreign: bool | None
    if foreign_raw == "YES":
        foreign = True
    elif foreign_raw == "NO":
        foreign = False
    else:
        # 'N/A' and blanks stay unknown rather than becoming "domestic".
        foreign = None

    roles = []
    if row.get("role_voice_service"):
        roles.append("originating")
    if row.get("role_intermediate"):
        roles.append("intermediate")
    if row.get("role_gateway"):
        roles.append("gateway")

    return {
        "provider_entity": row.get("legal_name") or row.get("business_name"),
        "provider_dba": row.get("f499_dba") or row.get("other_dba_names"),
        "provider_parent": row.get("holding_company"),
        "provider_address": address,
        "provider_foreign": foreign,
        "provider_foreign_country": row.get("country") if foreign else None,
        # The export carries no government-action field. Enforcement is
        # inferred from disappearance between exports instead, and filled in by
        # Warehouse._attach_enforcement once two have been observed.
        "provider_enforcement": None,
        "provider_enforcement_basis": None,
        "provider_call_role": "/".join(roles) or None,
        "provider_stir_shaken": row.get("implementation"),
        "provider_frn": row.get("frn"),
        "provider_rmd_id": row.get("filing_id"),
        "provider_filer_499_id": row.get("filer_499_id"),
        "provider_comm_type": row.get("principal_comm_type"),
        "provider_agent": row.get("dc_agent"),
    }


def _utcnow() -> datetime:
    """Naive UTC — see the TimeZone note in Warehouse.con."""
    return datetime.now(UTC).replace(tzinfo=None)


def _sql_literal(value: str) -> str:
    escaped = value.replace("'", "''")
    return f"'{escaped}'"


@contextmanager
def open_warehouse(
    path: Path | str | None = None, *, read_only: bool = False
) -> Iterator[Warehouse]:
    wh = Warehouse(path, read_only=read_only)
    try:
        yield wh
    finally:
        wh.close()
