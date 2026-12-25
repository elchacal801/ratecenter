"""Export an investigation as a node/edge graph for external analysis.

The warehouse already holds the relationships an investigation cares about —
which numbers sit in which block, which block belongs to which carrier, which
carrier resolves to which corporate entity, and who owns that entity. This
module flattens them into a graph so they can be opened in Gephi, Neo4j,
Cytoscape, or anything that reads GraphML.

Every edge carries the evidence that produced it: the dataset it came from and
the field that matched. A claim in a report should trace back to a row in a
government file, and an edge without that provenance is an assertion rather
than a finding.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from ratecenter.warehouse import Warehouse

logger = logging.getLogger(__name__)

GRAPHML_NS = "http://graphml.graphdrawing.org/xmlns"

NODE_KINDS = ("number", "block", "ocn", "entity", "rate_center")
EDGE_KINDS = (
    "assigned_to_block",
    "block_operated_by",
    "ocn_resolves_to",
    "owned_by",
    "located_at",
    "shared_block",
    "shared_parent",
    "callback_pair",
)


@dataclass
class Evidence:
    """Where an edge came from: dataset, matching field, and matched value."""

    dataset: str
    matched_field: str
    matched_value: str | None = None
    note: str | None = None

    def as_dict(self) -> dict:
        data = {"dataset": self.dataset, "matched_field": self.matched_field}
        if self.matched_value is not None:
            data["matched_value"] = self.matched_value
        if self.note:
            data["note"] = self.note
        return data


@dataclass
class Node:
    id: str
    kind: str
    label: str
    attrs: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "label": self.label, **self.attrs}


@dataclass
class Edge:
    source: str
    target: str
    kind: str
    evidence: Evidence
    attrs: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "source": self.source,
            "target": self.target,
            "kind": self.kind,
            "evidence": self.evidence.as_dict(),
            **self.attrs,
        }


@dataclass
class Graph:
    nodes: dict[str, Node] = field(default_factory=dict)
    edges: list[Edge] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    _seen_edges: set[tuple[str, str, str]] = field(default_factory=set, repr=False)

    def add_node(self, node_id: str, kind: str, label: str, **attrs: Any) -> str:
        existing = self.nodes.get(node_id)
        if existing is None:
            self.nodes[node_id] = Node(node_id, kind, label, {
                k: v for k, v in attrs.items() if v is not None
            })
        else:
            # Merge: a node can be reached from several targets.
            for key, value in attrs.items():
                if value is not None:
                    existing.attrs.setdefault(key, value)
        return node_id

    def add_edge(
        self,
        source: str,
        target: str,
        kind: str,
        evidence: Evidence,
        **attrs: Any,
    ) -> None:
        if source not in self.nodes or target not in self.nodes:
            logger.warning("Skipping %s edge with a missing endpoint: %s -> %s",
                           kind, source, target)
            return
        # One relationship is one edge. Ten numbers in a block do not make ten
        # block-to-OCN edges; parallel copies would inflate degree centrality
        # in whatever tool opens this.
        key = (source, target, kind)
        if key in self._seen_edges:
            return
        self._seen_edges.add(key)
        self.edges.append(
            Edge(source, target, kind, evidence, {k: v for k, v in attrs.items()
                                                  if v is not None})
        )

    def counts(self) -> dict[str, dict[str, int]]:
        node_counts: dict[str, int] = {}
        for node in self.nodes.values():
            node_counts[node.kind] = node_counts.get(node.kind, 0) + 1
        edge_counts: dict[str, int] = {}
        for edge in self.edges:
            edge_counts[edge.kind] = edge_counts.get(edge.kind, 0) + 1
        return {"nodes": node_counts, "edges": edge_counts}

    def to_json(self) -> dict:
        return {
            "generated_at": datetime.now(UTC).isoformat(),
            **self.meta,
            "counts": self.counts(),
            "nodes": [n.as_dict() for n in self.nodes.values()],
            "edges": [e.as_dict() for e in self.edges],
        }

    def to_graphml(self) -> str:
        """Serialize to GraphML, with evidence flattened onto edge attributes."""
        node_attrs: dict[str, str] = {"kind": "string", "label": "string"}
        edge_attrs: dict[str, str] = {
            "kind": "string",
            "evidence_dataset": "string",
            "evidence_field": "string",
            "evidence_value": "string",
            "evidence_note": "string",
        }
        for node in self.nodes.values():
            for key, value in node.attrs.items():
                node_attrs.setdefault(key, _graphml_type(value))
        for edge in self.edges:
            for key, value in edge.attrs.items():
                edge_attrs.setdefault(key, _graphml_type(value))

        root = ET.Element("graphml", {"xmlns": GRAPHML_NS})
        keys: dict[tuple[str, str], str] = {}
        for index, (name, kind) in enumerate(node_attrs.items()):
            key_id = f"n{index}"
            keys[("node", name)] = key_id
            ET.SubElement(root, "key", {
                "id": key_id, "for": "node", "attr.name": name, "attr.type": kind
            })
        for index, (name, kind) in enumerate(edge_attrs.items()):
            key_id = f"e{index}"
            keys[("edge", name)] = key_id
            ET.SubElement(root, "key", {
                "id": key_id, "for": "edge", "attr.name": name, "attr.type": kind
            })

        graph_el = ET.SubElement(root, "graph", {"edgedefault": "directed", "id": "G"})

        for node in self.nodes.values():
            node_el = ET.SubElement(graph_el, "node", {"id": node.id})
            _data(node_el, keys[("node", "kind")], node.kind)
            _data(node_el, keys[("node", "label")], node.label)
            for name, value in node.attrs.items():
                _data(node_el, keys[("node", name)], value)

        for index, edge in enumerate(self.edges):
            edge_el = ET.SubElement(graph_el, "edge", {
                "id": f"edge{index}", "source": edge.source, "target": edge.target
            })
            _data(edge_el, keys[("edge", "kind")], edge.kind)
            _data(edge_el, keys[("edge", "evidence_dataset")], edge.evidence.dataset)
            _data(edge_el, keys[("edge", "evidence_field")], edge.evidence.matched_field)
            if edge.evidence.matched_value is not None:
                _data(edge_el, keys[("edge", "evidence_value")], edge.evidence.matched_value)
            if edge.evidence.note:
                _data(edge_el, keys[("edge", "evidence_note")], edge.evidence.note)
            for name, value in edge.attrs.items():
                _data(edge_el, keys[("edge", name)], value)

        ET.indent(root, space="  ")
        return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(
            root, encoding="unicode"
        )


def _graphml_type(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "double"
    return "string"


def _data(parent: ET.Element, key_id: str, value: Any) -> None:
    element = ET.SubElement(parent, "data", {"key": key_id})
    if isinstance(value, bool):
        element.text = "true" if value else "false"
    else:
        element.text = str(value)


# --- node id helpers: stable, readable, and unambiguous across kinds ---


def number_id(e164: str) -> str:
    return f"number:{e164}"


def block_id(npa: str, nxx: str, block: str) -> str:
    return f"block:{npa}-{nxx}-{block}"


def ocn_id(ocn: str) -> str:
    return f"ocn:{ocn}"


def entity_id(name: str) -> str:
    return f"entity:{name}"


def rate_center_id(name: str, state: str | None) -> str:
    return f"rate_center:{name}|{state or ''}"


def build_graph(
    resolved: Iterable[dict],
    *,
    correlations: dict | None = None,
    warehouse: Warehouse | None = None,
    include_callbacks: bool = True,
) -> Graph:
    """Build the graph from resolved investigation targets.

    `resolved` is the `providers` section of an investigation report (or the
    equivalent rows from run_warehouse_correlation).
    """
    graph = Graph()
    rows = list(resolved)

    for row in rows:
        e164 = row.get("e164")
        if not e164:
            continue

        num = graph.add_node(
            number_id(e164),
            "number",
            e164,
            fraud_score=_score(row, "fraud_score"),
            fraud_band=_band(row, "fraud_score"),
            synthetic_identity_score=_score(row, "synthetic_identity_score"),
            synthetic_identity_band=_band(row, "synthetic_identity_score"),
        )

        npa, nxx, block = _split_block(row)
        if npa:
            blk = graph.add_node(
                block_id(npa, nxx, block),
                "block",
                f"{npa}-{nxx}-{block}XXX",
                status=row.get("block_status"),
                assigned=_as_text(row.get("block_assigned")),
            )
            graph.add_edge(
                num, blk, "assigned_to_block",
                Evidence(
                    dataset="nanpa_blocks",
                    matched_field="NPA/NXX/X",
                    matched_value=f"{npa}-{nxx}-{block}",
                    note="thousands-block assignment record",
                ),
            )

            ocn = row.get("ocn")
            if ocn:
                ocn_node = graph.add_node(
                    ocn_id(ocn), "ocn", ocn, carrier=row.get("carrier")
                )
                graph.add_edge(
                    blk, ocn_node, "block_operated_by",
                    Evidence(
                        dataset="nanpa_blocks",
                        matched_field="OCN",
                        matched_value=ocn,
                        note=f"block assigned to {row.get('carrier') or ocn}",
                    ),
                )

                entity_name = row.get("provider_entity")
                if entity_name:
                    ent = graph.add_node(
                        entity_id(entity_name),
                        "entity",
                        entity_name,
                        foreign=row.get("provider_foreign"),
                        country=row.get("provider_country"),
                        call_role=row.get("provider_call_role"),
                        comm_type=row.get("provider_comm_type"),
                        agent=row.get("provider_agent"),
                        enforcement=row.get("provider_enforcement"),
                        enforcement_basis=row.get("provider_enforcement_basis"),
                    )
                    resolution = row.get("provider_resolution") or "unknown"
                    graph.add_edge(
                        ocn_node, ent, "ocn_resolves_to",
                        Evidence(
                            dataset="fcc_rmd+fcc_499",
                            matched_field=(
                                "FRN" if resolution == "frn" else "normalized company name"
                            ),
                            matched_value=ocn,
                            note=(
                                "direct FRN join"
                                if resolution == "frn"
                                else "name bridge: this RMD export carries no OCN column"
                            ),
                        ),
                        resolution=resolution,
                    )

                    parent = row.get("provider_parent")
                    if parent and parent != entity_name:
                        par = graph.add_node(entity_id(parent), "entity", parent)
                        graph.add_edge(
                            ent, par, "owned_by",
                            Evidence(
                                dataset="fcc_499",
                                matched_field="Holding_Company",
                                matched_value=parent,
                                note="holding company named on the Form 499 filing",
                            ),
                        )

        rate_center = row.get("rate_center")
        if rate_center:
            rc = graph.add_node(
                rate_center_id(rate_center, row.get("state")),
                "rate_center",
                f"{rate_center}, {row.get('state') or '?'}",
                state=row.get("state"),
            )
            graph.add_edge(
                num, rc, "located_at",
                Evidence(
                    dataset="nanpa_blocks",
                    matched_field="Rate Center",
                    matched_value=rate_center,
                    note="rate centre of the assigned block",
                ),
            )

    if correlations:
        _add_correlation_edges(graph, correlations)

    if warehouse is not None and include_callbacks:
        _add_callback_edges(graph, warehouse, rows)

    graph.meta = {
        "numbers": sum(1 for n in graph.nodes.values() if n.kind == "number"),
        "edge_kinds": sorted({e.kind for e in graph.edges}),
    }
    return graph


def _add_correlation_edges(graph: Graph, correlations: dict) -> None:
    """Number-to-number edges for shared block and shared corporate parent."""
    for hit in correlations.get("shared_block", []) or []:
        members = hit.get("numbers") or []
        label = f"{hit.get('npa')}-{hit.get('nxx')}-{hit.get('block')}"
        for source, target in _pairs(members):
            graph.add_edge(
                number_id(source), number_id(target), "shared_block",
                Evidence(
                    dataset="nanpa_blocks",
                    matched_field="NPA-NXX-X",
                    matched_value=label,
                    note=(
                        "same thousands block: 1,000 numbers under one carrier at "
                        "one rate centre"
                    ),
                ),
                cohort_size=len(members),
            )

    for hit in correlations.get("shared_parent", []) or []:
        members = hit.get("numbers") or []
        parent = hit.get("holding_company")
        for source, target in _pairs(members):
            graph.add_edge(
                number_id(source), number_id(target), "shared_parent",
                Evidence(
                    dataset="fcc_499",
                    matched_field="Holding_Company",
                    matched_value=parent,
                    note="providers share a corporate parent",
                ),
                cohort_size=len(members),
            )


def _add_callback_edges(graph: Graph, wh: Warehouse, rows: list[dict]) -> None:
    """Caller ID → advertised callback number, from FCC complaint data.

    A spoofed caller ID is disposable; the callback number the caller reads out
    has to terminate somewhere the operation controls. That pair is the one
    edge in this graph that points at real infrastructure.
    """
    if not wh.has_data("fcc_complaints"):
        logger.info("No complaint corpus loaded — skipping callback edges")
        return

    for row in rows:
        e164 = row.get("e164")
        npa, nxx, block = _split_block(row)
        if not e164 or not npa:
            continue
        digits = e164.removeprefix("+1")
        if len(digits) != 10:
            continue

        for partner in wh.callback_partners(npa, nxx, digits[6:]):
            advertised = partner["advertiser_number"]
            target = graph.add_node(
                number_id(f"+1{advertised}"),
                "number",
                f"+1{advertised}",
                role="advertised_callback",
            )
            graph.add_edge(
                number_id(e164), target, "callback_pair",
                Evidence(
                    dataset="fcc_complaints",
                    matched_field="caller_id_number -> advertiser_business_phone_number",
                    matched_value=advertised,
                    note=(
                        f"{partner['complaints']} complaint(s) where this number "
                        "appeared as caller ID and that number was given as the "
                        "callback"
                    ),
                ),
                complaints=partner["complaints"],
            )


def _pairs(members: list[str]) -> list[tuple[str, str]]:
    """Unordered pairs, emitted once each."""
    ordered = sorted(set(members))
    return [
        (ordered[i], ordered[j])
        for i in range(len(ordered))
        for j in range(i + 1, len(ordered))
    ]


def _split_block(row: dict) -> tuple[str | None, str | None, str | None]:
    block = row.get("block")
    if isinstance(block, str) and block.count("-") == 2:
        npa, nxx, digit = block.split("-")
        return npa, nxx, digit
    npa, nxx = row.get("npa"), row.get("nxx")
    if npa and nxx and block:
        return npa, nxx, str(block)
    return None, None, None


def _score(row: dict, key: str) -> int | None:
    value = row.get(key)
    return value.get("score") if isinstance(value, dict) else None


def _band(row: dict, key: str) -> str | None:
    value = row.get(key)
    if not isinstance(value, dict):
        return None
    if not value.get("coverage", {}).get("signals_evaluated", 1):
        return "unmeasured"
    return value.get("band")


def _as_text(value: Any) -> str | None:
    return None if value is None else str(value)


def write_graph(graph: Graph, output: Path, fmt: str) -> list[Path]:
    """Write the graph in the requested format(s). Returns the paths written."""
    written: list[Path] = []
    base = output.with_suffix("")

    if fmt in ("json", "both"):
        path = base.with_suffix(".json")
        path.write_text(json.dumps(graph.to_json(), indent=2, default=str))
        written.append(path)

    if fmt in ("graphml", "both"):
        path = base.with_suffix(".graphml")
        path.write_text(graph.to_graphml())
        written.append(path)

    return written
