"""Measure the scoring weights against cases whose answer is known.

The weights the two scorers ship with are starting points. They were chosen
by reasoning about what each signal ought to mean, and nothing here can check
them: that takes numbers somebody has already established to be fraudulent or
not, and those belong to whoever runs the tool.

Given an enriched output file and a file of labels, this reports, per signal,
how often it fired on the positives and on the negatives, how often it could
not be evaluated at all, and the weight the evidence would support -- and it
says so when there are too few cases to support anything.

What it is not: a trained model. The suggestion is the log-likelihood ratio
of a signal firing, one signal at a time, which treats signals as
independent. They are not (a number with complaint velocity has a complaint
count), so correlated signals will each be credited with the same evidence.
And every figure is measured on the same cases the weights were derived
from, so the reported improvement is an upper bound. Hold cases back and
score them with the suggested weights before believing it.
"""

from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass, field
from pathlib import Path

from ratecenter.config import ScoringConfig, get_config
from ratecenter.scoring import FRAUD_COMMON, SYNTHETIC_COMMON, CommonFacts, cap_common

# model -> (field on the record, weights in ScoringConfig, band thresholds)
MODELS = {
    "fraud": ("fraud_score", "fraud_weights", ("fraud_band_medium", "fraud_band_high")),
    "synthetic": (
        "synthetic_identity_score",
        "synthetic_weights",
        ("synthetic_band_medium", "synthetic_band_high"),
    ),
}

_POSITIVE = {"1", "true", "yes", "y", "positive", "pos", "bad", "fraud", "synthetic", "confirmed"}
_NEGATIVE = {"0", "false", "no", "n", "negative", "neg", "good", "clean", "legit", "legitimate"}

# Evaluated cases needed in *each* class before a signal's rates mean
# anything. Below it the current weight is kept and the row says why.
DEFAULT_MIN_SUPPORT = 10


class CalibrationError(ValueError):
    """The inputs cannot support a calibration, and why."""


@dataclass
class SignalStats:
    signal: str
    current_weight: float
    fired_pos: int = 0
    fired_neg: int = 0
    evaluated_pos: int = 0
    evaluated_neg: int = 0
    missing: int = 0
    suggested_weight: float | None = None
    note: str = ""

    @property
    def rate_pos(self) -> float | None:
        return self.fired_pos / self.evaluated_pos if self.evaluated_pos else None

    @property
    def rate_neg(self) -> float | None:
        return self.fired_neg / self.evaluated_neg if self.evaluated_neg else None

    @property
    def log_likelihood_ratio(self) -> float | None:
        """log(P(fired | positive) / P(fired | negative)), smoothed.

        Half a case is added to each cell so a signal that never fired on one
        class gives a large finite number rather than infinity.
        """
        if not self.evaluated_pos or not self.evaluated_neg:
            return None
        p = (self.fired_pos + 0.5) / (self.evaluated_pos + 1.0)
        q = (self.fired_neg + 0.5) / (self.evaluated_neg + 1.0)
        return math.log(p / q)

    def as_dict(self) -> dict:
        llr = self.log_likelihood_ratio
        return {
            "signal": self.signal,
            "current_weight": self.current_weight,
            "suggested_weight": self.suggested_weight,
            "fired_positive": self.fired_pos,
            "evaluated_positive": self.evaluated_pos,
            "fired_negative": self.fired_neg,
            "evaluated_negative": self.evaluated_neg,
            "unmeasured": self.missing,
            "rate_positive": _round(self.rate_pos),
            "rate_negative": _round(self.rate_neg),
            "log_likelihood_ratio": _round(llr),
            "note": self.note,
        }


@dataclass
class CalibrationReport:
    model: str
    positives: int
    negatives: int
    unlabelled: int
    unmatched_labels: int
    unmeasured_records: int
    signals: list[SignalStats] = field(default_factory=list)
    auc_current: float | None = None
    auc_suggested: float | None = None
    bands_current: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def suggested_weights(self) -> dict[str, float]:
        return {
            s.signal: s.suggested_weight if s.suggested_weight is not None else s.current_weight
            for s in self.signals
        }

    def as_dict(self) -> dict:
        return {
            "model": self.model,
            "positives": self.positives,
            "negatives": self.negatives,
            "unlabelled_records": self.unlabelled,
            "labels_without_a_record": self.unmatched_labels,
            "unmeasured_records": self.unmeasured_records,
            "auc_current": _round(self.auc_current),
            "auc_suggested_in_sample": _round(self.auc_suggested),
            "bands_current": self.bands_current,
            "signals": [s.as_dict() for s in self.signals],
            "suggested_weights": self.suggested_weights,
            "warnings": self.warnings,
        }

    def as_toml(self) -> str:
        key = MODELS[self.model][1]
        lines = [f"[scoring.{key}]"]
        lines += [f"{name} = {weight}" for name, weight in self.suggested_weights.items()]
        return "\n".join(lines) + "\n"


def load_records(path: Path) -> list[dict]:
    """Enriched records from a `.json` array or a `.jsonl` file."""
    text = Path(path).read_text(encoding="utf-8").strip()
    if not text:
        raise CalibrationError(f"{path} is empty")
    try:
        if text.startswith("["):
            records = json.loads(text)
        else:
            records = [json.loads(line) for line in text.splitlines() if line.strip()]
    except json.JSONDecodeError as exc:
        raise CalibrationError(
            f"{path} is not JSON or JSONL enrichment output ({exc}). "
            "CSV output flattens the scores and cannot be calibrated from"
        ) from exc
    if not all(isinstance(r, dict) and r.get("e164") for r in records):
        raise CalibrationError(f"{path} holds records without an e164 field")
    return records


def load_labels(path: Path) -> dict[str, bool]:
    """`number,label` rows. Numbers are matched on their last ten digits."""
    labels: dict[str, bool] = {}
    with Path(path).open(newline="", encoding="utf-8-sig") as handle:
        for line_no, row in enumerate(csv.reader(handle), start=1):
            if not row or not any(cell.strip() for cell in row) or row[0].lstrip().startswith("#"):
                continue
            if len(row) < 2:
                raise CalibrationError(f"{path}:{line_no}: expected number,label")
            key = _ten(row[0])
            verdict = row[1].strip().lower()
            if key is None:
                if line_no == 1:
                    continue  # a header row
                raise CalibrationError(f"{path}:{line_no}: {row[0]!r} is not a phone number")
            if verdict in _POSITIVE:
                value = True
            elif verdict in _NEGATIVE:
                value = False
            else:
                raise CalibrationError(
                    f"{path}:{line_no}: label {row[1]!r} is neither positive "
                    f"({', '.join(sorted(_POSITIVE))}) nor negative "
                    f"({', '.join(sorted(_NEGATIVE))})"
                )
            if labels.get(key, value) != value:
                raise CalibrationError(f"{path}:{line_no}: {row[0]} is labelled both ways")
            labels[key] = value
    if not labels:
        raise CalibrationError(f"{path} holds no labels")
    return labels


def calibrate(
    records: list[dict],
    labels: dict[str, bool],
    *,
    model: str = "fraud",
    config: ScoringConfig | None = None,
    min_support: int = DEFAULT_MIN_SUPPORT,
) -> CalibrationReport:
    if model not in MODELS:
        raise CalibrationError(f"unknown model {model!r}; choose from {', '.join(MODELS)}")
    cfg = config or get_config().scoring
    score_field, weights_field, band_fields = MODELS[model]
    weights: dict[str, float] = dict(getattr(cfg, weights_field))
    low, high = (getattr(cfg, name) for name in band_fields)

    stats = {name: SignalStats(name, weight) for name, weight in weights.items()}
    cases: list[tuple[bool, dict]] = []
    seen: set[str] = set()
    unlabelled = unmeasured = 0
    warnings: list[str] = []
    stale_weights = False

    for record in records:
        key = _ten(record["e164"])
        if key is None or key not in labels:
            unlabelled += 1
            continue
        seen.add(key)
        result = record.get(score_field)
        if not isinstance(result, dict):
            raise CalibrationError(
                f"{record['e164']} carries no {score_field}; the file must be enrich output"
            )
        if result.get("score") is None:
            unmeasured += 1
            continue
        total = (result.get("coverage") or {}).get("weight_total")
        if total is not None and abs(total - round(sum(weights.values()), 3)) > 1e-6:
            stale_weights = True
        positive = labels[key]
        cases.append((positive, result))
        fired = {c["signal"] for c in result.get("contributions", [])}
        missing = {m.split(":", 1)[0] for m in result.get("missing_inputs", [])}
        for name, stat in stats.items():
            if name in missing:
                stat.missing += 1
                continue
            if positive:
                stat.evaluated_pos += 1
                stat.fired_pos += name in fired
            else:
                stat.evaluated_neg += 1
                stat.fired_neg += name in fired

    positives = sum(1 for positive, _ in cases if positive)
    negatives = len(cases) - positives
    if not positives or not negatives:
        raise CalibrationError(
            f"need measured cases of both kinds; found {positives} positive and "
            f"{negatives} negative ({unmeasured} labelled record(s) were unmeasured)"
        )
    if stale_weights:
        warnings.append(
            "some records were scored with weights other than the current configuration; "
            "re-run enrich before trusting the comparison"
        )
    if min(positives, negatives) < 30:
        warnings.append(
            f"only {min(positives, negatives)} case(s) in the smaller class; "
            "treat every figure here as indicative"
        )

    _suggest(stats, weights, min_support)

    report = CalibrationReport(
        model=model,
        positives=positives,
        negatives=negatives,
        unlabelled=unlabelled,
        unmatched_labels=len(set(labels) - seen),
        unmeasured_records=unmeasured,
        signals=sorted(stats.values(), key=lambda s: -(s.log_likelihood_ratio or -math.inf)),
        warnings=warnings,
    )
    truth = [positive for positive, _ in cases]
    current = [float(result["score"]) for _, result in cases]
    report.auc_current = auc(truth, current)
    report.auc_suggested = auc(
        truth,
        [
            _rescore(
                result, weights, report.suggested_weights,
                common=FRAUD_COMMON if model == "fraud" else SYNTHETIC_COMMON,
                bands=(low, high),
            )
            for _, result in cases
        ],
    )
    report.bands_current = _bands(truth, current, low, high)
    return report


def _suggest(stats: dict[str, SignalStats], weights: dict[str, float], min_support: int) -> None:
    """Fill in suggested weights, keeping the model's total weight unchanged.

    Holding the total fixed keeps a score comparable before and after: the
    suggestion moves weight between signals rather than inflating everything.
    """
    raw: dict[str, float] = {}
    for name, stat in stats.items():
        llr = stat.log_likelihood_ratio
        if min(stat.evaluated_pos, stat.evaluated_neg) < min_support or llr is None:
            stat.note = (
                f"kept: evaluated on {stat.evaluated_pos} positive / "
                f"{stat.evaluated_neg} negative, under {min_support} each"
            )
            continue
        if llr <= 0:
            stat.note = "fires no more often on positives than on negatives"
            raw[name] = 0.0
        else:
            raw[name] = llr

    kept = sum(weights[name] for name in stats if name not in raw)
    budget = sum(weights.values()) - kept
    total = sum(raw.values())
    for name, value in raw.items():
        stats[name].suggested_weight = round(budget * value / total, 2) if total > 0 else 0.0


def _rescore(
    result: dict,
    current: dict[str, float],
    suggested: dict[str, float],
    *,
    common: CommonFacts,
    bands: tuple[float, float],
) -> float:
    """A record's score under other weights, reusing each signal's scale."""
    missing = {m.split(":", 1)[0] for m in result.get("missing_inputs", [])}
    available = sum(w for name, w in suggested.items() if name not in missing)
    # What the complaints alone support does not depend on any weight.
    floor = float(result.get("floor") or 0.0)
    if available <= 0:
        return floor
    earned = 0.0
    for c in result.get("contributions", []):
        was = current.get(c["signal"], 0.0)
        if was > 0:
            earned += suggested.get(c["signal"], 0.0) * min(1.0, c["weight"] / was)
    fired = (c["signal"] for c in result.get("contributions", []))
    score = cap_common(min(100.0, 100.0 * earned / available), fired, common, bands)
    return max(score, floor)


def auc(truth: list[bool], scores: list[float]) -> float | None:
    """Probability a random positive outscores a random negative; ties count half."""
    pos = [s for t, s in zip(truth, scores, strict=True) if t]
    neg = [s for t, s in zip(truth, scores, strict=True) if not t]
    if not pos or not neg:
        return None
    wins = sum((p > n) + 0.5 * (p == n) for p in pos for n in neg)
    return wins / (len(pos) * len(neg))


def _bands(truth: list[bool], scores: list[float], low: float, high: float) -> dict:
    def band(score: float) -> str:
        return "high" if score >= high else "medium" if score >= low else "low"

    table = {
        "positive": {"low": 0, "medium": 0, "high": 0},
        "negative": {"low": 0, "medium": 0, "high": 0},
    }
    for positive, score in zip(truth, scores, strict=True):
        table["positive" if positive else "negative"][band(score)] += 1
    return table


def _ten(raw: str) -> str | None:
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if len(digits) == 10 else None


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 3)
