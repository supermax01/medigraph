"""Live Neo4j tests on the small synthetic fixture graph: lossless read-back, idempotent reload, read-only
queries, EXPLAIN notifications, refusals, schema and the CLI. Run with ``pytest -m neo4j``."""

from __future__ import annotations

import copy
import json
import subprocess
import sys

import pytest

from medigraph import cli, neo4j_io, query
from medigraph import cypher_queries as cq
from medigraph.fhir import build_graph
from medigraph.graph import Graph, Kind
from medigraph.neo4j_io import Neo4jIOError, read_back, run_read
from medigraph.temporal import add_time_edges
from tests.conftest import FIX, NEO4J_TEST_LOCK, PAT, neo4j_settings

pytestmark = pytest.mark.neo4j


@pytest.fixture(scope="module")
def g() -> Graph:
    bundles = [json.loads((FIX / f).read_text()) for f in ("patient_small.json", "practitioners_small.json")]
    graph, _ = build_graph(bundles)
    graph.meta["time_edges"] = add_time_edges(graph)
    return graph


@pytest.fixture(scope="module")
def driver(neo4j_driver, g):
    """The database cleared, then the fixture graph loaded once for this module."""
    neo4j_io.wipe(neo4j_driver)
    summary = neo4j_io.load(neo4j_driver, g)
    assert summary["nodes_created"] == g.stats()["nodes"]
    assert summary["relationships_created"] == g.stats()["edges"]
    return neo4j_driver


def _counts(driver) -> tuple[dict[str, int], dict[str, int]]:
    labels = run_read(
        driver, "MATCH (n:Entity) RETURN [l IN labels(n) WHERE l <> 'Entity'][0] AS label, count(*) AS n"
    )
    types = run_read(driver, "MATCH (:Entity)-[e]->(:Entity) RETURN type(e) AS type, count(*) AS n")
    return (
        dict(sorted((r["label"], r["n"]) for r in labels)),
        dict(sorted((r["type"], r["n"]) for r in types)),
    )


def _write(driver, cypher: str) -> None:
    with driver.session() as s:
        s.execute_write(lambda tx: tx.run(cypher).consume())


def test_read_back_equals_original(driver, g) -> None:
    back = read_back(driver)
    assert back.content_sha256() == g.content_sha256()
    assert back.meta == g.meta
    assert sorted(back.to_dict()["nodes"], key=lambda n: n["id"]) == sorted(
        g.to_dict()["nodes"], key=lambda n: n["id"]
    )
    key = lambda e: (e["src"], e["type"], e["dst"])  # noqa: E731
    assert sorted(back.to_dict()["edges"], key=key) == sorted(g.to_dict()["edges"], key=key)


def test_counts_equal_stats(driver, g) -> None:
    labels, types = _counts(driver)
    assert labels == g.stats()["nodes_by_label"]
    assert types == g.stats()["edges_by_type"]
    state = neo4j_io.database_state(driver)
    assert state.nodes == g.stats()["nodes"] + 1 and state.meta_nodes == 1 and state.foreign_nodes == 0
    assert state.meta["graph_sha256"] == g.content_sha256() and state.meta["load_complete"] is True


def test_second_load_changes_nothing(driver, g) -> None:
    before = read_back(driver).content_sha256()
    summary = neo4j_io.load(driver, g)
    assert summary["nodes_created"] == 0 and summary["relationships_created"] == 0
    assert summary["wiped_nodes"] == 0
    assert read_back(driver).content_sha256() == before == g.content_sha256()
    assert _counts(driver) == (g.stats()["nodes_by_label"], g.stats()["edges_by_type"])


def test_every_relationship_has_provenance(driver, g) -> None:
    rows = run_read(
        driver,
        "MATCH ()-[e]->() RETURN count(e) AS total, "
        "count(CASE WHEN e.prov_kind IS NULL OR e.prov_source IS NULL OR e.prov_source = '' THEN 1 END) "
        "AS missing, collect(DISTINCT e.prov_kind) AS kinds",
    )[0]
    assert rows["total"] == g.stats()["edges"] and rows["missing"] == 0
    assert set(rows["kinds"]) <= {k.value for k in Kind}


def test_start_ms_is_stored_for_dated_nodes(driver, g) -> None:
    stored = {
        r["id"]: r["ms"] for r in run_read(driver, "MATCH (n:Entity) RETURN n.id AS id, n.start_ms AS ms")
    }
    for n in g.nodes:
        assert stored[n.id] == neo4j_io.to_epoch_ms(n.props.get("effective_start")), n.id


def test_run_read_rejects_writes(driver, g) -> None:
    neo4j = pytest.importorskip("neo4j")
    with pytest.raises(neo4j.exceptions.ClientError) as info:
        run_read(driver, "CREATE (n:Entity {id: 'evil'}) RETURN n")
    assert "AccessMode" in (info.value.code or "")
    with pytest.raises(neo4j.exceptions.ClientError):
        run_read(driver, "MATCH (n:Entity) DETACH DELETE n")
    assert run_read(driver, "MATCH (n:Entity {id: 'evil'}) RETURN count(n) AS n")[0]["n"] == 0
    assert _counts(driver)[0] == g.stats()["nodes_by_label"]


def test_run_read_times_out(driver) -> None:
    neo4j = pytest.importorskip("neo4j")
    with pytest.raises(neo4j.exceptions.ClientError) as info:
        run_read(driver, "UNWIND range(1, 1000000000) AS x RETURN sum(x) AS s", timeout_s=0.5)
    assert "TransactionTimedOut" in (info.value.code or "")


def test_run_read_returns_rows(driver) -> None:
    rows = run_read(driver, "MATCH (p:Patient) RETURN p.id AS id ORDER BY id")
    assert rows == [{"id": "Patient/00000000-0000-4000-8000-000000000001"}]


def test_explain_reports_an_unknown_label(driver) -> None:
    notes = neo4j_io.explain(driver, "MATCH (n:NoSuchLabelXyz) RETURN n")
    hits = [n for n in notes if n["gql_status"] == "01N50"]
    assert hits and "NoSuchLabelXyz" in hits[0]["description"]
    assert hits[0]["severity"] == "WARNING"
    assert hits[0]["position"] == {"line": 1, "column": 10, "offset": 9}  # in the query as passed
    assert not [
        n for n in neo4j_io.explain(driver, "MATCH (n:Encounter) RETURN n") if n["gql_status"] == "01N50"
    ]
    # EXPLAIN plans the query without running it
    neo4j_io.explain(driver, "MATCH (n:Entity) DETACH DELETE n")
    assert neo4j_io.database_state(driver).medigraph_nodes > 0
    with pytest.raises(ValueError):
        neo4j_io.explain(driver, "EXPLAIN MATCH (n) RETURN n")


def test_explain_reports_unknown_relationship_type_and_property(driver) -> None:
    codes = {
        n["gql_status"] for n in neo4j_io.explain(driver, "MATCH (a:Encounter)-[:NO_SUCH_TYPE]->(b) RETURN b")
    }
    assert "01N51" in codes  # relationship type does not exist
    codes = {
        n["gql_status"] for n in neo4j_io.explain(driver, "MATCH (a:Encounter) RETURN a.no_such_property")
    }
    assert "01N52" in codes  # property key does not exist


def test_wipe_refuses_on_foreign_data(driver, g, tmp_path, monkeypatch, capsys) -> None:
    _write(driver, "CREATE (:ForeignThing {owner: 'someone else'})")
    try:
        with pytest.raises(Neo4jIOError, match="did not load"):
            neo4j_io.load(driver, g, wipe_first=True)
        with pytest.raises(Neo4jIOError, match="did not load"):
            neo4j_io.load(driver, g)
        with pytest.raises(Neo4jIOError, match="did not load"):
            neo4j_io.wipe(driver)
        with pytest.raises(Neo4jIOError):
            read_back(driver)
        # the CLI says so too, with exit code 2
        path = tmp_path / "fixture-graph.json"
        g.write_json(path)
        settings = neo4j_settings()
        monkeypatch.setenv("MEDIGRAPH_TEST_NEO4J_PASSWORD", settings.password)
        args = ["neo4j", "load", str(path), "--wipe", "--uri", settings.uri, "--user", settings.user]
        args += ["--password-env", "MEDIGRAPH_TEST_NEO4J_PASSWORD", "--env-file", str(tmp_path / "none")]
        assert cli.main(args) == 2
        assert "did not load" in capsys.readouterr().err
        # nothing was deleted: neither the foreign node nor the medigraph graph
        assert run_read(driver, "MATCH (n:ForeignThing) RETURN count(n) AS n")[0]["n"] == 1
        assert _counts(driver)[0] == g.stats()["nodes_by_label"]
    finally:
        _write(driver, "MATCH (n:ForeignThing) DELETE n")
    assert read_back(driver).content_sha256() == g.content_sha256()


def test_a_different_graph_needs_wipe(driver, g) -> None:
    other = Graph.from_dict(g.to_dict())
    other.add_node("Concept/TEST|1", "Concept", system="TEST", code="1", display="added for this test")
    with pytest.raises(Neo4jIOError, match="different medigraph graph"):
        neo4j_io.load(driver, other)
    assert read_back(driver).content_sha256() == g.content_sha256()  # untouched
    summary = neo4j_io.load(driver, other, wipe_first=True)
    assert summary["wiped_nodes"] == g.stats()["nodes"] + 1
    assert read_back(driver).content_sha256() == other.content_sha256()
    neo4j_io.load(driver, g, wipe_first=True)  # restore for the tests below
    assert read_back(driver).content_sha256() == g.content_sha256()


def test_read_back_refuses_an_unfinished_load(driver, g) -> None:
    _write(driver, "MATCH (m:MedigraphMeta) SET m.load_complete = false")
    try:
        with pytest.raises(Neo4jIOError, match="did not finish"):
            read_back(driver)
        summary = neo4j_io.load(driver, g)  # same graph: finishing the load is allowed
        assert summary["nodes_created"] == 0
    finally:
        _write(driver, "MATCH (m:MedigraphMeta) SET m.load_complete = true")
    assert read_back(driver).content_sha256() == g.content_sha256()


def test_an_interrupted_wipe_can_be_finished(driver, g) -> None:
    # wipe deletes :Entity nodes before the meta node, so a half-done wipe is still medigraph's
    _write(driver, "MATCH (n:Entity) WITH n LIMIT 10 DETACH DELETE n")
    state = neo4j_io.database_state(driver)
    assert state.is_medigraph and state.medigraph_nodes == g.stats()["nodes"] - 10
    neo4j_io.load(driver, g, wipe_first=True)
    assert read_back(driver).content_sha256() == g.content_sha256()


def test_schema_from_graph_equals_live_schema(driver, g) -> None:
    assert neo4j_io.schema(driver) == neo4j_io.schema_from_graph(g)


def test_cli_load_and_wait(driver, g, tmp_path, monkeypatch, capsys) -> None:
    path = tmp_path / "fixture-graph.json"
    g.write_json(path)
    settings = neo4j_settings()
    monkeypatch.setenv("MEDIGRAPH_TEST_NEO4J_PASSWORD", settings.password)
    common = [
        "--uri",
        settings.uri,
        "--user",
        settings.user,
        "--password-env",
        "MEDIGRAPH_TEST_NEO4J_PASSWORD",
    ]
    common += ["--env-file", str(tmp_path / "none")]
    assert cli.main(["neo4j", "load", str(path), "--wipe", *common]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["nodes"] == out["nodes_created"] == g.stats()["nodes"]
    assert out["relationships"] == out["relationships_created"] == g.stats()["edges"]
    assert out["graph_sha256"] == g.content_sha256() and out["uri"] == settings.uri
    assert settings.password not in json.dumps(out)
    assert cli.main(["neo4j", "wait", "--timeout", "30", *common]) == 0
    assert "ready_after_seconds" in json.loads(capsys.readouterr().out)
    assert read_back(driver).content_sha256() == g.content_sha256()


def test_wrong_password_is_a_clear_error(neo4j_driver, tmp_path, monkeypatch, capsys) -> None:
    settings = neo4j_settings()
    monkeypatch.setenv("MEDIGRAPH_TEST_WRONG_PASSWORD", "definitely-not-the-password")
    args = ["neo4j", "wait", "--timeout", "5", "--uri", settings.uri, "--user", settings.user]
    args += ["--password-env", "MEDIGRAPH_TEST_WRONG_PASSWORD", "--env-file", str(tmp_path / "none")]
    assert cli.main(args) == 2
    err = capsys.readouterr().err
    assert "Neo4j at" in err and "definitely-not-the-password" not in err


# ---- review regressions (M4) ---------------------------------------------------------------------
class _Stop(Exception):
    """Stands in for a crash or Ctrl-C in the middle of a wipe."""


def test_read_back_refuses_an_interrupted_wipe(driver, g, monkeypatch) -> None:
    """Review finding "read_back returns a partial graph without error after an interrupted wipe (or an
    interleaved load), because nothing checks load_complete or graph_sha256".

    A real wipe is stopped after its first delete batch. The database is still medigraph's (so the
    wipe can be finished), but read_back must refuse it: wipe marks the load unfinished first, and
    even with the flag set back to true, the half-deleted graph no longer has the recorded hash.
    """
    real_write = neo4j_io._write
    deletes = 0

    def write_then_stop(drv, cypher, params=None):
        nonlocal deletes
        if "DETACH DELETE" in cypher:
            deletes += 1
            if deletes == 2:
                raise _Stop
        return real_write(drv, cypher, params)

    try:
        with monkeypatch.context() as m:
            m.setattr(neo4j_io, "_write", write_then_stop)
            with pytest.raises(_Stop):
                neo4j_io.wipe(driver, batch_size=10)
        state = neo4j_io.database_state(driver)
        assert state.is_medigraph and state.medigraph_nodes == g.stats()["nodes"] - 10
        assert state.meta["load_complete"] is False
        with pytest.raises(Neo4jIOError, match="did not finish"):
            read_back(driver)
        # the state a wipe left before this fix: flag still true, a quarter of the nodes gone
        _write(driver, "MATCH (m:MedigraphMeta) SET m.load_complete = true")
        with pytest.raises(Neo4jIOError, match="not the one the last load recorded"):
            read_back(driver)
    finally:
        neo4j_io.load(driver, g, wipe_first=True)  # the interrupted wipe can be finished
    assert read_back(driver).content_sha256() == g.content_sha256()


def test_read_back_refuses_a_graph_changed_after_load(driver, g) -> None:
    """Review finding "read_back returns a partial graph without error after an interrupted wipe (or an
    interleaved load), because nothing checks load_complete or graph_sha256".

    A complete load whose content changed afterwards (here one property edited, which the count
    checks cannot see) must not read back as the loaded graph.
    """
    _write(driver, "MATCH (n:Encounter) WITH n ORDER BY n.id LIMIT 1 SET n.display = 'edited later'")
    try:
        state = neo4j_io.database_state(driver)
        assert state.is_medigraph and state.meta["load_complete"] is True
        with pytest.raises(Neo4jIOError, match="not the one the last load recorded"):
            read_back(driver)
    finally:
        neo4j_io.load(driver, g, wipe_first=True)
    assert read_back(driver).content_sha256() == g.content_sha256()


# (what someone else adds on top of a medigraph load, how to take it away again)
ADDED_ON_TOP = {
    "new relationship type": (
        "MATCH (a:Patient), (b:Practitioner) WITH a, b ORDER BY b.id LIMIT 1 CREATE (a)-[:REVIEWED_BY]->(b)",
        "MATCH ()-[r:REVIEWED_BY]->() DELETE r",
    ),
    "second relationship of a loaded type": (
        "MATCH (a:Patient)-[:HAS_ENCOUNTER]->(b) WITH a, b ORDER BY b.id LIMIT 1 "
        "CREATE (a)-[:HAS_ENCOUNTER {added: true}]->(b)",
        "MATCH ()-[r:HAS_ENCOUNTER {added: true}]->() DELETE r",
    ),
    "relationship from the meta node": (
        "MATCH (m:MedigraphMeta), (p:Patient) CREATE (m)-[:ABOUT]->(p)",
        "MATCH ()-[r:ABOUT]->() DELETE r",
    ),
    "Entity node with another label": (
        "CREATE (:Entity:Annotation {id: 'added-annotation'})",
        "MATCH (n:Annotation) DELETE n",
    ),
    "bare Entity node": (
        "CREATE (:Entity {id: 'added-bare-entity'})",
        "MATCH (n:Entity {id: 'added-bare-entity'}) DELETE n",
    ),
    "extra label on a loaded node": (
        "MATCH (n:Encounter) WITH n ORDER BY n.id LIMIT 1 SET n:Reviewed",
        "MATCH (n:Reviewed) REMOVE n:Reviewed",
    ),
}


@pytest.mark.parametrize("case", sorted(ADDED_ON_TOP))
def test_wipe_refuses_data_added_on_top_of_a_load(driver, g, case) -> None:
    """Review finding "Docs say the loader 'never deletes other data', but wipe deletes extra
    relationships, properties and :Entity nodes that other users added".

    Each of these passed the old check (one meta node, every node :Entity) and was deleted by --wipe.
    Now load, wipe and read_back refuse, and nothing is deleted. (Property edits are still not
    visible to the check; docs/neo4j.md says so, and read_back refuses them by hash.)
    """
    add, remove = ADDED_ON_TOP[case]
    _write(driver, add)
    try:
        state = neo4j_io.database_state(driver)
        assert state.meta_nodes == 1 and state.foreign_nodes == 0 and state.surplus, state
        attempts = {
            "wipe": lambda: neo4j_io.wipe(driver),
            "load --wipe": lambda: neo4j_io.load(driver, g, wipe_first=True),
            "load": lambda: neo4j_io.load(driver, g),
        }
        for name, attempt in attempts.items():
            with pytest.raises(Neo4jIOError, match="did not load"):
                attempt()
            assert neo4j_io.database_state(driver) == state, name  # nothing deleted or written
        with pytest.raises(Neo4jIOError, match="no complete medigraph load"):
            read_back(driver)
    finally:
        _write(driver, remove)
    assert read_back(driver).content_sha256() == g.content_sha256()


NEGATED_MR = "00000000-0000-4000-8000-000000000090"
NEGATED_PROC = "00000000-0000-4000-8000-000000000091"


def _graph_with_negated_events() -> Graph:
    """The fixture plus a lisinopril order marked doNotPerform and a CT scan with status not-done."""
    bundles = [json.loads((FIX / f).read_text()) for f in ("patient_small.json", "practitioners_small.json")]
    entries = bundles[0]["entry"]
    by_id = {e["resource"]["id"]: e["resource"] for e in entries}
    mr = copy.deepcopy(by_id["00000000-0000-4000-8000-000000000030"])
    mr.update(id=NEGATED_MR, doNotPerform=True, authoredOn="2023-06-01T09:00:00-04:00")
    proc = copy.deepcopy(by_id["00000000-0000-4000-8000-000000000060"])
    proc.update(id=NEGATED_PROC, status="not-done")
    proc["performedPeriod"] = {"start": "2023-07-01T15:00:00-04:00", "end": "2023-07-01T15:30:00-04:00"}
    for res in (mr, proc):
        entries.append(
            {
                "fullUrl": f"urn:uuid:{res['id']}",
                "resource": res,
                "request": {"method": "POST", "url": res["resourceType"]},
            }
        )
    graph, report = build_graph(bundles)
    assert dict(report.resources_negated) == {"MedicationRequest": 1, "Procedure": 1}
    graph.meta["time_edges"] = add_time_edges(graph)
    return graph


def test_negated_filter_matches_python(driver, g) -> None:
    """Review finding "The negated-event filter in the Cypher twins is never checked against Python:
    neither test graph has a negated node".

    A graph with two negated events (doNotPerform, status not-done) is loaded, and every twin is
    compared with query.py with include_negated False and True. The negated events must show up
    only with include_negated=True, so a broken or missing negation clause fails here.
    """
    neg = _graph_with_negated_events()
    negated = {n.id for n in neg.nodes if n.props.get("negated")}
    assert negated == {f"MedicationRequest/{NEGATED_MR}", f"Procedure/{NEGATED_PROC}"}
    (lisinopril,) = query.codes_of(neg, f"MedicationRequest/{NEGATED_MR}")
    first_visit = query.timeline(neg, PAT)[0].id
    try:
        neo4j_io.load(driver, neg, wipe_first=True)
        for include in (False, True):
            for label in (None, "MedicationRequest", "Procedure"):
                py = query.events(neg, PAT, label=label, include_negated=include)
                assert cq.events(driver, PAT, label=label, include_negated=include) == py, (label, include)
                shown = {e.id for e in py if e.negated}
                expected = {i for i in negated if label is None or i.startswith(label)} if include else set()
                assert shown == expected, (label, include)
            py = query.events(neg, PAT, code=lisinopril, after="2022", include_negated=include)
            assert cq.events(driver, PAT, code=lisinopril, after="2022", include_negated=include) == py
        # series and started_after leave negated events out, in Python and in Cypher
        assert cq.series(driver, PAT, lisinopril) == query.series(neg, PAT, lisinopril)
        assert all(not e.negated for e in query.series(neg, PAT, lisinopril))
        for label in ("MedicationRequest", "Procedure"):
            py = query.started_after(neg, PAT, first_visit, label=label)
            assert cq.started_after(driver, PAT, first_visit, label=label) == py
            assert py and not negated & {e.id for e in py}
    finally:
        neo4j_io.load(driver, g, wipe_first=True)
    assert read_back(driver).content_sha256() == g.content_sha256()


def test_session_holds_the_neo4j_test_lock(neo4j_driver) -> None:
    """Review findings "The -m neo4j tests share one database with no lock, so concurrent runs fail
    spuriously and wipe each other's loads" and "Concurrent local `-m neo4j` runs share one database
    and break each other, with nothing to stop or flag it".

    While this session uses the database, another process cannot take .cache/neo4j-tests.lock, so a
    second -m neo4j session would wait instead of wiping this one's loads.
    """
    pytest.importorskip("fcntl")
    code = (
        "import fcntl, sys\n"
        "f = open(sys.argv[1], 'a+')\n"
        "try:\n"
        "    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "except BlockingIOError:\n"
        "    sys.exit(3)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code, str(NEO4J_TEST_LOCK)], capture_output=True, text=True)
    assert proc.returncode == 3, (proc.returncode, proc.stderr)
