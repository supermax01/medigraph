"""The post-hoc Cypher join-shape check (added 2026-12-11, after the frozen test-split runs).

``medigraph.cypher_check.join_shape`` against the schema triples of the committed synthetic cohort: every
canonical query (test templates, note templates on the notes graph, dev templates, the 4 few-shot
queries) is ``shape_ok``; crafted wrong-direction and wrong-endpoint queries are flagged; undirected,
variable-length, multi-label and label-less patterns get the documented verdicts; the committed
``results/nl2cypher-v*/posthoc.json`` files recompute from the committed predictions; and the frozen
prompt's schema block is unchanged. No Neo4j (the live-schema triples are checked in
``tests/test_neo4j_schema_triples.py``). Synthetic data only.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from medigraph import prompting
from medigraph.cypher.templates import TEMPLATES
from medigraph.cypher_check import SHAPE_VERDICTS, Schema, _hops, check, join_shape
from medigraph.eval import posthoc
from medigraph.neo4j_io import schema_from_graph
from medigraph.nl2cypher import schema_block
from tests.conftest import ROOT
from tests.test_cypher_check import NOTE_TIDS

EVAL = ROOT / "data" / "eval"
P = "MATCH (p:Patient {id: $patient})"
RET = " RETURN 1 AS answer"


@pytest.fixture(scope="module")
def cohort_schema(cohort) -> dict:
    return schema_from_graph(cohort.graph)


@pytest.fixture(scope="module")
def schema(cohort_schema) -> Schema:
    return Schema.from_dict(cohort_schema)


@pytest.fixture(scope="module")
def notes_schema_dict(cohort_notes) -> dict:
    return schema_from_graph(cohort_notes.graph)


@pytest.fixture(scope="module")
def notes_schema(notes_schema_dict) -> Schema:
    return Schema.from_dict(notes_schema_dict)


def verdicts(q: str, sch: Schema) -> list[str]:
    return [p["verdict"] for p in join_shape(q, sch).patterns]


# ---- canonical queries ---------------------------------------------------------------------------
@pytest.mark.parametrize("tid", sorted(TEMPLATES))
def test_every_canonical_query_is_shape_ok(request, schema, tid) -> None:
    """Test templates (v1), note templates (v2, on the notes graph) and dev templates alike."""
    s = request.getfixturevalue("notes_schema") if tid in NOTE_TIDS else schema
    r = join_shape(TEMPLATES[tid].cypher, s)
    assert r.verdict == "shape_ok", (tid, r.patterns)
    assert not r.wrong and r.checked >= 3, (tid, r.patterns)


def test_the_fewshot_queries_are_shape_ok(schema) -> None:
    for ex in prompting.fewshot():
        r = join_shape(ex["cypher"], schema)
        assert r.verdict == "shape_ok" and r.checked == len(r.patterns), (ex["qid"], r.patterns)


def test_canonical_unchecked_patterns_are_the_label_less_reason_hops(schema, notes_schema) -> None:
    """The only unchecked canonical patterns are REASON targets bound without a label, and the
    ``CODED_AS*0..1`` hop out of them: coverage is reported, never guessed."""
    for tid, tpl in sorted(TEMPLATES.items()):
        for p in join_shape(tpl.cypher, notes_schema if tid in NOTE_TIDS else schema).patterns:
            if p["verdict"] == "unchecked":
                assert p["pattern"].endswith("-[:REASON]->()") or p["pattern"].startswith(
                    "()-[:CODED_AS*0..1]"
                ), (
                    tid,
                    p,
                )


# ---- crafted wrong joins -------------------------------------------------------------------------
WRONG_DIRECTION = [
    f"{P}<-[:HAS_ENCOUNTER]-(e:Encounter){RET}",
    "MATCH (c:Condition)<-[:DURING]-(e:Encounter)" + RET,
    "MATCH (rx:MedicationRequest)<-[:CODED_AS]-(k:Concept)" + RET,
    "MATCH (r:DiagnosticReport)-[:RESULT_OF]->(o:Observation)" + RET,
    "MATCH (e1:Encounter), (rx:MedicationRequest) WHERE (e1)-[:DURING]->(rx)" + RET,
]
WRONG_ENDPOINTS = [
    "MATCH (enc:Encounter)-[:PRESCRIBED]->(rx:MedicationRequest)" + RET,
    "MATCH (e:Encounter)-[:HAS_FINDING]->(o:Observation)" + RET,
    "MATCH (o:Observation)-[:RESULT_OF]->(e:Encounter)" + RET,
    f"{P}-[:HAS_CONDITION]->(m:MedicationRequest){RET}",
    "MATCH (c:Condition)-[:DURING]->(p:Patient)" + RET,
]


@pytest.mark.parametrize("q", WRONG_DIRECTION, ids=[f"dir{i}" for i in range(len(WRONG_DIRECTION))])
def test_crafted_wrong_direction_is_flagged(schema, q) -> None:
    r = join_shape(q, schema)
    assert r.verdict == "wrong_direction" and r.wrong, (q, r.patterns)
    assert check(q, schema).verdict == "ok"  # every name exists: the hallucination check passes it


@pytest.mark.parametrize("q", WRONG_ENDPOINTS, ids=[f"end{i}" for i in range(len(WRONG_ENDPOINTS))])
def test_crafted_wrong_endpoints_are_flagged(schema, q) -> None:
    r = join_shape(q, schema)
    assert r.verdict == "wrong_endpoints" and r.wrong, (q, r.patterns)
    assert check(q, schema).verdict == "ok"


def test_note_joins_wrong_in_the_way_the_v2_run_got_them(notes_schema) -> None:
    q = (
        f"{P}-[:HAS_ENCOUNTER]->(enc:Encounter) MATCH (enc)-[:HAS_NOTE]->(note:Note) "
        "MATCH (note)-[:MENTIONED_IN]->(m:Mention) MATCH (m)-[:REFERS_TO]->(c:Concept)" + RET
    )
    assert verdicts(q, notes_schema) == ["shape_ok", "wrong_endpoints", "wrong_direction", "shape_ok"]
    r = join_shape(q, notes_schema)
    assert r.verdict == "wrong_endpoints"  # wrong endpoints take precedence over a wrong direction
    assert (r.count("wrong_direction"), r.count("wrong_endpoints")) == (1, 1)


def test_the_committed_v1_001_query_has_wrong_endpoints(schema) -> None:
    row = json.loads((ROOT / "results" / "nl2cypher-v1" / "predictions.jsonl").read_text().splitlines()[0])
    assert row["qid"] == "v1-001"
    r = join_shape(row["info"]["first"]["cypher"], schema)
    assert "(:Encounter)-[:PRESCRIBED]->(:MedicationRequest)" in {p["pattern"] for p in r.patterns}
    assert r.verdict == "wrong_endpoints"


# ---- undirected, bracketless, variable-length ------------------------------------------------------
def test_undirected_patterns(schema) -> None:
    assert verdicts(f"{P}-[:HAS_ENCOUNTER]-(e:Encounter){RET}", schema) == ["shape_ok"]
    assert verdicts("MATCH (e:Encounter)-[:HAS_ENCOUNTER]-(p:Patient)" + RET, schema) == ["shape_ok"]
    assert verdicts("MATCH (e:Encounter)<-[:HAS_ENCOUNTER]->(p:Patient)" + RET, schema) == ["shape_ok"]
    # undirected and absent either way: wrong endpoints, never wrong direction
    assert verdicts("MATCH (e:Encounter)-[:PRESCRIBED]-(m:MedicationRequest)" + RET, schema) == [
        "wrong_endpoints"
    ]


def test_untyped_and_bracketless_patterns_are_unchecked(schema) -> None:
    for q in (
        f"{P}-->(e:Encounter){RET}",
        "MATCH (e:Encounter)<--(c:Condition)" + RET,
        f"{P}--(e:Encounter){RET}",
        f"{P}-[r]->(e:Encounter){RET}",
    ):
        r = join_shape(q, schema)
        assert [p["reason"] for p in r.patterns] == ["no relationship type (any type matches)"], q
        assert r.verdict == "unchecked" and r.coverage == 0.0


def test_variable_length_patterns(schema) -> None:
    assert ("Concept", "CODED_AS", "Concept") not in schema.patterns
    cases = {
        "MATCH (c:Condition)-[:CODED_AS*0..1]->(k:Concept)": "shape_ok",
        "MATCH (c:Condition)-[:CODED_AS*1]->(k:Concept)": "shape_ok",
        "MATCH (c:Condition)-[:CODED_AS*..1]->(k:Concept)": "shape_ok",
        "MATCH (k:Concept)-[:CODED_AS*0..1]->(c:Condition)": "wrong_direction",
        # zero length allowed and both ends Concept: the zero-length match (one node) is a fit
        "MATCH (a:Concept)-[:CODED_AS*0..1 {primary: true}]->(b:Concept)": "shape_ok",
        "MATCH (c:Condition)-[:CODED_AS*0]->(k:Concept)": "wrong_endpoints",
        "MATCH (a:Concept)-[:CODED_AS*0]->(b:Concept)": "shape_ok",
    }
    for q, want in cases.items():
        assert verdicts(q + RET, schema) == [want], q
    for q in (
        "MATCH (e:Encounter)-[:PRECEDES*]->(f:Encounter)",
        "MATCH (e:Encounter)-[:PRECEDES*1..3]->(f:Encounter)",
        "MATCH (e:Encounter)-[:PRECEDES*2]->(f:Encounter)",
        "MATCH (e:Encounter)-[:PRECEDES*0..]->(f:Encounter)",
    ):
        r = join_shape(q + RET, schema)
        assert [p["verdict"] for p in r.patterns] == ["unchecked"] and "more than one hop" in r.patterns[0][
            "reason"
        ]


def test_hops_parsing() -> None:
    assert _hops(None) == (1, 1)
    assert _hops("*") == (1, None)
    assert _hops("*3") == (3, 3)
    assert _hops("*..3") == (1, 3)
    assert _hops("* 0 .. 1") == (0, 1)
    assert _hops("*2..") == (2, None)


# ---- labels: multi-label, label-less, label tests, aliases ------------------------------------------
def test_multi_label_endpoints_match_on_any_label(schema, notes_schema) -> None:
    assert verdicts("MATCH (x:Condition:Encounter)-[:DURING]->(e:Encounter)" + RET, schema) == ["shape_ok"]
    assert verdicts("MATCH (x:Note|Mention)-[:MENTIONED_IN]->(n:Note)" + RET, notes_schema) == ["shape_ok"]
    assert verdicts(f"{P}-[:HAS_CONDITION|PRESCRIBED]->(m:MedicationRequest){RET}", schema) == ["shape_ok"]
    # a variable bound to different labels in different parts of the query: any label may fit
    q = "MATCH (x:Encounter) WITH count(x) AS k MATCH (x:Condition)-[:DURING]->(e:Encounter)" + RET
    assert verdicts(q, schema) == ["shape_ok"]
    # no label of the set fits in either direction
    assert verdicts("MATCH (x:Patient:Concept)-[:DURING]->(e:Encounter)" + RET, schema) == ["wrong_endpoints"]


def test_label_less_and_entity_endpoints_are_unchecked(schema) -> None:
    for q in (
        "MATCH (x)-[:DURING]->(e:Encounter)",
        "MATCH ()-[:DURING]->(e:Encounter)",
        "MATCH (x:Entity)-[:DURING]->(e:Encounter)",
        "MATCH (x:!Encounter)-[:DURING]->(e:Encounter)",
    ):
        r = join_shape(q + RET, schema)
        assert [p["reason"] for p in r.patterns] == ["an endpoint has no label in its scope"], q
        assert r.verdict == "unchecked" and r.coverage == 0.0


def test_labels_bound_elsewhere_reach_the_endpoint(schema) -> None:
    # a label from the variable's own node pattern in another clause
    assert verdicts(f"{P}-[:HAS_ENCOUNTER]->(e:Encounter) MATCH (e)-[:DURING]->(x:Condition){RET}", schema)[
        1
    ] == ("wrong_direction")
    # a label test in WHERE
    assert verdicts("MATCH (x)-[:DURING]->(e:Encounter) WHERE x:Condition" + RET, schema) == ["shape_ok"]
    # carried through collect/UNWIND and WITH x AS y
    q = "MATCH (c:Condition) WITH collect(c) AS cs UNWIND cs AS c2 MATCH (c2)-[:DURING]->(e:Encounter)" + RET
    assert verdicts(q, schema) == ["shape_ok"]
    q = "MATCH (c:Condition) WITH c AS cond MATCH (e:Encounter)-[:DURING]->(cond)" + RET
    assert verdicts(q, schema) == ["wrong_direction"]
    # a map key is not a label test
    assert verdicts("MATCH (x)-[:DURING]->(e:Encounter) RETURN {x: e.id} AS m", schema) == ["unchecked"]


def test_names_not_in_the_schema_are_left_to_the_hallucination_rate(schema) -> None:
    for q in (
        "MATCH (e:Visit)-[:DURING]->(f:Encounter)",
        f"{P}-[:TREATED_WITH]->(m:MedicationRequest)",
    ):
        r = join_shape(q + RET, schema)
        assert r.verdict == "unchecked" and "hallucination rate" in r.patterns[0]["reason"], q
        assert check(q + RET, schema).verdict == "hallucinated"


def test_patterns_inside_literals_and_comments_are_not_read(schema) -> None:
    q = (
        "MATCH (e:Encounter) WHERE e.id = '(a:Encounter)-[:PRESCRIBED]->(b:MedicationRequest)' "
        "// (x:A)-[:B]->(y:C)\n"
    )
    r = join_shape(q + RET, schema)
    assert r.patterns == [] and r.verdict == "unchecked" and r.coverage is None


def test_verdict_names_are_the_documented_ones(schema) -> None:
    seen = {
        join_shape(q, schema).verdict for q in [*WRONG_DIRECTION, *WRONG_ENDPOINTS, TEMPLATES["T01"].cypher]
    }
    assert seen <= set(SHAPE_VERDICTS)


# ---- the prompt's schema block is unchanged; the committed posthoc.json files are fresh ---------------
def test_frozen_schema_block_is_unchanged(cohort_schema, notes_schema_dict) -> None:
    """Adding the triples to the checker changed nothing the frozen prompt renders: the schema block of
    each graph hashes to what the committed NL→Cypher run recorded."""
    for run, sch in (("nl2cypher-v1", cohort_schema), ("nl2cypher-v2", notes_schema_dict)):
        config = json.loads((ROOT / "results" / run / "config.json").read_text(encoding="utf-8"))
        got = hashlib.sha256(schema_block(sch).encode("utf-8")).hexdigest()
        assert got == config["system_config"]["schema_block_sha256"], run
    assert set(cohort_schema) == {"entity_label", "labels", "relationship_types", "patterns"}


@pytest.mark.parametrize("run", ["nl2cypher-v1", "nl2cypher-v2"])
def test_committed_posthoc_json_recomputes_from_the_committed_predictions(
    run, cohort_schema, notes_schema_dict, cohort, cohort_notes
) -> None:
    run_dir = ROOT / "results" / run
    path = run_dir / posthoc.POSTHOC_FILE
    assert path.is_file(), f"run `medigraph eval posthoc join-shape results/{run}`"
    config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    v2 = config["suite"] == "v2"
    graph = (cohort_notes if v2 else cohort).graph
    assert graph.content_sha256() == config["graph_sha256"]
    table = posthoc.load_names_table(EVAL / "posthoc" / "names_v2.json") if v2 else None
    data = posthoc.nl2cypher_posthoc(
        run_dir, notes_schema_dict if v2 else cohort_schema, eval_dir=EVAL, names_table=table
    )
    text = json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n"
    assert path.read_text(encoding="utf-8") == text, (
        f"stale: run `medigraph eval posthoc join-shape results/{run}`"
    )
    assert (
        data["predictions_sha256"] == hashlib.sha256((run_dir / "predictions.jsonl").read_bytes()).hexdigest()
    )
    assert data["label"].startswith("post-hoc") and data["data_label"] == "synthetic"


def test_posthoc_rates_are_consistent_with_the_frozen_run() -> None:
    """The join-shape numbers count the same first-attempt queries the frozen metrics counted."""
    for run in ("nl2cypher-v1", "nl2cypher-v2"):
        ph = json.loads((ROOT / "results" / run / "posthoc.json").read_text(encoding="utf-8"))
        m = json.loads((ROOT / "results" / run / "metrics.json").read_text(encoding="utf-8"))
        nc = m["llm"]["nl2cypher"]
        fa = ph["join_shape"]["first_attempt"]
        assert ph["join_shape"]["n"] == nc["n"]
        assert fa["queries"] == nc["n"] - nc["no_query_count"]
        assert fa["error_count"] <= fa["queries"]
        empty = fa["by_run_status"].get("empty", {})
        assert sum(empty.values()) == round(nc["first_attempt"]["empty_result_rate"] * nc["n"])


def test_v2_concept_basis_equals_the_code_score() -> None:
    ph = json.loads((ROOT / "results" / "nl2cypher-v2" / "posthoc.json").read_text(encoding="utf-8"))
    m = json.loads((ROOT / "results" / "nl2cypher-v2" / "metrics.json").read_text(encoding="utf-8"))
    nb = ph["name_basis"]
    assert nb["equal_to_code_score"] is True
    code = {r["qid"]: r for r in m["per_question"]}
    for r in nb["per_question"]:
        assert (r["f1"], r["tp"], r["fp"], r["fn"]) == tuple(
            code[r["qid"]][k] for k in ("f1", "tp", "fp", "fn")
        )
    assert nb["headline_macro_f1_discriminative"]["value"] == m["headline_macro_f1_discriminative"]["value"]
