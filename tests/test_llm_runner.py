"""The M7 systems through ``medigraph eval run`` with the fake LLM (dev split only; no model, no Neo4j):
per-row model digest, graph sha256 and lock hashes, the completion cache on resume after a crash, the
time budget, patient grouping, the prompt-lock check on scoring, and the Table 1 lines. Synthetic data."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from medigraph import llm, prompting
from medigraph.baselines import longctx, rag
from medigraph.baselines.render import render_cohort
from medigraph.eval import runner
from medigraph.neo4j_io import schema_from_graph
from medigraph.nl2cypher import NL2Cypher
from tests.conftest import ROOT
from tests.test_nl2cypher import GOOD, HALLUCINATED, FakeExecutor, fenced

EVAL = ROOT / "data" / "eval"


@pytest.fixture(scope="module")
def records():
    return render_cohort([ROOT / "data" / "cohort"])


@pytest.fixture
def eval_dir(tmp_path) -> Path:
    d = tmp_path / "eval"
    shutil.copytree(EVAL, d)
    return d


def gold_replier(crash_after: int | None = None):
    """A fake model that answers each dev question with its gold codes (so scores are checkable)."""
    by_text = {(q["patient"], q["text"]): q["qid"] for q in runner.load_questions(EVAL, "v1", "dev")}
    gold = runner.load_answers(EVAL, "v1", "dev")
    calls = {"n": 0}

    def reply(req: llm.Request) -> str:
        calls["n"] += 1
        if crash_after is not None and calls["n"] > crash_after:
            raise KeyboardInterrupt("simulated crash")
        question = req.user.rsplit("Question: ", 1)[1].split("\n", 1)[0]
        patient = "Patient/" + req.user.split("Patient Patient/", 1)[1].split(":", 1)[0]
        return json.dumps(gold[by_text[patient, question]]["gold"])

    return reply, calls


def baseline_factory(cls, records, reply):
    def make(name, ctx):
        return cls(
            records, llm.LLM(llm.FakeBackend(reply), ctx.run_dir / llm.CACHE_FILE), graph_sha256="g" * 64
        )

    return make


def test_rag_run_rows_carry_digest_graph_and_locks(records, eval_dir, tmp_path) -> None:
    reply, calls = gold_replier()
    out = tmp_path / "rag-dev"
    m = runner.run(
        "rag", out, eval_dir=eval_dir, split="dev", factory=baseline_factory(rag.RAG, records, reply)
    )
    rows = runner.read_jsonl(out / "predictions.jsonl")
    assert len(rows) == 30 and calls["n"] == 30
    suite_lock = hashlib.sha256((eval_dir / "SUITE_v1.lock").read_bytes()).hexdigest()
    for r in rows:
        assert r["model_digest"] == "fake-digest" and r["graph_sha256"] == "g" * 64
        assert r["locks"] == {"PROMPTS.lock": prompting.lock_sha256(), "SUITE_v1.lock": suite_lock}
        assert r["data_label"] == "synthetic"
    order = {q["qid"]: q["patient"] for q in runner.load_questions(EVAL, "v1", "dev")}
    seq = [order[r["qid"]] for r in rows]
    assert seq == sorted(seq)  # grouped by patient
    cfg = json.loads((out / "config.json").read_text())
    assert cfg["system_config"]["prompts_lock_sha256"] == prompting.lock_sha256()
    assert cfg["system_config"]["num_ctx"] == 16384 and cfg["locks"] == rows[0]["locks"]
    assert m["headline_macro_f1_discriminative"] is None and m["macro_f1_all"]["value"] == 1.0
    assert m["target"] is None and m["met"] is None  # baselines are reported, with no target
    assert m["llm"]["baseline"]["unreadable_replies"] == 0 and m["llm"]["calls"]["llm_calls"] == 30
    table = (out / "TABLE1.md").read_text()
    assert "Retrieved chunks left out" in table and "≥ 0.75" not in table
    cache = [json.loads(x) for x in (out / llm.CACHE_FILE).read_text().splitlines()]
    assert len(cache) == 30 and all(c["data_label"] == "synthetic" and c["user"] is None for c in cache)
    readme = (out / "README.md").read_text()
    assert "synthetic" in readme and "llm_cache.jsonl" in readme and "replay:results/rag-dev" in readme


def test_resume_after_a_crash_reuses_the_cache(records, eval_dir, tmp_path) -> None:
    out = tmp_path / "lc"
    reply, _ = gold_replier(crash_after=3)
    with pytest.raises(KeyboardInterrupt):
        runner.run("longctx", out, eval_dir=eval_dir, split="dev",
                   factory=baseline_factory(longctx.LongContext, records, reply))  # fmt: skip
    assert len(runner.read_jsonl(out / "predictions.jsonl")) == 3
    assert len((out / llm.CACHE_FILE).read_text().splitlines()) == 3
    reply2, calls2 = gold_replier()
    m = runner.run("longctx", out, eval_dir=eval_dir, split="dev", resume=True,
                   factory=baseline_factory(longctx.LongContext, records, reply2))  # fmt: skip
    assert calls2["n"] == 27  # the 3 answered questions were not asked again
    assert m["n"]["answered"] == 30 and m["n"]["unanswered"] == 0
    bl = m["llm"]["baseline"]
    assert "truncated_prompts" in bl and bl["untruncated"]["n"] == 30 - bl["truncated_prompts"]
    table = (out / "TABLE1.md").read_text()
    assert "Prompts truncated (oldest lines dropped)" in table and "Macro F1 on untruncated" in table


def test_budget_cut_off_marks_the_rest_unanswered(records, eval_dir, tmp_path) -> None:
    reply, _ = gold_replier()
    ticks = iter(range(0, 10**6, 30))  # each clock read advances 30 s
    m = runner.run("rag", tmp_path / "r", eval_dir=eval_dir, split="dev", max_minutes=2,
                   clock=lambda: next(ticks), factory=baseline_factory(rag.RAG, records, reply))  # fmt: skip
    assert m["n"]["unanswered"] > 0 and m["n"]["answered"] + m["n"]["unanswered"] == 30
    cfg = json.loads((tmp_path / "r" / "config.json").read_text())
    assert cfg["stopped_by_budget"] is True


def test_scoring_refuses_when_the_prompts_changed(records, eval_dir, tmp_path) -> None:
    reply, _ = gold_replier()
    out = tmp_path / "r"
    runner.run("rag", out, eval_dir=eval_dir, split="dev", factory=baseline_factory(rag.RAG, records, reply))
    cfg = json.loads((out / "config.json").read_text())
    cfg["system_config"]["prompts_lock_sha256"] = "0" * 64
    (out / "config.json").write_text(json.dumps(cfg))
    with pytest.raises(runner.LockError, match="other prompts"):
        runner.score(out, eval_dir=eval_dir)


def test_resume_refuses_another_model(records, eval_dir, tmp_path) -> None:
    reply, _ = gold_replier(crash_after=2)
    out = tmp_path / "r"
    with pytest.raises(KeyboardInterrupt):
        runner.run(
            "rag", out, eval_dir=eval_dir, split="dev", factory=baseline_factory(rag.RAG, records, reply)
        )

    def other(name, ctx):
        model = llm.LLM(llm.FakeBackend(["[]"], model="another"), ctx.run_dir / llm.CACHE_FILE)
        return rag.RAG(records, model, graph_sha256="g" * 64)

    with pytest.raises(runner.RunError, match="system_config"):
        runner.run("rag", out, eval_dir=eval_dir, split="dev", resume=True, factory=other)


def test_nl2cypher_run_prints_the_hallucination_line(cohort, eval_dir, tmp_path) -> None:
    schema = schema_from_graph(cohort.graph)
    replies = iter([fenced(HALLUCINATED), fenced(GOOD)] + [fenced(GOOD)] * 40)

    def make(name, ctx):
        return NL2Cypher(schema, FakeExecutor(), llm.LLM(llm.FakeBackend(lambda req: next(replies))),
                         graph_sha256=cohort.graph.content_sha256())  # fmt: skip

    out = tmp_path / "nl"
    m = runner.run("nl2cypher", out, eval_dir=eval_dir, split="dev", factory=make)
    nc = m["llm"]["nl2cypher"]
    assert nc["n"] == 30 and nc["hallucination"]["count"] == 1 and nc["after_repair"]["repairs"] == 1
    assert nc["hallucination"]["met"] is True  # 1 of 30 is 0.033
    assert m["target"] == {"macro_f1_discriminative": 0.75}
    table = (out / "TABLE1.md").read_text()
    assert "| Cypher hallucination rate, first attempt | 0.033 (1 of 30) | | | 30 | ≤ 0.05 | met |" in table
    assert "No query produced, first attempt" in table and "EXPLAIN agreement" in table


def test_run_script_refuses_any_other_ollama_and_keeps_the_plan_order(tmp_path) -> None:
    import os
    import shutil as sh
    import subprocess

    script = ROOT / "scripts" / "run_llm_suite.sh"
    bash = sh.which("bash")
    if bash is None:
        pytest.skip("no bash")
    env = {**os.environ, "MEDIGRAPH_CACHE": str(tmp_path), "MEDIGRAPH_CAFFEINATED": "1",
           "OLLAMA_HOST": "127.0.0.1:11434"}  # fmt: skip
    proc = subprocess.run([bash, str(script)], env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 1 and "not the repo-local 127.0.0.1:11435" in proc.stderr
    text = script.read_text(encoding="utf-8")
    assert "for system in nl2cypher rag longctx; do" in text and "--resume --max-minutes" in text
    assert "ollama serve" not in text  # it never starts a server


# ---- review fixes (each test names the finding it covers) ------------------------------------------
CONNECTION_REFUSED = "http://127.0.0.1:11435/api/chat: <urlopen error [Errno 61] Connection refused>"


def failing_after(reply, k: int):
    """``reply`` for the first ``k`` calls, then the error OllamaBackend raises when the server is down."""
    n = {"calls": 0}

    def flaky(req: llm.Request) -> str:
        n["calls"] += 1
        if n["calls"] > k:
            raise llm.LLMError(CONNECTION_REFUSED)
        return reply(req)

    return flaky, n


def test_llm_error_aborts_without_a_row(records, eval_dir, tmp_path) -> None:
    """Regression: "If Ollama goes down mid-run, every remaining question is saved as a permanent error
    that --resume never retries". The crash here is a real LLMError (the model server refusing the
    connection), not a KeyboardInterrupt: the session stops at the first failure with no row for that
    question, and --resume asks it and every later question."""
    reply, _ = gold_replier()
    flaky, n = failing_after(reply, 3)
    out = tmp_path / "lc"
    with pytest.raises(runner.ModelUnavailable, match="--resume"):
        runner.run("longctx", out, eval_dir=eval_dir, split="dev",
                   factory=baseline_factory(longctx.LongContext, records, flaky))  # fmt: skip
    rows = runner.read_jsonl(out / "predictions.jsonl")
    assert len(rows) == 3 and not any(r["error"] for r in rows)
    assert n["calls"] == 4  # it stopped at the failure instead of racing through the other 26 questions
    cfg = json.loads((out / "config.json").read_text())
    assert "Connection refused" in cfg["sessions"][-1]["stopped_by_model_error"]
    m = json.loads((out / "metrics.json").read_text())
    assert m["n"]["errors"] == 0 and m["n"]["unanswered"] == 27
    assert m["partial_run"]["answered"] == 3 and "model error" in m["partial_run"]["reason"]
    assert "Partial run: 3 of 30 questions answered" in (out / "README.md").read_text()
    reply2, calls2 = gold_replier()
    m = runner.run("longctx", out, eval_dir=eval_dir, split="dev", resume=True,
                   factory=baseline_factory(longctx.LongContext, records, reply2))  # fmt: skip
    assert calls2["n"] == 27 and m["n"]["answered"] == 30 and m["n"]["errors"] == 0
    assert "partial_run" not in m and "Partial run" not in (out / "README.md").read_text()


def test_resume_retries_llm_error_rows(records, eval_dir, tmp_path) -> None:
    """Regression: "If Ollama goes down mid-run, every remaining question is saved as a permanent error
    that --resume never retries": rows that an older runner wrote for model errors are asked again on
    --resume (a later row for a question wins when scoring), while other system errors stay."""
    out = tmp_path / "lc"
    reply, _ = gold_replier(crash_after=3)
    with pytest.raises(KeyboardInterrupt):
        runner.run("longctx", out, eval_dir=eval_dir, split="dev",
                   factory=baseline_factory(longctx.LongContext, records, reply))  # fmt: skip
    done = {r["qid"] for r in runner.read_jsonl(out / "predictions.jsonl")}
    rest = [q["qid"] for q in runner.load_questions(EVAL, "v1", "dev") if q["qid"] not in done]
    with (out / "predictions.jsonl").open("a", encoding="utf-8") as f:
        for qid in rest:  # what the old runner wrote for every question once the server went down
            old = {"qid": qid, "system": "longctx", "answer": [], "info": {}, "seconds": 0.01,
                   "error": f"LLMError: {CONNECTION_REFUSED}"}  # fmt: skip
            f.write(json.dumps(old) + "\n")
    assert runner.score(out, eval_dir=eval_dir)["n"]["errors"] == 27
    reply2, calls2 = gold_replier()
    m = runner.run("longctx", out, eval_dir=eval_dir, split="dev", resume=True,
                   factory=baseline_factory(longctx.LongContext, records, reply2))  # fmt: skip
    assert calls2["n"] == 27 and m["n"]["errors"] == 0 and m["macro_f1_all"]["value"] == 1.0
    assert runner.model_failure({"error": "LLMError: x"})
    assert not runner.model_failure({"error": "KeyError: x"})


def _nl2cypher_factory(cohort, replies):
    schema = schema_from_graph(cohort.graph)

    def make(name, ctx):
        return NL2Cypher(schema, FakeExecutor(), llm.LLM(llm.FakeBackend(lambda req: next(replies))),
                         graph_sha256=cohort.graph.content_sha256())  # fmt: skip

    return make


def test_partial_run_is_labelled(cohort, records, eval_dir, tmp_path) -> None:
    """Regression: "Partial (budget-stopped) runs are not labelled partial in metrics.json, TABLE1.md or
    the README block". The budget cut-off of the existing test, checked in every output."""
    from medigraph.eval import report

    reply, _ = gold_replier()
    ticks = iter(range(0, 10**6, 30))  # each clock read advances 30 s
    out = tmp_path / "rag-dev"
    m = runner.run("rag", out, eval_dir=eval_dir, split="dev", max_minutes=2,
                   clock=lambda: next(ticks), factory=baseline_factory(rag.RAG, records, reply))  # fmt: skip
    k = m["n"]["questions"] - m["n"]["unanswered"]
    assert 0 < k < 30
    saved = json.loads((out / "metrics.json").read_text())
    expected = {
        "answered": k,
        "questions": 30,
        "unanswered": 30 - k,
        "stopped_by_budget": True,
        "reason": "stopped by the --max-minutes 2 budget",
    }
    assert saved["partial_run"] == m["partial_run"] == expected
    label = f"partial run: {k} of 30 questions answered (stopped by the --max-minutes 2 budget)"
    assert f"**Partial run: {k} of 30 questions answered" in (out / "TABLE1.md").read_text()
    assert f"**Partial run: {k} of 30 questions answered" in (out / "README.md").read_text()
    assert f"**{label}**" in report.table([out]) and f"**{label}**" in "\n".join(report.llm_tables([out]))
    # NL->Cypher stopped by its budget: the hallucination target is not judged on the questions it reached
    replies = iter([fenced(GOOD)] * 40)
    ticks2 = iter(range(0, 10**6, 30))
    nl_out = tmp_path / "nl-dev"
    m2 = runner.run("nl2cypher", nl_out, eval_dir=eval_dir, split="dev", max_minutes=2,
                    clock=lambda: next(ticks2), factory=_nl2cypher_factory(cohort, replies))  # fmt: skip
    h = m2["llm"]["nl2cypher"]["hallucination"]
    assert h["rate"] == 0.0 and h["met"] is None and h["not_judged"].startswith("partial run")
    assert "| ≤ 0.05 | n/a (partial run:" in (nl_out / "TABLE1.md").read_text()
    assert "| n/a (partial run) |" in "\n".join(report.llm_tables([nl_out]))
    # a resumed session that answers the rest drops the label
    replies3 = iter([fenced(GOOD)] * 40)
    m3 = runner.run("nl2cypher", nl_out, eval_dir=eval_dir, split="dev", resume=True,
                    factory=_nl2cypher_factory(cohort, replies3))  # fmt: skip
    assert "partial_run" not in m3 and m3["llm"]["nl2cypher"]["hallucination"]["met"] is True
    assert "Partial run" not in (nl_out / "TABLE1.md").read_text()
    assert "Partial run" not in (nl_out / "README.md").read_text()


def test_hallucination_met_not_improved_by_missing_queries(cohort, eval_dir, tmp_path) -> None:
    """Regression: "Hallucination-rate 'met' verdict improves when questions produce no query
    (unanswered, errored or no Cypher)". A complete run whose model wrote no Cypher for some questions
    is judged on the queries it wrote, and the table shows both rates."""
    replies = iter([fenced(HALLUCINATED), fenced(GOOD)] + ["I cannot write that query."] * 28
                   + [fenced(GOOD)] * 40)  # fmt: skip
    out = tmp_path / "nl"
    m = runner.run("nl2cypher", out, eval_dir=eval_dir, split="dev",
                   factory=_nl2cypher_factory(cohort, replies))  # fmt: skip
    nc = m["llm"]["nl2cypher"]
    h = nc["hallucination"]
    assert nc["no_query_count"] > 0 and h["rate"] <= 0.05  # the per-question rate alone would say met
    assert h["queries"] == 30 - nc["no_query_count"] and h["rate_among_queries"] > 0.05
    assert h["met"] is False and h["not_judged"] is None
    table = (out / "TABLE1.md").read_text()
    verdict = f"| ≤ 0.05 | not met (judged on the {h['queries']} of 30 questions that produced a query: "
    assert verdict in table
    assert "| Cypher hallucination rate among the first-attempt queries written |" in table


def test_model_note_follows_the_run_config(records, eval_dir, tmp_path) -> None:
    """Regression: "Model description in TABLE1/README is hard-coded and can be false ("4-bit",
    "seed 16") for other models or backends"."""
    base = {"temperature": 0.0, "seed": 16, "digest": "d"}
    q4 = runner.model_note({**base, "backend": "ollama", "model": "qwen3:30b-a3b-instruct-2507-q4_K_M"})
    assert "4-bit quantised" in q4 and "temperature 0, seed 16" in q4 and "through Ollama" in q4
    fp16 = runner.model_note({**base, "backend": "ollama", "model": "qwen3:30b-a3b-fp16"})
    assert "4-bit" not in fp16 and "fp16 weights" in fp16
    q8 = runner.model_note({**base, "backend": "ollama", "model": "qwen3:14b-q8_0"})
    assert "8-bit quantised" in q8 and "4-bit" not in q8
    plain = runner.model_note({**base, "backend": "ollama", "model": "qwen3:30b-a3b"})
    assert "bit" not in plain and "weights" not in plain  # the tag names no precision: no claim
    claude = runner.model_note({**base, "backend": "anthropic", "model": "some-model-id"})
    assert "seed 16" not in claude and "takes no seed" in claude and "local" not in claude
    replayed = runner.model_note({**base, "backend": "replay", "replays": "anthropic", "model": "m"})
    assert "Anthropic" in replayed and "replayed" in replayed and "seed" not in replayed.split(";")[0]
    # TABLE1 builds its model line from the recorded config as well
    reply, _ = gold_replier()
    out = tmp_path / "r"
    m = runner.run("rag", out, eval_dir=eval_dir, split="dev",
                   factory=baseline_factory(rag.RAG, records, reply))  # fmt: skip
    cfg = m["llm"]["system_config"]
    assert cfg["temperature"] == 0.0 and cfg["seed"] == 16
    m["llm"]["system_config"] = {**cfg, "backend": "anthropic", "model": "some-model-id", "digest": None,
                                 "ollama_version": None}  # fmt: skip
    table = runner.table1(m)
    assert "Ollama None" not in table and "seed 16" not in table and "4-bit" not in table
    m["llm"]["system_config"] = {**cfg, "backend": "ollama", "model": "qwen3:30b-a3b-fp16",
                                 "ollama_version": "0.40.17"}  # fmt: skip
    table = runner.table1(m)
    assert "Ollama 0.40.17" in table and "seed 16" in table and "4-bit" not in table


def test_run_script_projection_matches_the_smoke_runs() -> None:
    """Regression: "run_llm_suite.sh misstates the smoke-run projection (47 min, not 45)": the script's
    figure is the sum docs/runs.md gives (and output/smoke/summary.json, when the smoke run is here)."""
    import re

    text = (ROOT / "scripts" / "run_llm_suite.sh").read_text(encoding="utf-8")
    minutes = int(re.search(r"projected about (\d+) minutes in all", text.replace("\n# ", " ")).group(1))
    runs = (ROOT / "docs" / "runs.md").read_text(encoding="utf-8")
    para = runs.split("**Projected wall time", 1)[1].split("\n\n", 1)[0]
    secs = [int(x.replace(",", "")) for x in re.findall(r"about ([\d,]+) s\b", para)]
    assert len(secs) == 3 and minutes == round(sum(secs) / 60)
    assert f"about {round(sum(secs) / 3600, 2)} h in all" in para.replace("\n", " ")
    summary = ROOT / "output" / "smoke" / "summary.json"
    if summary.is_file():  # gitignored: present only where the smoke run was made
        assert json.loads(summary.read_text())["projection"]["projected_total_s"] == sum(secs)
