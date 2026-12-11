"""Question suite v1 (synthetic data): shape and caps, the step counts (D25), the dev-template path check
(D20), the template ids on the gold and Cypher sides, freshness of every suite file, and the lock."""

from __future__ import annotations

import hashlib
import json
import shutil
from collections import Counter

import pytest

from medigraph.cypher.templates import TEMPLATES as CYPHER
from medigraph.cypher.templates import parse_question
from medigraph.eval import multihop
from medigraph.eval.runner import LockError, verify_lock
from medigraph.gold import suite as gold_suite
from medigraph.gold.raw import read_inputs
from medigraph.gold.templates import PLANNED_TEST, TEMPLATES, Hop, shared_paths, walks
from tests.conftest import ROOT

EVAL = ROOT / "data" / "eval"


def _jsonl(name: str) -> list[dict]:
    return [json.loads(x) for x in (EVAL / name).read_text(encoding="utf-8").splitlines() if x.strip()]


@pytest.fixture(scope="module")
def questions() -> list[dict]:
    return _jsonl(gold_suite.QUESTIONS)


@pytest.fixture(scope="module")
def gold() -> dict[str, dict]:
    return {r["qid"]: r for r in _jsonl(gold_suite.GOLD)}


@pytest.fixture(scope="module")
def dev() -> list[dict]:
    return _jsonl(gold_suite.DEV_QUESTIONS)


@pytest.fixture(scope="module")
def selection() -> dict:
    return json.loads((EVAL / gold_suite.SELECTION).read_text(encoding="utf-8"))


# ---- freshness and the lock ----------------------------------------------------------------------
def test_suite_files_regenerate_identically(monkeypatch) -> None:
    """`medigraph gold --cohort data/cohort --out data/eval --suite v1` gives the committed files."""
    monkeypatch.chdir(ROOT)
    raw, _ = read_inputs(["data/cohort"])
    manifest = hashlib.sha256((ROOT / "data" / "MANIFEST.cohort.json").read_bytes()).hexdigest()
    fresh = gold_suite.suite_texts(raw, manifest)
    assert set(fresh) == {*gold_suite.DATA_FILES, gold_suite.LOCK}
    for name, text in fresh.items():
        assert (EVAL / name).read_text(encoding="utf-8") == text, f"stale {name}: rerun `medigraph gold`"


def test_lock_matches_and_refuses_a_changed_file(tmp_path) -> None:
    lock = verify_lock(EVAL, "v1")
    assert lock["data_label"] == "synthetic" and set(lock["files"]) == set(gold_suite.DATA_FILES)
    copy = tmp_path / "eval"
    shutil.copytree(EVAL, copy)
    q = copy / gold_suite.QUESTIONS
    q.write_text(q.read_text(encoding="utf-8").replace("Which", "Whcih", 1), encoding="utf-8")
    with pytest.raises(LockError, match=r"questions_v1\.jsonl"):
        verify_lock(copy, "v1")


def test_every_eval_file_is_labelled_synthetic() -> None:
    for name in (gold_suite.CODING_MAP, gold_suite.SELECTION, gold_suite.LOCK):
        assert json.loads((EVAL / name).read_text(encoding="utf-8"))["data_label"] == "synthetic", name
    for folder in (EVAL, EVAL / "gold"):
        assert "synthetic" in (folder / "README.md").read_text(encoding="utf-8").lower()


# ---- shape and caps ------------------------------------------------------------------------------
def test_suite_shape(questions, gold, selection) -> None:
    final = selection["final_test_templates"]
    per_template = Counter(q["template"] for q in questions)
    assert len(questions) == selection["questions"] == sum(per_template.values())
    assert set(per_template) == set(final)
    assert all(n <= gold_suite.PER_TEMPLATE for n in per_template.values())
    # 10 per template, unless its own candidates run out under the per-(template, patient) cap (T04).
    for t, n in per_template.items():
        assert n == min(gold_suite.PER_TEMPLATE, selection["templates"][t]["max_under_caps"]), t
    assert [q["qid"] for q in questions] == sorted(gold)
    assert sum(g["discriminative"] for g in gold.values()) == selection["discriminative"]
    assert selection["discriminative"] >= 50  # the plan's floor for v1; the exact count is reported


def test_caps(questions, dev) -> None:
    by_tp = Counter((q["template"], q["patient"]) for q in questions)
    by_p = Counter(q["patient"] for q in questions)
    assert max(by_tp.values()) <= gold_suite.PER_TEMPLATE_PATIENT
    assert max(by_p.values()) <= gold_suite.PER_PATIENT
    dev_tp = Counter((q["template"], q["patient"]) for q in dev)
    assert max(dev_tp.values()) <= gold_suite.PER_TEMPLATE_PATIENT


def _key(q: dict) -> tuple:
    return (q["patient"], tuple(sorted((k, json.dumps(v, sort_keys=True)) for k, v in q["params"].items())))


def test_dev_questions_share_no_patient_params_pair_with_test(questions, dev) -> None:
    test_pairs = {
        (q["patient"], tuple(v.get("code") or v.get("date") for v in q["params"].values())) for q in questions
    }
    for q in dev:
        assert (
            q["patient"],
            tuple(v.get("code") or v.get("date") for v in q["params"].values()),
        ) not in test_pairs
        assert q["split"] == "dev"


def test_question_text_has_no_codes_and_no_answers(questions, gold, dev) -> None:
    for q in questions + dev:
        assert "|" not in q["text"] and "http" not in q["text"], q["qid"]
        assert "gold" not in q and "answer" not in q
        for p in q["params"].values():
            assert ("code" in p) != ("date" in p)
            if "code" in p:
                assert f'"{p["display"]}"' in q["text"]
    for q in questions:
        g = gold[q["qid"]]
        assert 1 <= len(g["gold"]) <= 15
        assert set(g["evidence"]) == set(g["gold"]) and all(g["evidence"].values())
        assert g["discriminative"] == all(sorted(s) != g["gold"] for s in g["shortcuts"].values())
        assert len(g["shortcuts"]) >= 2  # D26: 2-3 shortcuts per template


def test_template_ids_match_on_gold_and_cypher_sides(questions, dev) -> None:
    """Every question parses, from its text alone, to the template and parameters gold wrote it from."""
    for q in questions + dev:
        t, shown = parse_question(q["text"])
        assert t.id == q["template"], q["qid"]
        expect = {k: v.get("display", v.get("date")) for k, v in q["params"].items()}
        assert shown == expect, q["qid"]
        assert [k for k, _ in t.params] == [p.name for p in TEMPLATES[t.id].params]
        assert t.wording == TEMPLATES[t.id].wording
    used = {q["template"] for q in questions + dev}
    assert used <= set(CYPHER) <= set(TEMPLATES)
    assert set(TEMPLATES) - set(CYPHER) == {"D3"}  # the organization template has no Cypher (no names)


def test_hops_field_equals_the_step_table(questions, dev) -> None:
    for q in questions + dev:
        t = TEMPLATES[q["template"]]
        assert q["hops"] == {"traversals": t.traversals, "temporal_joins": t.temporal_joins, "steps": t.steps}
        assert q["needs_notes"] is False


# ---- selection record ----------------------------------------------------------------------------
def test_selection_records_every_replacement(selection) -> None:
    templates = selection["templates"]
    for tid in PLANNED_TEST:
        status = templates[tid]["status"]
        assert status in ("kept", "replaced"), tid
        if status == "replaced":
            assert templates[tid]["reasons"], tid
            r = templates[tid]["replaced_by"]
            if r is not None:
                assert templates[r]["status"] == "used" and templates[r]["replaces"] == tid
    final = selection["final_test_templates"]
    for tid in final:
        t = TEMPLATES[tid]
        assert t.meets_d25 and templates[tid]["candidates"] >= gold_suite.MIN_FEASIBLE
        assert templates[tid]["discriminative_rate"] >= gold_suite.MIN_DISCRIMINATIVE_RATE
    assert "T01" not in final  # 2 steps: fails D25 (docs/questions.md)


# ---- D25 step counts: canonical Cypher against the declared table --------------------------------
@pytest.mark.parametrize("tid", sorted(CYPHER))
def test_step_counts_and_hops_equal_the_declared_table(tid) -> None:
    shape = multihop.parse(CYPHER[tid].cypher)
    t = TEMPLATES[tid]
    assert (shape.traversals, shape.temporal_joins) == (t.traversals, t.temporal_joins)
    parsed = sorted((h.src, h.src_label, h.type, h.dst, h.dst_label) for h in shape.hops)
    declared = sorted((h.src, h.src_label, h.type, h.dst, h.dst_label) for h in t.hops)
    assert parsed == declared
    assert shape.patient_hops >= 1 and shape.answer_hop is not None


def test_final_test_templates_meet_d25(selection) -> None:
    for tid in selection["final_test_templates"]:
        assert multihop.parse(CYPHER[tid].cypher).meets_d25, tid
    assert not multihop.parse(CYPHER["T01"].cypher).meets_d25


def test_step_parser_rules() -> None:
    q = """
    MATCH (p:Patient {id: $patient})-[:PRESCRIBED]->(m:MedicationRequest)-[:CODED_AS]->(k:Concept {id: $d})
    WITH p, min(m.start_ms) AS t0, collect(m) AS ms
    UNWIND ms AS m2
    MATCH (p)-[:HAS_ENCOUNTER]->(e:Encounter)<-[:DURING]-(m2)
    WHERE e.start_ms > t0 AND e.start_ms < $before_ms AND m2.category = 'x|y < z'
    MATCH (m2)-[:REASON]->(x)-[:CODED_AS*0..1]->(r:Concept)
    MATCH (m2)-[:CODED_AS]->(a:Concept)
    RETURN DISTINCT a.system_uri + '|' + a.code AS answer
    """
    s = multihop.parse(q)
    assert s.patient_hops == 2  # PRESCRIBED, HAS_ENCOUNTER
    assert s.answer_var == "a" and s.answer_hop is not None and s.answer_hop.src == "m"  # m2 is m (UNWIND)
    # m-CODED_AS->k, m-DURING->e, m-REASON->x count; *0..1 and the answer projection do not.
    assert s.traversals == 3
    # e.start_ms > t0 is a join; e.start_ms < $before_ms is a filter; the literal is ignored.
    assert s.temporal_joins == 1 and s.steps == 4 and s.meets_d25


# ---- D20: dev templates share no run of 3 hops with a test template ------------------------------
def test_dev_templates_share_no_path_with_test_templates(selection) -> None:
    final_test = [TEMPLATES[t] for t in selection["final_test_templates"]]
    for did in selection["final_dev_templates"]:
        for test in final_test:
            assert not shared_paths(TEMPLATES[did], test), (did, test.id)
            # and the same on the hops parsed from the Cypher itself
            dh = [
                Hop(h.src, h.src_label, h.type, h.dst, h.dst_label)
                for h in multihop.parse(CYPHER[did].cypher).hops
            ]
            th = [
                Hop(h.src, h.src_label, h.type, h.dst, h.dst_label)
                for h in multihop.parse(CYPHER[test.id].cypher).hops
            ]
            assert not walks(dh) & walks(th), (did, test.id)


def test_path_check_catches_a_shared_run() -> None:
    """D2 shares T08's run Concept <- Encounter <- Condition -> Concept; D1 (2 hops) can share none."""
    assert shared_paths(TEMPLATES["D2"], TEMPLATES["T08"])
    assert not shared_paths(TEMPLATES["D1"], TEMPLATES["R4"])
    assert walks([]) == set()


def test_dev_replacements_are_recorded(selection) -> None:
    t = selection["templates"]
    assert t["D3"]["status"] == "replaced" and "cannot be quoted" in t["D3"]["reasons"][0]
    assert t[t["D3"]["replaced_by"]]["replaces"] == "D3"
