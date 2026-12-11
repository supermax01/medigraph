"""Dev-only smoke runs of the M7 LLM systems: latency, the chars-per-token ratio, and projected run times.

    mise exec -- uv run python scripts/llm_smoke.py --graph out/cohort.json --out output/smoke

* Uses **dev questions only** (``data/eval/dev_questions_v1.jsonl``), never the 4 few-shot examples
  and never a test question: 5 for NL→Cypher, 5 for RAG, and 2 for one patient for long context.
* Unloads the model from the repo-local Ollama first (``keep_alive: 0``), so the first call is cold.
* The chars-per-token ratio is the smallest ``prompt characters / prompt_eval_count`` over the calls
  (the most tokens per character, so the most cautious). Ollama 0.40.17 reports the whole prompt in
  ``prompt_eval_count`` even when it reuses a cached prefix (only ``prompt_eval_duration`` drops), so
  every call measures the ratio; with a server that counted only new tokens, a reused prefix would
  show a larger ratio and the minimum would still come from a cold call.
* Projects the wall time of each system on the test split from the measured latencies. The only thing
  it reads from the test split is how many questions each patient has (no question text, no model
  call). If the projected total is over 4 h, it says so: the plan then switches long context to a 32k
  context before any test-split call.

Writes ``<out>/summary.json`` (and each system's ``llm_cache.jsonl`` under ``<out>/<system>/``).
Synthetic data only.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import urllib.request
from collections import Counter
from pathlib import Path

from medigraph import prompting
from medigraph.baselines.common import budget_chars
from medigraph.baselines.render import render_cohort
from medigraph.eval import runner
from medigraph.eval.systems import RunContext, create

ROOT = Path(__file__).resolve().parents[1]
EVAL = ROOT / "data" / "eval"
NL2CYPHER_QIDS = ["dev-D1-02", "dev-D2-01", "dev-D4-02", "dev-D1-07", "dev-D2-08"]
RAG_QIDS = NL2CYPHER_QIDS
LONGCTX_PATIENT_QIDS = ["dev-D1-08", "dev-D4-08"]  # one patient (a long record: truncated at 64k)
BUDGET_HOURS = 4.0


def unload(model: str) -> None:
    host = os.environ["OLLAMA_HOST"]
    base = host if "://" in host else f"http://{host}"
    body = json.dumps({"model": model, "keep_alive": 0}).encode()
    req = urllib.request.Request(base + "/api/generate", data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=120) as r:
        r.read()


def calls_of(info: dict) -> list[dict]:
    out = list(info.get("llm") or [])
    for key in ("first", "repair"):
        if info.get(key) and info[key].get("llm"):
            out.append(info[key]["llm"])
    return out


def run_system(name: str, qids: list[str], ctx: RunContext, out: Path) -> dict:
    questions = {q["qid"]: q for q in runner.load_questions(EVAL, "v1", "dev")}
    gold = runner.load_answers(EVAL, "v1", "dev")
    coding = runner.load_coding_map(EVAL, "v1")
    fewshot = {ex["qid"] for ex in prompting.fewshot()}
    assert not set(qids) & fewshot, "smoke questions must not be few-shot examples"
    ctx.run_dir = out / name
    ctx.run_dir.mkdir(parents=True, exist_ok=True)
    system = create(name, ctx)
    rows = []
    try:
        for qid in qids:
            q = questions[qid]
            assert q["split"] == "dev"
            t0 = time.monotonic()
            ans = system.answer(runner.question_view(q))
            seconds = time.monotonic() - t0
            _, score = runner.score_answer(ans.items, gold[qid], coding)
            rows.append(
                {
                    "qid": qid,
                    "patient": q["patient"],
                    "seconds": round(seconds, 3),
                    "f1": round(score.f1, 4),
                    "answer": ans.items,
                    "calls": calls_of(ans.info),
                    "final": ans.info.get("final"),
                    "truncated": ans.info.get("truncated"),
                    "prompt_chars": ans.info.get("prompt_chars"),
                }
            )
            print(f"{name} {qid}: {seconds:.1f} s, F1 {score.f1:.2f}", file=sys.stderr, flush=True)
    finally:
        system.close()
    return {"questions": rows, "config": system.describe()}


def ratio(results: dict) -> tuple[float, list[float]]:
    ratios = [
        c["prompt_chars"] / c["prompt_tokens"]
        for r in results.values()
        for q in r["questions"]
        for c in q["calls"]
        if c.get("prompt_tokens") and not c.get("cached")
    ]
    return min(ratios), sorted(round(x, 3) for x in ratios)


def project(results: dict, cpt: float, graph_cohort: list[str]) -> dict:
    test = runner.load_questions(EVAL, "v1", "test")  # only patients and counts are used
    per_patient = Counter(q["patient"] for q in test)
    n = len(test)
    out: dict = {"test_questions": n, "test_patients": len(per_patient)}
    for name in ("nl2cypher", "rag"):
        if name not in results:
            continue
        secs = [q["seconds"] for q in results[name]["questions"]]
        warm = statistics.fmean(secs[1:]) if len(secs) > 1 else secs[0]
        out[name] = {
            "cold_first_s": secs[0],
            "warm_mean_s": round(warm, 2),
            "projected_s": round(secs[0] + warm * (n - 1)),
        }
    if "longctx" in results:
        lq = results["longctx"]["questions"]
        cold, warm = lq[0], lq[1] if len(lq) > 1 else lq[0]
        c0 = cold["calls"][0]
        rate = c0["prompt_tokens"] / c0["prompt_eval_s"] if c0.get("prompt_eval_s") else None
        gen = cold["seconds"] - (c0.get("prompt_eval_s") or 0) - (c0.get("load_s") or 0)
        cfg = prompting.run_config()
        opts = cfg["systems"]["longctx"]
        room = budget_chars(opts["num_ctx"], opts["num_predict"], cpt, cfg["headroom"])
        records = render_cohort(graph_cohort)
        total = 0.0
        per = {}
        for pid, k in sorted(per_patient.items()):
            chars = min(len(records[pid].text()), room)
            tokens = chars / cpt
            t = tokens / rate + gen + (k - 1) * warm["seconds"] if rate else None
            per[pid] = {"questions": k, "prompt_tokens_est": round(tokens), "projected_s": round(t or 0)}
            total += t or 0
        out["longctx"] = {
            "cold_s": cold["seconds"],
            "warm_s": warm["seconds"],
            "cold_prompt_tokens": c0["prompt_tokens"],
            "cold_prompt_eval_tokens_per_s": round(rate, 1) if rate else None,
            "warm_prompt_tokens": warm["calls"][0]["prompt_tokens"],
            "warm_prompt_eval_s": warm["calls"][0].get("prompt_eval_s"),
            # Ollama 0.40 reports the whole prompt in prompt_eval_count even when a cached prefix is
            # reused, so reuse shows in the time spent reading the prompt, not in the count
            "prefix_reused": (warm["calls"][0].get("prompt_eval_s") or 0)
            < (c0.get("prompt_eval_s") or 0) / 10,
            "budget_chars_at_calibrated_ratio": room,
            "projected_s": round(total),
            "per_patient": per,
        }
    total = sum(v["projected_s"] for k, v in out.items() if isinstance(v, dict) and "projected_s" in v)
    out["projected_total_s"] = total
    out["projected_total_h"] = round(total / 3600, 2)
    out["over_4h"] = total > BUDGET_HOURS * 3600
    out["rule"] = (
        "projected total over 4 h: switch long context to a 32k context before any test-split call"
        if out["over_4h"]
        else "projected total within 4 h: keep num_ctx 65536 for long context"
    )
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--graph", type=Path, default=ROOT / "out" / "cohort.json")
    ap.add_argument("--cohort", nargs="+", default=[str(ROOT / "data" / "cohort")])
    ap.add_argument("--out", type=Path, default=ROOT / "output" / "smoke")
    ap.add_argument("--systems", default="nl2cypher,rag,longctx")
    ap.add_argument("--no-unload", action="store_true")
    args = ap.parse_args()
    if os.environ.get("OLLAMA_HOST", "").rstrip("/").removeprefix("http://") != "127.0.0.1:11435":
        raise SystemExit("run under `mise exec --`: OLLAMA_HOST must be the repo-local 127.0.0.1:11435")
    cfg = prompting.run_config()
    if not args.no_unload:
        unload(cfg["llm"].partition(":")[2])
    args.out.mkdir(parents=True, exist_ok=True)
    plan = {"nl2cypher": NL2CYPHER_QIDS, "rag": RAG_QIDS, "longctx": LONGCTX_PATIENT_QIDS}
    results = {}
    for name in args.systems.split(","):
        ctx = RunContext(graph_path=args.graph, cohort=args.cohort)
        results[name] = run_system(name, plan[name], ctx, args.out)
    cpt, ratios = ratio(results)
    summary = {
        "data_label": "synthetic",
        "about": "dev-question smoke runs (no test question was sent to the model); scripts/llm_smoke.py",
        "chars_per_token_min": round(cpt, 4),
        "chars_per_token_all_uncached_calls": ratios,
        "run_config_chars_per_token": cfg["chars_per_token"],
        "results": results,
        "projection": project(results, cpt, args.cohort),
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=1, sort_keys=True) + "\n")
    print(json.dumps({k: summary[k] for k in ("chars_per_token_min", "projection")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
