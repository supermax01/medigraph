"""``medigraph eval run`` and ``medigraph eval score``: answer a frozen suite with one system, then score it.

The runner checks ``SUITE_<suite>.lock`` before it starts and before it scores, and refuses when a
suite file no longer has its locked hash. It passes each system **only** ``{"text", "patient"}``, as a
read-only mapping. ``config.json`` (system, suite, split, lock hashes, ``graph_sha256``, options) is
written **before** the first question, and answers are appended to ``predictions.jsonl`` one question
at a time, so a run can stop and continue with ``--resume``. A resume is refused when the system, suite,
split, suite files, graph or options differ from the recorded run, or when a prediction row names
another system, so one results folder never mixes two runs. ``--max-minutes`` stops starting new
questions once the budget is spent, and questions left unanswered score 0 and are counted; such a run
is labelled partial in ``metrics.json``, ``TABLE1.md``, its ``README.md`` and the README results block.

A system error on one question (an exception from ``answer``) is recorded in its row and scores 0. A
model error (:class:`medigraph.llm.LLMError`: the server is unreachable, failed, or a replay has no
cached reply) is not the system's answer: the session stops at once with no row for that question
(:class:`ModelUnavailable`), and ``--resume`` asks it and every later question again. Rows that an
older version wrote for model errors are asked again on ``--resume`` too.

Scoring is set-F1 per question. A secondary coding of a gold item's evidence resource counts as that
gold item (``medigraph.eval.normalize.answer_context``); an item that cannot be read is dropped and
counted as a false positive, so a malformed or invented item always costs precision.

A results folder holds ``config.json``, ``predictions.jsonl``, ``metrics.json`` and ``TABLE1.md``, and
for the LLM systems ``llm_cache.jsonl`` (``medigraph.llm``). LLM rows also carry the model digest, the
graph sha256 and the sha256 of ``PROMPTS.lock`` and of the suite lock; scoring an LLM run refuses
when ``PROMPTS.lock`` changed since the run, and adds the NL→Cypher and baseline metrics of
``medigraph.eval.llm_metrics``. Every JSON file, and every row of ``predictions.jsonl``, carries
``data_label: "synthetic"``.

Post-hoc systems (``rag-names``, ``longctx-names``; added 2026-12-11, after the frozen test-split runs)
run only on the suites their registry entry names, carry a ``posthoc`` label in ``config.json``,
``metrics.json``, ``TABLE1.md`` and their ``README.md``, and are scored by concept name
(``medigraph.eval.posthoc.score_names``) instead of by code; scoring one also refuses when
``PROMPTS_posthoc.lock`` changed since the run, and when the name table differs from
``data/eval/posthoc/NAMES_v2.lock`` or from the sha256 the run recorded when it started.
"""

from __future__ import annotations

import hashlib
import json
import platform
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .. import __version__
from ..llm import LLMError
from . import llm_metrics, stats
from .normalize import Normalized, answer_context, normalize
from .systems import LLM_SYSTEMS, ORACLE_NOTE, RunContext, base_system, create, entry

DATA_LABEL = "synthetic"
TARGET_F1 = 0.75  # PLAN.md / Table 1 target for multi-hop F1 (NL->Cypher, discriminative subset)
TARGETED_SYSTEMS = ("nl2cypher",)  # the baselines are reported, with no target
SPLITS = ("test", "dev")


# Where each suite's gold comes from, and what its data is. Suite v1's gold is a reading of the raw FHIR;
# suite v2 asks about facts medigraph injected into its own synthetic notes, so its gold comes from the
# injector's seeds plus the raw FHIR, and an oracle there can only return what the note extractor found.
NOTE_SUITES = frozenset({"v2"})


def note_suite(suite: str | None) -> bool:
    return suite in NOTE_SUITES


def gold_from(suite: str | None) -> str:
    """What the suite's gold is computed from, as a phrase ("the raw FHIR", or the seeds plus it)."""
    return "medigraph's injected-note seeds plus the raw FHIR" if note_suite(suite) else "the raw FHIR"


def data_line(suite: str | None) -> str:
    """The synthetic-data sentence of one run's files."""
    if note_suite(suite):
        return (
            "All data is synthetic (Synthea, plus notes medigraph wrote itself); nothing here is clinically "
            "validated."
        )
    return "All data is synthetic (Synthea); nothing here is clinically validated."


def below_one(m: dict[str, Any]) -> list[str]:
    """The questions of a scored run whose set-F1 is under 1.0, in file order."""
    return [r["qid"] for r in m.get("per_question") or [] if r["f1"] < 1.0]


def oracle_gold_sentence(m: dict[str, Any]) -> str:
    """What an oracle run's agreement with gold shows, true for its suite and its scores.

    "The same answers as gold" is said only when every question is exact. On a note suite the oracle can
    only return what the note extractor found, and the extractor misses facts written in held-out forms
    by design (D17), so the sentence says so and lists the questions below F1 1.0.
    """
    suite = m.get("suite")
    misses = below_one(m)
    if note_suite(suite):
        head = (
            " On this suite gold is computed by separate code by the same author from "
            f"{gold_from(suite)}; it never runs the note extractor. The oracle can only return what the "
            "extractor found, and the extractor misses facts written in held-out forms by design (D17)."
        )
        if not misses:
            return head + " Here it gives the same answers as gold on every question."
        return (
            head + f" It does not give gold's answer on every question: below F1 1.0 here are "
            f"{', '.join(misses)} (docs/eval-disagreements.md explains each miss)."
        )
    if not misses:
        return (
            " It shows that the graph gives the same answers as gold, a separate reading of the raw FHIR by "
            "the same author."
        )
    return (
        " Gold is a separate reading of the raw FHIR by the same author; the graph does not give gold's "
        f"answer on every question: below F1 1.0 here are {', '.join(misses)}."
    )


class RunError(ValueError):
    pass


class LockError(RunError):
    pass


class ModelUnavailable(RunError):
    """The model failed mid-run; the session stopped with no row for the question it was on."""


def model_failure(row: dict[str, Any]) -> bool:
    """A row recording a model error (LLMError) rather than an answer: ``--resume`` asks it again."""
    return str(row.get("error") or "").startswith(f"{LLMError.__name__}:")


# What must equal the recorded run before ``--resume`` may add answers to it.
RESUME_KEYS = ("system", "suite", "split", "lock_files", "graph_sha256", "options", "system_config")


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
    """The lock, after checking every locked suite file's sha256, and the v1 lock and note seeds a lock
    records as inputs (``suite_v1_lock_sha256``, ``notes_seeds_sha256``); raises LockError on any
    difference."""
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
    # Inputs a lock records outside ``files`` that can be checked without rebuilding anything: the v1
    # lock a later suite builds on, and the note seeds (when they are next to the suite). The cohort
    # manifest and the notes bundles are pinned by the graph sha256 tests instead.
    inputs = {"suite_v1_lock_sha256": (suite_files("v1")["lock"], True),
              "notes_seeds_sha256": ("gold/notes_seeds.jsonl", False)}  # fmt: skip
    for key, (name, required) in inputs.items():
        sha = lock.get(key)
        path = eval_dir / name
        if not sha or (not required and not path.is_file()):
            continue
        got = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        if got != sha:
            bad.append(f"{key} ({name}): locked {sha[:12]}, found {got[:12] if got else 'no file'}")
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
    allowed = entry(system).suites
    if allowed and suite not in allowed:
        raise RunError(f"{system} runs only on suite {', '.join(allowed)}, not {suite}")
    lock = verify_lock(eval_dir, suite)
    posthoc_cfg = posthoc_config(system, eval_dir) if entry(system).posthoc else None  # checks the name table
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
    done = {r["qid"] for r in previous_rows if not model_failure(r)}  # model errors are asked again

    ctx.run_dir = out
    ctx.notes_required = any(q.get("needs_notes") for q in questions)  # suite v2: the injected notes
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
        if posthoc_cfg is not None:
            config["posthoc"] = posthoc_cfg
        row_extra: dict[str, Any] = {}
        if hasattr(sys_obj, "describe"):
            config["system_config"] = sys_obj.describe()
        if hasattr(sys_obj, "row_fields"):
            lock_name = suite_files(suite)["lock"]
            suite_lock = hashlib.sha256((eval_dir / lock_name).read_bytes()).hexdigest()
            row_extra = dict(sys_obj.row_fields())
            row_extra["locks"] = {**row_extra.get("locks", {}), lock_name: suite_lock}
            config["locks"] = row_extra["locks"]
        if getattr(sys_obj, "order_by_patient", False):
            questions = sorted(questions, key=lambda q: q["patient"])  # stable: file order within a patient
        if hasattr(sys_obj, "plan"):  # what each prompt will be, known before any model call
            config["plan"] = {q["qid"]: _plan(sys_obj, q) for q in sorted(questions, key=lambda q: q["qid"])}
        if previous:
            changed = [k for k in RESUME_KEYS if previous.get(k) != config.get(k)]
            if names_run(config) and _names_sha(previous) != _names_sha(config):
                changed.append("posthoc.names_table_sha256")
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
    failure: tuple[str, LLMError] | None = None
    try:
        with pred_path.open("a", encoding="utf-8") as f:
            for q in questions:
                if q["qid"] in done:
                    continue
                if max_minutes is not None and clock() - started >= max_minutes * 60:
                    stopped = True
                    break
                t0 = clock()
                row: dict[str, Any] = {
                    "qid": q["qid"],
                    "system": system,
                    "data_label": DATA_LABEL,
                    **row_extra,
                }
                try:
                    ans = sys_obj.answer(question_view(q))
                    row.update(answer=list(ans.items), info=dict(ans.info), error=None)
                except LLMError as exc:  # the model failed, not the system: stop, write no row
                    failure = (q["qid"], exc)
                    break
                except Exception as exc:  # any other failure scores 0 and is recorded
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
    session: dict[str, Any] = {"answered": answered, "seconds": round(seconds, 3)}
    if failure is not None:
        session["stopped_by_model_error"] = f"{failure[0]}: {type(failure[1]).__name__}: {failure[1]}"[:500]
    config["sessions"] = [*config["sessions"], session]
    write_json(config_path, config)
    metrics = score(out, eval_dir=eval_dir)
    (out / "README.md").write_text(results_readme(config, metrics), encoding="utf-8")
    if failure is not None:
        qid, exc = failure
        raise ModelUnavailable(
            f"the model failed on {qid} ({type(exc).__name__}: {exc}); the session stopped after "
            f"{answered} answered question(s), with no row for {qid}. Fix the model server, then run "
            "the same command with --resume to ask it and the rest."
        ) from exc
    return metrics


def posthoc_config(system: str, eval_dir: Path = Path("data/eval")) -> dict[str, Any]:
    """The post-hoc label a post-hoc system's run carries (``config.json`` and ``metrics.json``), with
    the sha256 of the name table it is scored against, checked against ``NAMES_v2.lock`` when it starts
    (raises LockError when they differ)."""
    from .posthoc import NamesTableError, posthoc_label, verify_names_lock

    e = entry(system)
    label = posthoc_label("suite v2 answered and scored by concept name", e.posthoc)
    try:
        table_sha = verify_names_lock(names_table_path(eval_dir))
    except (NamesTableError, OSError) as exc:
        raise LockError(str(exc)) from exc
    return {**label, "base_system": e.base, "answer_format": "names", "names_table_sha256": table_sha}


def names_run(config: dict[str, Any]) -> bool:
    """Whether a run answered with concept names (a post-hoc names run), so it is scored by name."""
    return (config.get("posthoc") or {}).get("answer_format") == "names"


def _names_sha(config: dict[str, Any]) -> str | None:
    return (config.get("posthoc") or {}).get("names_table_sha256")


def names_table_for(run_dir: Path, config: dict[str, Any], eval_dir: Path) -> tuple[dict[str, Any], str]:
    """The name table a names run is scored against, and its sha256. Refuses (LockError) when the table
    differs from ``NAMES_v2.lock``, or from the sha256 the run recorded when it started. The runs made
    before runs recorded it (``results/rag-v2-names``, ``results/longctx-v2-names``) are checked against
    the lock alone, which was written after them (data/eval/posthoc/README.md)."""
    from . import posthoc

    path = names_table_path(eval_dir)
    try:
        sha = posthoc.verify_names_lock(path)
    except (posthoc.NamesTableError, OSError) as exc:
        raise LockError(str(exc)) from exc
    recorded = _names_sha(config)
    if recorded is not None and recorded != sha:
        raise LockError(
            f"{run_dir} was run against name table {recorded[:12]}, but {path} is {sha[:12]} now (refusing)"
        )
    return posthoc.load_names_table(path), sha


def posthoc_note(m: dict[str, Any]) -> str:
    """The sentence that labels a post-hoc run in its TABLE1.md and README.md."""
    p = m.get("posthoc") or {}
    return (
        f"**Post-hoc run, added {p.get('added')} after the frozen test-split runs; not one of the frozen "
        f"results.** Why: {p.get('reason')}. This run is the frozen `{p.get('base_system')}` baseline (same "
        "model, options, render, retrieval or truncation, and parser) with a post-hoc answer prompt that "
        "asks for concept names (`src/medigraph/prompts/posthoc/`, frozen in `PROMPTS_posthoc.lock` "
        "before its model calls). A name counts as a gold concept when, ignoring case, spacing and "
        "punctuation, it equals the concept's display, one of its surface forms in "
        "`src/medigraph/synth/note_vocab.tsv` (held-out forms included) or a display its code has in the "
        "raw cohort FHIR (`data/eval/posthoc/names_v2.json`); any other name is a false positive. The "
        "frozen code-scored run of this baseline stays the result of record."
    )


def _plan(sys_obj: Any, q: dict[str, Any]) -> dict[str, Any]:
    try:
        return dict(sys_obj.plan(question_view(q)))
    except Exception as exc:  # the question will fail the same way when it is answered
        return {"error": f"{type(exc).__name__}: {exc}"[:200]}


def partial_label(m: dict[str, Any]) -> str | None:
    """``partial run: k of n questions answered (why)`` for a run with unanswered questions, else None."""
    p = m.get("partial_run")
    if not p:
        return None
    return f"partial run: {p['answered']} of {p['questions']} questions answered ({p['reason']})"


def results_readme(config: dict[str, Any], metrics: dict[str, Any] | None = None) -> str:
    oracle = config.get("system_kind") == "oracle"
    suite = config.get("suite")
    lines = [
        f"# {config['run_id']}: {config['system']} on suite {config['suite']} ({config['split']} split)",
        "",
        data_line(suite),
    ]
    label = partial_label(metrics or {})
    if label:
        lines += ["", f"**{label[0].upper()}{label[1:]}.** The unanswered questions score 0 and are counted."]
    if config.get("posthoc"):
        lines += ["", posthoc_note(config)]
    if oracle and note_suite(suite):
        misses = below_one(metrics or {})
        lines += [
            "",
            "This is an oracle run: a graph construction check, not question answering. The oracle reads the "
            "question text, resolves the quoted displays in the graph and answers from the graph, so on "
            "these note questions it can only return what the note extractor found. Gold is computed by "
            f"separate code by the same author from {gold_from(suite)}, and never runs the extractor. A "
            "fact written in a held-out form has no Mention by design (D17), so the oracle misses it"
            + (
                f": it does not give gold's answer on every question (below F1 1.0: {', '.join(misses)}; "
                "docs/eval-disagreements.md explains each miss)."
                if misses
                else "; on this run it gives gold's answer on every question."
            )
            + " Agreement shows that two implementations agree, not that either is right.",
        ]
    elif oracle:
        lines += [
            "",
            "This is an oracle run: a graph construction check, not question answering. The oracle reads the "
            "question text, resolves the quoted displays in the graph and answers from the graph; agreement "
            "with gold (computed from the raw FHIR by separate code by the same author) shows that two "
            "implementations agree, not that either is right.",
        ]
    llm = config.get("system") in LLM_SYSTEMS
    if llm:
        cfg = config.get("system_config") or {}
        lines += ["", f"Model: `{cfg.get('model')}` (digest `{cfg.get('digest')}`). " + model_note(cfg)]
    lines += [
        "",
        "- `config.json`: the system, the suite lock hashes it ran against, and the graph's sha256.",
        "- `predictions.jsonl`: one row per question: the raw answer items, any error, seconds"
        + (
            "; for LLM systems also what each attempt did, the model digest and the lock hashes."
            if llm
            else "."
        ),
        "- `metrics.json` and `TABLE1.md`: scores; `medigraph eval score results/" + config["run_id"] + "`"
        " recomputes them.",
    ]
    if llm:
        lines.append(
            "- `llm_cache.jsonl`: every model reply, keyed by sha256 of the backend, model, digest, options "
            "and prompt (long prompts are stored as hashes only). `MEDIGRAPH_LLM=replay:results/"
            + config["run_id"]
            + "` re-runs the system from it without the model."
        )
    lines.append("")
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


def _partial_run(rows: list[dict[str, Any]], status: Counter[str], config: dict[str, Any]) -> dict[str, Any]:
    sessions = config.get("sessions") or []
    last = sessions[-1] if sessions else {}
    if config.get("stopped_by_budget"):
        mm = config.get("max_minutes")
        reason = f"stopped by the --max-minutes {mm:g} budget" if mm is not None else "stopped by its budget"
    elif last.get("stopped_by_model_error"):
        reason = "stopped by a model error; --resume asks the rest"
    else:
        reason = "the run did not finish"
    return {
        "answered": len(rows) - status.get("unanswered", 0),
        "questions": len(rows),
        "unanswered": status.get("unanswered", 0),
        "stopped_by_budget": bool(config.get("stopped_by_budget")),
        "reason": reason,
    }


def about_metrics(suite: str | None, oracle: bool) -> str:
    """The ``about`` text of ``metrics.json``: what gold is on this suite and how the run is scored."""
    if note_suite(suite):
        source = (
            f"Set-F1 per question against gold computed from {gold_from(suite)} (synthetic Synthea data "
            "plus notes medigraph wrote itself; nothing here is clinically validated)."
        )
    else:
        source = (
            "Set-F1 per question against gold computed from raw FHIR (synthetic Synthea data; nothing "
            "here is clinically validated)."
        )
    text = (
        source + " Headline: macro F1 on discriminative questions (gold differs from every shortcut, D26) "
        "with a 95% cluster bootstrap CI by patient (10,000 resamples, seed 1603); the iid CI is next to "
        "it. Per-template F1 is indicative (n of 10 or fewer)."
    )
    if oracle:
        text += " Oracle rows are a graph construction check, not question answering."
        if note_suite(suite):
            text += (
                " On this suite they can only return what the note extractor found, which misses facts "
                "written in held-out forms by design (D17), so they need not give gold's answers."
            )
    return text


def metrics_from_rows(rows: list[dict[str, Any]], config: dict[str, Any]) -> dict[str, Any]:
    disc = [r for r in rows if r["discriminative"]]
    by_template: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_template[r["template"]].append(r)
    scores = [stats.Score(r["tp"], r["fp"], r["fn"]) for r in rows]
    status = Counter(r["status"] for r in rows)
    oracle = config.get("system_kind") == "oracle"
    targeted = not oracle and config.get("system") in TARGETED_SYSTEMS
    headline = stats.summary(disc) if disc else None
    exact = stats.macro([1.0 if r["exact"] else 0.0 for r in rows])
    partial = {"partial_run": _partial_run(rows, status, config)} if status.get("unanswered") else {}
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
        "about": about_metrics(config.get("suite"), oracle),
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
        "target": {"macro_f1_discriminative": TARGET_F1} if targeted else None,
        "met": None if not targeted or headline is None else headline["value"] >= TARGET_F1,
        "normalization": {
            "dropped_items": sum(r["dropped_items"] for r in rows),
            "dropped_items_scored_as": "false positives",
            "mapped_secondary": sum(r["mapped_secondary"] for r in rows),
        },
        "bootstrap": {"resamples": stats.RESAMPLES, "seed": stats.SEED, "cluster": "patient"},
        **partial,  # only when some question is unanswered: committed complete runs keep their format
        "per_question": rows,
    }


def names_table_path(eval_dir: Path) -> Path:
    """The post-hoc suite-v2 name table next to the suite files (``<eval_dir>/posthoc/names_v2.json``)."""
    return eval_dir / "posthoc" / "names_v2.json"


def score(run_dir: Path, *, eval_dir: Path = Path("data/eval")) -> dict[str, Any]:
    """Recompute ``metrics.json`` and ``TABLE1.md`` of a results folder from its predictions."""
    config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    suite, split = config["suite"], config["split"]
    lock = verify_lock(eval_dir, suite)
    if config.get("lock_files") and config["lock_files"] != lock["files"]:
        raise LockError(f"{run_dir} was run against other suite files than {eval_dir} holds now")
    run_prompts = (config.get("system_config") or {}).get("prompts_lock_sha256")
    if run_prompts:
        from .. import prompting

        try:
            now = prompting.checked_lock_sha256()
        except prompting.PromptLockError as exc:
            raise LockError(str(exc)) from exc
        if now != run_prompts:
            raise LockError(f"{run_dir} was run with other prompts than PROMPTS.lock freezes now (refusing)")
    run_posthoc_prompts = (config.get("system_config") or {}).get("posthoc_prompts_lock_sha256")
    if run_posthoc_prompts:
        from .. import prompting

        try:
            now = prompting.checked_posthoc_lock_sha256()
        except prompting.PromptLockError as exc:
            raise LockError(str(exc)) from exc
        if now != run_posthoc_prompts:
            raise LockError(f"{run_dir} was run with other prompts than PROMPTS_posthoc.lock freezes now")
    questions = load_questions(eval_dir, suite, split)
    preds: dict[str, dict[str, Any]] = {}
    pred_path = run_dir / "predictions.jsonl"
    for r in read_jsonl(pred_path) if pred_path.is_file() else []:
        preds[r["qid"]] = r  # a later row for the same question wins
    answers = load_answers(eval_dir, suite, split)
    coding = load_coding_map(eval_dir, suite)
    names = names_run(config)
    if names:
        from . import posthoc

        table, table_sha = names_table_for(run_dir, config, eval_dir)
        rows = posthoc.names_score_rows(questions, answers, preds, table)
    else:
        rows = score_rows(questions, answers, preds, coding)
    metrics = metrics_from_rows(rows, config)
    if names:
        metrics["posthoc"] = config["posthoc"]
        metrics["names"] = posthoc.names_section(rows, table, table_sha, _names_sha(config))
        metrics["about"] += (
            " Post-hoc run (added after the frozen test-split runs): the answers are concept names, scored "
            "by name against the gold concepts (see names); unmatched names count as false positives."
        )
    if config.get("system") in LLM_SYSTEMS:
        metrics["llm"] = llm_section(config, questions, preds, rows, answers, coding)
    write_json(run_dir / "metrics.json", metrics)
    (run_dir / "TABLE1.md").write_text(table1(metrics), encoding="utf-8")
    return metrics


def llm_section(
    config: dict[str, Any],
    questions: list[dict[str, Any]],
    preds: dict[str, dict[str, Any]],
    rows: list[dict[str, Any]],
    answers: dict[str, dict[str, Any]],
    coding: dict[str, Any],
) -> dict[str, Any]:
    """The NL→Cypher or baseline metrics of an LLM run, plus call counts and the run configuration."""
    system = config["system"]
    out: dict[str, Any] = {"system_config": config.get("system_config")}
    if system == "nl2cypher":

        def first_f1(q: dict[str, Any], items: list[Any] | None) -> float:
            return 0.0 if items is None else score_answer(items, answers[q["qid"]], coding)[1].f1

        disc = {r["qid"]: bool(r["discriminative"]) for r in rows}
        out["nl2cypher"] = llm_metrics.nl2cypher_metrics(questions, preds, first_f1, disc)
    else:
        base = base_system(system)
        out["baseline"] = llm_metrics.baseline_metrics(
            base, questions, preds, rows, config.get("plan"), config.get("system_config")
        )
    out["calls"] = llm_metrics.call_stats(questions, preds)
    return out


# ---- Table 1 for one run -------------------------------------------------------------------------
def fmt(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.3f}"


def fmt_ci(ci: list[float] | None) -> str:
    return "n/a" if not ci else f"{ci[0]:.3f} to {ci[1]:.3f}"


def _met(flag: bool | None) -> str:
    return "n/a" if flag is None else ("met" if flag else "not met")


_QUANT = re.compile(r"(?:^|[-_:])q(\d+)(?:_|$)", re.IGNORECASE)
_FLOAT = re.compile(r"(?:^|[-_:])(fp16|bf16|fp32)(?:$|[-_])", re.IGNORECASE)


def quantisation(model: str | None) -> str | None:
    """The weight precision a model tag names (``q4_K_M``: 4-bit quantised), or None if it names none."""
    m = _QUANT.search(model or "")
    if m:
        return f"{m.group(1)}-bit quantised"
    f = _FLOAT.search(model or "")
    return f"{f.group(1).lower()} weights" if f else None


def sends_seed(cfg: dict[str, Any]) -> bool:
    """Whether the run's backend sends a seed: Ollama does; the Anthropic Messages API takes none."""
    return (cfg.get("replays") or cfg.get("backend")) in ("ollama", "fake")


def model_note(cfg: dict[str, Any]) -> str:
    """What produced an LLM run's answers, built from its recorded configuration (model tag, backend,
    temperature, and the seed only when the backend sends one), so it is true for any model or backend."""
    backend = cfg.get("backend")
    source = cfg.get("replays") or backend
    model = cfg.get("model")
    settings = []
    if cfg.get("temperature") is not None:
        settings.append(f"temperature {cfg['temperature']:g}")
    if cfg.get("seed") is not None and sends_seed(cfg):
        settings.append(f"seed {cfg['seed']}")
    at = f" at {', '.join(settings)}" if settings else ""
    replay = " (replayed from its completion cache)" if backend == "replay" else ""
    if source == "ollama":
        quant = quantisation(model)
        return (
            f"One run of one local model, `{model}`"
            + (f" ({quant}, as its tag says)" if quant else "")
            + f", through Ollama{at}{replay}; the proposal's targets did not assume a local model."
        )
    if source == "anthropic":
        return f"One run of `{model}` through the Anthropic API{at}{replay}; the API takes no seed."
    return f"Backend `{backend}`: not a real model (tests and checks only)."


def llm_table_lines(m: dict[str, Any]) -> list[str]:
    """Table 1 rows of an LLM run: the NL→Cypher rates (hallucination target ≤ 0.05) or baseline counts."""
    llm = m.get("llm") or {}
    out: list[str] = []
    nc = llm.get("nl2cypher")
    if nc:
        n, h, fa, ar = nc["n"], nc["hallucination"], nc["first_attempt"], nc["after_repair"]
        ea = nc["explain_agreement"]
        queries = h.get("queries", n - nc["no_query_count"])
        out += [
            f"| Cypher hallucination rate, first attempt | {fmt(h['rate'])} ({h['count']} of {n}) | | | {n} "
            f"| ≤ {h['target_max']} | {hallucination_verdict(nc)} |",
            f"| Cypher hallucination rate among the first-attempt queries written "
            f"| {fmt(h.get('rate_among_queries'))} ({h['count']} of {queries}) | | | {queries} | | |",
            f"| No query produced, first attempt (shown next to the hallucination rate) "
            f"| {fmt(nc['no_query_rate'])} ({nc['no_query_count']} of {n}) | | | {n} | | |",
            f"| Strict per-label hallucination rate, first attempt (checker only) | {fmt(nc['strict_rate'])} "
            f"| | | {n} | | |",
            f"| First attempt: write rejected / syntax error / runtime error (incl. timeouts) / empty result "
            f"| {fmt(fa['write_rejected_rate'])} / {fmt(fa['syntax_error_rate'])} / "
            f"{fmt(fa['runtime_error_rate'])} / {fmt(fa['empty_result_rate'])} | | | {n} | | |",
            f"| After one repair round: hallucination rate / no query ({ar['repairs']} repairs) "
            f"| {fmt(ar['hallucination_rate'])} / {fmt(ar['no_query_rate'])} | | | {n} | | |",
            f"| Macro F1 from first-attempt queries only, discriminative / all "
            f"| {fmt(fa['macro_f1_discriminative'])} / {fmt(fa['macro_f1_all'])} | | | {n} | | |",
            f"| Checker coverage (property references checked) | {fmt(nc['checker_coverage'])} | | | "
            f"{nc['property_references']['checked'] + nc['property_references']['skipped']} | | |",
            f"| EXPLAIN agreement (labels, types, global property keys) | {fmt(ea['rate'])} "
            f"({ea['agree']} of {ea['queries']}; checker only {ea['checker_only']}, EXPLAIN only "
            f"{ea['explain_only']}) | | | {ea['queries']} | | |",
        ]
    bl = llm.get("baseline")
    if bl:
        out.append(
            f"| Unreadable replies / replies cut at num_predict | {bl['unreadable_replies']} / "
            f"{bl['replies_cut_at_num_predict']} | | | {bl['n']} | | |"
        )
        if "prompt_overflow" in bl:
            out.append(
                f"| Prompts whose server token count reached num_ctx (the server may have cut them; counted "
                f"as truncated) | {bl['prompt_overflow']} of {bl['n']} | | | {bl['n']} | | |"
            )
        if "prompts_denser_than_calibrated" in bl:
            out.append(
                f"| Prompts denser than the calibrated characters per token (they fit; informational, not "
                f"truncation) | {bl['prompts_denser_than_calibrated']} of {bl['n']} | | | {bl['n']} | | |"
            )
        if "truncated_prompts" in bl:
            u = bl["untruncated"]
            out += [
                f"| Prompts truncated (oldest lines dropped), or whose server token count reached num_ctx "
                f"| {bl['truncated_prompts']} of {bl['n']} | | | "
                f"{bl['n']} | | |",
                f"| Macro F1 on untruncated questions, discriminative / all (failed and unanswered ones "
                f"score 0: {u.get('failed_or_unanswered', 0)}) "
                f"| {fmt(u['macro_f1_discriminative'])} / {fmt(u['macro_f1_all'])} | | | {u['n']} | | |",
            ]
        if "chunks_dropped_for_budget" in bl:
            dropped = bl["chunks_dropped_for_budget"]
            out.append(f"| Retrieved chunks left out for the budget | {dropped} | | | {bl['n']} | | |")
    return out


def hallucination_verdict(nc: dict[str, Any], *, short: bool = False) -> str:
    """The hallucination target's met / not met cell, with why it is n/a or what it was judged on."""
    h, n = nc["hallucination"], nc["n"]
    verdict = _met(h["met"])
    if h["met"] is None:
        why = h.get("not_judged")
        return verdict if not why else f"{verdict} ({why if not short else why.split(':', 1)[0]})"
    if short or not nc["no_query_count"]:
        return verdict  # every question produced a query: both rates are the same
    if h.get("judged_on") == "rate_among_queries":
        return verdict + (
            f" (judged on the {h.get('queries')} of {n} questions that produced a query: "
            f"{fmt(h.get('rate_among_queries'))})"
        )
    return verdict + " (the rate over all questions is already above the target)"


def table1(m: dict[str, Any]) -> str:
    oracle = m["system_kind"] == "oracle"
    h, a = m["headline_macro_f1_discriminative"], m["macro_f1_all"]
    if oracle:
        target = "none (graph construction check)"
    elif m.get("target"):
        target = f"≥ {TARGET_F1}"
    else:
        target = "none (baseline, reported)"
    met = "n/a" if m["met"] is None else ("met" if m["met"] else "not met")
    n = m["n"]
    lines = [
        f"# Table 1: {m['system']} on suite {m['suite']} ({m['split']} split)",
        "",
        data_line(m.get("suite"))
        + (
            " This is an oracle run: a graph construction check, not question answering."
            + oracle_gold_sentence(m)
            if oracle
            else ""
        ),
        "",
        f"Graph sha256: `{m['graph_sha256']}`.",
        "",
    ]
    label = partial_label(m)
    if label:
        lines += [
            f"**{label[0].upper()}{label[1:]}.** The {m['partial_run']['unanswered']} unanswered questions "
            "score 0 and are counted.",
            "",
        ]
    if m.get("posthoc"):
        lines += [posthoc_note(m), ""]
    lines += [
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
    nm = m.get("names")
    if nm:
        by = ", ".join(f"{k} {v}" for k, v in nm["matched_names_by_source"].items()) or "none"
        lines.append(
            f"| Answer names matched to a gold concept / matching none (false positives) "
            f"| {nm['matched_names']} / {nm['unmatched_names']} | | | {n['questions']} | | |"
        )
        lines.append(
            f"| Matched names by where the table has them (a name can be in several) | {by} | | | | | |"
        )
    lines += llm_table_lines(m)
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
    cfg = (m.get("llm") or {}).get("system_config") or {}
    if cfg:
        server = [f"backend {cfg.get('backend')}"]
        if cfg.get("replays"):
            server.append(f"replaying {cfg['replays']}")
        server.append(f"digest `{cfg.get('digest')}`")
        if cfg.get("ollama_version"):
            server.append(f"Ollama {cfg['ollama_version']}")
        lines += [
            "",
            f"Model: `{cfg.get('model')}` ({', '.join(server)}), num_ctx {cfg.get('num_ctx')}, "
            f"num_predict {cfg.get('num_predict')}; PROMPTS.lock sha256 `{cfg.get('prompts_lock_sha256')}`. "
            + (
                f"PROMPTS_posthoc.lock sha256 `{cfg['posthoc_prompts_lock_sha256']}`. "
                if cfg.get("posthoc_prompts_lock_sha256")
                else ""
            )
            + model_note(cfg),
        ]
    norm = m["normalization"]
    if m.get("names"):
        lines += [
            "",
            f"Answer names that match no gold concept (each distinct one, after normalisation, counted as a "
            f"false positive): {norm['dropped_items']}. Name table: `{m['names']['table']}` (sha256 "
            f"`{m['names']['table_sha256']}`), checked against `{m['names']['table_lock']}` when scored; "
            + (
                "the run recorded the same sha256 when it started."
                if m["names"].get("table_sha256_recorded_by_run")
                else "this run did not record the table's sha256 when it started, and the lock was written "
                "after it (data/eval/posthoc/README.md)."
            ),
            "",
        ]
        return "\n".join(lines)
    lines += [
        "",
        f"Answer items that could not be read (each distinct one counted as a false positive): "
        f"{norm['dropped_items']}. Secondary codings counted as the gold item or primary coding they "
        f"belong to: {norm['mapped_secondary']}.",
        "",
    ]
    return "\n".join(lines)
