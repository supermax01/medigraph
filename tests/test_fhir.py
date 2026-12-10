from __future__ import annotations

import base64
import copy

import pytest

from medigraph.fhir import build_graph, concept_id
from medigraph.graph import Graph, GraphError, Kind
from tests.conftest import PAT, nid


def test_every_edge_has_provenance_with_a_source(graph: Graph) -> None:
    for e in graph.edges:
        assert e.provenance.source, e
        assert isinstance(e.provenance.kind, Kind)


def test_asserted_edges_name_an_existing_resource_and_path(graph: Graph) -> None:
    for e in graph.edges:
        if e.provenance.kind is Kind.ASSERTED:
            assert e.provenance.source in graph, e
            assert e.provenance.path, e


def test_patient_links_to_each_record_kind(graph: Graph) -> None:
    out = {(e.type, graph.node(e.dst).label) for e in graph.out_edges(PAT)}
    assert ("HAS_ENCOUNTER", "Encounter") in out
    assert ("HAS_CONDITION", "Condition") in out
    assert ("HAS_FINDING", "Observation") in out
    assert ("PRESCRIBED", "MedicationRequest") in out
    assert ("UNDERWENT", "Procedure") in out
    assert ("HAS_NOTE", "Note") in out
    assert ("HAS_REPORT", "DiagnosticReport") in out


def test_concepts_are_shared_across_events(graph: Graph) -> None:
    creat = concept_id("http://loinc.org", "2160-0")
    users = graph.predecessors(creat, "CODED_AS")
    assert len(users) == 3
    assert graph.node(creat).props["system"] == "LOINC"


def test_reason_reference_becomes_reason_edge(graph: Graph) -> None:
    assert graph.has_edge(nid("MedicationRequest", 31), "REASON", nid("Condition", 21))
    assert graph.has_edge(nid("Procedure", 60), "REASON", nid("Condition", 21))


def test_medication_reference_is_folded_into_coded_as(graph: Graph) -> None:
    ibu = concept_id("http://www.nlm.nih.gov/research/umls/rxnorm", "197806")
    assert graph.has_edge(nid("MedicationRequest", 32), "CODED_AS", ibu)
    assert not any(n.label == "Medication" for n in graph.nodes)


def test_conditional_reference_resolves_across_bundles(graph: Graph) -> None:
    prac = nid("Practitioner", 900)
    assert graph.has_edge(nid("Encounter", 10), "PERFORMED_BY", prac)
    assert graph.has_edge(nid("MedicationRequest", 30), "PERFORMED_BY", prac)
    assert graph.has_edge(nid("DocumentReference", 70), "PERFORMED_BY", prac)


def test_conditional_reference_unresolved_without_practitioner_bundle(bundles: list[dict]) -> None:
    g, report = build_graph(bundles[:1])
    stubs = [n for n in g.nodes if n.props.get("unresolved")]
    assert any(n.label == "Practitioner" for n in stubs)
    assert report.unresolved_references["Practitioner"] >= 1


def test_unresolved_reference_is_a_flagged_stub_not_dropped(graph: Graph) -> None:
    stubs = [n for n in graph.nodes if n.props.get("unresolved")]
    assert len(stubs) == 1
    assert graph.in_edges(stubs[0].id, "RESULT_OF") == []
    assert graph.has_edge(stubs[0].id, "RESULT_OF", nid("DiagnosticReport", 50))


def test_billing_resources_are_skipped_and_counted(bundles: list[dict]) -> None:
    g, report = build_graph(bundles)
    assert report.resources_skipped["Claim"] == 1
    assert not any(n.label == "Claim" for n in g.nodes)
    g2, report2 = build_graph(bundles, exclude=())
    assert any(n.label == "Claim" for n in g2.nodes)
    assert not report2.resources_skipped


def test_note_text_is_decoded(graph: Graph) -> None:
    note = graph.node(nid("DocumentReference", 70))
    assert "denies chest pain" in note.props["text"]
    assert graph.has_edge(nid("DocumentReference", 70), "DURING", nid("Encounter", 12))


def test_bad_base64_note_is_counted_not_fatal(bundles: list[dict]) -> None:
    b = copy.deepcopy(bundles)
    for entry in b[0]["entry"]:
        if entry["resource"]["resourceType"] == "DocumentReference":
            entry["resource"]["content"][0]["attachment"]["data"] = "!!not base64!!"
    g, report = build_graph(b)
    assert report.notes_undecodable == 1
    assert "text" not in g.node(nid("DocumentReference", 70)).props


def test_non_utf8_note_is_counted(bundles: list[dict]) -> None:
    b = copy.deepcopy(bundles)
    for entry in b[0]["entry"]:
        if entry["resource"]["resourceType"] == "DocumentReference":
            entry["resource"]["content"][0]["attachment"]["data"] = base64.b64encode(b"\xff\xfe\xfa").decode()
    _, report = build_graph(b)
    assert report.notes_undecodable == 1


def test_observation_values_and_components(graph: Graph) -> None:
    obs = graph.node(nid("Observation", 42)).props
    assert obs["value"] == 1.6 and obs["unit"] == "mg/dL"
    bp = graph.node(nid("Observation", 43)).props
    assert {c["code"] for c in bp["components"]} == {"8480-6", "8462-4"}
    smoke = nid("Observation", 44)
    assert graph.has_edge(smoke, "HAS_VALUE", concept_id("http://snomed.info/sct", "266919005"))


def test_condition_times_and_statuses(graph: Graph) -> None:
    stroke = graph.node(nid("Condition", 21)).props
    assert stroke["effective_start"] == "2022-05-10T14:00:00-04:00"
    assert stroke["effective_end"] == "2022-05-13T10:00:00-04:00"
    assert stroke["clinical_status"] == "resolved"


def test_plain_type_id_references_resolve() -> None:
    bundle = {
        "resourceType": "Bundle",
        "type": "collection",
        "entry": [
            {"resource": {"resourceType": "Patient", "id": "p1"}},
            {
                "resource": {
                    "resourceType": "Condition",
                    "id": "c1",
                    "subject": {"reference": "Patient/p1"},
                    "code": {"coding": [{"system": "http://snomed.info/sct", "code": "1"}]},
                }
            },
            {
                "resource": {
                    "resourceType": "Observation",
                    "id": "o1",
                    "subject": {"reference": "https://example.org/fhir/Patient/p1/_history/3"},
                }
            },
        ],
    }
    g, report = build_graph(bundle)
    assert g.has_edge("Patient/p1", "HAS_CONDITION", "Condition/c1")
    assert g.has_edge("Patient/p1", "HAS_FINDING", "Observation/o1")
    assert not report.unresolved_references


def test_label_conflict_raises() -> None:
    g = Graph()
    g.add_node("X/1", "A")
    with pytest.raises(GraphError):
        g.add_node("X/1", "B")


def test_edge_to_missing_node_raises() -> None:
    from medigraph.graph import Provenance

    g = Graph()
    g.add_node("a", "A")
    with pytest.raises(GraphError):
        g.add_edge("a", "R", "b", Provenance(Kind.ASSERTED, "a"))


def test_json_round_trip(graph: Graph, tmp_path) -> None:
    p = tmp_path / "g.json"
    graph.write_json(p)
    g2 = Graph.read_json(p)
    assert g2.stats() == graph.stats()
    assert g2.to_dict() == graph.to_dict()


def test_rejects_non_bundle(tmp_path) -> None:
    from medigraph.fhir import load_bundles

    p = tmp_path / "x.json"
    p.write_text('{"resourceType": "Patient"}')
    with pytest.raises(ValueError):
        load_bundles([p])
