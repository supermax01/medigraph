"""Time-order edges.

Linking every event to every later event would grow with the square of the record size, so
medigraph adds two chains whose transitive closure gives the full order:

* ``PRECEDES``: one patient's encounters, in start order. Clinical events reach the timeline
  through their ``DURING`` edge, and carry ``effective_start`` for direct filtering.
* ``NEXT_IN_SERIES``: one patient's events of the same kind and code (e.g. every serum
  creatinine result, or every prescription of the same drug), in time order. An event with
  several codings joins one chain per code; the edge's ``codes`` prop lists the chains it is in.

Events with the same timestamp are not ordered against each other. Negated events ("not done",
"do not give") never join a chain. All edges here are ``Kind.DERIVED`` and name the rule and the
two timestamps that justified them. Re-running rebuilds the chains from scratch.
"""

from __future__ import annotations

import itertools
from collections import defaultdict
from datetime import datetime

from .graph import Graph, Kind, Node, Provenance
from .timeutil import parse

SERIES_LABELS = (
    "Observation",
    "MedicationRequest",
    "MedicationAdministration",
    "Procedure",
    "Immunization",
    "Condition",
)
CHAIN_TYPES = ("PRECEDES", "NEXT_IN_SERIES")


def patient_of(g: Graph, node: Node) -> str | None:
    """The real (resolved) patient an event belongs to, via its patient edge."""
    for e in g.in_edges(node.id):
        src = g.node(e.src)
        if src.label == "Patient" and e.provenance.kind is Kind.ASSERTED and not src.props.get("unresolved"):
            return e.src
    return None


def _start(node: Node) -> datetime | None:
    return parse(node.props.get("effective_start"))


def _chain(g: Graph, items: list[tuple[datetime, Node]], etype: str, rule: str, scope: str) -> int:
    """Link consecutive distinct timestamps; every node at time t_i links to every node at t_{i+1}."""
    items.sort(key=lambda x: (x[0], x[1].id))
    groups: list[list[Node]] = []
    last: datetime | None = None
    for t, n in items:
        if last is None or t != last:
            groups.append([])
            last = t
        groups[-1].append(n)
    added = 0
    for a, b in itertools.pairwise(groups):
        for x in a:
            for y in b:
                if g.has_edge(x.id, etype, y.id):  # shared by another code's chain
                    edge = next(e for e in g.out_edges(x.id, etype) if e.dst == y.id)
                    if scope not in edge.props.setdefault("codes", []):
                        edge.props["codes"].append(scope)
                        edge.props["codes"].sort()  # independent of node and chain order
                    continue
                prov = Provenance(
                    Kind.DERIVED,
                    f"{x.id}@{x.props.get('effective_start')} < {y.id}@{y.props.get('effective_start')}",
                    rule=rule,
                )
                g.add_edge(x.id, etype, y.id, prov, codes=[scope])
                added += 1
    return added


def add_time_edges(g: Graph) -> dict[str, int]:
    """(Re)build ``PRECEDES`` and ``NEXT_IN_SERIES`` edges. Returns counts, including events skipped."""
    removed = g.remove_edges(lambda e: e.type in CHAIN_TYPES and e.provenance.kind is Kind.DERIVED)
    encounters: dict[str, list[tuple[datetime, Node]]] = defaultdict(list)
    series: dict[tuple[str, str, str], list[tuple[datetime, Node]]] = defaultdict(list)
    undated = negated = 0
    for n in list(g.nodes):
        if n.label != "Encounter" and n.label not in SERIES_LABELS:
            continue
        if n.props.get("unresolved"):
            continue
        pid = patient_of(g, n)
        if pid is None:
            continue
        if n.props.get("negated"):
            negated += 1
            continue
        t = _start(n)
        if t is None:
            undated += 1
            continue
        if n.label == "Encounter":
            encounters[pid].append((t, n))
            continue
        for code in sorted({e.dst for e in g.out_edges(n.id, "CODED_AS")}):
            series[(pid, n.label, code)].append((t, n))

    counts = {
        "PRECEDES": 0,
        "NEXT_IN_SERIES": 0,
        "undated_skipped": undated,
        "negated_skipped": negated,
        "replaced": removed,
    }
    for items in encounters.values():
        counts["PRECEDES"] += _chain(g, items, "PRECEDES", "encounter-start-order", "Encounter")
    for (_, label, code), items in series.items():
        counts["NEXT_IN_SERIES"] += _chain(
            g, items, "NEXT_IN_SERIES", "same-code-start-order", f"{label}:{code}"
        )
    return counts
