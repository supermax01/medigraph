"""-m neo4j: the canonical Cypher of every template on the cohort loaded into Neo4j gives the same answers
as the Python oracle, for every suite question, and each query finishes within 10 s. A consistency check
between two implementations by one author (D13), not validation. Synthetic data only."""

from __future__ import annotations

import time

import pytest

from medigraph import neo4j_io
from medigraph.cypher.templates import parse_question
from medigraph.eval import runner
from medigraph.eval.oracle import CypherOracle, PythonOracle
from tests.conftest import ROOT

pytestmark = pytest.mark.neo4j
EVAL = ROOT / "data" / "eval"
LIMIT_S = 10.0


@pytest.fixture(scope="module")
def driver(neo4j_driver, cohort):
    neo4j_io.wipe(neo4j_driver)
    neo4j_io.load(neo4j_driver, cohort.graph)
    return neo4j_driver


@pytest.fixture(scope="module")
def oracles(driver, cohort) -> tuple[PythonOracle, CypherOracle]:
    return PythonOracle(cohort.graph), CypherOracle(driver)


QUESTIONS = runner.load_questions(EVAL, "v1", "test") + runner.load_questions(EVAL, "v1", "dev")


def test_loaded_graph_is_the_cohort_graph(oracles, cohort) -> None:
    assert oracles[1].graph_sha256() == cohort.graph.content_sha256()


@pytest.mark.parametrize("q", QUESTIONS, ids=lambda q: q["qid"])
def test_cypher_oracle_equals_python_oracle(oracles, q) -> None:
    py, cy = oracles
    view = runner.question_view(q)
    t, shown = parse_question(view["text"])
    params = cy.params(t, shown)
    t0 = time.perf_counter()
    got = cy.run(t, view["patient"], params)
    took = time.perf_counter() - t0
    assert got == py.answer(view).items
    assert took < LIMIT_S, f"{q['qid']} ({t.id}) took {took:.2f} s"


def test_committed_oracle_cypher_predictions_are_fresh(oracles) -> None:
    rows = runner.read_jsonl(ROOT / "results" / "oracle-cypher-v1" / "predictions.jsonl")
    questions = {q["qid"]: q for q in runner.load_questions(EVAL, "v1", "test")}
    assert [r["qid"] for r in rows] == list(questions)
    for r in rows:
        assert (
            r["error"] is None
            and r["answer"] == oracles[1].answer(runner.question_view(questions[r["qid"]])).items
        )
