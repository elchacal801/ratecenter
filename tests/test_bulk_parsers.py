"""Parser and normalization tests for the bulk datasets.

Fixtures are truncated slices of the real published files, so these tests
cover the quirks that actually exist rather than an idealized CSV.
"""

import pytest

from ratecenter.bulk import Payload, fcc_499, fcc_rmd, nanpa_blocks, nanpa_cocodes
from ratecenter.bulk.columns import (
    ColumnSpec,
    match_columns,
    normalize_company,
    normalize_frn,
    normalize_ocn,
    parse_bool,
)
from ratecenter.exceptions import BulkSchemaError
from tests.conftest import (
    BLOCKS_FIXTURE,
    COCODES_FIXTURE,
    RMD_FIXTURE,
    xlsx_bytes,
)


class TestColumnMatching:
    def test_exact_match_wins_over_substring(self):
        headers = ["NPA-NXX", "NPA"]
        specs = [ColumnSpec("npa", ("npa",), required=True)]
        match = match_columns(headers, specs, dataset="test")
        assert match.matched_headers["npa"] == "NPA"

    def test_matching_ignores_case_and_padding(self):
        headers = ["  OCN   ", "Company            "]
        specs = [ColumnSpec("ocn", ("ocn",), required=True), ColumnSpec("company", ("company",))]
        match = match_columns(headers, specs, dataset="test")
        assert match.index("ocn") == 0
        assert match.index("company") == 1

    def test_exclude_prevents_wrong_binding(self):
        headers = ["other_frns", "frn"]
        specs = [ColumnSpec("frn", ("frn",), required=True, exclude=("other",))]
        match = match_columns(headers, specs, dataset="test")
        assert match.matched_headers["frn"] == "frn"

    def test_missing_required_column_fails_loudly(self):
        specs = [ColumnSpec("ocn", ("ocn",), required=True)]
        with pytest.raises(BulkSchemaError) as exc:
            match_columns(["State", "NPA"], specs, dataset="nanpa_blocks")
        assert "ocn" in str(exc.value)

    def test_unmatched_columns_are_reported(self):
        specs = [ColumnSpec("state", ("state",), required=True)]
        match = match_columns(["State", "Surprise New Column"], specs, dataset="test")
        assert match.unmapped == ["Surprise New Column"]

    def test_ignored_headers_are_not_reported_as_drift(self):
        specs = [ColumnSpec("state", ("state",), required=True)]
        match = match_columns(["State", "Alabama"], specs, dataset="test", ignore={"alabama"})
        assert match.unmapped == []

    def test_renamed_column_still_matches_on_substring(self):
        specs = [ColumnSpec("assign_date", ("assigndate", "assign date"), required=True)]
        match = match_columns(["Code Assign Date (new)"], specs, dataset="test")
        assert match.index("assign_date") == 0


class TestNormalizers:
    @pytest.mark.parametrize(
        "raw,expected",
        [("9546", "9546"), (" 153f ", "153F"), ("54", "0054"), ("", None), (None, None)],
    )
    def test_normalize_ocn(self, raw, expected):
        assert normalize_ocn(raw) == expected

    @pytest.mark.parametrize(
        "raw,expected",
        [("0021441233", "0021441233"), ("21441233", "0021441233"), ("n/a", None), ("", None)],
    )
    def test_normalize_frn(self, raw, expected):
        assert normalize_frn(raw) == expected

    def test_normalize_company_bridges_nanpa_and_fcc_names(self):
        # NANPA suffixes a state and embeds the DBA; the FCC file does neither.
        assert normalize_company("BANDWIDTH.COM CLEC, LLC - LA") == normalize_company(
            "Bandwidth.com CLEC, LLC"
        )
        assert normalize_company("GCI COMMUNICATION CORP. DBA GENERAL COMMUNICATION") == (
            normalize_company("GCI Communication Corp.")
        )

    # Names as the publishers write them, from the December 2026 files.
    @pytest.mark.parametrize(
        ("carrier", "filer"),
        [
            ("LEVEL 3 OF TELECOM OF TEXAS, LLC - TX", "Level 3 Telecom of Texas, LLC"),
            ("MONMOUTH TELEPHONE AND TELEGRAPH, INC. - NJ", "Monmouth Telephone & Telegraph"),
            ("N.E. COLORADO CELLULAR, INC.", "NE Colorado Cellular Inc"),
            ("GRID 4 COMMUNICATIONS, INC. - MI", "GRID4 COMMUNICATIONS"),
            ("U.S. TELEPACIFIC CORP. DBA TPX COMMUNICATIONS",
             "U.S. TelePacific Corp. d/b/a TPx Communications"),
            ("MCLEODUSA TELECOMMUNICATION SERVICES, INC. - SD",
             "McLeodUSA Telecommunications Services, LLC"),
        ],
    )
    def test_the_same_name_written_two_ways_is_one_company(self, carrier, filer):
        assert normalize_company(carrier) == normalize_company(filer)

    @pytest.mark.parametrize(
        ("carrier", "somebody_else"),
        [
            # The first of each pair used to inherit the second's FCC record.
            ("COMMUNICATIONS CORP. OF INDIANA", "Indiana Telephone Company, Inc."),
            ("MOBI, INC.", "Mobi Telecom LLC"),
            ("CORE COMMUNICATIONS, INC. - PA", "Core Telecom Ltd"),
            ("SIERRA COMMUNICATIONS, INC. - NM", "Sierra Telephone Company, Inc."),
            ("IDT AMERICA, CORP. - NY", "IDT Corp."),
        ],
    )
    def test_names_that_differ_by_an_industry_word_are_two_companies(
        self, carrier, somebody_else
    ):
        assert normalize_company(carrier) != normalize_company(somebody_else)

    def test_the_sql_and_python_keys_agree(self, loaded_warehouse):
        for table, raw, key in (
            ("blocks", "company", "company_norm"),
            ("co_codes", "company", "company_norm"),
            ("rmd_filings", "business_name", "business_name_norm"),
        ):
            for row in loaded_warehouse.query(f"SELECT DISTINCT {raw} AS r, {key} AS k FROM {table}"):
                assert normalize_company(row["r"]) == row["k"], row

    @pytest.mark.parametrize(
        "raw,expected",
        [("Y", True), ("yes", True), ("N", False), ("no", False), ("N/A", None), ("", None)],
    )
    def test_parse_bool_keeps_na_unknown(self, raw, expected):
        assert parse_bool(raw) is expected


class TestNanpaBlocks:
    @pytest.fixture
    def loaded(self, warehouse):
        result = nanpa_blocks.load(
            warehouse, Payload(url="test://blocks", content=BLOCKS_FIXTURE.read_bytes())
        )
        return warehouse, result

    def test_loads_every_row(self, loaded):
        wh, result = loaded
        assert result.row_count == wh.table_count("blocks") > 200

    def test_splits_prefix_into_indexed_columns(self, loaded):
        wh, _ = loaded
        row = wh.query(
            "SELECT * FROM blocks WHERE npa='225' AND nxx='224' AND block='0'"
        )[0]
        assert (row["npa"], row["nxx"], row["block"]) == ("225", "224", "0")
        assert row["npa_nxx_x"] == "225-224-0"
        assert row["ocn"] == "153F"
        assert row["rate_center"] == "BATONROUGE"
        assert row["state"] == "LA"

    def test_decodes_status_codes(self, loaded):
        wh, _ = loaded
        seen = {r["status"]: r["status_desc"] for r in wh.query("SELECT DISTINCT status, status_desc FROM blocks")}
        assert seen["AS"] == "assigned"
        assert seen["RT"] == "retained"
        assert all(desc is not None for desc in seen.values())

    def test_folds_mixed_case_contamination_flag(self, loaded):
        wh, _ = loaded
        values = {
            r["contaminated"]
            for r in wh.query("SELECT DISTINCT contaminated FROM blocks WHERE contaminated IS NOT NULL")
        }
        assert values <= {"Y", "N"}

    def test_parses_dates(self, loaded):
        wh, _ = loaded
        row = wh.query(
            "SELECT date_assigned FROM blocks WHERE npa='225' AND nxx='224' AND block='0'"
        )[0]
        assert row["date_assigned"].year >= 2000

    def test_available_blocks_have_no_ocn_but_keep_code_holder(self, loaded):
        wh, _ = loaded
        rows = wh.query(
            "SELECT ocn, code_holder FROM blocks WHERE status IN ('AV','AP','AF') LIMIT 5"
        )
        assert rows, "fixture should contain available blocks"
        assert all(r["ocn"] is None for r in rows)

    def test_missing_required_column_raises(self, warehouse):
        content = BLOCKS_FIXTURE.read_bytes().replace(b"OCN,", b"CARRIER_CODE,", 1)
        with pytest.raises(BulkSchemaError):
            nanpa_blocks.load(warehouse, Payload(url="test://x", content=content))


class TestNanpaCoCodes:
    @pytest.fixture
    def loaded(self, warehouse):
        result = nanpa_cocodes.load(
            warehouse, Payload(url="test://cocodes", content=COCODES_FIXTURE.read_bytes())
        )
        return warehouse, result

    def test_header_has_one_more_field_than_data_rows(self, loaded):
        """The trailing 'File Updated MM/DD/YYYY' header carries no data."""
        wh, result = loaded
        assert result.row_count == wh.table_count("co_codes") > 100
        # If the stamp column had been treated as data, every column would shift.
        row = wh.query("SELECT * FROM co_codes WHERE npa='225' AND nxx='224'")[0]
        assert row["state"] == "LA"
        assert row["rate_center"] == "BATONROUGE"
        assert len(row["ocn"]) == 4
        assert row["use_code"] in ("AS", "UA")

    def test_code_holder_can_differ_from_block_assignee(self, loaded, warehouse):
        """Pooled codes: the NXX belongs to one carrier, the block to another."""
        wh, _ = loaded
        from ratecenter.bulk import Payload, nanpa_blocks
        from tests.conftest import BLOCKS_FIXTURE

        nanpa_blocks.load(wh, Payload(url="test://b", content=BLOCKS_FIXTURE.read_bytes()))
        code_holder = wh.query("SELECT ocn FROM co_codes WHERE npa='225' AND nxx='224'")[0]["ocn"]
        assignee = wh.query(
            "SELECT ocn FROM blocks WHERE npa='225' AND nxx='224' AND block='0'"
        )[0]["ocn"]
        assert code_holder != assignee, "fixture should cover a pooled code"

    def test_file_stamp_becomes_the_dataset_as_of_date(self, loaded):
        _, result = loaded
        assert result.source_as_of is not None
        assert result.source_as_of.year >= 2025

    def test_strips_quotes_padding_from_company(self, loaded):
        wh, _ = loaded
        rows = wh.query("SELECT company FROM co_codes WHERE company IS NOT NULL LIMIT 20")
        assert all(not r["company"].startswith('"') for r in rows)
        assert all(r["company"] == r["company"].strip() for r in rows)

    def test_splits_npa_nxx(self, loaded):
        wh, _ = loaded
        row = wh.query("SELECT npa, nxx, npa_nxx FROM co_codes WHERE npa_nxx='225-224'")[0]
        assert (row["npa"], row["nxx"]) == ("225", "224")

    def test_booleans_and_blank_assign_dates(self, loaded):
        wh, _ = loaded
        row = wh.query("SELECT * FROM co_codes WHERE in_service IS NOT NULL LIMIT 1")[0]
        assert isinstance(row["in_service"], bool)
        # NANPA only populates AssignDate from 2001 forward — blanks are normal.
        blank = wh.query("SELECT count(*) c FROM co_codes WHERE assign_date IS NULL")[0]["c"]
        assert blank > 0


class TestFccRmd:
    @pytest.fixture
    def loaded(self, warehouse):
        result = fcc_rmd.load(
            warehouse, Payload(url="test://rmd", content=RMD_FIXTURE.read_bytes())
        )
        return warehouse, result

    def test_loads_filings_with_padded_frn(self, loaded):
        wh, result = loaded
        assert result.row_count == wh.table_count("rmd_filings") > 100
        assert all(
            len(r["frn"]) == 10
            for r in wh.query("SELECT frn FROM rmd_filings WHERE frn IS NOT NULL")
        )

    def test_multiline_address_survives(self, loaded):
        wh, _ = loaded
        rows = wh.query(
            "SELECT business_address FROM rmd_filings WHERE business_address LIKE '%\n%' LIMIT 1"
        )
        assert rows, "RMD addresses contain embedded newlines"

    def test_foreign_provider_keeps_na_as_distinct_from_no(self, loaded):
        wh, _ = loaded
        values = {
            r["foreign_provider"]
            for r in wh.query("SELECT DISTINCT foreign_provider FROM rmd_filings")
        }
        assert "N/A" in values and "Yes" in values and "No" in values

    def test_call_chain_roles_are_booleans(self, loaded):
        wh, _ = loaded
        row = wh.query(
            "SELECT role_voice_service, role_gateway, role_intermediate FROM rmd_filings "
            "WHERE role_gateway IS NOT NULL LIMIT 1"
        )[0]
        assert isinstance(row["role_gateway"], bool)

    def test_other_frns_explode_into_join_table(self, loaded):
        wh, _ = loaded
        primary = wh.query("SELECT count(*) c FROM rmd_frn WHERE is_primary")[0]["c"]
        secondary = wh.query("SELECT count(*) c FROM rmd_frn WHERE NOT is_primary")[0]["c"]
        assert primary > 0 and secondary > 0
        assert all(
            len(r["frn"]) == 10 for r in wh.query("SELECT frn FROM rmd_frn")
        ), "only 10-digit tokens should survive the explode"

    def test_free_text_other_frns_does_not_produce_junk_rows(self, loaded):
        wh, _ = loaded
        junk = wh.query(
            "SELECT count(*) c FROM rmd_frn WHERE NOT regexp_matches(frn, '^[0-9]{10}$')"
        )[0]["c"]
        assert junk == 0

    def test_unmapped_column_is_recorded(self, loaded):
        _, result = loaded
        assert "contact_phone_extension" in result.unmapped


class TestFcc499:
    @pytest.fixture
    def loaded(self, warehouse):
        result = fcc_499.load(warehouse, Payload(url="test://499", content=xlsx_bytes()))
        return warehouse, result

    def test_loads_filers_keyed_on_coresid(self, loaded):
        wh, result = loaded
        assert result.row_count == wh.table_count("form499") > 50
        assert all(
            len(r["coresid"]) == 10
            for r in wh.query("SELECT coresid FROM form499 WHERE coresid IS NOT NULL")
        )

    def test_sheet_name_supplies_the_vintage(self, loaded):
        _, result = loaded
        assert result.source_as_of is not None
        assert result.source_as_of.year == 2026

    def test_jurisdiction_flags_collapse_to_a_list(self, loaded):
        wh, _ = loaded
        row = wh.query(
            "SELECT jurisdictions, jurisdiction_count FROM form499 "
            "WHERE jurisdiction_count > 0 LIMIT 1"
        )[0]
        assert row["jurisdiction_count"] == len(row["jurisdictions"].split(" | "))

    def test_keeps_holding_company_and_agent(self, loaded):
        wh, _ = loaded
        rows = wh.query(
            "SELECT legal_name, holding_company, dc_agent FROM form499 "
            "WHERE legal_name ILIKE 'ACS of %' ORDER BY legal_name"
        )
        assert len(rows) >= 2
        assert all(r["holding_company"] for r in rows)

    def test_unmapped_columns_are_preserved_in_extra(self, loaded):
        wh, _ = loaded
        row = wh.query("SELECT extra FROM form499 WHERE extra IS NOT NULL LIMIT 1")[0]
        assert row["extra"]

    def test_legacy_xls_binary_is_rejected_loudly(self, warehouse):
        from ratecenter.exceptions import BulkFetchError

        with pytest.raises(BulkFetchError):
            fcc_499.load(warehouse, Payload(url="test://x", content=b"\xd0\xcf\x11\xe0legacy"))


class TestLinkDiscovery:
    def test_finds_rmd_csv_link(self):
        html = """
        <html><body>
          <a href="/about">About the database</a>
          <a href="https://fccprod.servicenowservices.com/rmd_export.csv">Download the full database (CSV)</a>
        </body></html>
        """
        assert fcc_rmd.find_csv_link(html).endswith("rmd_export.csv")

    def test_relative_rmd_link_is_absolutized(self):
        html = '<a href="/files/rmd.csv">CSV export</a>'
        assert fcc_rmd.find_csv_link(html).startswith("https://www.fcc.gov/")

    def test_returns_none_when_page_has_no_download(self):
        assert fcc_rmd.find_csv_link("<html><a href='/help'>Help</a></html>") is None

    def test_finds_499_excel_dump_link(self):
        html = '<a href="/cgb/form499/RegistrationData.xlsx">Excel Dump of all 499 filings</a>'
        assert fcc_499.find_excel_link(html).endswith("RegistrationData.xlsx")
