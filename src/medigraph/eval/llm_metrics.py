"""Metrics of the M7 LLM runs, computed from the prediction rows alone (so committed runs re-score in CI).

NL→Cypher (every rate is over **all questions of the split**, unanswered and failed ones included):

* ``hallucination_rate``: first-attempt queries with at least one label, relationship type or property
  key that the schema has nowhere (:mod:`medigraph.cypher_check`), per question. Target ≤ 0.05.
  ``no_query_rate`` (no first-attempt query: no Cypher in the reply, an error, or the question was
  never reached) is always reported next to it, because a system that writes no query cannot
  hallucinate one. A question with no query lowers the per-question rate, so the target is never
  judged met on that rate alone: ``met`` is False when the per-question rate is already over the
  target (more answers can only add hallucinations), otherwise None (not judged) while any question is
  unanswered or failed or no query was written at all, and otherwise judged on
  ``rate_among_queries`` (hallucinated / queries written), which no-query replies cannot lower.
* ``strict_rate``: the checker's stricter reading (a property must exist on the label its variable is
  bound to). Checker only; ``EXPLAIN`` cannot see this.
* first attempt: write rejected, syntax error (``EXPLAIN`` fails to compile), runtime error (timeouts
  and non-syntax ``EXPLAIN`` rejections included) and empty-result rates; ``after_repair``: the same
  hallucination and no-query rates for the query each question ended with (the repair if there was
  one); macro F1 had only the first attempt's rows been used.
* ``checker_coverage``: property references the checker could check / all it saw (the rest are
  unknown-skip: aliases, map literals).
* ``explain_agreement``: per query that ``EXPLAIN`` compiled, whether the checker's "some name is
  unknown" equals ``EXPLAIN``'s unknown-label / type / property warnings (01N50, 01N51, 01N52). Defined
  for labels, types and global property keys only. ``EXPLAIN`` sees the database's token store, which
  keeps names from earlier loads; the checker sees the loaded graph's schema.

Baselines: answers that could not be read as a list, replies cut at ``num_predict``, rows whose prompt
the server may have cut (``prompt_overflow``: its token count reached ``num_ctx``, or the prompt had
fewer characters per token than calibrated), and for long context the truncated prompts and macro F1
on the untruncated questions. Truncation comes from the prompt build the runner records for every
question before any model call (``config.json`` ``plan``), so failed and unanswered untruncated
questions stay in that subset and score 0; a ``prompt_overflow`` row counts as truncated. For RAG,
chunks left out for the budget. Every LLM run: calls, cached calls, token totals and seconds per
question. Synthetic data.
"""

from __future__ import annotations

import statistics
from collections.abc import Callable, Mapping
from typing import Any

from . import stats

HALLUCINATION_TARGET = 0.05


def _rate(k: int, n: int) -> float | None:
    return round(k / n, 6) if n else None


def call_stats(questions: list[dict[str, Any]], preds: Mapping[str, dict[str, Any]]) -> dict[str, Any]:
    calls = cached = 0
    ptok = ctok = 0
    seconds = []
    for q in questions:
        row = preds.get(q["qid"])
        if row is None:
            continue
        seconds.append(float(row.get("seconds") or 0.0))
        info = row.get("info") or {}
        summaries = list(info.get("llm") or [])
        for att in (info.get("first"), info.get("repair")):
            if att and att.get("llm"):
                summaries.append(att["llm"])
        for s in summaries:
            calls += 1
            cached += bool(s.get("cached"))
            ptok += int(s.get("prompt_tokens") or 0)
            ctok += int(s.get("completion_tokens") or 0)
    return {
        "llm_calls": calls,
        "cached_calls": cached,
        "prompt_tokens": ptok,
        "completion_tokens": ctok,
        "seconds_total": round(sum(seconds), 3),
        "seconds_per_question_mean": round(statistics.fmean(seconds), 3) if seconds else None,
        "seconds_per_question_median": round(statistics.median(seconds), 3) if seconds else None,
        "note": "prompt_tokens counts what the server evaluated; a reused prompt prefix is not counted again",
    }


def hallucination_met(
    rate: float | None, rate_among_queries: float | None, n: int, queries: int, incomplete: int
) -> tuple[bool | None, str | None, str | None]:
    """The hallucination target's verdict, the rate it was judged on, and why it was not judged.

    Questions without a query (unanswered, failed, or no Cypher in the reply) lower the per-question
    rate, so they must not make the target look met. A per-question rate already over the target is a
    miss whatever the missing questions would add; otherwise a partial or failed run is not judged,
    and a complete run is judged on the rate among the queries actually written.
    """
    if rate is None:
        return None, None, "no questions"
    if rate > HALLUCINATION_TARGET:
        return False, "rate", None
    if incomplete:
        return None, None, f"partial run: {incomplete} of {n} questions unanswered or failed"
    if not queries or rate_among_queries is None:
        return None, None, "no query was written"
    return rate_among_queries <= HALLUCINATION_TARGET, "rate_among_queries", None


def nl2cypher_metrics(
    questions: list[dict[str, Any]],
    preds: Mapping[str, dict[str, Any]],
    first_f1: Callable[[dict[str, Any], list[Any] | None], float],
    discriminative: Mapping[str, bool],
) -> dict[str, Any]:
    n = len(questions)
    c = dict.fromkeys(
        ("unanswered", "errors", "no_query", "hallucinated", "strict", "write_rejected", "syntax_error",
         "explain_error", "runtime_error", "timeout", "empty", "ran", "repaired", "final_no_query",
         "final_hallucinated", "agree", "explain_compiled", "checker_only", "explain_only", "checked",
         "skipped"),
        0,
    )  # fmt: skip
    f1_first: list[float] = []
    f1_first_disc: list[float] = []
    for q in questions:
        row = preds.get(q["qid"])
        first = repair = None
        if row is None:
            c["unanswered"] += 1
        elif row.get("error"):
            c["errors"] += 1
        else:
            info = row.get("info") or {}
            first, repair = info.get("first"), info.get("repair")
        if first is None or first.get("cypher") is None:
            c["no_query"] += 1
        else:
            chk = first.get("check") or {}
            c["hallucinated"] += chk.get("verdict") == "hallucinated"
            c["strict"] += bool(chk.get("strict_hallucinated"))
            c["write_rejected"] += chk.get("verdict") == "write_rejected"
            c["checked"] += int(chk.get("checked") or 0)
            c["skipped"] += int(chk.get("skipped") or 0)
            ex = first.get("explain") or {}
            c["syntax_error"] += bool(ex.get("syntax_error"))
            c["explain_error"] += bool(ex.get("error"))
            run = first.get("run") or {}
            status = run.get("status")
            # a query Neo4j compiles but will not plan or run (a missing parameter, say) is a runtime error
            c["runtime_error"] += status in ("runtime_error", "timeout") or bool(ex.get("error"))
            c["timeout"] += status == "timeout"
            c["empty"] += status == "empty"
            c["ran"] += status in ("ok", "empty")
        if repair is not None:
            c["repaired"] += 1
        last = repair if repair is not None else first
        if last is None or last.get("cypher") is None:
            c["final_no_query"] += 1
        elif (last.get("check") or {}).get("verdict") == "hallucinated":
            c["final_hallucinated"] += 1
        for att in (first, repair):
            ex = (att or {}).get("explain") or {}
            if not ex.get("ok"):
                continue
            c["explain_compiled"] += 1
            checker = bool((att.get("check") or {}).get("unknown"))
            server = bool(ex.get("unknown_kinds"))
            c["agree"] += checker == server
            c["checker_only"] += checker and not server
            c["explain_only"] += server and not checker
        run = (first or {}).get("run") or {}
        items = run.get("answers") if run.get("status") == "ok" else []
        f = first_f1(q, items if first is not None else None)
        f1_first.append(f)
        if discriminative.get(q["qid"]):
            f1_first_disc.append(f)
    hall = _rate(c["hallucinated"], n)
    queries = n - c["no_query"]
    hall_q = _rate(c["hallucinated"], queries)
    met, judged_on, not_judged = hallucination_met(hall, hall_q, n, queries, c["unanswered"] + c["errors"])
    total_refs = c["checked"] + c["skipped"]
    return {
        "about": "rates over all questions of the split; see medigraph.eval.llm_metrics",
        "n": n,
        "unanswered": c["unanswered"],
        "errors": c["errors"],
        "hallucination": {
            "rate": hall,
            "count": c["hallucinated"],
            "target_max": HALLUCINATION_TARGET,
            "queries": queries,
            "rate_among_queries": hall_q,
            "met": met,
            "judged_on": judged_on,
            "not_judged": not_judged,
        },
        "no_query_rate": _rate(c["no_query"], n),
        "no_query_count": c["no_query"],
        "strict_rate": _rate(c["strict"], n),
        "first_attempt": {
            "write_rejected_rate": _rate(c["write_rejected"], n),
            "syntax_error_rate": _rate(c["syntax_error"], n),
            "explain_error_rate": _rate(c["explain_error"], n),
            "runtime_error_rate": _rate(c["runtime_error"], n),
            "timeouts": c["timeout"],
            "empty_result_rate": _rate(c["empty"], n),
            "ran": c["ran"],
            "macro_f1_all": round(stats.macro(f1_first) or 0.0, 6) if f1_first else None,
            "macro_f1_discriminative": round(stats.macro(f1_first_disc) or 0.0, 6) if f1_first_disc else None,
        },
        "after_repair": {
            "repairs": c["repaired"],
            "hallucination_rate": _rate(c["final_hallucinated"], n),
            "no_query_rate": _rate(c["final_no_query"], n),
        },
        "checker_coverage": round(c["checked"] / total_refs, 6) if total_refs else None,
        "property_references": {"checked": c["checked"], "skipped": c["skipped"]},
        "explain_agreement": {
            "rate": _rate(c["agree"], c["explain_compiled"]),
            "queries": c["explain_compiled"],
            "agree": c["agree"],
            "checker_only": c["checker_only"],
            "explain_only": c["explain_only"],
            "defined_for": "labels, relationship types and global property keys",
        },
    }


def baseline_metrics(
    system: str,
    questions: list[dict[str, Any]],
    preds: Mapping[str, dict[str, Any]],
    scored: list[dict[str, Any]],
    plan: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Baseline counts; ``plan`` is the runner's per-question prompt build (``config.json``), which
    says whether each question's prompt is truncated whether or not the question was answered."""
    parse_errors = reply_cut = truncated = dropped_chunks = overflow = failed = unknown = 0
    untrunc: list[dict[str, Any]] = []
    by_qid = {r["qid"]: r for r in scored}
    for q in questions:
        row = preds.get(q["qid"])
        info = (row or {}).get("info") or {}
        answered = row is not None and not row.get("error")
        planned = (plan or {}).get(q["qid"]) or {}
        if answered:
            parse_errors += bool(info.get("parse_error"))
            reply_cut += bool(info.get("reply_truncated"))
            dropped_chunks += int(info.get("chunks_dropped_for_budget") or 0)
            overflow += bool(info.get("prompt_overflow"))
        if "truncated" in planned:
            cut, known = bool(planned["truncated"]), True
        else:  # a run recorded before the plan existed: only answered rows say
            cut, known = bool(info.get("truncated")), answered
        cut = cut or (answered and bool(info.get("prompt_overflow")))
        if cut:
            truncated += 1
        elif known:
            untrunc.append(by_qid[q["qid"]])
            failed += not answered
        else:
            unknown += 1
    out: dict[str, Any] = {
        "n": len(questions),
        "unreadable_replies": parse_errors,
        "replies_cut_at_num_predict": reply_cut,
        "prompt_overflow": overflow,
    }
    if system == "longctx":
        disc = [r for r in untrunc if r["discriminative"]]
        out["truncated_prompts"] = truncated
        out["untruncated"] = {
            "n": len(untrunc),
            "macro_f1_all": round(stats.macro([r["f1"] for r in untrunc]) or 0.0, 6) if untrunc else None,
            "macro_f1_discriminative": round(stats.macro([r["f1"] for r in disc]) or 0.0, 6)
            if disc
            else None,
            "n_discriminative": len(disc),
            "failed_or_unanswered": failed,  # in the subset, scored 0
            "truncation_unknown": unknown,  # failed or unanswered with no recorded plan: left out
        }
    if system == "rag":
        out["chunks_dropped_for_budget"] = dropped_chunks
    return out
