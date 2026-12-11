"""Minimal bundles in the shapes Synthea v4.0.0 writes, one test per shape the converter must handle.

Each bundle copies the structure seen in a real v4.0.0 bundle (inspected on 2026-12-11), cut down
to the fields that matter. All values are made up.
"""

from __future__ import annotations

import base64

from medigraph.fhir import US_CORE_CAREPLAN_CATEGORY, build_graph
from medigraph.graph import Graph

SCT = "http://snomed.info/sct"
LOINC = "http://loinc.org"
RX = "http://www.nlm.nih.gov/research/umls/rxnorm"
NPI = "http://hl7.org/fhir/sid/us-npi"
SYN = "https://github.com/synthetichealth/synthea"
P_ID = "aaaaaaaa-0000-0000-0000-000000000001"
E_ID = "aaaaaaaa-0000-0000-0000-000000000002"
PAT, ENC = f"Patient/{P_ID}", f"Encounter/{E_ID}"


def urn(rid: str) -> dict:
    return {"reference": f"urn:uuid:{rid}"}


def tx(*resources: dict) -> dict:
    """A Synthea patient bundle: a transaction with urn:uuid fullUrls and POST requests."""
    return {
        "resourceType": "Bundle",
        "type": "transaction",
        "entry": [
            {
                "fullUrl": f"urn:uuid:{r['id']}",
                "resource": r,
                "request": {"method": "POST", "url": r["resourceType"]},
            }
            for r in resources
        ],
    }


def batch(*resources: dict) -> dict:
    """A Synthea provider bundle (hospitalInformation / practitionerInformation): a batch."""
    return {
        "resourceType": "Bundle",
        "type": "batch",
        "entry": [
            {"fullUrl": f"urn:uuid:{r['id']}", "resource": r, "request": {"method": "POST"}}
            for r in resources
        ],
    }


PATIENT = {
    "resourceType": "Patient",
    "id": P_ID,
    "identifier": [
        {"system": SYN, "value": P_ID},
        {
            "type": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/v2-0203", "code": "MR"}]},
            "system": "http://hospital.smarthealthit.org",
            "value": P_ID,
        },
    ],
    "gender": "female",
    "birthDate": "1960-05-01",
}
ENCOUNTER = {
    "resourceType": "Encounter",
    "id": E_ID,
    "status": "finished",
    "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "AMB"},
    "type": [{"coding": [{"system": SCT, "code": "162673000", "display": "General examination"}]}],
    "subject": urn(P_ID),
    "participant": [{"individual": {"reference": f"Practitioner?identifier={NPI}|9999999999"}}],
    "period": {"start": "2020-01-02T10:00:00-05:00", "end": "2020-01-02T10:30:00-05:00"},
    "location": [{"location": {"reference": f"Location?identifier={SYN}|loc-1"}}],
    "serviceProvider": {"reference": f"Organization?identifier={SYN}|org-1"},
}
ORG = {"resourceType": "Organization", "id": "org-1", "identifier": [{"system": SYN, "value": "org-1"}]}
LOC = {
    "resourceType": "Location",
    "id": "loc-1",
    "identifier": [{"system": SYN, "value": "loc-1"}],
    "managingOrganization": {"identifier": {"system": SYN, "value": "org-1"}},
}
DOC = {
    "resourceType": "Practitioner",
    "id": "doc-1",
    "identifier": [{"system": NPI, "value": "9999999999"}],
}
ROLE = {
    "resourceType": "PractitionerRole",
    "id": "role-1",
    "practitioner": {"identifier": {"system": NPI, "value": "9999999999"}},
    "organization": {"identifier": {"system": SYN, "value": "org-1"}},
    "location": [{"identifier": {"system": SYN, "value": "loc-1"}}],
}


def build(*resources: dict) -> tuple[Graph, object]:
    return build_graph([tx(PATIENT, ENCOUNTER, *resources), batch(ORG, LOC), batch(DOC, ROLE)])


def test_urn_uuid_and_conditional_references_resolve_across_bundles() -> None:
    g, report = build()
    assert g.has_edge(PAT, "HAS_ENCOUNTER", ENC)
    assert g.has_edge(ENC, "PERFORMED_BY", "Practitioner/doc-1")
    assert g.has_edge(ENC, "PERFORMED_BY", "Organization/org-1")
    assert not report.unresolved_references


def test_identifier_only_references_in_provider_bundles_make_no_stubs() -> None:
    """PractitionerRole links are identifier references; the converter does not turn them into edges."""
    g, report = build()
    assert not report.unresolved_references
    assert not g.out_edges("PractitionerRole/role-1")
    # Location.managingOrganization goes through the generic managingOrganization rule
    assert g.has_edge("Location/loc-1", "PERFORMED_BY", "Organization/org-1")


def test_note_with_charset_content_type_is_decoded() -> None:
    text = "2020-01-02\n\n# Chief Complaint\n- Cough\n"
    data = base64.b64encode(text.encode()).decode()
    doc = {
        "resourceType": "DocumentReference",
        "id": "note-1",
        "identifier": [{"system": "urn:ietf:rfc:3986", "value": "urn:uuid:report-1"}],
        "status": "superseded",
        "type": {"coding": [{"system": LOINC, "code": "34117-2"}, {"system": LOINC, "code": "51847-2"}]},
        "subject": urn(P_ID),
        "date": "2020-01-02T10:00:00.342-05:00",
        "author": [{"reference": f"Practitioner?identifier={NPI}|9999999999"}],
        "custodian": {"reference": f"Organization?identifier={SYN}|org-1"},
        "content": [{"attachment": {"contentType": "text/plain; charset=utf-8", "data": data}}],
        "context": {"encounter": [urn(E_ID)], "period": {"start": "2020-01-02T10:00:00-05:00"}},
    }
    g, report = build(doc)
    note = g.node("DocumentReference/note-1")
    assert note.label == "Note" and note.props["text"] == text
    assert note.props["status"] == "superseded" and not note.props.get("negated")
    assert note.props["start_source"] == "date"
    assert g.has_edge("DocumentReference/note-1", "DURING", ENC)
    assert g.has_edge("DocumentReference/note-1", "PERFORMED_BY", "Practitioner/doc-1")
    assert report.notes_decoded == 1


INJECTED_TAG = {"system": "https://github.com/supermax01/medigraph/synthetic", "code": "injected-note-fact"}


def test_note_tags_prop() -> None:
    """Injected notes (M5) carry a meta.tag and a description; both reach the Note node."""
    doc = {
        "resourceType": "DocumentReference",
        "id": "inj-1",
        "meta": {"tag": [INJECTED_TAG, {"code": "no-system"}]},  # the tag docs/IMPLEMENTATION.md 4.3 plans
        "description": "SYNTHETIC injected note-only fact (medigraph)",
        "status": "current",
        "subject": urn(P_ID),
        "content": [{"attachment": {"contentType": "text/plain", "data": base64.b64encode(b"x").decode()}}],
    }
    g, _ = build(doc)
    note = g.node("DocumentReference/inj-1")
    assert note.props["tags"] == ["https://github.com/supermax01/medigraph/synthetic|injected-note-fact"]
    assert note.props["description"] == "SYNTHETIC injected note-only fact (medigraph)"
    plain = {**doc, "id": "plain-1", "meta": {}, "description": ""}
    g, _ = build(plain)
    assert "tags" not in g.node("DocumentReference/plain-1").props  # Synthea's own notes carry no tag
    assert "description" not in g.node("DocumentReference/plain-1").props


def test_medication_request_with_medication_reference_entry() -> None:
    med = {
        "resourceType": "Medication",
        "id": "med-1",
        "code": {"coding": [{"system": RX, "code": "1736854", "display": "Cisplatin 50 MG Injection"}]},
        "status": "active",
    }
    mr = {
        "resourceType": "MedicationRequest",
        "id": "mr-1",
        "status": "stopped",
        "intent": "order",
        "medicationReference": urn("med-1"),
        "subject": urn(P_ID),
        "encounter": urn(E_ID),
        "authoredOn": "2020-01-02T10:00:00-05:00",
        "requester": {"reference": f"Practitioner?identifier={NPI}|9999999999"},
    }
    g, report = build(med, mr)
    assert g.has_edge("MedicationRequest/mr-1", "CODED_AS", "Concept/RXNORM|1736854")
    assert g.node("MedicationRequest/mr-1").props["display"] == "Cisplatin 50 MG Injection"
    assert not any(n.label == "Medication" for n in g.nodes)
    assert report.resources_seen["Medication"] == 1 and not report.unresolved_references


def test_imaging_study_series_codings() -> None:
    cid29 = "http://dicom.nema.org/medical/dicom/current/output/chtml/part16/sect_CID_29.html"
    img = {
        "resourceType": "ImagingStudy",
        "id": "img-1",
        "status": "available",
        "subject": urn(P_ID),
        "encounter": urn(E_ID),
        "started": "2020-01-02T10:10:00-05:00",
        "procedureCode": [{"coding": [{"system": SCT, "code": "16335031000119103"}]}],
        "location": {"reference": f"Location?identifier={SYN}|loc-1"},
        "series": [
            {
                "uid": "1.2.3",
                "modality": {"system": cid29, "code": "CT", "display": "Computed Tomography"},
                "bodySite": {"system": SCT, "code": "51185008"},
                "instance": [{"uid": "1.2.3.1", "sopClass": {"system": "urn:ietf:rfc:3986", "code": "x"}}],
            }
        ],
    }
    g, _ = build(img)
    n = "ImagingStudy/img-1"
    assert g.has_edge(PAT, "HAS_IMAGING", n)
    assert g.has_edge(n, "CODED_AS", "Concept/SNOMED|16335031000119103")
    assert g.has_edge(n, "MODALITY", "Concept/DICOM-CID29|CT")
    assert g.node("Concept/DICOM-CID29|CT").props["system_uri"] == cid29
    assert g.has_edge(n, "BODY_SITE", "Concept/SNOMED|51185008")
    assert g.node(n).props["effective_start"] == "2020-01-02T10:10:00-05:00"


def test_device_and_supply_delivery_use_patient_not_subject() -> None:
    dev = {
        "resourceType": "Device",
        "id": "dev-1",
        "status": "active",
        "type": {"coding": [{"system": SCT, "code": "337414009"}]},
        "patient": urn(P_ID),
    }
    sup = {
        "resourceType": "SupplyDelivery",
        "id": "sup-1",
        "status": "completed",
        "patient": urn(P_ID),
        "type": {
            "coding": [{"system": "http://terminology.hl7.org/CodeSystem/supply-item-type", "code": "device"}]
        },
        "suppliedItem": {
            "quantity": {"value": 50},
            "itemCodeableConcept": {"coding": [{"system": SCT, "code": "1"}]},
        },
        "occurrenceDateTime": "2020-01-02T10:00:00-05:00",
    }
    g, _ = build(dev, sup)
    assert g.has_edge(PAT, "HAS_DEVICE", "Device/dev-1")
    assert g.has_edge("Device/dev-1", "CODED_AS", "Concept/SNOMED|337414009")
    assert g.has_edge(PAT, "SUPPLIED", "SupplyDelivery/sup-1")
    assert g.has_edge("SupplyDelivery/sup-1", "CODED_AS", "Concept/SNOMED|1")


def test_condition_icd10_only_coding_and_category() -> None:
    """Synthea v4.0.0 codes some (dental, oncology) conditions with ICD-10 only, no SNOMED."""
    cond = {
        "resourceType": "Condition",
        "id": "c-1",
        "clinicalStatus": {"coding": [{"code": "active"}]},
        "verificationStatus": {"coding": [{"code": "confirmed"}]},
        "category": [{"coding": [{"code": "encounter-diagnosis"}]}],
        "code": {"coding": [{"system": "http://hl7.org/fhir/sid/icd-10", "code": "K02.9"}], "text": "Caries"},
        "subject": urn(P_ID),
        "encounter": urn(E_ID),
        "onsetDateTime": "2020-01-02T10:00:00-05:00",
        "recordedDate": "2020-01-02T10:00:00-05:00",
    }
    g, _ = build(cond)
    n = g.node("Condition/c-1")
    assert g.has_edge(n.id, "CODED_AS", "Concept/ICD10|K02.9")
    assert n.props["category"] == "encounter-diagnosis"
    assert n.props["clinical_status"] == "active" and n.props["display"] == "Caries"


def test_observation_category_component_and_coded_value() -> None:
    bp = {
        "resourceType": "Observation",
        "id": "bp-1",
        "status": "final",
        "category": [{"coding": [{"code": "vital-signs"}]}],
        "code": {"coding": [{"system": LOINC, "code": "85354-9"}]},
        "subject": urn(P_ID),
        "encounter": urn(E_ID),
        "effectiveDateTime": "2020-01-02T10:00:00-05:00",
        "component": [
            {"code": {"coding": [{"system": LOINC, "code": "8480-6"}]}, "valueQuantity": {"value": 120}}
        ],
    }
    smoke = {
        "resourceType": "Observation",
        "id": "sm-1",
        "status": "final",
        "category": [{"coding": [{"code": "social-history"}]}],
        "code": {"coding": [{"system": LOINC, "code": "72166-2"}]},
        "subject": urn(P_ID),
        "encounter": urn(E_ID),
        "effectiveDateTime": "2020-01-02T10:00:00-05:00",
        "valueCodeableConcept": {"coding": [{"system": SCT, "code": "266919005"}]},
    }
    g, _ = build(bp, smoke)
    assert g.node("Observation/bp-1").props["category"] == "vital-signs"
    assert g.node("Observation/bp-1").props["components"][0]["value"] == 120
    assert g.node("Observation/sm-1").props["category"] == "social-history"
    assert g.has_edge("Observation/sm-1", "HAS_VALUE", "Concept/SNOMED|266919005")


def test_encounter_reason_code_without_reason_reference() -> None:
    enc = {**ENCOUNTER, "id": "e-2", "reasonCode": [{"coding": [{"system": SCT, "code": "444814009"}]}]}
    g, _ = build(enc)
    assert g.has_edge("Encounter/e-2", "REASON", "Concept/SNOMED|444814009")


def test_careplan_us_core_category_is_not_its_code() -> None:
    plan = {
        "resourceType": "CarePlan",
        "id": "cp-1",
        "status": "active",
        "intent": "order",
        "category": [
            {"coding": [{"system": US_CORE_CAREPLAN_CATEGORY, "code": "assess-plan"}]},
            {
                "coding": [{"system": SCT, "code": "735985000", "display": "Diabetes plan"}],
                "text": "Diabetes plan",
            },
        ],
        "subject": urn(P_ID),
        "encounter": urn(E_ID),
        "period": {"start": "2020-01-02T10:00:00-05:00"},
        "careTeam": [urn("ct-1")],
        "addresses": [urn("c-9")],
        "activity": [{"detail": {"code": {"coding": [{"system": SCT, "code": "160670007"}]}}}],
    }
    cond = {
        "resourceType": "Condition",
        "id": "c-9",
        "code": {"coding": [{"system": SCT, "code": "714628002"}]},
        "subject": urn(P_ID),
        "onsetDateTime": "2020-01-02",
    }
    g, _ = build(plan, cond)
    n = g.node("CarePlan/cp-1")
    coded = sorted(e.dst for e in g.out_edges(n.id, "CODED_AS"))
    assert coded == ["Concept/SNOMED|735985000"]
    assert n.props["display"] == "Diabetes plan" and n.props["category"] == "assess-plan"
    assert g.has_edge(n.id, "REASON", "Condition/c-9")


def test_careteam_lists_the_patient_as_a_member() -> None:
    team = {
        "resourceType": "CareTeam",
        "id": "ct-1",
        "status": "active",
        "subject": urn(P_ID),
        "encounter": urn(E_ID),
        "participant": [
            {"member": urn(P_ID)},
            {"member": {"reference": f"Practitioner?identifier={NPI}|9999999999"}},
            {"member": {"reference": f"Organization?identifier={SYN}|org-1"}},
        ],
        "managingOrganization": [{"reference": f"Organization?identifier={SYN}|org-1"}],
    }
    g, report = build(team)
    assert g.has_edge(PAT, "HAS_CARETEAM", "CareTeam/ct-1")
    assert g.has_edge("CareTeam/ct-1", "PERFORMED_BY", "Practitioner/doc-1")
    assert g.has_edge("CareTeam/ct-1", "PERFORMED_BY", PAT)  # kept as Synthea wrote it; counted in stats
    assert not report.unresolved_references


def test_allergy_and_medication_administration() -> None:
    allergy = {
        "resourceType": "AllergyIntolerance",
        "id": "al-1",
        "clinicalStatus": {"coding": [{"code": "active"}]},
        "code": {"coding": [{"system": SCT, "code": "419199007"}]},
        "patient": urn(P_ID),
        "recordedDate": "1975-03-01T10:00:00-05:00",
    }
    ma = {
        "resourceType": "MedicationAdministration",
        "id": "ma-1",
        "status": "completed",
        "medicationCodeableConcept": {"coding": [{"system": RX, "code": "1736854"}]},
        "subject": urn(P_ID),
        "context": urn(E_ID),
        "effectiveDateTime": "2020-01-02T10:00:00-05:00",
        "reasonReference": [urn("c-9")],
    }
    cond = {
        "resourceType": "Condition",
        "id": "c-9",
        "code": {"coding": [{"system": SCT, "code": "254637007"}]},
        "subject": urn(P_ID),
        "onsetDateTime": "2019-12-01",
    }
    g, _ = build(allergy, ma, cond)
    assert g.has_edge(PAT, "HAS_ALLERGY", "AllergyIntolerance/al-1")
    assert g.node("AllergyIntolerance/al-1").props["start_source"] == "recordedDate"
    assert g.has_edge("MedicationAdministration/ma-1", "DURING", ENC)
    assert g.has_edge("MedicationAdministration/ma-1", "REASON", "Condition/c-9")


# ---- Shapes the gold-vs-graph comparison found (docs/eval-disagreements.md G1-G4) ---------------------
# None of these shapes is in the committed cohort; each was found by running the M3e comparison on a
# crafted bundle (tests/test_structural.py::test_gold_and_converter_agree_on_edge_shapes).


def test_period_with_only_an_end_falls_back_to_the_next_start() -> None:
    """G1: a Period with only `end` used to stop the search, leaving no start at all (spec S16)."""
    obs = {
        "resourceType": "Observation",
        "id": "o-end",
        "status": "final",
        "code": {"coding": [{"system": LOINC, "code": "2160-0"}]},
        "subject": urn(P_ID),
        "effectivePeriod": {"end": "2020-01-02T10:20:00Z"},
        "issued": "2020-01-02T10:30:00Z",
    }
    cond = {
        "resourceType": "Condition",
        "id": "c-end",
        "code": {"coding": [{"system": SCT, "code": "44054006"}]},
        "subject": urn(P_ID),
        "onsetPeriod": {"end": "2019-12-01"},
        "recordedDate": "2019-12-15",
    }
    g, _ = build(obs, cond)
    o, c = g.node("Observation/o-end").props, g.node("Condition/c-end").props
    assert o["effective_start"] == "2020-01-02T10:30:00Z" and o["effective_end"] == "2020-01-02T10:20:00Z"
    assert c["effective_start"] == "2019-12-15" and c["start_source"] == "recordedDate"
    assert ENCOUNTER["period"]["start"] == g.node(ENC).props["effective_start"]  # full periods unchanged


def test_immunization_recorded_is_the_fallback_start() -> None:
    """G2: Immunization.recorded is the record-time fallback when there is no occurrenceDateTime (S16)."""
    imm = {
        "resourceType": "Immunization",
        "id": "i-rec",
        "status": "completed",
        "vaccineCode": {"coding": [{"system": "http://hl7.org/fhir/sid/cvx", "code": "140"}]},
        "patient": urn(P_ID),
        "occurrenceString": "last autumn",
        "recorded": "2020-01-02T10:05:00Z",
    }
    g, _ = build(imm)
    props = g.node("Immunization/i-rec").props
    assert props["effective_start"] == "2020-01-02T10:05:00Z" and props["start_source"] == "recorded"


def test_careplan_mixed_category_drops_only_the_us_core_coding() -> None:
    """G3: a category CodeableConcept that holds the US Core classifier and a real code (S14)."""
    plan = {
        "resourceType": "CarePlan",
        "id": "cp-mixed",
        "status": "active",
        "intent": "plan",
        "category": [
            {
                "coding": [
                    {"system": US_CORE_CAREPLAN_CATEGORY, "code": "assess-plan"},
                    {"system": SCT, "code": "735985000", "display": "Diabetes plan"},
                ]
            }
        ],
        "subject": urn(P_ID),
        "period": {"start": "2020-01-02"},
    }
    g, _ = build(plan)
    n = g.node("CarePlan/cp-mixed")
    assert [e.dst for e in g.out_edges(n.id, "CODED_AS")] == ["Concept/SNOMED|735985000"]
    assert n.props["category"] == "assess-plan" and n.props["display"] == "Diabetes plan"


def test_ambiguous_conditional_reference_makes_a_stub_not_an_arbitrary_edge() -> None:
    """G4: two practitioners with one NPI; the reference used to resolve to whichever was indexed last."""
    twin = {**DOC, "id": "doc-2"}
    g, report = build_graph([tx(PATIENT, ENCOUNTER), batch(ORG, LOC), batch(DOC, twin, ROLE)])
    targets = {e.dst for e in g.out_edges(ENC, "PERFORMED_BY")}
    assert "Practitioner/doc-1" not in targets and "Practitioner/doc-2" not in targets
    stub = f"Unresolved/Practitioner?identifier={NPI}|9999999999"
    assert stub in targets and g.node(stub).props["unresolved"] is True
    assert report.unresolved_references["Practitioner"] >= 1
    assert "Organization/org-1" in targets  # the unambiguous reference still resolves


# ---- Converter divergences from the spec found by review of M3e (docs/eval-disagreements.md G5, G6) ----
# Neither shape is in the committed cohort (it has no duplicate resources). Each test also runs gold on
# the same bundle, since the spec says both sides follow the same identity rules.
def _collection(*resources: dict) -> dict:
    return {
        "resourceType": "Bundle",
        "type": "collection",
        "entry": [{"fullUrl": f"urn:uuid:{r['id']}", "resource": r} for r in resources],
    }


def _gold_and_graph(bundle: dict) -> tuple[object, Graph, dict]:
    import copy

    from medigraph.eval.metrics import structural_metrics
    from medigraph.gold.facts import gold_facts

    gold = gold_facts([copy.deepcopy(bundle)])
    g, _ = build_graph([copy.deepcopy(bundle)])
    return gold, g, structural_metrics(gold, g)


def _condition_copy(version: str, onset: str, updated: str = "2021-01-01T00:00:00Z") -> dict:
    return {
        "resourceType": "Condition",
        "id": "c",
        "meta": {"versionId": version, "lastUpdated": updated},
        "subject": {"reference": "urn:uuid:p"},
        "code": {"coding": [{"system": SCT, "code": "44054006"}]},
        "onsetDateTime": onset,
    }


def test_duplicate_tie_keeps_later_copy() -> None:
    """G5, review finding "Converter breaks the duplicate rule in eval-spec S4 (versionId compared as
    text; ties keep the earlier copy)".

    Two copies with the same lastUpdated: S4 keeps the copy later in input order. The converter used to
    break the tie on versionId compared as text ('9' > '10') and kept v9 (completeness 4/5 against gold,
    START_TIME missed).
    """
    patient = {"resourceType": "Patient", "id": "p"}
    v9, v10 = _condition_copy("9", "2020-06-01"), _condition_copy("10", "2020-01-01")
    for first, second in ((v9, v10), (v10, v9)):
        gold, g, m = _gold_and_graph(_collection(patient, first, second))
        assert g.node("Condition/c").props["effective_start"] == second["onsetDateTime"]  # the later copy
        starts = {f.dst for f in gold.facts if f.type == "START_TIME" and f.src == "Condition/c"}
        assert starts == {f"{second['onsetDateTime']}T00:00:00.000000Z"}  # gold keeps the same copy
        sc = m["structured_completeness"]
        assert sc["matched"] == sc["total"], sc["miss_examples"]
        assert m["graph_edges_without_gold_fact"]["by_type"] == {}
    # lastUpdated still decides when it differs, whatever the versionId says or the input order is
    older = _condition_copy("10", "2020-06-01", updated="2020-12-31T23:59:59Z")
    newer = _condition_copy("9", "2020-01-01", updated="2021-01-01T00:00:00+00:00")
    for order in ((older, newer), (newer, older)):
        _, g, m = _gold_and_graph(_collection(patient, *order))
        assert g.node("Condition/c").props["effective_start"] == "2020-01-01"
        assert m["structured_completeness"]["matched"] == m["structured_completeness"]["total"]


def test_discarded_duplicate_identifier_does_not_resolve() -> None:
    """G6, review finding "Converter resolves a conditional reference through an identifier that only
    the discarded duplicate carried".

    Practitioner/d1 appears twice: the older copy has NPI 7, the newer copy none. The converter used to
    register identifiers from every copy, so `Practitioner?identifier=npi|7` made a PERFORMED_BY edge
    to d1, whose kept copy has no such identifier. Gold (S4, S5) finds it unresolved.
    """
    npi = "urn:npi"
    patient = {"resourceType": "Patient", "id": "p"}
    old_d1 = {
        "resourceType": "Practitioner",
        "id": "d1",
        "meta": {"lastUpdated": "2020-01-01T00:00:00Z"},
        "identifier": [{"system": npi, "value": "7"}],
    }
    new_d1 = {"resourceType": "Practitioner", "id": "d1", "meta": {"lastUpdated": "2021-01-01T00:00:00Z"}}
    enc = {
        "resourceType": "Encounter",
        "id": "e1",
        "subject": {"reference": "urn:uuid:p"},
        "period": {"start": "2021-02-01T10:00:00Z"},
        "participant": [{"individual": {"reference": f"Practitioner?identifier={npi}|7"}}],
    }
    for order in ((old_d1, new_d1), (new_d1, old_d1)):
        gold, g, m = _gold_and_graph(_collection(patient, *order, enc))
        targets = {e.dst for e in g.out_edges("Encounter/e1", "PERFORMED_BY")}
        assert targets == {f"Unresolved/Practitioner?identifier={npi}|7"}, targets
        assert gold.counts["unresolved_by_element"] == {"Encounter.participant.individual": 1}
        assert m["graph_edges_without_gold_fact"]["by_type"] == {}
    # A newer copy that changes the identifier must not leave the old one behind as "ambiguous" either:
    # d2 is then the only kept resource with NPI 7, and both sides resolve the reference to it.
    renumbered = {**new_d1, "identifier": [{"system": npi, "value": "8"}]}
    d2 = {"resourceType": "Practitioner", "id": "d2", "identifier": [{"system": npi, "value": "7"}]}
    gold, g, m = _gold_and_graph(_collection(patient, old_d1, renumbered, d2, enc))
    assert {e.dst for e in g.out_edges("Encounter/e1", "PERFORMED_BY")} == {"Practitioner/d2"}
    sc = m["structured_completeness"]
    assert sc["by_type"]["PERFORMED_BY"]["matched"] == sc["by_type"]["PERFORMED_BY"]["total"] == 1
    assert m["graph_edges_without_gold_fact"]["by_type"] == {}


def test_condition_verification_status_entered_in_error_makes_no_node_or_fact() -> None:
    """Trap-fixture finding (docs/eval-disagreements.md, Q1): eval-spec S10 named only ``status``, but a
    Condition (or AllergyIntolerance) says "entered in error" with ``verificationStatus``. Gold and the
    converter both kept such a Condition, so it could be a "first diagnosis". S10 now covers both forms;
    neither side lifts the record."""
    patient = {"resourceType": "Patient", "id": "p"}
    wrong = {
        "resourceType": "Condition",
        "id": "c-err",
        "verificationStatus": {
            "coding": [
                {
                    "system": "http://terminology.hl7.org/CodeSystem/condition-ver-status",
                    "code": "entered-in-error",
                }
            ]
        },
        "code": {"coding": [{"system": SCT, "code": "714628002"}]},
        "subject": {"reference": "urn:uuid:p"},
        "onsetDateTime": "2019-06-01",
    }
    right = {**wrong, "id": "c-ok", "verificationStatus": {"coding": [{"code": "confirmed"}]}}
    gold, g, m = _gold_and_graph(_collection(patient, wrong, right))
    assert "Condition/c-err" not in g and "Condition/c-ok" in g
    assert not [f for f in gold.facts if "Condition/c-err" in (f.src, f.dst)]
    assert gold.counts["entered_in_error"] == {"Condition": 1}
    assert m["structured_completeness"]["micro"] == 1.0
    assert m["graph_edges_without_gold_fact"]["by_type"] == {}
