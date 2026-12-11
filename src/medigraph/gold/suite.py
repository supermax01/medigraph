"""Suites v1 and v2: seeded sampling of questions, gold answers, dev questions and the locks.

Gold side (D12): raw FHIR (and, for v2, the note seeds) only, through ``medigraph.gold.*``.
``build_suite(bundles)`` returns every file ``medigraph gold --suite v1`` writes, as Python objects;
``build_suite_v2`` does the same for the note questions (see its docstring), and ``write_suite`` writes
either. The rules (docs/IMPLEMENTATION.md 4.4, docs/questions.md):

* candidates have a gold answer of 1-15 primary codes and no ambiguous display (S22, D10);
* a planned test template is replaced by the next unused reserve (R1, R2, R3) that passes, when it
  fails D25 (fewer than 3 steps or fewer than 2 traversals), has fewer than 20 candidates
  (feasibility) or has a discriminative rate under 50% (D26). Each replacement is recorded with its
  reason. If no reserve passes, the suite is smaller and says so;
* a planned dev template is replaced by the next dev reserve when its parameter cannot be quoted in
  words the graph can resolve, when it shares a run of 3 hops with a final test template (D20), or
  when it has fewer than 10 candidates;
* sampling with ``random.Random(1602)``: discriminative candidates first, at most 2 questions per
  (template, patient) and at most 6 per patient; templates with the fewest patients pick first;
* dev questions share no (patient, params) pair with a test question.

"Discriminative" is D26 as written: the gold answer differs from every shortcut answer as a set. It
says nothing about how close a shortcut comes, so ``selection_v1.json`` also records each question's
best-shortcut set-F1 (the highest F1 any shortcut answer scores against gold), per template and
overall, and docs/questions.md reports it next to the counts.

All data this runs on in the repo is synthetic (Synthea).
"""

from __future__ import annotations

import hashlib
import json
import random
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .facts import gold_facts
from .notes import parse_seeds
from .raw import RawIndex, as_list
from .templates import (
    DEV_RESERVES,
    EXTRA_RESERVES,
    NOTE_RESERVES,
    PLANNED_DEV,
    PLANNED_TEST,
    PLANNED_TEST_V2,
    RESERVES,
    STRUCTURED,
    TEMPLATES,
    Answer,
    Params,
    Record,
    Template,
    records,
    shared_paths,
    text_for,
)

SUITE = "v1"
SEED = 1602
ANSWER_MIN, ANSWER_MAX = 1, 15
PER_TEMPLATE = 10
PER_TEMPLATE_PATIENT = 2
PER_PATIENT = 6
MIN_FEASIBLE = 20
MIN_DISCRIMINATIVE_RATE = 0.5
DEV_PER_TEMPLATE = 10
SHORTCUT_F1_FLAG = 0.75  # a best-shortcut F1 at or above this is reported as "close to gold"
DATA_LABEL = "synthetic"

QUESTIONS = f"questions_{SUITE}.jsonl"
GOLD = f"gold/gold_answers_{SUITE}.jsonl"
DEV_QUESTIONS = f"dev_questions_{SUITE}.jsonl"
DEV_ANSWERS = f"dev_answers_{SUITE}.jsonl"
CODING_MAP = f"coding_map_{SUITE}.json"
SELECTION = f"selection_{SUITE}.json"
LOCK = f"SUITE_{SUITE}.lock"
DATA_FILES = (QUESTIONS, GOLD, DEV_QUESTIONS, DEV_ANSWERS, CODING_MAP, SELECTION)


# ---- displays (S22) ------------------------------------------------------------------------------
@dataclass
class Displays:
    by_code: dict[str, set[str]]
    by_display: dict[str, set[str]]

    def quotable(self, code: str) -> str | None:
        """The one display of ``code``, or None when it is ambiguous (S22) or cannot be quoted."""
        shown = self.by_code.get(code, set())
        if len(shown) != 1:
            return None
        text = next(iter(shown))
        if len(self.by_display.get(text, set())) != 1 or not text.strip() or '"' in text or "|" in text:
            return None
        return text


def displays(index: RawIndex) -> Displays:
    """code -> displays and display -> codes over every Coding in the cohort."""
    by_code: dict[str, set[str]] = defaultdict(set)
    by_display: dict[str, set[str]] = defaultdict(set)
    stack: list[Any] = [item.res for item in index]
    while stack:
        x = stack.pop()
        if isinstance(x, list):
            stack.extend(x)
        elif isinstance(x, dict):
            if isinstance(x.get("system"), str) and isinstance(x.get("code"), str):
                key = f"{x['system']}|{x['code']}"
                if isinstance(x.get("display"), str):
                    by_code[key].add(x["display"])
                    by_display[x["display"]].add(key)
            stack.extend(x.values())
    return Displays(dict(by_code), dict(by_display))


# ---- candidates ----------------------------------------------------------------------------------
@dataclass(frozen=True)
class Candidate:
    template: str
    patient: str
    params: Params
    shown: tuple[tuple[str, str], ...]  # (param name, quoted display or date)
    answer: tuple[tuple[str, tuple[str, ...]], ...]  # (code, evidence ids), sorted
    shortcuts: tuple[tuple[str, tuple[str, ...]], ...]  # (name, codes), in declared order

    @property
    def gold(self) -> frozenset[str]:
        return frozenset(c for c, _ in self.answer)

    @property
    def discriminative(self) -> bool:
        return bool(self.shortcuts) and all(frozenset(s) != self.gold for _, s in self.shortcuts)

    @property
    def best_shortcut_f1(self) -> float | None:
        """The highest set-F1 any shortcut answer scores against gold (None without shortcuts)."""
        return max((set_f1(s, self.gold) for _, s in self.shortcuts), default=None)

    @property
    def key(self) -> tuple[str, Params]:
        return (self.patient, self.params)


def _shown(t: Template, rec: Record, params: Params, disp: Displays) -> tuple[tuple[str, str], ...] | None:
    out = []
    for p, value in zip(t.params, params, strict=True):
        if p.kind == "date":
            text: str | None = value
        elif p.kind == "organization":
            text = rec.names.get(value)
        else:
            text = disp.quotable(value)
        if text is None:
            return None
        out.append((p.name, text))
    return tuple(out)


def set_f1(predicted: Iterable[str], gold: Iterable[str]) -> float:
    """Set-F1, written here because gold imports nothing outside ``medigraph.gold`` (D12)."""
    p, g = set(predicted), set(gold)
    tp = len(p & g)
    return 2 * tp / (len(p) + len(g)) if tp else 0.0


def _freeze(answer: Answer) -> tuple[tuple[str, tuple[str, ...]], ...]:
    return tuple((code, tuple(sorted(ids))) for code, ids in sorted(answer.items()))


@dataclass
class Pool:
    """Every candidate of one template, with the counts the selection rules use."""

    template: Template
    all: int
    size_ok: int
    candidates: list[Candidate]

    @property
    def patients(self) -> int:
        return len({c.patient for c in self.candidates})

    @property
    def discriminative(self) -> int:
        return sum(c.discriminative for c in self.candidates)

    @property
    def max_under_caps(self) -> int:
        """The most questions the per-(template, patient) cap allows from these candidates."""
        per = Counter(c.patient for c in self.candidates)
        return sum(min(PER_TEMPLATE_PATIENT, n) for n in per.values())

    @property
    def rate(self) -> float | None:
        return self.discriminative / len(self.candidates) if self.candidates else None


def pool(t: Template, recs: dict[str, Record], disp: Displays) -> Pool:
    n_all = n_size = 0
    out: list[Candidate] = []
    for pid in sorted(recs):
        rec = recs[pid]
        for params in t.candidates(rec):
            n_all += 1
            answer = t.answer(rec, params)
            if not ANSWER_MIN <= len(answer) <= ANSWER_MAX:
                continue
            n_size += 1
            shown = _shown(t, rec, params, disp)
            if shown is None:
                continue
            shortcuts = tuple((name, tuple(sorted(fn(rec, params)))) for name, fn in t.shortcuts)
            out.append(Candidate(t.id, pid, params, shown, _freeze(answer), shortcuts))
    return Pool(t, n_all, n_size, out)


# ---- selection of templates ----------------------------------------------------------------------
def test_problems(p: Pool) -> list[str]:
    t, out = p.template, []
    if not t.meets_d25:
        out.append(
            f"D25: {t.steps} steps ({t.traversals} traversals, {t.temporal_joins} temporal joins); "
            "needs at least 3 steps, at least 2 of them traversals"
        )
    if len(p.candidates) < MIN_FEASIBLE:
        out.append(f"feasibility: {len(p.candidates)} candidates from raw FHIR, under {MIN_FEASIBLE}")
    if p.rate is not None and p.rate < MIN_DISCRIMINATIVE_RATE:
        out.append(
            f"discriminative rate {p.discriminative}/{len(p.candidates)} = {p.rate:.3f}, "
            f"under {MIN_DISCRIMINATIVE_RATE}"
        )
    return out


def dev_problems(p: Pool, final_test: list[Template]) -> list[str]:
    t, out = p.template, []
    if not t.quotable:
        kinds = sorted({x.kind for x in t.params} - {"condition", "drug", "encounter_type", "date"})
        out.append(
            f"parameter kind {', '.join(kinds)} cannot be quoted: the graph has no provider names, so a "
            "system could not resolve it"
        )
    for test in final_test:
        shared = shared_paths(t, test)
        if shared:
            first = " ".join(sorted(shared)[0])
            out.append(f"D20: shares {len(shared)} run(s) of 3 hops with {test.id}, e.g. {first}")
    if len(p.candidates) < DEV_PER_TEMPLATE:
        out.append(f"feasibility: {len(p.candidates)} candidates, under {DEV_PER_TEMPLATE}")
    return out


def _pool_stats(p: Pool) -> dict[str, Any]:
    t = p.template
    return {
        "role": t.role,
        "wording": t.wording,
        "steps": {"traversals": t.traversals, "temporal_joins": t.temporal_joins, "total": t.steps},
        "meets_d25": t.meets_d25 if t.role in ("test", "reserve") else None,
        "shortcuts": [name for name, _ in t.shortcuts],
        "candidates_all": p.all,
        "answer_size_ok": p.size_ok,
        "candidates": len(p.candidates),
        "patients": p.patients,
        "max_under_caps": p.max_under_caps,
        "discriminative": p.discriminative if t.shortcuts else None,
        "discriminative_rate": round(p.rate, 4) if t.shortcuts and p.rate is not None else None,
    }


def _choose(
    pools: dict[str, Pool], planned: Iterable[str], reserves: Iterable[str], problems: Any
) -> tuple[list[str], dict[str, Any]]:
    """The final templates: each planned one that passes, else the next unused reserve that passes.

    ``problems(pool)`` lists why a template cannot be used. Every decision is recorded: kept, replaced
    (with the reasons, the reserves tried and the one chosen, or None), used, unused.
    """
    decisions: dict[str, Any] = {}
    final: list[str] = []
    free = list(reserves)
    for tid in planned:
        found = problems(pools[tid])
        if not found:
            final.append(tid)
            decisions[tid] = {"status": "kept"}
            continue
        chosen, tried = None, {}
        for r in list(free):
            r_problems = problems(pools[r])
            if not r_problems:
                chosen = r
                free.remove(r)
                break
            tried[r] = r_problems
        decisions[tid] = {"status": "replaced", "reasons": found, "replaced_by": chosen}
        if tried:
            decisions[tid]["reserves_skipped"] = tried
        if chosen is not None:
            final.append(chosen)
            decisions[chosen] = {"status": "used", "replaces": tid}
    for r in free:
        decisions[r] = {"status": "unused", "problems": problems(pools[r])}
    return final, decisions


def select_templates(pools: dict[str, Pool]) -> tuple[list[str], list[str], dict[str, Any]]:
    """Final test and dev template ids, and the record of every decision."""
    final_test, decisions = _choose(pools, PLANNED_TEST, [*RESERVES, *EXTRA_RESERVES], test_problems)
    tests = [TEMPLATES[t] for t in final_test]
    final_dev, dev_decisions = _choose(pools, PLANNED_DEV, DEV_RESERVES, lambda p: dev_problems(p, tests))
    return final_test, final_dev, {**decisions, **dev_decisions}


# ---- sampling ------------------------------------------------------------------------------------
def sample_test(
    pools: dict[str, Pool],
    final_test: list[str],
    rng: random.Random,
    *,
    taken: Counter[str] | None = None,
    exclude: frozenset[tuple[str, Params]] = frozenset(),
) -> list[Candidate]:
    """Up to 10 per template under the caps, discriminative first; the most constrained template first.

    ``taken`` counts questions each patient already has in an earlier suite (suite v2 shares the
    6-per-patient cap with v1); candidates whose (patient, params) is in ``exclude`` are never picked.
    """
    per_patient: Counter[str] = Counter(taken or {})
    chosen: list[Candidate] = []
    order = sorted(final_test, key=lambda t: (pools[t].patients, list(TEMPLATES).index(t)))
    for tid in order:
        cands = [c for c in pools[tid].candidates if c.key not in exclude]
        disc = [c for c in cands if c.discriminative]
        rest = [c for c in cands if not c.discriminative]
        rng.shuffle(disc)
        rng.shuffle(rest)
        per_tp: Counter[str] = Counter()
        picked = 0
        for c in disc + rest:
            if picked == PER_TEMPLATE:
                break
            if per_tp[c.patient] >= PER_TEMPLATE_PATIENT or per_patient[c.patient] >= PER_PATIENT:
                continue
            chosen.append(c)
            per_tp[c.patient] += 1
            per_patient[c.patient] += 1
            picked += 1
    return chosen


def sample_dev(
    pools: dict[str, Pool], final_dev: list[str], test: list[Candidate], rng: random.Random
) -> list[Candidate]:
    used = {c.key for c in test}
    chosen: list[Candidate] = []
    for did in final_dev:
        cands = [c for c in pools[did].candidates if c.key not in used]
        rng.shuffle(cands)
        per_tp: Counter[str] = Counter()
        for c in cands:
            if per_tp[c.patient] >= PER_TEMPLATE_PATIENT:
                continue
            chosen.append(c)
            per_tp[c.patient] += 1
            if sum(per_tp.values()) == DEV_PER_TEMPLATE:
                break
    return chosen


# ---- coding map ----------------------------------------------------------------------------------
def coding_map(
    bundles: list[dict[str, Any]], index: RawIndex | None = None, *, evidence: Iterable[str] | None = None
) -> dict[str, Any]:
    """How scoring reads secondary codings (D9; for eval/normalize.py).

    * ``by_resource``: every coding, primary first, of each resource in ``evidence`` (all resources
      when None) whose code element has more than one coding. Scoring counts a secondary coding of a
      gold item's evidence resource as that gold item, so naming every coding of a right answer event
      is not penalised, even when the secondary code is the primary coding of another resource.
    * ``map``: secondary codings mapped to the primary coding they sit next to, read from every code
      element (S14) and every reasonCode in the cohort, for secondary codings of other events. A code
      that is primary anywhere is never mapped here; a secondary coding seen next to more than one
      primary is ``ambiguous`` and left unmapped.
    """
    index = index if index is not None else RawIndex(bundles)
    gold = gold_facts(bundles, index=index)
    wanted = None if evidence is None else set(evidence)
    by_resource = {
        rid: list(codes)
        for rid, codes in sorted(gold.codes.items())
        if len(codes) > 1 and (wanted is None or rid in wanted)
    }
    groups: list[list[str]] = [list(v) for v in gold.codes.values() if v]
    for item in index:
        for cc in as_list(item.res.get("reasonCode")):
            coding = cc.get("coding") if isinstance(cc, dict) else None
            group = [
                f"{c['system']}|{c['code']}"
                for c in as_list(coding)
                if isinstance(c, dict) and c.get("system") and c.get("code")
            ]
            if group:
                groups.append(list(dict.fromkeys(group)))
    primary = {g[0] for g in groups}
    partners: dict[str, set[str]] = defaultdict(set)
    for g in groups:
        for c in g[1:]:
            if c not in primary:
                partners[c].add(g[0])
    return {
        "data_label": DATA_LABEL,
        "about": (
            "How scoring reads secondary codings in the synthetic cohort (D9; medigraph.eval.normalize). "
            "by_resource lists every coding, primary first, of each evidence resource of the suite with "
            "more than one coding: a secondary coding of a gold item's evidence resource counts as that "
            "gold item. map sends other secondary codings to the primary coding of the same "
            "CodeableConcept; codes that are primary anywhere are never in map, and a secondary coding "
            "next to more than one primary is listed as ambiguous."
        ),
        "by_resource": by_resource,
        "map": {c: next(iter(ps)) for c, ps in sorted(partners.items()) if len(ps) == 1},
        "ambiguous": {c: sorted(ps) for c, ps in sorted(partners.items()) if len(ps) > 1},
    }


# ---- files ---------------------------------------------------------------------------------------
def _params(t: Template, c: Candidate) -> dict[str, Any]:
    shown = dict(c.shown)
    out: dict[str, Any] = {}
    for p, value in zip(t.params, c.params, strict=True):
        out[p.name] = {"date": value} if p.kind == "date" else {"code": value, "display": shown[p.name]}
    return out


def _question(qid: str, split: str, c: Candidate) -> dict[str, Any]:
    t = TEMPLATES[c.template]
    return {
        "qid": qid,
        "template": t.id,
        "split": split,
        "patient": c.patient,
        "text": text_for(t, dict(c.shown)),
        "params": _params(t, c),
        "hops": {"traversals": t.traversals, "temporal_joins": t.temporal_joins, "steps": t.steps},
        "needs_notes": t.needs_notes,
    }


def _gold_row(qid: str, c: Candidate) -> dict[str, Any]:
    return {
        "qid": qid,
        "gold": sorted(c.gold),
        "evidence": {code: list(ids) for code, ids in c.answer},
        "shortcuts": {name: list(s) for name, s in c.shortcuts},
        "discriminative": c.discriminative,
    }


def _order(cands: list[Candidate]) -> list[Candidate]:
    rank = {t: i for i, t in enumerate(TEMPLATES)}
    return sorted(cands, key=lambda c: (rank[c.template], c.patient, c.params))


def build_suite(bundles: list[dict[str, Any]]) -> dict[str, Any]:
    """Every suite-v1 file as Python objects: rows for .jsonl files, dicts for .json files."""
    index = RawIndex(bundles)
    recs = records(bundles, index=index)
    disp = displays(index)
    pools = {tid: pool(t, recs, disp) for tid, t in STRUCTURED.items()}  # the note templates are v2's
    final_test, final_dev, decisions = select_templates(pools)
    rng = random.Random(SEED)
    test = _order(sample_test(pools, final_test, rng))
    dev = _order(sample_dev(pools, final_dev, test, rng))

    questions = [_question(f"{SUITE}-{i:03d}", "test", c) for i, c in enumerate(test, 1)]
    gold = [_gold_row(q["qid"], c) for q, c in zip(questions, test, strict=True)]
    dev_numbers: Counter[str] = Counter()
    dev_questions, dev_answers = [], []
    for c in dev:
        dev_numbers[c.template] += 1
        qid = f"dev-{c.template}-{dev_numbers[c.template]:02d}"
        dev_questions.append(_question(qid, "dev", c))
        dev_answers.append(
            {"qid": qid, "gold": sorted(c.gold), "evidence": {k: list(v) for k, v in c.answer}}
        )

    per_template = Counter(c.template for c in test)
    disc_template = Counter(c.template for c in test if c.discriminative)
    evidence = {i for c in test + dev for _, ids in c.answer for i in ids}
    selection = {
        "data_label": DATA_LABEL,
        "suite": SUITE,
        "seed": SEED,
        "about": (
            "How suite v1 was chosen from the synthetic cohort, from raw FHIR only (D11): per-template "
            "feasibility (candidates with a 1-15 code answer and no ambiguous display), discriminative "
            "counts (gold differs from every shortcut, D26), and every replacement with its reason."
        ),
        "rules": {
            "answer_size": [ANSWER_MIN, ANSWER_MAX],
            "min_feasible": MIN_FEASIBLE,
            "min_discriminative_rate": MIN_DISCRIMINATIVE_RATE,
            "per_template": PER_TEMPLATE,
            "per_template_patient": PER_TEMPLATE_PATIENT,
            "per_patient": PER_PATIENT,
            "dev_per_template": DEV_PER_TEMPLATE,
            "dev_path_run": 3,
        },
        "templates": {tid: {**_pool_stats(pools[tid]), **decisions.get(tid, {})} for tid in STRUCTURED},
        "final_test_templates": final_test,
        "final_dev_templates": final_dev,
        "questions": len(questions),
        "discriminative": sum(c.discriminative for c in test),
        "per_template": {t: per_template.get(t, 0) for t in final_test},
        "discriminative_per_template": {t: disc_template.get(t, 0) for t in final_test},
        "patients": len({c.patient for c in test}),
        "max_per_patient": max(Counter(c.patient for c in test).values(), default=0),
        "dev_questions": len(dev_questions),
        "best_shortcut_f1": best_shortcut_stats(test, final_test),
    }
    return {
        QUESTIONS: questions,
        GOLD: gold,
        DEV_QUESTIONS: dev_questions,
        DEV_ANSWERS: dev_answers,
        CODING_MAP: coding_map(bundles, index, evidence=evidence),
        SELECTION: selection,
    }


def best_shortcut_stats(test: list[Candidate], final_test: list[str]) -> dict[str, Any]:
    """How close the best shortcut comes to gold on the chosen test questions, per template and overall."""

    def summary(cands: list[Candidate]) -> dict[str, Any]:
        f1s = [f for c in cands if (f := c.best_shortcut_f1) is not None]
        return {
            "questions": len(f1s),
            "mean": round(sum(f1s) / len(f1s), 4) if f1s else None,
            "min": round(min(f1s), 4) if f1s else None,
            "max": round(max(f1s), 4) if f1s else None,
            "at_or_above_flag": sum(f >= SHORTCUT_F1_FLAG for f in f1s),
        }

    return {
        "about": (
            "Per test question, the highest set-F1 any of its template's shortcut answers scores against "
            "the gold answer. Discriminative (D26) only means no shortcut equals gold; these numbers show "
            "how close the best shortcut comes. A system that answered every question with its best "
            "shortcut would score the overall mean as its macro F1."
        ),
        "flag": SHORTCUT_F1_FLAG,
        **summary(test),
        "per_template": {t: summary([c for c in test if c.template == t]) for t in final_test},
    }


def render(name: str, content: Any) -> str:
    """The exact text of one suite file (stable: sorted keys, one JSON object per line)."""
    if name.endswith(".jsonl"):
        return "".join(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n" for row in content)
    return json.dumps(content, indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def lock(files: dict[str, str], cohort_manifest_sha256: str | None) -> dict[str, Any]:
    """SUITE_v1.lock: sha256 of every suite file's text, and of the cohort manifest.

    ``medigraph eval`` refuses to score when a suite file no longer has its locked hash. The lock holds
    no hash of the code that wrote the suite: it depends only on the suite files, so an edit to
    ``medigraph/gold/*.py`` that leaves every question and gold answer the same (a comment, a new
    template for a later suite) leaves the frozen lock the same. The commit that froze the suite (D21)
    records the code.
    """
    return {
        "data_label": DATA_LABEL,
        "suite": SUITE,
        "seed": SEED,
        "files": {name: sha256_text(files[name]) for name in DATA_FILES},
        "cohort_manifest_sha256": cohort_manifest_sha256,
    }


def suite_texts(bundles: list[dict[str, Any]], cohort_manifest_sha256: str | None) -> dict[str, str]:
    """name -> exact file text for every file under the eval folder, the lock included."""
    built = build_suite(bundles)
    texts = {name: render(name, content) for name, content in built.items()}
    texts[LOCK] = render(LOCK, lock(texts, cohort_manifest_sha256))
    return texts


def write_suite(out_dir: str | Path, texts: dict[str, str]) -> list[Path]:
    out = Path(out_dir)
    written = []
    for name, text in texts.items():
        path = out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        written.append(path)
    return written


# ---- suite v2: the note questions (M6b) ----------------------------------------------------------
SUITE_V2 = "v2"
QUESTIONS_V2 = f"questions_{SUITE_V2}.jsonl"
GOLD_V2 = f"gold/gold_answers_{SUITE_V2}.jsonl"
CODING_MAP_V2 = f"coding_map_{SUITE_V2}.json"
SELECTION_V2 = f"selection_{SUITE_V2}.json"
LOCK_V2 = f"SUITE_{SUITE_V2}.lock"
DATA_FILES_V2 = (QUESTIONS_V2, GOLD_V2, CODING_MAP_V2, SELECTION_V2)
COMBINED_DISCRIMINATIVE_FLOOR = 62  # the plan: >= 50 discriminative in v1, scaled to >= 62 with v2


def _dev_keys(dev_questions: list[dict[str, Any]]) -> frozenset[tuple[str, Params]]:
    """(patient, params) of each dev question; params as codes or dates, in the template's order."""
    return frozenset(
        (q["patient"], tuple(v.get("code") or v.get("date") for v in q["params"].values()))
        for q in dev_questions
    )


def max_with_earlier(chosen: Counter[str], earlier: Counter[str]) -> int:
    """The most questions any patient of this suite has over the earlier suite and this one together.

    Only the patients this suite chose count: a patient who is only in the earlier suite says nothing
    about whether this suite's sampling kept the shared cap (in suite v1, three patients already have
    6). 0 when this suite chose no question.
    """
    return max((chosen[p] + earlier[p] for p in chosen), default=0)


def _shortcut_equals_gold(p: Pool) -> dict[str, int]:
    """Per shortcut, how many of the template's candidates it answers exactly (why a rate is low)."""
    return {
        name: sum(1 for c in p.candidates if frozenset(dict(c.shortcuts)[name]) == c.gold)
        for name, _ in p.template.shortcuts
    }


def build_suite_v2(
    cohort: list[dict[str, Any]],
    notes: list[dict[str, Any]],
    seeds: list[dict[str, Any]],
    *,
    v1: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Every suite-v2 file as Python objects (questions, gold, coding map, selection).

    ``cohort`` are the structured bundles (``data/cohort``), ``notes`` the injected-note bundles
    (``data/cohort/notes``) and ``seeds`` the rows of ``notes_seeds.jsonl``. Gold comes from the seeds,
    checked against the raw notes, plus the raw encounters, conditions and DocumentReferences
    (``records(..., seeds=...)``); it never runs the extractor and never reads the graph.

    The rules are suite v1's: candidates with a 1-15 code answer and no ambiguous display; a planned
    template (T05, T10) is replaced by the next note reserve (R7, R8) that passes when it fails D25,
    has fewer than 20 candidates or a discriminative rate under 50%; ``Random(1602)``, discriminative
    candidates first. The caps are shared with suite v1 (``v1``, rebuilt from ``cohort`` when not
    given): at most 2 questions per (template, patient), at most 6 per patient over v1 and v2
    together, and no (patient, params) pair of a v1 dev question.
    """
    v1 = v1 if v1 is not None else build_suite(cohort)
    bundles = [*cohort, *notes]
    index = RawIndex(bundles)
    recs = records(bundles, index=index, seeds=seeds)
    disp = displays(index)
    ids = (*PLANNED_TEST_V2, *NOTE_RESERVES)
    pools = {tid: pool(TEMPLATES[tid], recs, disp) for tid in ids}
    final, decisions = _choose(pools, PLANNED_TEST_V2, NOTE_RESERVES, test_problems)
    taken = Counter(q["patient"] for q in v1[QUESTIONS])
    rng = random.Random(SEED)
    test = _order(sample_test(pools, final, rng, taken=taken, exclude=_dev_keys(v1[DEV_QUESTIONS])))

    questions = [_question(f"{SUITE_V2}-{i:03d}", "test", c) for i, c in enumerate(test, 1)]
    gold = [_gold_row(q["qid"], c) for q, c in zip(questions, test, strict=True)]
    per_template = Counter(c.template for c in test)
    disc_template = Counter(c.template for c in test if c.discriminative)
    per_patient = Counter(c.patient for c in test)
    v1_disc = sum(r["discriminative"] for r in v1[GOLD])
    disc = sum(c.discriminative for c in test)
    evidence = {i for c in test for _, ids_ in c.answer for i in ids_}
    selection = {
        "data_label": DATA_LABEL,
        "suite": SUITE_V2,
        "seed": SEED,
        "about": (
            "How suite v2 (questions about medigraph's injected synthetic note facts) was chosen, from raw "
            "FHIR plus the note seeds only (D11): per-template feasibility, discriminative counts (gold "
            "differs from every shortcut, D26), how many candidates each shortcut answers exactly, and "
            "every replacement with its reason. The plan names no note reserves; R7 and R8 were written "
            "after T05 and T10 failed, before their own counts were computed (docs/questions.md)."
        ),
        "rules": {
            "answer_size": [ANSWER_MIN, ANSWER_MAX],
            "min_feasible": MIN_FEASIBLE,
            "min_discriminative_rate": MIN_DISCRIMINATIVE_RATE,
            "per_template": PER_TEMPLATE,
            "per_template_patient": PER_TEMPLATE_PATIENT,
            "per_patient": PER_PATIENT,
            "per_patient_counts": "suites v1 and v2 together",
            "excluded_pairs": "(patient, params) of every suite-v1 dev question",
            "reserves": list(NOTE_RESERVES),
            "combined_discriminative_floor": COMBINED_DISCRIMINATIVE_FLOOR,
        },
        "inputs": {
            "note_bundles": len(notes),
            "injected_notes": sum(len(r.notes) for r in recs.values()),
            "seeds": len(seeds),
        },
        "templates": {
            tid: {
                **_pool_stats(pools[tid]),
                **decisions.get(tid, {}),
                "shortcut_equals_gold": _shortcut_equals_gold(pools[tid]),
            }
            for tid in ids
        },
        "final_test_templates": final,
        "questions": len(questions),
        "discriminative": disc,
        "per_template": {t: per_template.get(t, 0) for t in final},
        "discriminative_per_template": {t: disc_template.get(t, 0) for t in final},
        "patients": len(per_patient),
        "max_per_patient": max(per_patient.values(), default=0),
        "max_per_patient_with_v1": max_with_earlier(per_patient, taken),
        "best_shortcut_f1": best_shortcut_stats(test, final),
        "combined_with_v1": {
            "v1_questions": len(v1[QUESTIONS]),
            "v1_discriminative": v1_disc,
            "questions": len(v1[QUESTIONS]) + len(questions),
            "discriminative": v1_disc + disc,
            "floor": COMBINED_DISCRIMINATIVE_FLOOR,
            "met": v1_disc + disc >= COMBINED_DISCRIMINATIVE_FLOOR,
        },
    }
    return {
        QUESTIONS_V2: questions,
        GOLD_V2: gold,
        CODING_MAP_V2: coding_map(bundles, index, evidence=evidence),
        SELECTION_V2: selection,
    }


def canonical_sha256(bundles: list[dict[str, Any]]) -> str:
    """sha256 of the bundles' canonical JSON (sorted keys, compact), one per line, in input order (D8)."""
    text = "".join(
        json.dumps(b, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n" for b in bundles
    )
    return sha256_text(text)


def lock_v2(
    files: dict[str, str],
    cohort_manifest_sha256: str | None,
    *,
    seeds_sha256: str,
    notes_sha256: str,
    v1_lock_sha256: str,
) -> dict[str, Any]:
    """SUITE_v2.lock: sha256 of every v2 suite file's text, plus what v2 was built from.

    ``files`` is what ``medigraph eval`` checks (it refuses to score when one differs). The other
    hashes record the inputs: the cohort manifest, the seeds file (gold), the injected-note bundles
    (canonical JSON) and ``SUITE_v1.lock`` (v2 shares the per-patient cap with v1). Like v1's lock it
    holds no hash of the gold code.
    """
    return {
        "data_label": DATA_LABEL,
        "suite": SUITE_V2,
        "seed": SEED,
        "files": {name: sha256_text(files[name]) for name in DATA_FILES_V2},
        "cohort_manifest_sha256": cohort_manifest_sha256,
        "notes_seeds_sha256": seeds_sha256,
        "notes_bundles_sha256": notes_sha256,
        "suite_v1_lock_sha256": v1_lock_sha256,
    }


def suite_texts_v2(
    cohort: list[dict[str, Any]],
    notes: list[dict[str, Any]],
    seeds_text: str,
    cohort_manifest_sha256: str | None,
) -> dict[str, str]:
    """name -> exact file text for every suite-v2 file, the lock included (suite v1 is not written)."""
    v1 = build_suite(cohort)
    v1_texts = {name: render(name, content) for name, content in v1.items()}
    v1_lock = render(LOCK, lock(v1_texts, cohort_manifest_sha256))
    built = build_suite_v2(cohort, notes, parse_seeds(seeds_text), v1=v1)
    texts = {name: render(name, content) for name, content in built.items()}
    texts[LOCK_V2] = render(
        LOCK_V2,
        lock_v2(
            texts,
            cohort_manifest_sha256,
            seeds_sha256=sha256_text(seeds_text),
            notes_sha256=canonical_sha256(notes),
            v1_lock_sha256=sha256_text(v1_lock),
        ),
    )
    return texts
