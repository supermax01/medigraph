"""``medigraph eval report``: one table over several results folders, and the README results block (D29).

``report --readme README.md`` replaces everything between ``<!-- results:start -->`` and
``<!-- results:end -->`` with :func:`block`; a test checks that the README holds exactly that text, so
the README numbers cannot drift from the committed results. When the runs cover both suites, the block
also compares each system on the structured questions (v1) and the note questions (v2), pools the two,
and states the plan's combined discriminative floor (at least 62 over v1 and v2) as met or not met.

Post-hoc measures (added 2026-12-11, after the frozen test-split runs) never enter those tables: runs
labelled ``posthoc`` (the name-scored ``rag-names`` and ``longctx-names``) and the ``posthoc.json`` of the
NL→Cypher runs (join shape; suite v2 on the gold-concept basis) are shown in a separate "Post-hoc (added
after the runs)" block after them. Synthetic data only.
"""

from __future__ import annotations

import json
from itertools import combinations
from pathlib import Path
from typing import Any

from . import stats
from .posthoc import ADDED as POSTHOC_ADDED
from .posthoc import POSTHOC_FILE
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
        rule = (
            "A long-context prompt counts as truncated when its build dropped the record's oldest lines for "
            "the budget or the server's prompt token count reached num_ctx. A prompt that only tokenised "
            "more densely than the calibrated characters-per-token ratio is not: it fit."
        )
        if any(run.name == "longctx-v1" for run, _ in bl):
            rule += (
                " The code frozen before the runs also counted those (14 of 58 longctx-v1 prompts and 3 of "
                "58 rag-v1 prompts, none of which reached num_ctx), which gave 42 of 58 truncated and 0.302 "
                "on 16 untruncated questions for longctx-v1; scoring was corrected on 2026-12-11 after an "
                "audit, from the committed predictions with no model call (docs/runs.md, Deviations). "
                "Headline F1 is unchanged."
            )
        out += ["", rule]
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
    """The README results block, markers included. Post-hoc runs go to their own block at the end."""
    loaded = [(r, _load(r)) for r in runs]
    posthoc_runs = [r for r, m in loaded if m.get("posthoc")]
    runs = [r for r, m in loaded if not m.get("posthoc")]
    ms = [m for _, m in loaded if not m.get("posthoc")]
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
    lines += posthoc_block(runs, posthoc_runs)
    lines += ["", END]
    return "\n".join(lines)


def _posthoc_file(run: Path) -> dict[str, Any] | None:
    path = run / POSTHOC_FILE
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def posthoc_block(runs: list[Path], posthoc_runs: list[Path]) -> list[str]:
    """The "Post-hoc (added after the runs)" block: join shape next to the frozen hallucination rate, and
    suite v2 on the gold-concept basis (the name-scored baselines and NL→Cypher's code answers)."""
    frozen = [(r, _load(r)) for r in runs]
    shapes = [(r, m, ph) for r, m in frozen if (ph := _posthoc_file(r)) and ph.get("join_shape")]
    named = [(r, _load(r)) for r in posthoc_runs]
    if not shapes and not named:
        return []
    out = [
        "",
        "**Post-hoc (added after the runs).** Two measures were added on "
        f"{POSTHOC_ADDED}, after the frozen test-split runs, because the frozen ones missed something. They "
        'sit next to the numbers above and replace none of them (docs/runs.md, "Post-hoc measures").',
    ]
    if shapes:
        out += [
            "",
            "Cypher join shape (no model calls: the committed queries re-read). The frozen hallucination "
            "rate checks only that each label, relationship type and property exists. This checks each "
            "relationship pattern whose two endpoint labels are known against the (source label, type, "
            "target label) triples of the graph's schema; a query with a pattern that exists only reversed "
            "(wrong direction) or not at all (wrong endpoints) is a join-shape error. A pattern the check "
            "cannot place is unchecked and lowers coverage, and an error in it is not counted: an endpoint "
            "with no label in its scope (each UNION branch is its own scope, and a WITH keeps only the "
            "variables it lists, so a name used again after it is a new, unlabelled node), no relationship "
            "type, a path longer than one hop, or a relationship next to a node pattern the check cannot "
            "read. Rates over all questions of the split:",
            "",
            "| run | hallucination rate, first attempt (frozen) | join-shape error rate, first attempt "
            "| queries with a wrong direction / with wrong endpoints (a query can have both) "
            "| first-attempt queries that returned nothing, "
            "with a join-shape error | after one repair: join-shape error rate | patterns checked "
            "(coverage) |",
            "|---|---|---|---|---|---|---|",
        ]
        for run, m, ph in shapes:
            js, nc = ph["join_shape"], (m.get("llm") or {}).get("nl2cypher") or {}
            n, fa, ar = js["n"], js["first_attempt"], js["after_repair"]
            h = nc.get("hallucination") or {}
            empty = fa.get("by_run_status", {}).get("empty", {"join_shape_error": 0, "no_error": 0})
            pat = fa["patterns"]
            out.append(
                f"| {_name(run, m)} | {fmt(h.get('rate'))} ({h.get('count')} of {n}) "
                f"| {fmt(fa['error_rate'])} ({fa['error_count']} of {n}) "
                f"| {fa['with_wrong_direction']['count']} / {fa['with_wrong_endpoints']['count']} "
                f"| {empty['join_shape_error']} of {empty['join_shape_error'] + empty['no_error']} "
                f"| {fmt(ar['error_rate'])} ({ar['error_count']} of {n}) "
                f"| {pat['checked']} of {pat['total']} ({fmt(pat['coverage'])}) |"
            )
    basis = [(r, m, ph) for r, m, ph in shapes if ph.get("name_basis")]
    if named or basis:
        out += [
            "",
            "Suite v2 on one basis: gold concepts. The frozen v2 runs score answers as codes, and the "
            "injected notes the baselines read hold no codes, so RAG and long context could score only by "
            "recalling exact codes. The post-hoc runs below are the same two baselines (same model, "
            "settings, render and retrieval) with an answer prompt that asks for concept names, frozen in "
            "`PROMPTS_posthoc.lock` before their model calls. A name counts as a gold concept when, ignoring "
            "case, spacing and punctuation, it equals the concept's display, one of its surface forms in the "
            "note vocabulary (held-out forms included) or a display its code has in the cohort FHIR; any "
            "other name is a false positive. NL→Cypher answers with codes; a code that is a gold concept's "
            "code counts as that concept, which is the same as its code score.",
            "",
            "| system (run) | answers | macro F1, discriminative (95% CI, cluster bootstrap by patient) "
            "| macro F1, all | exact match | empty / errors / unanswered | false positives, summed over "
            "questions "
            "| frozen run, scored as codes |",
            "|---|---|---|---|---|---|---|---|",
        ]
        by_system = {(m["system"], m["suite"], m["split"]): m for _, m in frozen}
        paired: list[tuple[str, list[dict[str, Any]]]] = []
        for run, m, ph in basis:
            nb = ph["name_basis"]
            h, a = nb["headline_macro_f1_discriminative"], nb["macro_f1_all"]
            fp = sum(r["fp"] for r in nb["per_question"])
            exact = stats.macro([1.0 if r["fp"] == 0 and r["fn"] == 0 and r["tp"] else 0.0
                                 for r in nb["per_question"]])  # fmt: skip
            nn = m["n"]
            out.append(
                f"| {m['system']} (`{run.as_posix()}`, codes on the concept basis; equal to its code score) "
                f"| codes | {fmt(h['value']) if h else 'n/a'} ({fmt_ci(h['ci95_cluster']) if h else 'n/a'}) "
                f"| {fmt(a['value'])} | {fmt(exact)} | {nn['empty']} / {nn['errors']} / {nn['unanswered']} "
                f"| {fp} "
                f"| {fmt((m['headline_macro_f1_discriminative'] or {}).get('value'))} |"
            )
            paired.append((m["system"], nb["per_question"]))
        for run, m in named:
            h, a, nn = m["headline_macro_f1_discriminative"], m["macro_f1_all"], m["n"]
            base = (m.get("posthoc") or {}).get("base_system")
            fz = by_system.get((base, m["suite"], m["split"]))
            fz_h = (fz or {}).get("headline_macro_f1_discriminative") or {}
            label = partial_label(m)
            name = (
                f"{m['system']} (`{run.as_posix()}`, post-hoc run" + (f"; **{label}**" if label else "") + ")"
            )
            out.append(
                f"| {name} | names | {fmt(h['value']) if h else 'n/a'} "
                f"({fmt_ci(h['ci95_cluster']) if h else 'n/a'}) | {fmt(a['value'])} "
                f"| {fmt(m['exact_match_rate'])} | {nn['empty']} / {nn['errors']} / {nn['unanswered']} "
                f"| {sum(r['fp'] for r in m['per_question'])} (names matching no gold concept: "
                f"{m['names']['unmatched_names']}) | {fmt(fz_h.get('value')) if fz else 'not run'} |"
            )
            paired.append((m["system"], m["per_question"]))
        pairs = []
        for (sa, ra), (sb, rb) in combinations(paired, 2):
            fa_, fb_ = {r["qid"]: r for r in ra}, {r["qid"]: r for r in rb}
            common = [q for q in sorted(set(fa_) & set(fb_)) if fa_[q].get("discriminative")]
            d = stats.paired_cluster_bootstrap(
                [(fa_[q]["patient"], fa_[q]["f1"], fb_[q]["f1"]) for q in common]
            )
            if d is not None:
                pairs.append((sa, sb, d))
        if pairs:
            out += [
                "",
                "Paired differences on the gold-concept basis (discriminative v2 questions; cluster "
                f"bootstrap by patient, {stats.RESAMPLES:,} resamples, seed {stats.SEED}):",
                "",
                "| a minus b | mean difference | 95% CI | questions (patients) |",
                "|---|---|---|---|",
            ]
            out += [
                f"| {a} minus {b} | {d['mean_difference']:.3f} | {fmt_ci(d['ci95_cluster'])} "
                f"| {d['n']} ({d['clusters']}) |"
                for a, b, d in sorted(pairs, key=lambda x: (x[0], x[1]))
            ]
        bl = [(r, m) for r, m in named if (m.get("llm") or {}).get("baseline")]
        if bl:
            parts = []
            for _, m in bl:
                b = m["llm"]["baseline"]
                cell = f"{m['system']}: {b['unreadable_replies']} unreadable replies"
                if "truncated_prompts" in b:
                    cell += (
                        f", {b['truncated_prompts']} of {b['n']} prompts truncated (macro F1 on the "
                        f"untruncated questions {fmt(b['untruncated']['macro_f1_all'])})"
                    )
                if "chunks_dropped_for_budget" in b:
                    cell += f", {b['chunks_dropped_for_budget']} retrieved chunks left out for the budget"
                parts.append(cell)
            out += ["", "Post-hoc baseline runs: " + "; ".join(parts) + "."]
    return out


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
