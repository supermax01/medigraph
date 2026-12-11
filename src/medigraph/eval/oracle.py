"""Two oracles for the question suite: Python over a :class:`~medigraph.graph.Graph`, and Cypher over Neo4j.

Both are systems in the sense of ``medigraph.eval.runner``: per question they see only the question
text and the patient id. They recognise the template from the wording
(``medigraph.cypher.templates.parse_question``), resolve each quoted display to the one Concept node
that carries it, and compute the answer from the graph. They never read gold or raw FHIR.

The Python oracle is written from the template semantics in docs/questions.md, separately from the
gold code (``medigraph.gold.templates``) and from the canonical Cypher. Like gold, it matches a concept
parameter, a first diagnosis, an encounter type and a reason target on an event's **primary** coding
only (the ``CODED_AS`` edge marked ``primary: true``), a lab on any ``laboratory`` category coding
(``categories``), and a lab value only when it came from ``valueQuantity`` (``value_type``). Answers
name every coding of the answer events; scoring maps secondary codings to the gold item they belong to
(``medigraph.eval.normalize``). Agreement between the three is a consistency check of the graph and of
two implementations by one author (D13): it is a graph construction check, not question answering.

The note templates (suite v2: T05, T10, R7, R8) read the graph built with the injected notes: the
patient's ``Note`` nodes tagged ``injected-note-fact``, the ``Mention`` nodes ``MENTIONED_IN`` them, and
the ``negated`` flag of each Mention's ``REFERS_TO`` edge. Their answers can only hold what the
extractor found, so on note questions agreement with gold (from the injector's seeds) measures the
graph's note extraction too: a fact written in a held-out form has no Mention by design (D17).
All data is synthetic.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ..cypher.templates import TEMPLATES as CYPHER
from ..cypher.templates import CypherTemplate, parse_question
from ..graph import Graph, Kind
from ..timeutil import parse
from .systems import SystemAnswer

EVENT_LABELS = frozenset(
    {"Encounter", "Condition", "Observation", "MedicationRequest", "Procedure", "Immunization",
     "DiagnosticReport", "CarePlan", "AllergyIntolerance", "Note", "MedicationAdministration"}
)  # fmt: skip


class OracleError(ValueError):
    """A question the oracle cannot answer (unknown wording, display not found or ambiguous)."""


# ---- the Python oracle ---------------------------------------------------------------------------
@dataclass
class E:
    id: str
    label: str
    start: datetime | None
    concepts: tuple[str, ...]  # every coding (answers name them all)
    primary: str | None  # the primary coding: the CODED_AS edge marked primary
    during: tuple[str, ...]
    reasons: tuple[str, ...]
    performers: tuple[str, ...]
    categories: tuple[str, ...]
    value: Any
    value_type: str | None


class PatientView:
    """One patient's events in the graph: reached by an asserted, non-negated patient edge."""

    def __init__(self, g: Graph, patient: str) -> None:
        self.g = g
        self.events: dict[str, E] = {}
        for edge in g.out_edges(patient):
            n = g.get(edge.dst)
            if (
                n is None
                or edge.provenance.kind is not Kind.ASSERTED
                or edge.type.startswith("NOT_")
                or n.label not in EVENT_LABELS
                or n.props.get("negated")
                or n.props.get("unresolved")
            ):
                continue
            self.events[n.id] = self._event(n.id)

    def _event(self, node_id: str) -> E:
        g, n = self.g, self.g.node(node_id)
        out = lambda t: tuple(e.dst for e in g.out_edges(node_id, t))  # noqa: E731
        return E(
            node_id,
            n.label,
            parse(n.props.get("effective_start")),
            out("CODED_AS"),
            self.primary_of(node_id),
            out("DURING"),
            out("REASON"),
            out("PERFORMED_BY"),
            tuple(n.props.get("categories") or ()),
            n.props.get("value"),
            n.props.get("value_type"),
        )

    def of(self, label: str) -> list[E]:
        return [e for e in self.events.values() if e.label == label]

    def coded(self, label: str, concept: str) -> list[E]:
        """The patient's events with this label whose primary coding is ``concept``."""
        return [e for e in self.of(label) if e.primary == concept]

    def during(self, encounters: Iterable[str], label: str) -> list[E]:
        encs = set(encounters)
        return [e for e in self.of(label) if encs & set(e.during)]

    def start(self, node_id: str) -> datetime | None:
        n = self.g.get(node_id)
        return parse(n.props.get("effective_start")) if n is not None else None

    def concepts_of(self, node_id: str) -> tuple[str, ...]:
        return tuple(e.dst for e in self.g.out_edges(node_id, "CODED_AS"))

    def primary_of(self, node_id: str) -> str | None:
        """The node's primary coding: the target of its CODED_AS edge marked ``primary``."""
        for e in self.g.out_edges(node_id, "CODED_AS"):
            if e.props.get("primary"):
                return e.dst
        return None

    def for_codes(self, e: E) -> set[str]:
        """Concepts an event is for (S21): a REASON to a Concept (any coding of a reasonCode), or the
        primary coding of a REASON target that is a record."""
        out: set[str] = set()
        for r in e.reasons:
            n = self.g.get(r)
            if n is None:
                continue
            if n.label == "Concept":
                out.add(r)
            elif (k := self.primary_of(r)) is not None:
                out.add(k)
        return out

    def label_of(self, node_id: str) -> str | None:
        n = self.g.get(node_id)
        return n.label if n is not None else None


def _concepts(evs: Iterable[E]) -> set[str]:
    return {c for e in evs for c in e.concepts}


def _lab(e: E) -> bool:
    """A laboratory record: any coding of any category is ``laboratory``."""
    return "laboratory" in e.categories


def _numeric(e: E) -> bool:
    """A numeric value from ``valueQuantity`` (T09); ``valueInteger`` and the rest do not count."""
    v = e.value
    return e.value_type == "Quantity" and isinstance(v, int | float) and not isinstance(v, bool)


def _first(v: PatientView, concept: str) -> tuple[datetime, list[E]] | None:
    conds = [c for c in v.coded("Condition", concept) if c.start is not None]
    if not conds:
        return None
    t = min(c.start for c in conds if c.start is not None)
    return t, [c for c in conds if c.start == t]


def _first_start(v: PatientView, label: str, concept: str) -> datetime | None:
    starts = [e.start for e in v.coded(label, concept) if e.start is not None]
    return min(starts) if starts else None


def py_t01(v: PatientView, p: Mapping[str, Any]) -> set[str]:
    encs = [e.id for e in v.of("Encounter") if p["condition"] in v.for_codes(e)]
    return _concepts(v.during(encs, "MedicationRequest"))


def py_t02(v: PatientView, p: Mapping[str, Any]) -> set[str]:
    got = _first(v, p["condition"])
    if got is None:
        return set()
    starts = [s for s in (v.start(e) for c in got[1] for e in c.during) if s is not None]
    if not starts:
        return set()
    t0 = min(starts)
    later = [e for e in v.of("Encounter") if e.start is not None and e.start > t0]
    if not later:
        return set()
    t1 = min(e.start for e in later if e.start is not None)
    nxt = [e.id for e in later if e.start == t1]
    return _concepts(o for o in v.during(nxt, "Observation") if _lab(o))


def py_t03(v: PatientView, p: Mapping[str, Any]) -> set[str]:
    got = _first(v, p["b"])
    if got is None:
        return set()
    return _concepts(
        m for m in v.of("MedicationRequest") if p["a"] in v.for_codes(m) and m.start and m.start > got[0]
    )


def _drug_encounters(v: PatientView, drug: str) -> set[str]:
    return {e for m in v.coded("MedicationRequest", drug) for e in m.during}


def py_t04(v: PatientView, p: Mapping[str, Any]) -> set[str]:
    reports = {r.id for r in v.during(_drug_encounters(v, p["drug"]), "DiagnosticReport")}
    return _concepts(
        o for o in v.of("Observation") if {e.dst for e in v.g.out_edges(o.id, "RESULT_OF")} & reports
    )


def py_t06(v: PatientView, p: Mapping[str, Any]) -> set[str]:
    got = _first(v, p["condition"])
    if got is None:
        return set()
    return _concepts(
        i for i in v.of("Immunization") if any((s := v.start(e)) is not None and s > got[0] for e in i.during)
    )


def _drug_targets(v: PatientView, drug: str) -> set[str]:
    return {k for m in v.coded("MedicationRequest", drug) for k in v.for_codes(m)}


def py_t07(v: PatientView, p: Mapping[str, Any]) -> set[str]:
    ks = _drug_targets(v, p["drug"])
    return _concepts(cp for cp in v.of("CarePlan") if v.for_codes(cp) & ks)


def py_t08(v: PatientView, p: Mapping[str, Any]) -> set[str]:
    ks: set[str] = set()
    for c in v.of("Condition"):
        if c.primary is None or not any(v.primary_of(e) == p["encounter_type"] for e in c.during):
            continue
        got = _first(v, c.primary)
        if got is not None and c.start == got[0]:
            ks.add(c.primary)
    return _concepts(pr for pr in v.of("Procedure") if v.for_codes(pr) & ks)


def py_t09(v: PatientView, p: Mapping[str, Any]) -> set[str]:
    t0 = _first_start(v, "MedicationRequest", p["drug"])
    if t0 is None:
        return set()
    series: dict[str, list[E]] = defaultdict(list)
    for o in v.of("Observation"):
        if _lab(o) and o.start is not None and _numeric(o) and o.primary is not None:
            series[o.primary].append(o)
    out = set()
    for k, obs in series.items():
        before = [o for o in obs if o.start is not None and o.start < t0]
        after = [o for o in obs if o.start is not None and o.start > t0]
        if not before or not after:
            continue
        tb = max(o.start for o in before if o.start is not None)
        ta = min(o.start for o in after if o.start is not None)
        vb = {o.value for o in before if o.start == tb}
        va = {o.value for o in after if o.start == ta}
        if len(vb) == 1 and len(va) == 1 and next(iter(va)) > next(iter(vb)):
            out.add(k)
    return out


INJECTED_TAG = "https://github.com/supermax01/medigraph/synthetic|injected-note-fact"


def _injected(v: PatientView, notes: Iterable[E]) -> list[E]:
    return [n for n in notes if INJECTED_TAG in (v.g.node(n.id).props.get("tags") or ())]


def _findings(v: PatientView, notes: Iterable[E], *, negated: bool) -> set[str]:
    """The concepts Mentions in these notes refer to, read as denied (``negated``) or present. A Mention's
    negation is read from its REFERS_TO edge (eval-spec N8)."""
    out: set[str] = set()
    for n in notes:
        for m in v.g.in_edges(n.id, "MENTIONED_IN"):
            if v.label_of(m.src) != "Mention":
                continue
            refs = v.g.out_edges(m.src, "REFERS_TO")
            out |= {r.dst for r in refs if bool(r.props.get("negated")) is negated}
    return out


def _reason_notes(v: PatientView, reason: str) -> list[E]:
    encs = [e.id for e in v.of("Encounter") if reason in v.for_codes(e)]
    return _injected(v, v.during(encs, "Note"))


def _notes_after_first_dx(v: PatientView, condition: str) -> list[E]:
    got = _first(v, condition)
    if got is None:
        return []
    return _injected(v, [n for n in v.of("Note") if n.start is not None and n.start > got[0]])


def py_t05(v: PatientView, p: Mapping[str, Any]) -> set[str]:
    return _findings(v, _reason_notes(v, p["reason"]), negated=False)


def py_t10(v: PatientView, p: Mapping[str, Any]) -> set[str]:
    return _findings(v, _notes_after_first_dx(v, p["condition"]), negated=True)


def py_r7(v: PatientView, p: Mapping[str, Any]) -> set[str]:
    return _findings(v, _reason_notes(v, p["reason"]), negated=True)


def py_r8(v: PatientView, p: Mapping[str, Any]) -> set[str]:
    return _findings(v, _notes_after_first_dx(v, p["condition"]), negated=False)


def py_r1(v: PatientView, p: Mapping[str, Any]) -> set[str]:
    encs = {e for c in v.coded("Condition", p["condition"]) for e in c.during}
    docs = {
        e.dst
        for enc in encs
        for e in v.g.out_edges(enc, "PERFORMED_BY")
        if v.label_of(e.dst) == "Practitioner"
    }
    return _concepts(m for m in v.of("MedicationRequest") if docs & set(m.performers))


def py_r2(v: PatientView, p: Mapping[str, Any]) -> set[str]:
    t0 = _first_start(v, "MedicationRequest", p["drug"])
    if t0 is None:
        return set()
    out: set[str] = set()
    for pr in v.of("Procedure"):
        if pr.start is None or pr.start <= t0:
            continue
        for r in pr.reasons:
            out.update([r] if v.label_of(r) == "Concept" else v.concepts_of(r))
    return out


def py_r3(v: PatientView, p: Mapping[str, Any]) -> set[str]:
    encs = {e for c in v.coded("Condition", p["condition"]) for e in c.during}
    reports = {r.id for r in v.during(encs, "DiagnosticReport")}
    return _concepts(
        o
        for o in v.of("Observation")
        if _lab(o) and {e.dst for e in v.g.out_edges(o.id, "RESULT_OF")} & reports
    )


def py_r4(v: PatientView, p: Mapping[str, Any]) -> set[str]:
    encs = {e for pr in v.coded("Procedure", p["procedure"]) for e in pr.during}
    return _concepts(v.during(encs, "MedicationRequest"))


def py_r5(v: PatientView, p: Mapping[str, Any]) -> set[str]:
    ks = _drug_targets(v, p["drug"])
    return _concepts(pr for pr in v.of("Procedure") if v.for_codes(pr) & ks)


def py_r6(v: PatientView, p: Mapping[str, Any]) -> set[str]:
    conds = [c for c in v.of("Condition") if any(v.primary_of(e) == p["encounter_type"] for e in c.during)]
    ks = {c.primary for c in conds if c.primary is not None}
    return _concepts(m for m in v.of("MedicationRequest") if v.for_codes(m) & ks)


def _last_before(v: PatientView, bound: datetime, label: str) -> set[str]:
    encs = [e for e in v.of("Encounter") if e.start is not None and e.start < bound]
    if not encs:
        return set()
    t = max(e.start for e in encs if e.start is not None)
    return _concepts(v.during([e.id for e in encs if e.start == t], label))


def _typed(v: PatientView, concept: str, label: str) -> set[str]:
    return _concepts(v.during([e.id for e in v.coded("Encounter", concept)], label))


PYTHON: dict[str, Callable[[PatientView, Mapping[str, Any]], set[str]]] = {
    "T01": py_t01,
    "T02": py_t02,
    "T03": py_t03,
    "T04": py_t04,
    "T05": py_t05,
    "T06": py_t06,
    "T07": py_t07,
    "T08": py_t08,
    "T09": py_t09,
    "T10": py_t10,
    "R1": py_r1,
    "R2": py_r2,
    "R3": py_r3,
    "R4": py_r4,
    "R5": py_r5,
    "R6": py_r6,
    "R7": py_r7,
    "R8": py_r8,
    "D1": lambda v, p: _last_before(v, p["date"], "MedicationRequest"),
    "D2": lambda v, p: _typed(v, p["encounter_type"], "Condition"),
    "D4": lambda v, p: _typed(v, p["encounter_type"], "CarePlan"),
    "D5": lambda v, p: _last_before(v, p["date"], "Immunization"),
    "D6": lambda v, p: _last_before(v, p["date"], "Procedure"),
}


def _day(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=UTC)


class PythonOracle:
    """Answers suite questions from a Graph in plain Python."""

    name = "oracle-python"

    def __init__(self, g: Graph) -> None:
        self.g = g
        self._displays: dict[str, list[str]] = defaultdict(list)
        for n in g.nodes_by_label("Concept"):
            if isinstance(n.props.get("display"), str):
                self._displays[n.props["display"]].append(n.id)
        self._views: dict[str, PatientView] = {}

    @classmethod
    def from_context(cls, ctx: Any) -> PythonOracle:
        return cls(ctx.graph())

    def graph_sha256(self) -> str:
        return self.g.content_sha256()

    def concept(self, display: str) -> str:
        hits = self._displays.get(display, [])
        if len(hits) != 1:
            raise OracleError(f"{len(hits)} Concept nodes carry the display {display!r}")
        return hits[0]

    def params(self, t: CypherTemplate, shown: Mapping[str, str]) -> dict[str, Any]:
        return {
            name: (_day(shown[name]) if kind == "date" else self.concept(shown[name]))
            for name, kind in t.params
        }

    def concept_text(self, node_id: str) -> str:
        n = self.g.node(node_id)
        return f"{n.props['system_uri']}|{n.props['code']}"

    def answer(self, question: Mapping[str, str]) -> SystemAnswer:
        t, shown = parse_question(question["text"])
        params = self.params(t, shown)
        pid = question["patient"]
        if pid not in self._views:
            if pid not in self.g:
                raise OracleError(f"no patient {pid} in the graph")
            self._views[pid] = PatientView(self.g, pid)
        found = PYTHON[t.id](self._views[pid], params)
        return SystemAnswer(sorted(self.concept_text(c) for c in found), {"template": t.id})

    def close(self) -> None:
        pass


# ---- the Cypher oracle ---------------------------------------------------------------------------
DISPLAY_CYPHER = "MATCH (c:Concept) WHERE c.display = $display RETURN c.id AS id"


class CypherOracle:
    """Answers suite questions with the canonical Cypher on a graph loaded by ``medigraph neo4j load``."""

    name = "oracle-cypher"

    def __init__(self, driver: Any, *, timeout_s: float = 10.0, owns_driver: bool = False) -> None:
        from .. import neo4j_io

        self.driver = driver
        self.timeout_s = timeout_s
        self.owns_driver = owns_driver
        self._io = neo4j_io
        self._concepts: dict[str, str] = {}

    @classmethod
    def from_context(cls, ctx: Any) -> CypherOracle:
        oracle = cls(ctx.neo4j_driver(), owns_driver=True)
        if getattr(ctx, "notes_required", False) and not oracle.has_injected_notes():
            oracle.close()
            from .systems import NOTES_HINT, NotesMissing

            raise NotesMissing(
                f"these questions need the injected notes, but the Neo4j database holds a graph without "
                f"them: {NOTES_HINT}, then `medigraph neo4j load out/cohort_notes.json --wipe`"
            )
        return oracle

    def has_injected_notes(self) -> bool:
        rows = self._io.run_read(
            self.driver,
            "MATCH (n:Note) WHERE $tag IN n.tags RETURN count(n) AS k",
            {"tag": INJECTED_TAG},
            quiet=True,
        )
        return bool(rows and rows[0]["k"])

    def graph_sha256(self) -> str | None:
        rows = self._io.run_read(
            self.driver, "MATCH (m:MedigraphMeta) RETURN m.graph_sha256 AS sha", quiet=True
        )
        return rows[0]["sha"] if len(rows) == 1 else None

    def concept(self, display: str) -> str:
        if display not in self._concepts:
            rows = self._io.run_read(self.driver, DISPLAY_CYPHER, {"display": display}, quiet=True)
            if len(rows) != 1:
                raise OracleError(f"{len(rows)} Concept nodes carry the display {display!r}")
            self._concepts[display] = rows[0]["id"]
        return self._concepts[display]

    def params(self, t: CypherTemplate, shown: Mapping[str, str]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, kind in t.params:
            if kind == "date":
                out["before_ms"] = self._io.to_epoch_ms(shown[name])
            else:
                out[name] = self.concept(shown[name])
        return out

    def run(self, t: CypherTemplate, patient: str, params: Mapping[str, Any]) -> list[str]:
        rows = self._io.run_read(
            self.driver, t.cypher, {"patient": patient, **params}, timeout_s=self.timeout_s, quiet=True
        )
        return sorted({r["answer"] for r in rows})

    def answer(self, question: Mapping[str, str]) -> SystemAnswer:
        t, shown = parse_question(question["text"])
        items = self.run(t, question["patient"], self.params(t, shown))
        return SystemAnswer(items, {"template": t.id})

    def close(self) -> None:
        if self.owns_driver:
            self.driver.close()


assert set(PYTHON) == set(CYPHER), sorted(set(PYTHON) ^ set(CYPHER))
