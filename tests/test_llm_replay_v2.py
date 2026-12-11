"""Committed suite-v2 LLM runs (the note questions) replay in CI, like the v1 runs in test_llm_replay.py.

The orchestrator makes these runs (``scripts/run_llm_suite.sh --suite v2``) and commits them; until a run
is committed (tracked by git) its tests skip, and a run folder committed with only some of its files
fails. Default job: each committed v2 baseline run re-scores to its committed files, and re-running it
from its ``llm_cache.jsonl`` gives the committed answers, with records rendered from the raw cohort
plus the injected notes; rows carry the frozen model digest, the notes graph's sha256 and the current
lock hashes (``SUITE_v2.lock``). ``neo4j`` job (selected only once ``results/nl2cypher-v2`` is
committed): the committed NL→Cypher queries re-execute on the notes graph to the committed answers.
Synthetic data only.
"""

from __future__ import annotations

import hashlib
import json
import shutil

import pytest

from medigraph import llm, neo4j_io, prompting
from medigraph.baselines.longctx import LongContext
from medigraph.baselines.rag import RAG
from medigraph.baselines.render import render_cohort
from medigraph.eval import runner
from medigraph.nl2cypher import REPLAY_TIMEOUT_S, Neo4jExecutor, NL2Cypher, ReplayExecutor
from tests.conftest import COHORT_DIR, NOTES_DIR, ROOT, committed_file
from tests.test_llm_replay import MAX_BYTES, RUN_FILES, missing_run_files, tracked_files

EVAL = ROOT / "data" / "eval"
RUNS = {name: ROOT / "results" / f"{name}-v2" for name in ("nl2cypher", "rag", "longctx")}


def committed(name: str) -> bool:
    return all(committed_file(RUNS[name] / f) for f in ("predictions.jsonl", "metrics.json", llm.CACHE_FILE))


def need(name: str):
    if not committed(name):
        pytest.skip(f"no committed {name} run on suite v2 yet (results/{name}-v2)")
    return RUNS[name]


def test_committed_v2_llm_runs_are_whole() -> None:
    for run in sorted(RUNS.values()):
        tracked = tracked_files(run)
        if tracked is None:
            pytest.skip("not a git checkout: cannot tell committed files from local ones")
        assert not missing_run_files(tracked), (run.name, missing_run_files(tracked), RUN_FILES)


@pytest.mark.parametrize("name", ["rag", "longctx"])
def test_committed_v2_baseline_run_rescores_identically(name, tmp_path) -> None:
    run = need(name)
    copy = tmp_path / run.name
    shutil.copytree(run, copy)
    runner.score(copy, eval_dir=EVAL)
    for f in ("metrics.json", "TABLE1.md"):
        assert (copy / f).read_text(encoding="utf-8") == (run / f).read_text(encoding="utf-8"), (name, f)


@pytest.mark.parametrize(("name", "cls"), [("rag", RAG), ("longctx", LongContext)])
def test_committed_v2_baseline_run_replays_from_its_cache(name, cls, tmp_path) -> None:
    run = need(name)
    config = json.loads((run / "config.json").read_text(encoding="utf-8"))
    records = render_cohort([COHORT_DIR, NOTES_DIR])  # the v2 inputs: the record includes the notes

    def make(_name, ctx):
        backend = llm.ReplayBackend(run)
        return cls(
            records, llm.LLM(backend, ctx.run_dir / llm.CACHE_FILE), graph_sha256=config["graph_sha256"]
        )

    out = tmp_path / "replay"
    runner.run(name, out, eval_dir=EVAL, suite="v2", split=config["split"], factory=make)
    got = {r["qid"]: r for r in runner.read_jsonl(out / "predictions.jsonl")}
    rows = [r for r in runner.read_jsonl(run / "predictions.jsonl") if not r.get("error")]
    assert rows
    for r in rows:
        assert got[r["qid"]]["answer"] == r["answer"], r["qid"]
        assert got[r["qid"]]["info"]["prompt_chars"] == r["info"]["prompt_chars"], r["qid"]


@pytest.mark.parametrize("name", sorted(RUNS))
def test_committed_v2_llm_rows_carry_digest_graph_and_locks(name, cohort_notes) -> None:
    run = need(name)
    cfg = prompting.run_config()
    suite_lock = hashlib.sha256((EVAL / "SUITE_v2.lock").read_bytes()).hexdigest()
    sha = cohort_notes.graph.content_sha256()
    rows = runner.read_jsonl(run / "predictions.jsonl")
    assert rows
    for r in rows:
        assert r["data_label"] == "synthetic" and r["model_digest"] == cfg["model_digest"], r["qid"]
        assert r["graph_sha256"] == sha, r["qid"]
        assert r["locks"] == {"PROMPTS.lock": prompting.lock_sha256(), "SUITE_v2.lock": suite_lock}, r["qid"]
    config = json.loads((run / "config.json").read_text(encoding="utf-8"))
    assert config["suite"] == "v2" and config["graph_sha256"] == sha
    assert config["system_config"]["prompts_lock_sha256"] == prompting.lock_sha256()
    assert sum(p.stat().st_size for p in run.rglob("*") if p.is_file()) < MAX_BYTES


_NL2CYPHER_V2 = (
    pytest.mark.neo4j if committed("nl2cypher") else pytest.mark.skip(reason="no committed nl2cypher-v2 run")
)


@_NL2CYPHER_V2
def test_committed_v2_nl2cypher_queries_reexecute_to_the_committed_answers(
    neo4j_driver, cohort_notes, tmp_path
) -> None:
    neo4j_io.wipe(neo4j_driver)
    neo4j_io.load(neo4j_driver, cohort_notes.graph)
    run = RUNS["nl2cypher"]
    config = json.loads((run / "config.json").read_text(encoding="utf-8"))
    schema = neo4j_io.schema_from_graph(cohort_notes.graph)
    committed_rows = runner.read_jsonl(run / "predictions.jsonl")

    def make(_name, ctx):
        ex = ReplayExecutor.from_rows(Neo4jExecutor(neo4j_driver, timeout_s=REPLAY_TIMEOUT_S), committed_rows)
        return NL2Cypher(schema, ex, llm.LLM(llm.ReplayBackend(run), ctx.run_dir / llm.CACHE_FILE),
                         graph_sha256=cohort_notes.graph.content_sha256())  # fmt: skip

    out = tmp_path / "replay"
    runner.run("nl2cypher", out, eval_dir=EVAL, suite="v2", split=config["split"], factory=make)
    got = {r["qid"]: r for r in runner.read_jsonl(out / "predictions.jsonl")}
    rows = [r for r in committed_rows if not r.get("error")]
    assert rows
    for r in rows:
        assert got[r["qid"]]["answer"] == r["answer"], r["qid"]
        assert got[r["qid"]]["info"]["final"] == r["info"]["final"], r["qid"]
