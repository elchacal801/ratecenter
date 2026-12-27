"""Calibration: what the labelled cases support, and when they support nothing."""

import json
from datetime import UTC, datetime

import pytest
from typer.testing import CliRunner

from ratecenter.calibration import (
    CalibrationError,
    _rescore,
    auc,
    calibrate,
    load_labels,
    load_records,
)
from ratecenter.cli import app
from ratecenter.config import ScoringConfig
from ratecenter.models import PhoneEnrichment
from ratecenter.scoring import score_fraud


def record(i: int, **fields) -> dict:
    """One enriched record as `enrich` would serialise it, scored for real."""
    e164 = f"+1225224{i:04d}"
    rec = PhoneEnrichment(
        e164=e164, npa="225", nxx="224", block=e164[-4], fetched_at=datetime.now(UTC), **fields
    )
    return {"e164": e164, "fraud_score": score_fraud(rec).as_dict()}


def corpus(n: int = 20) -> tuple[list[dict], dict[str, bool]]:
    """Positives complain-heavy and foreign; negatives clean and domestic."""
    records, labels = [], {}
    for i in range(n):
        records.append(
            record(
                i,
                ftc_complaint_count=30,
                ftc_complaint_recent=30,
                ftc_first_complaint="2026-01-01",
                ftc_last_complaint="2026-01-20",
                provider_foreign=True,
            )
        )
        labels[f"225224{i:04d}"] = True
    for i in range(n, 2 * n):
        # One negative in five is foreign too: the signal is evidence, not proof.
        records.append(record(i, ftc_complaint_count=0, provider_foreign=i % 5 == 0))
        labels[f"225224{i:04d}"] = False
    return records, labels


class TestSignals:
    def test_a_signal_that_separates_the_classes_is_weighted_up(self):
        records, labels = corpus()
        report = calibrate(records, labels, model="fraud")
        by_name = {s.signal: s for s in report.signals}

        complaints = by_name["complaint_count"]
        assert (complaints.fired_pos, complaints.evaluated_pos) == (20, 20)
        assert (complaints.fired_neg, complaints.evaluated_neg) == (0, 20)
        assert complaints.suggested_weight > 0

        foreign = by_name["provider_foreign"]
        assert foreign.fired_neg == 4
        assert 0 < foreign.suggested_weight < complaints.suggested_weight

    def test_the_total_weight_is_preserved(self):
        records, labels = corpus()
        report = calibrate(records, labels, model="fraud")
        current = sum(ScoringConfig().fraud_weights.values())
        assert sum(report.suggested_weights.values()) == pytest.approx(current, abs=0.1)

    def test_an_unmeasured_signal_is_kept_and_says_why(self):
        records, labels = corpus()
        report = calibrate(records, labels, model="fraud")
        swap = next(s for s in report.signals if s.signal == "sim_swap_recent")
        assert swap.missing == 40
        assert swap.suggested_weight is None
        assert "kept" in swap.note
        assert report.suggested_weights["sim_swap_recent"] == swap.current_weight

    def test_too_few_cases_changes_nothing(self):
        records, labels = corpus(n=4)
        report = calibrate(records, labels, model="fraud")
        assert all(s.suggested_weight is None for s in report.signals)
        assert report.suggested_weights == ScoringConfig().fraud_weights
        assert any("smaller class" in w for w in report.warnings)

    def test_a_signal_that_fires_on_the_wrong_class_goes_to_zero(self):
        records, labels = corpus()
        flipped = {k: not v for k, v in labels.items()}
        report = calibrate(records, flipped, model="fraud")
        complaints = next(s for s in report.signals if s.signal == "complaint_count")
        assert complaints.suggested_weight == 0.0
        assert "no more often" in complaints.note


class TestModelLevel:
    def test_auc_is_reported_for_both_weightings(self):
        records, labels = corpus()
        report = calibrate(records, labels, model="fraud")
        assert report.auc_current == pytest.approx(1.0)
        assert report.auc_suggested >= 0.99

    def test_bands_are_tabulated_by_class(self):
        records, labels = corpus()
        bands = calibrate(records, labels, model="fraud").bands_current
        assert sum(bands["positive"].values()) == 20
        assert sum(bands["negative"].values()) == 20
        assert bands["negative"]["high"] == 0

    def test_auc_counts_ties_as_half(self):
        assert auc([True, False], [5.0, 5.0]) == 0.5
        assert auc([True, False], [9.0, 1.0]) == 1.0
        assert auc([True, True], [1.0, 2.0]) is None

    def test_one_class_only_is_refused(self):
        records, labels = corpus()
        with pytest.raises(CalibrationError, match="both kinds"):
            calibrate(records, {k: True for k in labels}, model="fraud")

    def test_an_unmeasured_record_is_counted_not_scored(self):
        records, labels = corpus()
        records[0]["fraud_score"] = {"score": None, "band": "unmeasured"}
        report = calibrate(records, labels, model="fraud")
        assert report.unmeasured_records == 1
        assert report.positives == 19

    def test_records_scored_under_other_weights_are_flagged(self):
        records, labels = corpus()
        cfg = ScoringConfig()
        cfg.fraud_weights = cfg.fraud_weights | {"complaint_count": 9.0}
        report = calibrate(records, labels, model="fraud", config=cfg)
        assert any("other than the current configuration" in w for w in report.warnings)


class TestInputs:
    def test_labels_accept_several_spellings_and_formats(self, tmp_path):
        path = tmp_path / "labels.csv"
        path.write_text(
            "number,label\n+12252240001,fraud\n(225) 224-0002,clean\n2252240003,1\n# note\n\n"
        )
        assert load_labels(path) == {
            "2252240001": True, "2252240002": False, "2252240003": True,
        }

    def test_an_unknown_label_is_refused_with_its_line(self, tmp_path):
        path = tmp_path / "labels.csv"
        path.write_text("+12252240001,maybe\n")
        with pytest.raises(CalibrationError, match="labels.csv:1.*maybe"):
            load_labels(path)

    def test_a_number_labelled_both_ways_is_refused(self, tmp_path):
        path = tmp_path / "labels.csv"
        path.write_text("+12252240001,1\n2252240001,0\n")
        with pytest.raises(CalibrationError, match="both ways"):
            load_labels(path)

    def test_csv_enrichment_output_is_refused_with_the_reason(self, tmp_path):
        path = tmp_path / "out.csv"
        path.write_text("e164,fraud_score\n+12252240001,40\n")
        with pytest.raises(CalibrationError, match="CSV output"):
            load_records(path)

    def test_json_and_jsonl_are_both_read(self, tmp_path):
        records, _ = corpus(n=2)
        as_json = tmp_path / "a.json"
        as_json.write_text(json.dumps(records))
        as_jsonl = tmp_path / "a.jsonl"
        as_jsonl.write_text("\n".join(json.dumps(r) for r in records))
        assert load_records(as_json) == load_records(as_jsonl) == records


class TestCommand:
    def test_it_prints_the_table_and_writes_both_files(self, tmp_path):
        records, labels = corpus()
        enriched = tmp_path / "e.jsonl"
        enriched.write_text("\n".join(json.dumps(r) for r in records))
        label_file = tmp_path / "l.csv"
        label_file.write_text("\n".join(f"{k},{int(v)}" for k, v in labels.items()))
        out, toml = tmp_path / "r.json", tmp_path / "w.toml"

        result = CliRunner().invoke(
            app, ["calibrate", str(enriched), str(label_file), "-o", str(out), "--toml", str(toml)]
        )

        assert result.exit_code == 0, result.output
        assert "20 positive, 20 negative" in result.output
        assert "upper bound" in result.output
        assert json.loads(out.read_text())["model"] == "fraud"
        import tomllib

        parsed = tomllib.loads(toml.read_text())
        assert set(parsed["scoring"]["fraud_weights"]) == set(ScoringConfig().fraud_weights)

    def test_a_bad_input_exits_with_the_reason(self, tmp_path):
        missing = tmp_path / "nope.jsonl"
        labels = tmp_path / "l.csv"
        labels.write_text("2252240001,1\n")
        result = CliRunner().invoke(app, ["calibrate", str(missing), str(labels)])
        assert result.exit_code == 1


def test_changing_the_weights_cannot_talk_down_heavy_complaints():
    """The floor rests on the complaints alone, so no weight moves it."""
    result = {
        "contributions": [{"signal": "complaint_count", "weight": 0.4}],
        "coverage": {"weight_evaluated": 10.0}, "missing_inputs": [], "floor": 65,
    }
    weights = {"complaint_count": 2.0, "provider_enforcement": 3.0}
    assert _rescore(result, weights, weights, common=(), bands=(35.0, 65.0)) >= 65
