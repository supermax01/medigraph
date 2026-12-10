"""Write the hand-made test bundles in this folder.

A small, fully synthetic patient shaped like Synthea output: urn:uuid fullUrls, conditional
references to a practitioner in a separate bundle, a billing Claim that should be skipped, a
note that arrives as base64 text, and one reference that cannot be resolved.

The story: hypertension (2021), then a stroke (2022) with clopidogrel started afterwards, then
ibuprofen (2023) while serum creatinine rises across three visits.

Run:  uv run python tests/fixtures/make_fixture.py
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

HERE = Path(__file__).parent
SNOMED, LOINC, RXNORM = (
    "http://snomed.info/sct",
    "http://loinc.org",
    "http://www.nlm.nih.gov/research/umls/rxnorm",
)
NPI = "http://hl7.org/fhir/sid/us-npi"
PRAC_REF = {"reference": f"Practitioner?identifier={NPI}|9999990001", "display": "Dr. Test Practitioner"}

PAT = "urn:uuid:00000000-0000-4000-8000-000000000001"


def u(n: int) -> str:
    return f"urn:uuid:00000000-0000-4000-8000-{n:012d}"


def cc(system: str, code: str, display: str) -> dict:
    return {"coding": [{"system": system, "code": code, "display": display}], "text": display}


def entry(full_url: str, resource: dict) -> dict:
    rid = full_url.rsplit(":", 1)[-1]
    resource = {"id": rid, **resource}
    return {
        "fullUrl": full_url,
        "resource": resource,
        "request": {"method": "POST", "url": resource["resourceType"]},
    }


def encounter(n: int, start: str, end: str, code: str, display: str) -> dict:
    return entry(
        u(n),
        {
            "resourceType": "Encounter",
            "status": "finished",
            "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "AMB"},
            "type": [cc(SNOMED, code, display)],
            "subject": {"reference": PAT},
            "participant": [{"individual": PRAC_REF}],
            "period": {"start": start, "end": end},
        },
    )


def creatinine(n: int, enc: int, when: str, value: float) -> dict:
    return entry(
        u(n),
        {
            "resourceType": "Observation",
            "status": "final",
            "category": [{"coding": [{"code": "laboratory"}]}],
            "code": cc(LOINC, "2160-0", "Creatinine [Mass/volume] in Serum or Plasma"),
            "subject": {"reference": PAT},
            "encounter": {"reference": u(enc)},
            "effectiveDateTime": when,
            "issued": when,
            "valueQuantity": {
                "value": value,
                "unit": "mg/dL",
                "system": "http://unitsofmeasure.org",
                "code": "mg/dL",
            },
        },
    )


NOTE_TEXT = (
    "2022-06-14 Neurology follow-up.\n"
    "History of hypertension. Admitted last month for ischemic stroke; started clopidogrel.\n"
    "Patient denies chest pain. No history of diabetes.\n"
    "Plan: continue clopidogrel 75 mg daily, recheck creatinine in 3 months.\n"
)


def patient_bundle() -> dict:
    entries = [
        entry(
            PAT,
            {
                "resourceType": "Patient",
                "gender": "female",
                "birthDate": "1956-04-02",
                "name": [{"family": "Synthetic", "given": ["Test"]}],
            },
        ),
        encounter(
            10,
            "2021-03-01T09:00:00-05:00",
            "2021-03-01T09:30:00-05:00",
            "185349003",
            "Encounter for check up",
        ),
        encounter(
            11,
            "2022-05-10T14:00:00-04:00",
            "2022-05-13T10:00:00-04:00",
            "183452005",
            "Emergency hospital admission",
        ),
        encounter(
            12, "2022-06-14T10:00:00-04:00", "2022-06-14T10:40:00-04:00", "185389009", "Follow-up visit"
        ),
        encounter(
            13,
            "2023-02-20T11:00:00-05:00",
            "2023-02-20T11:30:00-05:00",
            "185349003",
            "Encounter for check up",
        ),
        entry(
            u(20),
            {
                "resourceType": "Condition",
                "clinicalStatus": cc(
                    "http://terminology.hl7.org/CodeSystem/condition-clinical", "active", "Active"
                ),
                "verificationStatus": cc(
                    "http://terminology.hl7.org/CodeSystem/condition-ver-status", "confirmed", "Confirmed"
                ),
                "code": cc(SNOMED, "38341003", "Hypertensive disorder"),
                "subject": {"reference": PAT},
                "encounter": {"reference": u(10)},
                "onsetDateTime": "2021-03-01T09:00:00-05:00",
                "recordedDate": "2021-03-01T09:00:00-05:00",
            },
        ),
        entry(
            u(21),
            {
                "resourceType": "Condition",
                "clinicalStatus": cc(
                    "http://terminology.hl7.org/CodeSystem/condition-clinical", "resolved", "Resolved"
                ),
                "code": cc(SNOMED, "230690007", "Cerebrovascular accident"),
                "subject": {"reference": PAT},
                "encounter": {"reference": u(11)},
                "onsetDateTime": "2022-05-10T14:00:00-04:00",
                "abatementDateTime": "2022-05-13T10:00:00-04:00",
            },
        ),
        entry(
            u(30),
            {
                "resourceType": "MedicationRequest",
                "status": "active",
                "intent": "order",
                "medicationCodeableConcept": cc(RXNORM, "314076", "lisinopril 10 MG Oral Tablet"),
                "subject": {"reference": PAT},
                "encounter": {"reference": u(10)},
                "authoredOn": "2021-03-01T09:00:00-05:00",
                "requester": PRAC_REF,
                "reasonReference": [{"reference": u(20)}],
            },
        ),
        entry(
            u(31),
            {
                "resourceType": "MedicationRequest",
                "status": "active",
                "intent": "order",
                "medicationCodeableConcept": cc(RXNORM, "309362", "clopidogrel 75 MG Oral Tablet"),
                "subject": {"reference": PAT},
                "encounter": {"reference": u(11)},
                "authoredOn": "2022-05-12T09:00:00-04:00",
                "reasonReference": [{"reference": u(21)}],
            },
        ),
        entry(
            u(32),
            {
                "resourceType": "MedicationRequest",
                "status": "active",
                "intent": "order",
                "medicationReference": {"reference": u(33)},
                "subject": {"reference": PAT},
                "encounter": {"reference": u(13)},
                "authoredOn": "2023-02-20T11:15:00-05:00",
            },
        ),
        entry(
            u(33),
            {"resourceType": "Medication", "code": cc(RXNORM, "197806", "Ibuprofen 600 MG Oral Tablet")},
        ),
        creatinine(40, 10, "2021-03-01T09:10:00-05:00", 0.9),
        creatinine(41, 12, "2022-06-14T10:10:00-04:00", 1.2),
        creatinine(42, 13, "2023-02-20T11:10:00-05:00", 1.6),
        entry(
            u(43),
            {
                "resourceType": "Observation",
                "status": "final",
                "code": cc(LOINC, "85354-9", "Blood pressure panel with all children optional"),
                "subject": {"reference": PAT},
                "encounter": {"reference": u(10)},
                "effectiveDateTime": "2021-03-01T09:05:00-05:00",
                "component": [
                    {
                        "code": cc(LOINC, "8480-6", "Systolic blood pressure"),
                        "valueQuantity": {"value": 152, "unit": "mm[Hg]"},
                    },
                    {
                        "code": cc(LOINC, "8462-4", "Diastolic blood pressure"),
                        "valueQuantity": {"value": 96, "unit": "mm[Hg]"},
                    },
                ],
            },
        ),
        entry(
            u(44),
            {
                "resourceType": "Observation",
                "status": "final",
                "code": cc(LOINC, "72166-2", "Tobacco smoking status"),
                "subject": {"reference": PAT},
                "encounter": {"reference": u(10)},
                "effectiveDateTime": "2021-03-01T09:05:00-05:00",
                "valueCodeableConcept": cc(SNOMED, "266919005", "Never smoked tobacco"),
            },
        ),
        entry(
            u(50),
            {
                "resourceType": "DiagnosticReport",
                "status": "final",
                "code": cc(LOINC, "24323-8", "Comprehensive metabolic 2000 panel - Serum or Plasma"),
                "subject": {"reference": PAT},
                "encounter": {"reference": u(13)},
                "effectiveDateTime": "2023-02-20T11:10:00-05:00",
                "result": [
                    {"reference": u(42)},
                    {"reference": "urn:uuid:ffffffff-0000-4000-8000-000000000999"},
                ],
            },
        ),
        entry(
            u(60),
            {
                "resourceType": "Procedure",
                "status": "completed",
                "code": cc(SNOMED, "77477000", "Computed tomography of head"),
                "subject": {"reference": PAT},
                "encounter": {"reference": u(11)},
                "performedPeriod": {"start": "2022-05-10T15:00:00-04:00", "end": "2022-05-10T15:30:00-04:00"},
                "reasonReference": [{"reference": u(21)}],
            },
        ),
        entry(
            u(70),
            {
                "resourceType": "DocumentReference",
                "status": "current",
                "type": [cc(LOINC, "34117-2", "History and physical note")],
                "subject": {"reference": PAT},
                "date": "2022-06-14T10:40:00-04:00",
                "author": [PRAC_REF],
                "content": [
                    {
                        "attachment": {
                            "contentType": "text/plain; charset=utf-8",
                            "data": base64.b64encode(NOTE_TEXT.encode()).decode(),
                        }
                    }
                ],
                "context": {
                    "encounter": [{"reference": u(12)}],
                    "period": {"start": "2022-06-14T10:00:00-04:00"},
                },
            },
        ),
        entry(
            u(80),
            {
                "resourceType": "Claim",
                "status": "active",
                "patient": {"reference": PAT},
                "created": "2021-03-01T09:30:00-05:00",
            },
        ),
    ]
    return {"resourceType": "Bundle", "type": "transaction", "entry": entries}


def practitioner_bundle() -> dict:
    return {
        "resourceType": "Bundle",
        "type": "batch",
        "entry": [
            entry(
                u(900),
                {
                    "resourceType": "Practitioner",
                    "identifier": [{"system": NPI, "value": "9999990001"}],
                    "name": [{"family": "Practitioner", "given": ["Test"], "prefix": ["Dr."]}],
                },
            )
        ],
    }


if __name__ == "__main__":
    (HERE / "patient_small.json").write_text(json.dumps(patient_bundle(), indent=1) + "\n")
    (HERE / "practitioners_small.json").write_text(json.dumps(practitioner_bundle(), indent=1) + "\n")
    print("wrote patient_small.json, practitioners_small.json")
