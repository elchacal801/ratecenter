"""Analyst-supplied rate-centre coordinates: load, join, and the signal they feed.

Coordinates are the one input the geographic DPRK tell needs and neither NANPA
bulk file carries. Nothing here touches the network -- the point of the feature
is that the signal works offline.
"""

import pytest

from phonenum_osint.bulk.rate_center_coords import load_from_file, normalize_place
from phonenum_osint.exceptions import BulkSchemaError
from phonenum_osint.sources.localcallingguide import lookup_local

PREFIX_FILE = """npa,nxx,latitude,longitude
225,224,30.4515,-91.1871
281,454,29.7604,-95.3698
"""

# Shaped like the US Census national places gazetteer: tab-delimited, INTPTLAT
# / INTPTLONG, and place names that carry a "city" suffix a rate centre never
# has.
GAZETTEER_FILE = (
    "USPS\tGEOID\tNAME\tINTPTLAT\tINTPTLONG\n"
    "LA\t2205000\tBaton Rouge city\t30.4433\t-91.1290\n"
    "NY\t3651000\tNew York city\t40.6635\t-73.9387\n"
    "CO\t0820000\tDenver city\t39.7621\t-104.8759\n"
)


def write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


class TestNormalizePlace:
    def test_bridges_gazetteer_and_rate_centre_spelling(self):
        assert normalize_place("Baton Rouge city") == normalize_place("BATONROUGE")

    def test_strips_punctuation_and_spacing(self):
        assert normalize_place("St. Louis") == "STLOUIS"

    def test_empty_is_none(self):
        assert normalize_place("") is None
        assert normalize_place(None) is None

    def test_a_suffix_word_inside_a_name_survives(self):
        # "CITY" as a standalone token is a gazetteer suffix; inside a word it
        # is part of the name.
        assert normalize_place("Cityview") == "CITYVIEW"


class TestLoad:
    def test_prefix_keyed_file(self, warehouse, tmp_path):
        summary = load_from_file(warehouse, write(tmp_path, "prefixes.csv", PREFIX_FILE))
        assert summary["rows"] == 2
        assert summary["prefix_keyed"] == 2
        assert summary["place_keyed"] == 0
        assert warehouse.rate_center_coords("225", "224", None, None) == (30.4515, -91.1871)

    def test_place_keyed_file(self, warehouse, tmp_path):
        summary = load_from_file(warehouse, write(tmp_path, "gaz.txt", GAZETTEER_FILE))
        assert summary["place_keyed"] == 3
        coords = warehouse.rate_center_coords("225", "224", "BATONROUGE", "LA")
        assert coords == (30.4433, -91.1290)

    def test_place_match_requires_the_state_to_agree(self, warehouse, tmp_path):
        load_from_file(warehouse, write(tmp_path, "gaz.txt", GAZETTEER_FILE))
        assert warehouse.rate_center_coords("212", "555", "BATONROUGE", "NY") is None

    def test_prefix_match_beats_place_match(self, warehouse, tmp_path):
        load_from_file(warehouse, write(tmp_path, "gaz.txt", GAZETTEER_FILE))
        load_from_file(warehouse, write(tmp_path, "prefixes.csv", PREFIX_FILE))
        # Both files cover 225-224/BATONROUGE with different coordinates.
        assert warehouse.rate_center_coords("225", "224", "BATONROUGE", "LA") == (
            30.4515,
            -91.1871,
        )

    def test_a_second_file_adds_rather_than_replaces(self, warehouse, tmp_path):
        load_from_file(warehouse, write(tmp_path, "prefixes.csv", PREFIX_FILE))
        load_from_file(warehouse, write(tmp_path, "gaz.txt", GAZETTEER_FILE))
        assert warehouse.table_count("rate_center_coords") == 5
        # The prefix file's rows are still there.
        assert warehouse.rate_center_coords("281", "454", None, None) is not None
        # ...and so are the gazetteer's.
        assert warehouse.rate_center_coords("303", "555", "DENVER", "CO") is not None

    def test_reloading_the_same_file_replaces_its_own_rows(self, warehouse, tmp_path):
        path = write(tmp_path, "prefixes.csv", PREFIX_FILE)
        load_from_file(warehouse, path)
        load_from_file(warehouse, path)
        assert warehouse.table_count("rate_center_coords") == 2

    def test_source_label_overrides_the_file_name(self, warehouse, tmp_path):
        summary = load_from_file(
            warehouse, write(tmp_path, "prefixes.csv", PREFIX_FILE), source_label="census-2026"
        )
        assert summary["source"] == "census-2026"
        rows = warehouse.query("SELECT DISTINCT source FROM rate_center_coords")
        assert rows[0]["source"] == "census-2026"

    def test_load_is_recorded_in_the_sync_log(self, warehouse, tmp_path):
        load_from_file(warehouse, write(tmp_path, "prefixes.csv", PREFIX_FILE))
        rows = warehouse.query(
            "SELECT source, row_count, status FROM sync_log WHERE source = 'rate_center_coords'"
        )
        assert rows and rows[0]["row_count"] == 2 and rows[0]["status"] == "ok"

    def test_npanxx_in_one_column_is_split(self, warehouse, tmp_path):
        text = "npanxx,lat,lon\n225224,30.1,-91.1\n"
        load_from_file(warehouse, write(tmp_path, "combined.csv", text))
        assert warehouse.rate_center_coords("225", "224", None, None) == (30.1, -91.1)

    def test_unusable_rows_are_counted_not_silently_dropped(self, warehouse, tmp_path):
        text = "npa,nxx,latitude,longitude\n225,224,30.1,-91.1\n281,454,,\n"
        summary = load_from_file(warehouse, write(tmp_path, "partial.csv", text))
        assert summary["rows"] == 1
        assert summary["skipped"] == 1

    def test_file_without_a_join_key_is_rejected(self, warehouse, tmp_path):
        text = "latitude,longitude\n30.1,-91.1\n"
        with pytest.raises(BulkSchemaError, match="neither an NPA-NXX column"):
            load_from_file(warehouse, write(tmp_path, "nokey.csv", text))

    def test_file_without_coordinates_is_rejected(self, warehouse, tmp_path):
        text = "npa,nxx,rate center\n225,224,BATONROUGE\n"
        with pytest.raises(BulkSchemaError):
            load_from_file(warehouse, write(tmp_path, "nocoords.csv", text))

    def test_missing_file_is_rejected(self, warehouse, tmp_path):
        with pytest.raises(BulkSchemaError, match="not found"):
            load_from_file(warehouse, tmp_path / "absent.csv")

    def test_empty_file_is_rejected(self, warehouse, tmp_path):
        with pytest.raises(BulkSchemaError, match="empty"):
            load_from_file(warehouse, write(tmp_path, "empty.csv", "   \n"))


class TestPrefixLookupUsesThem:
    def test_coords_absent_before_any_file_is_loaded(self, loaded_warehouse):
        result = lookup_local(loaded_warehouse, "225", "224")
        assert result["rate_center_coords"] is None
        assert "rate_center_coords" in result["_unavailable_locally"]

    def test_coords_present_after_a_gazetteer_load(self, loaded_warehouse, tmp_path):
        load_from_file(loaded_warehouse, write(tmp_path, "gaz.txt", GAZETTEER_FILE))
        result = lookup_local(loaded_warehouse, "225", "224")
        assert result["rate_center_coords"] == (30.4433, -91.1290)
        # No longer declared missing -- the DPRK geographic signal has its input.
        assert "rate_center_coords" not in result["_unavailable_locally"]


class TestGeographicSignalFiresOffline:
    """The whole point: a warehouse-only record can now be scored on geography."""

    def _record(self, coords):
        from datetime import UTC, datetime

        from phonenum_osint.models import PhoneEnrichment

        return PhoneEnrichment(
            e164="+12252240777",
            npa="225",
            nxx="224",
            block="0",
            rate_center="BATONROUGE",
            rate_center_state="LA",
            rate_center_coords=coords,
            fetched_at=datetime.now(UTC),
        )

    def _geo(self, record, claimed):
        from phonenum_osint.config import ScoringConfig
        from phonenum_osint.scoring import parse_claimed_location, score_synthetic_identity

        return score_synthetic_identity(
            record,
            config=ScoringConfig(),
            claimed_location=parse_claimed_location(claimed),
        )

    def test_missing_without_coordinates(self):
        result = self._geo(self._record(None), "39.7392,-104.9903")
        assert any(m.startswith("geographic_inconsistency:") for m in result.missing_inputs)

    def test_fires_when_the_claimed_location_is_far_away(self):
        result = self._geo(self._record((30.4433, -91.1290)), "39.7392,-104.9903")
        assert not any(m.startswith("geographic_inconsistency:") for m in result.missing_inputs)
        signals = {c.signal for c in result.contributions}
        assert "geographic_inconsistency" in signals

    def test_quiet_when_the_claimed_location_matches(self):
        result = self._geo(self._record((30.4433, -91.1290)), "30.45,-91.15")
        # Evaluated and did not hit: absent from both contributions and misses.
        assert not any(m.startswith("geographic_inconsistency:") for m in result.missing_inputs)
        assert "geographic_inconsistency" not in {c.signal for c in result.contributions}
