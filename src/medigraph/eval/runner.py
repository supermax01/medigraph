"""``medigraph eval run`` and ``medigraph eval score``: answer a frozen suite with one system, then score it.

The runner checks ``SUITE_<suite>.lock`` before it starts and before it scores, and refuses when a
suite file no longer has its locked hash. It passes each system **only** ``{"text", "patient"}``, as a
read-only mapping. ``config.json`` (system, suite, split, lock hashes, ``graph_sha256``, options) is
written **before** the first question, and answers are appended to ``predictions.jsonl`` one question
at a time, so a run can stop and continue with ``--resume``. A resume is refused when the system, suite,
split, suite files, graph or options differ from the recorded run, or when a prediction row names
another system, so one results folder never mixes two runs. ``--max-minutes`` stops starting new
questions once the budget is spent, and questions left unanswered score 0 and are counted.

Scoring is set-F1 per question. A secondary coding of a gold item's evidence resource counts as that
gold item (``medigraph.eval.normalize.answer_context``); an item that cannot be read is dropped and
counted as a false positive, so a malformed or invented item always costs precision.

A results folder holds ``config.json``, ``predictions.jsonl``, ``metrics.json`` and ``TABLE1.md``
(M7 adds ``llm_cache.jsonl``). Every JSON file, and every row of ``predictions.jsonl``, carries
``data_label: "synthetic"``.
"""

from __future__ import annotations

import hashlib
import json
import platform
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .. import __version__
from . import stats
from .normalize import Normalized, answer_context, normalize
from .systems import ORACLE_NOTE, RunContext, create, entry

DATA_LABEL = "synthetic"
TARGET_F1 = 0.75  # PLAN.md / Table 1 target for multi-hop F1 (NL->Cypher, discriminative subset)
SPLITS = ("test", "dev")


class RunError(ValueError):
    pass


class LockError(RunError):
    pass


# What must equal the recorded run before ``--resume`` may add answers to it.
RESUME_KEYS = ("system", "suite", "split", "lock_files", "graph_sha256", "options")


# ---- suite files ---------------------------------------------------------------------------------
def suite_files(suite: str) -> dict[str, str]:
    return {
        "questions": f"questions_{suite}.jsonl",
        "gold": f"gold/gold_answers_{suite}.jsonl",
        "dev_questions": f"dev_questions_{suite}.jsonl",
        "dev_answers": f"dev_answers_{suite}.jsonl",
        "coding_map": f"coding_map_{suite}.json",
        "lock": f"SUITE_{suite}.lock",
    }


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")


def verify_lock(eval_dir: Path, suite: str) -> dict[str, Any]:
    """The lock, after checking every locked suite file's sha256; raises LockError on any difference."""
    lock_path = eval_dir / suite_files(suite)["lock"]
    if not lock_path.is_file():
        raise LockError(f"no {lock_path}; run `medigraph gold --suite {suite}` first")
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    bad = []
    for name, sha in sorted(lock["files"].items()):
        path = eval_dir / name
        got = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        if got != sha:
            bad.append(f"{name}: locked {sha[:12]}, found {got[:12] if got else 'no file'}")
    if bad:
        raise LockError(f"{lock_path} does not match the suite files (refusing): " + "; ".join(bad))
    return lock


def load_questions(eval_dir: Path, suite: str, split: str) -> list[dict[str, Any]]:
    if split not in SPLITS:
        raise RunError(f"split must be one of {SPLITS}")
    files = suite_files(suite)
    return read_jsonl(eval_dir / files["questions" if split == "test" else "dev_questions"])


def load_answers(eval_dir: Path, suite: str, split: str) -> dict[str, dict[str, Any]]:
    files = suite_files(suite)
    rows = read_jsonl(eval_dir / files["gold" if split == "test" else "dev_answers"])
    return {r["qid"]: r for r in rows}


def load_coding_map(eval_dir: Path, suite: str) -> dict[str, Any]:
    """The suite's whole coding map file (``map``, ``by_resource``, ``ambiguous``), or an empty one."""
    path = eval_dir / suite_files(suite)["coding_map"]
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"map": {}, "by_resource": {}}


def score_answer(
    items: Any, gold_row: dict[str, Any], coding: dict[str, Any]
) -> tuple[Normalized, stats.Score]:
    """Normalise one answer against one gold row and score it.

    A secondary coding of an evidence resource of a gold item counts as that gold item; other items go
    through the global coding map. Each distinct item that cannot be read is a false positive.
    """
    ctx = answer_context(gold_row["gold"], gold_row.get("evidence") or {}, coding.get("by_resource") or {})
    norm = normalize(items, coding.get("map") or {}, context=ctx)
    s = stats.set_score(norm.items, gold_row["gold"])
    return norm, stats.Score(s.tp, s.fp + len(set(norm.dropped)), s.fn)


def best_shortcut_f1(gold_row: dict[str, Any]) -> float | None:
    """The highest set-F1 any shortcut answer of the gold row scores against gold (a reference only)."""
    return max(
        (stats.set_f1(s, gold_row["gold"]) for s in (gold_row.get("shortcuts") or {}).values()), default=None
    )


# ---- running -------------------------------------------------------------------------------------
def question_view(q: dict[str, Any]) -> MappingProxyType[str, str]:
    """All a system ever sees of a question."""
    return MappingProxyType({"text": q["text"], "patient": q["patient"]})


def run(
    system: str,
    out: Path,
    *,
    eval_dir: Path = Path("data/eval"),
    suite: str = "v1",
    split: str = "test",
    ctx: RunContext | None = None,
    resume: bool = False,
    max_minutes: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    factory: Callable[[str, RunContext], Any] = create,
) -> dict[str, Any]:
    """Answer every question of the suite split with ``system``; returns the metrics."""
    ctx = ctx or RunContext()
    lock = verify_lock(eval_dir, suite)
    questions = load_questions(eval_dir, suite, split)
    out.mkdir(parents=True, exist_ok=True)
    pred_path = out / "predictions.jsonl"
    config_path = out / "config.json"
    previous_rows: list[dict[str, Any]] = []
    if pred_path.exists() and pred_path.stat().st_size:
        if not resume:
            raise RunError(f"{pred_path} exists; pass --resume to continue it, or choose another --out")
        previous_rows = read_jsonl(pred_path)
    previous = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
    if previous_rows and not previous:
        raise RunError(
            f"{pred_path} has answers but {config_path} is missing, so this cannot be checked to be the "
            "same run; choose another --out"
        )
    others = sorted({str(r.get("system")) for r in previous_rows} - {system})
    if others:
        raise RunError(
            f"{pred_path} holds answers from {', '.join(others)}, not {system}; choose another --out"
        )
    done = {r["qid"] for r in previous_rows}

    sys_obj = factory(system, ctx)
    try:
        graph_sha = sys_obj.graph_sha256() if hasattr(sys_obj, "graph_sha256") else None
        e = entry(system)
        config = {
            "data_label": DATA_LABEL,
            "run_id": out.name,
            "system": system,
            "system_kind": e.kind,
            "note": e.note,
            "suite": suite,
            "split": split,
            "lock_files": lock["files"],
            "graph_sha256": graph_sha,
            "medigraph_version": __version__,
            "python": platform.python_version(),
            "questions": len(questions),
            "max_minutes": max_minutes,
            "stopped_by_budget": False,
            "sessions": list(previous.get("sessions", [])),
            "options": {k: v for k, v in sorted(ctx.options.items())},
        }
        if previous:
            changed = [k for k in RESUME_KEYS if previous.get(k) != config[k]]
            if changed:
                raise RunError(
                    f"{out} holds a different run (it differs in {', '.join(changed)}: recorded "
                    + "; ".join(f"{k}={previous.get(k)!r}" for k in changed)
                    + "); resume only the same system, suite, split, suite files, graph and options"
                )
        write_json(config_path, config)  # before the first question, so a crash leaves it behind
    except BaseException:
        if hasattr(sys_obj, "close"):
            sys_obj.close()
        raise

    started = clock()
    stopped = False
    answered = 0
    seconds = 0.0
    try:
        with pred_path.open("a", encoding="utf-8") as f:
            for q in questions:
                if q["qid"] in done:
                    continue
                if max_minutes is not None and clock() - started >= max_minutes * 60:
                    stopped = True
                    break
                t0 = clock()
                row: dict[str, Any] = {"qid": q["qid"], "system": system, "data_label": DATA_LABEL}
                try:
                    ans = sys_obj.answer(question_view(q))
                    row.update(answer=list(ans.items), info=dict(ans.info), error=None)
                except Exception as exc:  # any failure scores 0 and is recorded
                    row.update(answer=[], info={}, error=f"{type(exc).__name__}: {exc}"[:500])
                row["seconds"] = round(clock() - t0, 4)
                seconds += row["seconds"]
                answered += 1
                f.write(json.dumps(row, sort_keys=True, ensure_ascii=False, default=str) + "\n")
                f.flush()
    finally:
        if hasattr(sys_obj, "close"):
            sys_obj.close()

    config["stopped_by_budget"] = stopped
    config["sessions"] = [*config["sessions"], {"answered": answered, "seconds": round(seconds, 3)}]
    write_json(config_path, config)
    readme = out / "README.md"
    if not readme.exists():
        readme.write_text(results_readme(config), encoding="utf-8")
    return score(out, eval_dir=eval_dir)


def results_readme(config: dict[str, Any]) -> str:
    oracle = config.get("system_kind") == "oracle"
    lines = [
        f"# {config['run_id']}: {config['system']} on suite {config['suite']} ({config['split']} split)",
        "",
        "All data is synthetic (Synthea); nothing here is clinically validated.",
    ]
    if oracle:
        lines += [
            "",
            "This is an oracle run: a graph construction check, not question answering. The oracle reads the "
            "question text, resolves the quoted displays in the graph and answers from the graph; agreement "
            "with gold (computed from the raw FHIR by separate code by the same author) shows that two "
            "implementations agree, not that either is right.",
        ]
    lines += [
        "",
        "- `config.json`: the system, the suite lock hashes it ran against, and the graph's sha256.",
        "- `predictions.jsonl`: one row per question: the raw answer items, any error, seconds.",
        "- `metrics.json` and `TABLE1.md`: scores; `medigraph eval score results/" + config["run_id"] + "`"
        " recomputes them.",
        "",
    ]
    return "\n".join(lines)


# ---- scoring -------------------------------------------------------------------------------------
def score_rows(
    questions: list[dict[str, Any]],
    answers: dict[str, dict[str, Any]],
    predictions: dict[str, dict[str, Any]],
    coding_map: dict[str, str],
) -> list[dict[str, Any]]:
    rows = []
    for q in questions:
        gold = answers[q["qid"]]
        pred = predictions.get(q["qid"])
        if pred is None:
            status, items = "unanswered", None
        elif pred.get("error"):
            status, items = "error", None
        else:
            status, items = "answered", pred.get("answer")
        norm, s = score_answer(items, gold, coding_map)
        shortcut = best_shortcut_f1(gold)
        rows.append(
            {
                "qid": q["qid"],
                "template": q["template"],
                "patient": q["patient"],
                "discriminative": gold.get("discriminative"),
                "status": "empty" if status == "answered" and not norm.items and not norm.dropped else status,
                "f1": round(s.f1, 6),
                "precision": round(s.precision, 6),
                "recall": round(s.recall, 6),
                "exact": s.exact,
                "tp": s.tp,
                "fp": s.fp,
                "fn": s.fn,
                "dropped_items": len(set(norm.dropped)),
                "mapped_secondary": norm.mapped,
                "best_shortcut_f1": round(shortcut, 6) if shortcut is not None else None,
            }
        )
    return rows


def shortcut_reference(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Macro F1 of answering each question with its best shortcut: a reference row, not a system."""
    with_sc = [r for r in rows if r.get("best_shortcut_f1") is not None]
    if not with_sc:
        return None
    disc = [r for r in with_sc if r["discriminative"]]
    by_template: dict[str, list[float]] = defaultdict(list)
    for r in with_sc:
        by_template[r["template"]].append(r["best_shortcut_f1"])
    m_disc, m_all = (
        stats.macro([r["best_shortcut_f1"] for r in disc]),
        stats.macro([r["best_shortcut_f1"] for r in with_sc]),
    )
    return {
        "about": (
            "Per question, the highest set-F1 any of its template's shortcut answers scores against gold "
            "(D26). Discriminative only means no shortcut equals gold; this is how close the best one "
            "comes. Not a system: no system ran."
        ),
        "macro_f1_discriminative": round(m_disc, 6) if m_disc is not None else None,
        "macro_f1_all": round(m_all, 6) if m_all is not None else None,
        "questions_at_or_above_0_75": sum(r["best_shortcut_f1"] >= 0.75 for r in with_sc),
        "n": len(with_sc),
        "per_template": {t: round(stats.macro(v) or 0.0, 6) for t, v in sorted(by_template.items())},
    }


def metrics_from_rows(rows: list[dict[str, Any]], config: dict[str, Any]) -> dict[str, Any]:
    disc = [r for r in rows if r["discriminative"]]
    by_template: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_template[r["template"]].append(r)
    scores = [stats.Score(r["tp"], r["fp"], r["fn"]) for r in rows]
    status = Counter(r["status"] for r in rows)
    oracle = config.get("system_kind") == "oracle"
    headline = stats.summary(disc) if disc else None
    exact = stats.macro([1.0 if r["exact"] else 0.0 for r in rows])
    return {
        "kind": "question-suite",
        "data_label": DATA_LABEL,
        "run_id": config.get("run_id"),
        "system": config.get("system"),
        "system_kind": config.get("system_kind"),
        "note": ORACLE_NOTE if oracle else config.get("note", ""),
        "suite": config.get("suite"),
        "split": config.get("split"),
        "graph_sha256": config.get("graph_sha256"),
        "lock_files": config.get("lock_files"),
        "about": (
            "Set-F1 per question against gold computed from raw FHIR (synthetic Synthea data; nothing "
            "here is clinically validated). Headline: macro F1 on discriminative questions (gold differs "
            "from every shortcut, D26) with a 95% cluster bootstrap CI by patient (10,000 resamples, "
            "seed 1603); the iid CI is next to it. Per-template F1 is indicative (n of 10 or fewer)."
            + (" Oracle rows are a graph construction check, not question answering." if oracle else "")
        ),
        "n": {
            "questions": len(rows),
            "discriminative": len(disc),
            "answered": status.get("answered", 0),
            "empty": status.get("empty", 0),
            "errors": status.get("error", 0),
            "unanswered": status.get("unanswered", 0),
        },
        "headline_macro_f1_discriminative": headline,
        "macro_f1_all": stats.summary(rows),
        "micro_f1_all": round(m, 6) if (m := stats.micro(scores)) is not None else None,
        "exact_match_rate": round(exact, 6) if exact is not None else None,
        "per_template": {
            t: {
                "n": len(rs),
                "macro_f1": round(stats.macro([r["f1"] for r in rs]) or 0.0, 6),
                "indicative": True,
            }
            for t, rs in sorted(by_template.items())
        },
        "shortcut_reference": shortcut_reference(rows),
        "target": None if oracle else {"macro_f1_discriminative": TARGET_F1},
        "met": None if oracle or headline is None else headline["value"] >= TARGET_F1,
        "normalization": {
            "dropped_items": sum(r["dropped_items"] for r in rows),
            "dropped_items_scored_as": "false positives",
            "mapped_secondary": sum(r["mapped_secondary"] for r in rows),
        },
        "bootstrap": {"resamples": stats.RESAMPLES, "seed": stats.SEED, "cluster": "patient"},
        "per_question": rows,
    }


def score(run_dir: Path, *, eval_dir: Path = Path("data/eval")) -> dict[str, Any]:
    """Recompute ``metrics.json`` and ``TABLE1.md`` of a results folder from its predictions."""
    config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    suite, split = config["suite"], config["split"]
    lock = verify_lock(eval_dir, suite)
    if config.get("lock_files") and config["lock_files"] != lock["files"]:
        raise LockError(f"{run_dir} was run against other suite files than {eval_dir} holds now")
    questions = load_questions(eval_dir, suite, split)
    preds: dict[str, dict[str, Any]] = {}
    pred_path = run_dir / "predictions.jsonl"
    for r in read_jsonl(pred_path) if pred_path.is_file() else []:
        preds[r["qid"]] = r  # a later row for the same question wins
    rows = score_rows(
        questions, load_answers(eval_dir, suite, split), preds, load_coding_map(eval_dir, suite)
    )
    metrics = metrics_from_rows(rows, config)
    write_json(run_dir / "metrics.json", metrics)
    (run_dir / "TABLE1.md").write_text(table1(metrics), encoding="utf-8")
    return metrics


# ---- Table 1 for one run -------------------------------------------------------------------------
def fmt(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.3f}"


def fmt_ci(ci: list[float] | None) -> str:
    return "n/a" if not ci else f"{ci[0]:.3f} to {ci[1]:.3f}"


def table1(m: dict[str, Any]) -> str:
    oracle = m["system_kind"] == "oracle"
    h, a = m["headline_macro_f1_discriminative"], m["macro_f1_all"]
    target = "none (graph construction check)" if oracle else f"≥ {TARGET_F1}"
    met = "n/a" if m["met"] is None else ("met" if m["met"] else "not met")
    n = m["n"]
    lines = [
        f"# Table 1: {m['system']} on suite {m['suite']} ({m['split']} split)",
        "",
        "All data is synthetic (Synthea); nothing here is clinically validated."
        + (
            " This is an oracle run: a graph construction check, not question answering. It shows that the "
            "graph gives the same answers as gold, a separate reading of the raw FHIR by the same author."
            if oracle
            else ""
        ),
        "",
        f"Graph sha256: `{m['graph_sha256']}`.",
        "",
        "| metric | value | 95% CI, cluster bootstrap by patient | 95% CI, iid | n | target | met |",
        "|---|---|---|---|---|---|---|",
    ]
    if h is not None:
        lines.append(
            f"| Multi-hop F1, discriminative questions (headline) | {fmt(h['value'])} "
            f"| {fmt_ci(h['ci95_cluster'])} "
            f"| {fmt_ci(h['ci95_iid'])} | {h['n']} ({h['clusters']} patients) | {target} | {met} |"
        )
    lines += [
        f"| Multi-hop F1, all questions | {fmt(a['value'])} | {fmt_ci(a['ci95_cluster'])} "
        f"| {fmt_ci(a['ci95_iid'])} "
        f"| {a['n']} ({a['clusters']} patients) | | |",
        f"| Micro F1, all questions | {fmt(m['micro_f1_all'])} | | | {n['questions']} | | |",
        f"| Exact-match rate | {fmt(m['exact_match_rate'])} | | | {n['questions']} | | |",
        f"| Empty answers / errors / unanswered | {n['empty']} / {n['errors']} / {n['unanswered']} | | | "
        f"{n['questions']} | | |",
    ]
    sc = m.get("shortcut_reference")
    if sc:
        lines.append(
            f"| Reference, not a system: best shortcut per question, discriminative / all questions "
            f"| {fmt(sc['macro_f1_discriminative'])} / {fmt(sc['macro_f1_all'])} | | | {sc['n']} | | |"
        )
    lines += [
        "",
        "Per template (indicative; 10 or fewer questions each). The best-shortcut column is the mean, over "
        "the template's questions, of the highest F1 any shortcut answer scores against gold: "
        "discriminative only means no shortcut equals gold.",
        "",
        "| template | n | macro F1 | best shortcut F1 (reference) |",
        "|---|---|---|---|",
    ]
    sc_t = (sc or {}).get("per_template", {})
    lines += [
        f"| {t} | {v['n']} | {fmt(v['macro_f1'])} | {fmt(sc_t.get(t))} |"
        for t, v in m["per_template"].items()
    ]
    norm = m["normalization"]
    lines += [
        "",
        f"Answer items that could not be read (each distinct one counted as a false positive): "
        f"{norm['dropped_items']}. Secondary codings counted as the gold item or primary coding they "
        f"belong to: {norm['mapped_secondary']}.",
        "",
    ]
    return "\n".join(lines)
