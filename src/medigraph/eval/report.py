"""``medigraph eval report``: one table over several results folders, and the README results block (D29).

``report --readme README.md`` replaces everything between ``<!-- results:start -->`` and
``<!-- results:end -->`` with :func:`block`; a test checks that the README holds exactly that text, so
the README numbers cannot drift from the committed results. When the runs cover both suites, the block
also compares each system on the structured questions (v1) and the note questions (v2), pools the two,
and states the plan's combined discriminative floor (at least 62 over v1 and v2) as met or not met.
Synthetic data only.
"""

from __future__ import annotations

import json
from itertools import combinations
from pathlib import Path
from typing import Any

from . import stats
from .runner import (
    below_one,
    fmt,
    fmt_ci,
    gold_from,
    hallucination_verdict,
    model_note,
    note_suite,
    partial_label,
)

START, END = "<!-- results:start -->", "<!-- results:end -->"
COMBINED_DISCRIMINATIVE_FLOOR = 62  # docs/IMPLEMENTATION.md 4.4: >= 50 in v1, >= 62 with v2 (a floor)
SUITE_NAMES = {"v1": "structured", "v2": "notes"}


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
            pairs.append((ma["system"], mb["system"], f"{ma['suite']} ({ma['split']})", d))
    pairs.sort(key=lambda x: (x[2], x[0], x[1]))
    if pairs:
        lines += [
            "",
            f"Paired differences in macro F1 on discriminative questions (cluster bootstrap by patient, "
            f"{stats.RESAMPLES:,} resamples, seed {stats.SEED}):",
            "",
            "| a minus b | suite (split) | mean difference | 95% CI | questions (patients) |",
            "|---|---|---|---|---|",
        ]
        lines += [
            f"| {a} minus {b} | {suite} | {d['mean_difference']:.3f} | {fmt_ci(d['ci95_cluster'])} "
            f"| {d['n']} ({d['clusters']}) |"
            for a, b, suite, d in pairs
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


def suites_table(runs: list[Path]) -> list[str]:
    """Structured (v1) against notes (v2) per system, both pooled, and the combined floor (test split)."""
    ms = [_load(r) for r in runs]
    test = [m for m in ms if m["split"] == "test"]
    suites = sorted({m["suite"] for m in test})
    if len(suites) < 2:
        return []
    by = {(m["system"], m["suite"]): m for m in test}
    disc_n = {m["suite"]: m["n"]["discriminative"] for m in test}
    names = [f"{s}, {SUITE_NAMES.get(s, s)}" for s in suites]
    out = [
        "",
        "Structured (v1) against notes (v2), test split: macro F1 on discriminative questions, with n. "
        '"Both" pools the discriminative questions of both suites for systems that ran both (95% CI, '
        "cluster bootstrap by patient). On v2 the oracles can only return what the note extractor found.",
        "",
        "| system | " + " | ".join(names) + " | both (95% CI) |",
        "|---|" + "---|" * len(names) + "---|",
    ]
    for system in sorted({m["system"] for m in test}):
        cells, rows = [], []
        for suite in suites:
            m = by.get((system, suite))
            h = m["headline_macro_f1_discriminative"] if m else None
            cells.append(f"{fmt(h['value'])} ({h['n']})" if h else "not run")
            rows.append([r for r in m["per_question"] if r["discriminative"]] if m else None)
        if all(r is not None for r in rows):
            pooled = stats.summary([r for rs in rows if rs for r in rs])
            both = f"{fmt(pooled['value'])} ({fmt_ci(pooled['ci95_cluster'])}), n {pooled['n']}"
        else:
            both = "not run on both"
        out.append(f"| {system} | " + " | ".join(cells) + f" | {both} |")
    total = sum(disc_n.values())
    met = "met" if total >= COMBINED_DISCRIMINATIVE_FLOOR else "not met"
    parts = " + ".join(f"{disc_n[s]} ({s})" for s in suites)
    out += [
        "",
        f"Discriminative test questions over the suites: {parts} = {total}; the plan's floor for v1 and v2 "
        f"together is at least {COMBINED_DISCRIMINATIVE_FLOOR}: {met}.",
    ]
    return out


def oracle_header(ms: list[dict[str, Any]]) -> str:
    """What the oracle rows show, suite by suite, true for the scores in the block.

    "The same answers as gold" is said only for a suite where every oracle run is exact on every
    question. On a note suite gold comes from the injector's seeds plus the raw FHIR, and the oracles can
    only return what the note extractor found, so the sentence says that and lists the questions below
    F1 1.0.
    """
    by_suite: dict[str, list[dict[str, Any]]] = {}
    for m in ms:
        if m["system_kind"] == "oracle":
            by_suite.setdefault(m["suite"], []).append(m)
    parts = ["Oracle rows are a graph construction check, not question answering."]
    for suite, group in sorted(by_suite.items()):
        exact = all(m["exact_match_rate"] == 1.0 for m in group)
        misses = ", ".join(sorted({q for m in group for q in below_one(m)}))
        if note_suite(suite):
            parts.append(
                f"On suite {suite} gold comes from {gold_from(suite)} (separate code by the same author, "
                "which never runs the note extractor), and the oracles can only return what the extractor "
                "found, which misses facts written in held-out forms by design (D17)"
                + (
                    "; here they give the same answers as gold on every question."
                    if exact
                    else f": they do not give gold's answer on every question (below F1 1.0: {misses}; "
                    "docs/eval-disagreements.md explains each miss)."
                )
            )
        elif exact:
            parts.append(
                f"On suite {suite} they show that the graph, queried in Python or with Cypher, gives the "
                "same answers as gold computed from the raw FHIR by separate code (same author, same spec, "
                "same session)."
            )
        else:
            parts.append(
                f"On suite {suite} the graph does not give gold's answer (gold computed from the raw FHIR by "
                f"separate code by the same author) on every question (below F1 1.0: {misses})."
            )
    return " ".join(parts)


def block(runs: list[Path]) -> str:
    """The README results block, markers included."""
    ms = [_load(r) for r in runs]
    notes = sorted({m["suite"] for m in ms if note_suite(m["suite"])})
    lines = [
        START,
        "<!-- generated by `medigraph eval report --readme README.md`; do not edit by hand -->",
        "",
        (
            "All data is synthetic (Synthea, plus notes medigraph wrote itself for suite "
            f"{', '.join(notes)}); nothing here is clinically validated."
            if notes
            else "All data is synthetic (Synthea); nothing here is clinically validated."
        ),
    ]
    if any(m["system_kind"] == "oracle" for m in ms):
        lines.append(oracle_header(ms))
    lines += ["", table(runs) if runs else "No question-suite results yet."]
    lines += suites_table(runs)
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
