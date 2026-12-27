"""Dual scoring: fraud vs synthetic identity.

The two scorers read the same record and must not move together. A clean,
recently provisioned VoIP number is a low fraud score and a high synthetic
identity score; a heavily complained-about number is the reverse.
"""

from datetime import UTC, date, datetime, timedelta

import pytest

from ratecenter.config import ScoringConfig
from ratecenter.models import BusinessListing, PhoneEnrichment
from ratecenter.scoring import (
    ClaimedLocation,
    haversine_miles,
    load_wholesalers,
    parse_claimed_location,
    score_fraud,
    score_record,
    score_synthetic_identity,
)


def make_record(**kwargs) -> PhoneEnrichment:
    base = {
        "e164": "+12252240001",
        "npa": "225",
        "nxx": "224",
        "block": "0",
        "fetched_at": datetime.now(UTC),
    }
    return PhoneEnrichment(**{**base, **kwargs})


def signals(result) -> set[str]:
    return {c.signal for c in result.contributions}


def missing_signals(result) -> set[str]:
    return {m.split(":", 1)[0] for m in result.missing_inputs}


class TestScoreShape:
    def test_returns_structured_explanation(self):
        result = score_fraud(make_record(ftc_complaint_count=12))
        as_dict = result.as_dict()
        assert {"score", "band", "contributions", "missing_inputs"} <= set(as_dict)
        assert 0 <= as_dict["score"] <= 100
        assert as_dict["band"] in ("low", "medium", "high")
        for contribution in as_dict["contributions"]:
            assert set(contribution) == {"signal", "weight", "value", "note"}
            assert contribution["note"]

    def test_contributions_are_ordered_by_weight(self):
        record = make_record(
            ftc_complaint_count=40,
            ftc_first_complaint="2026-01-01",
            ftc_last_complaint="2026-02-01",
            provider_foreign=True,
            provider_foreign_country="Pakistan",
        )
        weights = [c.weight for c in score_fraud(record).contributions]
        assert weights == sorted(weights, reverse=True)

    def test_score_record_runs_both_scorers(self):
        scores = score_record(make_record())
        assert set(scores) == {"fraud_score", "synthetic_identity_score"}

    def test_unmeasured_score_is_distinguishable_from_a_clean_one(self):
        """Zero over nothing evaluated must not read as 'clean'."""
        unmeasured = score_fraud(make_record())
        clean = score_fraud(
            make_record(ftc_complaint_count=0, provider_foreign=False),
            block_complaint_density=0.0,
            caller_id_only=False,
        )
        # No score at all, rather than a zero that reads as clean, and a band
        # that says so in the serialised record rather than only in the table.
        assert unmeasured.score is None
        assert unmeasured.band == "unmeasured"
        assert clean.score == 0
        assert clean.band == "low"
        assert unmeasured.is_measured is False
        assert clean.is_measured is True
        assert unmeasured.coverage["signals_evaluated"] == 0
        assert clean.coverage["signals_evaluated"] >= 4

    def test_the_serialised_record_says_unmeasured_too(self):
        """The case file is the JSONL. A consumer filtering on band sees this."""
        record = score_fraud(make_record()).as_dict()
        assert record["band"] == "unmeasured"
        assert record["score"] is None
        assert record["coverage"]["signals_evaluated"] == 0

    def test_an_unmeasured_score_claims_no_contributions(self):
        assert score_fraud(make_record()).contributions == []


class TestMissingInputsAreDistinctFromClean:
    def test_uncollected_signal_is_reported_missing(self):
        result = score_fraud(make_record())
        assert "complaint_count" in missing_signals(result)
        assert "spoofing_indicator" in missing_signals(result)

    def test_collected_and_clean_is_not_missing(self):
        result = score_fraud(make_record(ftc_complaint_count=0))
        assert "complaint_count" not in missing_signals(result)
        assert "complaint_count" not in signals(result)

    def test_enforcement_is_missing_until_two_exports_have_been_observed(self):
        # One RMD export cannot show a disappearance, so the signal reports
        # itself uncollected rather than clean.
        result = score_fraud(make_record(provider_entity="Someone LLC"))
        note = next(m for m in result.missing_inputs if m.startswith("provider_enforcement"))
        assert "two RMD exports" in note

    def test_enforcement_scores_with_the_observation_that_produced_it(self):
        result = score_fraud(
            make_record(
                provider_entity="Someone LLC",
                provider_enforcement=True,
                provider_enforcement_basis="absent from the export of 2026-08-01",
            )
        )
        hit = next(c for c in result.contributions if c.signal == "provider_enforcement")
        assert "absent from the export" in hit.note

    def test_a_removal_since_reversed_counts_half(self):
        def weight(**kw) -> float:
            result = score_fraud(make_record(provider_enforcement=True, **kw))
            return next(
                c.weight for c in result.contributions if c.signal == "provider_enforcement"
            )

        assert weight(provider_reinstated=True) == weight() / 2
        assert weight(provider_reinstated=False) == weight()

    def test_score_normalizes_over_available_signals_only(self):
        """A sparse record must not read as low-risk just because it is sparse."""
        sparse = score_fraud(make_record(provider_foreign=True))
        assert sparse.score == 100
        assert missing_signals(sparse)


class TestFraudScorer:
    def test_complaint_count_and_velocity(self):
        record = make_record(
            ftc_complaint_count=50,
            ftc_complaint_recent=50,
            ftc_first_complaint="2026-01-01",
            ftc_last_complaint="2026-01-31",
        )
        result = score_fraud(record)
        assert {"complaint_count", "complaint_velocity"} <= signals(result)

    def test_subject_concentration(self):
        record = make_record(
            ftc_complaint_count=10,
            ftc_first_complaint="2026-01-01",
            ftc_last_complaint="2026-02-01",
            ftc_subjects=["auto warranty"] * 9 + ["other"],
        )
        result = score_fraud(record)
        assert "subject_concentration" in signals(result)

    def test_diverse_subjects_do_not_fire_concentration(self):
        record = make_record(
            ftc_complaint_count=4,
            ftc_subjects=["a", "b", "c", "d"],
        )
        result = score_fraud(record)
        assert "subject_concentration" not in signals(result)

    def test_foreign_provider_and_block_density(self):
        record = make_record(provider_foreign=True, provider_foreign_country="Pakistan")
        result = score_fraud(record, block_complaint_density=0.04)
        assert {"provider_foreign", "block_complaint_density"} <= signals(result)

    def test_spoofing_indicator(self):
        result = score_fraud(make_record(), caller_id_only=True)
        assert "spoofing_indicator" in signals(result)

    def test_being_imitated_is_not_enough_to_be_accused(self):
        # A toll-free number: nothing else about it can be checked.
        result = score_fraud(make_record(npa="877"), caller_id_only=True)
        assert signals(result) == {"spoofing_indicator"}
        assert result.band == "low"

    def test_number_seen_as_callback_is_not_flagged_as_spoofed(self):
        result = score_fraud(make_record(), caller_id_only=False)
        assert "spoofing_indicator" not in signals(result)
        assert "spoofing_indicator" not in missing_signals(result)

    def test_clean_number_scores_low(self):
        record = make_record(
            ftc_complaint_count=0,
            provider_foreign=False,
            provider_enforcement=False,
        )
        result = score_fraud(record, block_complaint_density=0.0, caller_id_only=False)
        assert result.score == 0
        assert result.band == "low"


class TestComplaintsAreEnoughByThemselves:
    """A clean carrier must not talk down what people say about the number."""

    CLEAN = {
        "provider_foreign": False, "provider_enforcement": False, "provider_reinstated": False,
        "ftc_window_start": "2026-12-14", "ftc_window_end": "2026-12-25",
    }

    def score(self, count, recent=None, **kw):
        return score_fraud(
            make_record(
                **self.CLEAN, ftc_complaint_count=count,
                ftc_complaint_recent=count if recent is None else recent, **kw,
            ),
            block_complaint_density=0.001,
        )

    @pytest.mark.parametrize("count, band", [
        (1, "low"), (3, "low"), (5, "low"), (6, "medium"), (49, "medium"), (50, "high"),
        (487, "high"),
    ])
    def test_the_band_follows_the_count(self, count, band):
        result = self.score(count)
        assert result.band == band
        assert (result.floor is None) == (count < 6)

    def test_it_says_why_and_that_a_caller_id_can_be_faked(self):
        said = self.score(487).as_dict()["floor_reason"]
        assert "487 FTC complaints in 30 days" in said
        assert "faked" in said

    def test_one_complaint_is_not_thirty_a_month(self):
        assert self.score(1).score < 10

    def test_a_setting_that_is_gone_does_not_stop_a_config_file_loading(self):
        assert ScoringConfig(complaint_rate_min_days=14).complaint_rate_medium == 6.0

    def test_an_old_burst_does_not_count_against_a_number_for_ever(self):
        old = self.score(200, recent=0)
        assert old.floor is None
        assert "complaint_velocity" not in signals(old)
        assert "complaint_count" in signals(old)

    @pytest.mark.parametrize("recent, band", [(9, "low"), (10, "medium"), (25, "high")])
    def test_a_year_of_fcc_complaints_counts_too(self, recent, band):
        result = self.score(0, fcc_complaint_recent=recent)
        assert result.band == band

    def test_old_fcc_complaints_do_not(self):
        # Somebody else may well have had the number in 2016.
        result = self.score(0, fcc_complaint_count=400, fcc_complaint_recent=0)
        assert result.floor is None

    def test_a_subject_nobody_chose_is_not_agreement(self):
        assert "subject_concentration" not in signals(
            self.score(4, ftc_subjects=["Other", "Other", "No Subject Provided", "Other"])
        )
        assert "subject_concentration" not in signals(
            self.score(2, ftc_subjects=["Warranties", "Warranties"])
        )
        assert "subject_concentration" in signals(
            self.score(4, ftc_subjects=["Warranties", "Warranties", "Warranties", "Other"])
        )


class TestTollFree:
    def test_its_neighbours_belong_to_somebody_else(self):
        record = make_record(e164="+18007721213", npa="800", nxx="772", block="1")
        result = score_fraud(record, block_complaint_density=0.043)
        assert "block_complaint_density" not in signals(result)
        assert "block_complaint_density" in missing_signals(result)


class TestWholesalerInTheFraudScore:
    OCN = "073H"  # Telnyx

    def test_it_cannot_reach_a_band_alone(self):
        # The only signal that could be evaluated, so normalizing gives it 100.
        result = score_fraud(make_record(block_ocn=self.OCN))
        assert signals(result) == {"voip_wholesaler"}
        assert result.coverage["signals_evaluated"] == 1
        assert (result.score, result.band) == (34, "low")

    def test_it_supports_other_evidence(self):
        kwargs = {
            "ftc_complaint_count": 30,
            "ftc_first_complaint": "2026-01-01",
            "ftc_last_complaint": "2026-01-20",
            "provider_foreign": False,
        }
        elsewhere = score_fraud(make_record(block_ocn="9999", **kwargs))
        wholesale = score_fraud(make_record(block_ocn=self.OCN, **kwargs))
        assert wholesale.score > elsewhere.score

    def test_the_cap_follows_the_configured_band(self):
        cfg = ScoringConfig()
        cfg.fraud_band_medium = 20
        result = score_fraud(make_record(block_ocn=self.OCN), config=cfg)
        assert (result.score, result.band) == (19, "low")

    def test_an_unknown_holder_is_unmeasured(self):
        assert "voip_wholesaler" in missing_signals(score_fraud(make_record()))


def test_no_signal_is_counted_twice():
    result = score_fraud(
        make_record(
            sim_swap_recent=True, sms_pumping_risk_score=90, line_reachable=False,
            ftc_complaint_count=5, block_ocn="073H",
        )
    )
    fired = [c.signal for c in result.contributions]
    assert len(fired) == len(set(fired))
    named = [m.split(":", 1)[0] for m in result.missing_inputs]
    assert len(named) == len(set(named))


class TestPeopleWhoMoved:
    """Keeping a number after moving is what most people do."""

    DENVER = (39.7392, -104.9903)

    def score(self, claimed, **kw):
        base = {
            "block_ocn": "9999", "block_assign_date": date(2003, 5, 1), "npa": "212",
            "rate_center_state": "NY", "rate_center_coords": (40.71, -74.0),
        }
        return score_synthetic_identity(
            make_record(**{**base, **kw}), claimed_location=parse_claimed_location(claimed)
        )

    @pytest.mark.parametrize("claimed", ["Denver, CO", "39.7392,-104.9903"])
    def test_a_number_from_elsewhere_is_reported_and_is_not_enough(self, claimed):
        result = self.score(claimed)
        assert signals(result) & {"geographic_inconsistency", "state_mismatch"}
        assert result.band == "low"

    def test_distance_and_state_are_one_fact(self):
        moved = ClaimedLocation(raw="Denver, CO", state="CO", coords=self.DENVER)
        record = make_record(
            block_ocn="9999", rate_center_state="NY", rate_center_coords=(40.71, -74.0),
        )
        result = score_synthetic_identity(record, claimed_location=moved)
        assert {"geographic_inconsistency", "state_mismatch"} <= signals(result)
        assert result.band == "low"

    def test_a_rented_number_from_elsewhere_is_worth_a_look(self):
        rented = next(iter(load_wholesalers()))
        assert self.score("39.7392,-104.9903", block_ocn=rented).band == "medium"

    def test_two_common_facts_never_make_high(self):
        new = date.today() - timedelta(days=5)
        assert self.score("39.7392,-104.9903", block_assign_date=new).band == "medium"

    def test_three_can_and_so_can_a_rarer_one(self):
        rented, new = next(iter(load_wholesalers())), date.today() - timedelta(days=5)
        assert self.score("39.7392,-104.9903", block_ocn=rented, block_assign_date=new).band == "high"
        listed = self.score(
            "39.7392,-104.9903", block_ocn=rented, disposable_listed=True,
            disposable_last_seen=date.today().isoformat(),
        )
        assert listed.band == "high"

    def test_a_wholesaler_alone_is_a_quarter_of_all_numbers(self):
        rented = next(iter(load_wholesalers()))
        result = score_synthetic_identity(make_record(block_ocn=rented))
        assert signals(result) == {"voip_wholesaler"}
        assert result.band == "low"


class TestSyntheticIdentityScorer:
    def test_non_fixed_voip_is_the_primary_signal(self):
        result = score_synthetic_identity(make_record(line_type="nonFixedVoip"))
        assert "non_fixed_voip" in signals(result)
        top = result.contributions[0]
        assert top.signal == "non_fixed_voip"

    def test_fixed_voip_does_not_fire(self):
        result = score_synthetic_identity(make_record(line_type="fixedVoip"))
        assert "non_fixed_voip" not in signals(result)

    def test_recent_block_assignment(self):
        recent = make_record(block_assign_date=date.today() - timedelta(days=60))
        old = make_record(block_assign_date=date(2003, 5, 1))
        assert "recent_assignment" in signals(score_synthetic_identity(recent))
        assert "recent_assignment" not in signals(score_synthetic_identity(old))

    def test_voip_wholesaler_ocn(self):
        wholesalers = load_wholesalers()
        assert wholesalers, "packaged wholesaler CSV should be present"
        ocn = next(iter(wholesalers))
        result = score_synthetic_identity(make_record(block_ocn=ocn))
        assert "voip_wholesaler" in signals(result)

    def test_non_wholesaler_ocn_does_not_fire(self):
        result = score_synthetic_identity(make_record(block_ocn="9999"))
        assert "voip_wholesaler" not in signals(result)
        assert "voip_wholesaler" not in missing_signals(result)

    def test_absence_signals_require_the_source_to_have_run(self):
        result = score_synthetic_identity(make_record())
        assert {"no_cnam", "no_business_listing"} <= missing_signals(result)

    def test_absence_signals_fire_when_sources_ran_and_found_nothing(self):
        record = make_record(
            sources_consulted=["twilio", "web_search"],
            cnam=None,
            business_listings=[],
            ftc_complaint_count=0,
        )
        result = score_synthetic_identity(record)
        assert {"no_cnam", "no_business_listing", "no_complaint_history"} <= signals(result)

    def test_present_cnam_and_listings_do_not_fire(self):
        record = make_record(
            sources_consulted=["twilio", "web_search"],
            cnam="ACME PLUMBING",
            business_listings=[BusinessListing(name="Acme Plumbing")],
        )
        result = score_synthetic_identity(record)
        assert "no_cnam" not in signals(result)
        assert "no_business_listing" not in signals(result)

    def test_inactive_line_fires(self):
        record = make_record(sources_consulted=["twilio"], line_status="inactive")
        assert "line_inactive" in signals(score_synthetic_identity(record))

    def test_active_line_is_collected_and_clean(self):
        record = make_record(sources_consulted=["twilio"], line_status="active")
        result = score_synthetic_identity(record)
        assert "line_inactive" not in signals(result)
        assert "line_inactive" not in missing_signals(result)

    def test_line_status_missing_when_twilio_not_consulted(self):
        result = score_synthetic_identity(make_record())
        note = next(m for m in result.missing_inputs if m.startswith("line_inactive"))
        assert "Twilio not consulted" in note

    def test_line_status_missing_when_package_refused(self):
        """Twilio ran but the account is not entitled to line_status."""
        record = make_record(sources_consulted=["twilio"], twilio_packages=["caller_name"])
        note = next(
            m
            for m in score_synthetic_identity(record).missing_inputs
            if m.startswith("line_inactive")
        )
        assert "entitled" in note


class TestGeography:
    def test_parses_lat_lon(self):
        location = parse_claimed_location("39.7392,-104.9903")
        assert location.coords == pytest.approx((39.7392, -104.9903))
        assert location.resolved_by == "lat/lon"

    def test_parses_state_from_place_name(self):
        location = parse_claimed_location("Denver, CO")
        assert location.state == "CO"
        assert location.coords is None

    def test_unresolvable_place_stays_unresolved(self):
        assert parse_claimed_location("somewhere nice").is_resolved is False

    def test_a_canadian_province_is_a_place(self):
        claimed = parse_claimed_location("Toronto, ON")
        assert claimed.state == "ON"
        here = make_record(e164="+14162010001", npa="416", nxx="201", rate_center_state="ON")
        away = make_record(e164="+16042010001", npa="604", nxx="201", rate_center_state="BC")
        assert "state_mismatch" not in signals(
            score_synthetic_identity(here, claimed_location=claimed))
        assert "state_mismatch" in signals(
            score_synthetic_identity(away, claimed_location=claimed))

    def test_zip_without_gazetteer_is_unresolved(self):
        location = parse_claimed_location("80202")
        assert location.zip_code == "80202"
        assert location.is_resolved is False

    def test_gazetteer_resolves_a_place(self, tmp_path):
        gazetteer = tmp_path / "places.csv"
        gazetteer.write_text("NAME,USPS,INTPTLAT,INTPTLONG\nDenver,CO,39.7392,-104.9903\n")
        location = parse_claimed_location("Denver", gazetteer)
        assert location.coords == pytest.approx((39.7392, -104.9903))
        assert location.state == "CO"
        assert location.resolved_by == "gazetteer"

    def test_haversine_distance(self):
        denver = (39.7392, -104.9903)
        new_york = (40.7128, -74.0060)
        assert haversine_miles(denver, new_york) == pytest.approx(1626, abs=25)

    def test_distant_rate_center_fires(self):
        # Claiming Denver with a New York rate centre — the cheapest DPRK tell.
        record = make_record(rate_center_coords=(40.7128, -74.0060), rate_center_state="NY")
        result = score_synthetic_identity(
            record, claimed_location=parse_claimed_location("39.7392,-104.9903")
        )
        assert "geographic_inconsistency" in signals(result)

    def test_nearby_rate_center_does_not_fire(self):
        record = make_record(rate_center_coords=(39.75, -105.0), rate_center_state="CO")
        result = score_synthetic_identity(
            record, claimed_location=parse_claimed_location("39.7392,-104.9903")
        )
        assert "geographic_inconsistency" not in signals(result)

    def test_state_mismatch_works_without_coordinates(self):
        record = make_record(rate_center_state="NY")
        result = score_synthetic_identity(
            record, claimed_location=parse_claimed_location("Denver, CO")
        )
        assert "state_mismatch" in signals(result)

    def test_missing_coordinates_are_explained(self):
        record = make_record(rate_center_state="NY")
        result = score_synthetic_identity(
            record, claimed_location=parse_claimed_location("Denver, CO")
        )
        note = next(
            m for m in result.missing_inputs if m.startswith("geographic_inconsistency")
        )
        assert "import-coords" in note

    def test_no_claimed_location_reports_both_geo_signals_missing(self):
        result = score_synthetic_identity(make_record(rate_center_coords=(1.0, 2.0)))
        assert {"geographic_inconsistency", "state_mismatch"} <= missing_signals(result)


class TestScorersAreIndependent:
    def test_dprk_shaped_number_is_clean_but_synthetic(self):
        record = make_record(
            line_type="nonFixedVoip",
            block_ocn=next(iter(load_wholesalers())),
            block_assign_date=date.today() - timedelta(days=30),
            rate_center_state="NY",
            sources_consulted=["twilio", "web_search"],
            ftc_complaint_count=0,
            business_listings=[],
            provider_foreign=False,
        )
        claimed = parse_claimed_location("Denver, CO")
        fraud = score_fraud(record, block_complaint_density=0.0, caller_id_only=False)
        synthetic = score_synthetic_identity(record, claimed_location=claimed)

        assert fraud.band == "low"
        assert synthetic.band in ("medium", "high")
        assert synthetic.score > fraud.score

    def test_robocall_shaped_number_is_fraudy_but_not_synthetic(self):
        record = make_record(
            ftc_complaint_count=80,
            ftc_first_complaint="2026-01-01",
            ftc_last_complaint="2026-01-20",
            ftc_subjects=["auto warranty"] * 8,
            provider_foreign=True,
            provider_foreign_country="Pakistan",
            line_type="landline",
            block_assign_date=date(2001, 6, 1),
            block_ocn="9999",
            sources_consulted=["twilio", "web_search"],
            cnam="AUTO WARRANTY",
            business_listings=[BusinessListing(name="Auto Warranty Co")],
        )
        fraud = score_fraud(record, block_complaint_density=0.06, caller_id_only=True)
        synthetic = score_synthetic_identity(
            record, claimed_location=ClaimedLocation(raw="x", state="LA")
        )

        assert fraud.band == "high"
        assert fraud.score > synthetic.score

    def test_neither_scorer_is_the_inverse_of_the_other(self):
        record = make_record(
            line_type="nonFixedVoip",
            ftc_complaint_count=60,
            ftc_first_complaint="2026-01-01",
            ftc_last_complaint="2026-01-15",
            provider_foreign=True,
        )
        fraud = score_fraud(record, block_complaint_density=0.05, caller_id_only=True)
        synthetic = score_synthetic_identity(record)
        # High on both axes at once — impossible if one were the other's inverse.
        assert fraud.score > 60 and synthetic.score > 40


class TestConfigurableWeights:
    def test_zero_weight_disables_a_signal(self):
        cfg = ScoringConfig()
        cfg.fraud_weights = {**cfg.fraud_weights, "provider_foreign": 0.0}
        result = score_fraud(make_record(provider_foreign=True), config=cfg)
        assert "provider_foreign" not in signals(result)

    def test_band_cutoffs_are_configurable(self):
        cfg = ScoringConfig()
        cfg.fraud_band_high = 1
        result = score_fraud(make_record(provider_foreign=True), config=cfg)
        assert result.band == "high"

    def test_recent_assignment_threshold_is_configurable(self):
        cfg = ScoringConfig()
        cfg.recent_assignment_months = 1
        record = make_record(block_assign_date=date.today() - timedelta(days=200))
        assert "recent_assignment" not in signals(
            score_synthetic_identity(record, config=cfg)
        )


class TestWarehouseBackedSignals:
    def test_block_density_and_spoofing_come_from_the_complaint_corpus(
        self, loaded_warehouse
    ):
        record = make_record(e164="+12252240001")
        scores = score_record(record, warehouse=loaded_warehouse)
        fraud = scores["fraud_score"]
        fired = {c["signal"] for c in fraud["contributions"]}
        missing = {m.split(":", 1)[0] for m in fraud["missing_inputs"]}

        assert "block_complaint_density" in fired
        assert "block_complaint_density" not in missing

    def test_it_takes_three_complaints_to_say_none_gives_a_callback(self, loaded_warehouse):
        [row] = loaded_warehouse.query(
            "SELECT caller_npa AS a, caller_nxx AS b, caller_id_number AS n FROM fcc_complaints "
            "WHERE caller_id_number NOT IN (SELECT advertiser_number FROM fcc_complaints "
            "WHERE advertiser_number IS NOT NULL) AND caller_npa IS NOT NULL LIMIT 1"
        )
        record = make_record(e164="+1" + row["n"], npa=row["a"], nxx=row["b"])

        def fired():
            fraud = score_record(record, warehouse=loaded_warehouse)["fraud_score"]
            return "spoofing_indicator" in {c["signal"] for c in fraud["contributions"]}

        assert not fired()
        for _ in range(2):
            loaded_warehouse.con.execute(
                "INSERT INTO fcc_complaints SELECT * REPLACE (ticket_id || 'x' AS "
                "ticket_id) FROM fcc_complaints WHERE caller_id_number = ? LIMIT 1",
                [row["n"]],
            )
        assert fired()

    def test_number_advertised_as_a_callback_is_not_spoofing(self, loaded_warehouse):
        profile = loaded_warehouse.complaint_profile("225", "224", "0777")
        assert profile["seen_as_advertiser"] > 0
        assert profile["caller_id_only"] is False

    def test_profile_is_none_without_the_dataset(self, warehouse):
        assert warehouse.complaint_profile("225", "224", "0001") is None

    def test_scoring_without_the_dataset_reports_missing(self, warehouse):
        scores = score_record(make_record(), warehouse=warehouse)
        missing = {m.split(":", 1)[0] for m in scores["fraud_score"]["missing_inputs"]}
        assert "block_complaint_density" in missing
        assert "spoofing_indicator" in missing


class TestWholesalerLookup:
    def test_seeded_with_the_named_wholesalers(self):
        wholesalers = load_wholesalers()
        names = {row["wholesaler"] for row in wholesalers.values()}
        assert {
            "Bandwidth.com",
            "Onvoy / Sinch",
            "Twilio",
            "Telnyx",
            "Peerless Network",
            "Level 3 / Lumen",
        } <= names

    def test_rows_carry_provenance_columns(self):
        row = next(iter(load_wholesalers().values()))
        assert set(row) >= {
            "ocn", "company", "wholesaler", "known_fronts", "notes", "added_date"
        }
        assert row["added_date"]

    def test_known_fronts_are_recorded(self):
        wholesalers = load_wholesalers()
        fronts = " ".join(r["known_fronts"] for r in wholesalers.values())
        assert "Google Voice" in fronts
        assert "TextNow" in fronts

    def test_ocns_resolve_against_the_warehouse(self, loaded_warehouse):
        """The CSV was built from warehouse OCNs, not hand-typed."""
        wholesalers = load_wholesalers()
        rows = loaded_warehouse.query(
            "SELECT DISTINCT ocn FROM co_codes WHERE ocn IS NOT NULL"
        )
        warehouse_ocns = {r["ocn"] for r in rows}
        overlap = warehouse_ocns & set(wholesalers)
        assert overlap, "fixture warehouse should contain at least one wholesaler OCN"
