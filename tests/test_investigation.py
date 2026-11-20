"""`investigate` as SQL over the warehouse."""

import json

import pytest

from phonenum_osint.analysis import (
    SIGNAL_WEIGHTS,
    run_block_investigation,
    run_warehouse_correlation,
)

# Three numbers in one Bandwidth block, one Onvoy, one Comcast, one with no
# block record at all.
TARGETS = [
    {"e164": "+12252240001", "npa": "225", "nxx": "224", "xxxx": "0001"},
    {"e164": "+12252240777", "npa": "225", "nxx": "224", "xxxx": "0777"},
    {"e164": "+12252240999", "npa": "225", "nxx": "224", "xxxx": "0999"},
    {"e164": "+15042943100", "npa": "504", "nxx": "294", "xxxx": "3100"},
    {"e164": "+15042242500", "npa": "504", "nxx": "224", "xxxx": "2500"},
    {"e164": "+19999991234", "npa": "999", "nxx": "999", "xxxx": "1234"},
]


@pytest.fixture
def correlation(loaded_warehouse):
    return run_warehouse_correlation(loaded_warehouse, TARGETS)


class TestSharedBlock:
    def test_detects_numbers_in_the_same_thousands_block(self, correlation):
        blocks = correlation["correlations"]["shared_block"]
        assert len(blocks) == 1
        hit = blocks[0]
        assert (hit["npa"], hit["nxx"], hit["block"]) == ("225", "224", "0")
        assert hit["number_count"] == 3
        assert set(hit["numbers"]) == {"+12252240001", "+12252240777", "+12252240999"}

    def test_is_the_highest_weighted_signal(self, correlation):
        assert SIGNAL_WEIGHTS["shared_block"] > max(
            weight for name, weight in SIGNAL_WEIGHTS.items() if name != "shared_block"
        )
        assert correlation["signals"][0]["signal"] == "shared_block"

    def test_signals_are_ranked_by_weight(self, correlation):
        weights = [s["weight"] for s in correlation["signals"]]
        assert weights == sorted(weights, reverse=True)

    def test_single_number_block_is_not_a_correlation(self, correlation):
        for hit in correlation["correlations"]["shared_block"]:
            assert hit["number_count"] > 1


class TestOtherCorrelations:
    def test_shared_ocn(self, correlation):
        ocns = {r["ocn"]: r["number_count"] for r in correlation["correlations"]["shared_ocn"]}
        assert ocns.get("153F") == 3

    def test_shared_corporate_parent(self, correlation):
        parents = {
            r["holding_company"]: r["number_count"]
            for r in correlation["correlations"]["shared_parent"]
        }
        assert parents.get("Bandwidth Inc.") == 3

    def test_shared_rate_center(self, correlation):
        centers = {
            r["rate_center"]: r["number_count"]
            for r in correlation["correlations"]["shared_rate_center"]
        }
        assert centers.get("BATONROUGE") == 3

    def test_distributions(self, correlation):
        dist = correlation["distributions"]
        assert dist["rate_center"]["BATONROUGE"] == 3
        assert dist["state"]["LA"] >= 4
        assert dist["block_status"]
        # LATA is not in the bulk data; the gap is declared, not faked.
        assert dist["lata"] == {}

    def test_enforcement_list_is_empty_and_explained(self, correlation):
        assert correlation["enforcement_providers"] == []
        assert any("government-action" in note for note in correlation["notes"])

    def test_lata_gap_is_documented(self, correlation):
        assert any("LATA" in note for note in correlation["notes"])


class TestCoverage:
    def test_reports_numbers_with_no_block_record(self, correlation):
        coverage = correlation["coverage"]
        assert coverage["targets"] == len(TARGETS)
        assert "+19999991234" in coverage["unmatched_numbers"]
        assert coverage["blocks_matched"] == len(TARGETS) - 1

    def test_resolved_targets_carry_provider_detail(self, correlation):
        rows = {r["e164"]: r for r in correlation["resolved_targets"]}
        assert rows["+12252240001"]["legal_name"].startswith("Bandwidth")
        assert rows["+12252240001"]["holding_company"] == "Bandwidth Inc."
        assert rows["+19999991234"]["ocn"] is None


class TestReportShape:
    @pytest.fixture
    async def report(self, loaded_warehouse, tmp_cache, tmp_path):
        out = tmp_path / "investigation.json"
        report = await run_block_investigation(
            TARGETS, tmp_cache, out, warehouse=loaded_warehouse
        )
        return report, out

    async def test_keeps_backwards_compatible_keys(self, report):
        data, _ = report
        for key in ("investigation_ts", "targets", "block_scans", "carrier_maps",
                    "cross_references"):
            assert key in data
        xref = data["cross_references"]
        for key in ("shared_ocn", "shared_lata", "carrier_type_distribution",
                    "block_reputation_density"):
            assert key in xref

    async def test_adds_new_sections(self, report):
        data, _ = report
        for key in ("correlations", "signals", "providers", "foreign_providers",
                    "stir_shaken_gaps", "distributions", "coverage", "warehouse", "notes"):
            assert key in data

    async def test_cross_references_carry_the_new_correlations(self, report):
        data, _ = report
        assert "225-224-0" in data["cross_references"]["shared_block"]
        assert "Bandwidth Inc." in data["cross_references"]["shared_parent"]
        assert data["cross_references"]["shared_ocn"]["153F"]

    async def test_carrier_maps_keep_their_shape(self, report):
        data, _ = report
        cm = {c["npa_nxx"]: c for c in data["carrier_maps"]}
        entry = cm["225-224"]
        assert entry["rate_center"] == "BATONROUGE"
        assert entry["state"] == "LA"
        assert entry["lata"] is None
        assert entry["telcodata_blocks"]

    async def test_runs_offline_without_block_scans(self, report):
        data, _ = report
        assert data["mode"] == "warehouse"
        assert data["block_scans"] == []

    async def test_providers_section_names_the_entity_and_path(self, report):
        data, _ = report
        providers = {p["e164"]: p for p in data["providers"]}
        assert providers["+12252240001"]["provider_parent"] == "Bandwidth Inc."
        assert providers["+12252240001"]["provider_resolution"] == "ocn_name"

    async def test_report_is_written_to_disk(self, report):
        data, path = report
        assert path.exists()
        on_disk = json.loads(path.read_text())
        assert on_disk["cross_references"] == json.loads(json.dumps(data["cross_references"]))

    async def test_warehouse_freshness_is_recorded(self, report):
        data, _ = report
        assert set(data["warehouse"]) == {
            "nanpa_blocks", "nanpa_cocodes", "cnac_cocodes", "fcc_rmd", "fcc_499"
        }


class TestEmptyAndEdgeCases:
    def test_single_target_produces_no_correlations(self, loaded_warehouse):
        result = run_warehouse_correlation(loaded_warehouse, TARGETS[:1])
        assert all(rows == [] for rows in result["correlations"].values())
        assert result["signals"] == []

    def test_all_unmatched_targets_do_not_crash(self, loaded_warehouse):
        targets = [
            {"e164": "+19999990001", "npa": "999", "nxx": "999", "xxxx": "0001"},
            {"e164": "+19999990002", "npa": "999", "nxx": "999", "xxxx": "0002"},
        ]
        result = run_warehouse_correlation(loaded_warehouse, targets)
        assert result["coverage"]["blocks_matched"] == 0
        assert result["correlations"]["shared_block"] == []
