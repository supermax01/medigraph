"""Question suite v2, the note questions (M6b; synthetic data): freshness and the lock, shape and the caps
shared with v1, the selection record, the combined discriminative floor, step counts, the dev-template
path check, gold from seeds only, the Python oracle against gold (misses explained by bucket) and
`medigraph eval run --suite v2` on the graph built with the injected notes.

All data is synthetic: Synthea patients plus notes medigraph wrote itself. Oracle agreement is a graph
construction check, not question answering; on note questions it also depends on what the extractor
found, so a fact written in a held-out form is missed by design (D17).
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
from collections import Counter

import pytest

from medigraph import cli
from medigraph.cypher.templates import TEMPLATES as CYPHER
from medigraph.cypher.templates import parse_question
from medigraph.eval import multihop, runner
from medigraph.eval.oracle import PythonOracle
from medigraph.eval.runner import LockError, verify_lock
from medigraph.eval.systems import NotesMissing, RunContext
from medigraph.gold import suite as gold_suite
from medigraph.gold.notes import read_seeds
from medigraph.gold.raw import RawIndex, read_inputs
from medigraph.gold.templates import (
    NOTE_RESERVES,
    PLANNED_TEST_V2,
    TEMPLATES,
    Hop,
    records,
    shared_paths,
    walks,
)
from tests.conftest import COHORT_DIR, NOTES_DIR, ROOT, SEEDS

EVAL = ROOT / "data" / "eval"
DOC = ROOT / "docs" / "eval-disagreements.md"
NOTES_GRAPH_SHA256 = "922512214d81cc997e54d1215ab75d848ef0f67a68b9386091c5b3be2adf59d7"
NOTE_TEMPLATES = (*PLANNED_TEST_V2, *NOTE_RESERVES)


def _jsonl(name: str) -> list[dict]:
    return [json.loads(x) for x in (EVAL / name).read_text(encoding="utf-8").splitlines() if x.strip()]


@pytest.fixture(scope="module")
def questions() -> list[dict]:
    return _jsonl(gold_suite.QUESTIONS_V2)


@pytest.fixture(scope="module")
def gold() -> dict[str, dict]:
    return {r["qid"]: r for r in _jsonl(gold_suite.GOLD_V2)}


@pytest.fixture(scope="module")
def selection() -> dict:
    return json.loads((EVAL / gold_suite.SELECTION_V2).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def raw() -> tuple[list[dict], list[dict]]:
    cohort, _ = read_inputs([COHORT_DIR])
    notes, _ = read_inputs([NOTES_DIR])
    return cohort, notes


# ---- freshness and the lock ----------------------------------------------------------------------
def test_suite_v2_files_regenerate_identically(raw) -> None:
    """`medigraph gold --cohort data/cohort --out data/eval --suite v2` gives the committed v2 files."""
    manifest = hashlib.sha256((ROOT / "data" / "MANIFEST.cohort.json").read_bytes()).hexdigest()
    fresh = gold_suite.suite_texts_v2(*raw, SEEDS.read_text(encoding="utf-8"), manifest)
    assert set(fresh) == {*gold_suite.DATA_FILES_V2, gold_suite.LOCK_V2}
    for name, text in fresh.items():
        assert (EVAL / name).read_text(encoding="utf-8") == text, (
            f"stale {name}: rerun `medigraph gold --suite v2`"
        )


def test_v2_lock_records_its_inputs_and_the_frozen_v1_lock(raw) -> None:
    lock = verify_lock(EVAL, "v2")
    assert lock["data_label"] == "synthetic" and set(lock["files"]) == set(gold_suite.DATA_FILES_V2)
    assert lock["suite_v1_lock_sha256"] == hashlib.sha256((EVAL / gold_suite.LOCK).read_bytes()).hexdigest()
    assert lock["notes_seeds_sha256"] == hashlib.sha256(SEEDS.read_bytes()).hexdigest()
    assert lock["notes_bundles_sha256"] == gold_suite.canonical_sha256(raw[1])
    assert lock["cohort_manifest_sha256"] == verify_lock(EVAL, "v1")["cohort_manifest_sha256"]


def test_v2_lock_refuses_a_changed_file(tmp_path) -> None:
    copy = tmp_path / "eval"
    shutil.copytree(EVAL, copy)
    q = copy / gold_suite.QUESTIONS_V2
    q.write_text(q.read_text(encoding="utf-8").replace("Which", "Whcih", 1), encoding="utf-8")
    with pytest.raises(LockError, match=r"questions_v2\.jsonl"):
        verify_lock(copy, "v2")
    verify_lock(copy, "v1")  # the v1 lock is untouched by a v2 edit


def test_audit_verify_lock_checks_recorded_inputs(tmp_path) -> None:
    """Gemini audit 2.3: "Lock verification gaps in `SUITE_v1.lock`, `SUITE_v2.lock`, `PROMPTS.lock`, and
    `NAMES_v2.lock`". ``verify_lock`` (run by ``eval run`` and ``eval score``) also checks the inputs
    ``SUITE_v2.lock`` records outside ``files``: the v1 lock it builds on and the note seeds. A changed
    v1 lock or seeds file is refused; the committed files pass."""
    verify_lock(EVAL, "v2")
    for name, key in (
        (gold_suite.LOCK, "suite_v1_lock_sha256"),
        ("gold/notes_seeds.jsonl", "notes_seeds_sha256"),
    ):
        copy = tmp_path / key / "eval"
        shutil.copytree(EVAL, copy)
        verify_lock(copy, "v2")
        f = copy / name
        f.write_text(f.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        with pytest.raises(LockError, match=key):
            verify_lock(copy, "v2")
    copy = tmp_path / "missing" / "eval"
    shutil.copytree(EVAL, copy)
    (copy / gold_suite.LOCK).unlink()
    with pytest.raises(LockError, match="suite_v1_lock_sha256"):
        verify_lock(copy, "v2")
    runs_doc = (ROOT / "docs" / "runs.md").read_text(encoding="utf-8")
    assert (
        "`PROMPTS.lock` freezes the prompt templates, the few-shot set and `run_config.json` only" in runs_doc
    )


def test_gold_cli_writes_v2_without_touching_v1_or_the_seeds(tmp_path, monkeypatch, capsys) -> None:
    """From another folder, `medigraph gold --suite v2` finds the notes and seeds next to the cohort, writes
    exactly the v2 files, and writes no v1 file and no seeds."""
    monkeypatch.chdir(tmp_path)
    assert cli.main(["gold", "--cohort", str(COHORT_DIR), "--out", "eval", "--suite", "v2"]) == 0
    written = sorted(p.relative_to(tmp_path / "eval").as_posix() for p in (tmp_path / "eval").rglob("*.*"))
    assert written == sorted([*gold_suite.DATA_FILES_V2, gold_suite.LOCK_V2])
    for name in written:
        assert (tmp_path / "eval" / name).read_text(encoding="utf-8") == (EVAL / name).read_text(
            encoding="utf-8"
        )
    out = json.loads(capsys.readouterr().out)
    assert out["combined_with_v1"]["met"] is True and out["seeds"].endswith("notes_seeds.jsonl")
    assert cli.main(["gold", "--cohort", str(COHORT_DIR), "--out", "eval1", "--seeds", "x.jsonl"]) == 2
    assert "for --suite v2 only" in capsys.readouterr().err
    args = ["gold", "--cohort", str(COHORT_DIR), "--out", "e2", "--suite", "v2", "--seeds", "nope.jsonl"]
    assert cli.main(args) == 2 and "no note seeds at nope.jsonl" in capsys.readouterr().err


# ---- shape, caps and selection -------------------------------------------------------------------
def test_suite_v2_shape(questions, gold, selection) -> None:
    final = selection["final_test_templates"]
    per_template = Counter(q["template"] for q in questions)
    assert len(questions) == selection["questions"] == sum(per_template.values())
    assert set(per_template) == set(final) and all(
        n <= gold_suite.PER_TEMPLATE for n in per_template.values()
    )
    assert (
        [q["qid"] for q in questions] == sorted(gold) == [f"v2-{i:03d}" for i in range(1, len(questions) + 1)]
    )
    assert sum(g["discriminative"] for g in gold.values()) == selection["discriminative"]
    for q in questions:
        t = TEMPLATES[q["template"]]
        assert q["needs_notes"] is True and q["split"] == "test" and t.needs_notes
        assert q["hops"] == {"traversals": t.traversals, "temporal_joins": t.temporal_joins, "steps": t.steps}
        assert "|" not in q["text"] and "http" not in q["text"] and "gold" not in q
        assert all(f'"{p["display"]}"' in q["text"] for p in q["params"].values())
        g = gold[q["qid"]]
        assert 1 <= len(g["gold"]) <= 15 and set(g["evidence"]) == set(g["gold"])
        assert all(i.startswith("DocumentReference/") for ids in g["evidence"].values() for i in ids)
        assert g["discriminative"] == all(sorted(s) != g["gold"] for s in g["shortcuts"].values())
        assert len(g["shortcuts"]) >= 2  # D26: 2-3 shortcuts per template


def test_caps_are_shared_with_v1(questions, selection) -> None:
    """At most 2 per (template, patient); at most 6 per patient over v1 and v2 together; no (patient,
    params) pair of a v1 dev question (the few-shot examples are four of them)."""
    v1 = _jsonl(gold_suite.QUESTIONS)
    assert (
        max(Counter((q["template"], q["patient"]) for q in questions).values())
        <= gold_suite.PER_TEMPLATE_PATIENT
    )
    both = Counter(q["patient"] for q in v1 + questions)
    assert max(both.values()) <= gold_suite.PER_PATIENT == 6
    assert selection["max_per_patient_with_v1"] == max(both[q["patient"]] for q in questions)
    key = lambda q: (q["patient"], tuple(v.get("code") or v.get("date") for v in q["params"].values()))  # noqa: E731
    dev = {key(q) for q in _jsonl(gold_suite.DEV_QUESTIONS)}
    fewshot = json.loads((ROOT / "src" / "medigraph" / "prompts" / "fewshot_v1.json").read_text())["examples"]
    assert {e["qid"] for e in fewshot} <= {q["qid"] for q in _jsonl(gold_suite.DEV_QUESTIONS)}
    assert not dev & {key(q) for q in questions}


def test_selection_records_every_v2_decision(selection) -> None:
    """T05 and T10 failed the v1 rules; each replacement or drop is recorded with its reason, and every
    final template passes D25, feasibility and the 50% discriminative rule."""
    t = selection["templates"]
    assert set(t) == set(NOTE_TEMPLATES)
    for tid in PLANNED_TEST_V2:
        assert t[tid]["status"] in ("kept", "replaced"), tid
        if t[tid]["status"] == "replaced":
            assert t[tid]["reasons"], tid
            r = t[tid]["replaced_by"]
            if r is not None:
                assert t[r]["status"] == "used" and t[r]["replaces"] == tid
    for tid in selection["final_test_templates"]:
        assert TEMPLATES[tid].meets_d25 and multihop.parse(CYPHER[tid].cypher).meets_d25
        assert t[tid]["candidates"] >= gold_suite.MIN_FEASIBLE
        assert t[tid]["discriminative_rate"] >= gold_suite.MIN_DISCRIMINATIVE_RATE
    for tid, v in t.items():  # the counts each decision rests on
        assert v["discriminative"] == v["candidates"] - _not_discriminative(tid), tid
        assert set(v["shortcut_equals_gold"]) == {n for n, _ in TEMPLATES[tid].shortcuts}


_POOLS: dict[str, gold_suite.Pool] = {}


def _not_discriminative(tid: str) -> int:
    if not _POOLS:
        cohort, _ = read_inputs([COHORT_DIR])
        notes, _ = read_inputs([NOTES_DIR])
        bundles = [*cohort, *notes]
        idx = RawIndex(bundles)
        recs = records(bundles, index=idx, seeds=read_seeds(SEEDS))
        disp = gold_suite.displays(idx)
        _POOLS.update({x: gold_suite.pool(TEMPLATES[x], recs, disp) for x in NOTE_TEMPLATES})
    return sum(1 for c in _POOLS[tid].candidates if not c.discriminative)


def test_combined_discriminative_floor_is_reported(selection, gold) -> None:
    """The plan: at least 50 discriminative questions in v1, at least 62 over v1 and v2 (a floor; the exact
    count is reported, met or not)."""
    v1 = sum(r["discriminative"] for r in _jsonl(gold_suite.GOLD))
    comb = selection["combined_with_v1"]
    assert comb["v1_discriminative"] == v1 and comb["discriminative"] == v1 + selection["discriminative"]
    assert comb["floor"] == gold_suite.COMBINED_DISCRIMINATIVE_FLOOR == 62
    assert comb["met"] is (comb["discriminative"] >= 62)
    assert comb["met"]  # the frozen suites: 58 + 10 = 68


def test_template_ids_and_parameters_parse_from_the_text(questions) -> None:
    for q in questions:
        t, shown = parse_question(q["text"])
        assert t.id == q["template"] and t.wording == TEMPLATES[t.id].wording
        assert shown == {k: v["display"] for k, v in q["params"].items()}


# ---- the note templates on both sides ------------------------------------------------------------
@pytest.mark.parametrize("tid", NOTE_TEMPLATES)
def test_note_templates_have_cypher_with_the_declared_steps(tid) -> None:
    shape = multihop.parse(CYPHER[tid].cypher)
    t = TEMPLATES[tid]
    assert t.needs_notes and t.role in ("test", "reserve") and shape.meets_d25
    assert (shape.traversals, shape.temporal_joins) == (t.traversals, t.temporal_joins)
    assert sorted(
        map(tuple, ((h.src, h.src_label, h.type, h.dst, h.dst_label) for h in shape.hops))
    ) == sorted((h.src, h.src_label, h.type, h.dst, h.dst_label) for h in t.hops)
    assert "injected-note-fact" in CYPHER[tid].cypher and "REFERS_TO" in CYPHER[tid].cypher


def test_step_parser_keeps_a_double_slash_inside_a_string() -> None:
    """Regression (found building v2): the parser removed `//` comments before string literals, so the
    `https://` in the injected-note tag cut the rest of the line and the following hops were lost."""
    q = (
        "MATCH (p:Patient {id: $patient})-[:HAS_NOTE]->(n:Note) // a comment\n"
        "WHERE 'https://x.org/y|z' IN n.tags\n"
        "MATCH (mn:Mention)-[:MENTIONED_IN]->(n)\n"
        "MATCH (mn)-[r:REFERS_TO]->(a:Concept)\n"
        "RETURN DISTINCT a.system_uri + '|' + a.code AS answer"
    )
    s = multihop.parse(q)
    assert [h.type for h in s.hops] == ["MENTIONED_IN", "REFERS_TO"] and s.answer_var == "a"
    assert multihop.clean("x = 'a//b' // c\ny") == "x = '' \ny"


@pytest.mark.parametrize("tid", NOTE_TEMPLATES)
def test_v1_dev_templates_share_no_path_with_note_templates(tid) -> None:
    """D20 for v2: the frozen few-shot examples come from the v1 dev templates (D1, D2, D4), which share no
    run of 3 hops with any note template, on the declared hops and on the hops parsed from the Cypher."""
    final_dev = json.loads((EVAL / gold_suite.SELECTION).read_text(encoding="utf-8"))["final_dev_templates"]
    parsed = lambda x: [  # noqa: E731
        Hop(h.src, h.src_label, h.type, h.dst, h.dst_label) for h in multihop.parse(CYPHER[x].cypher).hops
    ]
    for did in final_dev:
        assert not shared_paths(TEMPLATES[did], TEMPLATES[tid]), (did, tid)
        assert not walks(parsed(did)) & walks(parsed(tid)), (did, tid)


def test_building_suite_v2_never_loads_the_extractor_or_the_graph() -> None:
    """Gold for the note questions comes from seeds plus raw FHIR: building suite v2 loads no module of the
    extractor (medigraph.notes), the injector, the converter or the graph."""
    code = (
        "import sys\n"
        "from medigraph.gold.raw import read_inputs\n"
        "from medigraph.gold import suite\n"
        "raw, _ = read_inputs(['data/cohort']); notes, _ = read_inputs(['data/cohort/notes'])\n"
        "suite.suite_texts_v2(raw, notes, open('data/eval/gold/notes_seeds.jsonl').read(), None)\n"
        "bad = [m for m in sys.modules if m.startswith('medigraph') and not m.startswith('medigraph.gold')"
        " and m != 'medigraph']\n"
        "print(sorted(bad))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]", out.stdout


# ---- the Python oracle against gold, on the notes graph ------------------------------------------
LINE = re.compile(r"^- Known oracle-python misses on suite v2: (?P<misses>.+?)\.?$", re.MULTILINE)


def documented_misses() -> set[str]:
    m = LINE.search(DOC.read_text(encoding="utf-8"))
    assert m, f"{DOC} must state the known oracle-python misses on suite v2"
    text = m["misses"].strip()
    return set() if text == "none" else {x.strip(" `") for x in text.split(",")}


@pytest.fixture(scope="module")
def oracle(cohort_notes) -> PythonOracle:
    return PythonOracle(cohort_notes.graph)


def _held_out_only(seeds: list[dict], notes: set[str], concept: str) -> bool:
    found = [s for s in seeds if s["note"] in notes and s["concept"] == concept]
    return bool(found) and all(s["bucket"] == "held_out" for s in found)


def test_notes_graph_is_the_one_the_v2_results_name(cohort_notes) -> None:
    assert cohort_notes.graph.content_sha256() == NOTES_GRAPH_SHA256
    for name in ("oracle-python-v2", "oracle-cypher-v2"):
        for f in ("config.json", "metrics.json"):
            assert json.loads((ROOT / "results" / name / f).read_text())["graph_sha256"] == NOTES_GRAPH_SHA256


def test_python_oracle_against_gold_on_suite_v2(oracle, questions, gold) -> None:
    """Misses equal the documented list, and each one is a gold item whose seeds in the evidence notes are
    all written in a held-out form (missed by design, D17). The oracle never answers a non-gold item."""
    seeds = read_seeds(SEEDS)
    coding = runner.load_coding_map(EVAL, "v2")
    misses = set()
    for q in questions:
        items = oracle.answer(runner.question_view(q)).items
        _, score = runner.score_answer(items, gold[q["qid"]], coding)
        g = gold[q["qid"]]
        assert set(items) <= set(g["gold"]), q["qid"]
        for c in set(g["gold"]) - set(items):
            assert _held_out_only(seeds, set(g["evidence"][c]), c), (q["qid"], c)
        if score.f1 < 1.0:
            misses.add(q["qid"])
    assert misses == documented_misses(), sorted(misses)


@pytest.mark.parametrize("tid", NOTE_TEMPLATES)
def test_python_oracle_misses_only_held_out_facts_on_every_candidate(oracle, tid) -> None:
    """Over every candidate of every note template (not only the 10 suite questions): the oracle's answer
    is gold minus the items whose seeds are all held-out forms, so the extractor's lexicon is the only
    reason oracle and gold differ."""
    _not_discriminative(tid)  # fills _POOLS
    seeds = read_seeds(SEEDS)
    t = TEMPLATES[tid]
    for c in _POOLS[tid].candidates:
        shown = {p.name: text for p, (_, text) in zip(t.params, c.shown, strict=True)}
        q = {"text": t.wording.format(**shown), "patient": c.patient}
        got = set(oracle.answer(q).items)
        evidence = dict(c.answer)
        expect = {g for g in c.gold if not _held_out_only(seeds, set(evidence[g]), g)}
        assert got == expect, (tid, c.patient, c.params)


def test_committed_oracle_python_v2_predictions_are_fresh(oracle, questions) -> None:
    rows = runner.read_jsonl(ROOT / "results" / "oracle-python-v2" / "predictions.jsonl")
    assert [r["qid"] for r in rows] == [q["qid"] for q in questions]
    by_qid = {q["qid"]: q for q in questions}
    for r in rows:
        assert (
            r["error"] is None and r["answer"] == oracle.answer(runner.question_view(by_qid[r["qid"]])).items
        )


# ---- `medigraph eval run --suite v2` -------------------------------------------------------------
def test_eval_run_v2_defaults_to_the_notes_inputs() -> None:
    args = cli.build_parser().parse_args(["eval", "run", "--system", "rag", "--suite", "v2", "--out", "x"])
    assert cli._run_context(args).cohort == ["data/cohort", "data/cohort/notes"]
    args = cli.build_parser().parse_args(["eval", "run", "--system", "rag", "--out", "x"])
    assert cli._run_context(args).cohort == ["data/cohort"]
    args = cli.build_parser().parse_args(
        ["eval", "run", "--system", "rag", "--suite", "v2", "--cohort", "a", "--out", "x"]
    )
    assert cli._run_context(args).cohort == ["a"]


def test_v2_run_refuses_a_graph_without_the_injected_notes(cohort, cohort_notes, tmp_path) -> None:
    """A v2 run on the plain cohort graph would answer every question with nothing; it stops before the first
    question instead, and names the graph to build."""
    ctx = RunContext(_graph=cohort.graph)
    with pytest.raises(NotesMissing, match="medigraph build data/cohort data/cohort/notes"):
        runner.run("oracle-python", tmp_path / "run", eval_dir=EVAL, suite="v2", ctx=ctx)
    assert not (tmp_path / "run" / "predictions.jsonl").exists()
    m = runner.run(
        "oracle-python", tmp_path / "ok", eval_dir=EVAL, suite="v2", ctx=RunContext(_graph=cohort_notes.graph)
    )
    assert m["graph_sha256"] == NOTES_GRAPH_SHA256 and m["n"]["questions"] == 10
    committed = runner.read_jsonl(ROOT / "results" / "oracle-python-v2" / "predictions.jsonl")
    assert [r["answer"] for r in runner.read_jsonl(tmp_path / "ok" / "predictions.jsonl")] == [
        r["answer"] for r in committed
    ]
    # suite v1 never asks for the notes, so the plain graph is fine there
    assert not RunContext(_graph=cohort.graph).notes_required


def test_v2_baselines_render_the_injected_notes_and_refuse_records_without_them() -> None:
    """The baselines read raw FHIR: with the v2 inputs each patient's record holds its injected notes as
    paragraphs; without the notes folder a v2 run stops (it could only answer from nothing)."""
    from medigraph.baselines.common import Baseline
    from medigraph.baselines.render import render_cohort

    recs = render_cohort([COHORT_DIR, NOTES_DIR])
    assert len(recs) == 25 and all(sum(e.note for e in r.entries) == 3 for r in recs.values())
    assert all(not any(e.note for e in r.entries) for r in render_cohort([COHORT_DIR]).values())
    with pytest.raises(NotesMissing, match="data/cohort/notes"):
        Baseline.from_context(RunContext(cohort=[str(COHORT_DIR)], notes_required=True))


# ---- leakage, extended to v2 ---------------------------------------------------------------------
def test_no_v2_question_or_note_cypher_in_any_prompt(cohort_notes) -> None:
    """The prompt files and every prompt the systems build on the v2 inputs (the notes graph's schema, the
    records with the injected notes) hold no v2 question text, no note-template wording and no line of a
    note template's canonical Cypher."""
    from medigraph import llm, prompting
    from medigraph.baselines import longctx, rag
    from medigraph.baselines.render import render_cohort
    from medigraph.neo4j_io import schema_from_graph
    from medigraph.nl2cypher import NL2Cypher

    prompts = ROOT / "src" / "medigraph" / "prompts"
    texts = [(prompts / name).read_text(encoding="utf-8") for name in prompting.LOCKED_FILES]
    texts.append(NL2Cypher(schema_from_graph(cohort_notes.graph), None, llm.LLM(llm.FakeBackend())).system)
    records = render_cohort([COHORT_DIR, NOTES_DIR])
    ex = prompting.fewshot()[0]
    for cls in (rag.RAG, longctx.LongContext):
        s, u, _ = cls(records, llm.LLM(llm.FakeBackend())).prompt(ex["patient"], ex["question"])
        texts += [s, u]
    questions = runner.load_questions(EVAL, "v2", "test")
    for t in texts:
        for q in questions:
            assert q["text"] not in t, q["qid"]
        for tid in NOTE_TEMPLATES:
            assert TEMPLATES[tid].wording.split("{")[0].strip() not in t, tid
            for line in (x.strip() for x in CYPHER[tid].cypher.splitlines() if len(x.strip()) > 25):
                assert line not in t, (tid, line)


@pytest.mark.parametrize("name", ["rag", "longctx"])
def test_v2_prompts_fit_the_budget_with_the_notes(name) -> None:
    """D22 on the v2 inputs: every v2 question's prompt, built from the record with the injected notes,
    fits the character budget (and each patient's record includes its notes)."""
    from medigraph import llm
    from medigraph.baselines import longctx, rag
    from medigraph.baselines.render import render_cohort

    cls = {"rag": rag.RAG, "longctx": longctx.LongContext}[name]
    system = cls(render_cohort([COHORT_DIR, NOTES_DIR]), llm.LLM(llm.FakeBackend()))
    for q in runner.load_questions(EVAL, "v2", "test"):
        s, u, info = system.prompt(q["patient"], q["text"])
        assert len(s) + len(u) <= system.budget, q["qid"]
        if name == "longctx" and not info.get("truncated"):
            assert "SYNTHETIC NOTE" in u, q["qid"]  # the injected note text is in the record


@pytest.mark.parametrize("rel", ["eval/oracle.py", "eval/systems.py", "cypher/templates.py"])
def test_oracle_side_modules_name_no_gold_path(rel) -> None:
    """The oracles are systems too: they never name a gold file (the M5 scan, extended to them)."""
    from tests.test_notes_leakage import gold_literals

    path = ROOT / "src" / "medigraph" / rel
    assert not gold_literals(path), (rel, gold_literals(path))


def test_runner_passes_only_text_and_patient_on_v2(tmp_path) -> None:
    """A recording fake system sees only ``text`` and ``patient`` of each v2 question, read-only."""
    from types import MappingProxyType

    from medigraph.eval.systems import SystemAnswer

    class Rec:
        def __init__(self) -> None:
            self.seen: list = []

        def answer(self, q):
            self.seen.append(q)
            return SystemAnswer([])

        def close(self) -> None:
            pass

    rec = Rec()
    runner.run("oracle-python", tmp_path / "rec", eval_dir=EVAL, suite="v2", factory=lambda name, ctx: rec)
    assert len(rec.seen) == len(runner.load_questions(EVAL, "v2", "test"))
    assert all(isinstance(q, MappingProxyType) and sorted(q) == ["patient", "text"] for q in rec.seen)
