"""Question-template feasibility counts from raw FHIR (D11): how many questions each template could give.

Everything here comes from gold facts and raw resources, never from the graph, so template choice in
M6 cannot depend on the converter. The template wording follows docs/IMPLEMENTATION.md section 4.4;
the time rules are docs/eval-spec.md S17-S22. These are early counts for choosing templates and
reserves: M6's ``gold/templates.py`` owns the final definitions, and a count here is not a question.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from statistics import median
from typing import Any

from .facts import GoldFacts, gold_facts
from .raw import RawIndex, as_list

ANSWER_MIN, ANSWER_MAX = 1, 15  # gold answer size allowed in a question (section 4.4, sampling)
LAB = "laboratory"


@dataclass
class Ev:
    id: str
    label: str
    res: dict[str, Any]
    start: datetime | None = None
    codes: tuple[str, ...] = ()
    encounters: list[str] = field(default_factory=list)
    reason_refs: list[str] = field(default_factory=list)
    reason_codes: list[str] = field(default_factory=list)
    performers: list[str] = field(default_factory=list)
    service_providers: list[str] = field(default_factory=list)

    @property
    def primary(self) -> str | None:
        return self.codes[0] if self.codes else None


@dataclass
class Patient:
    id: str
    events: dict[str, Ev] = field(default_factory=dict)
    results: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))  # report -> obs

    def of(self, label: str) -> list[Ev]:
        return [e for e in self.events.values() if e.label == label]

    def during(self, encounters: Iterable[str], label: str) -> list[Ev]:
        encs = set(encounters)
        return [e for e in self.of(label) if encs & set(e.encounters)]


@dataclass(frozen=True)
class Candidate:
    patient: str
    params: tuple[str, ...]
    answer: frozenset[str]
    shortcuts: tuple[tuple[str, frozenset[str]], ...]
    display_params: tuple[str, ...]  # codes whose display the question would quote (S22)


def _patients(gold: GoldFacts, index: RawIndex) -> dict[str, Patient]:
    owner: dict[str, str] = {}
    pats: dict[str, Patient] = {}
    for f in gold.facts:
        if f.type == "PATIENT_LINK" and f.qual != "negated":  # negated records never answer anything
            owner[f.dst] = f.src
            pats.setdefault(f.src, Patient(f.src))
    for eid, pid in owner.items():
        item = index.get(eid)
        assert item is not None
        pats[pid].events[eid] = Ev(eid, gold.labels[eid], item.res, codes=tuple(gold.codes.get(eid, ())))
    for f, evidence in sorted(gold.facts.items()):
        pid = owner.get(f.src)
        if pid is None:
            continue
        ev = pats[pid].events[f.src]
        if f.type == "START_TIME":
            ev.start = datetime.fromisoformat(f.dst)
        elif f.type == "DURING":
            ev.encounters.append(f.dst)
        elif f.type == "REASON":
            (ev.reason_refs if f.qual == "ref" else ev.reason_codes).append(f.dst)
        elif f.type == "PERFORMED_BY":
            ev.performers.append(f.dst)
            if evidence.endswith(".serviceProvider"):
                ev.service_providers.append(f.dst)
        elif f.type == "RESULT_OF":
            pats[pid].results[f.dst].append(f.src)
    return pats


def _is_lab(ev: Ev) -> bool:
    return any(
        isinstance(c, dict) and c.get("code") == LAB
        for cc in as_list(ev.res.get("category"))
        if isinstance(cc, dict)
        for c in as_list(cc.get("coding"))
    )


def _value(ev: Ev) -> float | None:
    vq = ev.res.get("valueQuantity")
    v = vq.get("value") if isinstance(vq, dict) else None
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None


def _codes(evs: Iterable[Ev]) -> frozenset[str]:
    return frozenset(e.primary for e in evs if e.primary)


def _first_dx(p: Patient, code: str) -> tuple[datetime, set[str]] | None:
    """S19: earliest start of the patient's Conditions with this primary code, and their encounters."""
    conds = [c for c in p.of("Condition") if c.primary == code and c.start is not None]
    if not conds:
        return None
    t = min(c.start for c in conds if c.start is not None)
    return t, {e for c in conds if c.start == t for e in c.encounters}


def _for(p: Patient, ev: Ev) -> set[str]:
    """S21: the condition codes an event is for, at code level."""
    out = set(ev.reason_codes)
    for ref in ev.reason_refs:
        target = p.events.get(ref)
        if target is not None and target.label == "Condition" and target.primary:
            out.add(target.primary)
    return out


def _start_of(p: Patient, enc: str) -> datetime | None:
    e = p.events.get(enc)
    return e.start if e is not None else None


# ---- templates (section 4.4); each yields every (patient, params) candidate ---------------------
def t01(p: Patient) -> Iterable[Candidate]:
    meds = p.of("MedicationRequest")
    for c in sorted({r for e in p.of("Encounter") for r in e.reason_codes}):
        encs = [e.id for e in p.of("Encounter") if c in e.reason_codes]
        own = _codes(m for m in meds if c in _for(p, m))
        yield Candidate(p.id, (c,), _codes(p.during(encs, "MedicationRequest")), (("own_reason", own),), (c,))


def t02(p: Patient) -> Iterable[Candidate]:
    labs = [o for o in p.of("Observation") if _is_lab(o)]
    for c in sorted(_codes(p.of("Condition"))):
        dx = _first_dx(p, c)
        if dx is None:
            continue
        # The diagnosis encounters' own starts; an encounter with no start (Encounter.period is
        # optional) or not linked to this patient gives none. With no start there is no "next".
        starts = [s for s in (_start_of(p, e) for e in dx[1]) if s is not None]
        if not starts:
            continue
        t0 = min(starts)
        later = sorted({e.start for e in p.of("Encounter") if e.start and e.start > t0})
        if not later:
            continue
        nxt = {e.id for e in p.of("Encounter") if e.start == later[0]}  # S20
        after = {e.id for e in p.of("Encounter") if e.start and e.start > t0}
        pick = lambda encs: _codes(o for o in labs if set(encs) & set(o.encounters))  # noqa: E731
        shortcuts = (("labs_at_diagnosis", pick(dx[1])), ("labs_any_later_encounter", pick(after)))
        yield Candidate(p.id, (c,), pick(nxt), shortcuts, (c,))


def t03(p: Patient) -> Iterable[Candidate]:
    meds = p.of("MedicationRequest")
    targets = sorted({c for m in meds for c in _for(p, m)})
    for b in sorted(_codes(p.of("Condition"))):
        dx = _first_dx(p, b)
        if dx is None:
            continue
        for a in targets:
            if a == b:
                continue
            for_a = [m for m in meds if a in _for(p, m)]
            answer = _codes(m for m in for_a if m.start and m.start > dx[0])  # S18: strictly after
            yield Candidate(p.id, (a, b), answer, (("no_time_filter", _codes(for_a)),), (a, b))


def t04(p: Patient) -> Iterable[Candidate]:
    for d in sorted(_codes(p.of("MedicationRequest"))):
        encs = {e for m in p.of("MedicationRequest") if m.primary == d for e in m.encounters}
        reports = p.during(encs, "DiagnosticReport")
        answer = _codes(p.events[o] for r in reports for o in p.results.get(r.id, []) if o in p.events)
        yield Candidate(
            p.id, (d,), answer, (("all_observations", _codes(p.during(encs, "Observation"))),), (d,)
        )


def t06(p: Patient) -> Iterable[Candidate]:
    imms = p.of("Immunization")
    for c in sorted(_codes(p.of("Condition"))):
        dx = _first_dx(p, c)
        if dx is None:
            continue
        t0 = dx[0]
        answer = _codes(i for i in imms if any((_start_of(p, e) or t0) > t0 for e in i.encounters))
        own = _codes(i for i in imms if i.start and i.start > t0)
        yield Candidate(p.id, (c,), answer, (("own_time", own), ("all_vaccines", _codes(imms))), (c,))


def t07(p: Patient) -> Iterable[Candidate]:
    plans = p.of("CarePlan")
    for d in sorted(_codes(p.of("MedicationRequest"))):
        conds = {c for m in p.of("MedicationRequest") if m.primary == d for c in _for(p, m)}
        addressing = [cp for cp in plans if _for(p, cp) & conds]
        answer = frozenset(c for cp in addressing for c in cp.codes)
        everything = frozenset(c for cp in plans for c in cp.codes)
        yield Candidate(p.id, (d,), answer, (("all_care_plans", everything),), (d,))


def t08(p: Patient) -> Iterable[Candidate]:
    procs = p.of("Procedure")
    first: dict[str, set[str]] = {}
    for c in _codes(p.of("Condition")):
        dx = _first_dx(p, c)
        if dx is not None:
            first[c] = dx[1]
    for t in sorted(_codes(p.of("Encounter"))):
        typed = {e.id for e in p.of("Encounter") if e.primary == t}
        conds = {c for c, encs in first.items() if encs & typed}
        dx_encs = {e for c in conds for e in first[c] & typed}
        answer = _codes(pr for pr in procs if _for(p, pr) & conds)
        shortcut = _codes(pr for pr in procs if set(pr.encounters) & dx_encs)
        yield Candidate(p.id, (t,), answer, (("procedures_during_those_encounters", shortcut),), (t,))


def t09(p: Patient) -> Iterable[Candidate]:
    labs = [o for o in p.of("Observation") if _is_lab(o) and o.start and _value(o) is not None]
    for d in sorted(_codes(p.of("MedicationRequest"))):
        starts = [m.start for m in p.of("MedicationRequest") if m.primary == d and m.start]
        if not starts:
            continue
        t0 = min(starts)
        answer: set[str] = set()
        by_code: dict[str, list[Ev]] = defaultdict(list)
        for o in labs:
            by_code[o.primary or ""].append(o)
        for code, obs in by_code.items():
            before = [o for o in obs if o.start and o.start < t0]
            after = [o for o in obs if o.start and o.start > t0]
            if not before or not after:
                continue
            tb = max(o.start for o in before if o.start)
            ta = min(o.start for o in after if o.start)
            vb = {_value(o) for o in before if o.start == tb}
            va = {_value(o) for o in after if o.start == ta}
            if len(vb) == 1 and len(va) == 1 and va.pop() > vb.pop():  # type: ignore[operator]
                answer.add(code)
        measured_after = frozenset(o.primary for o in labs if o.primary and o.start and o.start > t0)
        yield Candidate(p.id, (d,), frozenset(answer), (("all_labs_after", measured_after),), (d,))


def r1(p: Patient) -> Iterable[Candidate]:
    meds = p.of("MedicationRequest")
    for c in sorted(_codes(p.of("Condition"))):
        dx = _first_dx(p, c)
        if dx is None:
            continue
        docs = {
            prov
            for e in dx[1]
            if e in p.events
            for prov in p.events[e].performers
            if prov.startswith("Practitioner/")
        }
        answer = _codes(m for m in meds if docs & set(m.performers))
        at_dx = _codes(p.during(dx[1], "MedicationRequest"))
        yield Candidate(p.id, (c,), answer, (("meds_at_diagnosis_encounter", at_dx),), (c,))


def r2(p: Patient) -> Iterable[Candidate]:
    procs = p.of("Procedure")
    for d in sorted(_codes(p.of("MedicationRequest"))):
        starts = [m.start for m in p.of("MedicationRequest") if m.primary == d and m.start]
        if not starts:
            continue
        t0 = min(starts)
        answer = frozenset(c for pr in procs if pr.start and pr.start > t0 for c in _for(p, pr))
        every = frozenset(c for pr in procs for c in _for(p, pr))
        yield Candidate(p.id, (d,), answer, (("reasons_of_all_procedures", every),), (d,))


def r3(p: Patient) -> Iterable[Candidate]:
    for c in sorted(_codes(p.of("Condition"))):
        dx = _first_dx(p, c)
        if dx is None:
            continue
        reports = p.during(dx[1], "DiagnosticReport")
        answer = _codes(
            p.events[o]
            for r in reports
            for o in p.results.get(r.id, [])
            if o in p.events and _is_lab(p.events[o])
        )
        at = _codes(o for o in p.during(dx[1], "Observation") if _is_lab(o))
        yield Candidate(p.id, (c,), answer, (("all_labs_at_encounter", at),), (c,))


def d1(p: Patient) -> Iterable[Candidate]:
    encs = sorted((e for e in p.of("Encounter") if e.start), key=lambda e: (e.start, e.id))
    for e in encs:
        yield Candidate(p.id, (e.id,), _codes(p.during([e.id], "MedicationRequest")), (), ())


def d2(p: Patient) -> Iterable[Candidate]:
    for t in sorted(_codes(p.of("Encounter"))):
        typed = [e.id for e in p.of("Encounter") if e.primary == t]
        yield Candidate(p.id, (t,), _codes(p.during(typed, "Condition")), (), (t,))


def d3(p: Patient) -> Iterable[Candidate]:
    orgs = sorted({o for e in p.of("Encounter") for o in e.service_providers})
    for org in orgs:
        encs = [e.id for e in p.of("Encounter") if org in e.service_providers]
        yield Candidate(p.id, (org,), _codes(p.during(encs, "Immunization")), (), ())


TEMPLATES: dict[str, tuple[str, Callable[[Patient], Iterable[Candidate]] | None]] = {
    "T01": ("Medications prescribed at encounters whose stated reason was {condition}", t01),
    "T02": ("Lab tests at the first encounter after the one where {condition} was first diagnosed", t02),
    "T03": ("Medications prescribed for {A} after {B} was first diagnosed", t03),
    "T04": ("Results in diagnostic reports from encounters where {drug} was prescribed", t04),
    "T05": ("Findings documented as present in medigraph-injected notes at encounters for {reason}", None),
    "T06": ("Vaccines given at encounters after {condition} was first diagnosed", t06),
    "T07": ("Care plans addressing conditions {drug} was prescribed for", t07),
    "T08": ("Procedures for conditions first diagnosed during a {Encounter.type} encounter", t08),
    "T09": (
        "Lab tests with a higher value at the first measurement after {drug} was first prescribed "
        "than at the last before",
        t09,
    ),
    "T10": (
        "Findings explicitly denied in medigraph-injected notes written after {condition} was first "
        "diagnosed",
        None,
    ),
    "R1": ("Medications prescribed by the practitioner who diagnosed {condition}", r1),
    "R2": ("Reasons for procedures done after the first {drug} prescription", r2),
    "R3": ("Lab tests in reports from the encounter where {condition} was diagnosed", r3),
    "D1": ("Medications at the last encounter before a date", d1),
    "D2": ("Conditions recorded during encounters of a given Encounter.type", d2),
    "D3": ("Immunizations at a patient's encounters with a given organization", d3),
}


def _displays(index: RawIndex) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """code -> displays and display -> codes over every Coding in the cohort (S22)."""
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
    return by_code, by_display


def feasibility(bundles: list[dict[str, Any]]) -> dict[str, Any]:
    """Candidate counts per template (gold answer size 1-15, unambiguous displays, discriminative)."""
    index = RawIndex(bundles)
    gold = gold_facts(bundles, index=index)
    pats = _patients(gold, index)
    by_code, by_display = _displays(index)

    def ambiguous(code: str) -> bool:
        shown = by_code.get(code, set())
        return len(shown) != 1 or len(by_display[next(iter(shown))]) != 1

    out: dict[str, Any] = {}
    for tid, (question, fn) in TEMPLATES.items():
        if fn is None:
            out[tid] = {"question": question, "status": "needs injected note facts (M5); not counted yet"}
            continue
        cands = [c for pid in sorted(pats) for c in fn(pats[pid])]
        sized = [c for c in cands if ANSWER_MIN <= len(c.answer) <= ANSWER_MAX]
        clear = [c for c in sized if not any(ambiguous(x) for x in c.display_params)]
        disc = [c for c in clear if all(c.answer != s for _, s in c.shortcuts)]
        out[tid] = {
            "question": question,
            "shortcuts": [name for name, _ in cands[0].shortcuts] if cands else [],
            "candidates_all": len(cands),
            "answer_size_ok": len(sized),
            "candidates": len(clear),
            "patients": len({c.patient for c in clear}),
            "median_answer_size": median(len(c.answer) for c in clear) if clear else None,
            "discriminative": len(disc) if cands and cands[0].shortcuts else None,
            "discriminative_patients": len({c.patient for c in disc})
            if cands and cands[0].shortcuts
            else None,
        }
    return {
        "data_label": "synthetic",
        "about": (
            "Question-template feasibility from raw FHIR only (gold facts, never the graph). "
            f"candidates: (patient, params) pairs with a gold answer of {ANSWER_MIN}-{ANSWER_MAX} primary "
            "codes and no ambiguous display (docs/eval-spec.md S22); discriminative: the answer differs "
            "from every listed shortcut. Early counts for choosing templates in M6, not questions. "
            "Synthetic Synthea data."
        ),
        "templates": out,
    }
