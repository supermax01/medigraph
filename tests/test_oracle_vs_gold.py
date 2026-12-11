"""The Python oracle over the cohort graph against gold from raw FHIR, on every question of suite v1.

Agreement is a graph construction check, not question answering (D13). Misses must equal the list in
docs/eval-disagreements.md; gold is never edited toward the graph. The first comparison, before any
reconciliation, is recorded there too. Synthetic data only.
"""

from __future__ import annotations

import re

import pytest

from medigraph.eval import runner
from medigraph.eval.oracle import PythonOracle
from tests.conftest import ROOT

EVAL = ROOT / "data" / "eval"
DOC = ROOT / "docs" / "eval-disagreements.md"
LINE = re.compile(r"^- Known oracle-python misses on suite v1: (?P<misses>.+?)\.?$", re.MULTILINE)


def documented_misses() -> set[str]:
    m = LINE.search(DOC.read_text(encoding="utf-8"))
    assert m, f"{DOC} must state the known oracle-python misses on suite v1"
    text = m["misses"].strip()
    return set() if text == "none" else {x.strip(" `") for x in text.split(",")}


@pytest.fixture(scope="module")
def oracle(cohort) -> PythonOracle:
    return PythonOracle(cohort.graph)


def _f1s(oracle: PythonOracle, split: str) -> dict[str, float]:
    """Each question's F1, scored exactly as ``medigraph eval score`` scores it."""
    coding = runner.load_coding_map(EVAL, "v1")
    gold = runner.load_answers(EVAL, "v1", split)
    out = {}
    for q in runner.load_questions(EVAL, "v1", split):
        _, score = runner.score_answer(oracle.answer(runner.question_view(q)).items, gold[q["qid"]], coding)
        out[q["qid"]] = score.f1
    return out


def test_python_oracle_agrees_with_gold_on_suite_v1(oracle) -> None:
    f1 = _f1s(oracle, "test")
    misses = {q for q, v in f1.items() if v < 1.0}
    assert misses == documented_misses(), sorted(misses)


def test_python_oracle_agrees_with_gold_on_dev_questions(oracle) -> None:
    assert all(v == 1.0 for v in _f1s(oracle, "dev").values())


def test_committed_oracle_python_predictions_are_fresh(oracle) -> None:
    rows = runner.read_jsonl(ROOT / "results" / "oracle-python-v1" / "predictions.jsonl")
    questions = {q["qid"]: q for q in runner.load_questions(EVAL, "v1", "test")}
    assert [r["qid"] for r in rows] == list(questions)
    for r in rows:
        assert r["error"] is None
        assert r["answer"] == oracle.answer(runner.question_view(questions[r["qid"]])).items, r["qid"]
