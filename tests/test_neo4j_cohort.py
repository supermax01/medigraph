"""Live Neo4j tests on the committed 25-patient synthetic Synthea cohort: counts, provenance, lossless
read-back, idempotent reload, schema, and the Cypher twins of medigraph.query for every patient.
Run with ``pytest -m neo4j``."""

from __future__ import annotations

import pytest

from medigraph import cypher_queries as cq
from medigraph import neo4j_io, query
from medigraph.neo4j_io import read_back, run_read

pytestmark = pytest.mark.neo4j


@pytest.fixture(scope="module")
def g(cohort):
    return cohort.graph


@pytest.fixture(scope="module")
def driver(neo4j_driver, g):
    """The database cleared, then the cohort graph loaded once for this module."""
    neo4j_io.wipe(neo4j_driver)
    summary = neo4j_io.load(neo4j_driver, g)
    assert summary["nodes_created"] == g.stats()["nodes"]
    assert summary["relationships_created"] == g.stats()["edges"]
    return neo4j_driver


def test_counts_by_label_and_type_equal_stats(driver, g) -> None:
    labels = run_read(
        driver, "MATCH (n:Entity) RETURN [l IN labels(n) WHERE l <> 'Entity'][0] AS label, count(*) AS n"
    )
    types = run_read(driver, "MATCH (:Entity)-[e]->(:Entity) RETURN type(e) AS type, count(*) AS n")
    stats = g.stats()
    assert dict(sorted((r["label"], r["n"]) for r in labels)) == stats["nodes_by_label"]
    assert dict(sorted((r["type"], r["n"]) for r in types)) == stats["edges_by_type"]
    assert sum(r["n"] for r in labels) == stats["nodes"] and sum(r["n"] for r in types) == stats["edges"]
    assert stats["nodes_by_label"]["Patient"] == 25


def test_every_relationship_carries_prov_kind_and_source(driver, g) -> None:
    row = run_read(
        driver,
        "MATCH ()-[e]->() RETURN count(e) AS total, "
        "count(CASE WHEN e.prov_kind IS NOT NULL AND e.prov_source IS NOT NULL AND e.prov_source <> '' "
        "THEN 1 END) AS with_provenance",
    )[0]
    assert row["total"] == g.stats()["edges"]
    assert row["with_provenance"] == row["total"]  # 100%
    kinds = run_read(driver, "MATCH ()-[e]->() RETURN e.prov_kind AS kind, count(*) AS n")
    assert dict(sorted((r["kind"], r["n"]) for r in kinds)) == g.stats()["edges_by_kind"]


def test_read_back_is_lossless(driver, g) -> None:
    assert read_back(driver).content_sha256() == g.content_sha256()


def test_second_load_changes_nothing(driver, g) -> None:
    summary = neo4j_io.load(driver, g)
    assert summary["nodes_created"] == 0 and summary["relationships_created"] == 0
    state = neo4j_io.database_state(driver)
    assert state.nodes == g.stats()["nodes"] + 1 and state.foreign_nodes == 0
    assert state.meta["graph_sha256"] == g.content_sha256()


def test_every_dated_node_has_start_ms(driver, g) -> None:
    dated = sum(1 for n in g.nodes if neo4j_io.to_epoch_ms(n.props.get("effective_start")) is not None)
    row = run_read(
        driver,
        "MATCH (n:Entity) RETURN count(n.start_ms) AS with_ms, "
        "count(CASE WHEN n.effective_start IS NOT NULL AND n.start_ms IS NULL THEN 1 END) AS missing",
    )[0]
    assert row["with_ms"] == dated and row["missing"] == 0


def test_schema_from_graph_equals_live_schema(driver, g) -> None:
    assert neo4j_io.schema(driver) == neo4j_io.schema_from_graph(g)


def _spread(items: list, k: int) -> list:
    """Up to k items spread evenly over a sorted list (deterministic)."""
    if len(items) <= k:
        return items
    step = len(items) / k
    return [items[int(i * step)] for i in range(k)]


def test_cypher_twins_equal_python_for_every_patient(driver, g) -> None:
    pids = query.patients(g)
    assert len(pids) == 25
    mismatches: list[str] = []
    compared = rows = 0

    def same(name: str, py: list, cy: list) -> None:
        nonlocal compared, rows
        compared += 1
        rows += len(py)
        if py != cy:
            mismatches.append(f"{name}: python {len(py)} rows, cypher {len(cy)} rows")

    for pid in pids:
        same(f"timeline {pid}", query.timeline(g, pid), cq.timeline(driver, pid))
        same(f"events {pid}", query.events(g, pid), cq.events(driver, pid))
        for label in ("Condition", "Observation", "MedicationRequest", "Organization"):
            same(
                f"events {pid} {label}",
                query.events(g, pid, label=label),
                cq.events(driver, pid, label=label),
            )
        visits = query.timeline(g, pid)
        after, before = visits[len(visits) // 4].start, visits[3 * len(visits) // 4].start
        same(
            f"events {pid} window",
            query.events(g, pid, after=after, before=before),
            cq.events(driver, pid, after=after, before=before),
        )
        same(
            f"events {pid} before 2020",
            query.events(g, pid, label="Observation", before="2020"),
            cq.events(driver, pid, label="Observation", before="2020"),
        )
        codes = sorted({c for e in query.events(g, pid, label="Observation") for c in e.codes})
        drugs = sorted({c for e in query.events(g, pid, label="MedicationRequest") for c in e.codes})
        for code in _spread(codes, 8) + _spread(drugs, 3):
            same(f"series {pid} {code}", query.series(g, pid, code), cq.series(driver, pid, code))
        if codes:
            same(
                f"series {pid} {codes[0]} Observation",
                query.series(g, pid, codes[0], label="Observation"),
                cq.series(driver, pid, codes[0], label="Observation"),
            )
        for cond in _spread(query.events(g, pid, label="Condition"), 3):
            same(
                f"started_after {pid} {cond.id}",
                query.started_after(g, pid, cond.id),
                cq.started_after(driver, pid, cond.id),
            )
        for visit in _spread(visits, 2):
            same(
                f"started_after {pid} {visit.id} Observation",
                query.started_after(g, pid, visit.id, label="Observation"),
                cq.started_after(driver, pid, visit.id, label="Observation"),
            )
    assert not mismatches, mismatches[:10]
    assert compared > 25 * 10 and rows > 10_000  # the comparison is not vacuous


def test_started_after_errors_match(driver, g) -> None:
    from medigraph.graph import GraphError

    pid = query.patients(g)[0]
    with pytest.raises(GraphError, match="no node"):
        query.started_after(g, pid, "Condition/does-not-exist")
    with pytest.raises(GraphError, match="no node"):
        cq.started_after(driver, pid, "Condition/does-not-exist")
    undated = next(n for n in g.nodes if n.label == "Organization")
    with pytest.raises(GraphError, match="no usable start time"):
        query.started_after(g, pid, undated.id)
    with pytest.raises(GraphError, match="no usable start time"):
        cq.started_after(driver, pid, undated.id)
    with pytest.raises(ValueError, match="cannot parse after"):
        cq.events(driver, pid, after="yesterday")
