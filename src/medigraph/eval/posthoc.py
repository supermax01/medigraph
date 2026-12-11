"""Post-hoc measures, added on 2026-12-11 **after** the frozen test-split runs (docs/runs.md, "Post-hoc
measures"). They sit next to the frozen numbers and never replace them.

1. **Cypher join shape** (no model calls). The frozen hallucination rate only asks whether each label,
   relationship type and property exists; NL→Cypher's queries mostly used real names joined in the
   wrong direction or between the wrong labels, so a 0.000 hallucination rate sat next to F1 0.170.
   :func:`join_shape_metrics` re-reads the committed first-attempt and final queries of an NL→Cypher run
   with :func:`medigraph.cypher_check.join_shape` against the schema triples of the run's own graph and
   reports the share of questions whose query has at least one ``wrong_direction`` or
   ``wrong_endpoints`` pattern (over all questions, like the hallucination rate, and among the queries
   written), split by kind, with the checker's coverage (patterns checked / all patterns), before and
   after the repair round. :func:`nl2cypher_posthoc` writes it to ``results/<run>/posthoc.json``, a new
   file; the run's frozen files are not touched.

2. **Note questions scored by concept name** (suite v2). Suite v2 is scored as codes, and the injected
   notes the baselines read hold no codes, so RAG and long context could only score by recalling exact
   SNOMED CT / RxNorm codes. The post-hoc systems ``rag-names`` and ``longctx-names`` answer with names;
   :func:`score_names` maps each name to a suite-v2 gold concept through the gold-side table of
   :mod:`medigraph.gold.names` (``data/eval/posthoc/names_v2.json``) and scores set-F1 exactly like the
   code score; a name that matches no gold concept is a false positive. The table is locked in
   ``NAMES_v2.lock`` (:func:`verify_names_lock`); a names run records its sha256 when it starts, and
   scoring refuses a names run when the table differs from the lock or from that record. NL→Cypher
   answers with codes; :func:`name_basis_for_codes` puts its v2 answers on the same concept basis by
   the identity mapping from a gold concept's code to the concept, which makes it equal to its code
   score by construction (checked per question), so the three systems can be shown side by side.

All data is synthetic.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..cypher_check import Schema, join_shape
from . import stats

ADDED = "2026-12-11"
POSTHOC_FILE = "posthoc.json"
NAMES_TABLE = Path("data/eval/posthoc/names_v2.json")
LABEL = "post-hoc: added 2026-12-11, after the frozen test-split runs; not one of the frozen measures"
JOIN_SHAPE_REASON = (
    "the frozen hallucination rate checks only that labels, relationship types and properties exist; "
    "NL->Cypher's queries used real names in the wrong direction or between the wrong labels and "
    "returned nothing, so hallucination 0.000 sat next to F1 0.170"
)
NAMES_REASON = (
    "suite v2 answers are scored as codes, but the injected notes the baselines read carry no codes, "
    "so RAG and long context could score only by recalling exact SNOMED CT / RxNorm codes"
)
WRONG = ("wrong_direction", "wrong_endpoints")


def _rate(k: int, n: int) -> float | None:
    return round(k / n, 6) if n else None


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def posthoc_label(measure: str, reason: str) -> dict[str, str]:
    return {"label": LABEL, "added": ADDED, "measure": measure, "reason": reason}


# ---- 1. join shape -------------------------------------------------------------------------------
def _attempts(row: Mapping[str, Any] | None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if row is None or row.get("error"):
        return None, None
    info = row.get("info") or {}
    return info.get("first"), info.get("repair")


def _block(results: list[Any], status: list[str | None] | None, n: int) -> dict[str, Any]:
    """Counts and rates over one attempt (first, or final) of every question; None = no query."""
    queries = [r for r in results if r is not None]
    verdicts = Counter(r.verdict if r is not None else "no_query" for r in results)
    wrong = sum(r.wrong for r in queries)
    direction = sum(bool(r.count("wrong_direction")) for r in queries)
    endpoints = sum(bool(r.count("wrong_endpoints")) for r in queries)
    total = sum(len(r.patterns) for r in queries)
    checked = sum(r.checked for r in queries)
    reasons = Counter(p["reason"] for r in queries for p in r.patterns if p["verdict"] == "unchecked")
    out: dict[str, Any] = {
        "queries": len(queries),
        "error_count": wrong,
        "error_rate": _rate(wrong, n),
        "error_rate_among_queries": _rate(wrong, len(queries)),
        "with_wrong_direction": {"count": direction, "rate": _rate(direction, n)},
        "with_wrong_endpoints": {"count": endpoints, "rate": _rate(endpoints, n)},
        "verdicts": {v: verdicts.get(v, 0) for v in ("shape_ok", *WRONG, "unchecked", "no_query")},
        "patterns": {
            "total": total,
            "checked": checked,
            "unchecked": total - checked,
            "coverage": _rate(checked, total),
            "unchecked_reasons": dict(sorted(reasons.items())),
        },
    }
    if status is not None:
        by: dict[str, dict[str, int]] = {}
        for r, s in zip(results, status, strict=True):
            if r is None:
                continue
            cell = by.setdefault(
                s or "not run (EXPLAIN failed or write rejected)", {"join_shape_error": 0, "no_error": 0}
            )
            cell["join_shape_error" if r.wrong else "no_error"] += 1
        out["by_run_status"] = dict(sorted(by.items()))
    return out


def join_shape_metrics(
    questions: list[dict[str, Any]], preds: Mapping[str, dict[str, Any]], schema: Schema
) -> dict[str, Any]:
    """Join-shape rates of an NL→Cypher run's committed queries (first attempt and after repair)."""
    first_res: list[Any] = []
    final_res: list[Any] = []
    status: list[str | None] = []
    per_question = []
    for q in questions:
        first, repair = _attempts(preds.get(q["qid"]))
        last = repair if repair is not None else first
        f = join_shape(first["cypher"], schema) if first and first.get("cypher") is not None else None
        if last is first:
            fin = f
        else:
            fin = join_shape(last["cypher"], schema) if last and last.get("cypher") is not None else None
        first_res.append(f)
        final_res.append(fin)
        run_status = ((first or {}).get("run") or {}).get("status")
        status.append(run_status)
        per_question.append(
            {
                "qid": q["qid"],
                "first": f.verdict if f is not None else "no_query",
                "first_run_status": run_status,
                "first_wrong_patterns": sorted(
                    {
                        f"{p['pattern']} {p['verdict']}"
                        for p in (f.patterns if f else [])
                        if p["verdict"] in WRONG
                    }
                ),
                "first_coverage": round(f.coverage, 6) if f is not None and f.coverage is not None else None,
                "repaired": repair is not None,
                "final": fin.verdict if fin is not None else "no_query",
            }
        )
    n = len(questions)
    return {
        "about": (
            "Per question, whether the query has at least one relationship pattern whose endpoint labels "
            "are known and whose (source label, type, target label) is not a schema triple in the arrow's "
            "direction (wrong_direction: only the reverse exists; wrong_endpoints: no triple of that type "
            "joins those labels either way). Rates are over all questions of the split (questions without "
            "a query count as no error, like the hallucination rate) and among the queries written. "
            "Patterns with an endpoint that has no label in its scope (each UNION branch is its own scope; "
            "a WITH keeps only the variables it lists), no type, a name not in the schema, a path of more "
            "than one hop, or a node pattern next to them that the check cannot read are unchecked, and an "
            "error in them is not counted; coverage = checked / all patterns. See "
            "medigraph.cypher_check.join_shape."
        ),
        "n": n,
        "first_attempt": _block(first_res, status, n),
        "after_repair": _block(final_res, None, n),
        "per_question": per_question,
    }


def schema_summary(schema: Mapping[str, Any]) -> dict[str, Any]:
    patterns = sorted(tuple(p) for p in schema.get("patterns") or ())
    blob = json.dumps([list(p) for p in patterns], separators=(",", ":")).encode("utf-8")
    return {"triples": len(patterns), "triples_sha256": hashlib.sha256(blob).hexdigest()}


def nl2cypher_posthoc(
    run_dir: Path,
    schema: Mapping[str, Any],
    *,
    eval_dir: Path = Path("data/eval"),
    names_table: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The post-hoc measures of a committed NL→Cypher run, from its predictions alone (plus, on suite
    v2, its answers on the gold-concept basis). ``schema`` is ``schema_from_graph`` of the run's graph."""
    from . import runner

    config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    if config.get("system") != "nl2cypher":
        raise ValueError(f"{run_dir} is a {config.get('system')} run; join shape needs an nl2cypher run")
    suite, split = config["suite"], config["split"]
    runner.verify_lock(eval_dir, suite)
    questions = runner.load_questions(eval_dir, suite, split)
    pred_path = run_dir / "predictions.jsonl"
    preds = {r["qid"]: r for r in runner.read_jsonl(pred_path)}
    out: dict[str, Any] = {
        "about": (
            "Post-hoc measures of this run, computed from its committed predictions after the frozen "
            "test-split runs; the run's frozen files (predictions, metrics.json, TABLE1.md) are unchanged. "
            "`medigraph eval posthoc join-shape` recomputes this file. Synthetic data only."
        ),
        "added": ADDED,
        "data_label": "synthetic",
        "label": LABEL,
        "run_id": config.get("run_id"),
        "system": config["system"],
        "suite": suite,
        "split": split,
        "graph_sha256": config.get("graph_sha256"),
        "predictions_sha256": sha256_file(pred_path),
        "schema": schema_summary(schema),
        "join_shape": {
            **posthoc_label("Cypher join shape", JOIN_SHAPE_REASON),
            **join_shape_metrics(questions, preds, Schema.from_dict(schema)),
        },
    }
    if suite == "v2" and names_table is not None:
        answers = runner.load_answers(eval_dir, suite, split)
        coding = runner.load_coding_map(eval_dir, suite)
        out["name_basis"] = {
            **posthoc_label("suite v2 on the gold-concept basis", NAMES_REASON),
            **name_basis_for_codes(questions, answers, preds, coding, names_table),
        }
    return out


def write_posthoc(run_dir: Path, data: Mapping[str, Any]) -> Path:
    path = run_dir / POSTHOC_FILE
    path.write_text(json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


# ---- 2. names ------------------------------------------------------------------------------------
NAMES_LOCK = "NAMES_v2.lock"  # next to the table: its sha256 (data/eval/posthoc/README.md says when written)


class NamesTableError(ValueError):
    """The name table differs from ``NAMES_v2.lock`` (or there is no lock)."""


def load_names_table(path: Path = NAMES_TABLE) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def names_lock_text(table_path: Path) -> str:
    lock = {
        "about": (
            "sha256 of the post-hoc suite-v2 name table. A names run (rag-names, longctx-names) records the "
            "table's sha256 when it starts (config.json, posthoc.names_table_sha256); scoring refuses a "
            "names run when the table differs from this lock or from the hash the run recorded. When this "
            "lock was written, and what it can and cannot show for the runs made before it, is in "
            "data/eval/posthoc/README.md. Synthetic data only."
        ),
        "data_label": "synthetic",
        "files": {table_path.name: sha256_file(table_path)},
    }
    return json.dumps(lock, indent=1, sort_keys=True) + "\n"


def write_names_lock(table_path: Path) -> Path:
    """Write ``NAMES_v2.lock`` for the table at ``table_path`` (next to it)."""
    path = table_path.parent / NAMES_LOCK
    path.write_text(names_lock_text(table_path), encoding="utf-8")
    return path


def verify_names_lock(table_path: Path) -> str:
    """The table's sha256, after checking it against ``NAMES_v2.lock`` next to it."""
    lock_path = table_path.parent / NAMES_LOCK
    if not lock_path.is_file():
        raise NamesTableError(
            f"no {lock_path}; lock the name table with `medigraph eval posthoc names-table --lock` first"
        )
    want = json.loads(lock_path.read_text(encoding="utf-8")).get("files", {}).get(table_path.name)
    got = sha256_file(table_path)
    if want != got:
        raise NamesTableError(
            f"{table_path} has sha256 {got[:12]}, but {lock_path} locks {str(want)[:12]} (refusing): a "
            "changed name table changes the post-hoc scoring basis"
        )
    return got


def _normal(name: str) -> str:
    from ..gold.names import normal

    return normal(name)


def name_sources(table: Mapping[str, Any]) -> dict[str, list[str]]:
    """Normalised name -> where the table has it (vocab_display, display, synonym, held_out, cohort)."""
    out: dict[str, set[str]] = {}
    for c in table["concepts"].values():
        out.setdefault(_normal(c["vocab_display"]), set()).add("vocab_display")
        for bucket, forms in c["surfaces"].items():
            for s in forms:
                out.setdefault(_normal(s), set()).add(bucket)
        for d in c["cohort_displays"]:
            out.setdefault(_normal(d), set()).add("cohort_display")
    return {k: sorted(v) for k, v in sorted(out.items())}


@dataclass
class NameMatch:
    concepts: set[str] = field(default_factory=set)
    matched: list[str] = field(default_factory=list)  # distinct normalised names that matched
    unmatched: list[str] = field(default_factory=list)  # distinct normalised names (or texts) that did not


def match_names(items: Iterable[Any] | None, table: Mapping[str, Any]) -> NameMatch:
    """Map each answer item to a gold concept by name; anything else is unmatched (a false positive)."""
    index = table["index"]
    out = NameMatch()
    for x in items or []:
        text = x if isinstance(x, str) else json.dumps(x, sort_keys=True, default=str)
        key = _normal(text)
        concept = index.get(key) if key else None
        if concept is None:
            u = key or text.strip()[:200]
            if u not in out.unmatched:
                out.unmatched.append(u)
            continue
        out.concepts.add(concept)
        if key not in out.matched:
            out.matched.append(key)
    return out


def score_names(
    items: Iterable[Any] | None, gold_row: Mapping[str, Any], table: Mapping[str, Any]
) -> tuple[NameMatch, stats.Score]:
    """Set-F1 of the gold concepts the names map to; each distinct unmatched name is a false positive."""
    m = match_names(items, table)
    s = stats.set_score(m.concepts, gold_row["gold"])
    return m, stats.Score(s.tp, s.fp + len(m.unmatched), s.fn)


def names_score_rows(
    questions: list[dict[str, Any]],
    answers: Mapping[str, dict[str, Any]],
    predictions: Mapping[str, dict[str, Any]],
    table: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Per-question rows in the shape of ``runner.score_rows``, scored by name."""
    from .runner import best_shortcut_f1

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
        m, s = score_names(items, gold, table)
        shortcut = best_shortcut_f1(gold)
        rows.append(
            {
                "qid": q["qid"],
                "template": q["template"],
                "patient": q["patient"],
                "discriminative": gold.get("discriminative"),
                "status": "empty" if status == "answered" and not m.matched and not m.unmatched else status,
                "f1": round(s.f1, 6),
                "precision": round(s.precision, 6),
                "recall": round(s.recall, 6),
                "exact": s.exact,
                "tp": s.tp,
                "fp": s.fp,
                "fn": s.fn,
                "dropped_items": len(m.unmatched),
                "mapped_secondary": 0,
                "matched_names": sorted(m.matched),
                "unmatched_names": sorted(m.unmatched),
                "best_shortcut_f1": round(shortcut, 6) if shortcut is not None else None,
            }
        )
    return rows


def names_section(
    rows: list[dict[str, Any]],
    table: Mapping[str, Any],
    table_sha256: str,
    recorded_sha256: str | None = None,
) -> dict[str, Any]:
    """The ``names`` part of a names run's metrics. ``recorded_sha256`` is the table hash the run recorded
    when it started (None for the runs made before runs recorded it)."""
    sources = name_sources(table)
    by_source: Counter[str] = Counter()
    for r in rows:
        for name in r["matched_names"]:
            for src in sources.get(name, []):
                by_source[src] += 1
    return {
        "about": (
            "Answers are concept names. A name counts as a suite-v2 gold concept when, case-folded and with "
            "each run of non-letters/digits made one space, it equals the concept's display, one of its "
            "surface forms in src/medigraph/synth/note_vocab.tsv (all buckets, held_out included, since "
            "the note text uses them) or a display its code has in the raw cohort FHIR "
            "(data/eval/posthoc/names_v2.json, built by medigraph.gold.names). A name that matches no gold "
            "concept is a false positive; then set-F1 per question, exactly like the code score."
        ),
        "table": NAMES_TABLE.as_posix(),
        "table_sha256": table_sha256,
        "table_lock": (NAMES_TABLE.parent / NAMES_LOCK).as_posix(),
        "table_sha256_recorded_by_run": recorded_sha256,
        "matched_names": sum(len(r["matched_names"]) for r in rows),
        "unmatched_names": sum(len(r["unmatched_names"]) for r in rows),
        "matched_names_by_source": dict(sorted(by_source.items())),
    }


def name_basis_for_codes(
    questions: list[dict[str, Any]],
    answers: Mapping[str, dict[str, Any]],
    preds: Mapping[str, dict[str, Any]],
    coding: Mapping[str, Any],
    table: Mapping[str, Any],
) -> dict[str, Any]:
    """A code-answering run on the gold-concept basis: each code that is a gold concept's code is that
    concept (the identity mapping; the code score's normalisation is applied first), anything else is a
    false positive. This equals the code score by construction; every question is checked to agree."""
    from .runner import score_answer

    concept_of = {key: key for key in table["concepts"]}  # a gold concept's id is its system_uri|code
    rows = []
    for q in questions:
        gold = answers[q["qid"]]
        pred = preds.get(q["qid"])
        items = None if pred is None or pred.get("error") else pred.get("answer")
        norm, code_score = score_answer(items, gold, dict(coding))
        mapped = {concept_of[c] for c in norm.items if c in concept_of}
        other = {c for c in norm.items if c not in concept_of}
        s = stats.set_score(mapped, gold["gold"])
        score = stats.Score(s.tp, s.fp + len(other) + len(set(norm.dropped)), s.fn)
        if score != code_score:
            raise AssertionError(f"{q['qid']}: the concept basis differs from the code score")
        rows.append({"qid": q["qid"], "patient": q["patient"], "discriminative": gold.get("discriminative"),
                     "f1": round(score.f1, 6), "tp": score.tp, "fp": score.fp, "fn": score.fn})  # fmt: skip
    disc = [r for r in rows if r["discriminative"]]
    return {
        "about": (
            "This run answered with codes. On the gold-concept basis a code counts as the gold concept with "
            "that code (an identity mapping, after the code score's own normalisation), so this equals the "
            "code score by construction, and is checked to on every question. It is shown so the suite-v2 "
            "systems can be compared on one basis with the post-hoc name-scored baselines."
        ),
        "equal_to_code_score": True,
        "headline_macro_f1_discriminative": stats.summary(disc) if disc else None,
        "macro_f1_all": stats.summary(rows),
        "per_question": rows,
    }
