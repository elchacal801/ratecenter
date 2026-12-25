"""Finding enforcement documents without an index to read.

Never hits the network. The shapes here are the ones the live endpoint
actually returns, including the one that matters most: a document number that
was never released answers **200 with a short HTML stub**, not 404. Treating
that as a document would file an error page as an enforcement order.

The bias, same as the extractor's: a wrong provider in an enforcement table is
worse than a missing one, and a model's answer is evidence rather than a
verdict.
"""

import httpx
import pytest
import respx

from ratecenter.bulk import fcc_enforcement_discovery as disc
from ratecenter.exceptions import BulkFetchError
from ratecenter.llm import LLMClient

# The stub the endpoint returns for a number that does not exist.
MISSING = (
    b'<!DOCTYPE HTML><html> <head> <meta http-equiv="Content-Type" '
    b'content="text/html; charset=utf-8"> <title>Document not found</title>'
    b"</head><body>The document you requested is not available.</body></html>"
)

REMOVAL_ORDER = """
                    Federal Communications Commission            DA 26-101
                                 Before the
                    Federal Communications Commission
In the Matter of                    )
Robocall Mitigation Database Filers )   EB-TCD-26-00012345
                                    )
                                  ORDER
Released: March 4, 2026
     1.  By this Order, the Enforcement Bureau removes the providers listed in
Appendix A from the Robocall Mitigation Database for failure to comply with
section 64.6305 of the Commission's rules.
                                 APPENDIX A
RMD0012345              Example Voice LLC
RMD0012346              Second Provider Inc
RMD0012347              Third Telecom Corp
RMD0012348              Fourth Communications
RMD0012349              Fifth Voice Services LLC
RMD0012350              Sixth Networks Inc
"""

CEASE_AND_DESIST = """
        Federal Communications Commission            DA 26-102
Released: March 11, 2026
ROBOCALL ENFORCEMENT NOTICE TO ALL U.S.-BASED VOICE SERVICE PROVIDERS
FCC Enforcement Bureau Notifies All U.S.-Based Providers of Rules Permitting
Them to Block Robocalls Transmitting from Vexatious Telecom LLC
     The Enforcement Bureau issues this Public Notice to notify all U.S.-based
voice service providers about apparently unlawful robocalls transmitted by
Vexatious Telecom LLC (Vexatious). Pursuant to section 64.1200(k)(4) of the
Commission's rules, providers may block traffic from Vexatious.
"""

SATELLITE_NOTICE = """
                   PUBLIC NOTICE
     FEDERAL COMMUNICATIONS COMMISSION
     DA No. 26-103
     Report No. SAT-01999   Friday March 18, 2026
Satellite Licensing Division Information Actions Taken
     SAT-STA-20260101-00011 E S2983 Space Exploration Holdings, LLC
     Special Temporary Authority   Grant of Authority
"""


def mock_docs(router, documents: dict[str, str]):
    """Serve the given document IDs; every other ID answers the 200 stub."""
    for doc_id, text in documents.items():
        router.get(disc.text_url_for(doc_id)).mock(
            return_value=httpx.Response(200, text=text)
        )
    router.get(url__startswith="https://docs.fcc.gov/").mock(
        return_value=httpx.Response(200, content=MISSING)
    )


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    monkeypatch.setattr(disc, "REQUEST_DELAY", 0)
    monkeypatch.setattr(disc, "RETRY_DELAYS", (0, 0, 0))


class TestMissingDocumentDetection:
    """The endpoint says 200 whether or not the document exists."""

    def test_the_not_found_stub_is_recognised(self):
        assert disc.is_missing_document(MISSING) is True

    def test_a_real_document_is_not_mistaken_for_the_stub(self):
        assert disc.is_missing_document(REMOVAL_ORDER.encode()) is False

    def test_a_large_html_document_is_not_the_stub(self):
        # Length alone must not decide it, and neither must markup alone.
        big = b"<html>" + b"x" * 8000 + b"</html>"
        assert disc.is_missing_document(big) is False

    def test_a_short_text_document_is_not_the_stub(self):
        assert disc.is_missing_document(b"ORDER\nReleased: March 4, 2026\n") is False


class TestKeywordPass:
    """Free, offline, and over-inclusive on purpose."""

    def test_a_removal_order_matches(self):
        assert "robocall mitigation database" in disc.matched_keywords(REMOVAL_ORDER)

    def test_a_cease_and_desist_matches(self):
        assert disc.matched_keywords(CEASE_AND_DESIST)

    def test_a_satellite_notice_does_not(self):
        assert disc.matched_keywords(SATELLITE_NOTICE) == ()
        assert "satellite" in disc.off_topic_terms(SATELLITE_NOTICE)


class TestWalk:
    @respx.mock
    async def test_it_finds_released_documents_and_stops_at_the_end(self):
        mock_docs(respx.mock, {
            "DA-26-101": REMOVAL_ORDER,
            "DA-26-102": CEASE_AND_DESIST,
            "DA-26-103": SATELLITE_NOTICE,
        })
        async with httpx.AsyncClient() as client:
            found = await disc.walk(
                client, prefix="DA", year=2026, start=101, max_misses=3
            )
        assert [c.document_id for c in found] == ["DA-26-101", "DA-26-102", "DA-26-103"]
        assert [c.document_id for c in found if c.is_relevant] == [
            "DA-26-101", "DA-26-102",
        ]

    @respx.mock
    async def test_the_not_found_stub_never_becomes_a_document(self):
        mock_docs(respx.mock, {})
        async with httpx.AsyncClient() as client:
            found = await disc.walk(client, prefix="DA", year=2026, start=1, max_misses=3)
        assert found == []

    @respx.mock
    async def test_a_gap_does_not_end_the_walk(self):
        # 101 exists, 102-103 do not, 104 does. Numbers are not always
        # contiguous, so one gap must not be read as the end of the year.
        mock_docs(respx.mock, {"DA-26-101": REMOVAL_ORDER, "DA-26-104": CEASE_AND_DESIST})
        async with httpx.AsyncClient() as client:
            found = await disc.walk(client, prefix="DA", year=2026, start=101, max_misses=5)
        assert [c.document_id for c in found] == ["DA-26-101", "DA-26-104"]

    @respx.mock
    async def test_a_transport_failure_is_not_a_missing_document(self):
        # Otherwise an outage looks exactly like the end of the year, and the
        # walk records that it reached the end when it reached a firewall.
        respx.mock.get(url__startswith="https://docs.fcc.gov/").mock(
            side_effect=httpx.ConnectError("network down")
        )
        async with httpx.AsyncClient() as client:
            with pytest.raises(BulkFetchError, match="DA-26-101"):
                await disc.walk(client, prefix="DA", year=2026, start=101)

    @respx.mock
    async def test_a_gateway_error_that_passes_does_not_end_the_walk(self):
        # Read live: one 503 at DA 26-193 ended a walk of the whole year. The
        # document answered 200 when asked again.
        respx.mock.get(disc.text_url_for("DA-26-101")).mock(
            side_effect=[httpx.Response(503), httpx.Response(200, text=REMOVAL_ORDER)]
        )
        mock_docs(respx.mock, {"DA-26-102": CEASE_AND_DESIST})
        async with httpx.AsyncClient() as client:
            found = await disc.walk(client, prefix="DA", year=2026, start=101, max_misses=3)
        assert [c.document_id for c in found] == ["DA-26-101", "DA-26-102"]

    @respx.mock
    async def test_a_gateway_error_that_stays_raises(self):
        route = respx.mock.get(disc.text_url_for("DA-26-101")).mock(
            return_value=httpx.Response(503)
        )
        async with httpx.AsyncClient() as client:
            with pytest.raises(BulkFetchError, match="DA-26-101"):
                await disc.walk(client, prefix="DA", year=2026, start=101)
        assert route.call_count == len(disc.RETRY_DELAYS) + 1

    @respx.mock
    async def test_a_refusal_is_not_retried(self):
        route = respx.mock.get(disc.text_url_for("DA-26-101")).mock(
            return_value=httpx.Response(403)
        )
        async with httpx.AsyncClient() as client:
            with pytest.raises(BulkFetchError):
                await disc.walk(client, prefix="DA", year=2026, start=101)
        assert route.call_count == 1

    @respx.mock
    async def test_limit_caps_the_number_of_requests(self):
        mock_docs(respx.mock, {"DA-26-101": REMOVAL_ORDER, "DA-26-102": CEASE_AND_DESIST})
        async with httpx.AsyncClient() as client:
            found = await disc.walk(
                client, prefix="DA", year=2026, start=101, limit=1, max_misses=5
            )
        assert [c.document_id for c in found] == ["DA-26-101"]

    def test_an_unknown_prefix_is_refused(self):
        async def go():
            async with httpx.AsyncClient() as client:
                await disc.walk(client, prefix="XX", year=2026)

        import asyncio

        with pytest.raises(ValueError, match="unknown document prefix"):
            asyncio.run(go())


class TestClassification:
    """Opt-in, and its answers are checked against the document."""

    def _llm(self, payload: dict) -> LLMClient:
        return LLMClient(api_key="test-key")

    def _api(self, router, data: dict, *, stop_reason: str = "end_turn"):
        import json

        router.post("https://api.anthropic.com/v1/messages").mock(
            return_value=httpx.Response(
                200,
                json={
                    "content": [{"type": "text", "text": json.dumps(data)}],
                    "stop_reason": stop_reason,
                    "usage": {"input_tokens": 1200, "output_tokens": 80},
                },
            )
        )

    @respx.mock
    async def test_a_cease_and_desist_recipient_is_extracted(self):
        line = ("The Enforcement Bureau issues this Public Notice to notify all "
                "U.S.-based")
        self._api(respx.mock, {
            "is_robocall_enforcement": True,
            "action": "cease_and_desist",
            "has_provider_appendix": False,
            "recipients": [{"company": "Vexatious Telecom LLC", "source_line": line}],
            "confidence": 0.94,
            "reasoning": "Names one provider and cites 64.1200(k)(4).",
        })
        candidate = disc.Candidate(
            document_id="DA-26-102", url="u", text=CEASE_AND_DESIST,
            matched_keywords=("robocall",),
        )
        async with httpx.AsyncClient() as client:
            out = await disc.classify(candidate, self._llm({}), client)
        assert out.classification == "enforcement"
        assert out.action == "cease_and_desist"
        assert [r["company"] for r in out.recipients] == ["Vexatious Telecom LLC"]
        assert out.basis == "llm"

    @respx.mock
    async def test_a_name_whose_source_line_is_not_in_the_document_is_dropped(self):
        # The one failure mode that matters: a plausible company name the
        # document never mentions. Unsupported by the text, so it is discarded
        # and said out loud rather than recorded.
        self._api(respx.mock, {
            "is_robocall_enforcement": True,
            "action": "cease_and_desist",
            "has_provider_appendix": False,
            "recipients": [
                {"company": "Invented Telecom Inc", "source_line": "no such sentence"},
            ],
            "confidence": 0.9,
            "reasoning": "x",
        })
        candidate = disc.Candidate(
            document_id="DA-26-102", url="u", text=CEASE_AND_DESIST,
            matched_keywords=("robocall",),
        )
        async with httpx.AsyncClient() as client:
            out = await disc.classify(candidate, self._llm({}), client)
        assert out.recipients == []

    @respx.mock
    async def test_an_unrelated_document_is_marked_unrelated(self):
        self._api(respx.mock, {
            "is_robocall_enforcement": False,
            "action": "other",
            "has_provider_appendix": False,
            "recipients": [],
            "confidence": 0.97,
            "reasoning": "Satellite licensing actions.",
        })
        candidate = disc.Candidate(
            document_id="DA-26-103", url="u", text=SATELLITE_NOTICE,
        )
        async with httpx.AsyncClient() as client:
            out = await disc.classify(candidate, self._llm({}), client)
        assert out.classification == "unrelated"
        assert out.recipients == []

    @respx.mock
    async def test_an_appendix_document_leaves_extraction_to_the_extractor(self):
        # The deterministic path is proven on the real orders; a model must not
        # be the one reading a table it can only paraphrase.
        self._api(respx.mock, {
            "is_robocall_enforcement": True,
            "action": "removal",
            "has_provider_appendix": True,
            "recipients": [],
            "confidence": 0.99,
            "reasoning": "Appendix A lists filing IDs.",
        })
        candidate = disc.Candidate(
            document_id="DA-26-101", url="u", text=REMOVAL_ORDER,
            matched_keywords=("robocall",),
        )
        async with httpx.AsyncClient() as client:
            out = await disc.classify(candidate, self._llm({}), client)
        assert out.recipients == []
        assert out.action == "removal"


class TestIngestion:
    """What a confirmed document puts into the warehouse."""

    def test_an_appendix_goes_through_the_deterministic_extractor(self, warehouse):
        candidate = disc.Candidate(
            document_id="DA-26-101", url="u", text=REMOVAL_ORDER,
            matched_keywords=("robocall",), action="removal",
            classification="enforcement",
        )
        stored = disc.import_candidate(warehouse, candidate)
        rows = warehouse.query(
            "SELECT rmd_id, company FROM fcc_enforcement WHERE document_id = 'DA-26-101' "
            "ORDER BY rmd_id"
        )
        assert stored == 6
        assert rows[0]["rmd_id"] == "RMD0012345"
        assert rows[-1]["rmd_id"] == "RMD0012350"

    def test_a_prose_recipient_is_stored_with_the_sentence_that_named_it(self, warehouse):
        line = "voice service providers about apparently unlawful robocalls transmitted by"
        candidate = disc.Candidate(
            document_id="DA-26-102", url="u", text=CEASE_AND_DESIST,
            matched_keywords=("robocall",), action="cease_and_desist",
            classification="enforcement",
            recipients=[{"company": "Vexatious Telecom LLC", "source_line": line}],
        )
        stored = disc.import_candidate(warehouse, candidate)
        rows = warehouse.query(
            "SELECT company, rmd_id, frn, source_line FROM fcc_enforcement "
            "WHERE document_id = 'DA-26-102'"
        )
        assert stored == 1
        assert rows[0]["company"] == "Vexatious Telecom LLC"
        # Name-only, and the record says so rather than implying an exact key.
        assert rows[0]["rmd_id"] is None and rows[0]["frn"] is None
        assert line in rows[0]["source_line"]

    def test_a_document_naming_nobody_imports_nothing(self, warehouse):
        candidate = disc.Candidate(
            document_id="DA-26-104", url="u", text="ORDER\nNothing to see here.\n",
            classification="enforcement", action="other",
        )
        assert disc.import_candidate(warehouse, candidate) == 0

    def test_a_walk_records_where_it_got_to(self, warehouse):
        candidate = disc.Candidate(
            document_id="DA-26-101", url="u", text=REMOVAL_ORDER,
            matched_keywords=("robocall",), classification="enforcement",
            action="removal", confidence=0.98, basis="llm",
        )
        disc.record(warehouse, candidate, rows_imported=2, status="imported")
        assert warehouse.last_enforcement_document("DA", 2026) == 101
        row = warehouse.discovered_documents()[0]
        assert row["classification"] == "enforcement"
        assert row["basis"] == "llm"
        assert row["rows_imported"] == 2

    def test_the_next_walk_resumes_after_the_last_document(self, warehouse):
        for number in (101, 102):
            disc.record(
                warehouse,
                disc.Candidate(document_id=f"DA-26-{number}", url="u"),
                status="not_relevant",
            )
        assert warehouse.last_enforcement_document("DA", 2026) == 102
        # A different series and a different year are tracked separately.
        assert warehouse.last_enforcement_document("FCC", 2026) == 0
        assert warehouse.last_enforcement_document("DA", 2025) == 0


class TestCommand:
    def _run(self, args, tmp_path, env=None):
        from typer.testing import CliRunner

        from ratecenter.cli import app

        return CliRunner().invoke(
            app, ["discover-enforcement", "--db-path", str(tmp_path / "t.duckdb"), *args],
            env=env or {},
        )

    def test_llm_classification_without_a_key_is_refused_up_front(
        self, tmp_path, monkeypatch
    ):
        # Rather than walking hundreds of documents and failing at the first
        # classification.
        #
        # The config is pinned rather than left ambient: on a machine where the
        # operator has configured a key, reading their real config would make
        # this pass for the wrong reason and never test the refusal at all.
        from ratecenter.config import Config, set_config

        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        set_config(Config())
        try:
            result = self._run(["--classify", "llm"], tmp_path)
        finally:
            # Back to a clean default, not to None: None makes the next
            # get_config() reload whatever the machine has on disk, which is
            # how one test's isolation becomes another test's ambient state.
            set_config(Config())
        assert result.exit_code == 2
        assert "needs an API key" in result.output

    def test_an_unknown_classifier_is_refused(self, tmp_path):
        result = self._run(["--classify", "magic"], tmp_path)
        assert result.exit_code == 2

    @respx.mock
    def test_a_walk_that_stops_early_keeps_what_it_read_and_says_so(self, tmp_path):
        from ratecenter.warehouse import Warehouse

        respx.mock.get(disc.text_url_for("DA-26-102")).mock(return_value=httpx.Response(503))
        mock_docs(respx.mock, {"DA-26-101": REMOVAL_ORDER})
        result = self._run(["--year", "2026", "--from", "101"], tmp_path)
        assert result.exit_code == 1
        assert "stopped early" in result.output
        with Warehouse(tmp_path / "t.duckdb") as wh:
            assert wh.last_enforcement_document("DA", 2026) == 101

    @respx.mock
    def test_a_keyword_walk_records_what_it_found(self, tmp_path):
        mock_docs(respx.mock, {"DA-26-101": REMOVAL_ORDER, "DA-26-103": SATELLITE_NOTICE})
        result = self._run(
            ["--year", "2026", "--from", "101", "--limit", "3"], tmp_path
        )
        assert result.exit_code == 0, result.output
        assert "DA-26-101" in result.output
        assert "about robocalls" in result.output
