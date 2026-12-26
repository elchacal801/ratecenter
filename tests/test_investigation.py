"""`investigate` as SQL over the warehouse."""

import json

import pytest

from ratecenter.analysis import (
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

    def test_an_empty_enforcement_list_says_no_orders_are_loaded(self, correlation):
        # Empty because nothing was looked at is not empty because it is clean.
        assert correlation["enforcement_providers"] == []
        assert any("No published FCC orders are loaded" in n for n in correlation["notes"])

    def test_lata_gap_is_documented(self, correlation):
        assert any("LATA" in note for note in correlation["notes"])


class TestEnforcementAcrossAList:
    """Several numbers under one carrier named in an FCC order.

    It is the finding a list gives that no single lookup can, and the reason
    to hold this data locally, and `investigate` used to say nothing about it.
    """

    BANDWIDTH = {"+12252240001", "+12252240777", "+12252240999"}

    def _order(self, wh, *documents: tuple[str, str]) -> None:
        from datetime import date

        from ratecenter.bulk import fcc_enforcement as fe

        filing = wh.resolve_provider(ocn="153F")["provider_rmd_id"]
        for document_id, action in documents:
            fe.store(wh, fe._accept(
                [fe._Candidate(filing, None, "As The Order Names It LLC", "x")],
                fe.Document(document_id, action, date(2025, 8, 25)), 0, None, set(),
            ))

    def test_the_carrier_is_listed_once_with_every_number(self, loaded_warehouse):
        self._order(loaded_warehouse, ("DA-25-737", "removal"), ("DA-23-1", "cease_and_desist"))
        result = run_warehouse_correlation(loaded_warehouse, TARGETS)
        [hit] = result["enforcement_providers"]
        assert hit["ocn"] == "153F"
        assert set(hit["numbers"]) == self.BANDWIDTH and hit["number_count"] == 3
        assert "DA-25-737" in hit["basis"]
        assert "linked to that filing by company name" in hit["basis"]
        assert hit["reinstated"] is False
        signal = next(s for s in result["signals"] if s["signal"] == "provider_enforcement")
        assert signal["number_count"] == 3

    def test_one_removal_since_reversed_ranks_lower(self, loaded_warehouse):
        self._order(loaded_warehouse, ("DA-25-737", "removal"))
        result = run_warehouse_correlation(loaded_warehouse, TARGETS)
        assert result["enforcement_providers"][0]["reinstated"] is True
        names = {s["signal"] for s in result["signals"]}
        assert "provider_reinstated" in names and "provider_enforcement" not in names
        assert SIGNAL_WEIGHTS["provider_reinstated"] * 2 == SIGNAL_WEIGHTS["provider_enforcement"]

    def test_a_carrier_gone_from_every_current_table_is_still_found(self, loaded_warehouse):
        from datetime import date

        from ratecenter.bulk import fcc_enforcement as fe

        name = loaded_warehouse.query(
            "SELECT any_value(company) AS c FROM blocks WHERE ocn = '153F'"
        )[0]["c"]
        loaded_warehouse.con.execute("DELETE FROM rmd_filings")
        loaded_warehouse.con.execute("DELETE FROM form499")
        fe.store(loaded_warehouse, fe._accept(
            [fe._Candidate("RMD0999999", None, name, "x")],
            fe.Document("DA-25-737", "removal", date(2025, 8, 25)), 0, None, set(),
        ))
        [hit] = run_warehouse_correlation(loaded_warehouse, TARGETS)["enforcement_providers"]
        assert set(hit["numbers"]) == self.BANDWIDTH
        assert "matched by company name" in hit["basis"]

    async def test_it_reaches_the_report_and_the_score(
        self, loaded_warehouse, tmp_cache, tmp_path
    ):
        self._order(loaded_warehouse, ("DA-25-737", "removal"), ("DA-23-1", "removal"))
        report = await run_block_investigation(
            TARGETS, tmp_cache, tmp_path / "r.json", warehouse=loaded_warehouse
        )
        rows = {p["e164"]: p for p in report["providers"]}
        hit = rows["+12252240001"]
        assert hit["provider_enforcement"] is True
        assert "provider_enforcement" in {
            c["signal"] for c in hit["fraud_score"]["contributions"]
        }
        assert rows["+15042943100"]["provider_enforcement"] is not True
        assert report["enforcement_providers"]


class TestPrefixesThatAreNotPooled:
    """The block file lists pooled prefixes. Most landlines are not in it, and
    `investigate` used to call them unmatched: of 600 hospital and nursing-home
    numbers it found a carrier for 185, where the prefix file has all 600."""

    def _target(self, npa: str, nxx: str, xxxx: str = "5123") -> dict:
        return {"e164": f"+1{npa}{nxx}{xxxx}", "npa": npa, "nxx": nxx, "xxxx": xxxx}

    def test_the_code_holder_holds_the_number(self, loaded_warehouse):
        code = loaded_warehouse.query(
            "SELECT npa, nxx, ocn, company FROM co_codes c WHERE ocn IS NOT NULL AND NOT EXISTS "
            "(SELECT 1 FROM blocks b WHERE b.npa = c.npa AND b.nxx = c.nxx) LIMIT 1"
        )[0]
        result = run_warehouse_correlation(
            loaded_warehouse, [self._target(code["npa"], code["nxx"])]
        )
        [row] = result["resolved_targets"]
        assert (row["ocn"], row["company"]) == (code["ocn"], code["company"])
        assert row["npa_nxx_x"] is None, "no block is invented"
        assert result["coverage"]["unmatched_numbers"] == []

    def test_a_pooled_block_nobody_holds_is_not_the_code_holders(self, loaded_warehouse):
        block = loaded_warehouse.query(
            "SELECT b.npa, b.nxx, b.block FROM blocks b JOIN co_codes c USING (npa, nxx) "
            "WHERE c.ocn IS NOT NULL LIMIT 1"
        )[0]
        loaded_warehouse.con.execute(
            "UPDATE blocks SET ocn = NULL, company = NULL, company_norm = NULL, status = 'AV' "
            "WHERE npa = ? AND nxx = ? AND block = ?",
            [block["npa"], block["nxx"], block["block"]],
        )
        target = self._target(block["npa"], block["nxx"], f"{block['block']}123")
        [row] = run_warehouse_correlation(loaded_warehouse, [target])["resolved_targets"]
        assert row["ocn"] is None


class TestSharedRegistration:
    def _give(self, wh, ocn: str, phone: str) -> None:
        filing = wh.resolve_provider(ocn=ocn)["provider_rmd_id"]
        wh.con.execute(
            "UPDATE rmd_filings SET contact_phone = ? WHERE filing_id = ?", [phone, filing]
        )

    def test_carriers_behind_one_contact_number_are_tied_together(self, loaded_warehouse):
        rows = run_warehouse_correlation(loaded_warehouse, TARGETS)["resolved_targets"]
        ocns = {r["company_norm"]: r["ocn"] for r in rows if r["rmd_id"]}
        assert len(ocns) >= 2, "the fixture needs two carriers with filings"
        for ocn in ocns.values():
            self._give(loaded_warehouse, ocn, "212-555-0147")
        result = run_warehouse_correlation(loaded_warehouse, TARGETS)
        [hit] = result["correlations"]["shared_registration"]
        assert hit["contact_phone"] == "2125550147"
        assert len(hit["carriers"]) >= 2
        signal = next(s for s in result["signals"] if s["signal"] == "shared_registration")
        assert "register with one contact number" in signal["key"]

    def test_one_carrier_alone_is_not_a_finding(self, loaded_warehouse):
        self._give(loaded_warehouse, "153F", "212-555-0147")
        result = run_warehouse_correlation(loaded_warehouse, TARGETS)
        assert all(
            h["contact_phone"] != "2125550147"
            for h in result["correlations"]["shared_registration"]
        )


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
            "nanpa_blocks", "nanpa_cocodes", "cnac_cocodes", "fcc_rmd", "fcc_499",
            "fcc_enforcement",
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
