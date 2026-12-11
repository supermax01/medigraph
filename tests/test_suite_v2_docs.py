"""The suite-v2 numbers quoted in docs and the README match selection_v2.json and the templates, so the
hand-written tables cannot drift from the frozen suite (the v1 counterpart is in test_m6a_review.py).
Synthetic data only."""

from __future__ import annotations

import json
import re

import pytest

from medigraph.gold import suite as gold_suite
from medigraph.gold.templates import NOTE_RESERVES, PLANNED_TEST_V2, TEMPLATES
from tests.conftest import ROOT
from tests.test_m6a_review import _table

EVAL = ROOT / "data" / "eval"
QUESTIONS_MD = ROOT / "docs" / "questions.md"


@pytest.fixture(scope="module")
def selection() -> dict:
    return json.loads((EVAL / gold_suite.SELECTION_V2).read_text(encoding="utf-8"))


def flat(path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


def test_v2_step_and_selection_tables_match(selection) -> None:
    doc = QUESTIONS_MD.read_text(encoding="utf-8")
    final, per_t = selection["final_test_templates"], selection["per_template"]
    steps = _table(doc, "| id | note question (the patient is given separately) |")
    assert {r[0] for r in steps} == {*PLANNED_TEST_V2, *NOTE_RESERVES}
    for tid, wording, trav, temp, total, in_v2 in steps:
        t = TEMPLATES[tid]
        assert t.needs_notes and (int(trav), int(temp), int(total)) == (
            t.traversals,
            t.temporal_joins,
            t.steps,
        )
        assert wording == t.wording, tid
        assert in_v2.startswith("**yes**") == (tid in final), tid
        if tid in final:
            assert f"({per_t[tid]})" in in_v2, tid
    sel = _table(doc, "| v2 template | candidates | patients | discriminative | rate | decision |")
    assert {r[0] for r in sel} == {r[0] for r in steps}
    for tid, cand, pats, disc, rate, decision in sel:
        s = selection["templates"][tid]
        assert (int(cand), int(pats), int(disc)) == (s["candidates"], s["patients"], s["discriminative"]), tid
        assert rate == f"{s['discriminative'] / s['candidates']:.3f}", tid
        if s.get("replaced_by"):
            assert f"replaced by {s['replaced_by']}" in decision
    eq = _table(doc, "| v2 template | first shortcut | second shortcut |")
    for tid, first, second in eq:
        s = selection["templates"][tid]
        for cell, (name, _) in zip((first, second), TEMPLATES[tid].shortcuts, strict=True):
            assert cell == f"`{name}`: {s['shortcut_equals_gold'][name]} of {s['candidates']}", (tid, cell)
    best = _table(doc, "| v2 template | questions | mean best-shortcut F1 |")
    bs = selection["best_shortcut_f1"]["per_template"]
    assert {r[0] for r in best} == set(bs)
    for tid, n, mean, low, high, flagged in best:
        v = bs[tid]
        assert [n, mean, low, high, flagged] == [
            str(v["questions"]),
            f"{v['mean']:.3f}",
            f"{v['min']:.3f}",
            f"{v['max']:.3f}",
            str(v["at_or_above_flag"]),
        ], tid


def test_v2_counts_in_prose_match(selection) -> None:
    n, disc, comb = selection["questions"], selection["discriminative"], selection["combined_with_v1"]
    doc, readme, plan = flat(QUESTIONS_MD), flat(ROOT / "README.md"), flat(ROOT / "docs" / "PLAN.md")
    assert (
        f"**{n} test questions**, all from **R7**, **all {disc} discriminative**, "
        f"over {selection['patients']} patients" in doc
    )
    assert (
        f"v1 has {comb['v1_discriminative']} and v2 has {disc}, so **{comb['discriminative']}: met**" in doc
    )
    assert f"mean set-F1 of {selection['best_shortcut_f1']['mean']:.3f} on the {n} questions" in doc
    assert (
        f"{n} questions, all discriminative" in readme and f"{comb['discriminative']} questions are" in readme
    )
    assert f"Suite v2 frozen: {n} questions" in readme
    assert (
        f"suite v2 is frozen with {n} questions" in plan
        and f"{comb['discriminative']} questions are discriminative" in plan
    )
    assert comb["met"]


def test_v2_doc_states_the_reserves_were_written_after_t05_and_t10_failed() -> None:
    doc = flat(QUESTIONS_MD)
    assert "written **after** T05 and T10 failed and **before** their own counts were computed" in doc
    assert "Their outcome was predictable from the injector's design" in doc
    assert re.search(r"target was \*\*20 questions from T05 and T10\. It was missed\*\*", doc)


def test_v2_runs_carry_the_v2_shortcut_reference(selection) -> None:
    """Every committed v2 run shows the v2 best-shortcut reference (the mean over the 10 questions)."""
    from tests.test_eval_report import COMMITTED_RUNS

    v2 = [n for n in COMMITTED_RUNS if n.endswith("-v2")]
    assert {"oracle-python-v2", "oracle-cypher-v2"} <= set(v2)
    for name in v2:
        m = json.loads((ROOT / "results" / name / "metrics.json").read_text(encoding="utf-8"))
        assert m["suite"] == "v2" and m["n"]["questions"] == selection["questions"]
        assert round(m["shortcut_reference"]["macro_f1_all"], 4) == selection["best_shortcut_f1"]["mean"]
