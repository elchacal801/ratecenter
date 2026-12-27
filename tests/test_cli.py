"""The commands as somebody types them, without a network."""

import json

import pytest
import respx
from typer.testing import CliRunner

from ratecenter.analysis import run_block_investigation
from ratecenter.cli import _cell, _print_summary, app
from ratecenter.config import get_config
from ratecenter.exceptions import WarehouseUnavailable
from ratecenter.inputs import target

NUMBERS = "225-224-0001\n225-224-0777\n504-294-3100\n"


@pytest.fixture
def run(tmp_path, monkeypatch):
    # No routes, so a request of any kind is an error.
    monkeypatch.setenv("COLUMNS", "200")
    with respx.mock:
        yield lambda *args: CliRunner().invoke(app, [str(a) for a in args])


@pytest.fixture
def db(loaded_warehouse):
    loaded_warehouse.close()
    get_config().warehouse.db_path = loaded_warehouse.path
    return loaded_warehouse.path


@pytest.fixture
def numbers(tmp_path):
    path = tmp_path / "numbers.txt"
    path.write_text(NUMBERS)
    return path


def said(result) -> str:
    return " ".join(result.output.split())


class TestEnrich:
    def test_a_bare_run_says_and_sends_nothing(self, run, db, tmp_path):
        out = tmp_path / "o.jsonl"
        # Its prefix is not in the database.
        result = run("enrich", "-n", "212-867-5309", "-o", out)
        assert result.exit_code == 0, result.output
        assert "nothing is sent anywhere" in said(result)
        assert "Twilio" not in result.output
        assert json.loads(out.read_text())["disclosures"] == []

    def test_what_will_be_sent_is_listed_first(self, run, db, tmp_path):
        with respx.mock(assert_all_called=False) as mock:
            mock.get(url__startswith="https://localcallingguide.com").respond(404)
            result = CliRunner().invoke(app, [
                "enrich", "-n", "212-867-5309", "-s", "localcallingguide",
                "-o", str(tmp_path / "o.jsonl"),
            ])
        assert result.exit_code == 0, result.output
        assert "Sends the first six digits" in said(result)
        assert "localcallingguide" in result.output
        assert "Sends the full number" not in said(result)

    def test_a_second_run_does_not_double_the_file(self, run, db, numbers, tmp_path):
        out = tmp_path / "o.jsonl"
        for _ in range(2):
            assert run("enrich", "-i", numbers, "-o", out).exit_code == 0
        assert len(out.read_text().splitlines()) == 3

    @pytest.mark.parametrize("fmt", ["json", "csv"])
    def test_other_formats_keep_the_order_given(self, run, db, numbers, tmp_path, fmt):
        out = tmp_path / f"o.{fmt}"
        assert run("enrich", "-i", numbers, "-o", out, "-f", fmt).exit_code == 0
        text = out.read_text()
        assert text.index("+12252240001") < text.index("+12252240777") < text.index("+15042943100")

    @pytest.mark.parametrize("text, cell", [
        ('=HYPERLINK("http://x.invalid")', '\'=HYPERLINK("http://x.invalid")'),
        ("+12252240001 =1+1", "'+12252240001 =1+1"),
        ("@SUM(A1)", "'@SUM(A1)"),
        ("+12252240001", "+12252240001"), ("-91.18", "-91.18"), ("T-MOBILE", "T-MOBILE"),
        (-91.18, -91.18), (None, None),
    ])
    def test_no_cell_is_a_formula(self, text, cell):
        assert _cell(text) == cell

    def test_a_run_that_fails_leaves_the_last_results_alone(
        self, run, db, numbers, tmp_path, monkeypatch
    ):
        out = tmp_path / "o.jsonl"
        out.write_text("yesterday's work\n")

        async def damaged(*_, **__):
            raise WarehouseUnavailable("The database is damaged")

        monkeypatch.setattr("ratecenter.cli.enrich_batch", damaged)
        assert run("enrich", "-i", numbers, "-o", out).exit_code == 1
        assert out.read_text() == "yesterday's work\n"

    def test_nowhere_to_write_is_said_before_the_work(self, run, db, numbers, tmp_path):
        result = run("enrich", "-i", numbers, "-o", tmp_path / "no" / "such" / "o.jsonl")
        assert result.exit_code == 1
        assert "Cannot write to" in said(result)
        assert "Written" not in result.output

    @pytest.mark.parametrize("args, why", [
        (("-n", "12345"), "Not a US or Canadian phone number"),
        (("-n", "225-224-0001", "-f", "xml"), "Unknown format"),
        (("-n", "225-224-0001", "-s", "freecnam"), "Unknown sources"),
    ])
    def test_mistakes_exit_1(self, run, db, args, why):
        result = run("enrich", *args)
        assert result.exit_code == 1
        assert why in said(result)

    def test_a_heavily_reported_number_says_why_on_screen(
        self, run, loaded_warehouse, tmp_path
    ):
        loaded_warehouse.con.execute(
            "INSERT INTO fcc_complaints SELECT c.* REPLACE ('n' || i AS ticket_id, "
            "loaded_at::DATE AS issue_date) FROM (SELECT * FROM fcc_complaints WHERE "
            "caller_id_number IS NOT NULL ORDER BY ticket_id LIMIT 1) c, range(30) r(i)"
        )
        [row] = loaded_warehouse.query(
            "SELECT caller_id_number AS n FROM fcc_complaints WHERE ticket_id = 'n0'"
        )
        loaded_warehouse.close()
        get_config().warehouse.db_path = loaded_warehouse.path
        out = tmp_path / "o.jsonl"
        result = run("enrich", "-n", row["n"], "-o", out)
        record = json.loads(out.read_text())
        assert record["fcc_complaint_recent"] >= 30
        assert record["fraud_score"]["band"] == "high"
        assert "FCC complaints in a year" in said(result)


class TestSummaryTable:
    """Who a number was given to and who serves it now are different facts."""

    ROW = {
        "e164": "+12125550100", "block_carrier": "Old Carrier",
        "sources_consulted": ["phonenumbers"], "sources_failed": [],
    }

    @pytest.fixture(autouse=True)
    def wide(self, monkeypatch):
        monkeypatch.setattr("ratecenter.cli.console._width", 200)

    @pytest.mark.parametrize("found", [
        {"current_carrier": "New Carrier"}, {"current_spid_carrier": "New Carrier"},
    ])
    def test_a_paid_lookup_adds_the_current_carrier_beside_the_original(self, capsys, found):
        _print_summary([self.ROW | found, self.ROW])
        shown = capsys.readouterr().err
        for words in ("Assigned to", "Carrier now", "Old Carrier", "New Carrier", "not looked up"):
            assert words in shown
        assert "one US number in four" not in " ".join(shown.split())

    def test_without_one_the_table_says_what_it_does_not_know(self, capsys):
        _print_summary([self.ROW])
        shown = " ".join(capsys.readouterr().err.split())
        assert "Carrier now" not in shown
        assert "About one US number in four has moved" in shown

    def test_a_source_nobody_asked_gets_no_column(self, capsys):
        _print_summary([self.ROW])
        shown = capsys.readouterr().err
        assert "Spam" not in shown and "IPQS" not in shown


class TestWithoutADatabase:
    @pytest.mark.parametrize("command", ["enrich", "investigate", "graph"])
    def test_it_stops_and_says_what_to_do(self, run, numbers, tmp_path, command):
        result = run(command, "-i", numbers, "-o", tmp_path / "o")
        assert result.exit_code == 1
        assert "sync --prebuilt" in said(result)
        assert "Traceback" not in result.output
        assert not (tmp_path / "o").exists()

    def test_a_damaged_one_is_not_called_empty(self, run, numbers, tmp_path):
        get_config().warehouse.db_path = tmp_path / "bad.duckdb"
        (tmp_path / "bad.duckdb").write_bytes(b"junk" * 5000)
        for command in ("enrich", "investigate"):
            result = run(command, "-i", numbers, "-o", tmp_path / "o")
            assert result.exit_code == 1
            assert "damaged" in said(result)


class TestInvestigate:
    async def test_the_library_does_not_go_online_unasked_either(self, tmp_cache, tmp_path):
        with respx.mock, pytest.raises(WarehouseUnavailable):
            await run_block_investigation(
                [target("+12252240001")], tmp_cache, tmp_path / "r.json"
            )

    async def test_what_the_online_path_sent_is_in_the_report(self, tmp_cache, tmp_path):
        get_config().rate_limits.robokiller_interval = 0.0
        get_config().rate_limits.default_interval = 0.0
        with respx.mock(assert_all_called=False) as mock:
            mock.get(url__startswith="https://localcallingguide.com").respond(404)
            mock.get("https://www.telcodata.us/robots.txt").respond(200, text="")
            mock.get(url__startswith="https://www.telcodata.us/search").respond(200, text="")
            mock.get(url__startswith="https://lookup.robokiller.com").respond(200, text="")
            report = await run_block_investigation(
                [target("+12252240001")], tmp_cache, tmp_path / "r.json", allow_network=True
            )
        assert {(d["party"], d["identifier"]) for d in report["disclosures"]} == {
            ("localcallingguide", "225-224"), ("telcodata", "225-224"),
            ("robokiller", "225-224-0"),
        }

    def test_two_runs_are_the_same_and_match_enrich(self, run, db, numbers, tmp_path):
        reports = []
        for name in ("a", "b"):
            assert run("investigate", "-i", numbers, "-o", tmp_path / name).exit_code == 0
            report = json.loads((tmp_path / name).read_text())
            report.pop("investigation_ts")
            reports.append(json.dumps(report))
        assert reports[0] == reports[1]
        run("enrich", "-i", numbers, "-o", tmp_path / "e.jsonl")
        one_by_one = {
            r["e164"]: r["fraud_score"]["score"]
            for r in map(json.loads, (tmp_path / "e.jsonl").read_text().splitlines())
        }
        assert one_by_one == {
            r["e164"]: r["fraud_score"]["score"] for r in json.loads(reports[0])["providers"]
        }


def test_deep_scan_shows_the_plan_and_sends_nothing(run, numbers, tmp_path):
    result = run("deep-scan", "-i", numbers, "-o", tmp_path / "d.json")
    assert result.exit_code == 1
    assert "Nothing has been sent" in said(result)
    assert "--allow-network" in said(result)
    assert not (tmp_path / "d.json").exists()
