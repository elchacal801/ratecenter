"""The warehouse as tools for an agent: what it can ask, and what it cannot do."""

import json
from datetime import date

import httpx
import pytest
import respx

pytest.importorskip("mcp")

from mcp import Client  # noqa: E402

from ratecenter.bulk import fcc_enforcement as fe  # noqa: E402
from ratecenter.mcp_server import Budget, build_server  # noqa: E402

BANDWIDTH = ["225-224-0001", "(225) 224-0777", "+12252240999"]


@pytest.fixture
def db(loaded_warehouse):
    """The path of a loaded warehouse nobody else has open."""
    filing = loaded_warehouse.resolve_provider(ocn="153F")["provider_rmd_id"]
    fe.store(loaded_warehouse, fe._accept(
        [fe._Candidate(filing, None, "Bandwidth.com CLEC, LLC", "x")],
        fe.Document("DA-25-737", "removal", date(2025, 8, 25)), 0, None, set(),
    ))
    loaded_warehouse.close()
    return loaded_warehouse.path


async def call(server, tool: str, **arguments) -> dict:
    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content[0].text
    return result.structured_content


async def refusal(server, tool: str, **arguments) -> str:
    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)
    assert result.is_error
    return result.content[0].text


async def tool_names(server) -> set[str]:
    async with Client(server) as client:
        return {t.name for t in (await client.list_tools()).tools}


class TestFreeTools:
    async def test_a_number_is_answered_with_nothing_sent(self, db):
        with respx.mock:  # any request at all fails
            answer = await call(build_server(db_path=db), "lookup_numbers", numbers=BANDWIDTH[:1])
        [row] = answer["results"]
        assert row["number"] == "+12252240001"
        assert row["ocn"] == "153F"
        assert row["fcc_enforcement"] is True
        assert "DA-25-737" in row["fcc_enforcement_basis"]
        assert row["abuse_score"]["because"]

    async def test_a_prefix_nobody_holds_is_said_and_not_asked_about(self, db):
        # `enrich` would ask a public service about the prefix. An agent told
        # that nothing leaves the machine has to be told the truth.
        with respx.mock:
            answer = await call(build_server(db_path=db), "lookup_numbers", numbers=["212-867-5309"])
        assert "no holder" in answer["results"][0]["not_found"]

    async def test_what_is_not_a_number_is_handed_back(self, db):
        answer = await call(
            build_server(db_path=db), "lookup_numbers", numbers=["banana", *BANDWIDTH[:1]]
        )
        assert answer["invalid_numbers"] == ["banana"]
        assert len(answer["results"]) == 1

    async def test_full_detail_carries_provenance(self, db):
        answer = await call(
            build_server(db_path=db), "lookup_numbers", numbers=BANDWIDTH[:1], detail="full"
        )
        assert answer["results"][0]["data_provenance"]["block_carrier"].startswith("warehouse:")

    async def test_a_list_shows_what_ties_it_together(self, db):
        with respx.mock:
            answer = await call(build_server(db_path=db), "investigate_numbers", numbers=BANDWIDTH)
        assert answer["findings"][0]["kind"] == "shared_block"
        assert answer["findings"][0]["number_count"] == 3
        assert answer["carriers_with_fcc_enforcement"][0]["number_count"] == 3

    async def test_a_carrier_by_name_and_by_ocn_is_the_same_carrier(self, db):
        server = build_server(db_path=db)
        by_ocn = await call(server, "lookup_carrier", ocn="153F")
        by_name = await call(server, "lookup_carrier", name=by_ocn["carrier"])
        assert by_ocn["rmd_id"] == by_name["rmd_id"]
        assert by_ocn["number_blocks_held"] > 0

    async def test_a_misspelled_carrier_gets_suggestions(self, db):
        answer = await call(build_server(db_path=db), "lookup_carrier", name="Bandwith.com CLEC")
        assert answer["found"] is False
        assert any("bandwidth" in n.lower() for n in answer["similar_names"])

    async def test_status_says_what_was_never_loaded(self, db):
        answer = await call(build_server(db_path=db), "database_status")
        assert answer["datasets"]["nanpa_blocks"]["rows"] > 200
        assert answer["datasets"]["lcg_prefixes"] == "not loaded"
        assert answer["ftc_complaints_cover"] == "not loaded"

    async def test_no_database_says_how_to_get_one(self, tmp_path):
        text = await refusal(
            build_server(db_path=tmp_path / "none.duckdb"), "database_status"
        )
        assert "sync --prebuilt" in text

    async def test_too_many_numbers_points_to_the_right_tool(self, db):
        text = await refusal(
            build_server(db_path=db), "lookup_numbers", numbers=["225-224-0001"] * 101
        )
        assert "investigate_numbers" in text


class TestWatchlist:
    async def test_the_agent_sees_what_matches_and_not_the_list(self, db, tmp_path):
        from ratecenter import watchlist

        path = tmp_path / "known.csv"
        path.write_text(
            "number,label,source\n2252240001,front company,Case 14\n"
            "2129981234,somebody else,Case 77\n"
        )
        server = build_server(db_path=db, watchlist=watchlist.load(path))
        answer = await call(server, "lookup_numbers", numbers=BANDWIDTH)
        by_number = {r["number"]: r for r in answer["results"]}
        assert by_number["+12252240001"]["watchlist"][0]["source"] == "Case 14"
        assert by_number["+12252240777"]["watchlist_same_block"][0]["number"] == "+12252240001"
        found = await call(server, "investigate_numbers", numbers=BANDWIDTH)
        status = await call(server, "database_status")
        assert "front company" in json.dumps(found)
        assert status["watchlist"] == "2 numbers"
        assert "Case 77" not in json.dumps([answer, found, status])

    async def test_none_supplied_is_said(self, db):
        status = await call(build_server(db_path=db), "database_status")
        assert status["watchlist"] == "none supplied"


class TestPaidIsTheOperatorsDecision:
    @pytest.fixture
    def keys(self, isolated_config):
        isolated_config.sources.telnyx.api_key = "TELNYXSECRET"
        isolated_config.sources.twilio.account_sid = "ACxxxx"
        isolated_config.sources.twilio.auth_token = "TWILIOSECRET"
        return isolated_config

    async def test_the_tool_is_absent_unless_the_server_was_started_with_it(self, db, keys):
        # Not refused: absent. An agent cannot ask for what it cannot see.
        assert "paid_lookup" not in await tool_names(build_server(db_path=db))
        assert "paid_lookup" in await tool_names(build_server(db_path=db, allow_paid=True))

    async def test_it_is_marked_as_reaching_outside(self, db, keys):
        async with Client(build_server(db_path=db, allow_paid=True)) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
        paid = tools["paid_lookup"].annotations
        assert paid.open_world_hint is True and paid.read_only_hint is False
        assert tools["lookup_numbers"].annotations.open_world_hint is False

    async def test_it_shows_the_price_first_and_sends_nothing(self, db, keys):
        with respx.mock:
            answer = await call(
                build_server(db_path=db, allow_paid=True), "paid_lookup",
                numbers=BANDWIDTH, sources=["telnyx"],
            )
        assert answer["dry_run"] is True
        assert answer["cost_up_to_usd"] == pytest.approx(3 * 0.0015)
        assert answer["sent_to"] == ["telnyx"]

    async def test_it_spends_what_it_said_and_records_who_was_told(self, db, keys):
        with respx.mock:
            respx.get(url__startswith="https://api.telnyx.com").mock(
                return_value=httpx.Response(200, json={"data": {"portability": {
                    "lrn": "2252240000", "ported_status": "Y", "spid": "9999",
                    "spid_carrier_name": "Now Carrier",
                }}})
            )
            answer = await call(
                build_server(db_path=db, allow_paid=True, max_spend=0.01), "paid_lookup",
                numbers=BANDWIDTH[:2], sources=["telnyx"], dry_run=False,
            )
        assert answer["billed_usd"] == pytest.approx(0.003)
        assert answer["budget_remaining_usd"] == pytest.approx(0.007)
        paid = answer["results"][0]["paid"]
        assert paid["carrier_now"] == "Now Carrier"
        assert paid["disclosed_to"] == ["telnyx"]
        assert "SECRET" not in json.dumps(answer)

    async def test_the_ceiling_stops_it_before_anything_is_sent(self, db, keys):
        with respx.mock:
            text = await refusal(
                build_server(db_path=db, allow_paid=True, max_spend=0.002), "paid_lookup",
                numbers=BANDWIDTH, sources=["telnyx"], dry_run=False,
            )
        assert "Nothing was sent" in text

    async def test_the_ceiling_is_for_the_server_and_not_for_the_call(self, db, keys):
        server = build_server(db_path=db, allow_paid=True, max_spend=0.0031)
        with respx.mock:
            respx.get(url__startswith="https://api.telnyx.com").mock(
                return_value=httpx.Response(500)
            )
            await call(server, "paid_lookup", numbers=BANDWIDTH[:2], sources=["telnyx"],
                       dry_run=False)
        # Both failed, and may have been billed anyway. The room is gone.
        with respx.mock:
            assert "Nothing was sent" in await refusal(
                server, "paid_lookup", numbers=BANDWIDTH[2:], sources=["telnyx"], dry_run=False
            )

    async def test_lookups_with_no_published_price_are_left_out(self, db, keys):
        # A ceiling over an unknown price is not a ceiling.
        assert keys.sources.twilio.unpriced()
        build_server(db_path=db, allow_paid=True)
        assert keys.sources.twilio.unpriced() == []
        assert "line_type_intelligence" in keys.sources.twilio.packages

    async def test_no_key_is_said_plainly(self, db):
        text = await refusal(
            build_server(db_path=db, allow_paid=True), "paid_lookup",
            numbers=BANDWIDTH[:1], sources=["telnyx"],
        )
        assert "TELNYX_API_KEY" in text

    def test_a_budget_is_never_handed_back(self):
        budget = Budget(1.0)
        budget.reserve(0.6)
        with pytest.raises(ValueError):
            budget.reserve(0.5)
        assert budget.remaining == pytest.approx(0.4)
