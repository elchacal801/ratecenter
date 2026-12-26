"""A list of the operator's own: read, matched, reported, and kept out of everything else."""

import json

import pytest
from typer.testing import CliRunner

from ratecenter import watchlist
from ratecenter.analysis import SIGNAL_WEIGHTS, run_block_investigation
from ratecenter.cli import app
from ratecenter.config import get_config
from ratecenter.watchlist import WatchlistError

CSV = """number,label,source,confidence,notes
(225) 224-0001,front company,Case 14,suspected,do not contact
+1 225 224 0777,reshipper,Case 9,confirmed,
"""


@pytest.fixture
def listed(tmp_path):
    path = tmp_path / "known.csv"
    path.write_text(CSV)
    return path


class TestReading:
    def test_columns_are_carried_and_numbers_normalized(self, listed):
        known = watchlist.load(listed)
        assert len(known) == 2
        [entry] = known.matches("+12252240001")
        assert entry.as_dict() == {
            "number": "+12252240001", "label": "front company", "source": "Case 14",
            "confidence": "suspected", "notes": "do not contact",
        }
        assert known.matches("+12252240002") == []

    def test_the_same_block_is_a_neighbour_and_the_number_itself_is_not(self, listed):
        known = watchlist.load(listed)
        assert [e.number for e in known.neighbours("+12252240001")] == ["+12252240777"]
        assert len(known.neighbours("+12252240500")) == 2
        assert known.neighbours("+12252241500") == []

    def test_a_plain_list_works(self, tmp_path):
        path = tmp_path / "plain.txt"
        path.write_text("# from the March report\n225-224-0001\n\n2252240777\n")
        assert len(watchlist.load(path)) == 2

    def test_the_byte_order_mark_excel_writes_is_not_part_of_the_heading(self, tmp_path):
        path = tmp_path / "excel.csv"
        path.write_bytes(b"\xef\xbb\xbf" + CSV.encode())
        assert len(watchlist.load(path)) == 2

    def test_one_number_can_be_listed_twice(self, tmp_path):
        path = tmp_path / "twice.csv"
        path.write_text("number,source\n2252240001,A\n2252240001,B\n")
        assert [e.source for e in watchlist.load(path).matches("+12252240001")] == ["A", "B"]

    def test_a_row_that_can_never_match_is_named_by_line_and_not_by_number(self, tmp_path, caplog):
        path = tmp_path / "mixed.csv"
        path.write_text("number,label\n2252240001,ok\n+84912345678,abroad\n")
        assert len(watchlist.load(path)) == 1
        assert "line 3" in caplog.text
        assert "912345678" not in caplog.text

    @pytest.mark.parametrize(("text", "why"), [
        ("", "is empty"),
        ("number\n+84912345678\n", "no \\+1 number"),
        ("who,what\n2252240001,x\n", "none is headed 'number'"),
    ])
    def test_a_file_that_would_match_nothing_is_an_error(self, tmp_path, text, why):
        path = tmp_path / "bad.csv"
        path.write_text(text)
        with pytest.raises(WatchlistError, match=why):
            watchlist.load(path)

    def test_a_missing_file_is_an_error(self, tmp_path):
        with pytest.raises(WatchlistError, match="Could not read"):
            watchlist.load(tmp_path / "nope.csv")


def run(*args) -> str:
    result = CliRunner().invoke(app, [str(a) for a in args])
    assert result.exit_code == 0, result.output
    return result.output


@pytest.fixture
def db(loaded_warehouse):
    loaded_warehouse.close()
    get_config().warehouse.db_path = loaded_warehouse.path
    return loaded_warehouse.path


class TestEnrich:
    def enrich(self, tmp_path, *extra) -> dict:
        out = tmp_path / f"out{len(extra)}.jsonl"
        run("enrich", "-n", "225-224-0001", "-o", out, "--cache-dir", tmp_path / "cache", *extra)
        return json.loads(out.read_text())

    def test_a_match_is_on_the_record_and_changes_no_score(self, db, tmp_path, listed):
        plain = self.enrich(tmp_path)
        marked = self.enrich(tmp_path, "--watchlist", listed)
        assert plain["watchlist_matches"] == []
        assert [m["source"] for m in marked["watchlist_matches"]] == ["Case 14"]
        assert [m["number"] for m in marked["watchlist_nearby"]] == ["+12252240777"]
        for field in ("fraud_score", "synthetic_identity_score"):
            assert marked[field] == plain[field]

    def test_the_configured_list_is_used_without_the_option(self, db, tmp_path, listed):
        get_config().watchlist = listed
        assert self.enrich(tmp_path)["watchlist_matches"]

    def test_a_list_that_cannot_be_used_stops_the_run(self, db, tmp_path):
        result = CliRunner().invoke(
            app, ["enrich", "-n", "225-224-0001", "--watchlist", str(tmp_path / "nope.csv")]
        )
        assert result.exit_code == 1

    def test_nothing_from_the_list_reaches_the_warehouse(self, db, tmp_path, listed):
        self.enrich(tmp_path, "--watchlist", listed)
        content = db.read_bytes()
        assert b"front company" not in content
        assert b"Case 14" not in content


class TestInvestigate:
    async def test_matches_are_findings(self, loaded_warehouse, tmp_cache, tmp_path, listed):
        targets = [
            {"e164": f"+1225224{x}", "npa": "225", "nxx": "224", "xxxx": x}
            for x in ("0001", "0002")
        ]
        report = await run_block_investigation(
            targets, tmp_cache, tmp_path / "r.json",
            warehouse=loaded_warehouse, watchlist=watchlist.load(listed),
        )
        exact = [s for s in report["signals"] if s["signal"] == "watchlist_match"]
        assert [(s["key"], s["numbers"]) for s in exact] == [
            ("front company (Case 14, suspected)", ["+12252240001"])
        ]
        nearby = {s["key"]: s["numbers"] for s in report["signals"]
                  if s["signal"] == "watchlist_block"}
        assert nearby["same thousand as +12252240001: front company (Case 14, suspected)"] == [
            "+12252240002"
        ]
        weights = [s["weight"] for s in report["signals"]]
        assert weights == sorted(weights, reverse=True)
        assert json.loads((tmp_path / "r.json").read_text())["watchlist"]["entries"] == 2

    async def test_a_report_without_a_list_says_nothing_about_one(
        self, loaded_warehouse, tmp_cache, tmp_path
    ):
        targets = [{"e164": "+12252240001", "npa": "225", "nxx": "224", "xxxx": "0001"}]
        report = await run_block_investigation(
            targets, tmp_cache, tmp_path / "r.json", warehouse=loaded_warehouse
        )
        assert "watchlist" not in report

    def test_a_shared_block_still_ranks_first(self):
        assert SIGNAL_WEIGHTS["shared_block"] > SIGNAL_WEIGHTS["watchlist_match"]
