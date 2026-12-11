"""Committed M7 runs replay in CI, and the static checker agrees with Neo4j's EXPLAIN.

Default job (no model, no Neo4j): each committed RAG and long-context run re-scores to its committed
``metrics.json`` and ``TABLE1.md``, and re-running the baseline from its ``llm_cache.jsonl``
(``replay`` backend) gives the committed answers. Every committed LLM run's rows carry the frozen
model digest, the cohort graph's sha256 and the current lock hashes; folders stay under 2 MB.

``neo4j`` job: the committed NL→Cypher queries re-execute to the committed answers and flags; the
checker and ``EXPLAIN`` agree on the canonical (good) queries and the crafted bad ones; the 4 few-shot
queries return the dev gold.

Every published run is committed, so these tests never skip for a missing run: a run folder that is
deleted, or committed with only some of its files, fails (``test_audit_published_runs_are_committed``,
``test_committed_llm_runs_are_whole``), and ``need`` fails instead of skipping. A replay is compared
with the committed rows on every row and every recorded field (the answer, the error, the whole
``info`` but its timing block, and for NL→Cypher each attempt's query, checker verdict, ``EXPLAIN``
result and run status), not on the answer alone. The NL→Cypher replay is a plain ``neo4j`` test, so
the CI ``neo4j`` job (where ``MEDIGRAPH_REQUIRE_NEO4J=1`` turns a skip into a failure) must run it. It
replays query timeouts as recorded (``ReplayExecutor``) instead of re-deciding them by the CI
machine's clock. Synthetic data only.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from medigraph import llm, neo4j_io, prompting
from medigraph.baselines.longctx import LongContext
from medigraph.baselines.rag import RAG
from medigraph.baselines.render import render_cohort
from medigraph.cypher.templates import TEMPLATES
from medigraph.cypher_check import Schema, check
from medigraph.eval import llm_metrics, runner
from medigraph.nl2cypher import REPLAY_TIMEOUT_S, Neo4jExecutor, NL2Cypher, ReplayExecutor
from tests.conftest import ROOT, committed_file
from tests.test_cypher_check import BAD, NOTE_TIDS

EVAL = ROOT / "data" / "eval"
RUNS = {name: ROOT / "results" / f"{name}-v1" for name in ("nl2cypher", "rag", "longctx")}
MAX_BYTES = 2 * 1024 * 1024
# What `medigraph eval run` writes for an LLM run; a committed run must hold all of them.
RUN_FILES = ("config.json", "predictions.jsonl", "metrics.json", "TABLE1.md", "README.md", llm.CACHE_FILE)


def committed(name: str) -> bool:
    """A run counts once its files are committed (tracked by git), not while it is still running."""
    return all(committed_file(RUNS[name] / f) for f in ("predictions.jsonl", "metrics.json", llm.CACHE_FILE))


def need(name: str) -> Path:
    """The committed run folder; a missing or uncommitted run fails (it is published, see
    ``PUBLISHED_RUNS``), it does not skip."""
    assert committed(name), f"results/{name}-v1 is not committed (published run; see PUBLISHED_RUNS)"
    return RUNS[name]


def missing_run_files(tracked: set[str]) -> list[str]:
    """The run files absent from a run folder that has some of them tracked (none or all: [])."""
    present = tracked & set(RUN_FILES)
    return sorted(set(RUN_FILES) - present) if present else []


def tracked_files(folder: Path) -> set[str] | None:
    """The names of the files git tracks directly in ``folder`` (None outside a git checkout)."""
    import shutil as sh
    import subprocess

    git = sh.which("git")
    if git is None or not (ROOT / ".git").exists():
        return None
    out = subprocess.run([git, "ls-files", "--", str(folder.relative_to(ROOT))], cwd=ROOT,
                         capture_output=True, text=True, check=True).stdout  # fmt: skip
    return {Path(line).name for line in out.splitlines() if Path(line).parent == folder.relative_to(ROOT)}


# Every run folder the README, docs/REPORT.md and results/final report on. They are all committed, so
# a test that needs one of them fails, never skips, when it is gone (Gemini audit 4.3).
_SYSTEMS = ("nl2cypher", "rag", "longctx", "oracle-cypher", "oracle-python")
PUBLISHED_RUNS = (*(f"{s}-{v}" for v in ("v1", "v2") for s in _SYSTEMS), "rag-v2-names", "longctx-v2-names")
LLM_RUNS = tuple(r for r in PUBLISHED_RUNS if not r.startswith("oracle-"))
# info fields a replay recomputes instead of copying: the per-call timing block, and the prompt
# overflow flags, which the corrected rule recomputes from the recorded prompt token count (the
# committed v1 rows carry the pre-correction flag; docs/runs.md, Deviations)
RECOMPUTED_INFO = ("llm", "prompt_overflow", "denser_than_calibrated")


def _stable_info(info: dict | None) -> dict:
    return {k: v for k, v in (info or {}).items() if k not in RECOMPUTED_INFO}


def assert_baseline_replay_matches(
    got_rows: list[dict], committed_rows: list[dict], system_config: dict
) -> None:
    """A baseline replay equals the committed run on every row: same questions, answers, errors and
    recorded ``info`` (truncation, lines dropped, chunks, retrieval, reply, parse error, prompt size),
    and its ``prompt_overflow`` is the flag scoring recomputes from the committed row's token count."""
    got = {r["qid"]: r for r in got_rows}
    assert committed_rows, "no committed rows"
    assert set(got) == {r["qid"] for r in committed_rows}, "the replay answered other questions"
    for r in committed_rows:
        g = got[r["qid"]]
        assert g["answer"] == r["answer"], r["qid"]
        assert g.get("error") == r.get("error"), r["qid"]
        assert _stable_info(g.get("info")) == _stable_info(r.get("info")), r["qid"]
        if r.get("info") and not r.get("error"):
            assert bool(g["info"].get("prompt_overflow")) == llm_metrics.server_overflow(
                r["info"], system_config
            ), r["qid"]
            assert bool(g["info"].get("denser_than_calibrated")) == llm_metrics.denser_than_calibrated(
                r["info"], system_config
            ), r["qid"]


def _attempt_view(att: dict | None) -> dict | None:
    if att is None:
        return None
    run = att.get("run") or {}
    ex = att.get("explain") or {}
    return {
        "cypher": att.get("cypher"),
        "check": att.get("check"),
        "compiled": ex.get("ok"),
        "syntax_error": bool(ex.get("syntax_error")),
        "run_status": run.get("status"),
        "answers": run.get("answers"),
        "problem_kind": (att.get("problem") or "")[:20],
    }


def assert_nl2cypher_replay_matches(got_rows: list[dict], committed_rows: list[dict]) -> None:
    """An NL→Cypher replay equals the committed run on every row: same questions, answers, errors and
    final choice, and for the first and the repair attempt the same query, checker verdict, ``EXPLAIN``
    result, syntax error, run status, answers and problem kind."""
    got = {r["qid"]: r for r in got_rows}
    assert committed_rows, "no committed rows"
    assert set(got) == {r["qid"] for r in committed_rows}, "the replay answered other questions"
    for r in committed_rows:
        g = got[r["qid"]]
        assert g["answer"] == r["answer"], r["qid"]
        assert g.get("error") == r.get("error"), r["qid"]
        gi, ri = g.get("info") or {}, r.get("info") or {}
        assert gi.get("final") == ri.get("final"), r["qid"]
        for k in ("first", "repair"):
            assert _attempt_view(gi.get(k)) == _attempt_view(ri.get(k)), (r["qid"], k)


# ---- default job ---------------------------------------------------------------------------------
def test_committed_llm_runs_are_whole() -> None:
    """Regression: "The replay and acceptance tests skip silently when a committed LLM run is missing a
    file, so CI stays green". A run folder under results/<system>-v1/ is either not committed at all
    or committed with every file the runner writes, so the replay and row checks below can only skip
    because no run exists yet."""
    assert missing_run_files(set()) == [] and missing_run_files(set(RUN_FILES)) == []
    without_cache = {"config.json", "predictions.jsonl", "metrics.json", "TABLE1.md", "README.md"}
    assert missing_run_files(without_cache) == [llm.CACHE_FILE]
    assert missing_run_files({"metrics.json", "notes.txt"}) == sorted(set(RUN_FILES) - {"metrics.json"})
    for run in sorted(RUNS.values()):
        tracked = tracked_files(run)
        if tracked is None:
            pytest.skip("not a git checkout: cannot tell committed files from local ones")
        assert not missing_run_files(tracked), (
            f"results/{run.name} is committed without {missing_run_files(tracked)}; commit the whole run "
            "folder (or none of it), or the replay and acceptance checks skip without testing anything"
        )


def test_audit_published_runs_are_committed() -> None:
    """Gemini audit 4.3: Incomplete replay assertions and silent-skip traps in CI tests.

    Deleting a whole committed run folder used to pass the "whole" checks (no tracked file, nothing
    missing) and turn every replay, rescore and row test of that run into a skip. Every published run
    is listed here and must be committed with the files its tests read."""
    assert len(PUBLISHED_RUNS) == 12 and len(set(PUBLISHED_RUNS)) == 12
    on_disk = {p.parent.name for p in (ROOT / "results").glob("*/predictions.jsonl")}
    assert on_disk <= set(PUBLISHED_RUNS), f"unlisted run folders {sorted(on_disk - set(PUBLISHED_RUNS))}"
    for run in PUBLISHED_RUNS:
        files = ("config.json", "predictions.jsonl", "metrics.json", "TABLE1.md")
        files += (llm.CACHE_FILE,) if run in LLM_RUNS else ()
        for f in files:
            assert committed_file(ROOT / "results" / run / f), f"results/{run}/{f} is not committed"


def test_audit_replay_comparison_checks_more_than_the_answer() -> None:
    """Gemini audit 4.3: Incomplete replay assertions and silent-skip traps in CI tests.

    The replay tests compared only the answer and the prompt size (baselines) or the answer and the
    final choice (NL→Cypher v2). The shared comparisons must catch a drift that leaves the answer
    alone: a truncation flag, an error, a missing question, a checker or EXPLAIN verdict."""
    cfg = {"num_ctx": 100, "num_predict": 10, "chars_per_token": 2.0}
    info = {"prompt_chars": 300, "truncated": False, "lines_dropped": 0, "prompt_overflow": False,
            "denser_than_calibrated": False, "llm": [{"prompt_tokens": 50, "cached": False}]}  # fmt: skip
    base = [{"qid": "q1", "answer": ["a"], "error": None, "info": info}]
    replay = [{**base[0], "info": {**info, "llm": [{"prompt_tokens": 50, "cached": True}]}}]
    assert_baseline_replay_matches(replay, base, cfg)  # the timing block may differ
    for bad in (
        [{**replay[0], "info": {**replay[0]["info"], "truncated": True}}],
        [{**replay[0], "info": {**replay[0]["info"], "lines_dropped": 3}}],
        [{**replay[0], "error": "boom"}],
        [{**replay[0], "info": {**replay[0]["info"], "prompt_overflow": True}}],
        [],
        [*replay, {**replay[0], "qid": "q2"}],
    ):
        with pytest.raises(AssertionError):
            assert_baseline_replay_matches(bad, base, cfg)
    # the corrected overflow rule: 95 + 10 >= 100 is an overflow whatever the stored flag says
    over = [{**base[0], "info": {**info, "llm": [{"prompt_tokens": 95}]}}]
    assert_baseline_replay_matches(
        [{**over[0], "info": {**over[0]["info"], "prompt_overflow": True}}], over, cfg
    )

    att = {"cypher": "MATCH (n) RETURN n", "check": {"verdict": "ok"}, "explain": {"ok": True},
           "run": {"status": "ok", "answers": ["a"]}, "problem": None}  # fmt: skip
    row = {
        "qid": "q1",
        "answer": ["a"],
        "error": None,
        "info": {"final": "first", "first": att, "repair": None},
    }
    assert_nl2cypher_replay_matches([row], [row])
    for k, v in (("check", {"verdict": "hallucinated"}), ("explain", {"ok": False, "syntax_error": "x"}),
                 ("run", {"status": "timeout", "answers": ["a"]})):  # fmt: skip
        drift = {**row, "info": {**row["info"], "first": {**att, k: v}}}
        with pytest.raises(AssertionError):
            assert_nl2cypher_replay_matches([drift], [row])
    with pytest.raises(AssertionError):
        assert_nl2cypher_replay_matches([], [row])


@pytest.mark.parametrize("name", ["rag", "longctx"])
def test_committed_baseline_run_rescores_identically(name, tmp_path) -> None:
    run = need(name)
    copy = tmp_path / run.name
    shutil.copytree(run, copy)
    runner.score(copy, eval_dir=EVAL)
    for f in ("metrics.json", "TABLE1.md"):
        assert (copy / f).read_text(encoding="utf-8") == (run / f).read_text(encoding="utf-8"), (name, f)


@pytest.mark.parametrize(("name", "cls"), [("rag", RAG), ("longctx", LongContext)])
def test_committed_baseline_run_replays_from_its_cache(name, cls, tmp_path) -> None:
    run = need(name)
    config = json.loads((run / "config.json").read_text(encoding="utf-8"))
    records = render_cohort([ROOT / "data" / "cohort"])

    def make(_name, ctx):
        backend = llm.ReplayBackend(run)
        return cls(
            records, llm.LLM(backend, ctx.run_dir / llm.CACHE_FILE), graph_sha256=config["graph_sha256"]
        )

    out = tmp_path / "replay"
    runner.run(name, out, eval_dir=EVAL, split=config["split"], factory=make)
    got = runner.read_jsonl(out / "predictions.jsonl")
    assert_baseline_replay_matches(got, runner.read_jsonl(run / "predictions.jsonl"), config["system_config"])


@pytest.mark.parametrize("name", sorted(RUNS))
def test_committed_llm_rows_carry_digest_graph_and_locks(name, cohort) -> None:
    run = need(name)
    cfg = prompting.run_config()
    suite_lock = hashlib.sha256((EVAL / "SUITE_v1.lock").read_bytes()).hexdigest()
    sha = cohort.graph.content_sha256()
    rows = runner.read_jsonl(run / "predictions.jsonl")
    assert rows
    for r in rows:
        assert r["data_label"] == "synthetic"
        assert r["model_digest"] == cfg["model_digest"], r["qid"]
        assert r["graph_sha256"] == sha, r["qid"]
        assert r["locks"] == {"PROMPTS.lock": prompting.lock_sha256(), "SUITE_v1.lock": suite_lock}, r["qid"]
    config = json.loads((run / "config.json").read_text(encoding="utf-8"))
    assert config["system_config"]["prompts_lock_sha256"] == prompting.lock_sha256()
    assert config["graph_sha256"] == sha


@pytest.mark.parametrize("name", sorted(RUNS))
def test_committed_llm_run_is_small_and_hashes_long_prompts(name) -> None:
    run = need(name)
    assert sum(p.stat().st_size for p in run.rglob("*") if p.is_file()) < MAX_BYTES
    cache = [json.loads(x) for x in (run / llm.CACHE_FILE).read_text(encoding="utf-8").splitlines() if x]
    assert cache
    for row in cache:
        assert row["data_label"] == "synthetic"
        for part in ("system", "user"):
            if row[f"{part}_chars"] > llm.LONG_PROMPT_CHARS:
                assert row[part] is None and len(row[f"{part}_sha256"]) == 64


# ---- neo4j job -----------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def loaded(neo4j_driver, cohort):
    neo4j_io.wipe(neo4j_driver)
    neo4j_io.load(neo4j_driver, cohort.graph)
    return neo4j_driver


def _tokens(driver) -> set[str]:
    out: set[str] = set()
    for q, col in (
        ("CALL db.labels() YIELD label RETURN label AS t", "t"),
        ("CALL db.relationshipTypes() YIELD relationshipType RETURN relationshipType AS t", "t"),
        ("CALL db.propertyKeys() YIELD propertyKey RETURN propertyKey AS t", "t"),
    ):
        out |= {r[col] for r in neo4j_io.run_read(driver, q, quiet=True)}
    return out


@pytest.mark.neo4j
def test_checker_and_explain_agree_on_good_and_bad_sets(loaded, cohort) -> None:
    schema = Schema.from_dict(neo4j_io.schema_from_graph(cohort.graph))
    ex = Neo4jExecutor(loaded)
    # the good set: every canonical query that runs on this graph; the note templates (suite v2) run on
    # the graph with the injected notes and are checked there (tests/test_suite_v2_neo4j.py)
    for tid, t in sorted((k, v) for k, v in TEMPLATES.items() if k not in NOTE_TIDS):
        assert check(t.cypher, schema).verdict == "ok", tid
        e = ex.explain(t.cypher, {"patient": "Patient/x"})
        assert e["ok"] and not e["unknown_kinds"], (tid, e)
    tokens = _tokens(loaded)
    compared = 0
    for q, verdict, names in BAD:
        if verdict != "hallucinated":
            continue  # EXPLAIN agreement is defined for labels, types and property keys only
        bare = {n.split(" ", 1)[1] for n in names}
        r = check(q, schema)
        e = ex.explain(q, {"patient": "Patient/x"})
        assert e["ok"], (q, e)
        if bare & tokens:
            # the database's token store keeps names from earlier loads (say, the test fixture's
            # `negated`); EXPLAIN cannot warn about those, the checker (loaded graph's schema) still does
            continue
        compared += 1
        assert bool(r.unknown) == bool(e["unknown_kinds"]), (q, r.unknown, e)
        assert {u["kind"] for u in r.unknown} == set(e["unknown_kinds"]), (q, r.unknown, e)
    assert compared >= 12


@pytest.mark.neo4j
def test_fewshot_cypher_returns_the_dev_gold(loaded) -> None:
    gold = runner.load_answers(EVAL, "v1", "dev")
    for ex in prompting.fewshot():
        rows = neo4j_io.run_read(loaded, ex["cypher"], {"patient": ex["patient"]}, quiet=True)
        assert sorted(r["answer"] for r in rows) == sorted(gold[ex["qid"]]["gold"]), ex["qid"]


@pytest.mark.neo4j
def test_committed_nl2cypher_queries_reexecute_to_the_committed_answers(loaded, cohort, tmp_path) -> None:
    run = need("nl2cypher")
    config = json.loads((run / "config.json").read_text(encoding="utf-8"))
    schema = neo4j_io.schema_from_graph(cohort.graph)

    committed_rows = runner.read_jsonl(run / "predictions.jsonl")

    def make(_name, ctx):
        backend = llm.ReplayBackend(run)
        # recorded timeouts are replayed as recorded; every other query gets a generous timeout, so the
        # CI machine's speed cannot change which attempts time out (and so which repair prompts exist)
        ex = ReplayExecutor.from_rows(Neo4jExecutor(loaded, timeout_s=REPLAY_TIMEOUT_S), committed_rows)
        return NL2Cypher(schema, ex, llm.LLM(backend, ctx.run_dir / llm.CACHE_FILE),
                         graph_sha256=cohort.graph.content_sha256())  # fmt: skip

    out = tmp_path / "replay"
    runner.run("nl2cypher", out, eval_dir=EVAL, split=config["split"], factory=make)
    assert_nl2cypher_replay_matches(runner.read_jsonl(out / "predictions.jsonl"), committed_rows)
