"""Reading FCC enforcement notices out of their PDF appendices.

The real documents cannot be committed and are not reachable from CI, so the
fixtures here are built with reportlab in the shapes the notices actually take:
a ruled table with an FRN column, a numbered list of names only, a multi-page
appendix with repeating page furniture, and a scanned page with no text layer.

The bias these tests encode: a wrong provider in an enforcement table is worse
than a missing one, and a silently short extraction is worse than a loud
failure. Boilerplate must be rejected, and a layout the parser does not
understand must raise rather than import three rows.
"""

import io
from datetime import date
from pathlib import Path

import pytest
from reportlab.lib.pagesizes import LETTER
from reportlab.pdfgen import canvas

from ratecenter.bulk import fcc_enforcement
from ratecenter.bulk.fcc_enforcement import (
    Document,
    load_file,
    parse_pdf,
    parse_text,
    read_manifest,
)
from ratecenter.exceptions import BulkSchemaError

DOC = Document(
    document_id="DA-99-0001",
    action="removal",
    action_date=None,
    title="Test Public Notice",
    expected_rows=None,
)


def _appendix_around(line: str) -> str:
    """One candidate line, in the shape a real appendix puts it in."""
    head = """APPENDIX A
Removed Providers
RMD0007721              Voltexeo
RMD0007827              Nettalk Voice Inc
"""
    tail = """
RMD0008017              MS TEL Corp.
RMD0008063              Guentha Teknical
RMD0008172              Zealous Services LLC
"""
    return head + line + tail


def make_pdf(pages: list[list[str]]) -> bytes:
    """A text PDF, one list of lines per page."""
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=LETTER)
    for lines in pages:
        y = 720
        for line in lines:
            pdf.drawString(72, y, line)
            y -= 14
        pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def image_only_pdf() -> bytes:
    """A page with marks but no text layer, like a scanned filing."""
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=LETTER)
    pdf.rect(72, 600, 400, 100, fill=1)
    pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def numbered_appendix(count: int, start: int = 1) -> list[str]:
    return [f"{i}. Provider Number {i} LLC" for i in range(start, start + count)]


def frn_table(count: int) -> list[str]:
    return [f"{i}. Carrier {i} Inc.    00259{i:05d}" for i in range(1, count + 1)]


def names(rows) -> set[str]:
    return {r["company"] for r in rows}


class TestNumberedList:
    """Appendix A of a removal notice is usually a numbered list of names."""

    def test_extracts_every_entry(self):
        rows = parse_pdf(make_pdf([numbered_appendix(20)]), DOC)
        assert len(rows) == 20
        assert "Provider Number 7 LLC" in names(rows)

    def test_the_list_number_is_not_part_of_the_name(self):
        rows = parse_pdf(make_pdf([numbered_appendix(20)]), DOC)
        assert not any(r["company"].startswith(("1.", "2.", "3.")) for r in rows)

    def test_parenthesised_numbering_also_works(self):
        lines = [f"{i}) Provider {i} LLC" for i in range(1, 12)]
        assert len(parse_pdf(make_pdf([lines]), DOC)) == 11


class TestFrnColumn:
    """Some notices carry the FRN, which is the only exact identifier."""

    def test_frn_is_captured_and_zero_padded(self):
        rows = parse_pdf(make_pdf([frn_table(12)]), DOC)
        assert all(r["frn"] and len(r["frn"]) == 10 for r in rows)

    def test_the_frn_is_stripped_out_of_the_company_name(self):
        rows = parse_pdf(make_pdf([frn_table(12)]), DOC)
        assert not any("0025900003" in r["company"] for r in rows)

    def test_a_trailing_period_is_part_of_the_name_not_a_separator(self):
        # "Inc." must survive: a case file should show the provider as the
        # document wrote it.
        assert "Carrier 3 Inc." in names(parse_pdf(make_pdf([frn_table(12)]), DOC))

    def test_a_nine_or_eleven_digit_number_is_not_an_frn(self):
        lines = [f"{i}. Provider {i} LLC   12345678901" for i in range(1, 9)]
        lines += [f"{i}. Other {i} LLC   123456789" for i in range(9, 15)]
        rows = parse_pdf(make_pdf([lines]), DOC)
        assert all(r["frn"] is None for r in rows)


class TestBoilerplateRejection:
    """Page furniture must never become a provider."""

    def test_headers_and_footers_are_dropped(self):
        page = [
            "Federal Communications Commission",
            "DA 24-1082",
            "APPENDIX A",
            "Provider Name",
            "FRN",
            *numbered_appendix(15),
            "Page 3 of 12",
            "---------",
        ]
        rows = parse_pdf(make_pdf([page]), DOC)
        assert len(rows) == 15
        lowered = {n.lower() for n in names(rows)}
        assert not lowered & {"appendix a", "provider name", "frn", "page 3 of 12"}

    def test_a_company_whose_name_contains_a_boilerplate_word_survives(self):
        # The deny-list matches whole lines, not substrings, so this is kept.
        page = numbered_appendix(12) + ["13. Appendix Telecom Holdings LLC"]
        assert "Appendix Telecom Holdings LLC" in names(parse_pdf(make_pdf([page]), DOC))

    def test_dot_leader_contents_lines_are_trimmed(self):
        page = [f"{i}. Provider {i} LLC ................ {i + 3}" for i in range(1, 14)]
        rows = parse_pdf(make_pdf([page]), DOC)
        assert "Provider 5 LLC" in names(rows)


class TestMultiPage:
    def test_pages_are_concatenated_and_page_numbers_recorded(self):
        pages = [
            ["APPENDIX A", *numbered_appendix(10, start=1), "Page 1 of 2"],
            ["APPENDIX A", *numbered_appendix(10, start=11), "Page 2 of 2"],
        ]
        rows = parse_pdf(make_pdf(pages), DOC)
        assert len(rows) == 20
        assert {r["page"] for r in rows} == {1, 2}

    def test_a_repeated_entry_is_recorded_once(self):
        pages = [numbered_appendix(12), numbered_appendix(12)]
        assert len(parse_pdf(make_pdf(pages), DOC)) == 12

    def test_every_row_traces_back_to_its_line(self):
        rows = parse_pdf(make_pdf([numbered_appendix(12)]), DOC)
        assert all(r["source_line"] for r in rows)


class TestFailsLoudly:
    """A silently short extraction would read as 'few providers sanctioned'."""

    def test_a_scanned_page_raises_rather_than_returning_nothing(self):
        with pytest.raises(BulkSchemaError, match="scanned image"):
            parse_pdf(image_only_pdf(), DOC)

    def test_prose_with_no_appendix_raises(self):
        prose = [
            "The Enforcement Bureau today announced action against several",
            "providers of voice services operating in the United States.",
        ]
        with pytest.raises(BulkSchemaError, match="extracted only"):
            parse_pdf(make_pdf([prose]), DOC)

    def test_extraction_far_below_the_stated_count_raises(self):
        counted = Document(
            document_id="DA-99-0002", action="removal", action_date=None,
            expected_rows=1203,
        )
        with pytest.raises(BulkSchemaError, match="below the"):
            parse_pdf(make_pdf([numbered_appendix(40)]), counted)

    def test_a_count_within_tolerance_is_accepted(self):
        counted = Document(
            document_id="DA-99-0003", action="removal", action_date=None,
            expected_rows=20,
        )
        assert len(parse_pdf(make_pdf([numbered_appendix(18)]), counted)) == 18

    def test_an_unreadable_file_raises(self):
        with pytest.raises(BulkSchemaError, match="unreadable PDF"):
            parse_pdf(b"this is not a PDF", DOC)


class TestManifest:
    def test_the_shipped_manifest_parses(self):
        documents = read_manifest()
        assert documents
        assert all(d.action in fcc_enforcement.ACTIONS for d in documents)

    def test_every_shipped_entry_has_a_notes_link(self):
        for doc in read_manifest():
            assert doc.notes and doc.notes.startswith("http")

    def test_urls_are_left_blank_because_they_are_derivable(self):
        # The .txt address follows from the document number, so recording it
        # per row would only create a second thing to keep correct.
        from ratecenter.bulk.fcc_enforcement import text_url_for

        for doc in read_manifest():
            assert doc.url is None
            assert text_url_for(doc.document_id).endswith("A1.txt")

    def test_the_real_order_is_in_the_manifest(self):
        by_id = {d.document_id: d for d in read_manifest()}
        assert by_id["DA-25-694"].action == "removal"
        assert str(by_id["DA-25-694"].action_date) == "2025-08-06"

    def test_a_stated_count_becomes_a_floor(self):
        stated = Document(
            document_id="DA-00-0000", action="removal", action_date=None,
            expected_rows=1203,
        )
        assert stated.min_rows > 100

    def test_the_second_real_order_is_in_the_manifest(self):
        by_id = {d.document_id: d for d in read_manifest()}
        assert by_id["DA-25-737"].action == "removal"
        assert str(by_id["DA-25-737"].action_date) == "2025-08-25"

    def test_documents_with_no_provider_list_are_not_shipped(self):
        # Two were satellite licensing notices, one a press release, one a
        # notice naming a single provider in prose. Each was fetched and read
        # before being dropped; the file records why.
        shipped = {d.document_id for d in read_manifest()}
        assert not shipped & {"DA-24-1082", "DA-23-1047", "DOC-414073", "DA-24-1081"}

    def test_an_unknown_action_falls_back_to_other(self, tmp_path):
        path = tmp_path / "m.csv"
        path.write_text(
            "document_id,action,action_date,title,url,expected_rows,notes\n"
            "X-1,not_a_real_action,,,,,\n"
        )
        assert read_manifest(path)[0].action == "other"


class TestWarehouse:
    def test_import_stores_rows_and_resolves_by_frn(self, warehouse, tmp_path):
        path = tmp_path / "DA-99-0001.pdf"
        path.write_bytes(make_pdf([frn_table(12)]))
        summary = load_file(warehouse, path, DOC)
        assert summary["rows"] == 12 and summary["identified"] == 12

        actions = warehouse.enforcement_actions(frn="0025900001")
        assert actions and actions[0]["match"] == "frn"

    def test_reimporting_a_document_does_not_double_count(self, warehouse, tmp_path):
        path = tmp_path / "DA-99-0001.pdf"
        path.write_bytes(make_pdf([frn_table(12)]))
        load_file(warehouse, path, DOC)
        load_file(warehouse, path, DOC)
        assert warehouse.table_count("fcc_enforcement") == 12

    def test_a_name_only_match_is_labelled_as_the_weaker_bridge(self, warehouse, tmp_path):
        path = tmp_path / "DA-99-0001.pdf"
        path.write_bytes(make_pdf([numbered_appendix(12)]))
        load_file(warehouse, path, DOC)

        from ratecenter.bulk.columns import normalize_company

        actions = warehouse.enforcement_actions(
            company_norm=normalize_company("Provider Number 4 LLC")
        )
        assert actions and actions[0]["match"] == "company_name"

    def test_documents_are_summarized(self, warehouse, tmp_path):
        path = tmp_path / "DA-99-0001.pdf"
        path.write_bytes(make_pdf([frn_table(12)]))
        load_file(warehouse, path, DOC)
        summary = warehouse.enforcement_documents()
        assert summary[0]["providers"] == 12 and summary[0]["with_frn"] == 12


class TestEnforcementSignal:
    """A published order is dated and attributable; a disappearance is not."""

    def _import(self, warehouse, tmp_path, frn="0025900001"):
        path = tmp_path / "DA-99-0001.pdf"
        path.write_bytes(make_pdf([frn_table(12)]))
        load_file(warehouse, path, Document(
            document_id="DA-99-0001", action="removal",
            action_date=__import__("datetime").date(2024, 9, 3),
            title="Test Public Notice", expected_rows=None,
        ))
        return frn

    def test_an_order_resolves_a_provider_absent_from_every_other_table(
        self, warehouse, tmp_path
    ):
        frn = self._import(warehouse, tmp_path)
        resolved = warehouse.resolve_provider(frn=frn)
        assert resolved is not None
        assert resolved["provider_enforcement"] is True
        assert resolved["provider_resolution"] == "fcc_enforcement"

    def test_the_basis_names_the_document_the_date_and_the_match(
        self, warehouse, tmp_path
    ):
        frn = self._import(warehouse, tmp_path)
        basis = warehouse.resolve_provider(frn=frn)["provider_enforcement_basis"]
        assert "DA-99-0001" in basis
        assert "2024-09-03" in basis
        assert "matched by FRN" in basis
        assert "page 1" in basis

    def test_a_text_document_cites_no_page(self, warehouse):
        # Page 0 means the text rendering, which has no page breaks.
        from ratecenter.bulk.columns import normalize_company
        from ratecenter.bulk.fcc_enforcement import store

        store(warehouse, TestRealOrder().rows())
        basis = warehouse.resolve_provider(
            company_norm=normalize_company("One Eye LLC")
        )["provider_enforcement_basis"]
        assert "page 0" not in basis
        assert "DA-25-694" in basis

    def test_actions_are_listed_for_the_case_file(self, warehouse, tmp_path):
        frn = self._import(warehouse, tmp_path)
        actions = warehouse.resolve_provider(frn=frn)["provider_enforcement_actions"]
        assert actions[0]["document_id"] == "DA-99-0001"
        assert actions[0]["matched_by"] == "frn"

    def test_an_order_outranks_an_inferred_disappearance(self, warehouse, tmp_path):
        # Disappearance needs two exports and cannot be dated to an order; a
        # published notice can, so it must win.
        frn = self._import(warehouse, tmp_path)
        resolved = warehouse.resolve_provider(frn=frn)
        assert "Robocall Mitigation Database" in resolved["provider_enforcement_basis"]
        assert "per FCC DA-99-0001" in resolved["provider_enforcement_basis"]

    def test_an_unnamed_provider_is_unaffected(self, warehouse, tmp_path):
        self._import(warehouse, tmp_path)
        assert warehouse.resolve_provider(frn="0009999999") is None

    def test_the_signal_scores(self, warehouse, tmp_path):
        from datetime import UTC, datetime

        from ratecenter.models import PhoneEnrichment
        from ratecenter.scoring import score_fraud

        frn = self._import(warehouse, tmp_path)
        resolved = warehouse.resolve_provider(frn=frn)
        record = PhoneEnrichment(
            e164="+12128675309", npa="212", nxx="867", block="5",
            fetched_at=datetime.now(UTC),
            **{k: v for k, v in resolved.items() if k != "provider_resolution"},
        )
        result = score_fraud(record)
        assert "provider_enforcement" in {c.signal for c in result.contributions}


class TestSyncRegistration:
    """`sync --source fcc_enforcement` has to name something.

    The module implements the dataset protocol -- resolve_url, fetch_payload,
    load, TABLE -- but was never registered, so the command the manifest and
    the setup notes both tell an operator to run answered "unknown source".
    """

    def test_it_is_a_named_sync_source(self):
        from ratecenter.bulk import DATASETS
        from ratecenter.sync import resolve_sources

        assert "fcc_enforcement" in DATASETS
        assert resolve_sources(["fcc_enforcement"]) == ["fcc_enforcement"]

    def test_a_bare_sync_does_not_read_orders(self):
        # Reading published orders is a deliberate act: a layout this does not
        # understand is a hard failure, and that does not belong in the
        # routine refresh of the bulk files.
        from ratecenter.bulk import DEFAULT_DATASETS

        assert "fcc_enforcement" not in DEFAULT_DATASETS

    def test_all_includes_it(self):
        from ratecenter.sync import resolve_sources

        assert "fcc_enforcement" in resolve_sources(["all"])


class TestProseAndCitations:
    """Lines from the body of an order are not providers.

    Every string here was extracted as a provider from a real document before
    the filter existed: two from DA 25-694 and seven from DA 25-737. They have
    no RMD ID and no FRN, so they could only ever have matched a provider by
    company name -- which is exactly how a footnote becomes an enforcement
    record against a real company.

    A candidate carrying an identifier is never subject to this: an RMD filing
    ID is an exact key, and second-guessing it on grammar would lose real rows.
    """

    PROSE = [
        "3.    Under the amended rule, voice service providers, gateway providers, and non-gateway",
        "9.    Additionally, we remind all providers of their RMD obligations.  Section 64.6305",
        "4.  The investigation began under EB-TCD-24-00036891 and was subsequently assigned File",
    ]
    CITATIONS = [
        "5.  See 47 CFR § 64.6305(g).",
        "6.  Id.",
        "7.  See id.",
        "8.  Sixth Caller ID Authentication Order, supra note 5, at 2604, para. 60.",
        "9.  See Show Cause Order, supra note 2, 13318, 13321, paras. 1, 8.",
    ]

    @pytest.mark.parametrize("line", PROSE + CITATIONS)
    def test_it_is_not_extracted_as_a_provider(self, line):
        rows = parse_text(_appendix_around(line), DOC)
        companies = [r["company"] for r in rows if r["company"]]
        assert not any(line.split(".", 1)[1].strip()[:20] in (c or "") for c in companies)

    @pytest.mark.parametrize("line", PROSE + CITATIONS)
    def test_the_rejection_is_logged_not_silent(self, line, caplog):
        with caplog.at_level("INFO"):
            parse_text(_appendix_around(line), DOC)
        assert "rejected" in caplog.text.lower()

    def test_a_real_provider_on_a_numbered_line_still_lands(self):
        rows = parse_text(_appendix_around("7.  Voltexeo Communications LLC"), DOC)
        assert "Voltexeo Communications LLC" in [r["company"] for r in rows]

    def test_a_name_with_an_identifier_is_never_second_guessed(self):
        # Grammar is not applied to a row that carries an exact key, however
        # sentence-shaped the rest of the line looks.
        rows = parse_text(
            _appendix_around("RMD0009999  The Voice of the People and Company"), DOC
        )
        by_id = {r["rmd_id"]: r["company"] for r in rows}
        assert by_id["RMD0009999"] == "The Voice of the People and Company"


class TestSecondRealOrder:
    """DA 25-737, the 25 August 2025 removal -- the largest real appendix.

    Committed truncated to the first 200 entries; the published document
    carries 1,190. It parsed without a code change, which is the evidence that
    the extractor generalises past the one document it was built on.
    """

    FIXTURE = (
        __import__("pathlib").Path(__file__).parent
        / "fixtures" / "enforcement" / "DA-25-737A1.txt"
    )
    DOC = Document(
        document_id="DA-25-737",
        action="removal",
        action_date=__import__("datetime").date(2025, 8, 25),
        title="Robocall Mitigation Database removals",
        expected_rows=None,
    )

    def rows(self):
        return parse_text(self.FIXTURE.read_text(encoding="utf-8"), self.DOC)

    def test_every_appendix_entry_is_extracted(self):
        rows = self.rows()
        assert len(rows) == 200
        assert all(r["rmd_id"] for r in rows)

    def test_no_footnote_or_paragraph_becomes_a_provider(self):
        companies = [(r["company"] or "") for r in self.rows()]
        assert not any(c.startswith(("See ", "Id.", "Under the amended")) for c in companies)
        assert not any("supra" in c or "CFR" in c for c in companies)

    def test_names_are_captured_alongside_the_id(self):
        by_id = {r["rmd_id"]: r["company"] for r in self.rows()}
        assert by_id["RMD0002887"] == "Call One, Inc."
        assert by_id["RMD0002948"] == "Strongcord Infrastructure Systems Management, LLC"


class TestNumericLeadingNames:
    """Companies whose names start with a number must survive an index column.

    The index and the first word of "301 Communications LLC" look identical on
    a line. Only the fact that an index counts upwards tells them apart, and
    getting this wrong either truncates every such name or -- worse -- merges
    all of them into one provider.
    """

    def test_an_index_is_stripped_but_the_name_keeps_its_number(self):
        lines = [f"{i} {300 + i} Communications LLC" for i in range(1, 20)]
        rows = parse_pdf(make_pdf([lines]), DOC)
        found = names(rows)
        assert "301 Communications LLC" in found
        assert "319 Communications LLC" in found

    def test_distinct_numeric_names_are_not_merged(self):
        lines = [f"{i} {300 + i} Communications LLC" for i in range(1, 20)]
        assert len(parse_pdf(make_pdf([lines]), DOC)) == 19

    def test_without_an_index_the_leading_number_is_part_of_the_name(self):
        # Numeric company names as they actually occur: not a run stepping by
        # one, which is the only thing an index does.
        real = ["360 Communications LLC", "8x8 Inc.", "911 Datamaster Inc.",
                "123Net LLC", "20/20 Communications", "1-800-RECONEX Inc.",
                "365 Data Centers", "24-7 Intouch Inc."]
        lines = [f"{n}  00259{i:05d}" for i, n in enumerate(real, start=1)]
        found = names(parse_pdf(make_pdf([lines]), DOC))
        assert "360 Communications LLC" in found
        assert "911 Datamaster Inc." in found
        assert len(found) == len(real)

    def test_prose_beginning_with_numbers_is_not_mined(self):
        prose = [
            "47 CFR 64.6305 requires each provider to certify compliance.",
            "12 months after the effective date the Bureau will review.",
            "3 providers responded to the Bureau's inquiry this quarter.",
        ]
        # Leading numbers that do not count upwards are not an index, so none
        # of these lines is a table row.
        with pytest.raises(BulkSchemaError, match="extracted only"):
            parse_pdf(make_pdf([prose]), DOC)


class TestRealOrder:
    """Pinned against DA 25-694, a real removal order, committed verbatim.

    Everything the synthetic fixtures did not predict is here: the identifier
    is an RMD filing ID rather than an FRN, the appendix ends with three bare
    IDs carrying no company name, and the prose paragraphs are numbered exactly
    like a provider list would be.
    """

    FIXTURE = (
        __import__("pathlib").Path(__file__).parent
        / "fixtures" / "enforcement" / "DA-25-694A1.txt"
    )
    DOC = Document(
        document_id="DA-25-694",
        action="removal",
        action_date=__import__("datetime").date(2025, 8, 6),
        title="Robocall Mitigation Database Filers",
        expected_rows=None,
    )

    def rows(self):
        return parse_text(self.FIXTURE.read_text(encoding="utf-8"), self.DOC)

    def test_every_appendix_entry_is_extracted(self):
        rows = self.rows()
        assert len(rows) == 137
        assert all(r["rmd_id"] for r in rows)

    def test_the_identifier_is_an_rmd_filing_id_not_an_frn(self):
        # This is the assumption the synthetic fixtures got wrong: these orders
        # carry no FRN at all.
        rows = self.rows()
        assert all(r["frn"] is None for r in rows)
        assert rows[0]["rmd_id"] == "RMD0007721"

    def test_names_are_captured_alongside_the_id(self):
        by_id = {r["rmd_id"]: r["company"] for r in self.rows()}
        assert by_id["RMD0007721"] == "Voltexeo"
        assert by_id["RMD0009215"] == "One Eye LLC"
        assert by_id["RMD0010490"] == "URTH ACCESS, LLC"

    def test_entries_with_no_company_name_are_kept(self):
        # The appendix ends with three bare IDs. Dropping them would understate
        # the order.
        unnamed = [r for r in self.rows() if not r["company"]]
        assert {r["rmd_id"] for r in unnamed} == {
            "RMD0013350", "RMD0013076", "RMD0008841",
        }

    def test_numbered_prose_paragraphs_are_not_mined_as_providers(self):
        # "1. By this Order, the Enforcement Bureau..." has the exact shape of
        # a numbered provider entry; only its grammar gives it away.
        companies = [r["company"] or "" for r in self.rows()]
        assert not any("Enforcement Bureau" in c for c in companies)
        assert not any(c.startswith("By this Order") for c in companies)

    def test_the_printed_footer_is_not_a_provider(self):
        companies = [r["company"] or "" for r in self.rows()]
        assert not any("docs.fcc.gov" in c for c in companies)
        assert not any("Federal Communications Commission" in c for c in companies)

    def test_a_name_keeping_its_capitals_survives_the_prose_filter(self):
        assert "The Net Calls, LLC" in {r["company"] for r in self.rows()}

    def test_the_order_resolves_a_provider_by_rmd_filing_id(self, warehouse):
        from ratecenter.bulk.fcc_enforcement import store

        store(warehouse, self.rows())
        actions = warehouse.enforcement_actions(rmd_id="RMD0009215")
        assert actions and actions[0]["match"] == "rmd_id"
        assert actions[0]["company"] == "One Eye LLC"

    def test_the_basis_cites_the_filing_id(self, warehouse):
        from ratecenter.bulk.fcc_enforcement import store

        store(warehouse, self.rows())
        resolved = warehouse.resolve_provider(company_norm=None, frn=None) or {}
        # Resolution by name is the available path when the provider is in no
        # current table, which is what a removed provider looks like.
        from ratecenter.bulk.columns import normalize_company

        resolved = warehouse.resolve_provider(
            company_norm=normalize_company("One Eye LLC")
        )
        assert resolved["provider_enforcement"] is True
        assert "DA-25-694" in resolved["provider_enforcement_basis"]


class TestTextIsPreferred:
    def test_the_txt_url_is_derived_from_the_document_number(self):
        from ratecenter.bulk.fcc_enforcement import text_url_for

        assert text_url_for("DA-25-694") == (
            "https://docs.fcc.gov/public/attachments/DA-25-694A1.txt"
        )
        assert text_url_for("doc-414073").endswith("DOC-414073A1.txt")

    def test_a_txt_file_is_read_as_text(self, warehouse, tmp_path):
        path = tmp_path / "DA-25-694.txt"
        path.write_text(TestRealOrder.FIXTURE.read_text(encoding="utf-8"))
        summary = load_file(warehouse, path, TestRealOrder.DOC)
        assert summary["format"] == "text"
        assert summary["rows"] == 137

    def test_an_extensionless_file_is_sniffed(self, warehouse, tmp_path):
        path = tmp_path / "DA-25-694"
        path.write_text(TestRealOrder.FIXTURE.read_text(encoding="utf-8"))
        assert load_file(warehouse, path, TestRealOrder.DOC)["format"] == "text"

    def test_a_pdf_is_still_read_as_a_pdf(self, warehouse, tmp_path):
        path = tmp_path / "DA-99-0001.pdf"
        path.write_bytes(make_pdf([frn_table(12)]))
        assert load_file(warehouse, path, DOC)["format"] == "pdf"

    def test_an_empty_text_file_is_rejected(self):
        with pytest.raises(BulkSchemaError, match="empty"):
            parse_text("   \n", DOC)


class TestCeaseAndDesistList:
    """The shipped transcription of the FCC's cease-and-desist index."""

    def test_it_loads(self, warehouse):
        from ratecenter.bulk.fcc_enforcement import load_cease_and_desist

        summary = load_cease_and_desist(warehouse)
        assert summary["rows"] == 36
        assert summary["notices"] == 15
        assert summary["skipped"] == 0

    def test_recipients_are_dated_and_attributed(self, warehouse):
        from ratecenter.bulk.columns import normalize_company
        from ratecenter.bulk.fcc_enforcement import load_cease_and_desist

        load_cease_and_desist(warehouse)
        actions = warehouse.enforcement_actions(
            company_norm=normalize_company("Avid Telecom")
        )
        assert actions
        assert actions[0]["action"] == "cease_and_desist"
        assert str(actions[0]["action_date"]) == "2023-06-07"
        assert "fcc.gov" in actions[0]["source_url"]

    def test_every_row_admits_it_matched_only_on_a_name(self, warehouse):
        # These letters carry no RMD filing ID and no FRN, and the record must
        # not imply otherwise.
        from ratecenter.bulk.fcc_enforcement import load_cease_and_desist

        load_cease_and_desist(warehouse)
        rows = warehouse.query("SELECT rmd_id, frn FROM fcc_enforcement")
        assert all(r["rmd_id"] is None and r["frn"] is None for r in rows)

    def test_reloading_replaces_rather_than_duplicates(self, warehouse):
        from ratecenter.bulk.fcc_enforcement import load_cease_and_desist

        load_cease_and_desist(warehouse)
        load_cease_and_desist(warehouse)
        assert warehouse.table_count("fcc_enforcement") == 36

    def test_unnamed_recipients_are_absent_not_guessed(self, warehouse):
        # Four 2024 notices name no recipient in the index link text. Inventing
        # one would put the wrong company in an enforcement table.
        from ratecenter.bulk.fcc_enforcement import load_cease_and_desist

        load_cease_and_desist(warehouse)
        dates = {
            str(r["action_date"])
            for r in warehouse.query("SELECT action_date FROM fcc_enforcement")
        }
        assert not dates & {"2024-05-20", "2024-04-17", "2024-04-04", "2024-02-06"}

    def test_a_malformed_row_is_logged_not_silently_dropped(self, warehouse, tmp_path, caplog):
        from ratecenter.bulk.fcc_enforcement import load_cease_and_desist

        path = tmp_path / "letters.csv"
        path.write_text(
            "document_id,action_date,company,campaign\n"
            "CND-1,2023-01-01,Good Telecom LLC,x\n"
            ",2023-01-01,No Document Id LLC,x\n"
            "CND-2,2023-01-01,,x\n"
        )
        with caplog.at_level("WARNING"):
            summary = load_cease_and_desist(warehouse, path)
        assert summary["rows"] == 1 and summary["skipped"] == 2
        assert "unusable cease-and-desist row" in caplog.text


class TestEscalationTrail:
    """Warned, then removed: the two sources corroborating each other.

    Six providers that received a cease-and-desist letter between 2021 and 2023
    appear in DA 25-694's 2025 removal appendix. That trail is only visible
    because both records are in the same table.
    """

    WARNED_THEN_REMOVED = {
        "Vultik": "RMD0008459",
        "One Eye LLC": "RMD0009215",
        "Urth Access": "RMD0010490",
        "Solid Double": "RMD0012266",
        "CallWin": "RMD0011165",
    }

    def _load_both(self, warehouse):
        from ratecenter.bulk.fcc_enforcement import load_cease_and_desist, store

        load_cease_and_desist(warehouse)
        store(warehouse, TestRealOrder().rows())

    def test_the_removal_order_names_them_all(self, warehouse):
        self._load_both(warehouse)
        removed = {
            r["rmd_id"]
            for r in warehouse.query(
                "SELECT rmd_id FROM fcc_enforcement WHERE action = 'removal'"
            )
        }
        assert set(self.WARNED_THEN_REMOVED.values()) <= removed

    def test_both_actions_come_back_for_one_provider(self, warehouse):
        from ratecenter.bulk.columns import normalize_company

        self._load_both(warehouse)
        actions = warehouse.enforcement_actions(
            rmd_id="RMD0009215", company_norm=normalize_company("One Eye LLC")
        )
        kinds = {a["action"] for a in actions}
        assert kinds == {"removal", "cease_and_desist"}

    def test_the_newest_action_drives_the_basis(self, warehouse):
        from ratecenter.bulk.columns import normalize_company

        self._load_both(warehouse)
        resolved = warehouse.resolve_provider(
            company_norm=normalize_company("One Eye LLC")
        )
        assert resolved["provider_enforcement"] is True
        # 2025 removal, not the 2023 letter.
        assert "DA-25-694" in resolved["provider_enforcement_basis"]
        assert "further action(s) on record" in resolved["provider_enforcement_basis"]

    def test_every_action_is_listed_for_the_case_file(self, warehouse):
        from ratecenter.bulk.columns import normalize_company

        self._load_both(warehouse)
        actions = warehouse.resolve_provider(
            company_norm=normalize_company("One Eye LLC")
        )["provider_enforcement_actions"]
        assert len(actions) == 2
        assert {a["document_id"] for a in actions} == {"DA-25-694", "CND-2023-02-15"}


class TestListedIsNotSanctioned:
    """The same appendix, under the same filing IDs, in two kinds of order.

    DA 26-282 directs 35 companies to correct their filings. DA 26-872 removes
    the 14 that did not. The first published warehouse recorded both alike.
    """

    ENFORCEMENT = Path(__file__).parent / "fixtures" / "enforcement"

    def _discovered(self, name: str) -> list[dict]:
        content = (self.ENFORCEMENT / f"{name}A1.txt").read_bytes()
        document = fcc_enforcement.Document(name, "other", None)
        return fcc_enforcement._rows_from_discovered(content, document, is_text=True)

    def test_an_order_to_correct_a_filing_imports_nobody(self):
        assert self._discovered("DA-26-282") == []

    @pytest.mark.parametrize(
        ("name", "count", "released", "one_of_them"),
        [
            ("DA-26-872", 14, date(2026, 9, 2), "Skycom Healthcare"),
            ("DA-26-1226", 8, date(2026, 11, 13), "Scissortail Communications, LLC"),
        ],
    )
    def test_a_removal_order_imports_everyone_with_a_name_and_a_date(
        self, name, count, released, one_of_them
    ):
        rows = self._discovered(name)
        assert len(rows) == count
        assert {r["action"] for r in rows} == {"removal"}
        assert {r["action_date"] for r in rows} == {released}
        assert all(r["rmd_id"] and r["company"] for r in rows)
        assert one_of_them in {r["company"] for r in rows}

    @pytest.mark.parametrize(("name", "count"), [("DA-26-872", 14), ("DA-26-1226", 8)])
    def test_the_manifest_reads_the_same_orders_whole(self, name, count):
        # Read end to end, so companies discussed in the body are met there
        # first, without a name. The appendix entry has to win.
        document = next(
            d for d in fcc_enforcement.read_manifest() if d.document_id == name
        )
        content = (self.ENFORCEMENT / f"{name}A1.txt").read_bytes()
        rows = fcc_enforcement.parse_document(content, document, is_text=True)
        assert len(rows) == count == document.expected_rows
        assert all(r["company"] for r in rows)

    def test_a_company_mentioned_outside_the_appendix_is_not_imported(self):
        text = (self.ENFORCEMENT / "DA-26-872A1.txt").read_text(encoding="utf-8")
        marker = "2. \u201cStopping illegal robocalls"
        assert text.count(marker) == 1
        text = text.replace(marker, "See Bystander Telecom, No. RMD0099999.\n" + marker)
        rows = fcc_enforcement._rows_from_discovered(
            text.encode(), fcc_enforcement.Document("DA-26-872", "other", None), is_text=True
        )
        assert len(rows) == 14
        assert "RMD0099999" not in {r["rmd_id"] for r in rows}

    def test_a_name_is_not_borrowed_where_ids_do_not_stand_alone(self):
        # DA 25-694 ends with three IDs the order gives no name for.
        document = next(
            d for d in fcc_enforcement.read_manifest() if d.document_id == "DA-25-694"
        )
        content = (self.ENFORCEMENT / "DA-25-694A1.txt").read_bytes()
        rows = fcc_enforcement.parse_document(content, document, is_text=True)
        assert sum(1 for r in rows if r["company"] is None) == 3

    def _walked(self, warehouse, document_id: str, classification: str) -> None:
        warehouse.record_enforcement_document({
            "document_id": document_id, "prefix": "DA", "year": 2026,
            "number": int(document_id.rsplit("-", 1)[1]), "url": "u",
            "matched_keywords": "robocall", "classification": classification,
            "action": None, "action_date": None, "confidence": None, "reasoning": None,
            "basis": "keywords", "recipients_found": 0, "rows_imported": 0,
            "status": "seen", "found_at": None,
        })
        document = fcc_enforcement.Document(document_id, "other", None)
        rows = fcc_enforcement._accept(
            [fcc_enforcement._Candidate("RMD0002196", None, "Panobit, LLC", "x")],
            document, 0, None, set(),
        )
        fcc_enforcement.store(warehouse, rows)

    def test_rows_an_earlier_version_imported_unread_are_dropped(self, warehouse):
        # A walked document is never fetched again, so nothing else would
        # correct these, and the published warehouse would carry them forward.
        self._walked(warehouse, "DA-26-282", "unclassified")
        # Confirmed by classification: somebody asked for this one.
        self._walked(warehouse, "DA-26-999", "enforcement")

        fcc_enforcement._forget_unread_imports(warehouse)

        left = warehouse.query("SELECT DISTINCT document_id FROM fcc_enforcement")
        assert [r["document_id"] for r in left] == ["DA-26-999"]


class TestListedAgain:
    """Removed is something that happened, not necessarily how things are.

    The FCC reinstated many of the providers it removed in August 2025. The
    order stays on the record and still counts; saying only "removed" about a
    provider that is registered today is what misleads.
    """

    def _order(self, warehouse, rmd_id: str | None, frn: str | None, action: str) -> None:
        document = fcc_enforcement.Document("DA-25-737", action, date(2025, 8, 25))
        fcc_enforcement.store(
            warehouse,
            fcc_enforcement._accept(
                [fcc_enforcement._Candidate(rmd_id, frn, "Somebody LLC", "x")],
                document, 0, None, set(),
            ),
        )

    def test_a_removed_provider_in_the_current_export_says_it_is_back(self, loaded_warehouse):
        filing = loaded_warehouse.query(
            "SELECT filing_id, frn FROM rmd_filings WHERE frn IS NOT NULL LIMIT 1"
        )[0]
        self._order(loaded_warehouse, filing["filing_id"], None, "removal")
        resolved = loaded_warehouse.resolve_provider(frn=filing["frn"])
        basis = resolved["provider_enforcement_basis"]
        assert resolved["provider_enforcement"] is True
        assert "removed from the Robocall Mitigation Database on 2025-08-25" in basis
        assert "listed there again as of 20" in basis
        assert resolved["provider_reinstated"] is True

    @pytest.mark.parametrize("second", ["removal", "cease_and_desist"])
    def test_anything_more_on_record_is_not_answered_by_reinstatement(
        self, loaded_warehouse, second
    ):
        filing = loaded_warehouse.query(
            "SELECT filing_id, frn FROM rmd_filings WHERE frn IS NOT NULL LIMIT 1"
        )[0]
        self._order(loaded_warehouse, filing["filing_id"], None, "removal")
        earlier = fcc_enforcement.Document("DA-23-1", second, date(2023, 1, 1))
        fcc_enforcement.store(
            loaded_warehouse,
            fcc_enforcement._accept(
                [fcc_enforcement._Candidate(filing["filing_id"], None, "Somebody LLC", "x")],
                earlier, 0, None, set(),
            ),
        )
        resolved = loaded_warehouse.resolve_provider(frn=filing["frn"])
        assert resolved["provider_reinstated"] is False

    def test_a_removed_provider_that_is_gone_does_not(self, loaded_warehouse):
        self._order(loaded_warehouse, "RMD0999999", "0009999999", "removal")
        basis = loaded_warehouse.resolve_provider(frn="0009999999")[
            "provider_enforcement_basis"
        ]
        assert "removed from" in basis
        assert "listed there again" not in basis

    def test_a_cease_and_desist_says_nothing_about_listing(self, loaded_warehouse):
        filing = loaded_warehouse.query(
            "SELECT filing_id, frn FROM rmd_filings WHERE frn IS NOT NULL LIMIT 1"
        )[0]
        self._order(loaded_warehouse, filing["filing_id"], None, "cease_and_desist")
        basis = loaded_warehouse.resolve_provider(frn=filing["frn"])[
            "provider_enforcement_basis"
        ]
        assert "cease-and-desist" in basis
        assert "listed there again" not in basis


class TestHowTheCarrierWasLinked:
    """"Matched by RMD filing ID" is exact about the order and the filing. The
    step from the carrier to that filing is made on a name."""

    def _setup(self, warehouse) -> dict:
        filing = warehouse.query(
            "SELECT filing_id, frn, business_name_norm FROM rmd_filings "
            "WHERE frn IS NOT NULL AND business_name_norm IS NOT NULL LIMIT 1"
        )[0]
        document = fcc_enforcement.Document("DA-25-737", "removal", date(2025, 8, 25))
        fcc_enforcement.store(
            warehouse,
            fcc_enforcement._accept(
                [fcc_enforcement._Candidate(filing["filing_id"], None, None, "x")],
                document, 0, None, set(),
            ),
        )
        return filing

    def test_a_link_by_name_is_stated(self, loaded_warehouse):
        filing = self._setup(loaded_warehouse)
        basis = loaded_warehouse.resolve_provider(
            company_norm=filing["business_name_norm"]
        )["provider_enforcement_basis"]
        assert "matched by RMD filing ID" in basis
        assert "the carrier was linked to that filing by company name" in basis

    def test_a_link_by_frn_needs_no_caveat(self, loaded_warehouse):
        filing = self._setup(loaded_warehouse)
        basis = loaded_warehouse.resolve_provider(frn=filing["frn"])[
            "provider_enforcement_basis"
        ]
        assert "by company name" not in basis

    def test_a_name_several_companies_share_says_how_many(self, loaded_warehouse):
        filing = self._setup(loaded_warehouse)
        loaded_warehouse.con.execute(
            "INSERT INTO rmd_filings (filing_id, frn, business_name, business_name_norm) "
            "VALUES ('RMD0999998', '0999999998', 'Same Name', ?)",
            [filing["business_name_norm"]],
        )
        resolved = loaded_warehouse.resolve_provider(
            company_norm=filing["business_name_norm"]
        )
        assert resolved["provider_same_name_filers"] == 2
        assert "which 2 registered companies share" in resolved["provider_enforcement_basis"]
