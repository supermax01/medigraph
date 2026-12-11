"""``medigraph eval``: what systems see (leakage), resume and the time budget, the lock, set-F1 scoring,
answer normalisation and the bootstrap. Synthetic data only; no network, no Neo4j."""

from __future__ import annotations

import ast
import json
import shutil
import sys
from pathlib import Path

import pytest

from medigraph.eval import runner, stats
from medigraph.eval.normalize import normalize
from medigraph.eval.oracle import SystemAnswer
from medigraph.eval.systems import REGISTRY, RunContext, UnknownSystem, entry, register
from tests.conftest import ROOT

EVAL = ROOT / "data" / "eval"
SRC = ROOT / "src" / "medigraph"


@pytest.fixture
def eval_dir(tmp_path) -> Path:
    """A private copy of data/eval, so tests can damage it."""
    d = tmp_path / "eval"
    shutil.copytree(EVAL, d)
    return d


def _gold() -> dict[str, dict]:
    return runner.load_answers(EVAL, "v1", "test")


class Recorder:
    """A fake system that records exactly what the runner hands it."""

    def __init__(self, answers: dict[str, list[str]] | None = None, crash_at: int | None = None) -> None:
        self.seen: list[object] = []
        self.answers = answers or {}
        self.crash_at = crash_at
        self.closed = False
        self._by_text = {
            q["text"] + q["patient"]: q["qid"] for q in runner.load_questions(EVAL, "v1", "test")
        }

    def answer(self, question):
        self.seen.append(question)
        if self.crash_at is not None and len(self.seen) == self.crash_at:
            raise KeyboardInterrupt("simulated crash")
        qid = self._by_text[question["text"] + question["patient"]]
        return SystemAnswer(self.answers.get(qid, []))

    def close(self) -> None:
        self.closed = True


def _run(eval_dir, out, system, **kw):
    return runner.run("oracle-python", out, eval_dir=eval_dir, factory=lambda name, ctx: system, **kw)


# ---- leakage -------------------------------------------------------------------------------------
def test_runner_passes_only_text_and_patient(eval_dir, tmp_path) -> None:
    rec = Recorder()
    _run(eval_dir, tmp_path / "run", rec)
    questions = runner.load_questions(EVAL, "v1", "test")
    assert len(rec.seen) == len(questions) and rec.closed
    for q, seen in zip(questions, rec.seen, strict=True):
        assert set(seen) == {"text", "patient"}
        assert dict(seen) == {"text": q["text"], "patient": q["patient"]}
        with pytest.raises(TypeError):
            seen["gold"] = ["x"]  # read-only


def _imports(path: Path) -> list[str]:
    out = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            out += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:  # resolve "from ..gold import x" against the file's package
                pkg = path.relative_to(SRC.parent).with_suffix("").parts[: -node.level]
                base = ".".join([*pkg, base] if base else pkg)
            out += [base] + [f"{base}.{a.name}" for a in node.names]
    return out


FORBIDDEN_FOR_SYSTEMS = ("medigraph.gold", "medigraph.cypher.templates", "medigraph.eval.oracle")
# Few-shot examples reach systems only through the frozen prompt files (D20, PROMPTS.lock), so system code
# never needs the dev answers file either.
GOLD_PATHS = ("data/eval/gold", "gold_answers", "dev_answers")


def boundary_violations(path: Path, forbidden: tuple[str, ...] = FORBIDDEN_FOR_SYSTEMS) -> list[str]:
    """Imports of ``forbidden`` modules (default: gold, the canonical Cypher, the oracle), and string
    literals that reach gold files."""
    bad = [m for m in _imports(path) if m.startswith(forbidden)]
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            bad += [f"literal {node.value!r}" for g in GOLD_PATHS if g in node.value]
    return bad


SYSTEM_SIDE = ("nl2cypher.py", "llm.py", "baselines/*.py", "cypher_check.py", "prompting.py")  # M7


def test_boundary_checker_catches_violations(tmp_path) -> None:
    f = tmp_path / "medigraph" / "fake_system.py"
    f.parent.mkdir()
    f.write_text("from medigraph.gold import suite\nP = 'data/eval/gold/gold_answers_v1.jsonl'\n")
    # medigraph.gold and medigraph.gold.suite, and two gold names in the one literal
    assert len(boundary_violations(f)) == 4


def test_audit_every_system_side_pattern_names_a_module() -> None:
    """Gemini audit 4.3: Incomplete replay assertions and silent-skip traps in CI tests.

    A SYSTEM_SIDE pattern that matched no file used to skip its gold-leakage check (a leftover from
    before M7), so renaming a module silently dropped the check. Every pattern must match a file."""
    for pattern in SYSTEM_SIDE:
        assert sorted(SRC.glob(pattern)), f"src/medigraph/{pattern} matches nothing; update SYSTEM_SIDE"


@pytest.mark.parametrize("pattern", SYSTEM_SIDE)
def test_system_side_modules_never_reach_gold(pattern) -> None:
    files = sorted(SRC.glob(pattern))
    assert files, f"src/medigraph/{pattern} matches nothing; update SYSTEM_SIDE"
    for f in files:
        assert not boundary_violations(f), (f.name, boundary_violations(f))


@pytest.mark.parametrize(
    "rel", ["fhir.py", "neo4j_io.py", "cypher/templates.py", "eval/oracle.py", "eval/systems.py"]
)
def test_graph_side_modules_never_reach_gold(rel) -> None:
    """The converter, the loader, the canonical Cypher and the oracles never import gold or name its files."""
    bad = boundary_violations(SRC / rel, ("medigraph.gold",))
    assert not bad, bad


def test_oracle_and_canonical_cypher_do_not_import_gold_or_the_converter() -> None:
    for rel in ("cypher/templates.py", "eval/oracle.py"):
        mods = _imports(SRC / rel)
        assert not [m for m in mods if m.startswith(("medigraph.gold", "medigraph.fhir"))], (rel, mods)


def test_eval_spec_does_not_import_the_converter() -> None:
    assert not [m for m in _imports(SRC / "eval" / "spec.py") if m.startswith("medigraph")]


# ---- the system registry -------------------------------------------------------------------------
def test_registry_has_the_two_oracles_and_takes_more() -> None:
    assert {"oracle-python", "oracle-cypher"} <= set(REGISTRY)
    assert entry("oracle-python").kind == "oracle"
    with pytest.raises(UnknownSystem):
        entry("no-such-system")
    register("test-dummy", "tests.test_eval_runner:Recorder", note="test only")
    try:
        assert entry("test-dummy").kind == "system"
        with pytest.raises(ValueError):
            register("test-dummy", "elsewhere:X")
    finally:
        del REGISTRY["test-dummy"]


def test_registry_imports_no_system_code() -> None:
    import subprocess

    code = (
        "import sys, medigraph.eval.systems\n"
        "print(sorted(m for m in sys.modules if m.startswith('medigraph')))"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    assert "medigraph.eval.oracle" not in out.stdout and "medigraph.neo4j_io" not in out.stdout


# ---- resume, budget, lock ------------------------------------------------------------------------
def test_resume_after_a_crash(eval_dir, tmp_path) -> None:
    out = tmp_path / "run"
    gold = {k: v["gold"] for k, v in _gold().items()}
    with pytest.raises(KeyboardInterrupt):
        _run(eval_dir, out, Recorder(gold, crash_at=4))
    rows = runner.read_jsonl(out / "predictions.jsonl")
    assert len(rows) == 3  # three answered before the crash, written as they went
    with pytest.raises(runner.RunError, match="--resume"):
        _run(eval_dir, out, Recorder(gold))
    second = Recorder(gold)
    m = _run(eval_dir, out, second, resume=True)
    rows = runner.read_jsonl(out / "predictions.jsonl")
    assert len(rows) == len(gold) == len({r["qid"] for r in rows})
    assert len(second.seen) == len(gold) - 3
    assert m["macro_f1_all"]["value"] == 1.0 and m["n"]["unanswered"] == 0
    # The crashed session wrote config.json before its first question but never finished, so only the
    # resumed session is listed.
    assert len(json.loads((out / "config.json").read_text())["sessions"]) == 1


def test_budget_stops_new_questions_and_the_rest_score_zero(eval_dir, tmp_path) -> None:
    ticks = iter(range(0, 10_000, 30))  # every clock read advances 30 s
    gold = {k: v["gold"] for k, v in _gold().items()}
    m = _run(eval_dir, tmp_path / "run", Recorder(gold), max_minutes=2.0, clock=lambda: float(next(ticks)))
    answered = m["n"]["answered"]
    assert 0 < answered < len(gold)
    assert m["n"]["unanswered"] == len(gold) - answered
    unanswered = [r for r in m["per_question"] if r["status"] == "unanswered"]
    assert unanswered and all(r["f1"] == 0.0 for r in unanswered)
    assert json.loads((tmp_path / "run" / "config.json").read_text())["stopped_by_budget"] is True


def test_run_and_score_refuse_a_changed_suite(eval_dir, tmp_path) -> None:
    g = eval_dir / "gold" / "gold_answers_v1.jsonl"
    g.write_text(g.read_text(encoding="utf-8").replace("http", "https", 1), encoding="utf-8")
    with pytest.raises(runner.LockError, match="gold_answers_v1"):
        _run(eval_dir, tmp_path / "run", Recorder())


def test_system_errors_score_zero_and_are_recorded(eval_dir, tmp_path) -> None:
    class Broken(Recorder):
        def answer(self, question):
            raise RuntimeError("no idea")

    m = _run(eval_dir, tmp_path / "run", Broken())
    assert m["n"]["errors"] == m["n"]["questions"] and m["macro_f1_all"]["value"] == 0.0
    row = runner.read_jsonl(tmp_path / "run" / "predictions.jsonl")[0]
    assert row["error"] == "RuntimeError: no idea" and row["answer"] == []


# ---- F1 sensitivity ------------------------------------------------------------------------------
# Both suites, each scored with its own questions, gold and coding map (review finding "F1 sensitivity
# checks exist only for suite v1, not for v2 and its coding map").
SUITES = ("v1", "v2")


def _score(answers: dict[str, list], suite: str = "v1") -> list[dict]:
    questions = runner.load_questions(EVAL, suite, "test")
    preds = {q: {"answer": a, "error": None} for q, a in answers.items()}
    gold = runner.load_answers(EVAL, suite, "test")
    return runner.score_rows(questions, gold, preds, runner.load_coding_map(EVAL, suite))


@pytest.mark.parametrize("suite", SUITES)
def test_gold_scores_one_and_empty_scores_zero(suite) -> None:
    """Review finding "F1 sensitivity checks exist only for suite v1, not for v2 and its coding map": gold
    scores 1.0 on every question of each suite through that suite's coding map (an item the map
    normalised away would score below 1.0), and an empty or missing answer scores 0."""
    gold = runner.load_answers(EVAL, suite, "test")
    rows = _score({k: v["gold"] for k, v in gold.items()}, suite)
    assert len(rows) == len(gold) and all(r["f1"] == 1.0 and r["exact"] for r in rows)
    rows = _score({k: [] for k in gold}, suite)
    assert all(r["f1"] == 0.0 and r["status"] == "empty" for r in rows)
    assert all(r["f1"] == 0.0 and r["status"] == "unanswered" for r in _score({}, suite))


@pytest.mark.parametrize("suite", SUITES)
def test_each_shortcut_scores_its_precomputed_f1(suite) -> None:
    """Review finding "F1 sensitivity checks exist only for suite v1, not for v2 and its coding map": each
    shortcut answer, scored through the suite's coding map, gets exactly its set-F1 against gold."""
    gold = runner.load_answers(EVAL, suite, "test")
    names = sorted({n for g in gold.values() for n in g["shortcuts"]})
    assert names
    for name in names:
        answers = {k: g["shortcuts"][name] for k, g in gold.items() if name in g["shortcuts"]}
        for r in _score(answers, suite):
            if r["qid"] in answers:
                expect = stats.set_f1(answers[r["qid"]], gold[r["qid"]]["gold"])
                assert r["f1"] == round(expect, 6), (suite, name, r["qid"])
                assert r["f1"] < 1.0  # every v1 and v2 question is discriminative: no shortcut reaches gold


def test_primary_coding_normalisation_with_an_icd10_translation() -> None:
    snomed, icd = "http://snomed.info/sct|10509002", "http://hl7.org/fhir/sid/icd-10-cm|J20.9"
    cmap = {icd: snomed}
    both = normalize(["Concept/SNOMED|10509002", "ICD10CM|J20.9"], cmap)
    assert both.items == {snomed} and both.mapped == 1
    assert stats.set_f1(both.items, [snomed]) == 1.0
    assert stats.set_f1(normalize(["SNOMED|10509002", "ICD10CM|J20.9"]).items, [snomed]) == pytest.approx(
        2 / 3
    )


def test_normalize_reads_every_documented_form_and_counts_the_rest() -> None:
    rx = "http://www.nlm.nih.gov/research/umls/rxnorm|314076"
    forms = [
        "Concept/RXNORM|314076",
        "RXNORM|314076",
        rx,
        {"system_uri": "http://www.nlm.nih.gov/research/umls/rxnorm", "code": "314076"},
        {"system": "RXNORM", "code": "314076"},
        {"id": "Concept/RXNORM|314076"},
    ]
    assert all(normalize([f]).items == {rx} for f in forms)
    junk = normalize(["lisinopril", "NOSUCH|1", 7, {"code": "1"}, None])
    assert junk.items == frozenset() and len(junk.dropped) == 5


# ---- stats ---------------------------------------------------------------------------------------
def test_set_f1_and_micro() -> None:
    assert stats.set_f1({"a", "b"}, {"a"}) == pytest.approx(2 / 3)
    assert stats.set_f1(set(), {"a"}) == 0.0
    assert stats.micro([stats.Score(1, 0, 0), stats.Score(0, 1, 1)]) == pytest.approx(0.5)


def test_bootstrap_is_seeded_and_brackets_the_mean() -> None:
    rows = [("p1", 1.0), ("p1", 0.0), ("p2", 1.0), ("p3", 0.5), ("p3", 0.5), ("p4", 0.0)]
    a = stats.cluster_bootstrap(rows, resamples=2000)
    assert a == stats.cluster_bootstrap(rows, resamples=2000)
    mean = sum(v for _, v in rows) / len(rows)
    assert a[0] <= mean <= a[1] and a[0] < a[1]
    assert stats.cluster_bootstrap([("p", 1.0), ("q", 1.0)], resamples=100) == [1.0, 1.0]
    d = stats.paired_cluster_bootstrap([("p1", 1.0, 1.0), ("p2", 0.5, 0.5)], resamples=100)
    assert d["mean_difference"] == 0.0 and d["ci95_cluster"] == [0.0, 0.0]


def test_run_context_reads_a_graph_file(tmp_path) -> None:
    from medigraph.graph import Graph

    g = Graph()
    g.add_node("Patient/x", "Patient")
    path = tmp_path / "g.json"
    g.write_json(path)
    assert RunContext(graph_path=path).graph().stats()["nodes"] == 1
