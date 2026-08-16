"""Graph export: node/edge shape, evidence on every edge, and GraphML validity."""

import json
from xml.etree import ElementTree as ET

import pytest

from phonenum_osint.analysis import run_warehouse_correlation
from phonenum_osint.graph import (
    Evidence,
    Graph,
    build_graph,
    number_id,
    write_graph,
)

GRAPHML_NS = "{http://graphml.graphdrawing.org/xmlns}"

RESOLVED = [
    {
        "e164": "+12252240001",
        "block": "225-224-0",
        "ocn": "153F",
        "carrier": "BANDWIDTH.COM CLEC, LLC - LA",
        "provider_entity": "Bandwidth.com CLEC, LLC.",
        "provider_parent": "Bandwidth Inc.",
        "provider_foreign": "No",
        "provider_resolution": "ocn_name",
        "rate_center": "BATONROUGE",
        "state": "LA",
        "block_status": "assigned",
        "fraud_score": {"score": 10, "band": "low",
                        "coverage": {"signals_evaluated": 4, "signals_total": 9}},
        "synthetic_identity_score": {"score": 70, "band": "high",
                                     "coverage": {"signals_evaluated": 5, "signals_total": 11}},
    },
    {
        "e164": "+12252240777",
        "block": "225-224-0",
        "ocn": "153F",
        "carrier": "BANDWIDTH.COM CLEC, LLC - LA",
        "provider_entity": "Bandwidth.com CLEC, LLC.",
        "provider_parent": "Bandwidth Inc.",
        "provider_resolution": "ocn_name",
        "rate_center": "BATONROUGE",
        "state": "LA",
    },
]

CORRELATIONS = {
    "shared_block": [
        {
            "npa": "225", "nxx": "224", "block": "0",
            "numbers": ["+12252240001", "+12252240777"],
            "number_count": 2,
        }
    ],
    "shared_parent": [
        {
            "holding_company": "Bandwidth Inc.",
            "numbers": ["+12252240001", "+12252240777"],
            "number_count": 2,
        }
    ],
}


@pytest.fixture
def built():
    return build_graph(RESOLVED, correlations=CORRELATIONS)


class TestNodes:
    def test_every_node_kind_is_present(self, built):
        kinds = {n.kind for n in built.nodes.values()}
        assert kinds == {"number", "block", "ocn", "entity", "rate_center"}

    def test_numbers_carry_their_scores(self, built):
        node = built.nodes[number_id("+12252240001")]
        assert node.attrs["fraud_band"] == "low"
        assert node.attrs["synthetic_identity_score"] == 70

    def test_unmeasured_band_is_labelled_not_low(self):
        rows = [dict(RESOLVED[0], fraud_score={
            "score": 0, "band": "low",
            "coverage": {"signals_evaluated": 0, "signals_total": 9},
        })]
        graph = build_graph(rows)
        assert graph.nodes[number_id("+12252240001")].attrs["fraud_band"] == "unmeasured"

    def test_shared_nodes_are_deduplicated(self, built):
        """Two numbers in one block share the block, OCN, and entity nodes."""
        counts = built.counts()["nodes"]
        assert counts["number"] == 2
        assert counts["block"] == 1
        assert counts["ocn"] == 1
        # Bandwidth.com CLEC + Bandwidth Inc.
        assert counts["entity"] == 2

    def test_parent_becomes_its_own_entity_node(self, built):
        labels = {n.label for n in built.nodes.values() if n.kind == "entity"}
        assert "Bandwidth Inc." in labels


class TestEdges:
    def test_structural_edges_exist(self, built):
        kinds = built.counts()["edges"]
        assert kinds["assigned_to_block"] == 2
        assert kinds["located_at"] == 2
        # Both numbers share one block, so the block/OCN/entity chain is one
        # edge each, not one per number.
        assert kinds["block_operated_by"] == 1
        assert kinds["ocn_resolves_to"] == 1
        assert kinds["owned_by"] == 1

    def test_repeated_relationships_collapse_to_one_edge(self, built):
        """Parallel copies would inflate degree centrality in Gephi."""
        keys = [(e.source, e.target, e.kind) for e in built.edges]
        assert len(keys) == len(set(keys))

    def test_number_to_number_correlation_edges(self, built):
        kinds = built.counts()["edges"]
        assert kinds["shared_block"] == 1
        assert kinds["shared_parent"] == 1

    def test_pairs_are_emitted_once_not_twice(self):
        correlations = {
            "shared_block": [
                {"npa": "225", "nxx": "224", "block": "0",
                 "numbers": ["+1a", "+1b", "+1c"], "number_count": 3}
            ]
        }
        rows = [dict(RESOLVED[0], e164=n, block="225-224-0") for n in ("+1a", "+1b", "+1c")]
        graph = build_graph(rows, correlations=correlations)
        # 3 members -> 3 unordered pairs, not 6.
        assert graph.counts()["edges"]["shared_block"] == 3

    def test_every_edge_carries_evidence(self, built):
        for edge in built.edges:
            assert edge.evidence.dataset
            assert edge.evidence.matched_field
            assert edge.evidence.note

    def test_evidence_names_the_dataset_and_field(self, built):
        by_kind = {e.kind: e for e in built.edges}
        assert by_kind["assigned_to_block"].evidence.dataset == "nanpa_blocks"
        assert by_kind["assigned_to_block"].evidence.matched_field == "NPA/NXX/X"
        assert by_kind["owned_by"].evidence.dataset == "fcc_499"
        assert by_kind["owned_by"].evidence.matched_field == "Holding_Company"
        assert by_kind["block_operated_by"].evidence.matched_field == "OCN"

    def test_name_bridge_resolution_is_disclosed_in_the_evidence(self, built):
        edge = next(e for e in built.edges if e.kind == "ocn_resolves_to")
        assert edge.attrs["resolution"] == "ocn_name"
        assert "no OCN column" in edge.evidence.note
        assert edge.evidence.matched_field == "normalized company name"

    def test_frn_resolution_is_labelled_as_the_direct_join(self):
        rows = [dict(RESOLVED[0], provider_resolution="frn")]
        graph = build_graph(rows)
        edge = next(e for e in graph.edges if e.kind == "ocn_resolves_to")
        assert edge.evidence.matched_field == "FRN"
        assert "direct FRN join" in edge.evidence.note

    def test_edge_with_a_missing_endpoint_is_dropped_not_invented(self):
        graph = Graph()
        graph.add_node("number:+1a", "number", "+1a")
        graph.add_edge("number:+1a", "number:+1missing", "shared_block",
                       Evidence(dataset="x", matched_field="y"))
        assert graph.edges == []


class TestCallbackEdges:
    def test_callback_pairs_come_from_the_complaint_corpus(self, loaded_warehouse):
        # In the fixture, +15045551212 spoofs caller ID and reads out
        # +12252240777 as the number to call back.
        rows = [{"e164": "+15045551212", "block": "504-555-1", "ocn": "153F",
                 "carrier": "BANDWIDTH", "rate_center": "BATONROUGE", "state": "LA"}]
        graph = build_graph(rows, warehouse=loaded_warehouse)

        callbacks = [e for e in graph.edges if e.kind == "callback_pair"]
        assert callbacks, "fixture has a number advertised as a callback"
        assert callbacks[0].target == number_id("+12252240777")
        edge = callbacks[0]
        assert edge.evidence.dataset == "fcc_complaints"
        assert "caller_id_number" in edge.evidence.matched_field
        assert "advertiser_business_phone_number" in edge.evidence.matched_field
        assert edge.attrs["complaints"] >= 1

    def test_callback_target_is_added_as_a_number_node(self, loaded_warehouse):
        rows = [{"e164": "+15045551212", "block": "504-555-1"}]
        graph = build_graph(rows, warehouse=loaded_warehouse)
        roles = {n.attrs.get("role") for n in graph.nodes.values()}
        assert "advertised_callback" in roles

    def test_no_complaint_data_means_no_callback_edges(self, warehouse):
        rows = [{"e164": "+12252240777", "block": "225-224-0"}]
        graph = build_graph(rows, warehouse=warehouse)
        assert not [e for e in graph.edges if e.kind == "callback_pair"]

    def test_callbacks_can_be_disabled(self, loaded_warehouse):
        rows = [{"e164": "+12252240777", "block": "225-224-0"}]
        graph = build_graph(rows, warehouse=loaded_warehouse, include_callbacks=False)
        assert not [e for e in graph.edges if e.kind == "callback_pair"]


class TestJsonExport:
    def test_json_shape(self, built):
        payload = built.to_json()
        assert set(payload) >= {"generated_at", "counts", "nodes", "edges"}
        assert len(payload["nodes"]) == len(built.nodes)
        assert len(payload["edges"]) == len(built.edges)

    def test_edges_serialize_their_evidence(self, built):
        payload = built.to_json()
        for edge in payload["edges"]:
            assert {"source", "target", "kind", "evidence"} <= set(edge)
            assert {"dataset", "matched_field"} <= set(edge["evidence"])

    def test_round_trips_through_json(self, built, tmp_path):
        written = write_graph(built, tmp_path / "graph", "json")
        assert len(written) == 1
        payload = json.loads(written[0].read_text())
        assert payload["counts"]["nodes"]["number"] == 2


class TestGraphmlExport:
    def test_is_well_formed_xml_in_the_graphml_namespace(self, built):
        root = ET.fromstring(built.to_graphml())
        assert root.tag == f"{GRAPHML_NS}graphml"
        graph_el = root.find(f"{GRAPHML_NS}graph")
        assert graph_el.get("edgedefault") == "directed"

    def test_node_and_edge_counts_match(self, built):
        root = ET.fromstring(built.to_graphml())
        graph_el = root.find(f"{GRAPHML_NS}graph")
        assert len(graph_el.findall(f"{GRAPHML_NS}node")) == len(built.nodes)
        assert len(graph_el.findall(f"{GRAPHML_NS}edge")) == len(built.edges)

    def test_every_data_key_is_declared(self, built):
        """An undeclared key makes the file invalid for most GraphML readers."""
        root = ET.fromstring(built.to_graphml())
        declared = {k.get("id") for k in root.findall(f"{GRAPHML_NS}key")}
        used = {d.get("key") for d in root.iter(f"{GRAPHML_NS}data")}
        assert used <= declared

    def test_evidence_survives_into_graphml(self, built):
        root = ET.fromstring(built.to_graphml())
        keys = {
            k.get("id"): k.get("attr.name")
            for k in root.findall(f"{GRAPHML_NS}key")
            if k.get("for") == "edge"
        }
        graph_el = root.find(f"{GRAPHML_NS}graph")
        edge = graph_el.find(f"{GRAPHML_NS}edge")
        named = {
            keys[d.get("key")]: d.text
            for d in edge.findall(f"{GRAPHML_NS}data")
            if d.get("key") in keys
        }
        assert named["evidence_dataset"]
        assert named["evidence_field"]

    def test_special_characters_are_escaped(self):
        graph = Graph()
        graph.add_node("entity:A & B <Ltd>", "entity", "A & B <Ltd>")
        graph.add_node("ocn:1234", "ocn", "1234")
        graph.add_edge("ocn:1234", "entity:A & B <Ltd>", "ocn_resolves_to",
                       Evidence(dataset="fcc_499", matched_field="Legal_Name",
                                matched_value="A & B <Ltd>", note='quoted "name"'))
        root = ET.fromstring(graph.to_graphml())  # would raise if unescaped
        assert root is not None

    def test_both_formats_written(self, built, tmp_path):
        written = write_graph(built, tmp_path / "graph", "both")
        assert {p.suffix for p in written} == {".json", ".graphml"}
        assert all(p.exists() for p in written)


class TestEndToEnd:
    def test_builds_from_a_real_warehouse_correlation(self, loaded_warehouse):
        targets = [
            {"e164": "+12252240001", "npa": "225", "nxx": "224", "xxxx": "0001"},
            {"e164": "+12252240777", "npa": "225", "nxx": "224", "xxxx": "0777"},
            {"e164": "+15042943100", "npa": "504", "nxx": "294", "xxxx": "3100"},
        ]
        result = run_warehouse_correlation(loaded_warehouse, targets)
        resolved = [
            {
                "e164": r["e164"], "npa": r["npa"], "nxx": r["nxx"], "block": r["block"],
                "ocn": r["ocn"], "carrier": r["company"],
                "provider_entity": r["legal_name"] or r["business_name"],
                "provider_parent": r["holding_company"],
                "provider_resolution": r["provider_resolution"],
                "rate_center": r["rate_center"], "state": r["state"],
            }
            for r in result["resolved_targets"]
        ]
        graph = build_graph(
            resolved, correlations=result["correlations"], warehouse=loaded_warehouse
        )

        counts = graph.counts()
        assert counts["nodes"]["number"] >= 3
        assert counts["edges"]["assigned_to_block"] >= 3
        assert counts["edges"]["shared_block"] >= 1
        # Everything traces back to a dataset.
        assert all(e.evidence.dataset for e in graph.edges)

    def test_empty_input_produces_an_empty_graph(self):
        graph = build_graph([])
        assert graph.nodes == {}
        assert graph.edges == []
        assert graph.to_json()["counts"] == {"nodes": {}, "edges": {}}
