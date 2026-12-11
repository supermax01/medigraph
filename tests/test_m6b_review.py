"""One test per defect confirmed in the review of M6b (note templates T05 and T10, suite v2 frozen, the v2
oracles and v2 run support, 2026-12-11). Each docstring quotes the finding's title. Two findings are
covered elsewhere: the F1 sensitivity checks for v2 are the suite-parametrized tests in
tests/test_eval_runner.py, and the neo4j test that left the database empty is fixed in
tests/test_suite_v2_neo4j.py, with its regression test defined after it there. Synthetic data only."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest

from medigraph.cypher.templates import TEMPLATES as CYPHER
from medigraph.eval import report, runner
from medigraph.gold import suite as gold_suite
from medigraph.gold.notes import read_seeds
from medigraph.gold.raw import read_inputs
from medigraph.gold.templates import NOTE_RESERVES, PLANNED_TEST_V2, TEMPLATES
from tests.conftest import COHORT_DIR, NOTES_DIR, ROOT, SEEDS
from tests.test_eval_report import COMMITTED_RUNS

EVAL = ROOT / "data" / "eval"
RXNORM = "http://www.nlm.nih.gov/research/umls/rxnorm|"
V2_ORACLE_RUNS = ("oracle-python-v2", "oracle-cypher-v2")
V1_ORACLE_RUNS = ("oracle-python-v1", "oracle-cypher-v1")


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def flat(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


@pytest.fixture(scope="module")
def selection() -> dict:
    return json.loads((EVAL / gold_suite.SELECTION_V2).read_text(encoding="utf-8"))


def _load(name: str, file: str) -> dict:
    return json.loads((ROOT / "results" / name / file).read_text(encoding="utf-8"))


# ---- max_per_patient_with_v1 ---------------------------------------------------------------------
def test_max_per_patient_with_v1_counts_v2_patients_only(selection) -> None:
    """Review finding "max_per_patient_with_v1 test checks a different quantity than the code computes, and
    passes only by coincidence". The field is the largest v1+v2 count among the patients v2 chose; a
    patient who is only in v1 must not set it (in v1, three patients already have 6, the cap)."""
    assert gold_suite.max_with_earlier(Counter({"a": 2, "b": 1}), Counter({"a": 3, "c": 6})) == 5
    assert gold_suite.max_with_earlier(Counter(), Counter({"c": 6})) == 0

    # The frozen suites: the field equals the largest v1+v2 count over v2's own patients.
    v1, v2 = _jsonl(EVAL / gold_suite.QUESTIONS), _jsonl(EVAL / gold_suite.QUESTIONS_V2)
    both = Counter(q["patient"] for q in v1 + v2)
    assert selection["max_per_patient_with_v1"] == max(both[p] for p in {q["patient"] for q in v2})

    # Built end to end with a v1 whose only questions are 6 for a patient v2 cannot choose (not in the
    # cohort): the v2 patients have no v1 question, so the field is v2's own maximum, not that 6.
    cohort, _ = read_inputs([COHORT_DIR])
    notes, _ = read_inputs([NOTES_DIR])
    only_v1 = [{"qid": f"v1-{i:03d}", "patient": "Patient/only-in-v1"} for i in range(1, 7)]
    fake_v1 = {
        gold_suite.QUESTIONS: only_v1,
        gold_suite.GOLD: _jsonl(EVAL / gold_suite.GOLD),
        gold_suite.DEV_QUESTIONS: _jsonl(EVAL / gold_suite.DEV_QUESTIONS),
    }
    built = gold_suite.build_suite_v2(cohort, notes, read_seeds(SEEDS), v1=fake_v1)[gold_suite.SELECTION_V2]
    assert built["max_per_patient_with_v1"] == built["max_per_patient"] < 6


# ---- "findings" and the RxNorm items in gold -----------------------------------------------------
def test_note_questions_name_the_medications_gold_holds(selection) -> None:
    """Review finding "v2 questions ask for "findings", but gold includes medication (RxNorm) codes". The
    note vocabulary has OTC medications, which are seeded and denied like findings and are gold items, so
    every note template asks for "findings or medications", on the gold side and the Cypher side; the
    docs say so and give the count of v2 questions with a medication in gold."""
    seeds = read_seeds(SEEDS)
    assert any(s["concept"].startswith(RXNORM) and s["assertion"] == "negated" for s in seeds)
    assert any(s["concept"].startswith(RXNORM) and s["assertion"] == "present" for s in seeds)
    for tid in (*PLANNED_TEST_V2, *NOTE_RESERVES):
        assert TEMPLATES[tid].wording.startswith("Which findings or medications were "), tid
        assert CYPHER[tid].wording == TEMPLATES[tid].wording, tid
        assert selection["templates"][tid]["wording"] == TEMPLATES[tid].wording, tid
    questions = {q["qid"]: q for q in _jsonl(EVAL / gold_suite.QUESTIONS_V2)}
    gold = _jsonl(EVAL / gold_suite.GOLD_V2)
    with_drug = [g["qid"] for g in gold if any(i.startswith(RXNORM) for i in g["gold"])]
    assert with_drug == ["v2-001", "v2-006"]  # the frozen suite: a reader of the docs is told which
    for qid in with_drug:
        assert "findings or medications" in questions[qid]["text"], qid
    n = len(questions)
    doc = flat(ROOT / "docs" / "questions.md")
    assert f"In suite v2, {len(with_drug)} of the {n} questions have a medication in their gold answer" in doc
    assert "v2-001 (its only item) and v2-006 (one of two)" in doc
    assert f"{len(with_drug)} of the {n} gold answers hold a medication" in flat(ROOT / "README.md")


# ---- oracle wording per suite --------------------------------------------------------------------
def test_oracle_text_is_true_for_each_suite() -> None:
    """Review finding "Oracle wording in the generated text claims gold-equal answers and raw-FHIR gold,
    which is false for v2 (0.867, gold from seeds)". The v2 oracle files say where v2 gold comes from,
    that the oracles depend on the note extractor, and which questions are below F1 1.0; none of them
    claims the same answers as gold. The v1 files keep that claim, which holds there (every question
    exact). Each committed oracle README.md is what the runner writes now, and the README block's oracle
    sentence makes the "same answers" claim for v1 only."""
    for name in V2_ORACLE_RUNS:
        m, config = _load(name, "metrics.json"), _load(name, "config.json")
        misses = runner.below_one(m)
        assert misses == ["v2-003", "v2-008"] and m["exact_match_rate"] < 1.0
        table = (ROOT / "results" / name / "TABLE1.md").read_text(encoding="utf-8")
        readme = (ROOT / "results" / name / "README.md").read_text(encoding="utf-8")
        for text in (table, readme, m["about"]):
            assert "same answers as gold" not in text and "computed from raw FHIR" not in text, name
            assert "injected-note seeds plus the raw FHIR" in text and "held-out form" in text, name
            assert "notes medigraph wrote itself" in text, name
        for text in (table, readme):
            assert ", ".join(misses) in text and "docs/eval-disagreements.md" in text, name
        assert readme == runner.results_readme(config, m), f"stale {name}/README.md"
    for name in V1_ORACLE_RUNS:
        m, config = _load(name, "metrics.json"), _load(name, "config.json")
        assert m["exact_match_rate"] == 1.0 and not runner.below_one(m)
        table = (ROOT / "results" / name / "TABLE1.md").read_text(encoding="utf-8")
        assert "gives the same answers as gold, a separate reading of the raw FHIR" in table
        assert "computed from raw FHIR" in m["about"] and "seeds" not in m["about"]
        assert (ROOT / "results" / name / "README.md").read_text(encoding="utf-8") == runner.results_readme(
            config, m
        )

    # A v1 oracle run with a miss no longer claims the same answers as gold either.
    m = dict(_load("oracle-python-v1", "metrics.json"))
    m["per_question"] = [dict(r) for r in m["per_question"]]
    m["per_question"][0]["f1"] = 0.5
    assert "same answers as gold" not in runner.table1(m) and m["per_question"][0]["qid"] in runner.table1(m)

    # The README block: the v1 claim is made for v1 only; the v2 sentence states the misses.
    lines = report.block([ROOT / "results" / n for n in COMMITTED_RUNS]).splitlines()
    header = next(x for x in lines if x.startswith("Oracle rows"))
    v1_part, v2_part = header.split("On suite v2", 1)
    assert "On suite v1 they show that the graph" in v1_part and "same answers as gold" in v1_part
    assert "same answers as gold" not in v2_part and "injected-note seeds plus the raw FHIR" in v2_part
    assert "v2-003, v2-008" in v2_part


# ---- docs/notes.md: how often a reason-encounter note holds a denied fact -------------------------
def test_notes_doc_gives_the_t05_denied_fact_count(selection) -> None:
    """Review finding "docs/notes.md says a reason-encounter note "rarely" holds a denied fact; the data
    says about 43%". The doc gives the count from the selection file instead: ignoring negation equals
    gold exactly when those notes hold no denied fact (no concept is seeded twice for a patient, N4)."""
    t05 = selection["templates"]["T05"]
    cand, none = t05["candidates"], t05["shortcut_equals_gold"]["ignore_assertion"]
    doc = flat(ROOT / "docs" / "notes.md")
    assert "rarely holds a denied fact" not in doc
    assert f"on {none} of the {cand} T05 candidates they hold none" in doc
    assert f"(the other {cand - none} do hold one)" in doc
    assert f"`ignore_assertion`: {none} of {cand}" in flat(ROOT / "docs" / "questions.md")
