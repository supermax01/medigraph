"""``medigraph eval report``: one table over several results folders, and the README results block (D29).

``report --readme README.md`` replaces everything between ``<!-- results:start -->`` and
``<!-- results:end -->`` with :func:`block`; a test checks that the README holds exactly that text, so
the README numbers cannot drift from the committed results. Synthetic data only.
"""

from __future__ import annotations

import json
from itertools import combinations
from pathlib import Path
from typing import Any

from . import stats
from .runner import fmt, fmt_ci, hallucination_verdict, model_note, partial_label

START, END = "<!-- results:start -->", "<!-- results:end -->"


def find_runs(results: Path = Path("results")) -> list[Path]:
    """Results folders with a question-suite ``metrics.json`` (not ``results/structural``), by name."""
    out = []
    for p in sorted(results.glob("*/metrics.json")):
        try:
            if json.loads(p.read_text(encoding="utf-8")).get("kind") == "question-suite":
                out.append(p.parent)
        except json.JSONDecodeError:
            continue
    return out


def _load(run: Path) -> dict[str, Any]:
    return json.loads((run / "metrics.json").read_text(encoding="utf-8"))


def _name(run: Path, m: dict[str, Any]) -> str:
    """The run's name in a table, with a partial-run label when some question was never answered."""
    label = partial_label(m)
    return f"{m['system']} (`{run.as_posix()}`" + (f"; **{label}**" if label else "") + ")"


def table(runs: list[Path]) -> str:
    ms = [(r, _load(r)) for r in runs]
    lines = [
        "| system | suite (split) | questions | discriminative | macro F1, discriminative (95% CI, cluster "
        "bootstrap by patient) | macro F1, all | micro F1 | exact match | empty / errors / unanswered "
        "| unreadable items (scored as false positives) |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    references: dict[tuple[str, str], dict[str, Any]] = {}
    for run, m in ms:
        h, a, n = m["headline_macro_f1_discriminative"], m["macro_f1_all"], m["n"]
        head = f"{fmt(h['value'])} ({fmt_ci(h['ci95_cluster'])})" if h else "n/a"
        lines.append(
            f"| {_name(run, m)} | {m['suite']} ({m['split']}) | {n['questions']} | {n['discriminative']} "
            f"| {head} "
            f"| {fmt(a['value'])} | {fmt(m['micro_f1_all'])} | {fmt(m['exact_match_rate'])} "
            f"| {n['empty']} / {n['errors']} / {n['unanswered']} | {m['normalization']['dropped_items']} |"
        )
        if m.get("shortcut_reference"):
            references.setdefault(
                (m["suite"], m["split"]), {**m["shortcut_reference"], "n_disc": n["discriminative"]}
            )
    for (suite, split), sc in sorted(references.items()):
        lines.append(
            f"| reference, not a system: each question's best shortcut | {suite} ({split}) | {sc['n']} "
            f"| {sc['n_disc']} | {fmt(sc['macro_f1_discriminative'])} | {fmt(sc['macro_f1_all'])} | | | | |"
        )
    pairs = []
    for (_, ma), (_, mb) in combinations(ms, 2):
        if (ma["suite"], ma["split"]) != (mb["suite"], mb["split"]):
            continue
        fa = {r["qid"]: r for r in ma["per_question"]}
        fb = {r["qid"]: r for r in mb["per_question"]}
        common = sorted(set(fa) & set(fb))
        disc = [q for q in common if fa[q]["discriminative"]]
        d = stats.paired_cluster_bootstrap([(fa[q]["patient"], fa[q]["f1"], fb[q]["f1"]) for q in disc])
        if d is not None:
            pairs.append((ma["system"], mb["system"], d))
    if pairs:
        lines += [
            "",
            f"Paired differences in macro F1 on discriminative questions (cluster bootstrap by patient, "
            f"{stats.RESAMPLES:,} resamples, seed {stats.SEED}):",
            "",
            "| a minus b | mean difference | 95% CI | questions (patients) |",
            "|---|---|---|---|",
        ]
        lines += [
            f"| {a} minus {b} | {d['mean_difference']:.3f} | {fmt_ci(d['ci95_cluster'])} "
            f"| {d['n']} ({d['clusters']}) |"
            for a, b, d in pairs
        ]
    return "\n".join(lines)


def llm_tables(runs: list[Path]) -> list[str]:
    """NL→Cypher targets and checks, and baseline truncation, for the LLM runs among ``runs`` (if any)."""
    ms = [(r, _load(r)) for r in runs]
    nl = [(r, m) for r, m in ms if (m.get("llm") or {}).get("nl2cypher")]
    bl = [(r, m) for r, m in ms if (m.get("llm") or {}).get("baseline")]
    out: list[str] = []
    if nl:
        out += [
            "",
            "NL→Cypher (targets from the proposal: macro F1 ≥ 0.75 on discriminative questions, Cypher "
            "hallucination rate ≤ 0.05; rates over all questions of the split, first attempt unless "
            "marked). Questions without a query cannot hallucinate, so the hallucination target is judged "
            "on the rate among the queries written, and not at all on a partial run unless it is already "
            "missed:",
            "",
            "| run | macro F1, discriminative | F1 target | hallucination rate | among queries written "
            "| hallucination target | no query produced | after one repair: hallucination / no query "
            "| syntax / runtime error / empty result | EXPLAIN agreement |",
            "|---|---|---|---|---|---|---|---|---|---|",
        ]
        for run, m in nl:
            nc, h = m["llm"]["nl2cypher"], m["headline_macro_f1_discriminative"]
            fa, ar, hz = nc["first_attempt"], nc["after_repair"], nc["hallucination"]
            met = "n/a" if m.get("met") is None else ("met" if m["met"] else "not met")
            hmet = hallucination_verdict(nc, short=True)
            out.append(
                f"| {_name(run, m)} | {fmt(h['value']) if h else 'n/a'} | {met} | {fmt(hz['rate'])} "
                f"| {fmt(hz.get('rate_among_queries'))} | {hmet} "
                f"| {fmt(nc['no_query_rate'])} "
                f"| {fmt(ar['hallucination_rate'])} / {fmt(ar['no_query_rate'])} "
                f"| {fmt(fa['syntax_error_rate'])} / {fmt(fa['runtime_error_rate'])} / "
                f"{fmt(fa['empty_result_rate'])} | {fmt(nc['explain_agreement']['rate'])} |"
            )
    if bl:
        out += [
            "",
            "Baselines (reported, no target):",
            "",
            "| run | unreadable replies | long context: prompts truncated, macro F1 on the untruncated "
            "questions (all) |",
            "|---|---|---|",
        ]
        for run, m in bl:
            b = m["llm"]["baseline"]
            trunc = (
                f"{b['truncated_prompts']} of {b['n']}, {fmt(b['untruncated']['macro_f1_all'])}"
                if "truncated_prompts" in b
                else "n/a"
            )
            out.append(f"| {_name(run, m)} | {b['unreadable_replies']} | {trunc} |")
    if nl or bl:
        cfgs: dict[tuple[str, str], dict[str, Any]] = {}
        for _, m in nl + bl:
            c = (m.get("llm") or {}).get("system_config") or {}
            cfgs[(str(c.get("model")), str(c.get("digest")))] = c
        out.append("")
        out += [
            f"LLM rows with `{model}` (digest `{digest[:12]}`): {model_note(c)}"
            for (model, digest), c in sorted(cfgs.items())
        ]
    return out


def block(runs: list[Path]) -> str:
    """The README results block, markers included."""
    kinds = {_load(r)["system_kind"] for r in runs}
    lines = [
        START,
        "<!-- generated by `medigraph eval report --readme README.md`; do not edit by hand -->",
        "",
        "All data is synthetic (Synthea); nothing here is clinically validated.",
    ]
    if "oracle" in kinds:
        lines.append(
            "Oracle rows are a graph construction check, not question answering: they show that the graph, "
            "queried in Python or with Cypher, gives the same answers as gold computed from the raw FHIR by "
            "separate code (same author, same spec, same session)."
        )
    lines += ["", table(runs) if runs else "No question-suite results yet."]
    lines += llm_tables(runs)
    refs = [_load(r).get("shortcut_reference") for r in runs]
    if any(refs):
        lines += [
            "",
            "The reference row answers each question with the shortcut answer (D26) closest to gold; no "
            "system ran. Discriminative only means no shortcut gives exactly the gold answer, so a score "
            "near that row cannot tell multi-hop reasoning from the shortcut (per template: "
            "docs/questions.md).",
        ]
    lines += ["", END]
    return "\n".join(lines)


def rewrite_readme(readme: Path, runs: list[Path]) -> bool:
    """Replace the marked block in ``readme``; returns whether the file changed."""
    text = readme.read_text(encoding="utf-8")
    if text.count(START) != 1 or text.count(END) != 1 or text.index(START) > text.index(END):
        raise ValueError(f"{readme} needs exactly one {START} ... {END} block")
    head, rest = text.split(START, 1)
    _, tail = rest.split(END, 1)
    new = head + block(runs) + tail
    if new != text:
        readme.write_text(new, encoding="utf-8")
    return new != text


def readme_block(readme: Path) -> str:
    text = readme.read_text(encoding="utf-8")
    return START + text.split(START, 1)[1].split(END, 1)[0] + END
