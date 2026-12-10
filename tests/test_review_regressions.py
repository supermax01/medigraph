"""One test per defect confirmed in the first independent review of the core (2026-12-10)."""

from __future__ import annotations

import base64
import json

import pytest

from medigraph import cli
from medigraph.fhir import build_graph
from medigraph.graph import Graph, GraphError
from medigraph.query import events, patients, series, started_after
from medigraph.temporal import add_time_edges
from tests.conftest import FIX, NOTE, PAT

RX = "http://www.nlm.nih.gov/research/umls/rxnorm"
LOINC = "http://loinc.org"


def bundle(*resources: dict, btype: str = "collection") -> dict:
    return {"resourceType": "Bundle", "type": btype, "entry": [{"resource": r} for r in resources]}


P = {"resourceType": "Patient", "id": "p"}
E = {
    "resourceType": "Encounter",
    "id": "e",
    "subject": {"reference": "Patient/p"},
    "period": {"start": "2020-01-01"},
}


def obs(oid: str, when: str | None, *codes: str, value: float | None = None) -> dict:
    r: dict = {
        "resourceType": "Observation",
        "id": oid,
        "subject": {"reference": "Patient/p"},
        "code": {"coding": [{"system": LOINC, "code": c} for c in codes]},
    }
    if when:
        r["effectiveDateTime"] = when
    if value is not None:
        r["valueQuantity"] = {"value": value}
    return r


def test_single_identifier_object_does_not_crash() -> None:
    comp = {
        "resourceType": "Composition",
        "id": "c1",
        "identifier": {"system": "urn:ietf:rfc:3986", "value": "urn:uuid:x"},
        "subject": {"reference": "Patient/p"},
    }
    g, _ = build_graph(bundle(P, comp, btype="document"))
    assert g.has_edge("Patient/p", "HAS_RECORD", "Composition/c1")


def test_medication_administration_context_is_the_encounter() -> None:
    ma = {
        "resourceType": "MedicationAdministration",
        "id": "ma",
        "status": "completed",
        "subject": {"reference": "Patient/p"},
        "context": {"reference": "Encounter/e"},
        "medicationCodeableConcept": {"coding": [{"system": RX, "code": "1"}]},
        "effectiveDateTime": "2020-01-01T10:00:00Z",
    }
    g, _ = build_graph(bundle(P, E, ma))
    edge = next(e for e in g.out_edges("MedicationAdministration/ma", "DURING"))
    assert edge.dst == "Encounter/e" and edge.provenance.path == "MedicationAdministration.context"


def test_careteam_members_and_managing_org() -> None:
    org = {"resourceType": "Organization", "id": "o"}
    pr = {"resourceType": "Practitioner", "id": "d"}
    ct = {
        "resourceType": "CareTeam",
        "id": "ct",
        "subject": {"reference": "Patient/p"},
        "participant": [{"member": {"reference": "Practitioner/d"}}],
        "managingOrganization": [{"reference": "Organization/o"}],
    }
    g, _ = build_graph(bundle(P, org, pr, ct))
    assert g.has_edge("CareTeam/ct", "PERFORMED_BY", "Practitioner/d")
    assert g.has_edge("CareTeam/ct", "PERFORMED_BY", "Organization/o")


def test_single_reference_performer_and_author() -> None:
    pr = {"resourceType": "Practitioner", "id": "d"}
    mr = {
        "resourceType": "MedicationRequest",
        "id": "m",
        "subject": {"reference": "Patient/p"},
        "performer": {"reference": "Practitioner/d"},
    }
    cp = {
        "resourceType": "CarePlan",
        "id": "cp",
        "subject": {"reference": "Patient/p"},
        "author": {"reference": "Practitioner/d"},
    }
    g, _ = build_graph(bundle(P, pr, mr, cp))
    assert g.has_edge("MedicationRequest/m", "PERFORMED_BY", "Practitioner/d")
    assert g.has_edge("CarePlan/cp", "PERFORMED_BY", "Practitioner/d")


def test_contained_medications_are_used_and_never_merged_across_orders() -> None:
    def order(oid: str, code: str) -> dict:
        return {
            "resourceType": "MedicationRequest",
            "id": oid,
            "subject": {"reference": "Patient/p"},
            "contained": [
                {
                    "resourceType": "Medication",
                    "id": "med",
                    "code": {"coding": [{"system": RX, "code": code}]},
                }
            ],
            "medicationReference": {"reference": "#med"},
        }

    g, report = build_graph(bundle(P, order("a", "111"), order("b", "222")))
    assert g.has_edge("MedicationRequest/a", "CODED_AS", "Concept/RXNORM|111")
    assert g.has_edge("MedicationRequest/b", "CODED_AS", "Concept/RXNORM|222")
    assert not g.has_edge("MedicationRequest/a", "CODED_AS", "Concept/RXNORM|222")
    assert not report.unresolved_references


def test_dangling_contained_refs_are_scoped_to_their_owner() -> None:
    def order(oid: str) -> dict:
        return {
            "resourceType": "MedicationRequest",
            "id": oid,
            "subject": {"reference": "Patient/p"},
            "requester": {"reference": "#gone"},
        }

    g, report = build_graph(bundle(P, order("a"), order("b")))
    stubs = sorted(n.id for n in g.nodes if n.props.get("unresolved"))
    assert stubs == ["Unresolved/MedicationRequest/a#gone", "Unresolved/MedicationRequest/b#gone"]
    assert report.unresolved_references["Unknown"] == 2


def test_logical_identifier_references() -> None:
    pr = {"resourceType": "Practitioner", "id": "d", "identifier": [{"system": "npi", "value": "1"}]}
    enc = {
        "resourceType": "Encounter",
        "id": "e2",
        "subject": {"reference": "Patient/p"},
        "participant": [{"individual": {"identifier": {"system": "npi", "value": "1"}}}],
        "serviceProvider": {"type": "Organization", "identifier": {"system": "x", "value": "missing"}},
    }
    g, report = build_graph(bundle(P, pr, enc))
    assert g.has_edge("Encounter/e2", "PERFORMED_BY", "Practitioner/d")
    assert report.unresolved_references["Organization"] == 1


def test_condition_abatement_variants() -> None:
    def cond(cid: str, **extra: object) -> dict:
        return {
            "resourceType": "Condition",
            "id": cid,
            "subject": {"reference": "Patient/p"},
            "onsetDateTime": "2020-01-01",
            **extra,
        }

    g, _ = build_graph(
        bundle(
            P,
            cond("a", abatementPeriod={"start": "2020-02-01", "end": "2020-03-01"}),
            cond("b", abatementBoolean=True),
            cond("c", abatementString="childhood"),
            {
                "resourceType": "Condition",
                "id": "d",
                "subject": {"reference": "Patient/p"},
                "onsetAge": {"value": 5},
                "abatementDateTime": "2021-01-01",
                "recordedDate": "2019-06-01",
            },
            cond("e"),
        )
    )
    assert g.node("Condition/a").props["effective_end"] == "2020-03-01"
    assert g.node("Condition/b").props["abated"] and g.node("Condition/c").props["abated"]
    d = g.node("Condition/d").props
    assert d["effective_end"] == "2021-01-01" and d["start_source"] == "recordedDate"
    assert "abated" not in g.node("Condition/e").props


def test_imaging_study_time_and_codes() -> None:
    img = {
        "resourceType": "ImagingStudy",
        "id": "i",
        "subject": {"reference": "Patient/p"},
        "started": "2020-05-01T10:00:00Z",
        "procedureCode": [{"coding": [{"system": "http://snomed.info/sct", "code": "77477000"}]}],
        "series": [{"modality": {"system": "http://dicom.nema.org/resources/ontology/DCM", "code": "CT"}}],
    }
    g, _ = build_graph(bundle(P, img))
    n = g.node("ImagingStudy/i")
    assert n.props["effective_start"] == "2020-05-01T10:00:00Z"
    assert g.has_edge("ImagingStudy/i", "CODED_AS", "Concept/SNOMED|77477000")
    assert g.has_edge("ImagingStudy/i", "MODALITY", "Concept/DCM|CT")


def test_do_not_perform_is_not_a_prescription() -> None:
    def mr(mid: str, when: str, **extra: object) -> dict:
        return {
            "resourceType": "MedicationRequest",
            "id": mid,
            "subject": {"reference": "Patient/p"},
            "authoredOn": when,
            "medicationCodeableConcept": {"coding": [{"system": RX, "code": "9"}]},
            **extra,
        }

    g, report = build_graph(
        bundle(
            P,
            mr("give", "2020-01-01"),
            mr("dont", "2020-02-01", doNotPerform=True),
            mr("oops", "2020-03-01", status="entered-in-error"),
        )
    )
    add_time_edges(g)
    assert g.has_edge("Patient/p", "NOT_PRESCRIBED", "MedicationRequest/dont")
    assert not g.has_edge("Patient/p", "PRESCRIBED", "MedicationRequest/dont")
    assert "MedicationRequest/oops" not in g
    assert report.resources_negated["MedicationRequest"] == 1
    assert report.resources_entered_in_error["MedicationRequest"] == 1
    assert [e.id for e in events(g, "Patient/p", label="MedicationRequest")] == ["MedicationRequest/give"]
    assert len(events(g, "Patient/p", label="MedicationRequest", include_negated=True)) == 2
    assert not g.out_edges("MedicationRequest/give", "NEXT_IN_SERIES")


def test_base64_with_line_breaks_decodes() -> None:
    doc = {
        "resourceType": "DocumentReference",
        "id": "n",
        "subject": {"reference": "Patient/p"},
        "content": [
            {
                "attachment": {
                    "contentType": "text/plain",
                    "data": base64.encodebytes(("x" * 200).encode()).decode(),
                }
            }
        ],
    }
    g, report = build_graph(bundle(P, doc))
    assert g.node("DocumentReference/n").props["text"] == "x" * 200
    assert report.notes_undecodable == 0


def test_note_by_url_to_binary_and_unresolved_url_counted() -> None:
    binary = {
        "resourceType": "Binary",
        "id": "b",
        "contentType": "text/plain",
        "data": base64.b64encode(b"hello").decode(),
    }
    doc = {
        "resourceType": "DocumentReference",
        "id": "n",
        "subject": {"reference": "Patient/p"},
        "content": [{"attachment": {"contentType": "text/plain", "url": "Binary/b"}}],
    }
    doc2 = {
        "resourceType": "DocumentReference",
        "id": "n2",
        "subject": {"reference": "Patient/p"},
        "content": [{"attachment": {"contentType": "text/plain", "url": "Binary/none"}}],
    }
    g, report = build_graph(bundle(P, binary, doc, doc2))
    assert g.node("DocumentReference/n").props["text"] == "hello"
    assert report.notes_url_unresolved == 1


def test_series_uses_every_coding_and_time_order() -> None:
    g, _ = build_graph(
        bundle(
            P,
            obs("z", "2021-01-01", "A", "B", value=1),
            obs("a", "2023-01-01", "B", value=3),
            obs("m", "2022-01-01", "A", value=2),
            obs("u", None, "B", value=9),
        )
    )
    # without time edges, and with ids out of time order
    assert [e.id for e in series(g, "Patient/p", "Concept/LOINC|B")] == [
        "Observation/z",
        "Observation/a",
        "Observation/u",
    ]
    add_time_edges(g)
    assert g.has_edge("Observation/z", "NEXT_IN_SERIES", "Observation/a")  # chain for B
    assert g.has_edge("Observation/z", "NEXT_IN_SERIES", "Observation/m")  # chain for A


def test_rerunning_time_edges_after_extending_rebuilds_chains() -> None:
    g, _ = build_graph(bundle(P, obs("o1", "2020-01-01", "X"), obs("o3", "2022-01-01", "X")))
    add_time_edges(g)
    build_graph(bundle(obs("o2", "2021-01-01", "X")), graph=g)
    add_time_edges(g)
    assert g.has_edge("Observation/o1", "NEXT_IN_SERIES", "Observation/o2")
    assert g.has_edge("Observation/o2", "NEXT_IN_SERIES", "Observation/o3")
    assert not g.has_edge("Observation/o1", "NEXT_IN_SERIES", "Observation/o3")


def test_extending_a_graph_resolves_to_existing_nodes() -> None:
    g, _ = build_graph(bundle(P))
    _, report = build_graph(bundle(obs("o", "2020-01-01", "X")), graph=g)
    assert not report.unresolved_references
    assert g.has_edge("Patient/p", "HAS_FINDING", "Observation/o")


def test_newer_duplicate_wins_and_is_counted() -> None:
    old = {**obs("o", "2020-01-01", "X", value=1), "meta": {"lastUpdated": "2020-01-02T00:00:00Z"}}
    new = {**obs("o", "2020-01-01", "X", value=2), "meta": {"lastUpdated": "2020-06-01T00:00:00Z"}}
    g, report = build_graph([bundle(P, new), bundle(old)])
    assert g.node("Observation/o").props["value"] == 2
    assert report.resources_duplicated["Observation"] == 1
    assert report.resources_seen["Observation"] == 1


def test_relift_when_extending_replaces_props_and_edges() -> None:
    g, _ = build_graph(bundle(P, obs("o", "2020-01-01", "X", value=1)))
    build_graph(bundle(obs("o", "2020-01-01", "Y", value=2)), graph=g)
    assert g.node("Observation/o").props["value"] == 2
    assert not g.has_edge("Observation/o", "CODED_AS", "Concept/LOINC|X")
    assert g.has_edge("Observation/o", "CODED_AS", "Concept/LOINC|Y")


def test_entries_without_resource_or_id_are_counted_or_kept() -> None:
    b = {
        "resourceType": "Bundle",
        "type": "transaction",
        "entry": [{"request": {"method": "DELETE"}}, {"resource": {"resourceType": "Patient"}}],
    }
    g, report = build_graph(b)
    assert report.entries_without_resource == 1
    assert report.resources_synthetic_id["Patient"] == 1
    assert any(n.props.get("synthetic_id") for n in g.nodes_by_label("Patient"))


def test_references_to_excluded_types_are_counted_not_stubbed() -> None:
    eob_ref = {
        "resourceType": "Observation",
        "id": "o",
        "subject": {"reference": "Patient/p"},
        "basedOn": [],
        "derivedFrom": [],
        "performer": [{"reference": "Claim/c"}],
    }
    g, report = build_graph(bundle(P, eob_ref))
    assert report.references_to_excluded["Claim"] == 1
    assert not any(n.label == "Claim" for n in g.nodes)


def test_unresolved_patient_stub_is_not_a_patient(tmp_path, capsys) -> None:
    g, _ = build_graph(
        bundle(P, {"resourceType": "Observation", "id": "o", "subject": {"reference": "Patient/missing"}})
    )
    assert patients(g) == ["Patient/p"]
    out = tmp_path / "g.json"
    g.write_json(out)
    assert cli.main(["query", str(out), "timeline"]) == 0
    capsys.readouterr()
    assert cli.main(["query", str(out), "events", "--patient", "Unresolved/Patient/missing"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["id"] == "Observation/o"


def test_bad_time_bounds_and_undated_anchor_raise(graph: Graph) -> None:
    with pytest.raises(ValueError):
        events(graph, PAT, after="last tuesday")
    g, _ = build_graph(
        bundle(P, {"resourceType": "Condition", "id": "c", "subject": {"reference": "Patient/p"}})
    )
    with pytest.raises(GraphError):
        started_after(g, "Patient/p", "Condition/c")


def test_explain_needs_no_patient(tmp_path, capsys) -> None:
    g, _ = build_graph([bundle(P), bundle({"resourceType": "Patient", "id": "q"})])
    out = tmp_path / "g.json"
    g.write_json(out)
    assert cli.main(["query", str(out), "explain", "--anchor", "Patient/q"]) == 0
    capsys.readouterr()
    assert cli.main(["query", str(out), "explain", "--anchor", "Nope/1"]) == 2


def test_fixture_note_still_decodes() -> None:
    g, _ = build_graph([json.loads((FIX / "patient_small.json").read_text())])
    assert "denies chest pain" in g.node(NOTE).props["text"]
