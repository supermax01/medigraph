"""Question templates for the structured suite (docs/questions.md; docs/IMPLEMENTATION.md 4.4, D9-D26).

Gold side (D12): this module reads raw FHIR only through ``medigraph.gold.raw`` and
``medigraph.gold.facts`` and imports nothing else from medigraph. Each template has:

* its wording (displays are quoted, never codes: D10) and typed parameters;
* a candidate enumerator over one patient's record;
* an answer function giving each answer item (a primary ``system_uri|code``, D9) with the ids of the
  resources behind it (the evidence);
* 2-3 shortcut functions (D26): "drop the time filter", "the event's own time instead of the
  encounter time" (or the reverse), and one template-specific near miss. A question is discriminative
  only when its gold answer differs from every shortcut answer;
* the step count of its canonical Cypher (D25: traversals and temporal joins), and the hops of that
  Cypher's pattern (for the dev-template path check, D20). Both are declared here because gold may
  not import the Cypher side; ``tests/test_suite.py`` parses ``medigraph.cypher.templates`` and
  checks that they match.

Time rules are docs/eval-spec.md S17-S21: UTC instants, "after" strictly later, "first diagnosis"
the earliest Condition start (onset, else recordedDate) for that primary code, "next encounter"
every encounter at the next distinct start, "for X" matched at code level. Negated and
entered-in-error records never answer anything. All data this runs on in the repo is synthetic.

The note templates T05 and T10 (suite v2, M6b) and the note reserves R7 and R8 are entries of
``TEMPLATES`` with ``needs_notes=True``; suite v1 uses only the others (``STRUCTURED``). Their gold
comes from the injector's seeds (``data/eval/gold/notes_seeds.jsonl``, checked against the raw note
bundles by ``medigraph.gold.notes``) plus the raw encounters, conditions and DocumentReferences:
``records(bundles, seeds=...)`` attaches each injected note's seeds to the patient's record. It never
runs the extractor and never reads the graph.
"""

from __future__ import annotations

import itertools
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from .facts import gold_facts
from .notes import note_gold
from .raw import GoldShapeError, RawIndex, as_list

LAB = "laboratory"
Answer = dict[str, set[str]]  # primary system_uri|code -> ids of the resources behind it
Params = tuple[str, ...]

# Parameter kinds. A question can quote a concept display or a date. The graph has no names for
# providers (docs/IMPLEMENTATION.md, repo facts; provider names were dropped as gold-plating), so a
# template whose parameter is an organization cannot be asked in words a system could resolve.
QUOTABLE_KINDS = frozenset({"condition", "drug", "procedure", "encounter_type", "date"})


# ---- one patient's record, from gold facts -------------------------------------------------------
@dataclass
class Ev:
    """One event: its primary-first codes, start (S16), encounters, reasons and performers."""

    id: str
    label: str
    res: dict[str, Any]
    start: datetime | None = None
    codes: tuple[str, ...] = ()
    encounters: list[str] = field(default_factory=list)
    reason_refs: list[str] = field(default_factory=list)
    reason_codes: list[str] = field(default_factory=list)  # every coding of every reasonCode
    reason_primary: list[str] = field(default_factory=list)  # first coding of each reasonCode
    performers: list[str] = field(default_factory=list)
    negated: bool = False

    @property
    def primary(self) -> str | None:
        return self.codes[0] if self.codes else None

    @property
    def is_lab(self) -> bool:
        return any(
            isinstance(c, dict) and c.get("code") == LAB
            for cc in as_list(self.res.get("category"))
            if isinstance(cc, dict)
            for c in as_list(cc.get("coding"))
        )

    @property
    def value(self) -> float | None:
        vq = self.res.get("valueQuantity")
        v = vq.get("value") if isinstance(vq, dict) else None
        return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None


@dataclass(frozen=True)
class NoteFact:
    """One injected note fact (a seed, docs/eval-spec.md N2): its concept and assertion."""

    seed_id: str
    concept: str  # system_uri|code
    assertion: str  # present | negated
    bucket: str  # display | synonym | held_out (not used by any answer; kept for reports)


@dataclass
class Record:
    """A patient's non-negated events, plus every event in the cohort for looking up encounters.

    "The patient's encounters" (next encounter, last encounter before a date, typed encounters) are
    the patient's own non-negated Encounters. An event's encounter (via DURING) is used as it is,
    whatever its status (docs/questions.md, "Common rules").

    ``notes`` maps each of the patient's medigraph-injected notes (a ``DocumentReference`` tagged
    ``injected-note-fact``) to its seeds; it is empty unless ``records`` was given seeds (suite v2).
    """

    id: str
    events: dict[str, Ev]
    world: dict[str, Ev]  # every in-scope event in the cohort, negated ones included
    results: dict[str, list[str]]  # DiagnosticReport id -> the patient's Observation ids
    names: dict[str, str]  # Organization id -> name (only for the organization template D3)
    notes: dict[str, list[NoteFact]] = field(default_factory=dict)  # injected note id -> its seeds
    _by_label: dict[str, list[Ev]] = field(default_factory=dict, repr=False)

    def of(self, label: str) -> list[Ev]:
        """The patient's events with this label, by id (a fresh list each call)."""
        if not self._by_label:
            for e in sorted(self.events.values(), key=lambda e: e.id):
                self._by_label.setdefault(e.label, []).append(e)
        return list(self._by_label.get(label, ()))

    def during(self, encounters: Iterable[str], label: str) -> list[Ev]:
        encs = set(encounters)
        return [e for e in self.of(label) if encs & set(e.encounters)]

    def start_of(self, event_id: str) -> datetime | None:
        e = self.world.get(event_id)
        return e.start if e is not None else None

    def type_of(self, event_id: str) -> str | None:
        e = self.world.get(event_id)
        return e.primary if e is not None else None


def records(
    bundles: list[dict[str, Any]],
    *,
    index: RawIndex | None = None,
    seeds: list[dict[str, Any]] | None = None,
) -> dict[str, Record]:
    """Every patient's record, keyed by ``Patient/<id>``.

    With ``seeds`` (the rows of ``notes_seeds.jsonl``), every seed is first checked against the raw
    injected notes in ``bundles`` (``medigraph.gold.notes.note_gold``: the note exists and is tagged,
    same patient, encounter and date, the span slices to the surface), then attached to its note in
    the patient's ``Record.notes``. A seed whose note is not one of that patient's records is refused.
    """
    index = index if index is not None else RawIndex(bundles)
    gold = gold_facts(bundles, index=index)
    world: dict[str, Ev] = {}
    owner: dict[str, str] = {}
    negated: set[str] = set()
    patients: set[str] = set()
    for f in sorted(gold.facts):
        if f.type == "EVENT" and f.dst not in ("Patient", "Practitioner", "Organization"):
            item = index.get(f.src)
            assert item is not None
            world[f.src] = Ev(f.src, f.dst, item.res, codes=tuple(gold.codes.get(f.src, ())))
        elif f.type == "EVENT" and f.dst == "Patient":
            patients.add(f.src)
        elif f.type == "PATIENT_LINK":
            owner[f.dst] = f.src
            if f.qual == "negated":
                negated.add(f.dst)
    for f in sorted(gold.facts):
        ev = world.get(f.src)
        if ev is None:
            continue
        if f.type == "START_TIME":
            ev.start = datetime.fromisoformat(f.dst)
        elif f.type == "DURING":
            ev.encounters.append(f.dst)
        elif f.type == "REASON":
            (ev.reason_refs if f.qual == "ref" else ev.reason_codes).append(f.dst)
        elif f.type == "PERFORMED_BY":
            ev.performers.append(f.dst)
    for ev in world.values():
        ev.negated = ev.id in negated
        for cc in as_list(ev.res.get("reasonCode")):
            coding = cc.get("coding") if isinstance(cc, dict) else None
            first = coding[0] if isinstance(coding, list) and coding else None
            if isinstance(first, dict) and first.get("system") and first.get("code"):
                ev.reason_primary.append(f"{first['system']}|{first['code']}")
    names = {
        item.node_id: str(item.res["name"])
        for item in index
        if item.rtype == "Organization" and isinstance(item.res.get("name"), str)
    }
    out = {pid: Record(pid, {}, world, defaultdict(list), names) for pid in sorted(patients)}
    for eid, pid in owner.items():
        if eid in world and eid not in negated and pid in out:
            out[pid].events[eid] = world[eid]
    for f in sorted(gold.facts):
        if f.type == "RESULT_OF":
            pid = owner.get(f.src)
            if pid in out and f.src in out[pid].events:
                out[pid].results[f.dst].append(f.src)
    if seeds is not None:
        for s in note_gold(bundles, seeds).seeds:
            rec = out.get(s["patient"])
            note = rec.events.get(s["note"]) if rec is not None else None
            if rec is None or note is None or note.label != "Note":
                raise GoldShapeError(f"seed {s['seed_id']}: {s['note']} is not a note of {s['patient']}")
            rec.notes.setdefault(s["note"], []).append(
                NoteFact(s["seed_id"], s["concept"], s["assertion"], s["bucket"])
            )
    return out


# ---- shared rules (docs/eval-spec.md S18-S21) ----------------------------------------------------
def collect(evs: Iterable[Ev]) -> Answer:
    """Each event's primary code, with the event ids behind it."""
    out: Answer = defaultdict(set)
    for e in evs:
        if e.primary:
            out[e.primary].add(e.id)
    return dict(out)


def codes(evs: Iterable[Ev]) -> frozenset[str]:
    return frozenset(e.primary for e in evs if e.primary)


def first_dx(rec: Record, code: str) -> tuple[datetime, list[Ev]] | None:
    """S19: the earliest start over the patient's Conditions with this primary code, and those Conditions."""
    conds = [c for c in rec.of("Condition") if c.primary == code and c.start is not None]
    if not conds:
        return None
    t0 = min(c.start for c in conds if c.start is not None)
    return t0, [c for c in conds if c.start == t0]


def encounters_of(evs: Iterable[Ev]) -> set[str]:
    return {e for ev in evs for e in ev.encounters}


def is_for(rec: Record, ev: Ev) -> set[str]:
    """S21: the codes an event is for: any reasonCode coding, or the primary code of a reason target."""
    out = set(ev.reason_codes)
    for ref in ev.reason_refs:
        target = rec.world.get(ref)
        if target is not None and target.primary:
            out.add(target.primary)
    return out


def reason_answer(rec: Record, ev: Ev) -> set[str]:
    """An event's reasons as answer items: each reason target's primary code, each reasonCode's first
    coding."""
    out = set(ev.reason_primary)
    for ref in ev.reason_refs:
        target = rec.world.get(ref)
        if target is not None and target.primary:
            out.add(target.primary)
    return out


def first_start(rec: Record, label: str, code: str) -> datetime | None:
    starts = [e.start for e in rec.of(label) if e.primary == code and e.start is not None]
    return min(starts) if starts else None


def primaries(rec: Record, label: str) -> list[str]:
    return sorted(codes(rec.of(label)))


def _day(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=UTC)


def last_encounters_before(rec: Record, day: str) -> list[Ev]:
    """The patient's encounters at the latest start strictly before ``day`` 00:00 UTC (ties all kept)."""
    bound = _day(day)
    encs = [e for e in rec.of("Encounter") if e.start is not None and e.start < bound]
    if not encs:
        return []
    t = max(e.start for e in encs if e.start is not None)
    return [e for e in encs if e.start == t]


# ---- template definitions ------------------------------------------------------------------------
@dataclass(frozen=True)
class Param:
    name: str
    kind: str  # condition | drug | encounter_type | date | organization


@dataclass(frozen=True)
class Hop:
    """One relationship pattern of the canonical Cypher: ``(src:SrcLabel)-[:TYPE]->(dst:DstLabel)``.

    Variable names are the Cypher's own (after ``collect``/``UNWIND`` aliases are merged); a label of
    ``*`` means the variable has none. Hops from the Patient node (the scoping edges) are left out.
    """

    src: str
    src_label: str
    type: str
    dst: str
    dst_label: str


def hop(src: str, type_: str, dst: str) -> Hop:
    s, _, sl = src.partition(":")
    d, _, dl = dst.partition(":")
    return Hop(s, sl or "*", type_, d, dl or "*")


Shortcut = Callable[["Record", Params], frozenset[str]]


@dataclass(frozen=True)
class Template:
    id: str
    role: str  # test | reserve | dev | dev-reserve
    wording: str  # str.format text; concept parameters are quoted by the caller
    params: tuple[Param, ...]
    traversals: int  # D25, as counted on the canonical Cypher
    temporal_joins: int
    hops: tuple[Hop, ...]
    candidates: Callable[[Record], Iterable[Params]]
    answer: Callable[[Record, Params], Answer]
    shortcuts: tuple[tuple[str, Shortcut], ...] = ()
    semantics: str = ""
    needs_notes: bool = False

    @property
    def steps(self) -> int:
        return self.traversals + self.temporal_joins

    @property
    def meets_d25(self) -> bool:
        """D25: at least 3 steps, at least 2 of them traversals."""
        return self.steps >= 3 and self.traversals >= 2

    @property
    def quotable(self) -> bool:
        return all(p.kind in QUOTABLE_KINDS for p in self.params)


# T01 ----------------------------------------------------------------------------------------------
def _stated_reasons(rec: Record, enc: Ev) -> set[str]:
    return is_for(rec, enc)


def t01_candidates(rec: Record) -> Iterator[Params]:
    reasons = {c for e in rec.of("Encounter") for c in _stated_reasons(rec, e)}
    for c in sorted(reasons):
        yield (c,)


def _t01_encs(rec: Record, c: str) -> list[str]:
    return [e.id for e in rec.of("Encounter") if c in _stated_reasons(rec, e)]


def t01_answer(rec: Record, p: Params) -> Answer:
    return collect(rec.during(_t01_encs(rec, p[0]), "MedicationRequest"))


def t01_own_reason(rec: Record, p: Params) -> frozenset[str]:
    return codes(m for m in rec.of("MedicationRequest") if p[0] in is_for(rec, m))


def t01_meds_at_diagnosis_encounters(rec: Record, p: Params) -> frozenset[str]:
    dx_encs = encounters_of(c for c in rec.of("Condition") if c.primary == p[0])
    return codes(rec.during(dx_encs, "MedicationRequest"))


# T02 ----------------------------------------------------------------------------------------------
def _t02_t0(rec: Record, c: str) -> tuple[datetime, set[str]] | None:
    """The first diagnosis encounters of ``c`` and the earliest of their starts."""
    dx = first_dx(rec, c)
    if dx is None:
        return None
    encs = encounters_of(dx[1])
    starts = [s for s in (rec.start_of(e) for e in encs) if s is not None]
    return (min(starts), encs) if starts else None


def _labs(evs: Iterable[Ev]) -> list[Ev]:
    return [o for o in evs if o.is_lab]


def t02_candidates(rec: Record) -> Iterator[Params]:
    for c in primaries(rec, "Condition"):
        got = _t02_t0(rec, c)
        if got is not None and any(e.start and e.start > got[0] for e in rec.of("Encounter")):
            yield (c,)


def _t02_next(rec: Record, t0: datetime) -> list[str]:
    later = sorted({e.start for e in rec.of("Encounter") if e.start and e.start > t0})
    return [e.id for e in rec.of("Encounter") if later and e.start == later[0]]


def t02_answer(rec: Record, p: Params) -> Answer:
    got = _t02_t0(rec, p[0])
    if got is None:
        return {}
    return collect(_labs(rec.during(_t02_next(rec, got[0]), "Observation")))


def t02_any_later_encounter(rec: Record, p: Params) -> frozenset[str]:
    got = _t02_t0(rec, p[0])
    if got is None:
        return frozenset()
    later = [e.id for e in rec.of("Encounter") if e.start and e.start > got[0]]
    return codes(_labs(rec.during(later, "Observation")))


def t02_own_time(rec: Record, p: Params) -> frozenset[str]:
    got = _t02_t0(rec, p[0])
    if got is None:
        return frozenset()
    labs = [o for o in _labs(rec.of("Observation")) if o.start and o.start > got[0]]
    if not labs:
        return frozenset()
    t = min(o.start for o in labs if o.start)
    return codes(o for o in labs if o.start == t)


def t02_labs_at_diagnosis(rec: Record, p: Params) -> frozenset[str]:
    got = _t02_t0(rec, p[0])
    return codes(_labs(rec.during(got[1], "Observation"))) if got else frozenset()


# T03 ----------------------------------------------------------------------------------------------
def t03_candidates(rec: Record) -> Iterator[Params]:
    meds = rec.of("MedicationRequest")
    targets = sorted({c for m in meds for c in is_for(rec, m)})
    for b in primaries(rec, "Condition"):
        if first_dx(rec, b) is None:
            continue
        for a in targets:
            if a != b:
                yield (a, b)


def _meds_for(rec: Record, a: str) -> list[Ev]:
    return [m for m in rec.of("MedicationRequest") if a in is_for(rec, m)]


def t03_answer(rec: Record, p: Params) -> Answer:
    dx = first_dx(rec, p[1])
    if dx is None:
        return {}
    return collect(m for m in _meds_for(rec, p[0]) if m.start and m.start > dx[0])


def t03_no_time_filter(rec: Record, p: Params) -> frozenset[str]:
    return codes(_meds_for(rec, p[0]))


def t03_ignore_reason(rec: Record, p: Params) -> frozenset[str]:
    """Template-specific: every medication prescribed after the first diagnosis of B, whatever it was for."""
    dx = first_dx(rec, p[1])
    if dx is None:
        return frozenset()
    return codes(m for m in rec.of("MedicationRequest") if m.start and m.start > dx[0])


# T04 ----------------------------------------------------------------------------------------------
def _drug_encounters(rec: Record, d: str) -> set[str]:
    return encounters_of(m for m in rec.of("MedicationRequest") if m.primary == d)


def t04_candidates(rec: Record) -> Iterator[Params]:
    for d in primaries(rec, "MedicationRequest"):
        yield (d,)


def t04_answer(rec: Record, p: Params) -> Answer:
    reports = rec.during(_drug_encounters(rec, p[0]), "DiagnosticReport")
    return collect(rec.events[o] for r in reports for o in rec.results.get(r.id, []))


def t04_all_observations(rec: Record, p: Params) -> frozenset[str]:
    return codes(rec.during(_drug_encounters(rec, p[0]), "Observation"))


def t04_report_codes(rec: Record, p: Params) -> frozenset[str]:
    return codes(rec.during(_drug_encounters(rec, p[0]), "DiagnosticReport"))


# T05 and T10 (suite v2: injected note facts, docs/eval-spec.md N1-N4) ------------------------------
def note_findings(rec: Record, notes: Iterable[str], assertion: str | None) -> Answer:
    """The seed concepts of these injected notes with this assertion (any, for None), with the note ids
    behind each. A concept seeded twice in one note set (present once, negated once) is an answer of
    both assertions: "documented as present" means present somewhere, "denied" means denied somewhere."""
    out: Answer = defaultdict(set)
    for nid in notes:
        for f in rec.notes.get(nid, ()):
            if assertion is None or f.assertion == assertion:
                out[f.concept].add(nid)
    return dict(out)


def _reason_notes(rec: Record, c: str) -> list[str]:
    """The patient's injected notes DURING an encounter whose stated reason is ``c`` (S21, as T01)."""
    encs = set(_t01_encs(rec, c))
    return [n for n in sorted(rec.notes) if encs & set(rec.events[n].encounters)]


def t05_answer(rec: Record, p: Params) -> Answer:
    return note_findings(rec, _reason_notes(rec, p[0]), "present")


def t05_all_affirmed_findings(rec: Record, p: Params) -> frozenset[str]:
    """The plan's shortcut: every present finding in any of the patient's injected notes."""
    return frozenset(note_findings(rec, rec.notes, "present"))


def t05_ignore_assertion(rec: Record, p: Params) -> frozenset[str]:
    """Template-specific: every finding in those notes, negated ones included."""
    return frozenset(note_findings(rec, _reason_notes(rec, p[0]), None))


def _notes_after(rec: Record, t0: datetime) -> list[str]:
    """The patient's injected notes written strictly after ``t0`` (a note's time is its ``date``, S16)."""
    return [n for n in sorted(rec.notes) if (s := rec.events[n].start) is not None and s > t0]


def t10_answer(rec: Record, p: Params) -> Answer:
    dx = first_dx(rec, p[0])
    return note_findings(rec, _notes_after(rec, dx[0]), "negated") if dx else {}


def t10_all_denied_findings(rec: Record, p: Params) -> frozenset[str]:
    """The plan's shortcut (D26 "drop the time filter"): every denied finding in any injected note."""
    return frozenset(note_findings(rec, rec.notes, "negated"))


def t10_ignore_assertion(rec: Record, p: Params) -> frozenset[str]:
    """Template-specific: every finding in the notes written after the first diagnosis, present ones
    included."""
    dx = first_dx(rec, p[0])
    return frozenset(note_findings(rec, _notes_after(rec, dx[0]), None)) if dx else frozenset()


# R7 and R8: note reserves, written after T05 and T10 failed the selection rules and before their own
# counts were computed (docs/questions.md, suite v2). They are the other two cells of T05's and T10's
# anchor x assertion grid: T05's anchor with T10's assertion (R7), T10's anchor with T05's (R8), with the
# same two kinds of shortcut.
def r7_answer(rec: Record, p: Params) -> Answer:
    return note_findings(rec, _reason_notes(rec, p[0]), "negated")


def r7_ignore_assertion(rec: Record, p: Params) -> frozenset[str]:
    return frozenset(note_findings(rec, _reason_notes(rec, p[0]), None))


def r8_answer(rec: Record, p: Params) -> Answer:
    dx = first_dx(rec, p[0])
    return note_findings(rec, _notes_after(rec, dx[0]), "present") if dx else {}


# T06 ----------------------------------------------------------------------------------------------
def t06_candidates(rec: Record) -> Iterator[Params]:
    for c in primaries(rec, "Condition"):
        if first_dx(rec, c) is not None:
            yield (c,)


def t06_answer(rec: Record, p: Params) -> Answer:
    dx = first_dx(rec, p[0])
    if dx is None:
        return {}
    return collect(
        i
        for i in rec.of("Immunization")
        if any((s := rec.start_of(e)) is not None and s > dx[0] for e in i.encounters)
    )


def t06_no_time_filter(rec: Record, p: Params) -> frozenset[str]:
    return codes(rec.of("Immunization"))


def t06_own_time(rec: Record, p: Params) -> frozenset[str]:
    dx = first_dx(rec, p[0])
    return codes(i for i in rec.of("Immunization") if dx and i.start and i.start > dx[0])


# T07 ----------------------------------------------------------------------------------------------
def _drug_targets(rec: Record, d: str) -> set[str]:
    return {c for m in rec.of("MedicationRequest") if m.primary == d for c in is_for(rec, m)}


def t07_candidates(rec: Record) -> Iterator[Params]:
    for d in primaries(rec, "MedicationRequest"):
        yield (d,)


def t07_answer(rec: Record, p: Params) -> Answer:
    conds = _drug_targets(rec, p[0])
    return collect(cp for cp in rec.of("CarePlan") if is_for(rec, cp) & conds)


def t07_all_care_plans(rec: Record, p: Params) -> frozenset[str]:
    return codes(rec.of("CarePlan"))


def t07_care_plans_at_prescribing_encounters(rec: Record, p: Params) -> frozenset[str]:
    return codes(rec.during(_drug_encounters(rec, p[0]), "CarePlan"))


# T08 ----------------------------------------------------------------------------------------------
def t08_candidates(rec: Record) -> Iterator[Params]:
    for t in primaries(rec, "Encounter"):
        yield (t,)


def _t08_first(rec: Record, t: str) -> tuple[set[str], set[str]]:
    """Codes first diagnosed during a ``t`` encounter, and those diagnosis encounters."""
    conds: set[str] = set()
    encs: set[str] = set()
    for c in primaries(rec, "Condition"):
        dx = first_dx(rec, c)
        if dx is None:
            continue
        typed = {e for e in encounters_of(dx[1]) if rec.type_of(e) == t}
        if typed:
            conds.add(c)
            encs |= typed
    return conds, encs


def _procedures_for(rec: Record, conds: set[str]) -> list[Ev]:
    return [pr for pr in rec.of("Procedure") if is_for(rec, pr) & conds]


def t08_answer(rec: Record, p: Params) -> Answer:
    return collect(_procedures_for(rec, _t08_first(rec, p[0])[0]))


def t08_procedures_during_those_encounters(rec: Record, p: Params) -> frozenset[str]:
    return codes(rec.during(_t08_first(rec, p[0])[1], "Procedure"))


def t08_no_time_filter(rec: Record, p: Params) -> frozenset[str]:
    conds = {
        c.primary
        for c in rec.of("Condition")
        if c.primary and any(rec.type_of(e) == p[0] for e in c.encounters)
    }
    return codes(_procedures_for(rec, conds))


# T09 ----------------------------------------------------------------------------------------------
def _numeric_labs(rec: Record) -> dict[str, list[Ev]]:
    by_code: dict[str, list[Ev]] = defaultdict(list)
    for o in rec.of("Observation"):
        if o.is_lab and o.start is not None and o.value is not None and o.primary:
            by_code[o.primary].append(o)
    return by_code


def t09_candidates(rec: Record) -> Iterator[Params]:
    for d in primaries(rec, "MedicationRequest"):
        if first_start(rec, "MedicationRequest", d) is not None:
            yield (d,)


def t09_answer(rec: Record, p: Params) -> Answer:
    t0 = first_start(rec, "MedicationRequest", p[0])
    if t0 is None:
        return {}
    out: Answer = {}
    for code, obs in sorted(_numeric_labs(rec).items()):
        before = [o for o in obs if o.start and o.start < t0]
        after = [o for o in obs if o.start and o.start > t0]
        if not before or not after:
            continue
        tb = max(o.start for o in before if o.start)
        ta = min(o.start for o in after if o.start)
        at_b = [o for o in before if o.start == tb]
        at_a = [o for o in after if o.start == ta]
        vb, va = {o.value for o in at_b}, {o.value for o in at_a}
        if len(vb) == 1 and len(va) == 1 and next(iter(va)) > next(iter(vb)):  # type: ignore[operator]
            out[code] = {o.id for o in at_b + at_a}
    return out


def t09_all_labs_after(rec: Record, p: Params) -> frozenset[str]:
    t0 = first_start(rec, "MedicationRequest", p[0])
    return frozenset(
        code for code, obs in _numeric_labs(rec).items() if t0 and any(o.start and o.start > t0 for o in obs)
    )


def t09_any_rise(rec: Record, p: Params) -> frozenset[str]:
    t0 = first_start(rec, "MedicationRequest", p[0])
    out = set()
    for code, obs in _numeric_labs(rec).items():
        vb = [o.value for o in obs if t0 and o.start and o.start < t0 and o.value is not None]
        va = [o.value for o in obs if t0 and o.start and o.start > t0 and o.value is not None]
        if vb and va and max(va) > min(vb):
            out.add(code)
    return frozenset(out)


# R1 -----------------------------------------------------------------------------------------------
def condition_candidates(rec: Record) -> Iterator[Params]:
    for c in primaries(rec, "Condition"):
        yield (c,)


def _practitioners(rec: Record, encs: Iterable[str]) -> set[str]:
    out: set[str] = set()
    for e in encs:
        ev = rec.world.get(e)
        if ev is not None:
            out |= {x for x in ev.performers if x.startswith("Practitioner/")}
    return out


def _diagnosis_encounters(rec: Record, c: str) -> set[str]:
    """The encounters every Condition with this primary code is DURING (no "first": R1 and R3 wording)."""
    return encounters_of(x for x in rec.of("Condition") if x.primary == c)


def r1_answer(rec: Record, p: Params) -> Answer:
    docs = _practitioners(rec, _diagnosis_encounters(rec, p[0]))
    return collect(m for m in rec.of("MedicationRequest") if docs & set(m.performers))


def r1_meds_at_diagnosis_encounters(rec: Record, p: Params) -> frozenset[str]:
    return codes(rec.during(_diagnosis_encounters(rec, p[0]), "MedicationRequest"))


def r1_meds_for_condition(rec: Record, p: Params) -> frozenset[str]:
    return codes(_meds_for(rec, p[0]))


# R2 -----------------------------------------------------------------------------------------------
def r2_answer(rec: Record, p: Params) -> Answer:
    t0 = first_start(rec, "MedicationRequest", p[0])
    out: Answer = defaultdict(set)
    for pr in rec.of("Procedure"):
        if t0 and pr.start and pr.start > t0:
            for c in reason_answer(rec, pr):
                out[c].add(pr.id)
    return dict(out)


def r2_no_time_filter(rec: Record, p: Params) -> frozenset[str]:
    return frozenset(c for pr in rec.of("Procedure") for c in reason_answer(rec, pr))


def r2_drug_reasons(rec: Record, p: Params) -> frozenset[str]:
    return frozenset(
        c for m in rec.of("MedicationRequest") if m.primary == p[0] for c in reason_answer(rec, m)
    )


# R3 -----------------------------------------------------------------------------------------------
def _report_labs(rec: Record, encs: Iterable[str]) -> list[Ev]:
    reports = rec.during(encs, "DiagnosticReport")
    return _labs(rec.events[o] for r in reports for o in rec.results.get(r.id, []))


def r3_answer(rec: Record, p: Params) -> Answer:
    return collect(_report_labs(rec, _diagnosis_encounters(rec, p[0])))


def r3_all_labs_at_encounters(rec: Record, p: Params) -> frozenset[str]:
    return codes(_labs(rec.during(_diagnosis_encounters(rec, p[0]), "Observation")))


def r3_report_codes(rec: Record, p: Params) -> frozenset[str]:
    return codes(rec.during(_diagnosis_encounters(rec, p[0]), "DiagnosticReport"))


# R4 -----------------------------------------------------------------------------------------------
def r4_candidates(rec: Record) -> Iterator[Params]:
    for c in primaries(rec, "Procedure"):
        yield (c,)


def _procs(rec: Record, code: str) -> list[Ev]:
    return [pr for pr in rec.of("Procedure") if pr.primary == code]


def r4_answer(rec: Record, p: Params) -> Answer:
    return collect(rec.during(encounters_of(_procs(rec, p[0])), "MedicationRequest"))


def r4_meds_for_procedure_reasons(rec: Record, p: Params) -> frozenset[str]:
    reasons = {c for pr in _procs(rec, p[0]) for c in is_for(rec, pr)}
    return codes(m for m in rec.of("MedicationRequest") if is_for(rec, m) & reasons)


def r4_meds_at_any_procedure_encounter(rec: Record, p: Params) -> frozenset[str]:
    return codes(rec.during(encounters_of(rec.of("Procedure")), "MedicationRequest"))


# R5 -----------------------------------------------------------------------------------------------
def r5_answer(rec: Record, p: Params) -> Answer:
    return collect(_procedures_for(rec, _drug_targets(rec, p[0])))


def r5_procedures_at_prescribing_encounters(rec: Record, p: Params) -> frozenset[str]:
    return codes(rec.during(_drug_encounters(rec, p[0]), "Procedure"))


def r5_procedures_for_any_condition(rec: Record, p: Params) -> frozenset[str]:
    return codes(pr for pr in rec.of("Procedure") if is_for(rec, pr))


# R6 -----------------------------------------------------------------------------------------------
def _typed_conditions(rec: Record, t: str) -> set[str]:
    return {
        c.primary for c in rec.of("Condition") if c.primary and any(rec.type_of(e) == t for e in c.encounters)
    }


def r6_answer(rec: Record, p: Params) -> Answer:
    conds = _typed_conditions(rec, p[0])
    return collect(m for m in rec.of("MedicationRequest") if is_for(rec, m) & conds)


def r6_meds_during_those_encounters(rec: Record, p: Params) -> frozenset[str]:
    encs = {e for c in rec.of("Condition") for e in c.encounters if rec.type_of(e) == p[0]}
    return codes(rec.during(encs, "MedicationRequest"))


def r6_meds_for_any_condition(rec: Record, p: Params) -> frozenset[str]:
    return codes(m for m in rec.of("MedicationRequest") if is_for(rec, m))


# dev templates ------------------------------------------------------------------------------------
def _days_after_encounters(rec: Record) -> Iterator[Params]:
    """The day after each distinct encounter start date (UTC), so that encounter is the last one before it."""
    days = sorted(
        {(e.start + timedelta(days=1)).strftime("%Y-%m-%d") for e in rec.of("Encounter") if e.start}
    )
    for day in days:
        yield (day,)


def d1_answer(rec: Record, p: Params) -> Answer:
    return collect(rec.during([e.id for e in last_encounters_before(rec, p[0])], "MedicationRequest"))


def _typed(rec: Record, t: str) -> list[str]:
    return [e.id for e in rec.of("Encounter") if e.primary == t]


def d2_answer(rec: Record, p: Params) -> Answer:
    return collect(rec.during(_typed(rec, p[0]), "Condition"))


def d3_candidates(rec: Record) -> Iterator[Params]:
    orgs = {x for e in rec.of("Encounter") for x in e.performers if x.startswith("Organization/")}
    for org in sorted(orgs):
        yield (org,)


def d3_answer(rec: Record, p: Params) -> Answer:
    encs = [e.id for e in rec.of("Encounter") if p[0] in e.performers]
    return collect(rec.during(encs, "Immunization"))


def d4_answer(rec: Record, p: Params) -> Answer:
    return collect(rec.during(_typed(rec, p[0]), "CarePlan"))


def d5_answer(rec: Record, p: Params) -> Answer:
    return collect(rec.during([e.id for e in last_encounters_before(rec, p[0])], "Immunization"))


def d6_answer(rec: Record, p: Params) -> Answer:
    return collect(rec.during([e.id for e in last_encounters_before(rec, p[0])], "Procedure"))


# ---- the table -----------------------------------------------------------------------------------
C, D, ET = Param("condition", "condition"), Param("drug", "drug"), Param("encounter_type", "encounter_type")
DAY = Param("date", "date")
CONCEPT = "Concept"


def _templates() -> dict[str, Template]:
    t: list[Template] = [
        Template(
            "T01",
            "test",
            'Which medications were prescribed at encounters whose stated reason was "{condition}"?',
            (C,),
            2,
            0,
            (
                hop("e:Encounter", "REASON", "x"),
                hop("x", "CODED_AS*0..1", "kc:Concept"),
                hop("m:MedicationRequest", "DURING", "e:Encounter"),
                hop("m:MedicationRequest", "CODED_AS", "a:Concept"),
            ),
            t01_candidates,
            t01_answer,
            (
                ("own_reason", t01_own_reason),
                ("meds_at_diagnosis_encounters", t01_meds_at_diagnosis_encounters),
            ),
            "Encounters whose reasonCode (or reasonReference target) has the condition code; the primary "
            "codes of MedicationRequests DURING those encounters.",
        ),
        Template(
            "T02",
            "test",
            'Which lab tests were done at the first encounter after the one where "{condition}" was first '
            "diagnosed?",
            (C,),
            3,
            3,
            (
                hop("c:Condition", "CODED_AS", "kc:Concept"),
                hop("c:Condition", "DURING", "e0:Encounter"),
                hop("o:Observation", "DURING", "e1:Encounter"),
                hop("o:Observation", "CODED_AS", "a:Concept"),
            ),
            t02_candidates,
            t02_answer,
            (
                ("any_later_encounter", t02_any_later_encounter),
                ("own_time", t02_own_time),
                ("labs_at_diagnosis", t02_labs_at_diagnosis),
            ),
            "First diagnosis (S19) of the condition; t0 = the earliest start of the encounters those first "
            "Conditions are DURING; the next encounters (S20: the patient's encounters at the next distinct "
            "start after t0); laboratory Observations DURING them.",
        ),
        Template(
            "T03",
            "test",
            'Which medications were prescribed for "{a}" after "{b}" was first diagnosed?',
            (Param("a", "condition"), Param("b", "condition")),
            2,
            1,
            (
                hop("c:Condition", "CODED_AS", "kb:Concept"),
                hop("m:MedicationRequest", "REASON", "x"),
                hop("x", "CODED_AS*0..1", "ka:Concept"),
                hop("m:MedicationRequest", "CODED_AS", "ans:Concept"),
            ),
            t03_candidates,
            t03_answer,
            (("no_time_filter", t03_no_time_filter), ("ignore_reason", t03_ignore_reason)),
            "MedicationRequests for A (S21) whose own start is strictly after the first diagnosis of B.",
        ),
        Template(
            "T04",
            "test",
            'Which results appear in diagnostic reports from encounters where "{drug}" was prescribed?',
            (D,),
            4,
            0,
            (
                hop("m:MedicationRequest", "CODED_AS", "kd:Concept"),
                hop("m:MedicationRequest", "DURING", "e:Encounter"),
                hop("r:DiagnosticReport", "DURING", "e:Encounter"),
                hop("o:Observation", "RESULT_OF", "r:DiagnosticReport"),
                hop("o:Observation", "CODED_AS", "a:Concept"),
            ),
            t04_candidates,
            t04_answer,
            (("all_observations", t04_all_observations), ("report_codes", t04_report_codes)),
            "Encounters of the MedicationRequests with the drug code; the patient's DiagnosticReports DURING "
            "them; the Observations in those reports' result (RESULT_OF).",
        ),
        Template(
            "T05",
            "test",
            "Which findings or medications were documented as present in medigraph-injected notes at "
            'encounters for "{reason}"?',
            (Param("reason", "condition"),),
            3,
            0,
            (
                hop("e:Encounter", "REASON", "x"),
                hop("x", "CODED_AS*0..1", "kc:Concept"),
                hop("n:Note", "DURING", "e:Encounter"),
                hop("mn:Mention", "MENTIONED_IN", "n:Note"),
                hop("mn:Mention", "REFERS_TO", "a:Concept"),
            ),
            t01_candidates,
            t05_answer,
            (
                ("all_affirmed_findings", t05_all_affirmed_findings),
                ("ignore_assertion", t05_ignore_assertion),
            ),
            "Encounters whose reasonCode (or reasonReference target) has the reason code (S21, as T01); the "
            "medigraph-injected notes DURING them; the concepts of their seeds with assertion present.",
            needs_notes=True,
        ),
        Template(
            "T06",
            "test",
            'Which vaccines were given at encounters after "{condition}" was first diagnosed?',
            (C,),
            2,
            1,
            (
                hop("c:Condition", "CODED_AS", "kc:Concept"),
                hop("i:Immunization", "DURING", "e:Encounter"),
                hop("i:Immunization", "CODED_AS", "a:Concept"),
            ),
            t06_candidates,
            t06_answer,
            (("no_time_filter", t06_no_time_filter), ("own_time", t06_own_time)),
            "Immunizations DURING an encounter whose start is strictly after the first diagnosis.",
        ),
        Template(
            "T07",
            "test",
            'Which care plans address conditions that "{drug}" was prescribed for?',
            (D,),
            3,
            0,
            (
                hop("m:MedicationRequest", "CODED_AS", "kd:Concept"),
                hop("m:MedicationRequest", "REASON", "x"),
                hop("x", "CODED_AS*0..1", "k:Concept"),
                hop("cp:CarePlan", "REASON", "y"),
                hop("y", "CODED_AS*0..1", "k:Concept"),
                hop("cp:CarePlan", "CODED_AS", "a:Concept"),
            ),
            t07_candidates,
            t07_answer,
            (
                ("all_care_plans", t07_all_care_plans),
                ("care_plans_at_prescribing_encounters", t07_care_plans_at_prescribing_encounters),
            ),
            "The condition codes the drug's MedicationRequests are for (S21); CarePlans whose addresses "
            "are for one of them; the CarePlans' SNOMED codes (us-core category dropped on both sides, S14).",
        ),
        Template(
            "T08",
            "test",
            "Which procedures were done for conditions first diagnosed during a "
            '"{encounter_type}" encounter?',
            (ET,),
            5,
            1,
            (
                hop("c:Condition", "DURING", "e:Encounter"),
                hop("e:Encounter", "CODED_AS", "kt:Concept"),
                hop("c:Condition", "CODED_AS", "k:Concept"),
                hop("c2:Condition", "CODED_AS", "k:Concept"),
                hop("pr:Procedure", "REASON", "y"),
                hop("y", "CODED_AS*0..1", "k:Concept"),
                hop("pr:Procedure", "CODED_AS", "a:Concept"),
            ),
            t08_candidates,
            t08_answer,
            (
                ("procedures_during_those_encounters", t08_procedures_during_those_encounters),
                ("no_time_filter", t08_no_time_filter),
            ),
            "Condition codes whose first diagnosis (S19) is DURING an encounter with that Encounter.type "
            "primary code (SNOMED display, not Encounter.class); Procedures for one of those codes (S21).",
        ),
        Template(
            "T09",
            "test",
            'Which lab tests had a higher value at the first measurement after "{drug}" was first prescribed '
            "than at the last measurement before?",
            (D,),
            2,
            4,
            (
                hop("m:MedicationRequest", "CODED_AS", "kd:Concept"),
                hop("ob:Observation", "CODED_AS", "k:Concept"),
                hop("oa:Observation", "CODED_AS", "k:Concept"),
            ),
            t09_candidates,
            t09_answer,
            (("all_labs_after", t09_all_labs_after), ("any_rise", t09_any_rise)),
            "t0 = the earliest MedicationRequest start with the drug code. Per lab code (laboratory "
            "Observations with a numeric valueQuantity), the measurements at the last time strictly before "
            "t0 and at the first time strictly after it; the code is an answer when each time has one "
            "distinct value and the later value is higher.",
        ),
        Template(
            "T10",
            "test",
            "Which findings or medications were explicitly denied in medigraph-injected notes written "
            'after "{condition}" was first diagnosed?',
            (C,),
            2,
            1,
            (
                hop("c:Condition", "CODED_AS", "kc:Concept"),
                hop("mn:Mention", "MENTIONED_IN", "n:Note"),
                hop("mn:Mention", "REFERS_TO", "a:Concept"),
            ),
            t06_candidates,
            t10_answer,
            (
                ("all_denied_findings", t10_all_denied_findings),
                ("ignore_assertion", t10_ignore_assertion),
            ),
            "First diagnosis (S19) of the condition; the medigraph-injected notes whose date (S16) is "
            "strictly after it; the concepts of their seeds with assertion negated.",
            needs_notes=True,
        ),
        Template(
            "R1",
            "reserve",
            'Which medications were prescribed by a practitioner who diagnosed "{condition}"?',
            (C,),
            4,
            0,
            (
                hop("c:Condition", "CODED_AS", "kc:Concept"),
                hop("c:Condition", "DURING", "e:Encounter"),
                hop("e:Encounter", "PERFORMED_BY", "doc:Practitioner"),
                hop("m:MedicationRequest", "PERFORMED_BY", "doc:Practitioner"),
                hop("m:MedicationRequest", "CODED_AS", "a:Concept"),
            ),
            condition_candidates,
            r1_answer,
            (
                ("meds_at_diagnosis_encounters", r1_meds_at_diagnosis_encounters),
                ("meds_for_condition", r1_meds_for_condition),
            ),
            "Practitioners on the encounters (Encounter.participant.individual) where any Condition with "
            "the code was recorded; MedicationRequests, at any time, with one of them as a performer "
            "(requester).",
        ),
        Template(
            "R2",
            "reserve",
            'What were the reasons for procedures done after "{drug}" was first prescribed?',
            (D,),
            2,
            1,
            (
                hop("m:MedicationRequest", "CODED_AS", "kd:Concept"),
                hop("pr:Procedure", "REASON", "x"),
                hop("x", "CODED_AS*0..1", "a:Concept"),
            ),
            t09_candidates,
            r2_answer,
            (("no_time_filter", r2_no_time_filter), ("drug_reasons", r2_drug_reasons)),
            "Procedures whose own start is strictly after the first MedicationRequest with the drug code; "
            "their reasons (each reason target's primary code, each reasonCode's first coding).",
        ),
        Template(
            "R3",
            "reserve",
            'Which lab tests appear in diagnostic reports from encounters where "{condition}" was diagnosed?',
            (C,),
            4,
            0,
            (
                hop("c:Condition", "CODED_AS", "kc:Concept"),
                hop("c:Condition", "DURING", "e:Encounter"),
                hop("r:DiagnosticReport", "DURING", "e:Encounter"),
                hop("o:Observation", "RESULT_OF", "r:DiagnosticReport"),
                hop("o:Observation", "CODED_AS", "a:Concept"),
            ),
            condition_candidates,
            r3_answer,
            (("all_labs_at_encounters", r3_all_labs_at_encounters), ("report_codes", r3_report_codes)),
            "The patient's DiagnosticReports DURING the encounters where any Condition with the code was "
            "recorded; the laboratory Observations in their result.",
        ),
        Template(
            "R4",
            "reserve",
            'Which medications were prescribed at encounters where "{procedure}" was performed?',
            (Param("procedure", "procedure"),),
            3,
            0,
            (
                hop("pr:Procedure", "CODED_AS", "kp:Concept"),
                hop("pr:Procedure", "DURING", "e:Encounter"),
                hop("m:MedicationRequest", "DURING", "e:Encounter"),
                hop("m:MedicationRequest", "CODED_AS", "a:Concept"),
            ),
            r4_candidates,
            r4_answer,
            (
                ("meds_for_procedure_reasons", r4_meds_for_procedure_reasons),
                ("meds_at_any_procedure_encounter", r4_meds_at_any_procedure_encounter),
            ),
            "The encounters of the patient's Procedures with that code; MedicationRequests DURING them.",
        ),
        Template(
            "R5",
            "reserve",
            'Which procedures were done for conditions that "{drug}" was prescribed for?',
            (D,),
            3,
            0,
            (
                hop("m:MedicationRequest", "CODED_AS", "kd:Concept"),
                hop("m:MedicationRequest", "REASON", "x"),
                hop("x", "CODED_AS*0..1", "k:Concept"),
                hop("pr:Procedure", "REASON", "y"),
                hop("y", "CODED_AS*0..1", "k:Concept"),
                hop("pr:Procedure", "CODED_AS", "a:Concept"),
            ),
            t07_candidates,
            r5_answer,
            (
                ("procedures_at_prescribing_encounters", r5_procedures_at_prescribing_encounters),
                ("procedures_for_any_condition", r5_procedures_for_any_condition),
            ),
            "The condition codes the drug's MedicationRequests are for (S21); Procedures for one of them.",
        ),
        Template(
            "R6",
            "reserve",
            "Which medications were prescribed for conditions diagnosed during "
            '"{encounter_type}" encounters?',
            (ET,),
            4,
            0,
            (
                hop("c:Condition", "DURING", "e:Encounter"),
                hop("e:Encounter", "CODED_AS", "kt:Concept"),
                hop("c:Condition", "CODED_AS", "k:Concept"),
                hop("m:MedicationRequest", "REASON", "y"),
                hop("y", "CODED_AS*0..1", "k:Concept"),
                hop("m:MedicationRequest", "CODED_AS", "a:Concept"),
            ),
            t08_candidates,
            r6_answer,
            (
                ("meds_during_those_encounters", r6_meds_during_those_encounters),
                ("meds_for_any_condition", r6_meds_for_any_condition),
            ),
            "Condition codes recorded DURING an encounter with that Encounter.type primary code; "
            "MedicationRequests for one of them (S21).",
        ),
        Template(
            "R7",
            "reserve",
            "Which findings or medications were explicitly denied in medigraph-injected notes at "
            'encounters for "{reason}"?',
            (Param("reason", "condition"),),
            3,
            0,
            (
                hop("e:Encounter", "REASON", "x"),
                hop("x", "CODED_AS*0..1", "kc:Concept"),
                hop("n:Note", "DURING", "e:Encounter"),
                hop("mn:Mention", "MENTIONED_IN", "n:Note"),
                hop("mn:Mention", "REFERS_TO", "a:Concept"),
            ),
            t01_candidates,
            r7_answer,
            (
                ("all_denied_findings", t10_all_denied_findings),
                ("ignore_assertion", r7_ignore_assertion),
            ),
            "Encounters whose reasonCode (or reasonReference target) has the reason code (S21, as T01); the "
            "medigraph-injected notes DURING them; the concepts of their seeds with assertion negated.",
            needs_notes=True,
        ),
        Template(
            "R8",
            "reserve",
            "Which findings or medications were documented as present in medigraph-injected notes written "
            'after "{condition}" was first diagnosed?',
            (C,),
            2,
            1,
            (
                hop("c:Condition", "CODED_AS", "kc:Concept"),
                hop("mn:Mention", "MENTIONED_IN", "n:Note"),
                hop("mn:Mention", "REFERS_TO", "a:Concept"),
            ),
            t06_candidates,
            r8_answer,
            (
                ("all_affirmed_findings", t05_all_affirmed_findings),
                ("ignore_assertion", t10_ignore_assertion),
            ),
            "First diagnosis (S19) of the condition; the medigraph-injected notes whose date (S16) is "
            "strictly after it; the concepts of their seeds with assertion present.",
            needs_notes=True,
        ),
        Template(
            "D1",
            "dev",
            "Which medications were prescribed at the last encounter before {date}?",
            (DAY,),
            1,
            1,
            (
                hop("m:MedicationRequest", "DURING", "e1:Encounter"),
                hop("m:MedicationRequest", "CODED_AS", "a:Concept"),
            ),
            _days_after_encounters,
            d1_answer,
            semantics="The patient's encounters at the latest start strictly before the date (00:00 UTC); "
            "MedicationRequests DURING them.",
        ),
        Template(
            "D2",
            "dev",
            'Which conditions were recorded during "{encounter_type}" encounters?',
            (ET,),
            2,
            0,
            (
                hop("e:Encounter", "CODED_AS", "kt:Concept"),
                hop("c:Condition", "DURING", "e:Encounter"),
                hop("c:Condition", "CODED_AS", "a:Concept"),
            ),
            t08_candidates,
            d2_answer,
            semantics="Conditions DURING the patient's encounters with that Encounter.type primary code.",
        ),
        Template(
            "D3",
            "dev",
            'Which vaccines were given at encounters with "{organization}"?',
            (Param("organization", "organization"),),
            2,
            0,
            (
                hop("e:Encounter", "PERFORMED_BY", "org:Organization"),
                hop("i:Immunization", "DURING", "e:Encounter"),
                hop("i:Immunization", "CODED_AS", "a:Concept"),
            ),
            d3_candidates,
            d3_answer,
            semantics="Immunizations DURING the patient's encounters whose serviceProvider is the "
            "organization. The graph has no organization names, so a system cannot resolve the name.",
        ),
        Template(
            "D4",
            "dev-reserve",
            'Which care plans were started during "{encounter_type}" encounters?',
            (ET,),
            2,
            0,
            (
                hop("e:Encounter", "CODED_AS", "kt:Concept"),
                hop("cp:CarePlan", "DURING", "e:Encounter"),
                hop("cp:CarePlan", "CODED_AS", "a:Concept"),
            ),
            t08_candidates,
            d4_answer,
            semantics="CarePlans DURING the patient's encounters with that Encounter.type primary code.",
        ),
        Template(
            "D5",
            "dev-reserve",
            "Which vaccines were given at the last encounter before {date}?",
            (DAY,),
            1,
            1,
            (
                hop("i:Immunization", "DURING", "e1:Encounter"),
                hop("i:Immunization", "CODED_AS", "a:Concept"),
            ),
            _days_after_encounters,
            d5_answer,
            semantics="The patient's encounters at the latest start strictly before the date (00:00 UTC); "
            "Immunizations DURING them.",
        ),
        Template(
            "D6",
            "dev-reserve",
            "Which procedures were done at the last encounter before {date}?",
            (DAY,),
            1,
            1,
            (
                hop("pr:Procedure", "DURING", "e1:Encounter"),
                hop("pr:Procedure", "CODED_AS", "a:Concept"),
            ),
            _days_after_encounters,
            d6_answer,
            semantics="The patient's encounters at the latest start strictly before the date (00:00 UTC); "
            "Procedures DURING them.",
        ),
    ]
    return {x.id: x for x in t}


TEMPLATES: dict[str, Template] = _templates()
PLANNED_TEST = ("T01", "T02", "T03", "T04", "T06", "T07", "T08", "T09")  # suite v1 (structured)
PLANNED_TEST_V2 = ("T05", "T10")  # suite v2 (note facts, M6b)
NOTE_RESERVES = ("R7", "R8")  # the plan names no note reserves; added when T05 and T10 failed
STRUCTURED: dict[str, Template] = {k: v for k, v in TEMPLATES.items() if not v.needs_notes}  # suite v1
RESERVES = ("R1", "R2", "R3")  # the plan's reserves
EXTRA_RESERVES = ("R4", "R5", "R6")  # added when five planned templates failed (docs/questions.md)
PLANNED_DEV = ("D1", "D2", "D3")
DEV_RESERVES = ("D4", "D5", "D6")


def text_for(template: Template, displays: dict[str, str]) -> str:
    """The question text: concept parameters quoted with their display (D10), dates as YYYY-MM-DD."""
    return template.wording.format(**displays)


# ---- the dev-template path check (D20) -----------------------------------------------------------
PATH_RUN = 3  # D25's minimum step count: no dev example may show a whole test-sized run of hops


def walks(hops: Iterable[Hop], length: int = PATH_RUN) -> set[tuple[str, ...]]:
    """Every edge-simple walk of ``length`` hops through the pattern, as label/type sequences.

    A walk reads ``Label, >TYPE or <TYPE, Label, ...``; it and its reverse count as one walk (the
    smaller of the two is kept).
    """
    hs = list(hops)
    labels = {}
    for h in hs:
        labels[h.src] = h.src_label if h.src_label != "*" else labels.get(h.src, "*")
        labels[h.dst] = h.dst_label if h.dst_label != "*" else labels.get(h.dst, "*")
    adj: dict[str, list[tuple[int, str, str]]] = defaultdict(list)  # var -> (hop index, step, other var)
    for i, h in enumerate(hs):
        adj[h.src].append((i, f">{h.type}", h.dst))
        adj[h.dst].append((i, f"<{h.type}", h.src))
    out: set[tuple[str, ...]] = set()

    def extend(var: str, used: tuple[int, ...], seq: tuple[str, ...]) -> None:
        if len(used) == length:
            rev = _reverse(seq)
            out.add(min(seq, rev))
            return
        for i, step, other in adj[var]:
            if i not in used:
                extend(other, (*used, i), (*seq, step, labels[other]))

    for var in sorted(adj):
        extend(var, (), (labels[var],))
    return out


def _reverse(seq: tuple[str, ...]) -> tuple[str, ...]:
    out: list[str] = []
    for i, x in enumerate(reversed(seq)):
        if i % 2 == 1:  # a step: flip its direction
            out.append(("<" if x[0] == ">" else ">") + x[1:])
        else:
            out.append(x)
    return tuple(out)


def shared_paths(a: Template, b: Template) -> set[tuple[str, ...]]:
    """The runs of PATH_RUN consecutive hops that both templates' canonical Cypher contain."""
    return walks(a.hops) & walks(b.hops)


def pairwise(items: Iterable[str]) -> Iterator[tuple[str, str]]:
    return itertools.combinations(sorted(items), 2)
