"""Post-hoc name-scored suite-v2 baselines (added 2026-12-11, after the frozen test-split runs).

* The gold-side name table (``data/eval/posthoc/names_v2.json``) recomputes from the gold answers, the
  injector's vocabulary and the raw cohort, covers every v2 gold concept with its display, all its
  surface forms (held-out ones included) and its cohort displays, and gives each name one concept; its
  builder imports only gold modules and never reads the graph or the extractor's lexicon.
* :func:`medigraph.eval.posthoc.score_names` normalises case, spacing and punctuation and counts every
  unmatched name as a false positive.
* ``PROMPTS_posthoc.lock`` matches its files and builds on the unchanged ``PROMPTS.lock``; the names
  prompt differs from the frozen one only in its answer instruction; the 4 few-shot examples are the
  frozen ones with each code replaced by its display.
* ``rag-names`` and ``longctx-names`` keep the frozen settings, run on suite v2 only, carry both locks,
  fit the budget and are labelled post-hoc and scored by name.
* The committed post-hoc runs ``results/rag-v2-names`` and ``results/longctx-v2-names`` re-score to their
  committed files and replay from their caches (default job).

The post-hoc runs are committed, so a missing or uncommitted post-hoc run fails instead of skipping,
and a post-hoc folder whose git-tracked files miss a run file fails. Synthetic data only.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from medigraph import llm, prompting
from medigraph.baselines import longctx, rag
from medigraph.baselines.names import LongContextNames, RAGNames
from medigraph.baselines.render import render_cohort
from medigraph.cypher.templates import TEMPLATES
from medigraph.eval import posthoc, runner
from medigraph.eval.systems import REGISTRY, base_system
from medigraph.gold import names
from medigraph.gold.raw import GoldShapeError
from tests.conftest import COHORT_DIR, NOTES_DIR, ROOT, committed_file
from tests.test_llm_replay import MAX_BYTES, RUN_FILES, assert_baseline_replay_matches, tracked_files

EVAL = ROOT / "data" / "eval"
TABLE = EVAL / "posthoc" / "names_v2.json"
PROMPTS = ROOT / "src" / "medigraph" / "prompts"
POSTHOC_PROMPTS = PROMPTS / "posthoc"
FROZEN_PROMPTS_LOCK = "e39d5932847dcaac553631d03457c8c4882e11f20529b26f022fad30052dc6e7"  # docs/runs.md
POSTHOC_RUNS = {
    "rag-names": ROOT / "results" / "rag-v2-names",
    "longctx-names": ROOT / "results" / "longctx-v2-names",
}
CLASSES = {"rag-names": RAGNames, "longctx-names": LongContextNames}


@pytest.fixture(scope="module")
def table() -> dict:
    return posthoc.load_names_table(TABLE)


@pytest.fixture(scope="module")
def v2_records():
    return render_cohort([COHORT_DIR, NOTES_DIR])


def gold_rows() -> list[dict]:
    return runner.read_jsonl(EVAL / "gold" / "gold_answers_v2.jsonl")


# ---- the gold-side name table ----------------------------------------------------------------------
def test_name_table_is_fresh() -> None:
    assert TABLE.read_text(encoding="utf-8") == names.table_text(
        names.table_from_files(EVAL, [COHORT_DIR])
    ), "stale: run `medigraph eval posthoc names-table`"


def test_name_table_covers_every_gold_concept_with_every_vocabulary_form(table) -> None:
    gold = {c for r in gold_rows() for c in r["gold"]}
    assert set(table["concepts"]) == gold and table["data_label"] == "synthetic"
    vocab = names.read_vocab()
    for key, c in table["concepts"].items():
        rows = [r for r in vocab if f"{r['system']}|{r['code']}" == key]
        assert {r["surface"] for r in rows} == {s for forms in c["surfaces"].values() for s in forms}, key
        assert {r["display"] for r in rows} == {c["vocab_display"]}
        assert c["surfaces"]["held_out"], key  # held-out forms count: the note text uses them
        for name in [
            c["vocab_display"],
            *c["cohort_displays"],
            *(s for f in c["surfaces"].values() for s in f),
        ]:
            assert table["index"][names.normal(name)] == key, (key, name)
    assert set(table["index"].values()) == gold


def test_cohort_displays_come_from_the_raw_cohort(table) -> None:
    from medigraph.gold.raw import read_inputs

    bundles, _ = read_inputs([COHORT_DIR])
    shown = names.cohort_displays(bundles, table["concepts"])
    for key, c in table["concepts"].items():
        assert c["cohort_displays"] == shown.get(key, []), key
    assert any(c["cohort_displays"] for c in table["concepts"].values())


def test_normalisation() -> None:
    assert (
        names.normal("  Fexofenadine hydrochloride 60 MG Oral Tablet ")
        == "fexofenadine hydrochloride 60 mg oral tablet"
    )
    assert names.normal("Fever (finding)") == "fever finding"
    assert names.normal("loss-of_taste!") == "loss of taste"
    assert names.normal("diphenhydrAMINE   Hydrochloride") == "diphenhydramine hydrochloride"


def test_a_name_that_would_name_two_concepts_raises() -> None:
    gold = [{"gold": ["http://snomed.info/sct|1", "http://snomed.info/sct|2"]}]
    vocab = [
        {
            "system": "http://snomed.info/sct",
            "code": "1",
            "display": "A (finding)",
            "bucket": "display",
            "surface": "a",
        },
        {
            "system": "http://snomed.info/sct",
            "code": "2",
            "display": "B (finding)",
            "bucket": "synonym",
            "surface": "A",
        },
    ]
    with pytest.raises(GoldShapeError, match="would name both"):
        names.build_table(gold, vocab, {})


def test_name_table_builder_stays_on_the_gold_side() -> None:
    """It imports only gold modules (D12) and reads neither the graph nor the extractor's lexicon."""
    code = (
        "import json, sys\nfrom medigraph.gold import names\n"
        "names.table_from_files('data/eval', ['data/cohort'])\n"
        "print(json.dumps(sorted(m for m in sys.modules if m.split('.')[0] == 'medigraph')))"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    loaded = set(json.loads(proc.stdout))
    assert loaded <= {"medigraph", "medigraph.gold", "medigraph.gold.raw", "medigraph.gold.names"}, loaded
    import ast

    tree = ast.parse((ROOT / "src" / "medigraph" / "gold" / "names.py").read_text(encoding="utf-8"))
    docs = {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, (ast.Module, ast.FunctionDef))
            and n.body and isinstance(n.body[0], ast.Expr)}  # fmt: skip
    literals = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
                and id(n) not in docs]  # fmt: skip
    assert not [x for x in literals if "lexicon" in x or "cohort.json" in x or "notes/" in x], literals


# ---- scoring by name -------------------------------------------------------------------------------
def test_score_names(table) -> None:
    gold = {"gold": ["http://snomed.info/sct|84229001", "http://www.nlm.nih.gov/research/umls/rxnorm|997501"]}
    m, s = posthoc.score_names(["Fatigue (finding)", "  fexofenadine 60 mg TABLET. "], gold, table)
    assert (s.tp, s.fp, s.fn, s.f1) == (2, 0, 0, 1.0) and m.unmatched == []
    m, s = posthoc.score_names(["worn out", "tiredness", "exhaustion"], gold, table)  # held-out and synonyms
    assert (s.tp, s.fp, s.fn) == (1, 0, 1)  # three names of one concept count once
    m, s = posthoc.score_names(["No exhaustion", "Allegra", "fever", "", 7], gold, table)
    assert m.concepts == {
        "http://www.nlm.nih.gov/research/umls/rxnorm|997501",
        "http://snomed.info/sct|386661006",
    }
    assert m.unmatched == ["no exhaustion", "", "7"]  # an empty or non-text item is unmatched too
    assert (s.tp, s.fn, s.fp) == (1, 1, 1 + 3)  # fever: a gold concept, but of another question
    assert posthoc.score_names([], gold, table)[1].f1 == 0.0
    assert posthoc.score_names(None, gold, table)[1].f1 == 0.0
    # a code is not a name: it matches nothing and counts as a false positive
    m, s = posthoc.score_names(["http://snomed.info/sct|84229001"], gold, table)
    assert s.tp == 0 and s.fp == 1


def test_name_rows_have_the_code_rows_shape(table) -> None:
    questions = runner.load_questions(EVAL, "v2", "test")
    answers = runner.load_answers(EVAL, "v2", "test")
    preds = {questions[0]["qid"]: {"answer": ["Fexofenadine hydrochloride 60 MG Oral Tablet"], "error": None}}
    rows = posthoc.names_score_rows(questions, answers, preds, table)
    code_rows = runner.score_rows(questions, answers, {}, runner.load_coding_map(EVAL, "v2"))
    assert set(code_rows[0]) <= set(rows[0])
    assert rows[0]["f1"] == 1.0 and rows[1]["status"] == "unanswered"
    assert [r["best_shortcut_f1"] for r in rows] == [r["best_shortcut_f1"] for r in code_rows]


# ---- the post-hoc prompts ---------------------------------------------------------------------------
def test_frozen_prompts_lock_is_unchanged() -> None:
    prompting.verify_lock()
    assert prompting.lock_sha256() == FROZEN_PROMPTS_LOCK
    assert set(prompting.LOCKED_FILES) == {
        "answer.txt",
        "fewshot_v1.json",
        "nl2cypher.txt",
        "run_config.json",
    }


def test_posthoc_lock_matches_its_files_and_builds_on_the_frozen_lock() -> None:
    lock = prompting.verify_posthoc_lock()
    assert lock["base_lock"] == {"PROMPTS.lock": FROZEN_PROMPTS_LOCK} and lock["data_label"] == "synthetic"
    assert set(lock["files"]) == set(prompting.POSTHOC_FILES)
    assert (POSTHOC_PROMPTS / prompting.POSTHOC_LOCK_NAME).read_text(
        encoding="utf-8"
    ) == prompting.posthoc_lock_text()


def test_posthoc_lock_refuses_a_changed_file(tmp_path) -> None:
    d = tmp_path / "posthoc"
    shutil.copytree(POSTHOC_PROMPTS, d)
    prompting.verify_posthoc_lock(d)
    (d / "answer_names.txt").write_text((d / "answer_names.txt").read_text() + "\nmore", encoding="utf-8")
    with pytest.raises(prompting.PromptLockError, match=r"answer_names\.txt"):
        prompting.verify_posthoc_lock(d)
    with pytest.raises(prompting.PromptLockError):
        RAGNames({}, llm.LLM(llm.FakeBackend()), posthoc_dir=d)


def test_posthoc_lock_refuses_another_base_lock(tmp_path) -> None:
    d = tmp_path / "posthoc"
    shutil.copytree(POSTHOC_PROMPTS, d)
    lock = json.loads((d / prompting.POSTHOC_LOCK_NAME).read_text(encoding="utf-8"))
    lock["base_lock"]["PROMPTS.lock"] = "0" * 64
    (d / prompting.POSTHOC_LOCK_NAME).write_text(json.dumps(lock), encoding="utf-8")
    with pytest.raises(prompting.PromptLockError, match=r"another PROMPTS\.lock"):
        prompting.verify_posthoc_lock(d)


def test_names_prompt_differs_from_the_frozen_one_only_in_the_answer_instruction() -> None:
    frozen = (PROMPTS / "answer.txt").read_text(encoding="utf-8").splitlines()
    names_ = (POSTHOC_PROMPTS / "answer_names.txt").read_text(encoding="utf-8").splitlines()
    assert len(frozen) == len(names_)
    changed = [(a, b) for a, b in zip(frozen, names_, strict=True) if a != b]
    assert len(changed) == 2
    assert "codes" in changed[0][0] and "names" in changed[0][1]
    assert changed[1] == ("Answer with a JSON list of codes.", "Answer with a JSON list of names.")


def test_names_fewshot_is_the_frozen_set_with_display_names() -> None:
    frozen = prompting.fewshot()
    named = prompting.fewshot(POSTHOC_PROMPTS, "fewshot_names_v1.json")
    assert len(named) == len(frozen) == 4
    for f, n in zip(frozen, named, strict=True):
        for k in ("qid", "question", "excerpt", "patient", "template"):
            assert f[k] == n[k], (f["qid"], k)
        assert n["answer_codes"] == f["answer"] and len(n["answer"]) == len(f["answer"])
        for code, name in zip(f["answer"], n["answer"], strict=True):
            assert any(f' {code} "{name}"' in line for line in f["excerpt"]), (f["qid"], code, name)
        assert "cypher" not in n


def test_no_v2_question_note_template_or_gold_name_in_the_names_prompts(table, v2_records) -> None:
    texts = [(POSTHOC_PROMPTS / name).read_text(encoding="utf-8") for name in prompting.POSTHOC_FILES]
    for cls in (RAGNames, LongContextNames):
        texts.append(cls(v2_records, llm.LLM(llm.FakeBackend())).system)
    gold_names = {names.normal(n) for n in table["index"]}
    questions = runner.load_questions(EVAL, "v2", "test")
    for t in texts:
        for q in questions:
            assert q["text"] not in t, q["qid"]
        for tid in ("R7", "R8", "T05", "T10"):
            assert TEMPLATES[tid].wording.split("{")[0].strip() not in t, tid
        norm = f" {names.normal(t)} "
        for g in gold_names:
            assert f" {g} " not in norm, g


# ---- the post-hoc systems ---------------------------------------------------------------------------
def test_registry_entries() -> None:
    for name, base in (("rag-names", "rag"), ("longctx-names", "longctx")):
        e = REGISTRY[name]
        assert e.suites == ("v2",) and e.posthoc and e.kind == "baseline" and base_system(name) == base
    for name in ("nl2cypher", "rag", "longctx", "oracle-python", "oracle-cypher"):
        assert not REGISTRY[name].posthoc and REGISTRY[name].suites is None and base_system(name) == name


@pytest.mark.parametrize(("name", "frozen"), [("rag-names", rag.RAG), ("longctx-names", longctx.LongContext)])
def test_names_systems_keep_the_frozen_settings(name, frozen, v2_records) -> None:
    sys_n = CLASSES[name](v2_records, llm.LLM(llm.FakeBackend()))
    sys_f = frozen(v2_records, llm.LLM(llm.FakeBackend()))
    dn, df = sys_n.describe(), sys_f.describe()
    assert (
        dn["answer_format"] == "names"
        and dn["posthoc_prompts_lock_sha256"] == prompting.posthoc_lock_sha256()
    )
    assert {k: v for k, v in dn.items() if k not in ("answer_format", "posthoc_prompts_lock_sha256")} == df
    assert sys_n.row_fields()["locks"] == {
        "PROMPTS.lock": prompting.lock_sha256(),
        "PROMPTS_posthoc.lock": prompting.posthoc_lock_sha256(),
    }
    assert sys_n.opts == sys_f.opts and sys_n.budget == sys_f.budget
    assert sys_n.system != sys_f.system and "JSON list of the names" in sys_n.system


@pytest.mark.parametrize("name", sorted(CLASSES))
def test_names_prompts_fit_the_budget_on_v2(name, v2_records) -> None:
    system = CLASSES[name](v2_records, llm.LLM(llm.FakeBackend()))
    for q in runner.load_questions(EVAL, "v2", "test"):
        s, u, _ = system.prompt(q["patient"], q["text"])
        assert len(s) + len(u) <= system.budget, q["qid"]
        assert u.rstrip().endswith("Answer with a JSON list of names."), q["qid"]


def _fake_factory(name, records, reply):
    def make(_name, ctx):
        return CLASSES[name](records, llm.LLM(llm.FakeBackend([reply])), graph_sha256="g")

    return make


def test_names_systems_run_on_suite_v2_only(tmp_path, v2_records) -> None:
    for name in sorted(CLASSES):
        with pytest.raises(runner.RunError, match="only on suite v2"):
            runner.run(
                name,
                tmp_path / name,
                eval_dir=EVAL,
                suite="v1",
                factory=_fake_factory(name, v2_records, "[]"),
            )
        assert not (tmp_path / name).exists()


def test_a_names_run_is_labelled_and_scored_by_name(tmp_path, v2_records) -> None:
    reply = '["Fexofenadine hydrochloride 60 MG Oral Tablet", "No exhaustion"]'
    m = runner.run("rag-names", tmp_path / "r", eval_dir=EVAL, suite="v2",
                   factory=_fake_factory("rag-names", v2_records, reply))  # fmt: skip
    config = json.loads((tmp_path / "r" / "config.json").read_text(encoding="utf-8"))
    assert config["posthoc"]["label"].startswith("post-hoc") and config["posthoc"]["answer_format"] == "names"
    assert m["posthoc"] == config["posthoc"] and m["names"]["table_sha256"] == posthoc.sha256_file(TABLE)
    first = next(r for r in m["per_question"] if r["qid"] == "v2-001")  # gold: fexofenadine
    assert first["f1"] == pytest.approx(2 / 3) and first["unmatched_names"] == ["no exhaustion"]
    assert m["llm"]["baseline"]["chunks_dropped_for_budget"] == 0  # rag's metrics, by its base system
    for f in ("TABLE1.md", "README.md"):
        assert "Post-hoc run, added 2026-12-11" in (tmp_path / "r" / f).read_text(encoding="utf-8"), f
    assert "Answer names that match no gold concept" in (tmp_path / "r" / "TABLE1.md").read_text(
        encoding="utf-8"
    )


# ---- the committed post-hoc runs (default job) --------------------------------------------------------
def committed(name: str) -> bool:
    """Whether the run's files are committed (tracked by git), not just on disk."""
    return all(
        committed_file(POSTHOC_RUNS[name] / f) for f in ("predictions.jsonl", "metrics.json", llm.CACHE_FILE)
    )


def need(name: str) -> Path:
    """The committed post-hoc run folder; a missing or uncommitted run fails, it does not skip."""
    assert committed(name), f"results/{POSTHOC_RUNS[name].name} is not committed (published post-hoc run)"
    return POSTHOC_RUNS[name]


def test_posthoc_runs_are_whole() -> None:
    """Gemini audit 4.3 (see test_audit_posthoc_runs_are_committed_and_whole): checked on the files git
    tracks, not on whatever is on disk, and a missing folder fails."""
    for run in POSTHOC_RUNS.values():
        tracked = tracked_files(run)
        if tracked is None:  # not a git checkout: the files on disk are all there is
            tracked = {p.name for p in run.iterdir() if p.is_file()} if run.is_dir() else set()
        assert not (set(RUN_FILES) - tracked), (run.name, sorted(set(RUN_FILES) - tracked))


def test_audit_posthoc_runs_are_committed_and_whole() -> None:
    """Gemini audit 4.3: Incomplete replay assertions and silent-skip traps in CI tests.

    ``need`` skipped when a post-hoc run folder was missing, and the "whole" check looked only at a
    folder that existed on disk, so deleting results/rag-v2-names or results/longctx-v2-names turned
    the rescore, replay and label tests into skips. Both runs must be committed with every run file."""
    for name, run in POSTHOC_RUNS.items():
        assert committed(name), run.name
        tracked = tracked_files(run)
        if tracked is not None:
            assert set(RUN_FILES) <= tracked, (run.name, sorted(set(RUN_FILES) - tracked))


@pytest.mark.parametrize("name", sorted(POSTHOC_RUNS))
def test_posthoc_run_rescores_identically(name, tmp_path) -> None:
    run = need(name)
    copy = tmp_path / run.name
    shutil.copytree(run, copy)
    runner.score(copy, eval_dir=EVAL)
    for f in ("metrics.json", "TABLE1.md"):
        assert (copy / f).read_text(encoding="utf-8") == (run / f).read_text(encoding="utf-8"), (name, f)


@pytest.mark.parametrize("name", sorted(POSTHOC_RUNS))
def test_posthoc_run_replays_from_its_cache(name, tmp_path, v2_records) -> None:
    run = need(name)
    config = json.loads((run / "config.json").read_text(encoding="utf-8"))

    def make(_name, ctx):
        return CLASSES[name](
            v2_records,
            llm.LLM(llm.ReplayBackend(run), ctx.run_dir / llm.CACHE_FILE),
            graph_sha256=config["graph_sha256"],
        )

    out = tmp_path / "replay"
    runner.run(name, out, eval_dir=EVAL, suite="v2", split=config["split"], factory=make)
    rows = runner.read_jsonl(run / "predictions.jsonl")
    assert len(rows) == 10
    assert_baseline_replay_matches(
        runner.read_jsonl(out / "predictions.jsonl"), rows, config["system_config"]
    )


@pytest.mark.parametrize("name", sorted(POSTHOC_RUNS))
def test_posthoc_rows_carry_digest_graph_locks_and_label(name, cohort_notes) -> None:
    run = need(name)
    cfg = prompting.run_config()
    suite_lock = hashlib.sha256((EVAL / "SUITE_v2.lock").read_bytes()).hexdigest()
    sha = cohort_notes.graph.content_sha256()
    for r in runner.read_jsonl(run / "predictions.jsonl"):
        assert r["data_label"] == "synthetic" and r["model_digest"] == cfg["model_digest"], r["qid"]
        assert r["graph_sha256"] == sha and r["system"] == name, r["qid"]
        assert r["locks"] == {
            "PROMPTS.lock": prompting.lock_sha256(),
            "PROMPTS_posthoc.lock": prompting.posthoc_lock_sha256(),
            "SUITE_v2.lock": suite_lock,
        }, r["qid"]
    config = json.loads((run / "config.json").read_text(encoding="utf-8"))
    m = json.loads((run / "metrics.json").read_text(encoding="utf-8"))
    assert config["suite"] == "v2" and config["graph_sha256"] == sha and config["posthoc"] == m["posthoc"]
    assert config["system_config"]["answer_format"] == "names"
    assert m["names"]["table_sha256"] == posthoc.sha256_file(TABLE)
    for f in ("TABLE1.md", "README.md"):
        text = (run / f).read_text(encoding="utf-8")
        assert "Post-hoc run" in text and "synthetic" in text.lower(), f
    assert sum(p.stat().st_size for p in run.rglob("*") if p.is_file()) < MAX_BYTES
