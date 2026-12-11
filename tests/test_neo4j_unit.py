"""Neo4j loader pieces that need no server: batches, flattening, names, times, schema, CLI errors, and
the MEDIGRAPH_REQUIRE_NEO4J skip-to-failure hook. Runs in the default CI job (no neo4j extra there)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import types
from collections import Counter

import pytest

from medigraph import cli, neo4j_io
from medigraph.graph import Graph, Kind, Provenance
from medigraph.neo4j_io import (
    BATCH_SIZE,
    Neo4jIOError,
    check_label,
    check_type,
    edge_batches,
    edge_cypher,
    flatten_edge,
    flatten_node,
    node_batches,
    node_cypher,
    read_env_file,
    resolve_settings,
    schema_from_graph,
    storable,
    to_epoch_ms,
    unflatten_edge_props,
    unflatten_node_props,
)
from tests.conftest import ROOT

pytest_plugins = ("pytester",)

INJECTION_LABELS = [
    "Encounter` DETACH DELETE n //",
    "Encounter:Admin",
    "Encounter {id: 1}",
    "Encounter\n",
    "encounter",
    "Encounter1",
    "Enc_ounter",
    "",
    "Entity",  # reserved: every node has it already
    "MedigraphMeta",  # reserved for the load record
]
INJECTION_TYPES = [
    "HAS_X]->() DETACH DELETE n //",
    "HAS_X|DURING",
    "has_x",
    "HAS-X",
    "HAS_X\n",
    "HAS_X1",
    "",
    "_HAS",
]


def _weird_graph() -> Graph:
    """Every property shape the flattening has to handle, plus Cypher-looking strings."""
    g = Graph()
    g.add_node(
        "Thing/1",
        "Thing",
        text="x'}) DETACH DELETE n //",
        nested={"a": [1, {"b": None}], "c": "ü"},
        list_of_maps=[{"k": 1}, {"k": 2}],
        mixed=[1, "x"],
        with_none=[1, None],
        ints_and_floats=[1, 2.5],
        bool_and_int=[True, 1],
        nested_lists=[["a"], ["b"]],
        big=2**70,
        smallest=-(2**63),
        floats=[1.5, 2.0],
        bools=[True, False],
        empty=[],
        flag=False,
        effective_start="2024-03-01T10:00:00+02:00",
        effective_end="2024",
    )
    g.add_node("Thing/2", "Thing", effective_start="not a date")
    g.add_node("Other/x'}) DETACH DELETE n //", "Other", value=1)
    g.add_edge("Thing/1", "LINKS_TO", "Thing/2", Provenance(Kind.DERIVED, "Thing/1 < Thing/2", rule="r1"))
    g.add_edge(
        "Thing/2",
        "LINKS_TO",
        "Other/x'}) DETACH DELETE n //",
        Provenance(Kind.ASSERTED, "Thing/2", path="Thing.link"),
        codes=["a", "b"],
        weights={"w": [1, 2]},
    )
    return g


def _neo4j_property_ok(v: object) -> bool:
    """An independent restatement of what Neo4j 5 stores as a property value."""
    if type(v) in (str, bool, float):
        return True
    if type(v) is int:
        return -(2**63) <= v < 2**63
    if type(v) is list:
        kinds = {type(x) for x in v}
        return len(kinds) <= 1 and kinds <= {str, bool, int, float} and all(_neo4j_property_ok(x) for x in v)
    return False


# ---- names ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("label", ["Encounter", "Concept", "MedicationRequest", "Note", "X"])
def test_good_labels_pass(label: str) -> None:
    assert check_label(label) == label
    assert f"SET n:{label}," in node_cypher(label)


@pytest.mark.parametrize("label", INJECTION_LABELS)
def test_bad_labels_are_rejected(label: str) -> None:
    with pytest.raises(Neo4jIOError):
        check_label(label)
    with pytest.raises(Neo4jIOError):
        node_cypher(label)


@pytest.mark.parametrize("rel_type", ["HAS_ENCOUNTER", "CODED_AS", "DURING", "NEXT_IN_SERIES"])
def test_good_types_pass(rel_type: str) -> None:
    assert check_type(rel_type) == rel_type
    assert f"-[e:{rel_type}]->" in edge_cypher(rel_type)


@pytest.mark.parametrize("rel_type", INJECTION_TYPES)
def test_bad_types_are_rejected(rel_type: str) -> None:
    with pytest.raises(Neo4jIOError):
        check_type(rel_type)
    with pytest.raises(Neo4jIOError):
        edge_cypher(rel_type)


class _NoDriver:
    """Fails the test if the loader touches the database at all."""

    def __getattr__(self, name: str):
        raise AssertionError(f"the driver was used ({name}) before the graph was checked")


@pytest.mark.parametrize("label", INJECTION_LABELS[:3])
def test_injected_label_fails_before_anything_is_written(label: str) -> None:
    g = Graph()
    g.add_node("A/1", label)
    with pytest.raises(Neo4jIOError):
        list(node_batches(g))
    with pytest.raises(Neo4jIOError):
        neo4j_io.load(_NoDriver(), g)


@pytest.mark.parametrize("rel_type", INJECTION_TYPES[:2])
def test_injected_type_fails_before_anything_is_written(rel_type: str) -> None:
    g = Graph()
    g.add_node("A/1", "Thing")
    g.add_node("A/2", "Thing")
    g.add_edge("A/1", rel_type, "A/2", Provenance(Kind.ASSERTED, "A/1"))
    with pytest.raises(Neo4jIOError):
        list(edge_batches(g))
    with pytest.raises(Neo4jIOError):
        neo4j_io.load(_NoDriver(), g)


def test_values_travel_only_as_parameters() -> None:
    g = _weird_graph()
    for cypher, rows in [*node_batches(g), *edge_batches(g)]:
        assert "DETACH DELETE" not in cypher and "'}" not in cypher, cypher
        assert "$rows" in cypher
        assert rows
    texts = {cypher for cypher, _ in node_batches(g)}
    assert texts == {node_cypher("Thing"), node_cypher("Other")}


# ---- values --------------------------------------------------------------------------------------
def test_storable_matches_neo4j_rules() -> None:
    for v in ["x", "", 0, -(2**63), 2**63 - 1, 1.5, True, [], ["a"], [1, 2], [1.0], [True]]:
        assert storable(v) and _neo4j_property_ok(v), v
    for v in [None, 2**63, -(2**63) - 1, {"a": 1}, [1, "x"], [1, 2.5], [True, 1], [None], [[1]], (1, 2), {1}]:
        assert not storable(v) and not _neo4j_property_ok(v), v


def _all_rows(g: Graph):
    for _, rows in node_batches(g):
        yield from (("node", r) for r in rows)
    for _, rows in edge_batches(g):
        yield from (("edge", r) for r in rows)


@pytest.mark.parametrize("which", ["fixture", "weird"])
def test_every_emitted_value_is_storable(which: str, graph: Graph) -> None:
    g = graph if which == "fixture" else _weird_graph()
    for kind, row in _all_rows(g):
        if kind == "node":
            assert type(row["id"]) is str
        else:
            assert type(row["src"]) is str and type(row["dst"]) is str
        for k, v in row["props"].items():
            assert type(k) is str and _neo4j_property_ok(v), (kind, row.get("id"), k, v)


def test_every_emitted_cohort_value_is_storable(cohort) -> None:
    bad = [(row.get("id") or row["src"], k) for _, row in _all_rows(cohort.graph)
           for k, v in row["props"].items() if not _neo4j_property_ok(v)]  # fmt: skip
    assert not bad, bad[:10]


def _check_batch_totals(g: Graph) -> None:
    stats = g.stats()
    by_label: Counter[str] = Counter()
    for cypher, rows in node_batches(g):
        assert 0 < len(rows) <= BATCH_SIZE
        labels = {g.node(r["id"]).label for r in rows}
        assert len(labels) == 1 and cypher == node_cypher(labels.pop())
        by_label[g.node(rows[0]["id"]).label] += len(rows)
    by_type: Counter[str] = Counter()
    for cypher, rows in edge_batches(g):
        assert 0 < len(rows) <= BATCH_SIZE
        rel_type = cypher.split("-[e:")[1].split("]")[0]
        assert cypher == edge_cypher(rel_type)
        assert all(g.has_edge(r["src"], rel_type, r["dst"]) for r in rows)
        by_type[rel_type] += len(rows)
    assert dict(sorted(by_label.items())) == stats["nodes_by_label"]
    assert dict(sorted(by_type.items())) == stats["edges_by_type"]
    assert sum(by_label.values()) == stats["nodes"] and sum(by_type.values()) == stats["edges"]


def test_batch_totals_equal_stats_fixture(graph: Graph) -> None:
    _check_batch_totals(graph)
    _check_batch_totals(_weird_graph())


def test_batch_totals_equal_stats_cohort(cohort) -> None:
    _check_batch_totals(cohort.graph)
    obs = [rows for cypher, rows in node_batches(cohort.graph) if cypher == node_cypher("Observation")]
    assert len(obs) > 1  # 12,317 Observations: batching really splits a label


def test_small_batch_size_splits_and_keeps_totals(graph: Graph) -> None:
    sizes = [len(rows) for _, rows in node_batches(graph, batch_size=2)]
    assert max(sizes) <= 2 and sum(sizes) == graph.stats()["nodes"]


# ---- flattening round trip -----------------------------------------------------------------------
def test_json_props_round_trip() -> None:
    g = _weird_graph()
    n = g.node("Thing/1")
    stored = flatten_node(n)["props"]
    for key in ("nested", "list_of_maps", "mixed", "with_none", "ints_and_floats", "bool_and_int",
                "nested_lists", "big"):  # fmt: skip
        assert key not in stored and isinstance(stored[f"{key}_json"], str), key
    for key in ("text", "smallest", "floats", "bools", "empty", "flag"):
        assert stored[key] == n.props[key] and type(stored[key]) is type(n.props[key]), key
    assert unflatten_node_props(stored) == n.props
    assert unflatten_node_props(flatten_node(g.node("Thing/2"))["props"]) == g.node("Thing/2").props
    for e in g.edges:
        row = flatten_edge(e)
        props, prov = unflatten_edge_props(row["props"])
        assert props == e.props and prov == e.provenance


def test_fixture_and_cohort_nodes_round_trip(graph: Graph, cohort) -> None:
    for g in (graph, cohort.graph):
        for n in g.nodes:
            assert unflatten_node_props(flatten_node(n)["props"]) == n.props, n.id
        for e in g.edges:
            props, prov = unflatten_edge_props(flatten_edge(e)["props"])
            assert props == e.props and prov == e.provenance, e.key


def test_provenance_becomes_four_flat_keys() -> None:
    g = _weird_graph()
    e = next(e for e in g.edges if e.provenance.kind is Kind.DERIVED)
    props = flatten_edge(e)["props"]
    assert {k: props[k] for k in neo4j_io.PROV_KEYS} == {
        "prov_kind": "derived",
        "prov_source": "Thing/1 < Thing/2",
        "prov_path": "",
        "prov_rule": "r1",
    }


@pytest.mark.parametrize("key", ["id", "start_ms", "end_ms", "x_json"])
def test_reserved_node_keys_are_rejected(key: str) -> None:
    g = Graph()
    g.add_node("A/1", "Thing").props[key] = "v"  # "id" cannot be passed to add_node as a prop
    with pytest.raises(Neo4jIOError, match="reserved"):
        list(node_batches(g))


@pytest.mark.parametrize("key", ["prov_kind", "prov_source", "prov_path", "prov_rule", "w_json"])
def test_reserved_edge_keys_are_rejected(key: str) -> None:
    g = Graph()
    g.add_node("A/1", "Thing")
    g.add_node("A/2", "Thing")
    g.add_edge("A/1", "LINKS_TO", "A/2", Provenance(Kind.ASSERTED, "A/1"), **{key: "v"})
    with pytest.raises(Neo4jIOError, match="reserved"):
        list(edge_batches(g))


# ---- times ---------------------------------------------------------------------------------------
def test_start_ms_orders_offsets_by_instant() -> None:
    plus2 = "2024-01-01T10:00:00+02:00"  # 08:00 UTC
    zulu = "2024-01-01T09:00:00Z"
    assert plus2 > zulu  # the strings sort the wrong way round
    assert to_epoch_ms(zulu) == 1_704_099_600_000
    assert to_epoch_ms(zulu) - to_epoch_ms(plus2) == 3_600_000
    assert to_epoch_ms("1970-01-01T00:00:00Z") == 0
    assert to_epoch_ms("1969-12-31") == -86_400_000
    assert to_epoch_ms("2024") == to_epoch_ms("2024-01") == to_epoch_ms("2024-01-01T00:00:00Z")
    assert to_epoch_ms("2024-01-01T00:00:00.0009Z") == to_epoch_ms("2024-01-01T00:00:00Z")  # floored
    assert to_epoch_ms("2024-01-01T00:00:00") == to_epoch_ms("2024-01-01T00:00:00Z")  # no zone = UTC
    for bad in ("not a date", "", None, 20240101):
        assert to_epoch_ms(bad) is None

    g = Graph()
    g.add_node("E/late-string", "Encounter", effective_start=plus2, effective_end="2024-01-01T11:00:00+02:00")
    g.add_node("E/early-string", "Encounter", effective_start=zulu)
    g.add_node("E/undated", "Encounter", effective_start="soon")
    rows = {r["id"]: r["props"] for _, batch in node_batches(g) for r in batch}
    assert rows["E/late-string"]["start_ms"] < rows["E/early-string"]["start_ms"]
    assert rows["E/late-string"]["end_ms"] == to_epoch_ms("2024-01-01T09:00:00Z")
    assert "start_ms" not in rows["E/undated"] and "end_ms" not in rows["E/early-string"]
    assert rows["E/late-string"]["effective_start"] == plus2  # FHIR string kept for display


# ---- schema --------------------------------------------------------------------------------------
def test_schema_from_graph_fixture(graph: Graph) -> None:
    s = schema_from_graph(graph)
    assert s["entity_label"] == "Entity"
    assert set(s["labels"]) == {n.label for n in graph.nodes}
    assert set(s["relationship_types"]) == {e.type for e in graph.edges}
    assert all("id" in keys for keys in s["labels"].values())
    assert {"effective_start", "start_ms"} <= set(s["labels"]["Encounter"])
    assert "components_json" in s["labels"]["Observation"]
    assert "components" not in s["labels"]["Observation"]
    for keys in s["relationship_types"].values():
        assert set(neo4j_io.PROV_KEYS) <= set(keys)
    assert ["Patient", "HAS_ENCOUNTER", "Encounter"] in s["patterns"]
    assert s["patterns"] == sorted(s["patterns"])
    assert schema_from_graph(graph) == s  # deterministic


# ---- settings and CLI ----------------------------------------------------------------------------
def test_read_env_file(tmp_path) -> None:
    p = tmp_path / ".env"
    p.write_text("# comment\n\nA=1\nexport B = two \nC='quoted value'\nD=\"x=y\"\nnot a pair\nA=3\n")
    assert read_env_file(p) == {"A": "3", "B": "two", "C": "quoted value", "D": "x=y"}
    assert read_env_file(tmp_path / "missing.env") == {}


def test_settings_resolution_and_repr_hide_the_password() -> None:
    env = {"MEDIGRAPH_NEO4J_URI": "bolt://example:7687", "MEDIGRAPH_NEO4J_PASSWORD": "s3cret-value"}
    s = resolve_settings(env=env)
    assert (s.uri, s.user, s.password) == ("bolt://example:7687", "neo4j", "s3cret-value")
    assert "s3cret-value" not in repr(s) and "s3cret-value" not in str(s)
    s2 = resolve_settings("bolt://other:1", "alice", password_env="OTHER", env=env)
    assert (s2.uri, s2.user, s2.password) == ("bolt://other:1", "alice", None)
    assert resolve_settings(env={}).uri == "bolt://127.0.0.1:7687"
    with pytest.raises(Neo4jIOError, match="OTHER"):
        neo4j_io.connect(s2)


def test_cli_neo4j_load_without_the_extra(monkeypatch, capsys) -> None:
    monkeypatch.setitem(sys.modules, "neo4j", None)  # makes `import neo4j` fail
    assert cli.main(["neo4j", "load", "no-such-graph.json"]) == 2
    err = capsys.readouterr().err
    assert "Neo4j driver is not installed" in err
    assert "uv sync --extra neo4j" in err and "medigraph[neo4j]" in err


def _fake_driver_module():
    exceptions = types.SimpleNamespace(
        Neo4jError=type("Neo4jError", (Exception,), {}), DriverError=type("DriverError", (Exception,), {})
    )
    return types.SimpleNamespace(exceptions=exceptions)


def test_cli_neo4j_load_without_a_password(monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.setattr(neo4j_io, "import_driver", _fake_driver_module)
    monkeypatch.delenv("MEDIGRAPH_TEST_UNSET_PASSWORD", raising=False)
    args = [
        "neo4j",
        "load",
        str(tmp_path / "never-read.json"),
        "--password-env",
        "MEDIGRAPH_TEST_UNSET_PASSWORD",
    ]
    assert cli.main([*args, "--env-file", str(tmp_path / "missing.env")]) == 2
    err = capsys.readouterr().err
    assert "MEDIGRAPH_TEST_UNSET_PASSWORD" in err and "no Neo4j password" in err


def test_modules_import_without_the_driver() -> None:
    code = (
        "import sys; sys.modules['neo4j'] = None\n"
        "import medigraph.cli, medigraph.neo4j_io, medigraph.cypher_queries\n"
        "assert sys.modules['neo4j'] is None\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


# ---- MEDIGRAPH_REQUIRE_NEO4J=1: a skip of a neo4j test is a failure ------------------------------
INNER_TESTS = """
import pytest

@pytest.fixture
def server():
    pytest.skip("no Neo4j reachable")

@pytest.mark.neo4j
def test_skips_in_body():
    pytest.skip("the neo4j extra is not installed")

@pytest.mark.neo4j
def test_skips_in_fixture(server):
    pass

@pytest.mark.neo4j
def test_passes():
    pass

def test_plain_skip():
    pytest.skip("not a neo4j test")
"""


def _inner_project(pytester: pytest.Pytester) -> None:
    pytester.makeini("[pytest]\nmarkers =\n    neo4j: needs Neo4j\n")
    pytester.makeconftest('pytest_plugins = ["tests.require_neo4j"]\n')
    pytester.makepyfile(test_inner=INNER_TESTS)


def test_require_flag_turns_neo4j_skips_into_failures(pytester: pytest.Pytester, monkeypatch) -> None:
    monkeypatch.setenv("MEDIGRAPH_REQUIRE_NEO4J", "1")
    _inner_project(pytester)
    result = pytester.runpytest()
    result.assert_outcomes(passed=1, failed=1, errors=1, skipped=1)
    result.stdout.fnmatch_lines(["*MEDIGRAPH_REQUIRE_NEO4J=1 turns this skip into a failure*"])
    assert result.ret == pytest.ExitCode.TESTS_FAILED


def test_without_the_flag_skips_stay_skips(pytester: pytest.Pytester, monkeypatch) -> None:
    monkeypatch.delenv("MEDIGRAPH_REQUIRE_NEO4J", raising=False)
    _inner_project(pytester)
    result = pytester.runpytest()
    result.assert_outcomes(passed=1, skipped=3)
    assert result.ret == pytest.ExitCode.OK


def test_require_flag_with_no_neo4j_test_selected_is_an_error(pytester: pytest.Pytester, monkeypatch) -> None:
    monkeypatch.setenv("MEDIGRAPH_REQUIRE_NEO4J", "1")
    _inner_project(pytester)
    result = pytester.runpytest("-m", "not neo4j")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "no test marked neo4j was selected" in result.stderr.str() + result.stdout.str()


# ---- review regressions (M4) ---------------------------------------------------------------------
def test_wipe_marks_load_unfinished_first(monkeypatch) -> None:
    """Review finding "read_back returns a partial graph without error after an interrupted wipe (or an
    interleaved load), because nothing checks load_complete or graph_sha256".

    wipe() must set load_complete = false before it deletes anything, so a wipe that stops half way
    leaves a load that read_back refuses. (The -m neo4j test interrupts a real wipe.)
    """
    state = neo4j_io.DatabaseState(
        nodes=3, medigraph_nodes=2, meta={"load_complete": True}, meta_nodes=1, foreign_nodes=0
    )
    monkeypatch.setattr(neo4j_io, "database_state", lambda driver: state)
    written: list[str] = []

    def fake_write(driver, cypher, params=None):
        written.append(cypher)
        return [{"deleted": 0}], None

    monkeypatch.setattr(neo4j_io, "_write", fake_write)
    neo4j_io.wipe(object())
    assert "SET m.load_complete = false" in written[0], written
    assert not any("DELETE" in c for c in written[:1])
    assert any("DETACH DELETE" in c for c in written[1:])


def test_count_surplus_flags_data_added_after_a_load() -> None:
    """Review finding "Docs say the loader 'never deletes other data', but wipe deletes extra
    relationships, properties and :Entity nodes that other users added".

    The load records node and relationship counts per label and type; anything beyond them (an added
    relationship, an added :Entity node, an extra label) makes the database not medigraph's, so load
    and wipe refuse it. Fewer is fine: that is a load or wipe that stopped half way.
    """
    recorded = {
        "nodes": 3,
        "relationships": 2,
        "nodes_by_label": {"Patient": 1, "Encounter": 2},
        "relationships_by_type": {"HAS_ENCOUNTER": 2},
    }
    same = {
        "entity_nodes": 3,
        "nodes_by_label": {"Patient": 1, "Encounter": 2},
        "relationships": 2,
        "relationships_by_type": {"HAS_ENCOUNTER": 2},
    }
    assert neo4j_io.count_surplus(recorded, **same) == ()
    fewer = {
        "entity_nodes": 1,
        "nodes_by_label": {"Patient": 1},
        "relationships": 0,
        "relationships_by_type": {},
    }
    assert neo4j_io.count_surplus(recorded, **fewer) == ()
    added_rel = {**same, "relationships": 3, "relationships_by_type": {"HAS_ENCOUNTER": 2, "REVIEWED_BY": 1}}
    assert neo4j_io.count_surplus(recorded, **added_rel) == (
        "3 relationships where the load wrote 2",
        "1 :REVIEWED_BY relationships where the load wrote 0",
    )
    parallel = {**same, "relationships": 3, "relationships_by_type": {"HAS_ENCOUNTER": 3}}
    assert len(neo4j_io.count_surplus(recorded, **parallel)) == 2
    bare_entity = {**same, "entity_nodes": 4}  # an :Entity node with no other label
    assert neo4j_io.count_surplus(recorded, **bare_entity) == ("4 :Entity nodes where the load wrote 3",)
    extra_label = {**same, "nodes_by_label": {"Patient": 1, "Encounter": 2, "Reviewed": 1}}
    assert neo4j_io.count_surplus(recorded, **extra_label) == ("1 :Reviewed nodes where the load wrote 0",)
    assert "no node and relationship counts" in neo4j_io.count_surplus(None, **same)[0]
    # what a load records, and what the meta node gives back
    g = Graph()
    g.add_node("Patient/1", "Patient")
    g.add_node("Encounter/1", "Encounter")
    g.add_edge("Patient/1", "HAS_ENCOUNTER", "Encounter/1", Provenance(Kind.ASSERTED, "Encounter/1"))
    counts = neo4j_io.graph_counts(g)
    assert counts == {
        "nodes": 2,
        "relationships": 1,
        "nodes_by_label": {"Encounter": 1, "Patient": 1},
        "relationships_by_type": {"HAS_ENCOUNTER": 1},
    }
    assert neo4j_io._recorded_counts({"counts_json": json.dumps(counts)}) == counts
    assert neo4j_io._recorded_counts({}) is None
    assert neo4j_io._recorded_counts({"counts_json": '{"nodes": 1}'}) is None
    state = neo4j_io.DatabaseState(3, 2, {}, 1, 0, surplus=("1 :REVIEWED_BY relationships where ...",))
    assert not state.is_medigraph
    message = neo4j_io._foreign_message(state)
    assert "did not load" in message and "REVIEWED_BY" in message and "property changes" in message
    assert "never deletes" not in message


ENV_CASES = (
    "# comment\n"
    'A="my-local-pass"\n'
    "B='single'\n"
    "export C=abc\n"
    'export D="q x"\n'
    "  E = spaced  \n"
    "F=a=b=c\n"
    "G=\"mismatch'\n"
    'H="\n'
    "I=first\n"
    "I=second\n"
    "J=\n"
    'K=""\n'
    'M="  inner  "\n'
    "N=crlf\r\n"
    "O=no-newline-at-end"
)


def test_neo4j_local_env_value_matches_read_env_file(tmp_path) -> None:
    """Review finding "scripts/neo4j_local.sh reads MEDIGRAPH_NEO4J_PASSWORD from .env differently than
    the CLI, tests and docker compose".

    The script's env_value() must give the same value as neo4j_io.read_env_file for every line
    shape, so a quoted or exported password is not set in Neo4j with its quotes (or ignored).
    """
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("no bash")
    script = (ROOT / "scripts" / "neo4j_local.sh").read_text(encoding="utf-8")
    match = re.search(r"^env_value\(\) \{.*?^\}$", script, re.DOTALL | re.MULTILINE)
    assert match, "env_value() not found in scripts/neo4j_local.sh"
    env = tmp_path / "test.env"
    env.write_bytes(ENV_CASES.encode())
    expected = read_env_file(env)
    assert expected["A"] == "my-local-pass" and expected["D"] == "q x"  # the cases the finding names
    program = f'set -euo pipefail\nENV_FILE="$1"\n{match.group(0)}\nenv_value "$2"\n'
    for key in [*"ABCDEFGHIJKMNO", "MISSING"]:
        proc = subprocess.run([bash, "-c", program, "_", str(env), key], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.rstrip("\n") == expected.get(key, ""), key  # as "$(env_value KEY)" reads it
    proc = subprocess.run(
        [bash, "-c", program, "_", str(tmp_path / "missing.env"), "A"], capture_output=True, text=True
    )
    assert proc.returncode == 0 and proc.stdout.rstrip("\n") == ""


def test_neo4j_test_lock_serialises_sessions(tmp_path) -> None:
    """Review findings "The -m neo4j tests share one database with no lock, so concurrent runs fail
    spuriously and wipe each other's loads" and "Concurrent local `-m neo4j` runs share one database
    and break each other, with nothing to stop or flag it".

    The neo4j_driver fixture takes this lock for the session: while another process holds it, a second
    session waits, then fails with a message naming the holder; once it is released, the lock is free.
    """
    fcntl = pytest.importorskip("fcntl")
    from tests.conftest import NEO4J_TEST_LOCK, acquire_neo4j_test_lock

    assert NEO4J_TEST_LOCK.parent.name == ".cache"  # repo-local, gitignored
    path = tmp_path / "neo4j-tests.lock"
    holder_code = (
        "import fcntl, os, sys\n"
        "f = open(sys.argv[1], 'a+')\n"
        "fcntl.flock(f.fileno(), fcntl.LOCK_EX)\n"
        "f.seek(0); f.truncate(); f.write(f'pid {os.getpid()}\\n'); f.flush()\n"
        "print('locked', flush=True)\n"
        "sys.stdin.read()\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "locked"
        with pytest.raises(TimeoutError, match=f"pid {holder.pid}") as info:
            acquire_neo4j_test_lock(path, timeout=0.3, poll=0.05)
        assert "Only one session can use the test database at a time" in str(info.value)
    finally:
        assert holder.stdin is not None
        holder.stdin.close()
        holder.wait(timeout=10)
    lock = acquire_neo4j_test_lock(path, timeout=5, poll=0.05)
    try:
        assert path.read_text() == f"pid {os.getpid()}\n"
        probe = open(path)  # noqa: SIM115 - a second open file description in this process
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            probe.close()
    finally:
        lock.close()


def test_readme_query_row_claims_only_agreement() -> None:
    """Review finding "README now says the Python built-in queries (explain included) 'work on the
    synthetic cohort', but the only evidence is that they agree with the Cypher versions".

    The cohort test compares query.py with its Cypher twins, so the README may say the two agree on
    the cohort, not that the Python queries work there; and explain has no twin and no cohort test.
    """
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    row = next(line for line in readme.splitlines() if line.startswith("| Built-in queries"))
    state = row.split("|")[2].strip()
    first = state.split(".")[0].split(";")[0]
    assert first == "works on the test fixture", state
    assert "`explain`" not in state
    assert "agree" in state and "not that" in state
