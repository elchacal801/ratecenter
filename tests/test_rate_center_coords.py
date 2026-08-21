"""Analyst-supplied rate-centre coordinates: load, join, and the signal they feed.

Coordinates are the one input the geographic DPRK tell needs and neither NANPA
bulk file carries. Nothing here touches the network -- the point of the feature
is that the signal works offline.
"""

import pytest

from phonenum_osint.bulk.rate_center_coords import (
    load_aliases,
    load_from_file,
    lookup_keys,
    normalize_place,
    place_keys,
    rate_center_keys,
)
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

    def test_only_trailing_designations_are_stripped(self):
        # The bug this pins: deleting "city" wherever it appears turned
        # "Kansas City city" into KANSAS, which matches no rate centre.
        assert "KANSASCITY" in place_keys("Kansas City city")


class TestLoad:
    def test_prefix_keyed_file(self, warehouse, tmp_path):
        summary = load_from_file(warehouse, write(tmp_path, "prefixes.csv", PREFIX_FILE))
        assert summary["rows"] == 2
        assert summary["prefix_keyed"] == 2
        assert summary["place_keyed"] == 0
        assert warehouse.rate_center_coords("225", "224", None, None) == (30.4515, -91.1871)

    def test_place_keyed_file(self, warehouse, tmp_path):
        summary = load_from_file(warehouse, write(tmp_path, "gaz.txt", GAZETTEER_FILE))
        # Three places, each stored under both of its keys ("New York city"
        # yields NEWYORKCITY and NEWYORK).
        assert summary["place_keyed"] == summary["rows"] == 6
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
        # Five source rows, but a place is stored under each of its keys.
        assert warehouse.table_count("rate_center_coords") > 5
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


class TestPlaceKeys:
    """A place is findable under every form a rate-centre name might take."""

    def test_keys_run_longest_to_shortest(self):
        assert place_keys("Baton Rouge city") == ["BATONROUGECITY", "BATONROUGE"]

    def test_a_doubled_designation_keeps_the_middle_form(self):
        # The form NANPA actually writes is the middle one.
        assert place_keys("Kansas City city") == ["KANSASCITYCITY", "KANSASCITY", "KANSAS"]

    def test_a_designation_word_inside_a_single_token_is_kept(self):
        # NANPA writes a rate centre unspaced, so VILLAGE has no word boundary
        # to strip against and only the uncollapsed key can match.
        assert place_keys("Mountain Village")[0] == "MOUNTAINVILLAGE"

    def test_a_long_official_name_reduces_stepwise(self):
        keys = place_keys("Nashville-Davidson metropolitan government (balance)")
        assert keys[-1] == "NASHVILLEDAVIDSON"

    def test_empty_yields_no_keys(self):
        assert place_keys("") == []
        assert place_keys(None) == []


class TestRateCenterKeys:
    """LERG shorthand: ten characters, zone qualifiers, split metro names."""

    def test_exact_name_is_tried_first(self):
        assert rate_center_keys("BATONROUGE") == ["BATONROUGE"]

    def test_numbered_zone_is_stripped(self):
        assert rate_center_keys("CHICGOZN01") == ["CHICGOZN01", "CHICGO"]

    def test_alternate_zone_spellings_are_stripped(self):
        assert "PTTSBG" in rate_center_keys("PTTSBGZON1")
        assert "NRFOLK" in rate_center_keys("NRFOLKZON2")

    def test_compass_zone_is_stripped(self):
        assert rate_center_keys("ATLANTA NE") == ["ATLANTANE", "ATLANTA"]

    def test_first_token_of_a_split_metro_is_tried_last(self):
        keys = rate_center_keys("SCRM MAIN")
        assert keys[0] == "SCRMMAIN" and keys[-1] == "SCRM"

    def test_a_genuine_compass_name_still_tries_itself_first(self):
        assert rate_center_keys("WESTPOINT")[0] == "WESTPOINT"


class TestAliases:
    """The shipped LERG shorthand table, and that it stays well-formed."""

    def test_the_file_loads(self):
        assert len(load_aliases()) > 50

    def test_every_alias_key_is_already_normalized(self):
        for (key, _state), place in load_aliases().items():
            assert key and key.isalnum() and key.isupper()
            assert place.strip() == place

    def test_alias_expands_shorthand_to_the_census_name(self):
        assert "CHICAGO" in lookup_keys("CHICGOZN01", "IL")

    def test_alias_is_state_scoped(self):
        assert "CHICAGO" not in lookup_keys("CHICGOZN01", "CA")

    def test_a_name_needing_no_alias_is_unaffected(self):
        assert lookup_keys("BATONROUGE", "LA") == ["BATONROUGE"]

    def test_the_rate_centres_own_keys_come_before_any_alias(self):
        keys = lookup_keys("CHICGOZN01", "IL")
        assert keys.index("CHICGO") < keys.index("CHICAGO")


class TestRealGazetteerShape:
    """Pinned against the real 2025 Census file layout: pipe-delimited, LSAD
    suffixes in NAME, INTPTLAT/INTPTLONG, trailing-space padding."""

    def test_pipe_delimited_census_layout_loads(self, warehouse, tmp_path):
        text = (
            "USPS|GEOID|GEOIDFQ|ANSICODE|NAME|LSAD|FUNCSTAT|ALAND|AWATER|"
            "ALAND_SQMI|AWATER_SQMI|INTPTLAT|INTPTLONG\n"
            "LA|2205000|1600000US2205000|02378211|Baton Rouge city|25|A|"
            "202126417|5136851|78.042|1.983|30.442174|-91.130894\n"
            "IL|1714000|1600000US1714000|00428803|Chicago city|25|A|"
            "588999883|17504540|227.415|6.759|41.835726|-87.681415\n"
        )
        summary = load_from_file(warehouse, write(tmp_path, "gaz.txt", text))
        assert summary["place_keyed"] == summary["rows"] > 2

        assert warehouse.rate_center_coords("225", "224", "BATONROUGE", "LA") == (
            30.442174,
            -91.130894,
        )
        # The alias table is what makes the LERG shorthand reach Chicago.
        assert warehouse.rate_center_coords("312", "555", "CHICGOZN01", "IL") == (
            41.835726,
            -87.681415,
        )

    def test_a_geometry_only_file_is_rejected_not_silently_empty(self, warehouse, tmp_path):
        # Census tract and congressional-district gazetteers carry coordinates
        # but no name, so they cannot be tied to a rate centre at all.
        text = (
            "USPS|GEOID|GEOIDFQ|ALAND|AWATER|ALAND_SQMI|AWATER_SQMI|INTPTLAT|INTPTLONG\n"
            "AL|01001020100|1400000US01001020100|9825303|28435|3.794|0.011|32.48|-86.49\n"
        )
        with pytest.raises(BulkSchemaError, match="neither an NPA-NXX column"):
            load_from_file(warehouse, write(tmp_path, "tracts.txt", text))
