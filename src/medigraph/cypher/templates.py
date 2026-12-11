"""Canonical Cypher per question template, and the question wordings to recognise them by.

System side of the evaluation (docs/questions.md): this module never imports ``medigraph.gold``. The
Cypher oracle (``medigraph.eval.oracle.CypherOracle``) parses a question's text with ``parse_question``,
resolves each quoted display to a Concept node, and runs the template's Cypher on a graph loaded by
``medigraph neo4j load``. Times are compared on ``start_ms`` (UTC epoch milliseconds, D14); negated
events are left out by scoping every event to the patient through its positive patient edge
(``PRESCRIBED``, never ``NOT_PRESCRIBED``).

Concept parameters, first diagnoses, encounter types and reason targets are matched on an event's
**primary** coding only: the ``CODED_AS`` edge the converter marks ``{primary: true}`` (D9; gold does the
same, eval-spec S19 and S21). A REASON edge straight to a Concept (a ``reasonCode``) matches on any
coding, as S21 says. A lab is an Observation with ``laboratory`` among its ``categories`` (any category
coding), and T09 compares only values that came from ``valueQuantity`` (``value_type = 'Quantity'``).

Every query returns ``RETURN DISTINCT <concept>.system_uri + '|' + <concept>.code AS answer`` over all
codings of the answer events (T09: the primary coding). Scoring counts a secondary coding of an answer
event as the gold item that event is evidence for, and maps other secondary codings through the
suite's coding map (D9, ``medigraph.eval.normalize``); a secondary coding of an event that is not
behind any gold item still counts as a false positive. ``medigraph.eval.multihop`` counts each query's
steps (D25); the counts must equal the declared counts on the gold side, and the step table in
docs/questions.md must equal both (tests/test_suite.py, tests/test_m6a_review.py).

Templates whose parameter cannot be named in words the graph can resolve have no entry (D3: the graph
has no organization names).

The note templates (suite v2: T05, T10 and the note reserves R7, R8) read the graph built with the
injected notes (``medigraph build data/cohort data/cohort/notes``): the patient's ``Note`` nodes tagged
``injected-note-fact``, the ``Mention`` nodes ``MENTIONED_IN`` them, and each Mention's ``REFERS_TO``
edge to a Concept, whose ``negated`` flag says whether the finding was documented as present or denied
(eval-spec N8 reads negation from that edge). They answer with the REFERS_TO concepts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

ANSWER = "RETURN DISTINCT {v}.system_uri + '|' + {v}.code AS answer"
PRIMARY = "CODED_AS {primary: true}"  # the edge to an event's primary coding
REASON_FOR = "-[:REASON]->({x})-[:CODED_AS*0..1 {{primary: true}}]->"  # a reasonCode, or a target's primary
LAB = "'laboratory' IN {v}.categories"
INJECTED = "'https://github.com/supermax01/medigraph/synthetic|injected-note-fact' IN {v}.tags"
QUANTITY = "{v}.value_type = 'Quantity' AND {v}.value IS :: INTEGER | FLOAT AND {v}.value IS NOT NULL"


@dataclass(frozen=True)
class CypherTemplate:
    id: str
    wording: str  # the question text with {name} for each parameter; concept parameters are quoted
    params: tuple[tuple[str, str], ...]  # (name, kind): condition | drug | procedure | encounter_type | date
    cypher: str

    @property
    def pattern(self) -> re.Pattern[str]:
        text = re.escape(self.wording)
        for name, kind in self.params:
            slot = re.escape("{" + name + "}")
            group = rf"(?P<{name}>\d{{4}}-\d{{2}}-\d{{2}})" if kind == "date" else rf'(?P<{name}>[^"]+)'
            text = text.replace(slot, group)
        return re.compile(text)


def _q(*lines: str, answer: str = "a") -> str:
    return "\n".join([*lines, ANSWER.format(v=answer)])


C = (("condition", "condition"),)
D = (("drug", "drug"),)
ET = (("encounter_type", "encounter_type"),)
DAY = (("date", "date"),)
PATIENT = "(p:Patient {id: $patient})"
DRUG = f"MATCH {PATIENT}-[:PRESCRIBED]->(m:MedicationRequest)-[:{PRIMARY}]->(kd:Concept {{id: $drug}})"
CONDITION = f"MATCH {PATIENT}-[:HAS_CONDITION]->(c:Condition)-[:{PRIMARY}]->(kc:Concept {{id: $condition}})"

FIRST_DX = (  # the patient's first diagnosis of $condition (S19): the Conditions at the earliest start
    CONDITION,
    "WHERE c.start_ms IS NOT NULL",
    "WITH p, collect(c) AS cs, min(c.start_ms) AS t_dx",
    "UNWIND cs AS c",
    "WITH p, c, t_dx",
    "WHERE c.start_ms = t_dx",
)


def _note_findings(negated: bool) -> tuple[str, ...]:
    """The REFERS_TO concepts of the Mentions in note ``n``, present (False) or denied (True)."""
    return (
        "MATCH (mn:Mention)-[:MENTIONED_IN]->(n)",
        "MATCH (mn)-[r:REFERS_TO]->(a:Concept)",
        f"WHERE r.negated = {'true' if negated else 'false'}",
    )


def _reason_notes(negated: bool) -> str:  # T05 (present) and R7 (denied)
    return _q(
        f"MATCH {PATIENT}-[:HAS_ENCOUNTER]->(e:Encounter){REASON_FOR.format(x='x')}"
        "(kc:Concept {id: $reason})",
        "MATCH (p)-[:HAS_NOTE]->(n:Note)-[:DURING]->(e)",
        f"WHERE {INJECTED.format(v='n')}",
        *_note_findings(negated),
    )


def _notes_after_first_dx(negated: bool) -> str:  # T10 (denied) and R8 (present)
    return _q(
        CONDITION,
        "WITH p, min(c.start_ms) AS t_dx",
        "MATCH (p)-[:HAS_NOTE]->(n:Note)",
        f"WHERE n.start_ms > t_dx AND {INJECTED.format(v='n')}",
        *_note_findings(negated),
    )


def _last_before(label: str, edge: str, var: str) -> str:
    return _q(
        f"MATCH {PATIENT}-[:HAS_ENCOUNTER]->(e:Encounter)",
        "WHERE e.start_ms < $before_ms",
        "WITH p, max(e.start_ms) AS t_last",
        "MATCH (p)-[:HAS_ENCOUNTER]->(e1:Encounter)",
        "WHERE e1.start_ms = t_last",
        f"MATCH (p)-[:{edge}]->({var}:{label})-[:DURING]->(e1)",
        f"MATCH ({var})-[:CODED_AS]->(a:Concept)",
    )


def _typed(label: str, edge: str, var: str) -> str:
    return _q(
        f"MATCH {PATIENT}-[:HAS_ENCOUNTER]->(e:Encounter)-[:{PRIMARY}]->(kt:Concept {{id: $encounter_type}})",
        f"MATCH (p)-[:{edge}]->({var}:{label})-[:DURING]->(e)",
        f"MATCH ({var})-[:CODED_AS]->(a:Concept)",
    )


TEMPLATES: dict[str, CypherTemplate] = {
    t.id: t
    for t in (
        CypherTemplate(
            "T01",
            'Which medications were prescribed at encounters whose stated reason was "{condition}"?',
            C,
            _q(
                f"MATCH {PATIENT}-[:HAS_ENCOUNTER]->(e:Encounter){REASON_FOR.format(x='x')}"
                "(kc:Concept {id: $condition})",
                "MATCH (p)-[:PRESCRIBED]->(m:MedicationRequest)-[:DURING]->(e)",
                "MATCH (m)-[:CODED_AS]->(a:Concept)",
            ),
        ),
        CypherTemplate(
            "T02",
            'Which lab tests were done at the first encounter after the one where "{condition}" was first '
            "diagnosed?",
            C,
            _q(
                *FIRST_DX,
                "MATCH (c)-[:DURING]->(e0:Encounter)",
                "WHERE e0.start_ms IS NOT NULL",
                "WITH p, min(e0.start_ms) AS t0",
                "MATCH (p)-[:HAS_ENCOUNTER]->(e1:Encounter)",
                "WHERE e1.start_ms > t0",
                "WITH p, collect(e1) AS later, min(e1.start_ms) AS t1",
                "UNWIND later AS e1",
                "WITH p, e1, t1",
                "WHERE e1.start_ms = t1",
                "MATCH (p)-[:HAS_FINDING]->(o:Observation)-[:DURING]->(e1)",
                f"WHERE {LAB.format(v='o')}",
                "MATCH (o)-[:CODED_AS]->(a:Concept)",
            ),
        ),
        CypherTemplate(
            "T03",
            'Which medications were prescribed for "{a}" after "{b}" was first diagnosed?',
            (("a", "condition"), ("b", "condition")),
            _q(
                f"MATCH {PATIENT}-[:HAS_CONDITION]->(c:Condition)-[:{PRIMARY}]->(kb:Concept {{id: $b}})",
                "WITH p, min(c.start_ms) AS t_dx",
                f"MATCH (p)-[:PRESCRIBED]->(m:MedicationRequest){REASON_FOR.format(x='x')}"
                "(ka:Concept {id: $a})",
                "WHERE m.start_ms > t_dx",
                "MATCH (m)-[:CODED_AS]->(ans:Concept)",
                answer="ans",
            ),
        ),
        CypherTemplate(
            "T04",
            'Which results appear in diagnostic reports from encounters where "{drug}" was prescribed?',
            D,
            _q(
                DRUG,
                "MATCH (m)-[:DURING]->(e:Encounter)<-[:DURING]-(r:DiagnosticReport)<-[:HAS_REPORT]-(p)",
                "MATCH (p)-[:HAS_FINDING]->(o:Observation)-[:RESULT_OF]->(r)",
                "MATCH (o)-[:CODED_AS]->(a:Concept)",
            ),
        ),
        CypherTemplate(
            "T05",
            "Which findings or medications were documented as present in medigraph-injected notes at "
            'encounters for "{reason}"?',
            (("reason", "condition"),),
            _reason_notes(negated=False),
        ),
        CypherTemplate(
            "T06",
            'Which vaccines were given at encounters after "{condition}" was first diagnosed?',
            C,
            _q(
                CONDITION,
                "WITH p, min(c.start_ms) AS t_dx",
                "MATCH (p)-[:RECEIVED]->(i:Immunization)-[:DURING]->(e:Encounter)",
                "WHERE e.start_ms > t_dx",
                "MATCH (i)-[:CODED_AS]->(a:Concept)",
            ),
        ),
        CypherTemplate(
            "T07",
            'Which care plans address conditions that "{drug}" was prescribed for?',
            D,
            _q(
                DRUG,
                f"MATCH (m){REASON_FOR.format(x='x')}(k:Concept)",
                f"MATCH (p)-[:HAS_CAREPLAN]->(cp:CarePlan){REASON_FOR.format(x='y')}(k)",
                "MATCH (cp)-[:CODED_AS]->(a:Concept)",
            ),
        ),
        CypherTemplate(
            "T08",
            "Which procedures were done for conditions first diagnosed during a "
            '"{encounter_type}" encounter?',
            ET,
            _q(
                f"MATCH {PATIENT}-[:HAS_CONDITION]->(c:Condition)-[:DURING]->(e:Encounter)"
                f"-[:{PRIMARY}]->(kt:Concept {{id: $encounter_type}})",
                f"MATCH (c)-[:{PRIMARY}]->(k:Concept)",
                f"MATCH (p)-[:HAS_CONDITION]->(c2:Condition)-[:{PRIMARY}]->(k)",
                "WITH p, c, k, min(c2.start_ms) AS t_first",
                "WHERE c.start_ms = t_first",
                f"MATCH (p)-[:UNDERWENT]->(pr:Procedure){REASON_FOR.format(x='y')}(k)",
                "MATCH (pr)-[:CODED_AS]->(a:Concept)",
            ),
        ),
        CypherTemplate(
            "T09",
            'Which lab tests had a higher value at the first measurement after "{drug}" was first prescribed '
            "than at the last measurement before?",
            D,
            _q(
                DRUG,
                "WHERE m.start_ms IS NOT NULL",
                "WITH p, min(m.start_ms) AS t0",
                f"MATCH (p)-[:HAS_FINDING]->(ob:Observation)-[:{PRIMARY}]->(k:Concept)",
                f"WHERE {LAB.format(v='ob')} AND {QUANTITY.format(v='ob')}",
                "  AND ob.start_ms < t0",
                "WITH p, t0, k, max(ob.start_ms) AS tb, collect(ob) AS befores",
                "WITH p, t0, k, [x IN befores WHERE x.start_ms = tb | x.value] AS vb",
                f"MATCH (p)-[:HAS_FINDING]->(oa:Observation)-[:{PRIMARY}]->(k)",
                f"WHERE {LAB.format(v='oa')} AND {QUANTITY.format(v='oa')}",
                "  AND oa.start_ms > t0",
                "WITH k, vb, min(oa.start_ms) AS ta, collect(oa) AS afters",
                "WITH k, vb, [y IN afters WHERE y.start_ms = ta | y.value] AS va",
                "WHERE all(v IN vb WHERE v = vb[0]) AND all(v IN va WHERE v = va[0]) AND va[0] > vb[0]",
                answer="k",
            ),
        ),
        CypherTemplate(
            "T10",
            "Which findings or medications were explicitly denied in medigraph-injected notes written "
            'after "{condition}" was first diagnosed?',
            C,
            _notes_after_first_dx(negated=True),
        ),
        CypherTemplate(
            "R1",
            'Which medications were prescribed by a practitioner who diagnosed "{condition}"?',
            C,
            _q(
                CONDITION,
                "MATCH (c)-[:DURING]->(e:Encounter)-[:PERFORMED_BY]->(doc:Practitioner)",
                "MATCH (p)-[:PRESCRIBED]->(m:MedicationRequest)-[:PERFORMED_BY]->(doc)",
                "MATCH (m)-[:CODED_AS]->(a:Concept)",
            ),
        ),
        CypherTemplate(
            "R2",
            'What were the reasons for procedures done after "{drug}" was first prescribed?',
            D,
            _q(
                DRUG,
                "WITH p, min(m.start_ms) AS t0",
                "MATCH (p)-[:UNDERWENT]->(pr:Procedure)-[:REASON]->(x)-[:CODED_AS*0..1]->(a:Concept)",
                "WHERE pr.start_ms > t0",
            ),
        ),
        CypherTemplate(
            "R3",
            'Which lab tests appear in diagnostic reports from encounters where "{condition}" was diagnosed?',
            C,
            _q(
                CONDITION,
                "MATCH (c)-[:DURING]->(e:Encounter)<-[:DURING]-(r:DiagnosticReport)<-[:HAS_REPORT]-(p)",
                "MATCH (p)-[:HAS_FINDING]->(o:Observation)-[:RESULT_OF]->(r)",
                f"WHERE {LAB.format(v='o')}",
                "MATCH (o)-[:CODED_AS]->(a:Concept)",
            ),
        ),
        CypherTemplate(
            "R4",
            'Which medications were prescribed at encounters where "{procedure}" was performed?',
            (("procedure", "procedure"),),
            _q(
                f"MATCH {PATIENT}-[:UNDERWENT]->(pr:Procedure)-[:{PRIMARY}]->(kp:Concept {{id: $procedure}})",
                "MATCH (pr)-[:DURING]->(e:Encounter)",
                "MATCH (p)-[:PRESCRIBED]->(m:MedicationRequest)-[:DURING]->(e)",
                "MATCH (m)-[:CODED_AS]->(a:Concept)",
            ),
        ),
        CypherTemplate(
            "R5",
            'Which procedures were done for conditions that "{drug}" was prescribed for?',
            D,
            _q(
                DRUG,
                f"MATCH (m){REASON_FOR.format(x='x')}(k:Concept)",
                f"MATCH (p)-[:UNDERWENT]->(pr:Procedure){REASON_FOR.format(x='y')}(k)",
                "MATCH (pr)-[:CODED_AS]->(a:Concept)",
            ),
        ),
        CypherTemplate(
            "R6",
            "Which medications were prescribed for conditions diagnosed during "
            '"{encounter_type}" encounters?',
            ET,
            _q(
                f"MATCH {PATIENT}-[:HAS_CONDITION]->(c:Condition)-[:DURING]->(e:Encounter)"
                f"-[:{PRIMARY}]->(kt:Concept {{id: $encounter_type}})",
                f"MATCH (c)-[:{PRIMARY}]->(k:Concept)",
                f"MATCH (p)-[:PRESCRIBED]->(m:MedicationRequest){REASON_FOR.format(x='y')}(k)",
                "MATCH (m)-[:CODED_AS]->(a:Concept)",
            ),
        ),
        CypherTemplate(
            "R7",
            "Which findings or medications were explicitly denied in medigraph-injected notes at "
            'encounters for "{reason}"?',
            (("reason", "condition"),),
            _reason_notes(negated=True),
        ),
        CypherTemplate(
            "R8",
            "Which findings or medications were documented as present in medigraph-injected notes written "
            'after "{condition}" was first diagnosed?',
            C,
            _notes_after_first_dx(negated=False),
        ),
        CypherTemplate(
            "D1",
            "Which medications were prescribed at the last encounter before {date}?",
            DAY,
            _last_before("MedicationRequest", "PRESCRIBED", "m"),
        ),
        CypherTemplate(
            "D2",
            'Which conditions were recorded during "{encounter_type}" encounters?',
            ET,
            _typed("Condition", "HAS_CONDITION", "c"),
        ),
        CypherTemplate(
            "D4",
            'Which care plans were started during "{encounter_type}" encounters?',
            ET,
            _typed("CarePlan", "HAS_CAREPLAN", "cp"),
        ),
        CypherTemplate(
            "D5",
            "Which vaccines were given at the last encounter before {date}?",
            DAY,
            _last_before("Immunization", "RECEIVED", "i"),
        ),
        CypherTemplate(
            "D6",
            "Which procedures were done at the last encounter before {date}?",
            DAY,
            _last_before("Procedure", "UNDERWENT", "pr"),
        ),
    )
}


class UnknownQuestion(ValueError):
    """The text matches no template wording."""


def parse_question(text: str) -> tuple[CypherTemplate, dict[str, str]]:
    """The template a question was written from, and the quoted text of each parameter."""
    hits = [(t, m) for t in TEMPLATES.values() if (m := t.pattern.fullmatch(text.strip()))]
    if len(hits) != 1:
        raise UnknownQuestion(f"{len(hits)} templates match {text!r}")
    t, m = hits[0]
    return t, {name: m.group(name) for name, _ in t.params}
