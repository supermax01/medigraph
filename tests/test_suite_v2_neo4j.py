"""-m neo4j: suite v2 (the note questions) on the graph built with the injected notes, loaded into Neo4j.

The canonical Cypher gives the same answers as the Python oracle on every v2 question and on every
candidate of every note template, each query within 10 s, and the committed oracle-cypher-v2 results
re-run to the same answers. A consistency check between two implementations by one author (D13), not
validation. The module loads the notes graph itself (wiping the database), and the v1 modules
(tests/test_suite_neo4j.py, tests/test_llm_replay.py) load the plain cohort graph themselves, so the
order the modules run in does not matter. The one test that loads the plain cohort graph puts the notes
graph back when it ends, because the module-scoped fixtures never reload it. Synthetic data only.
"""

from __future__ import annotations

import re
import time

import pytest

from medigraph import neo4j_io
from medigraph.cypher.templates import parse_question
from medigraph.eval import runner
from medigraph.eval.oracle import CypherOracle, PythonOracle
from medigraph.eval.systems import NotesMissing, RunContext
from tests.conftest import ROOT
from tests.test_suite_v2 import _POOLS, NOTE_TEMPLATES, NOTES_GRAPH_SHA256, _not_discriminative

pytestmark = pytest.mark.neo4j
EVAL = ROOT / "data" / "eval"
LIMIT_S = 10.0
QUESTIONS = runner.load_questions(EVAL, "v2", "test")


@pytest.fixture(scope="module")
def driver(neo4j_driver, cohort_notes):
    neo4j_io.wipe(neo4j_driver)
    neo4j_io.load(neo4j_driver, cohort_notes.graph)
    return neo4j_driver


@pytest.fixture(scope="module")
def oracles(driver, cohort_notes) -> tuple[PythonOracle, CypherOracle]:
    return PythonOracle(cohort_notes.graph), CypherOracle(driver)


def test_loaded_graph_is_the_notes_graph(oracles) -> None:
    assert oracles[1].graph_sha256() == NOTES_GRAPH_SHA256 and oracles[1].has_injected_notes()


@pytest.mark.parametrize("q", QUESTIONS, ids=lambda q: q["qid"])
def test_cypher_oracle_equals_python_oracle_on_v2(oracles, q) -> None:
    py, cy = oracles
    view = runner.question_view(q)
    t, shown = parse_question(view["text"])
    params = cy.params(t, shown)
    t0 = time.perf_counter()
    got = cy.run(t, view["patient"], params)
    took = time.perf_counter() - t0
    assert got == py.answer(view).items
    assert took < LIMIT_S, f"{q['qid']} ({t.id}) took {took:.2f} s"


@pytest.mark.parametrize("tid", NOTE_TEMPLATES)
def test_cypher_equals_python_on_every_note_candidate(oracles, tid) -> None:
    """Every candidate of T05, T10, R7 and R8, not only the questions the suite kept."""
    py, cy = oracles
    _not_discriminative(tid)  # fills _POOLS
    from medigraph.gold.templates import TEMPLATES

    t = TEMPLATES[tid]
    for c in _POOLS[tid].candidates:
        shown = {p.name: text for p, (_, text) in zip(t.params, c.shown, strict=True)}
        q = {"text": t.wording.format(**shown), "patient": c.patient}
        assert cy.answer(q).items == py.answer(q).items, (tid, c.patient, c.params)


def test_note_templates_pass_the_checker_and_explain_on_the_notes_graph(driver, cohort_notes) -> None:
    """The good set of the M7 checker-vs-EXPLAIN check, for the note templates on their own graph."""
    from medigraph.cypher.templates import TEMPLATES as CYPHER
    from medigraph.cypher_check import Schema, check
    from medigraph.nl2cypher import Neo4jExecutor

    schema = Schema.from_dict(neo4j_io.schema_from_graph(cohort_notes.graph))
    ex = Neo4jExecutor(driver)
    for tid in NOTE_TEMPLATES:
        assert check(CYPHER[tid].cypher, schema).verdict == "ok", tid
        e = ex.explain(CYPHER[tid].cypher, {"patient": "Patient/x"})
        assert e["ok"] and not e["unknown_kinds"], (tid, e)


def test_committed_oracle_cypher_v2_predictions_are_fresh(oracles) -> None:
    rows = runner.read_jsonl(ROOT / "results" / "oracle-cypher-v2" / "predictions.jsonl")
    assert [r["qid"] for r in rows] == [q["qid"] for q in QUESTIONS]
    by_qid = {q["qid"]: q for q in QUESTIONS}
    for r in rows:
        assert (
            r["error"] is None
            and r["answer"] == oracles[1].answer(runner.question_view(by_qid[r["qid"]])).items
        )


def test_cypher_oracle_refuses_v2_on_a_database_without_injected_notes(
    neo4j_driver, cohort, cohort_notes, monkeypatch
) -> None:
    """With the plain cohort graph loaded, a v2 Cypher-oracle run stops before the first question.

    The module's ``driver`` and ``oracles`` fixtures are module-scoped, so pytest builds them once and
    never reloads the database for a later test. This test therefore puts the notes graph back itself
    when it ends, even when it fails, so any test after it still runs against the notes graph."""
    neo4j_io.wipe(neo4j_driver)
    neo4j_io.load(neo4j_driver, cohort.graph)
    try:
        ctx = RunContext(notes_required=True)
        monkeypatch.setattr(RunContext, "neo4j_driver", lambda self: neo4j_driver)
        monkeypatch.setattr(CypherOracle, "close", lambda self: None)  # the session's driver stays open
        with pytest.raises(NotesMissing, match=re.escape("neo4j load out/cohort_notes.json --wipe")):
            CypherOracle.from_context(ctx)
    finally:
        neo4j_io.wipe(neo4j_driver)
        neo4j_io.load(neo4j_driver, cohort_notes.graph)


def test_refusal_test_leaves_the_notes_graph_loaded(oracles, cohort_notes) -> None:
    """Review finding "Last v2 neo4j test wipes the database, and the docstring wrongly says the module
    fixtures reload it". Defined after the refusal test on purpose: the module-scoped ``oracles`` fixture
    is not rebuilt, so this test sees whatever the refusal test left behind, and that must be the notes
    graph with its injected notes, answering a v2 question as the Python oracle does."""
    py, cy = oracles
    assert cy.graph_sha256() == NOTES_GRAPH_SHA256 and cy.has_injected_notes()
    view = runner.question_view(QUESTIONS[0])
    want = py.answer(view).items
    assert want and cy.answer(view).items == want
