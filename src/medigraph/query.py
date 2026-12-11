"""Deterministic traversals over a medigraph Graph, in plain Python.

These are the reference answers for common clinical graph questions. The Cypher layer
(planned) has to agree with them. Results are always oldest first, ties broken by id,
undated events last.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .fhir import EVENT_EDGE_TYPES
from .graph import Graph, GraphError, Node
from .timeutil import parse


@dataclass(frozen=True)
class Event:
    id: str
    label: str
    start: str | None
    display: str | None
    codes: tuple[str, ...]
    value: Any = None
    unit: str | None = None
    negated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v not in (None, (), False)}


def patients(g: Graph) -> list[str]:
    """Resolved patients only; stubs for unresolved patient references are left out."""
    return sorted(n.id for n in g.nodes_by_label("Patient") if not n.props.get("unresolved"))


def codes_of(g: Graph, node_id: str) -> tuple[str, ...]:
    return tuple(sorted({e.dst for e in g.out_edges(node_id, "CODED_AS")}))


def _event(g: Graph, n: Node) -> Event:
    return Event(
        id=n.id,
        label=n.label,
        start=n.props.get("effective_start"),
        display=n.props.get("display"),
        codes=codes_of(g, n.id),
        value=n.props.get("value"),
        unit=n.props.get("unit"),
        negated=bool(n.props.get("negated")),
    )


_LAST = datetime.max.replace(tzinfo=UTC)


def _sort_key(e: Event) -> tuple[datetime, str]:
    return (parse(e.start) or _LAST, e.id)


def _bound(name: str, value: str | None) -> datetime | None:
    if value is None or value == "":
        return None
    t = parse(value)
    if t is None:
        raise ValueError(
            f"cannot parse {name}={value!r}; use YYYY, YYYY-MM, YYYY-MM-DD or a FHIR dateTime"
            " (YYYY-MM-DDThh:mm:ss, optional .fraction and Z or +hh:mm)"
        )
    return t


def events(
    g: Graph,
    patient_id: str,
    *,
    label: str | None = None,
    code: str | None = None,
    after: str | None = None,
    before: str | None = None,
    include_negated: bool = False,
) -> list[Event]:
    """A patient's events, optionally filtered by label, concept id, and time window (exclusive).

    An event is a node the patient reaches by one of ``fhir.EVENT_EDGE_TYPES`` (HAS_ENCOUNTER,
    PRESCRIBED, ... and their NOT_ twins); other out-edges, such as PERFORMED_BY to the patient's
    managingOrganization, are not events. Events that did not happen ("not done", "do not give") are
    left out unless ``include_negated``. With a time window, undated events are left out because they
    cannot be placed in it.
    """
    t_after, t_before = _bound("after", after), _bound("before", before)
    seen: set[str] = set()
    out = []
    for e in g.out_edges(patient_id):
        if e.type not in EVENT_EDGE_TYPES:
            continue
        n = g.node(e.dst)
        if n.id in seen:
            continue
        seen.add(n.id)
        if label and n.label != label:
            continue
        if n.props.get("negated") and not include_negated:
            continue
        if code and code not in codes_of(g, n.id):
            continue
        t = parse(n.props.get("effective_start"))
        if t_after and (t is None or t <= t_after):
            continue
        if t_before and (t is None or t >= t_before):
            continue
        out.append(_event(g, n))
    return sorted(out, key=_sort_key)


def timeline(g: Graph, patient_id: str) -> list[Event]:
    """Encounters in time order."""
    return events(g, patient_id, label="Encounter")


def series(g: Graph, patient_id: str, code: str, *, label: str | None = None) -> list[Event]:
    """Every event coded with ``code`` (optionally one label), oldest first.

    The NEXT_IN_SERIES chain links the same events for graph traversal; the answer here does
    not depend on whether time edges were built.
    """
    return events(g, patient_id, code=code, label=label)


def started_after(
    g: Graph, patient_id: str, anchor_id: str, *, label: str = "MedicationRequest"
) -> list[Event]:
    """Events of ``label`` that start strictly after the anchor event started."""
    anchor = g.node(anchor_id)
    start = anchor.props.get("effective_start")
    if parse(start) is None:
        raise GraphError(f"anchor {anchor_id!r} has no usable start time, so nothing can be placed after it")
    return events(g, patient_id, label=label, after=start)


def explain(g: Graph, node_id: str) -> list[dict[str, Any]]:
    """Every edge touching a node, with its provenance: the 'why is this here' view."""
    g.node(node_id)  # raises a clear error for an unknown id
    rows = []
    for e in g.out_edges(node_id) + g.in_edges(node_id):
        rows.append({"edge": f"({e.src})-[{e.type}]->({e.dst})", **e.provenance.to_dict()})
    return rows
