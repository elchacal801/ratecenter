"""Two independent scorers over one enrichment record.

Abuse and a made-up identity want opposite signals from the same data. Abuse
shows as complaints, enforcement exposure, foreign origination. A number set up
for an identity that is not real, as in the fake remote-worker schemes, shows as
*deliberate cleanliness*: recently provisioned non-fixed VoIP with no history,
no CNAM, and a rate center far from the claimed residence. A number can score high on both,
low on both, or high on one and low on the other, so the two never share a scale
and neither is the inverse of the other.

Every score comes back with its contributions and, just as importantly, its
`missing_inputs`. A low score because a signal was clean is a different finding
from a low score because the signal was never collected, and an analyst has to
be able to tell those apart before putting a number in a case file.

None of these weights are validated thresholds. They are starting points, they
live in config.toml, and they should be tuned against known-good cases before
anyone treats a band as a conclusion.
"""

from __future__ import annotations

import csv
import logging
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from ratecenter.config import ScoringConfig, get_config
from ratecenter.models import PhoneEnrichment
from ratecenter.sources import fcc_complaints
from ratecenter.sources.localcallingguide import TOLL_FREE

logger = logging.getLogger(__name__)

WHOLESALER_CSV = Path(__file__).parent / "data" / "voip_wholesalers.csv"

# States, territories and provinces, for the offline "claimed state vs
# rate-center state" check that works even when no coordinates are available.
_STATE_ABBR = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID",
    "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO",
    "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA",
    "PR", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
    "AS", "GU", "MP", "VI",
    "AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT",
}

_LATLON_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")
_ZIP_RE = re.compile(r"^\s*(\d{5})(?:-\d{4})?\s*$")


@dataclass
class Contribution:
    """One signal's effect on a score."""

    signal: str
    weight: float
    value: Any
    note: str

    def as_dict(self) -> dict:
        return {
            "signal": self.signal,
            "weight": round(self.weight, 4),
            "value": self.value,
            "note": self.note,
        }


# The band a record carries when nothing could be evaluated. Not a fourth
# severity: it says the model never ran, which is a different statement from
# "ran and found nothing". The identity score counts absence, so the two must
# never collapse -- and they used to, in the serialised record: verify-sample
# and the summary table both derived this correctly from coverage, while the
# JSONL and CSV said "low" to anything reading them.
UNMEASURED = "unmeasured"


@dataclass
class ScoreResult:
    score: int | None
    band: str
    contributions: list[Contribution] = field(default_factory=list)
    missing_inputs: list[str] = field(default_factory=list)
    # How much of the model could actually be evaluated. A score of 0 over zero
    # evaluated signals is not a clean number, it is an unmeasured one.
    coverage: dict = field(default_factory=dict)
    # The least this score could be, whatever else was found, and why. Set when
    # there is evidence about the number itself strong enough to stand alone.
    floor: int | None = None
    floor_reason: str | None = None

    @property
    def is_measured(self) -> bool:
        return bool(self.coverage.get("signals_evaluated"))

    def as_dict(self) -> dict:
        return {
            "score": self.score,
            "band": self.band,
            "contributions": [c.as_dict() for c in self.contributions],
            "missing_inputs": self.missing_inputs,
            "coverage": self.coverage,
            "floor": self.floor,
            "floor_reason": self.floor_reason,
        }


@dataclass
class ClaimedLocation:
    """A location the analyst says the subject lives in."""

    raw: str
    coords: tuple[float, float] | None = None
    state: str | None = None
    zip_code: str | None = None
    place: str | None = None
    resolved_by: str = "unresolved"

    @property
    def is_resolved(self) -> bool:
        return self.coords is not None or self.state is not None


class _Scorer:
    """Accumulates weighted contributions and normalizes to 0-100."""

    def __init__(self, weights: dict[str, float]):
        self.weights = weights
        self.contributions: list[Contribution] = []
        self.missing: list[str] = []
        self._earned = 0.0

    def add(self, signal: str, fired: bool, value: Any, note: str, *, scale: float = 1.0) -> None:
        weight = self.weights.get(signal, 0.0)
        if not fired or weight == 0.0:
            return
        earned = weight * scale
        self._earned += earned
        self.contributions.append(Contribution(signal, earned, value, note))

    def miss(self, signal: str, reason: str) -> None:
        """Record a signal that could not be evaluated at all."""
        self.missing.append(f"{signal}: {reason}")

    def result(
        self,
        bands: tuple[float, float],
        *,
        common: CommonFacts = (),
        floor: tuple[int, str] | None = None,
    ) -> ScoreResult:
        """Normalize to 0-100. See `cap_common` for what `common` does.

        `floor` is the opposite of that cap: a score the evidence about this
        number alone supports, and the reason. Normalizing divides by every
        signal that was checked, so without it a number with hundreds of
        complaints scored "medium" because its carrier had a clean record.
        """
        evaluated = [
            signal
            for signal in self.weights
            if not any(m.startswith(f"{signal}:") for m in self.missing)
        ]
        available = sum(self.weights[signal] for signal in evaluated)
        coverage = {
            "signals_evaluated": len(evaluated),
            "signals_total": len(self.weights),
            "weight_evaluated": round(available, 3),
            "weight_total": round(sum(self.weights.values()), 3),
        }
        if available <= 0:
            # Nothing was evaluated. There is no score to report, and reporting
            # zero would put an unexamined number in the same band as one that
            # was examined and came back clean.
            return ScoreResult(
                score=None,
                band=UNMEASURED,
                contributions=[],
                missing_inputs=self.missing,
                coverage=coverage,
            )
        # Normalize against the signals that could actually be evaluated, so a
        # sparsely-enriched number is not automatically low-risk.
        score = min(100, round(100 * self._earned / available))
        low, high = bands
        score = cap_common(score, (c.signal for c in self.contributions), common, bands)
        if floor:
            score = max(score, floor[0])
        band = "high" if score >= high else "medium" if score >= low else "low"
        self.contributions.sort(key=lambda c: -c.weight)
        return ScoreResult(
            score=int(score),
            band=band,
            contributions=self.contributions,
            missing_inputs=self.missing,
            coverage=coverage,
            floor=floor[0] if floor else None,
            floor_reason=floor[1] if floor else None,
        )


# Facts true of too many ordinary numbers to mean something by themselves. Each
# set is one fact, however many signals express it.
CommonFacts = tuple[frozenset[str], ...]

# A quarter of all US numbers are held by a wholesaler. And a number that callers
# display and never ask to be called back on is, more often than not, somebody
# else's being imitated: alone, that signal accuses the person it happened to.
FRAUD_COMMON: CommonFacts = (frozenset({"voip_wholesaler", "spoofing_indicator"}),)

# People move and keep their number, rent one from an app, or get one from a
# block their carrier opened last month. None of that is a tell alone. Distance
# and state are the same fact twice: with coordinates to measure from, that fact
# put four in five of the people who had moved in the medium band.
SYNTHETIC_COMMON: CommonFacts = (
    frozenset({"geographic_inconsistency", "state_mismatch"}),
    frozenset({"voip_wholesaler"}),
    frozenset({"recent_assignment"}),
    frozenset({"no_cnam", "no_business_listing", "no_complaint_history"}),
)


def cap_common(
    score: float, fired: Iterable[str], common: CommonFacts, bands: tuple[float, float]
) -> float:
    """Hold back a score that rests on common facts and nothing else.

    One stays below medium and two stay below high. Normalizing makes this
    necessary: with few signals to divide by, one that fires alone could
    otherwise score 100. Anything rarer among them lifts the limit.
    """
    fired = set(fired)
    if not fired or not fired <= frozenset().union(*common):
        return score
    facts = sum(1 for fact in common if fired & fact)
    if facts > len(bands):
        return score
    return min(score, max(0, math.ceil(bands[facts - 1]) - 1))


@lru_cache(maxsize=1)
def load_wholesalers(path: Path | None = None) -> dict[str, dict[str, str]]:
    """Load the versioned OCN → VoIP wholesaler lookup."""
    csv_path = path or WHOLESALER_CSV
    if not csv_path.exists():
        logger.warning("VoIP wholesaler lookup missing at %s", csv_path)
        return {}
    with csv_path.open(newline="", encoding="utf-8") as handle:
        return {
            row["ocn"].strip().upper(): row
            for row in csv.DictReader(handle)
            if row.get("ocn", "").strip()
        }


def parse_claimed_location(raw: str, gazetteer: Path | None = None) -> ClaimedLocation:
    """Accept 'lat,lon', a ZIP, or a place name like 'Denver, CO'.

    Coordinates are used directly. A place name or ZIP needs a gazetteer to
    become coordinates; without one, the state is still parsed so the
    state-level mismatch check keeps working offline.
    """
    location = ClaimedLocation(raw=raw)

    match = _LATLON_RE.match(raw)
    if match:
        location.coords = (float(match.group(1)), float(match.group(2)))
        location.resolved_by = "lat/lon"
        return location

    zip_match = _ZIP_RE.match(raw)
    if zip_match:
        location.zip_code = zip_match.group(1)
    else:
        location.place = raw.strip()
        tail = raw.strip().rsplit(",", 1)[-1].strip().upper()
        if tail in _STATE_ABBR:
            location.state = tail
            location.resolved_by = "state"

    coords = _lookup_gazetteer(location, gazetteer)
    if coords:
        location.coords, location.state = coords[0], coords[1] or location.state
        location.resolved_by = "gazetteer"
    return location


def _lookup_gazetteer(
    location: ClaimedLocation, gazetteer: Path | None
) -> tuple[tuple[float, float], str | None] | None:
    """Resolve a ZIP or place name against an optional local gazetteer.

    The file is analyst-supplied — the US Census national places gazetteer or
    any CSV/TSV carrying name/state/latitude/longitude columns works. No
    network geocoding: this tool does not send subject-adjacent identifiers to
    a third party just to draw a distance.
    """
    if gazetteer is None:
        return None
    path = Path(gazetteer).expanduser()
    if not path.exists():
        logger.warning("Gazetteer not found at %s", path)
        return None

    needle = (location.zip_code or location.place or "").strip().lower()
    if not needle:
        return None
    needle_name = needle.rsplit(",", 1)[0].strip()

    try:
        with path.open(newline="", encoding="utf-8", errors="replace") as handle:
            sample = handle.read(4096)
            handle.seek(0)
            delimiter = "\t" if "\t" in sample.splitlines()[0] else ","
            for row in csv.DictReader(handle, delimiter=delimiter):
                lowered = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
                name = lowered.get("name") or lowered.get("place") or lowered.get("city") or ""
                zip_code = lowered.get("zip") or lowered.get("zipcode") or lowered.get("zcta") or ""
                lat = lowered.get("intptlat") or lowered.get("latitude") or lowered.get("lat")
                lon = lowered.get("intptlong") or lowered.get("longitude") or lowered.get("lon")
                state = lowered.get("usps") or lowered.get("state") or lowered.get("stateiso")
                matched = (
                    (location.zip_code and zip_code == location.zip_code)
                    or (needle_name and name.lower() == needle_name)
                )
                if matched and lat and lon:
                    try:
                        return (float(lat), float(lon)), (state or "").upper() or None
                    except ValueError:
                        continue
    except Exception:
        logger.exception("Could not read gazetteer at %s", path)
    return None


def haversine_miles(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance between two lat/lon pairs, in miles."""
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * 3958.7613 * math.asin(math.sqrt(h))


def _months_since(value: date | datetime | str | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, str):
        for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
            try:
                value = datetime.strptime(value, fmt).date()
                break
            except ValueError:
                continue
        else:
            return None
    if isinstance(value, datetime):
        value = value.date()
    return (date.today() - value).days / 30.44


def _thin_complaint_window(record: PhoneEnrichment, cfg) -> str | None:
    """Why a zero complaint count cannot be read as clean, or None if it can.

    A complaint that exists is evidence whatever the window. An absence is
    only evidence across a window long enough to have caught one, and the
    synthetic-identity scorer scores on exactly that absence.
    """
    start, end = record.ftc_window_start, record.ftc_window_end
    if not start or not end:
        return None  # no window recorded: the count was supplied some other way
    try:
        days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    except ValueError:
        return None
    if days >= cfg.complaint_window_min_days:
        return None
    return (
        f"FTC corpus spans {days} day(s), under the {cfg.complaint_window_min_days} "
        "needed to read no complaints as a clean history"
    )


def _complaint_floor(record: PhoneEnrichment, cfg: ScoringConfig) -> tuple[int, str] | None:
    """The band complaints about this very number support on their own.

    Set against numbers known to be legitimate, in December 2026: none of
    19,818 hospital and nursing-home numbers came near either bar, and of 35
    public lines scammers imitate (banks, the IRS, Amazon) the most complained
    about drew 10 from the FTC in two weeks and 6 from the FCC in a year.

    Both are counts of what was filed, never a rate worked out from less: three
    complaints in a week are three, not twelve a month. Both are of the newest
    data held, so a number that was bad years ago stops being so.
    """
    rate = record.ftc_complaint_recent or 0
    recent = record.fcc_complaint_recent or 0
    found = []
    for band, ftc_bar, fcc_bar in (
        (cfg.fraud_band_high, cfg.complaint_rate_high, cfg.fcc_recent_high),
        (cfg.fraud_band_medium, cfg.complaint_rate_medium, cfg.fcc_recent_medium),
    ):
        if rate >= ftc_bar:
            found.append(f"{rate} FTC complaints in 30 days")
        if recent >= fcc_bar:
            found.append(f"{recent} FCC complaints in a year")
        if found:
            return band, (
                " and ".join(found) + " name this number, which is enough by itself. "
                "Caller ID can be faked, so they may be about somebody imitating it"
            )
    return None


# Subjects that say the consumer did not pick one. Two of those agree on nothing.
_NO_SUBJECT = frozenset({"other", "no subject provided"})


def score_fraud(
    record: PhoneEnrichment,
    *,
    config: ScoringConfig | None = None,
    block_complaint_density: float | None = None,
    caller_id_only: bool | None = None,
) -> ScoreResult:
    """Evidence of abuse: complaints, enforcement exposure, foreign origination.

    `block_complaint_density` and `caller_id_only` come from the FCC complaint
    corpus; `score_record` supplies them. Left out, they are reported as
    missing rather than scored as clean.
    """
    cfg = config or get_config().scoring
    scorer = _Scorer(cfg.fraud_weights)

    count = record.ftc_complaint_count
    thin = _thin_complaint_window(record, cfg)
    if count is None:
        scorer.miss("complaint_count", "no FTC complaint data (sync --source ftc_complaints)")
        scorer.miss("complaint_velocity", "no FTC complaint data")
        scorer.miss("subject_concentration", "no FTC complaint data")
    elif count == 0 and thin:
        scorer.miss("complaint_count", thin)
        scorer.miss("complaint_velocity", thin)
        scorer.miss("subject_concentration", thin)
    else:
        scorer.add(
            "complaint_count",
            count > 0,
            count,
            f"{count} FTC Do-Not-Call complaints",
            scale=min(1.0, count / cfg.complaint_count_saturation),
        )
        velocity = record.ftc_complaint_recent
        if velocity is None:
            scorer.miss("complaint_velocity", "complaints in the last 30 days not reported")
        else:
            scorer.add(
                "complaint_velocity",
                velocity > 0,
                velocity,
                f"{velocity} complaint(s) in the last 30 days of FTC data",
                scale=min(1.0, velocity / cfg.complaint_velocity_saturation),
            )
        subjects = [
            s for s in record.ftc_subjects or [] if s.strip().lower() not in _NO_SUBJECT
        ]
        if len(subjects) < cfg.subject_concentration_min:
            scorer.miss(
                "subject_concentration",
                f"{len(subjects)} complaint(s) name a subject, and it takes "
                f"{cfg.subject_concentration_min} to say they agree",
            )
        else:
            top = max(subjects.count(s) for s in set(subjects))
            concentration = top / len(subjects)
            scorer.add(
                "subject_concentration",
                concentration >= cfg.subject_concentration_threshold,
                round(concentration, 2),
                f"{concentration:.0%} of complaints share one subject",
                scale=concentration,
            )

    if record.npa in TOLL_FREE:
        scorer.miss(
            "block_complaint_density",
            "toll-free numbers are assigned one at a time, so the ones beside this "
            "belong to somebody else",
        )
    elif block_complaint_density is None:
        scorer.miss(
            "block_complaint_density",
            "no FCC complaint data (sync --source fcc_complaints)",
        )
    else:
        scorer.add(
            "block_complaint_density",
            block_complaint_density > 0,
            round(block_complaint_density, 3),
            f"{block_complaint_density:.1%} of the thousands block has been complained "
            "about to the FCC since 2014",
            scale=min(1.0, block_complaint_density / cfg.block_density_saturation),
        )

    if record.provider_enforcement is None:
        scorer.miss(
            "provider_enforcement",
            "fewer than two RMD exports observed, or the provider was never an "
            "RMD filer; a disappearance cannot be detected from one export, so "
            "keep syncing fcc_rmd and this fills itself in",
        )
    else:
        scorer.add(
            "provider_enforcement",
            record.provider_enforcement is True,
            record.provider_enforcement,
            record.provider_enforcement_basis
            or "provider removed from the Robocall Mitigation Database",
            scale=cfg.reinstated_scale if record.provider_reinstated else 1.0,
        )

    if record.provider_foreign is None:
        scorer.miss("provider_foreign", "provider not resolved to an RMD filing")
    else:
        scorer.add(
            "provider_foreign",
            record.provider_foreign is True,
            record.provider_foreign,
            f"foreign voice service provider ({record.provider_foreign_country or 'country unknown'})",
        )

    _score_line_signals_for_fraud(scorer, record, cfg)
    _score_wholesaler(scorer, record)

    if caller_id_only is None:
        few = record.fcc_complaint_count
        scorer.miss(
            "spoofing_indicator",
            f"{few} FCC complaint(s) name this number, and it takes "
            f"{cfg.spoofing_min_complaints} to say none gives it as the number to call back"
            if few
            else "no FCC complaint data (sync --source fcc_complaints)",
        )
    else:
        scorer.add(
            "spoofing_indicator",
            caller_id_only is True,
            caller_id_only,
            "appears as a Caller ID Number but never as a callback number",
        )

    return scorer.result(
        (cfg.fraud_band_medium, cfg.fraud_band_high),
        common=FRAUD_COMMON,
        floor=_complaint_floor(record, cfg),
    )


def _score_wholesaler(scorer: _Scorer, record: PhoneEnrichment) -> None:
    if not record.block_ocn:
        scorer.miss("voip_wholesaler", "no OCN resolved for the block")
        return
    hit = load_wholesalers().get(record.block_ocn.strip().upper())
    brands = f" ({hit['known_fronts']})" if hit and hit["known_fronts"] else ""
    scorer.add(
        "voip_wholesaler",
        hit is not None,
        hit["wholesaler"] if hit else record.block_ocn,
        f"OCN belongs to {hit['wholesaler']}{brands}" if hit
        else "OCN is not a known VoIP wholesaler",
    )


def _score_line_signals_for_fraud(
    scorer: _Scorer, record: PhoneEnrichment, cfg: ScoringConfig
) -> None:
    """Twilio line_status and sim_swap, read through the abuse lens.

    A SIM swapped inside the queried window is the account-takeover tell. A
    line the carrier reports as not live is consistent with an ANI used only
    for spoofing — nobody can call it back.
    """
    if "sim_swap" not in record.twilio_packages:
        scorer.miss(
            "sim_swap_recent",
            "the Twilio sim_swap package returned nothing (not requested, or the "
            "account is not entitled to it)",
        )
    else:
        days = _days_since(record.sim_swap_last_date)
        recent = bool(record.sim_swap_in_period) or (
            days is not None and days <= cfg.sim_swap_recent_days
        )
        scorer.add(
            "sim_swap_recent",
            recent,
            record.sim_swap_last_date or record.sim_swap_in_period,
            f"SIM changed within the queried window ({cfg.sim_swap_recent_days}d)",
        )

    if record.sms_pumping_risk_score is None:
        scorer.miss(
            "sms_pumping_risk",
            "the Twilio sms_pumping_risk package returned nothing (it is free in "
            "North America, so this usually means Twilio was not consulted)",
        )
    else:
        score = record.sms_pumping_risk_score
        scorer.add(
            "sms_pumping_risk",
            score >= cfg.sms_pumping_threshold,
            score,
            f"Twilio SMS-pumping risk {score}/100 "
            f"(threshold {cfg.sms_pumping_threshold})",
            scale=min(1.0, score / 100),
        )

    if record.line_status is None:
        scorer.miss(
            "line_unreachable",
            "the Twilio line_status package returned nothing"
            if "twilio" in record.sources_consulted
            else "Twilio not consulted",
        )
    else:
        scorer.add(
            "line_unreachable",
            record.line_status.strip().lower() != "active",
            record.line_status,
            f"carrier reports the line as {record.line_status!r} — a number that "
            "cannot be called back is consistent with spoof-only use",
        )


def _days_since(value: str | None) -> float | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.strptime(text[:10], "%Y-%m-%d")
        except ValueError:
            logger.info("Unparseable SIM swap date %r", value)
            return None
    if parsed.tzinfo is not None:
        parsed = parsed.replace(tzinfo=None)
    return (datetime.now() - parsed).days


def score_synthetic_identity(
    record: PhoneEnrichment,
    *,
    config: ScoringConfig | None = None,
    claimed_location: ClaimedLocation | None = None,
) -> ScoreResult:
    """Evidence of provisioning for deception, not evidence of abuse.

    The tells are absence and inconsistency: a clean, recently provisioned
    non-fixed VoIP number whose rate center does not match where the subject
    says they live.
    """
    cfg = config or get_config().scoring
    scorer = _Scorer(cfg.synthetic_weights)

    line_type = (record.line_type or "").strip()
    if not line_type and record.ipqs_voip is None:
        scorer.miss(
            "non_fixed_voip",
            "line type unknown (needs Twilio Line Type Intelligence or IPQS)",
        )
    elif line_type:
        normalized = line_type.replace(" ", "").lower()
        scorer.add(
            "non_fixed_voip",
            normalized == "nonfixedvoip",
            line_type,
            "non-fixed VoIP: obtainable online with no address and no SIM",
        )
    else:
        scorer.add(
            "non_fixed_voip",
            record.ipqs_voip is True,
            record.ipqs_voip,
            "IPQS reports VoIP (fixed/non-fixed not distinguished)",
            scale=0.6,
        )

    _score_geography(scorer, record, claimed_location, cfg)

    assigned = record.block_assign_date
    if assigned is None:
        scorer.miss(
            "recent_assignment",
            "no block assignment date (NANPA populates AssignDate only from 2001 "
            "forward, and only for the NXX code)",
        )
    else:
        months = _months_since(assigned)
        if months is None:
            scorer.miss("recent_assignment", "assignment date unparseable")
        else:
            scorer.add(
                "recent_assignment",
                months <= cfg.recent_assignment_months,
                str(assigned),
                f"block assigned {months:.0f} months ago "
                f"(threshold {cfg.recent_assignment_months})",
                scale=max(0.0, 1 - months / cfg.recent_assignment_months) if months else 1.0,
            )

    _score_wholesaler(scorer, record)
    _score_disposable(scorer, record, cfg)
    _score_absence(scorer, record, cfg)

    return scorer.result(
        (cfg.synthetic_band_medium, cfg.synthetic_band_high), common=SYNTHETIC_COMMON
    )


def _score_disposable(scorer: _Scorer, record: PhoneEnrichment, cfg: ScoringConfig) -> None:
    """A recent listing counts. Anything else is left out of the score.

    Not being listed is not evidence of anything: the list holds what public
    sites show, and most rented numbers never appear on one. Counting it as
    checked and clean would lower the score of nearly every number.

    Not in the fraud score, where it does not belong. These numbers receive
    texts rather than place calls, and one in a thousand has a complaint.
    """
    if record.disposable_listed is None:
        scorer.miss("disposable_number", "list not synced (sync --source disposable_numbers)")
        return
    if not record.disposable_listed:
        scorer.miss("disposable_number", "not on the list, which says nothing either way")
        return
    months = _months_since(record.disposable_last_seen)
    if months is None or months > cfg.disposable_recent_months:
        when = record.disposable_last_seen or "an unknown day"
        scorer.miss(
            "disposable_number",
            f"listed, but last seen {when}; probably issued to somebody else since",
        )
        return
    scorer.add(
        "disposable_number",
        True,
        record.disposable_last_seen,
        f"on a site that shows its texts to anyone, last seen {record.disposable_last_seen}",
    )


def _score_geography(
    scorer: _Scorer,
    record: PhoneEnrichment,
    claimed: ClaimedLocation | None,
    cfg: ScoringConfig,
) -> None:
    """Rate centre against claimed residence. Ordinary by itself: people move."""
    if claimed is None:
        scorer.miss("geographic_inconsistency", "no --claimed-location supplied")
        scorer.miss("state_mismatch", "no --claimed-location supplied")
        return

    if record.rate_center_coords and claimed.coords:
        distance = haversine_miles(record.rate_center_coords, claimed.coords)
        scorer.add(
            "geographic_inconsistency",
            distance > cfg.geo_distance_miles,
            round(distance, 1),
            f"rate center is {distance:,.0f} miles from the claimed location "
            f"(threshold {cfg.geo_distance_miles})",
            scale=min(1.0, distance / (cfg.geo_distance_miles * 3)),
        )
    elif not record.rate_center_coords:
        scorer.miss(
            "geographic_inconsistency",
            "no rate-center coordinates: neither NANPA bulk file carries them, so "
            "load a coordinate file with `import-coords`, or sync lcg_prefixes",
        )
    else:
        scorer.miss(
            "geographic_inconsistency",
            f"claimed location {claimed.raw!r} could not be resolved to coordinates "
            "(pass lat,lon or configure scoring.gazetteer_path)",
        )

    rc_state = (record.rate_center_state or "").strip().upper()
    if not rc_state or not claimed.state:
        scorer.miss(
            "state_mismatch",
            "rate-center state or claimed state unknown",
        )
    else:
        scorer.add(
            "state_mismatch",
            rc_state != claimed.state,
            f"{rc_state} vs {claimed.state}",
            f"rate center is in {rc_state}, subject claims {claimed.state}",
        )


def _score_absence(scorer: _Scorer, record: PhoneEnrichment, cfg: ScoringConfig) -> None:
    """Absence signals — a number that is clean because it has no history."""
    if "twilio" not in record.sources_consulted:
        scorer.miss("no_cnam", "CNAM not looked up (needs Twilio caller_name)")
    else:
        scorer.add("no_cnam", not record.cnam, record.cnam, "no CNAM listing")

    if "web_search" not in record.sources_consulted:
        scorer.miss("no_business_listing", "business listing search not run")
    else:
        scorer.add(
            "no_business_listing",
            not record.business_listings,
            len(record.business_listings),
            "no business listing found for the number",
        )

    thin = _thin_complaint_window(record, cfg)
    if record.ftc_complaint_count is None:
        scorer.miss("no_complaint_history", "no FTC complaint data")
    elif record.ftc_complaint_count == 0 and thin:
        scorer.miss("no_complaint_history", thin)
    else:
        scorer.add(
            "no_complaint_history",
            record.ftc_complaint_count == 0,
            record.ftc_complaint_count,
            "no complaint history at all",
        )

    if record.line_status is None:
        reason = (
            "the Twilio line_status package returned nothing (not requested, or "
            "the account is not entitled to it)"
            if "twilio" in record.sources_consulted
            else "Twilio not consulted"
        )
        scorer.miss("line_inactive", reason)
    else:
        status = record.line_status.strip().lower()
        scorer.add(
            "line_inactive",
            status != "active",
            record.line_status,
            f"carrier reports the line as {record.line_status!r}",
        )

    if "sim_swap" not in record.twilio_packages:
        scorer.miss(
            "no_sim_history",
            "the Twilio sim_swap package returned nothing, so 'never had a SIM' "
            "cannot be distinguished from 'not checked'",
        )
    else:
        scorer.add(
            "no_sim_history",
            record.sim_swap_last_date is None,
            record.sim_swap_last_date,
            "no SIM history at all — consistent with a number provisioned "
            "online rather than over a carrier SIM",
        )

    if record.ipqs_active is None:
        scorer.miss("reachable_but_inactive", "IPQS not consulted")
    else:
        scorer.add(
            "reachable_but_inactive",
            record.ipqs_active is False,
            record.ipqs_active,
            "number resolves but IPQS reports it inactive",
        )


def score_record(
    record: PhoneEnrichment,
    *,
    claimed_location: ClaimedLocation | None = None,
    config: ScoringConfig | None = None,
    block_complaint_density: float | None = None,
    caller_id_only: bool | None = None,
    warehouse: Any | None = None,
) -> dict[str, dict]:
    """Run both scorers over one record.

    The block density and spoofing signals come from the FCC complaint fields
    on the record, or from the warehouse for a record made without them.
    Explicit arguments win.
    """
    cfg = config or get_config().scoring
    if warehouse is not None and record.fcc_complaint_count is None:
        record = record.model_copy(
            update=fcc_complaints.lookup_local(
                warehouse, record.npa, record.nxx, record.e164[-4:]
            )
        )
    if record.fcc_complaint_count is not None:
        if block_complaint_density is None:
            # A thousands block holds 1,000 numbers. This one is left out: what
            # is said about it is counted already, and is not its neighbours'.
            others = (record.fcc_complaint_block_numbers or 0) - bool(record.fcc_complaint_count)
            block_complaint_density = max(0, others) / 1000
        few = 0 < record.fcc_complaint_count < cfg.spoofing_min_complaints
        if caller_id_only is None and not few:
            caller_id_only = record.fcc_complaint_count > 0 and not record.fcc_callback_count

    return {
        "fraud_score": score_fraud(
            record,
            config=config,
            block_complaint_density=block_complaint_density,
            caller_id_only=caller_id_only,
        ).as_dict(),
        "synthetic_identity_score": score_synthetic_identity(
            record, config=config, claimed_location=claimed_location
        ).as_dict(),
    }
