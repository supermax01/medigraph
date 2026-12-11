"""One test per defect confirmed in the review of the post-hoc evaluation additions (the Cypher join-shape
check and the name-scored suite-v2 baselines, 2026-12-11). Each docstring quotes the finding's title.
Synthetic data only."""

from __future__ import annotations

import json
import re
import shutil

import pytest

from medigraph import cli, llm, prompting
from medigraph.baselines.names import RAGNames
from medigraph.baselines.render import render_cohort
from medigraph.cypher.templates import TEMPLATES
from medigraph.cypher_check import Schema, join_shape
from medigraph.eval import posthoc, runner
from medigraph.graph import Graph
from medigraph.neo4j_io import schema_from_graph
from tests.conftest import COHORT_DIR, FIX, NOTES_DIR, ROOT
from tests.test_cypher_check import NOTE_TIDS

EVAL = ROOT / "data" / "eval"
TABLE = EVAL / "posthoc" / "names_v2.json"
NAMES_TABLE_SHA256 = "5c41fc264d0e1d61a086687d67764a98533857b98b3be2fddddf3b99365066e3"  # docs/runs.md
NO_LABEL = "an endpoint has no label in its scope"
UNREAD = "relationship pattern not understood"
HC_X = "MATCH (p:Patient)-[:HAS_CONDITION]->(x:Condition)"

# Patient-HAS_CONDITION->Condition, Patient-PRESCRIBED->MedicationRequest, Patient-HAS_ENCOUNTER->Encounter
SMALL = Schema.from_dict(
    {
        "labels": {"Patient": ["id"], "Condition": ["id"], "MedicationRequest": ["id"], "Encounter": ["id"]},
        "relationship_types": {"HAS_CONDITION": [], "PRESCRIBED": [], "HAS_ENCOUNTER": []},
        "patterns": [
            ["Patient", "HAS_CONDITION", "Condition"],
            ["Patient", "PRESCRIBED", "MedicationRequest"],
            ["Patient", "HAS_ENCOUNTER", "Encounter"],
        ],
    }
)


def shapes(q: str, sch: Schema = SMALL) -> list[tuple[str, str]]:
    return [(p["pattern"], p["verdict"]) for p in join_shape(q, sch).patterns]


# ---- 1 ----------------------------------------------------------------------------------------------
def test_join_shape_scopes_labels(cohort_notes) -> None:
    """Review finding "join_shape carries a variable's labels across UNION branches and across WITH
    clauses that drop the variable, so v2 coverage (110 of 110) and some wrong_endpoints patterns are
    artifacts"."""
    hc = ("(:Patient)-[:HAS_CONDITION]->(:Condition)", "shape_ok")
    unbound = ("(:Patient)-[:PRESCRIBED]->()", "unchecked")
    # the reviewer's two repros: the second x is a new, unlabelled node, never a wrong join
    union = (
        "MATCH (p:Patient {id:$patient})-[:HAS_CONDITION]->(x:Condition) RETURN x.id AS answer UNION "
        "MATCH (p:Patient {id:$patient})-[:PRESCRIBED]->(x) RETURN x.id AS answer"
    )
    dropped = "MATCH (p:Patient)-[:HAS_CONDITION]->(x:Condition) WITH p MATCH (p)-[:PRESCRIBED]->(x) RETURN x"
    for q in (union, dropped, union.replace("UNION", "UNION ALL"), union.replace("UNION", "union")):
        r = join_shape(q, SMALL)
        assert shapes(q) == [hc, unbound] and r.verdict == "shape_ok" and r.coverage == 0.5, q
        assert r.patterns[1]["reason"] == NO_LABEL
    # a variable the WITH does carry keeps its labels (and so does a fresh one bound with a label)
    assert shapes(dropped.replace("WITH p ", "WITH p, x ")) == [
        hc,
        ("(:Patient)-[:PRESCRIBED]->(:Condition)", "wrong_endpoints"),
    ]
    carried = {
        "WITH *": "(:Condition)",
        "WITH DISTINCT p, x AS c": None,  # x dropped (renamed to c)
        "WITH p, x AS c": None,
        "WITH p, collect(x) AS xs UNWIND xs AS x": "(:Condition)",
        "WITH p, count(x) AS x": "()",  # a new x, from another expression: no label
        "WITH p, x WHERE x:MedicationRequest": "(:Condition|MedicationRequest)",
    }
    for clause, right in carried.items():
        q = f"{HC_X} {clause} MATCH (p)-[:PRESCRIBED]->(x) RETURN x"
        got = shapes(q)[1][0]
        assert got == f"(:Patient)-[:PRESCRIBED]->{right or '()'}", (clause, got)
    q = f"{HC_X} WITH p, x AS c MATCH (p)-[:PRESCRIBED]->(c) RETURN c"
    assert shapes(q)[1] == ("(:Patient)-[:PRESCRIBED]->(:Condition)", "wrong_endpoints")
    # string operators and names are not clauses; labels in the same scope still count
    for q in (
        "MATCH (p:Patient) WHERE p.id STARTS WITH 'a' MATCH (p)-[:PRESCRIBED]->(x) WHERE x:Condition",
        "MATCH (p:Patient) WHERE p.id ENDS  WITH 'a' MATCH (p)-[:PRESCRIBED]->(x) WHERE x:Condition",
        "MATCH (p:Patient)-[:PRESCRIBED]->(x) WHERE x:Condition RETURN x.with AS union",
        "MATCH (p:Patient)-[:PRESCRIBED]->(x) WHERE x:Condition AND x.`with x` = 1 RETURN x",
    ):
        assert shapes(q) == [("(:Patient)-[:PRESCRIBED]->(:Condition)", "wrong_endpoints")], q
    # subquery bodies: only the labels written in the node pattern, and nothing leaks out of them
    for q in (
        "MATCH (x:Condition) CALL { MATCH (p:Patient)-[:PRESCRIBED]->(x) RETURN p } RETURN x",
        "MATCH (x:Condition) WHERE EXISTS { MATCH (p:Patient)-[:PRESCRIBED]->(x) } RETURN x",
        "CALL { MATCH (x:Condition) RETURN x AS y } MATCH (p:Patient)-[:PRESCRIBED]->(x) RETURN y",
    ):
        assert shapes(q) == [unbound], q
    # each UNION branch of a committed v2 query reads exactly as it does on its own
    sch = Schema.from_dict(schema_from_graph(cohort_notes.graph))
    for row in runner.read_jsonl(ROOT / "results" / "nl2cypher-v2" / "predictions.jsonl"):
        q = row["info"]["first"]["cypher"]
        alone = [p for part in re.split(r"\bUNION\b", q) for p in join_shape(part, sch).patterns]
        assert join_shape(q, sch).patterns == alone, row["qid"]
    # the committed files: the counts that changed, and the ones that did not
    v1 = json.loads((ROOT / "results" / "nl2cypher-v1" / "posthoc.json").read_text(encoding="utf-8"))
    v2 = json.loads((ROOT / "results" / "nl2cypher-v2" / "posthoc.json").read_text(encoding="utf-8"))
    fa1, fa2 = v1["join_shape"]["first_attempt"], v2["join_shape"]["first_attempt"]
    assert (fa1["patterns"]["checked"], fa1["patterns"]["total"], fa1["error_count"]) == (370, 371, 34)
    assert (fa2["patterns"]["checked"], fa2["patterns"]["total"], fa2["error_count"]) == (72, 110, 10)
    assert fa2["patterns"]["unchecked_reasons"] == {NO_LABEL: 38}
    for q in v2["join_shape"]["per_question"]:
        if q["qid"] in ("v2-004", "v2-005", "v2-009"):
            assert not [p for p in q["first_wrong_patterns"] if "-[:PRESCRIBED]->" in p], q
    for doc in (ROOT / "README.md", ROOT / "docs" / "runs.md"):
        text = doc.read_text(encoding="utf-8")
        assert "110 of 110" not in text and "coverage is complete" not in text, doc
        assert "could be checked" not in text and "72 of 110 (0.655)" in text, doc


# ---- 2 ----------------------------------------------------------------------------------------------
def test_unreadable_node_patterns_keep_their_relationships_counted(cohort, cohort_notes) -> None:
    """Review finding "Relationship patterns next to a node pattern the regex cannot read are left out of
    the pattern total, so coverage is overstated rather than lowered"."""
    q = "MATCH (p:Patient)-[:HAS_ENCOUNTER]->(e:Encounter WHERE e.id = 1)-[:PRESCRIBED]->(r) RETURN e"
    r = join_shape(q, SMALL)
    assert [(p["pattern"], p["verdict"], p["reason"]) for p in r.patterns] == [
        ("(?)-[:HAS_ENCOUNTER]->(?)", "unchecked", UNREAD),
        ("(?)-[:PRESCRIBED]->(?)", "unchecked", UNREAD),
    ]
    assert r.verdict == "unchecked" and r.coverage == 0.0
    # the reviewer's worse case: a wrong join next to an unread node no longer reads as full coverage
    q = (
        "MATCH (p:Patient)-[:HAS_ENCOUNTER]->(e:Encounter)-[:PRESCRIBED]->"
        "(r:MedicationRequest WHERE r.id = 1) RETURN e"
    )
    r = join_shape(q, SMALL)
    assert shapes(q) == [
        ("(:Patient)-[:HAS_ENCOUNTER]->(:Encounter)", "shape_ok"),
        ("(?)-[:PRESCRIBED]->(?)", "unchecked"),
    ]
    assert r.coverage == 0.5
    cases = {
        "MATCH (p:Patient)-[:HAS_ENCOUNTER]->(e:Encounter {x: {y: 1}})<--(r) RETURN e": [
            "(?)-[:HAS_ENCOUNTER]->(?)",
            "(?)<-[]-(?)",
        ],
        "MATCH (p:Patient)-[:HAS_ENCOUNTER]-(x:%) RETURN p": ["(?)-[:HAS_ENCOUNTER]-(?)"],
        "MATCH (p:Patient)-[r:PRESCRIBED {ids: [1, 2]}]->(m:MedicationRequest) RETURN p": [
            "(?)-[:PRESCRIBED]->(?)"
        ],
    }
    for q, want in cases.items():
        r = join_shape(q, SMALL)
        assert [p["pattern"] for p in r.patterns] == want, q
        assert {p["reason"] for p in r.patterns} == {UNREAD} and r.coverage == 0.0, q
    # nothing in a readable query is counted twice or read as unread
    v1, v2 = (Schema.from_dict(schema_from_graph(c.graph)) for c in (cohort, cohort_notes))
    for tid, tpl in TEMPLATES.items():
        r = join_shape(tpl.cypher, v2 if tid in NOTE_TIDS else v1)
        assert UNREAD not in {p["reason"] for p in r.patterns} and r.verdict == "shape_ok", tid
    for run in ("nl2cypher-v1", "nl2cypher-v2"):
        ph = json.loads((ROOT / "results" / run / "posthoc.json").read_text(encoding="utf-8"))
        for block in ("first_attempt", "after_repair"):
            assert UNREAD not in ph["join_shape"][block]["patterns"]["unchecked_reasons"], (run, block)


# ---- 3 ----------------------------------------------------------------------------------------------
@pytest.fixture
def eval_copy(tmp_path):
    d = tmp_path / "eval"
    shutil.copytree(EVAL, d)
    return d


def _fake_rag(reply: str):
    records = render_cohort([COHORT_DIR, NOTES_DIR])

    def make(_name, ctx):
        return RAGNames(records, llm.LLM(llm.FakeBackend([reply])), graph_sha256="g")

    return make


def test_name_table_is_locked_and_recorded_by_runs(tmp_path, eval_copy) -> None:
    """Review finding "Name-scoring table is not frozen before the post-hoc runs, and docs say its hash was
    recorded beforehand when nothing shows that"."""
    lock = json.loads((TABLE.parent / posthoc.NAMES_LOCK).read_text(encoding="utf-8"))
    assert lock["files"] == {"names_v2.json": NAMES_TABLE_SHA256} and lock["data_label"] == "synthetic"
    assert posthoc.verify_names_lock(TABLE) == NAMES_TABLE_SHA256 == posthoc.sha256_file(TABLE)
    assert (TABLE.parent / posthoc.NAMES_LOCK).read_text(encoding="utf-8") == posthoc.names_lock_text(TABLE)
    # the committed names runs did not record the table at run time, and say so
    for name in ("rag-v2-names", "longctx-v2-names"):
        run = ROOT / "results" / name
        config = json.loads((run / "config.json").read_text(encoding="utf-8"))
        m = json.loads((run / "metrics.json").read_text(encoding="utf-8"))
        assert "names_table_sha256" not in config["posthoc"]
        assert m["names"]["table_sha256_recorded_by_run"] is None
        assert m["names"]["table_lock"] == "data/eval/posthoc/NAMES_v2.lock"
        assert "did not record the table's sha256" in (run / "TABLE1.md").read_text(encoding="utf-8")
    # a new names run records it, and scoring checks it
    out = tmp_path / "r"
    m = runner.run("rag-names", out, eval_dir=EVAL, suite="v2", factory=_fake_rag('["Fatigue"]'))
    config = json.loads((out / "config.json").read_text(encoding="utf-8"))
    assert config["posthoc"]["names_table_sha256"] == NAMES_TABLE_SHA256 == m["posthoc"]["names_table_sha256"]
    assert m["names"]["table_sha256_recorded_by_run"] == NAMES_TABLE_SHA256
    assert "the run recorded the same sha256" in (out / "TABLE1.md").read_text(encoding="utf-8")
    config["posthoc"]["names_table_sha256"] = "0" * 64
    (out / "config.json").write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(runner.LockError, match="run against name table 000000000000"):
        runner.score(out, eval_dir=EVAL)
    # a changed table: refused by scoring (also for the committed runs), by a new run and by the CLI
    table = eval_copy / "posthoc" / "names_v2.json"
    data = json.loads(table.read_text(encoding="utf-8"))
    first = next(iter(data["concepts"]))
    data["index"]["head pain was ruled out"] = first  # e.g. a rule that pulls the finding out of a sentence
    table.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(posthoc.NamesTableError, match="refusing"):
        posthoc.verify_names_lock(table)
    copy = tmp_path / "rag-v2-names"
    shutil.copytree(ROOT / "results" / "rag-v2-names", copy)
    with pytest.raises(runner.LockError, match="refusing"):
        runner.score(copy, eval_dir=eval_copy)
    with pytest.raises(runner.LockError, match="refusing"):
        runner.run("rag-names", tmp_path / "new", eval_dir=eval_copy, suite="v2", factory=_fake_rag("[]"))
    assert not (tmp_path / "new").exists()
    (eval_copy / "posthoc" / posthoc.NAMES_LOCK).unlink()
    with pytest.raises(posthoc.NamesTableError, match="names-table --lock"):
        posthoc.verify_names_lock(table)
    # the docs no longer say the hash was recorded before the runs
    for doc in (ROOT / "docs" / "runs.md", ROOT / "data" / "eval" / "posthoc" / "README.md"):
        text = " ".join(doc.read_text(encoding="utf-8").replace("*", "").split())
        assert "its sha256 recorded, before" not in text and "their hashes recorded, before" not in text, doc
        assert "was not recorded then" in text and "NAMES_v2.lock" in text, doc
    assert NAMES_TABLE_SHA256 in (ROOT / "docs" / "runs.md").read_text(encoding="utf-8")


# ---- 4 ----------------------------------------------------------------------------------------------
def test_posthoc_cli_commands(tmp_path, monkeypatch, capsys, cohort_notes) -> None:
    """Review finding "No tests cover the new post-hoc CLI commands, though the stale-file test messages
    tell people to run them"."""
    monkeypatch.chdir(ROOT)  # the commands' defaults are repo-relative, as documented
    # join-shape with its default inputs (SUITE_INPUTS by each run's suite) rewrites the committed files
    runs = []
    for name in ("nl2cypher-v1", "nl2cypher-v2"):
        shutil.copytree(ROOT / "results" / name, tmp_path / name)
        (tmp_path / name / posthoc.POSTHOC_FILE).unlink()
        runs.append(tmp_path / name)
    assert cli.main(["eval", "posthoc", "join-shape", *map(str, runs)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert [p["coverage"] for p in printed] == [0.997305, 0.654545]
    for run in runs:
        got = (run / posthoc.POSTHOC_FILE).read_text(encoding="utf-8")
        assert got == (ROOT / "results" / run.name / posthoc.POSTHOC_FILE).read_text(encoding="utf-8"), run
    # --graph (read, not built) and --cohort; a graph other than the run's is refused
    monkeypatch.setattr(Graph, "read_json", staticmethod(lambda path: cohort_notes.graph))
    assert cli.main(["eval", "posthoc", "join-shape", str(runs[1]), "--graph", "unused.json"]) == 0
    capsys.readouterr()
    fixture = [str(FIX / "patient_small.json"), str(FIX / "practitioners_small.json")]
    assert cli.main(["eval", "posthoc", "join-shape", str(runs[1]), "--cohort", *fixture]) == 2
    assert "was run on graph" in capsys.readouterr().err
    assert cli.main(["eval", "posthoc", "join-shape", str(runs[0]), "--graph", "unused.json"]) == 2
    assert "pass the run's graph" in capsys.readouterr().err
    # names-table writes the committed table, and --lock its committed lock
    out = tmp_path / "posthoc" / "names_v2.json"
    assert cli.main(["eval", "posthoc", "names-table", "-o", str(out), "--lock"]) == 0
    assert json.loads(capsys.readouterr().out)["locked"] == str(out.parent / posthoc.NAMES_LOCK)
    assert out.read_text(encoding="utf-8") == TABLE.read_text(encoding="utf-8")
    assert (out.parent / posthoc.NAMES_LOCK).read_bytes() == (TABLE.parent / posthoc.NAMES_LOCK).read_bytes()
    # prompts check/lock --posthoc
    assert cli.main(["prompts", "check", "--posthoc"]) == 0
    assert json.loads(capsys.readouterr().out)["lock_sha256"] == prompting.posthoc_lock_sha256()
    d = tmp_path / "prompts_posthoc"
    shutil.copytree(prompting.POSTHOC_DIR, d)
    (d / prompting.POSTHOC_LOCK_NAME).unlink()
    monkeypatch.setattr(prompting, "POSTHOC_DIR", d)
    assert cli.main(["prompts", "lock", "--posthoc"]) == 0
    capsys.readouterr()
    lock_name = prompting.POSTHOC_LOCK_NAME
    assert (d / lock_name).read_bytes() == (ROOT / "src/medigraph/prompts/posthoc" / lock_name).read_bytes()
    (d / "answer_names.txt").write_text("changed\n", encoding="utf-8")
    assert cli.main(["prompts", "check", "--posthoc"]) == 2
    assert "refusing" in capsys.readouterr().err
    # explain: v2 shows the names runs, labelled post-hoc and scored by name; v1 shows none of them
    assert cli.main(["eval", "explain", "v2-001", "--suite", "v2"]) == 0
    shown = json.loads(capsys.readouterr().out)
    by_run = {p["run"]: p for p in shown["predictions"]}
    assert {"results/rag-v2-names", "results/longctx-v2-names", "results/nl2cypher-v2"} <= set(by_run)
    assert not [r for r in by_run if r.endswith("-v1")]
    for name in ("rag-v2-names", "longctx-v2-names"):
        p = by_run[f"results/{name}"]
        assert p["posthoc"].startswith("post-hoc"), name
        rows = json.loads((ROOT / "results" / name / "metrics.json").read_text(encoding="utf-8"))[
            "per_question"
        ]
        assert p["f1"] == next(r["f1"] for r in rows if r["qid"] == "v2-001"), name
        assert all("|" in a for a in p["answer"]), p  # names mapped to gold concepts
    assert "posthoc" not in by_run["results/nl2cypher-v2"]
    assert cli.main(["eval", "explain", "v1-001"]) == 0
    runs_v1 = {p["run"] for p in json.loads(capsys.readouterr().out)["predictions"]}
    assert runs_v1 and not [r for r in runs_v1 if "v2" in r]
