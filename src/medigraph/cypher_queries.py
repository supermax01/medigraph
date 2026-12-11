"""Cypher twins of the built-in traversals in :mod:`medigraph.query`, for a graph loaded by
:mod:`medigraph.neo4j_io`.

Each function returns the same :class:`~medigraph.query.Event` list as its Python twin for the same
graph: same filters, same order (oldest first on ``start_ms``, ties broken by id, undated events
last). The ``-m neo4j`` tests check that for every patient of the synthetic cohort.

One documented difference: Cypher compares times in whole milliseconds (``start_ms``), Python in
microseconds. FHIR times with sub-millisecond digits could order or filter differently; Synthea
writes whole seconds.
"""

from __future__ import annotations

import json
from typing import Any

from .fhir import EVENT_EDGE_TYPES
from .graph import GraphError
from .neo4j_io import ENTITY, run_read, to_epoch_ms
from .query import Event, _bound

# $label / $code / $after_ms / $before_ms are null when not filtering. The label check compares the
# node's medigraph label (not :Entity), as query.events compares Node.label. $event_types is
# fhir.EVENT_EDGE_TYPES: as in query.events, only patient-to-event edges count (not PERFORMED_BY).
EVENTS_CYPHER = f"""
MATCH (p:{ENTITY} {{id: $patient}})-[r]->(n:{ENTITY})
WHERE type(r) IN $event_types
WITH DISTINCT n, [l IN labels(n) WHERE l <> '{ENTITY}'][0] AS label
WHERE ($label IS NULL OR label = $label)
  AND ($include_negated OR coalesce(n.negated, false) = false)
  AND ($code IS NULL OR EXISTS {{ MATCH (n)-[:CODED_AS]->(:{ENTITY} {{id: $code}}) }})
  AND ($after_ms IS NULL OR n.start_ms > $after_ms)
  AND ($before_ms IS NULL OR n.start_ms < $before_ms)
RETURN n.id AS id, label, n.effective_start AS start, n.display AS display,
       [(n)-[:CODED_AS]->(c) | c.id] AS codes, n.value AS value, n.value_json AS value_json,
       n.unit AS unit, coalesce(n.negated, false) AS negated
ORDER BY n.start_ms IS NULL, n.start_ms, n.id
""".strip()

ANCHOR_CYPHER = f"MATCH (a:{ENTITY} {{id: $anchor}}) RETURN a.start_ms AS start_ms"


def _event(r: dict[str, Any]) -> Event:
    value = r["value"]
    if value is None and r["value_json"] is not None:
        value = json.loads(r["value_json"])
    return Event(
        id=r["id"],
        label=r["label"],
        start=r["start"],
        display=r["display"],
        codes=tuple(sorted(set(r["codes"]))),
        value=value,
        unit=r["unit"],
        negated=bool(r["negated"]),
    )


def _events_ms(
    driver: Any,
    patient_id: str,
    *,
    label: str | None,
    code: str | None,
    after_ms: int | None,
    before_ms: int | None,
    include_negated: bool,
    timeout_s: float,
) -> list[Event]:
    params = {
        "patient": patient_id,
        "label": label or None,
        "code": code or None,
        "after_ms": after_ms,
        "before_ms": before_ms,
        "include_negated": include_negated,
        "event_types": sorted(EVENT_EDGE_TYPES),
    }
    return [_event(r) for r in run_read(driver, EVENTS_CYPHER, params, timeout_s=timeout_s, quiet=True)]


def _ms(name: str, value: str | None) -> int | None:
    t = _bound(name, value)  # same parsing and error message as query.events
    return None if t is None else to_epoch_ms(value)


def events(
    driver: Any,
    patient_id: str,
    *,
    label: str | None = None,
    code: str | None = None,
    after: str | None = None,
    before: str | None = None,
    include_negated: bool = False,
    timeout_s: float = 10.0,
) -> list[Event]:
    """Twin of :func:`medigraph.query.events`."""
    return _events_ms(
        driver,
        patient_id,
        label=label,
        code=code,
        after_ms=_ms("after", after),
        before_ms=_ms("before", before),
        include_negated=include_negated,
        timeout_s=timeout_s,
    )


def timeline(driver: Any, patient_id: str, *, timeout_s: float = 10.0) -> list[Event]:
    """Twin of :func:`medigraph.query.timeline`: encounters in time order."""
    return events(driver, patient_id, label="Encounter", timeout_s=timeout_s)


def series(
    driver: Any, patient_id: str, code: str, *, label: str | None = None, timeout_s: float = 10.0
) -> list[Event]:
    """Twin of :func:`medigraph.query.series`: every event coded with ``code``, oldest first."""
    return events(driver, patient_id, code=code, label=label, timeout_s=timeout_s)


def started_after(
    driver: Any,
    patient_id: str,
    anchor_id: str,
    *,
    label: str = "MedicationRequest",
    timeout_s: float = 10.0,
) -> list[Event]:
    """Twin of :func:`medigraph.query.started_after`: ``label`` events strictly after the anchor."""
    rows = run_read(driver, ANCHOR_CYPHER, {"anchor": anchor_id}, timeout_s=timeout_s, quiet=True)
    if not rows:
        raise GraphError(f"no node {anchor_id!r}")
    start_ms = rows[0]["start_ms"]
    if start_ms is None:
        raise GraphError(f"anchor {anchor_id!r} has no usable start time, so nothing can be placed after it")
    return _events_ms(
        driver,
        patient_id,
        label=label,
        code=None,
        after_ms=start_ms,
        before_ms=None,
        include_negated=False,
        timeout_s=timeout_s,
    )
