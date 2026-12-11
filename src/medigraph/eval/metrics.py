"""Structural metrics: structured completeness and code binding (docs/eval-spec.md S23-S26).

The graph is compared with gold facts from ``medigraph.gold`` (raw FHIR only). Graph time strings are
read with the converter's own parser, ``medigraph.timeutil``, so a parse difference shows up as a miss.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Any

from ..gold.facts import FACT_TYPES, Fact, GoldFacts
from ..graph import Graph, Kind
from ..timeutil import parse
from . import spec

DATA_LABEL = "synthetic"
EXAMPLES = 5


class GraphView:
    """Asserted out-edges of a graph, with Concept targets also keyed as ``system_uri|code``."""

    def __init__(self, g: Graph) -> None:
        self.g = g
        self.concept_key: dict[str, str] = {}
        for n in g.nodes:
            if n.label == spec.CONCEPT_LABEL and n.props.get("system_uri") and n.props.get("code"):
                self.concept_key[n.id] = f"{n.props['system_uri']}|{n.props['code']}"
        self._nodes: dict[tuple[str, str], set[str]] = {}
        self._concepts: dict[tuple[str, str], set[str]] = {}
        for e in g.edges:
            if e.provenance.kind is not Kind.ASSERTED:
                continue
            self._nodes.setdefault((e.src, e.type), set()).add(e.dst)
            key = self.concept_key.get(e.dst)
            self._concepts.setdefault((e.src, e.type), set()).add(key if key else f"node:{e.dst}")

    def node_targets(self, src: str, etype: str) -> set[str]:
        return self._nodes.get((src, etype), set())

    def concept_targets(self, src: str, etype: str) -> set[str]:
        """Concept keys an edge type reaches; non-Concept targets appear as ``node:<id>`` (never a match)."""
        return self._concepts.get((src, etype), set())

    def matches(self, f: Fact) -> bool:
        if f.type in spec.NODE_FACTS:
            n = self.g.get(f.src)
            if n is None or n.props.get("unresolved"):
                return False
            if f.type == "EVENT":
                return n.label == f.dst
            value = n.props.get(spec.START_PROP)
            when = parse(value) if isinstance(value, str) else None
            return when is not None and when == datetime.fromisoformat(f.dst)
        if f.type == "PATIENT_LINK":
            etype = spec.patient_edge(f.dst.split("/", 1)[0], negated=f.qual == "negated")
            return etype is not None and f.dst in self.node_targets(f.src, etype)
        etype, target = spec.EDGE_FACTS[f.type]
        if target == "concept" or (target == "node_or_concept" and f.qual == "code"):
            return f.dst in self.concept_targets(f.src, etype)
        return f.dst in self.node_targets(f.src, etype)


def _ratio(matched: int, total: int) -> float | None:
    return matched / total if total else None


def completeness(gold: GoldFacts, view: GraphView) -> dict[str, Any]:
    """S23: matched / all gold facts, micro over all types and per type, with the first misses listed."""
    total: Counter[str] = Counter()
    matched: Counter[str] = Counter()
    misses: dict[str, list[list[str]]] = {}
    for fact in sorted(gold.facts):
        total[fact.type] += 1
        if view.matches(fact):
            matched[fact.type] += 1
        else:
            misses.setdefault(fact.type, []).append([*fact.to_list(), gold.facts[fact]])
    by_type: dict[str, dict[str, Any]] = {}
    for t in FACT_TYPES:
        row: dict[str, Any] = {
            "matched": matched[t],
            "total": total[t],
            "value": _ratio(matched[t], total[t]),
        }
        if total[t] == 0:
            row["note"] = "0 in cohort"
        by_type[t] = row
    n_total, n_matched = sum(total.values()), sum(matched.values())
    return {
        "micro": _ratio(n_matched, n_total),
        "matched": n_matched,
        "total": n_total,
        "by_type": by_type,
        "missed_by_type": {t: len(v) for t, v in sorted(misses.items())},
        "miss_examples": {t: v[:EXAMPLES] for t, v in sorted(misses.items())},
    }


def code_binding(gold: GoldFacts, view: GraphView) -> dict[str, Any]:
    """S24: events whose graph CODED_AS set equals the gold set (exact), or holds the primary coding."""
    n = exact = lenient = 0
    by_label: dict[str, Counter[str]] = {}
    examples: list[dict[str, Any]] = []
    for eid in sorted(gold.codes):
        codes = gold.codes[eid]
        if not codes:
            continue
        n += 1
        got = view.concept_targets(eid, "CODED_AS")
        c = by_label.setdefault(gold.labels.get(eid, "?"), Counter())
        c["events"] += 1
        if got == set(codes):
            exact += 1
            c["exact"] += 1
        elif len(examples) < EXAMPLES:
            examples.append({"event": eid, "gold": sorted(codes), "graph": sorted(got)})
        if codes[0] in got:
            lenient += 1
            c["lenient"] += 1
    return {
        "denominator": n,
        "exact": {"matched": exact, "value": _ratio(exact, n)},
        "lenient": {"matched": lenient, "value": _ratio(lenient, n)},
        "by_label": {
            label: {"events": c["events"], "exact": c["exact"], "lenient": c["lenient"]}
            for label, c in sorted(by_label.items())
        },
        "exact_miss_examples": examples,
    }


def _expected_edges(gold: GoldFacts) -> set[tuple[str, str, str]]:
    """(src, edge type, dst or concept key) for every gold fact that is an edge."""
    expected: set[tuple[str, str, str]] = set()
    for f in gold.facts:
        if f.type == "PATIENT_LINK":
            etype = spec.patient_edge(f.dst.split("/", 1)[0], negated=f.qual == "negated")
            if etype:
                expected.add((f.src, etype, f.dst))
        elif f.type in spec.EDGE_FACTS:
            expected.add((f.src, spec.EDGE_FACTS[f.type][0], f.dst))
    return expected


def coverage(gold: GoldFacts, view: GraphView) -> dict[str, Any]:
    """How much of the graph the gold facts check: asserted edges with a gold fact, and the rest by kind.

    Diagnostic only. Edges whose source is not a gold event (out-of-scope types, S9) and edge types
    gold does not score (``HAS_VALUE``, ...) are listed as ``source label:edge type``.
    """
    expected = _expected_edges(gold)
    checked = 0
    unchecked: Counter[str] = Counter()
    for e in view.g.edges:
        if e.provenance.kind is not Kind.ASSERTED:
            continue
        if (e.src, e.type, view.concept_key.get(e.dst, e.dst)) in expected:
            checked += 1
        else:
            unchecked[f"{view.g.node(e.src).label}:{e.type}"] += 1
    total = checked + sum(unchecked.values())
    return {
        "asserted_edges": total,
        "checked_by_a_gold_fact": checked,
        "share_checked": _ratio(checked, total),
        "not_checked": dict(sorted(unchecked.items())),
    }


def extra_edges(gold: GoldFacts, view: GraphView) -> dict[str, Any]:
    """S25 (diagnostic only): asserted edges of scored types leaving a gold event with no gold fact.

    Edges to unresolved stub nodes are counted on their own: gold counts those references as
    unresolved (S6), and the converter flags the stubs, so neither side drops them silently.
    """
    expected = _expected_edges(gold)
    scored = {etype for etype, _ in spec.EDGE_FACTS.values()}
    scored |= set(spec.PATIENT_EDGE.values()) | {spec.NEGATED_PREFIX + t for t in spec.PATIENT_EDGE.values()}
    counts: Counter[str] = Counter()
    stubs: Counter[str] = Counter()
    examples: dict[str, list[list[str]]] = {}
    for e in sorted(view.g.edges, key=lambda e: e.key):
        if e.provenance.kind is not Kind.ASSERTED or e.type not in scored or e.src not in gold.labels:
            continue
        if view.g.node(e.dst).props.get("unresolved"):
            stubs[e.type] += 1
            continue
        dst = view.concept_key.get(e.dst, e.dst)
        if (e.src, e.type, dst) in expected:
            continue
        counts[e.type] += 1
        examples.setdefault(e.type, [])
        if len(examples[e.type]) < EXAMPLES:
            examples[e.type].append([e.src, e.type, dst, e.provenance.path])
    return {
        "by_type": dict(sorted(counts.items())),
        "examples": dict(sorted(examples.items())),
        "edges_to_unresolved_stubs": dict(sorted(stubs.items())),
    }


def structural_metrics(gold: GoldFacts, g: Graph, *, inputs: dict[str, Any] | None = None) -> dict[str, Any]:
    """Everything ``medigraph eval structural`` writes to ``results/structural/metrics.json``."""
    view = GraphView(g)
    stats = g.stats()
    return {
        "data_label": DATA_LABEL,
        "about": (
            "Structural metrics: the graph compared with gold facts computed from the raw FHIR bundles "
            "by separate code (docs/eval-spec.md). Synthetic Synthea data; nothing here is clinically "
            "validated. Values near 1.0 mostly confirm that the converter agrees with a second "
            "reading of the same well-formed FHIR; independence is at the code level only. The spec "
            "was written after reading the converter and, where PLAN.md was silent, mostly follows "
            "its choices; agreement shows two implementations agree, not that the rules are right."
        ),
        "graph_sha256": g.content_sha256(),
        "graph": {"nodes": stats["nodes"], "edges": stats["edges"]},
        "inputs": inputs or {},
        "gold": gold.summary(),
        "structured_completeness": completeness(gold, view),
        "code_binding": code_binding(gold, view),
        "graph_edges_without_gold_fact": extra_edges(gold, view),
        "graph_coverage": coverage(gold, view),
    }
