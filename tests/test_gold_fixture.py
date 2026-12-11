"""Every question template on the trap fixture (tests/fixtures/make_eval_fixture.py), against answers
written by hand from the template semantics (docs/questions.md) and docs/eval-spec.md, not from the
gold code's output or the graph. The comments give the reasoning for each answer.

The same expectations are checked three ways: gold from raw FHIR (``medigraph.gold.templates``), the
Python oracle over the converter's graph (here), and the canonical Cypher on Neo4j
(``tests/test_suite_neo4j.py``). All data is synthetic.
"""

from __future__ import annotations

import json

import pytest

from medigraph.cypher.templates import TEMPLATES as CYPHER
from medigraph.eval import runner
from medigraph.eval.normalize import normalize
from medigraph.eval.oracle import PythonOracle
from medigraph.fhir import build_graph
from medigraph.gold import suite as gold_suite
from medigraph.gold.templates import TEMPLATES, records, text_for
from medigraph.temporal import add_time_edges
from tests.conftest import FIX
from tests.fixtures import make_eval_fixture as fx

TRAP = FIX / "trap" / "eval_trap.json"
PAT = f"Patient/{fx.uid(fx.PAT)}"


def c(code: tuple[str, str, str]) -> str:
    return f"{code[0]}|{code[1]}"


HTN, PREDIAB, BRON, BRON_ICD = c(fx.HTN), c(fx.PREDIAB), c(fx.BRON), c(fx.BRON_ICD)
HTN_ICD = c(fx.HTN_ICD)
LIS, MET, AMOX = c(fx.LIS), c(fx.MET), c(fx.AMOX)
GLU, CRE, K = c(fx.GLU), c(fx.CRE), c(fx.K)
FLU, TD, RESP, MEDREC = c(fx.FLU), c(fx.TD), c(fx.RESP), c(fx.MEDREC)
HTN_EDU, RESP_CARE = c(fx.HTN_EDU), c(fx.RESP_CARE)
CHECKUP, SYMPTOM, FOLLOW = c(fx.CHECKUP), c(fx.SYMPTOM), c(fx.FOLLOW)
ORG_1, ORG_2 = f"Organization/{fx.uid(fx.ORG_1)}", f"Organization/{fx.uid(fx.ORG_2)}"

# (template, params) -> the answer, by hand. Resource numbers are the fixture's (Observation 37 = uid 37).
EXPECTED: dict[tuple[str, tuple[str, ...]], frozenset[str]] = {
    # E2 is the only encounter whose reasonCode is hypertension. MedicationRequests DURING E2: lisinopril
    # 70 and amoxicillin 72 (codes from the Medication entry it references). Metformin 71 is doNotPerform,
    # so it is negated and never answers.
    ("T01", (HTN,)): frozenset({LIS, AMOX}),
    # Bronchitis is first diagnosed at E2 (2020-03-01 10:00Z). E3 and E4 share the next start (2020-06-01
    # 12:00Z), so both are "the first encounter after". Labs DURING them: glucose 33, creatinine 34 (E3),
    # potassium 36 (E4). Body weight 35 is a vital sign, not a lab.
    ("T02", (BRON,)): frozenset({GLU, CRE, K}),
    # Condition 21 (prediabetes, 2019) is entered in error and never counts. The first valid diagnosis is
    # Condition 23, onset "2020-05" (a partial date: 2020-05-01T00:00Z), DURING E4 (12:00Z 2020-06-01).
    # The next encounter after E4 is E5 (03:00Z 2020-09-01), not E6 (05:00Z), although E6's start sorts
    # first as text. The lab DURING E5 is Observation 37, whose newer copy is creatinine (the older copy,
    # potassium, loses the duplicate check, S4).
    ("T02", (PREDIAB,)): frozenset({CRE}),
    # Hypertension is first diagnosed by Condition 20 at E1. The next encounter is E2, whose only lab is
    # glucose 39. Its value is a valueInteger, not a valueQuantity, but T02 asks which lab tests were
    # done, not for a value, so it counts. Every Observation's first category coding is a local
    # "chemistry" code; the laboratory coding comes second and still makes it a lab.
    ("T02", (HTN,)): frozenset({GLU}),
    # Medications for hypertension (S21): lisinopril 70 (2020-03-01 10:00Z) and lisinopril 74 (2020-09-01
    # 03:00Z); metformin 71 is negated. Bronchitis is first diagnosed at 2020-03-01 10:00Z: 70 is at the
    # same instant, not strictly after (S18); 74 is after.
    ("T03", (HTN, BRON)): frozenset({LIS}),
    # Medications for prediabetes through a reasonCode (a Concept, not a Condition): metformin 73 and 75,
    # both after hypertension's first diagnosis on 2020-01-10.
    ("T03", (PREDIAB, HTN)): frozenset({MET}),
    # Metformin prescriptions that count: 73 (E3) and 75 (E6); 71 at E2 is negated, so E2 is not used.
    # The report DURING E3 is 41, with results glucose 33 and creatinine 34. E6 has no report. Body weight
    # 35 is at E3 but in no report.
    ("T04", (MET,)): frozenset({GLU, CRE}),
    # Bronchitis first diagnosed 2020-03-01 10:00Z. Encounters that start after it: E3, E4, E5, E6.
    # Vaccines DURING them: Td 61 (E3; its own date is the partial "2020-06") and influenza 62 (E6).
    # Influenza 60 is at E1, before.
    ("T06", (BRON,)): frozenset({TD, FLU}),
    # Amoxicillin 72 (a medicationReference) is for bronchitis, Condition 22. CarePlan 51 addresses
    # Condition 22. Its US Core assess-plan category coding is not an answer (S14).
    ("T07", (AMOX,)): frozenset({RESP_CARE}),
    # Lisinopril is for hypertension (Condition 20); CarePlan 50 addresses it.
    ("T07", (LIS,)): frozenset({HTN_EDU}),
    # Check-up encounters: E1, E3, E6. Hypertension is first diagnosed by Condition 20 at E1 (a check up);
    # Condition 24 at E6 is a later diagnosis, not the first. Condition 21 at E1 is entered in error.
    # Procedures for hypertension: medication reconciliation 81.
    ("T08", (CHECKUP,)): frozenset({MEDREC}),
    # Bronchitis is first diagnosed at E2, a symptom encounter; respiratory function 80 is for it.
    ("T08", (SYMPTOM,)): frozenset({RESP}),
    # First lisinopril: 70 at 2020-03-01 10:00Z. Glucose: last before is 30 (100), first after is 33
    # (100): equal, not higher, so out (39 is at exactly 10:00Z, and a valueInteger anyway). Creatinine:
    # 31 (1.0) then 34 (1.3): in. Potassium: 32 (4.0) then 36 (4.5): in.
    ("T09", (LIS,)): frozenset({CRE, K}),
    # First metformin: 73 at 2020-06-01 12:00Z (71 at E2 is doNotPerform and does not count). Labs at
    # exactly 12:00Z on 2020-06-01 (33, 34, 36) are neither before nor after. Glucose: 39 at E2 (130) is
    # a valueInteger, and T09 compares valueQuantity values only, so the last glucose before is 30 (100);
    # then 38 (120): in. Creatinine: 31 (1.0) then 37 (1.1, the newer copy): in. Potassium: 32 (4.0)
    # before and nothing after (the potassium in 37 is the discarded older copy): out.
    ("T09", (MET,)): frozenset({GLU, CRE}),
    # The valid prediabetes Condition 23 is DURING E4, Dr B. Condition 21 (entered in error, at E1 with
    # Dr A) does not count. Dr B requested lisinopril 70 and amoxicillin 72 (metformin 71 is negated).
    ("R1", (PREDIAB,)): frozenset({LIS, AMOX}),
    # Hypertension is recorded at E1 and E6, both with Dr A. Dr A requested metformin 73, lisinopril 74
    # and metformin 75.
    ("R1", (HTN,)): frozenset({MET, LIS}),
    # First lisinopril at 2020-03-01 10:00Z. Procedures whose own start is after it: respiratory function
    # 80 at 10:20Z the same day (for bronchitis) and medication reconciliation 81 (for hypertension).
    # Bronchitis's primary coding is SNOMED; its ICD-10-CM translation is not an answer item (D9).
    ("R2", (LIS,)): frozenset({BRON, HTN}),
    # Hypertension is recorded at E1 and E6. The report DURING E1 is 40, with glucose 30 and creatinine
    # 31. Potassium 32 is at E1 but in no report; E6 has no report.
    ("R3", (HTN,)): frozenset({GLU, CRE}),
    # Respiratory function 80 is at E2. Medications DURING E2: lisinopril 70 and amoxicillin 72;
    # metformin 71 is negated.
    ("R4", (RESP,)): frozenset({LIS, AMOX}),
    # Lisinopril is for hypertension; medication reconciliation 81 is for hypertension.
    ("R5", (LIS,)): frozenset({MEDREC}),
    # Amoxicillin is for bronchitis; respiratory function 80 is for bronchitis.
    ("R5", (AMOX,)): frozenset({RESP}),
    # Conditions recorded during check-up encounters: 20 and 24 (hypertension); 21 is entered in error.
    # Medications for hypertension: lisinopril 70 and 74 (metformin 71 is negated).
    ("R6", (CHECKUP,)): frozenset({LIS}),
    # Bronchitis is recorded during E2, a symptom encounter; amoxicillin 72 is for it.
    ("R6", (SYMPTOM,)): frozenset({AMOX}),
    # The last encounters before 2020-06-02 are E3 and E4 (a tie); metformin 73 is DURING E3.
    ("D1", ("2020-06-02",)): frozenset({MET}),
    # Before 2020-09-02 00:00Z: E5 (03:00Z) and E6 (05:00Z). In UTC E6 is the last one, so metformin 75.
    # A text comparison of the starts would pick E5 and answer lisinopril.
    ("D1", ("2020-09-02",)): frozenset({MET}),
    # Conditions DURING check-up encounters: hypertension 20 and 24; 21 is entered in error.
    ("D2", (CHECKUP,)): frozenset({HTN}),
    # Condition 23 (prediabetes) is DURING E4, a follow-up encounter.
    ("D2", (FOLLOW,)): frozenset({PREDIAB}),
    # Trap General Clinic is the serviceProvider of E1, E3, E5 and E6: influenza 60, Td 61, influenza 62.
    ("D3", (ORG_1,)): frozenset({FLU, TD}),
    # Trap Lung Center (E2, E4): no vaccines there.
    ("D3", (ORG_2,)): frozenset(),
    # CarePlan 50 is DURING E1 (check up); 51 DURING E2 (symptom).
    ("D4", (CHECKUP,)): frozenset({HTN_EDU}),
    ("D4", (SYMPTOM,)): frozenset({RESP_CARE}),
    # The last encounter before 2020-09-02 is E6 (influenza 62); before 2020-06-02, E3 and E4 (Td 61).
    ("D5", ("2020-09-02",)): frozenset({FLU}),
    ("D5", ("2020-06-02",)): frozenset({TD}),
    # Before 2020-06-02: E3 and E4, with medication reconciliation 81 at E4. Before 2020-03-02: E2,
    # with respiratory function 80.
    ("D6", ("2020-06-02",)): frozenset({MEDREC}),
    ("D6", ("2020-03-02",)): frozenset({RESP}),
}


@pytest.fixture(scope="module")
def trap() -> dict:
    return json.loads(TRAP.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def record(trap):
    recs = records([trap])
    assert list(recs) == [PAT]
    return recs[PAT]


def test_fixture_is_fresh() -> None:
    assert TRAP.read_text(encoding="utf-8") == fx.text(), "stale: run tests/fixtures/make_eval_fixture.py"


def test_every_template_has_hand_written_cases() -> None:
    assert {t for t, _ in EXPECTED} == set(TEMPLATES)


@pytest.mark.parametrize(("tid", "params"), sorted(EXPECTED), ids=lambda x: str(x))
def test_gold_answer_equals_hand_written(record, tid, params) -> None:
    got = TEMPLATES[tid].answer(record, params)
    assert frozenset(got) == EXPECTED[(tid, params)]
    for code, ids in got.items():  # evidence: real resources of this patient, each with that primary code
        for i in ids:
            assert i in record.events, (code, i)


def test_gold_evidence_on_two_traps(record) -> None:
    # T09 for metformin: creatinine rests on 31 (before) and 37 (after); glucose on 30 and 38.
    got = TEMPLATES["T09"].answer(record, (MET,))
    obs = lambda *ns: {f"Observation/{fx.uid(n)}" for n in ns}  # noqa: E731
    assert got == {CRE: obs(31, 37), GLU: obs(30, 38)}
    # T02 for prediabetes: the creatinine comes from Observation 37 at E5.
    assert TEMPLATES["T02"].answer(record, (PREDIAB,)) == {CRE: obs(37)}


@pytest.fixture(scope="module")
def oracle(trap) -> PythonOracle:
    g, _ = build_graph([trap])
    add_time_edges(g)
    return PythonOracle(g)


@pytest.fixture(scope="module")
def coding_map(trap) -> dict[str, str]:
    return gold_suite.coding_map([trap])["map"]


def question(tid: str, params: tuple[str, ...]) -> dict[str, str]:
    t = TEMPLATES[tid]
    shown = {}
    for p, value in zip(t.params, params, strict=True):
        shown[p.name] = value if p.kind == "date" else DISPLAYS[value]
    return {"text": text_for(t, shown), "patient": PAT}


DISPLAYS = {
    c(x): x[2]
    for x in (
        fx.HTN,
        fx.PREDIAB,
        fx.BRON,
        fx.LIS,
        fx.MET,
        fx.AMOX,
        fx.RESP,
        fx.CHECKUP,
        fx.SYMPTOM,
        fx.FOLLOW,
    )
}
ORACLE_CASES = sorted(k for k in EXPECTED if k[0] in CYPHER)


def test_coding_map_maps_the_icd10_translation(coding_map) -> None:
    assert coding_map == {BRON_ICD: BRON}


@pytest.mark.parametrize(("tid", "params"), ORACLE_CASES, ids=lambda x: str(x))
def test_python_oracle_equals_hand_written(oracle, coding_map, tid, params) -> None:
    ans = oracle.answer(question(tid, params))
    assert ans.info["template"] == tid
    assert normalize(ans.items, coding_map).items == EXPECTED[(tid, params)]


def test_icd10_translation_reaches_the_raw_oracle_answer(oracle, coding_map) -> None:
    """R2 for lisinopril: the graph has both bronchitis codings; normalisation keeps only the primary."""
    raw = set(oracle.answer(question("R2", (LIS,))).items)
    assert {BRON, BRON_ICD} <= raw
    assert normalize(raw, coding_map).items == frozenset({BRON, HTN})


# ---- the variant: a Condition whose secondary coding is another Condition's primary ----------------
# fx.variant() adds Condition 99 at E2 (a symptom encounter, Dr B), onset 2019-06-01, coded
# [ICD-10-CM I10 (primary), SNOMED hypertension (secondary)]. SNOMED hypertension is the primary coding
# of Conditions 20 (E1) and 24 (E6). Parameters, first diagnoses, encounter types and reason targets
# match on the primary coding only (docs/questions.md, S19, S21), so 99 is a diagnosis of I10, never
# of SNOMED hypertension.
VARIANT_EXPECTED: dict[tuple[str, tuple[str, ...]], frozenset[str]] = {
    # Hypertension's first diagnosis stays Condition 20 at E1 (99 is not a hypertension Condition), so
    # the next encounter is E2 and its lab is glucose 39. Matching any coding would move the first
    # diagnosis to 99 (2019), whose encounter is E2, and answer the labs of E3 and E4.
    ("T02", (HTN,)): frozenset({GLU}),
    # Hypertension is still first diagnosed at E1, a check up: medication reconciliation 81 is for it.
    ("T08", (CHECKUP,)): frozenset({MEDREC}),
    # First diagnosed during E2 (symptom): bronchitis (22) and I10 (99). Respiratory function 80 is for
    # bronchitis; no procedure is for I10. Hypertension was not first diagnosed at E2.
    ("T08", (SYMPTOM,)): frozenset({RESP}),
    # Hypertension Conditions are 20 and 24, both at Dr A's encounters (E1, E6): metformin 73, 75 and
    # lisinopril 74. Dr B, on 99's encounter, did not diagnose hypertension.
    ("R1", (HTN,)): frozenset({MET, LIS}),
    # Conditions recorded during E2 (symptom): bronchitis 22 and I10 99. Amoxicillin 72 is for
    # bronchitis; no medication is for I10 (lisinopril's reason target, Condition 20, is SNOMED
    # hypertension).
    ("R6", (SYMPTOM,)): frozenset({AMOX}),
    # Conditions DURING E2: bronchitis 22 and Condition 99, whose primary coding is I10.
    ("D2", (SYMPTOM,)): frozenset({BRON, HTN_ICD}),
}


@pytest.fixture(scope="module")
def variant() -> dict:
    return fx.variant()


@pytest.fixture(scope="module")
def variant_record(variant):
    return records([variant])[PAT]


@pytest.fixture(scope="module")
def variant_oracle(variant) -> PythonOracle:
    g, _ = build_graph([variant])
    add_time_edges(g)
    return PythonOracle(g)


@pytest.mark.parametrize(("tid", "params"), sorted(VARIANT_EXPECTED), ids=lambda x: str(x))
def test_primary_coding_variant_gold_equals_hand_written(variant_record, tid, params) -> None:
    """Review finding "Oracles match a concept against any coding, but gold uses only the primary coding
    (S19/S21/D9); oracle agreement holds only because Synthea writes one coding per concept": gold on the
    variant equals the hand-written answers."""
    assert frozenset(TEMPLATES[tid].answer(variant_record, params)) == VARIANT_EXPECTED[(tid, params)]


@pytest.mark.parametrize(("tid", "params"), sorted(VARIANT_EXPECTED), ids=lambda x: str(x))
def test_primary_coding_variant_python_oracle_equals_hand_written(
    variant, variant_record, variant_oracle, tid, params
) -> None:
    """Review finding "Oracles match a concept against any coding, but gold uses only the primary coding
    (S19/S21/D9); oracle agreement holds only because Synthea writes one coding per concept": the Python
    oracle matches parameters, first diagnoses, encounter types and reason targets on the primary coding,
    and its answer scores exactly the hand-written set (secondary codings of the answer events are
    counted as the gold item they belong to)."""
    ans = variant_oracle.answer(question(tid, params))
    expected = VARIANT_EXPECTED[(tid, params)]
    evidence = {k: sorted(v) for k, v in TEMPLATES[tid].answer(variant_record, params).items()}
    norm, score = runner.score_answer(
        ans.items, {"gold": sorted(expected), "evidence": evidence}, gold_suite.coding_map([variant])
    )
    assert norm.items == expected and score.f1 == 1.0
