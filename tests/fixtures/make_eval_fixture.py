"""Write the trap fixture for the question templates: ``tests/fixtures/trap/eval_trap.json``.

One fully synthetic patient (made up by hand, not a real person), shaped like Synthea output, built so
that each trap listed in docs/IMPLEMENTATION.md 4.4 changes some template answer if it is read wrong:

* two encounters at the same start (E3 and E4: "the next encounter" is both);
* a timezone pair whose string order is not their UTC order (E5 ``08:00+05:00`` is 03:00 UTC, before
  E6 ``05:00+00:00``);
* partial dates (the valid prediabetes Condition has onset ``2020-05``; the Td vaccine ``2020-06``);
* an entered-in-error Condition (prediabetes, ``verificationStatus`` entered-in-error, onset 2019);
* a ``doNotPerform`` MedicationRequest (metformin at E2);
* a ``medicationReference`` (amoxicillin, through a Medication entry);
* an older duplicate (two copies of one Observation: the older is potassium 0.9, the newer creatinine 1.1);
* SNOMED plus ICD-10-CM codings (acute bronchitis);
* CarePlans with the US Core ``assess-plan`` category next to their SNOMED category;
* equal lab values on both sides of a drug start (glucose 100 before and after the first lisinopril);
* a local category coding before the ``laboratory`` one on every Observation, so the first category
  code is never ``laboratory`` (a lab is any category coding ``laboratory``);
* a lab value written as ``valueInteger`` (glucose 130, Observation 39 at E2): it is a lab test, but
  T09 compares ``valueQuantity`` values only, so a reader that took it would drop glucose from T09 for
  metformin;
* a note (DocumentReference text) with "denies dizziness" and "dizziness, but no chest pain" (for the
  note templates of suite v2; no v1 template reads it).

Timeline in UTC (E = encounter, type, practitioner, organization):

    E1 2020-01-10 14:00  check up  Dr A  Trap General Clinic   (written 09:00-05:00)
    E2 2020-03-01 10:00  symptom   Dr B  Trap Lung Center      reasonCode hypertension
    E3 2020-06-01 12:00  check up  Dr A  Trap General Clinic
    E4 2020-06-01 12:00  follow-up Dr B  Trap Lung Center
    E5 2020-09-01 03:00  follow-up Dr A  Trap General Clinic   (written 08:00+05:00)
    E6 2020-09-01 05:00  check up  Dr A  Trap General Clinic   (written 05:00+00:00)

``variant()`` adds one more Condition (99, at E2, onset 2019-06-01) whose primary coding is ICD-10-CM
I10 and whose second coding is the SNOMED hypertension code, which is the primary coding of Conditions
20 and 24. Questions match parameters on the primary coding only, so this Condition is not a diagnosis
of SNOMED hypertension; a reader that matched any coding would move hypertension's first diagnosis to
it. The variant is built in memory by the tests and not written to disk.

Run:  uv run python tests/fixtures/make_eval_fixture.py
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

HERE = Path(__file__).parent
OUT = HERE / "trap" / "eval_trap.json"  # a subfolder: builds of tests/fixtures/ must not read it
SCT, LOINC, RX = "http://snomed.info/sct", "http://loinc.org", "http://www.nlm.nih.gov/research/umls/rxnorm"
CVX, ICD10CM = "http://hl7.org/fhir/sid/cvx", "http://hl7.org/fhir/sid/icd-10-cm"
US_CORE_CP = "http://hl7.org/fhir/us/core/CodeSystem/careplan-category"
VER = "http://terminology.hl7.org/CodeSystem/condition-ver-status"
CLIN = "http://terminology.hl7.org/CodeSystem/condition-clinical"
OBS_CAT = "http://terminology.hl7.org/CodeSystem/observation-category"
LAB_SECTION = "http://example.org/lab-section"  # a made-up local category system

HTN = (SCT, "59621000", "Essential hypertension (disorder)")
HTN_ICD = (ICD10CM, "I10", "Essential (primary) hypertension")
PREDIAB = (SCT, "714628002", "Prediabetes (finding)")
BRON = (SCT, "10509002", "Acute bronchitis (disorder)")
BRON_ICD = (ICD10CM, "J20.9", "Acute bronchitis, unspecified")
LIS = (RX, "314076", "lisinopril 10 MG Oral Tablet")
MET = (RX, "860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet")
AMOX = (RX, "308182", "Amoxicillin 250 MG Oral Capsule")
GLU = (LOINC, "2339-0", "Glucose [Mass/volume] in Blood")
CRE = (LOINC, "2160-0", "Creatinine [Mass/volume] in Serum or Plasma")
K = (LOINC, "6298-4", "Potassium [Moles/volume] in Blood")
WEIGHT = (LOINC, "29463-7", "Body Weight")
BMP = (LOINC, "51990-0", "Basic metabolic panel - Blood")
NOTE = (LOINC, "34117-2", "History and physical note")
FLU = (CVX, "140", "Influenza, split virus, trivalent, PF")
TD = (CVX, "113", "Td (adult), 5 Lf tetanus toxoid, preservative free, adsorbed")
RESP = (SCT, "23426006", "Measurement of respiratory function (procedure)")
MEDREC = (SCT, "430193006", "Medication reconciliation (procedure)")
HTN_EDU = (SCT, "443402002", "Lifestyle education regarding hypertension (procedure)")
RESP_CARE = (SCT, "53950000", "Respiratory therapy (procedure)")
CHECKUP = (SCT, "185349003", "Encounter for check up (procedure)")
SYMPTOM = (SCT, "185345009", "Encounter for symptom (procedure)")
FOLLOW = (SCT, "390906007", "Follow-up encounter (procedure)")

NOTE_TEXT = "Patient denies dizziness.\nReports dizziness, but no chest pain.\n"


def uid(n: int) -> str:
    return f"00000000-0000-4000-a000-{n:012d}"


def ref(n: int) -> dict:
    return {"reference": f"urn:uuid:{uid(n)}"}


def cc(*codings: tuple[str, str, str]) -> dict:
    return {"coding": [{"system": s, "code": c, "display": d} for s, c, d in codings], "text": codings[0][2]}


def entry(n: int, resource: dict, last_updated: str = "2026-01-01T00:00:00Z") -> dict:
    return {
        "fullUrl": f"urn:uuid:{uid(n)}",
        "resource": {"id": uid(n), "meta": {"lastUpdated": last_updated}, **resource},
    }


PAT, DR_A, DR_B, ORG_1, ORG_2, MED_AMOX = 1, 2, 3, 4, 5, 6
E = {1: 11, 2: 12, 3: 13, 4: 14, 5: 15, 6: 16}  # encounter number -> resource number
START = {
    1: "2020-01-10T09:00:00-05:00",
    2: "2020-03-01T10:00:00+00:00",
    3: "2020-06-01T12:00:00Z",
    4: "2020-06-01T12:00:00Z",
    5: "2020-09-01T08:00:00+05:00",
    6: "2020-09-01T05:00:00+00:00",
}


def encounter(k: int, kind: tuple, doctor: int, org: int, reason: tuple | None = None) -> dict:
    res = {
        "resourceType": "Encounter",
        "status": "finished",
        "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "AMB"},
        "type": [cc(kind)],
        "subject": ref(PAT),
        "participant": [{"individual": ref(doctor)}],
        "period": {"start": START[k], "end": START[k]},
        "serviceProvider": ref(org),
    }
    if reason:
        res["reasonCode"] = [cc(reason)]
    return entry(E[k], res)


def condition(n: int, k: int, code: dict, onset: str, *, error: bool = False) -> dict:
    status = "entered-in-error" if error else "confirmed"
    return entry(
        n,
        {
            "resourceType": "Condition",
            "clinicalStatus": {"coding": [{"system": CLIN, "code": "active"}]},
            "verificationStatus": {"coding": [{"system": VER, "code": status}]},
            "code": code,
            "subject": ref(PAT),
            "encounter": ref(E[k]),
            "onsetDateTime": onset,
            "recordedDate": onset,
        },
    )


def observation(
    n: int, k: int, code: tuple, value: float, unit: str, *, lab: bool = True, integer: bool = False, **kw
) -> dict:
    cat = "laboratory" if lab else "vital-signs"
    section = "chemistry" if lab else "body-measures"
    res = {
        "resourceType": "Observation",
        "status": "final",
        "category": [  # the local section first: the first category code is never "laboratory"
            {"coding": [{"system": LAB_SECTION, "code": section}]},
            {"coding": [{"system": OBS_CAT, "code": cat}]},
        ],
        "code": cc(code),
        "subject": ref(PAT),
        "encounter": ref(E[k]),
        "effectiveDateTime": START[k],
        "issued": START[k],
    }
    if integer:
        res["valueInteger"] = int(value)
    else:
        res["valueQuantity"] = {
            "value": value,
            "unit": unit,
            "system": "http://unitsofmeasure.org",
            "code": unit,
        }
    return entry(n, res, **kw)


def report(n: int, k: int, results: list[int]) -> dict:
    return entry(
        n,
        {
            "resourceType": "DiagnosticReport",
            "status": "final",
            "code": cc(BMP),
            "subject": ref(PAT),
            "encounter": ref(E[k]),
            "effectiveDateTime": START[k],
            "issued": START[k],
            "result": [ref(r) for r in results],
        },
    )


def med(
    n: int, k: int, doctor: int, *, drug: tuple | None = None, med_ref: int | None = None, **extra
) -> dict:
    res = {
        "resourceType": "MedicationRequest",
        "status": "active",
        "intent": "order",
        "subject": ref(PAT),
        "encounter": ref(E[k]),
        "authoredOn": START[k],
        "requester": ref(doctor),
        **extra,
    }
    if drug:
        res["medicationCodeableConcept"] = cc(drug)
    if med_ref:
        res["medicationReference"] = ref(med_ref)
    return entry(n, res)


def procedure(n: int, k: int, code: tuple, start: str, reason: int) -> dict:
    return entry(
        n,
        {
            "resourceType": "Procedure",
            "status": "completed",
            "code": cc(code),
            "subject": ref(PAT),
            "encounter": ref(E[k]),
            "performedPeriod": {"start": start, "end": start},
            "reasonReference": [ref(reason)],
        },
    )


def immunization(n: int, k: int, code: tuple, when: str) -> dict:
    return entry(
        n,
        {
            "resourceType": "Immunization",
            "status": "completed",
            "vaccineCode": cc(code),
            "patient": ref(PAT),
            "encounter": ref(E[k]),
            "occurrenceDateTime": when,
            "primarySource": True,
        },
    )


def careplan(n: int, k: int, code: tuple, addresses: int) -> dict:
    return entry(
        n,
        {
            "resourceType": "CarePlan",
            "status": "active",
            "intent": "order",
            "category": [
                {"coding": [{"system": US_CORE_CP, "code": "assess-plan"}]},
                cc(code),
            ],
            "subject": ref(PAT),
            "encounter": ref(E[k]),
            "period": {"start": START[k]},
            "addresses": [ref(addresses)],
        },
    )


def bundle() -> dict:
    entries = [
        entry(PAT, {"resourceType": "Patient", "gender": "male", "birthDate": "1960-02-03",
                    "name": [{"family": "Trap", "given": ["Synthetic"]}]}),
        entry(DR_A, {"resourceType": "Practitioner", "name": [{"family": "A", "given": ["Doctor"]}]}),
        entry(DR_B, {"resourceType": "Practitioner", "name": [{"family": "B", "given": ["Doctor"]}]}),
        entry(ORG_1, {"resourceType": "Organization", "name": "Trap General Clinic"}),
        entry(ORG_2, {"resourceType": "Organization", "name": "Trap Lung Center"}),
        entry(MED_AMOX, {"resourceType": "Medication", "status": "active", "code": cc(AMOX)}),
        encounter(1, CHECKUP, DR_A, ORG_1),
        encounter(2, SYMPTOM, DR_B, ORG_2, reason=HTN),
        encounter(3, CHECKUP, DR_A, ORG_1),
        encounter(4, FOLLOW, DR_B, ORG_2),
        encounter(5, FOLLOW, DR_A, ORG_1),
        encounter(6, CHECKUP, DR_A, ORG_1),
        # E1
        condition(20, 1, cc(HTN), START[1]),
        condition(21, 1, cc(PREDIAB), "2019-06-01", error=True),
        observation(30, 1, GLU, 100, "mg/dL"),
        observation(31, 1, CRE, 1.0, "mg/dL"),
        observation(32, 1, K, 4.0, "mmol/L"),
        report(40, 1, [30, 31]),
        careplan(50, 1, HTN_EDU, addresses=20),
        immunization(60, 1, FLU, START[1]),
        # E2
        med(70, 2, DR_B, drug=LIS, reasonReference=[ref(20)]),
        med(71, 2, DR_B, drug=MET, doNotPerform=True, reasonReference=[ref(20)]),
        condition(22, 2, cc(BRON, BRON_ICD), START[2]),
        med(72, 2, DR_B, med_ref=MED_AMOX, reasonReference=[ref(22)]),
        procedure(80, 2, RESP, "2020-03-01T10:20:00Z", reason=22),
        observation(39, 2, GLU, 130, "mg/dL", integer=True),  # a lab, but not a valueQuantity (T09)
        careplan(51, 2, RESP_CARE, addresses=22),
        entry(
            90,
            {
                "resourceType": "DocumentReference",
                "status": "current",
                "type": [cc(NOTE)],
                "subject": ref(PAT),
                "date": START[2],
                "content": [
                    {"attachment": {"contentType": "text/plain",
                                    "data": base64.b64encode(NOTE_TEXT.encode()).decode()}}
                ],
                "context": {"encounter": [ref(E[2])], "period": {"start": START[2]}},
            },
        ),
        # E3 and E4, same start
        observation(33, 3, GLU, 100, "mg/dL"),
        observation(34, 3, CRE, 1.3, "mg/dL"),
        observation(35, 3, WEIGHT, 80, "kg", lab=False),
        report(41, 3, [33, 34]),
        med(73, 3, DR_A, drug=MET, reasonCode=[cc(PREDIAB)]),
        immunization(61, 3, TD, "2020-06"),
        observation(36, 4, K, 4.5, "mmol/L"),
        procedure(81, 4, MEDREC, START[4], reason=20),
        condition(23, 4, cc(PREDIAB), "2020-05"),
        # E5: the newer copy of Observation 37 wins (creatinine 1.1); the older copy says potassium 0.9
        observation(37, 5, K, 0.9, "mmol/L", last_updated="2020-09-01T00:00:00Z"),
        med(74, 5, DR_A, drug=LIS, reasonReference=[ref(20)]),
        observation(37, 5, CRE, 1.1, "mg/dL", last_updated="2020-09-02T00:00:00Z"),
        # E6
        observation(38, 6, GLU, 120, "mg/dL"),
        immunization(62, 6, FLU, START[6]),
        condition(24, 6, cc(HTN), START[6]),
        med(75, 6, DR_A, drug=MET, reasonCode=[cc(PREDIAB)]),
    ]  # fmt: skip
    return {"resourceType": "Bundle", "type": "collection", "entry": entries}


def variant() -> dict:
    """The trap bundle plus Condition 99: primary ICD-10-CM I10, secondary SNOMED hypertension, at E2."""
    b = bundle()
    b["entry"].append(condition(99, 2, cc(HTN_ICD, HTN), "2019-06-01"))
    return b


def text() -> str:
    return json.dumps(bundle(), indent=1, sort_keys=True) + "\n"


if __name__ == "__main__":
    OUT.write_text(text(), encoding="utf-8")
    print(f"wrote {OUT}")
