"""Enforcement by disappearance.

The RMD export carries no government-action column, and the FCC publishes its
removal orders as PDF appendices. But a provider the FCC removes stops
appearing in the export, so retaining which FRNs were present at each observed
export turns a removal into a detectable event with nothing scraped.

The discipline these tests pin: one export can never show a disappearance, so
until two have been observed the signal must report itself uncollected rather
than clean.
"""

import csv
import io

from phonenum_osint.bulk import Payload, fcc_rmd
from tests.conftest import RMD_FIXTURE


def load_rmd(wh, *, drop_frns=(), republish=0):
    """Load the RMD fixture, optionally with some filings removed.

    Dropping a filing is exactly what an FCC removal looks like downstream: the
    provider is simply not in the next export.

    Parsed and re-emitted with the csv module rather than by line, because the
    real export wraps newlines inside quoted address fields and a line-oriented
    filter would corrupt them.
    """
    with RMD_FIXTURE.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle))

    header, body = rows[0], rows[1:]
    frn_index = header.index("frn")
    if drop_frns:
        wanted = {f.lstrip("0") for f in drop_frns}
        body = [r for r in body if r[frn_index].lstrip("0") not in wanted]

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(body)
    # Trailing blank lines change the content hash without changing the roster
    # or the CSV shape, which is how "the FCC republished, nothing moved" is
    # simulated. Anything else would be a malformed final record.
    text = buffer.getvalue() + "\n" * republish
    fcc_rmd.load(wh, Payload(url="test://rmd", content=text.encode()))


def frns(wh):
    return [r["frn"] for r in wh.query("SELECT frn FROM rmd_filings WHERE frn IS NOT NULL")]


class TestSnapshots:
    def test_the_first_load_records_a_snapshot(self, warehouse):
        load_rmd(warehouse)
        assert warehouse.rmd_snapshot_count() == 1

    def test_the_first_snapshot_reports_no_additions(self, warehouse):
        load_rmd(warehouse)
        latest = warehouse.latest_rmd_snapshot()
        assert latest["row_count"] == len(frns(warehouse))

    def test_an_identical_export_does_not_create_a_second_snapshot(self, warehouse):
        # Re-running `sync --force` must not manufacture a history of
        # identical observations.
        load_rmd(warehouse)
        load_rmd(warehouse)
        assert warehouse.rmd_snapshot_count() == 1

    def test_a_changed_export_creates_a_second_snapshot(self, warehouse):
        load_rmd(warehouse)
        load_rmd(warehouse, republish=1)
        assert warehouse.rmd_snapshot_count() == 2

    def test_identity_survives_a_provider_leaving_the_export(self, warehouse):
        load_rmd(warehouse)
        gone = frns(warehouse)[0]
        load_rmd(warehouse, drop_frns=[gone])

        # The filing is gone from the current export...
        assert gone not in frns(warehouse)
        # ...but the retained identity still knows who it was, which is the
        # only reason the removal can be reported with a name.
        rows = warehouse.query(
            "SELECT business_name FROM rmd_provider_identity WHERE frn = ?", [gone]
        )
        assert rows and rows[0]["business_name"]


class TestChangeDetection:
    def test_one_snapshot_is_not_comparable(self, warehouse):
        load_rmd(warehouse)
        changes = warehouse.rmd_changes()
        assert changes["comparable"] is False
        assert changes["removed"] == [] and changes["snapshots"] == 1

    def test_no_snapshots_is_not_comparable(self, warehouse):
        assert warehouse.rmd_changes()["comparable"] is False

    def test_a_removal_is_detected(self, warehouse):
        load_rmd(warehouse)
        gone = frns(warehouse)[0]
        load_rmd(warehouse, drop_frns=[gone])

        changes = warehouse.rmd_changes()
        assert changes["comparable"] is True
        assert [r["frn"] for r in changes["removed"]] == [gone]
        assert changes["added"] == []

    def test_an_unchanged_roster_reports_no_removals(self, warehouse):
        load_rmd(warehouse)
        load_rmd(warehouse, republish=1)
        changes = warehouse.rmd_changes()
        assert changes["comparable"] is True
        assert changes["removed"] == []

    def test_a_reappearance_is_detected_as_an_addition(self, warehouse):
        load_rmd(warehouse)
        gone = frns(warehouse)[0]
        load_rmd(warehouse, drop_frns=[gone])
        load_rmd(warehouse, republish=2)

        changes = warehouse.rmd_changes()
        assert [r["frn"] for r in changes["added"]] == [gone]

    def test_only_the_two_most_recent_exports_are_compared(self, warehouse):
        load_rmd(warehouse)
        gone = frns(warehouse)[0]
        load_rmd(warehouse, drop_frns=[gone])
        load_rmd(warehouse, drop_frns=[gone], republish=1)

        # Removed two exports ago, so it is not news in the latest comparison.
        assert warehouse.rmd_changes()["removed"] == []


class TestEnforcementSignal:
    def test_unmeasured_with_a_single_export(self, warehouse):
        load_rmd(warehouse)
        resolved = warehouse.resolve_provider(frn=frns(warehouse)[0])
        assert resolved is not None
        # One export cannot show a disappearance. "We never looked twice" must
        # not read as "clean".
        assert resolved.get("provider_enforcement") is None

    def test_false_once_two_exports_show_it_still_listed(self, warehouse):
        load_rmd(warehouse)
        load_rmd(warehouse, republish=1)
        resolved = warehouse.resolve_provider(frn=frns(warehouse)[0])
        assert resolved["provider_enforcement"] is False
        assert "still listed" in resolved["provider_enforcement_basis"]

    def test_true_when_the_provider_has_disappeared(self, warehouse):
        load_rmd(warehouse)
        gone = frns(warehouse)[0]
        load_rmd(warehouse, drop_frns=[gone])

        resolved = warehouse.resolve_provider(frn=gone)
        assert resolved is not None, "a removed provider must still resolve"
        assert resolved["provider_enforcement"] is True
        assert resolved["provider_resolution"] == "rmd_history"
        assert resolved["provider_entity"]

    def test_the_basis_states_the_observation_not_a_conclusion(self, warehouse):
        load_rmd(warehouse)
        gone = frns(warehouse)[0]
        load_rmd(warehouse, drop_frns=[gone])

        basis = warehouse.resolve_provider(frn=gone)["provider_enforcement_basis"]
        assert "absent from the export" in basis
        # A removal is not proof of an enforcement action, and the record must
        # not imply that it is.
        assert "re-filing" in basis and "merger" in basis

    def test_an_unknown_provider_is_not_treated_as_removed(self, warehouse):
        load_rmd(warehouse)
        load_rmd(warehouse, republish=1)
        assert warehouse.resolve_provider(frn="0000000000") is None

    def test_removal_is_dated(self, warehouse):
        load_rmd(warehouse)
        gone = frns(warehouse)[0]
        load_rmd(warehouse, drop_frns=[gone])

        resolved = warehouse.resolve_provider(frn=gone)
        assert resolved["provider_rmd_removed_at"] is not None
        assert resolved["provider_rmd_first_seen"] is not None


class TestScoringIntegration:
    def test_a_removed_provider_scores_on_the_enforcement_signal(self, warehouse):
        from datetime import UTC, datetime

        from phonenum_osint.models import PhoneEnrichment
        from phonenum_osint.scoring import score_fraud

        load_rmd(warehouse)
        gone = frns(warehouse)[0]
        load_rmd(warehouse, drop_frns=[gone])
        resolved = warehouse.resolve_provider(frn=gone)

        record = PhoneEnrichment(
            e164="+12128675309", npa="212", nxx="867", block="5",
            fetched_at=datetime.now(UTC),
            **{k: v for k, v in resolved.items() if k != "provider_resolution"},
        )
        result = score_fraud(record)
        fired = {c.signal for c in result.contributions}
        assert "provider_enforcement" in fired
        assert not any(
            m.startswith("provider_enforcement:") for m in result.missing_inputs
        )

    def test_the_signal_is_reported_uncollected_before_two_exports(self, warehouse):
        from datetime import UTC, datetime

        from phonenum_osint.models import PhoneEnrichment
        from phonenum_osint.scoring import score_fraud

        load_rmd(warehouse)
        resolved = warehouse.resolve_provider(frn=frns(warehouse)[0])
        record = PhoneEnrichment(
            e164="+12128675309", npa="212", nxx="867", block="5",
            fetched_at=datetime.now(UTC),
            **{k: v for k, v in resolved.items() if k != "provider_resolution"},
        )
        note = next(
            m for m in score_fraud(record).missing_inputs
            if m.startswith("provider_enforcement:")
        )
        assert "two RMD exports" in note


class TestModelCarriesTheFields:
    def test_the_new_fields_serialize(self):
        from datetime import UTC, datetime

        from phonenum_osint.models import PhoneEnrichment

        record = PhoneEnrichment(
            e164="+12128675309", npa="212", nxx="867", block="5",
            provider_enforcement=True,
            provider_enforcement_basis="absent from the export of 2026-08-01",
            provider_rmd_removed_at=datetime(2026, 8, 1, tzinfo=UTC),
            fetched_at=datetime.now(UTC),
        )
        dumped = record.model_dump(mode="json")
        assert dumped["provider_enforcement"] is True
        assert "absent from the export" in dumped["provider_enforcement_basis"]
