"""Regression tests for the Gemini audit findings on the converter and the graph (1.1-1.5, 1.9).

Every bundle here is made up. None of these shapes occurs in the committed cohort, so the fixes leave the
recorded graph hashes as they were (checked by the cohort tests that compare ``graph_sha256``).
"""

from __future__ import annotations

import copy

import pytest

from medigraph import query
from medigraph.eval.metrics import structural_metrics
from medigraph.fhir import build_graph
from medigraph.gold.facts import Fact, gold_facts
from medigraph.graph import Graph, Kind
from medigraph.temporal import add_time_edges
from medigraph.timeutil import parse

RX = "http://www.nlm.nih.gov/research/umls/rxnorm"
SCT = "http://snomed.info/sct"
LOINC = "http://loinc.org"
EIE = "entered-in-error"


def bundle(*resources: dict) -> dict:
    return {
        "resourceType": "Bundle",
        "type": "collection",
        "entry": [{"fullUrl": f"urn:uuid:{r['id']}", "resource": r} for r in resources],
    }


P = {"resourceType": "Patient", "id": "p1"}


def enc(eid: str = "e1", **extra: object) -> dict:
    return {
        "resourceType": "Encounter",
        "id": eid,
        "status": "finished",
        "subject": {"reference": "Patient/p1"},
        "period": {"start": "2020-01-01T10:00:00Z"},
        **extra,
    }


def condition(cid: str, **extra: object) -> dict:
    return {
        "resourceType": "Condition",
        "id": cid,
        "subject": {"reference": "Patient/p1"},
        "code": {"coding": [{"system": SCT, "code": "44054006"}]},
        "onsetDateTime": "2020-01-01T10:00:00Z",
        **extra,
    }


def medication(mid: str, code: str, display: str, **extra: object) -> dict:
    return {
        "resourceType": "Medication",
        "id": mid,
        "code": {"coding": [{"system": RX, "code": code, "display": display}]},
        **extra,
    }


def med_request(rid: str, med_ref: dict, **extra: object) -> dict:
    return {
        "resourceType": "MedicationRequest",
        "id": rid,
        "status": "active",
        "intent": "order",
        "subject": {"reference": "Patient/p1"},
        "medicationReference": med_ref,
        "authoredOn": "2020-01-01T10:00:00Z",
        **extra,
    }


def gold_and_graph(*bundles: dict) -> tuple[object, Graph, object, dict]:
    gold = gold_facts(copy.deepcopy(list(bundles)))
    g, report = build_graph(copy.deepcopy(list(bundles)))
    return gold, g, report, structural_metrics(gold, g)


def agrees_with_gold(metrics: dict) -> None:
    assert metrics["structured_completeness"]["micro"] == 1.0, metrics["structured_completeness"]
    extra = metrics["graph_edges_without_gold_fact"]
    assert extra["by_type"] == {} and extra["edges_to_unresolved_stubs"] == {}, extra


# ---- 1.1 ----------------------------------------------------------------------------------------------


def test_audit_eie_reference_makes_no_node_or_edge() -> None:
    """Gemini audit 1.1: `entered-in-error` resources leak into the graph via references,
    `medicationReference`, and incremental updates (reference path).

    A Condition whose encounter is entered in error: the converter made a bare Encounter node and an
    asserted DURING edge to it. S6/S10: no node, no edge, counted, as gold does.
    """
    gold, g, report, metrics = gold_and_graph(
        bundle(P, enc(status=EIE), condition("c1", encounter={"reference": "Encounter/e1"}))
    )
    assert "Encounter/e1" not in g
    assert not g.out_edges("Condition/c1", "DURING")
    assert report.references_to_entered_in_error == {"Encounter": 1}
    assert report.to_dict()["references_to_entered_in_error"] == {"Encounter": 1}
    assert gold.counts["references_to_entered_in_error"] == {"Encounter": 1}
    agrees_with_gold(metrics)


def test_audit_eie_medication_reference_is_not_folded() -> None:
    """Gemini audit 1.1: `entered-in-error` resources leak into the graph via references,
    `medicationReference`, and incremental updates (medicationReference path).

    An order pointing at an entered-in-error Medication took its code (primary) and display.
    """
    gold, g, report, metrics = gold_and_graph(
        bundle(
            P,
            medication("m1", "999", "BadMed", status=EIE),
            med_request("mr1", {"reference": "Medication/m1"}),
        )
    )
    assert not g.out_edges("MedicationRequest/mr1", "CODED_AS")
    assert "display" not in g.node("MedicationRequest/mr1").props
    assert "Concept/RXNORM|999" not in g and "Medication/m1" not in g
    assert report.references_to_entered_in_error == {"Medication": 1}
    assert gold.codes["MedicationRequest/mr1"] == []
    assert gold.counts["references_to_entered_in_error"] == {"Medication": 1}
    agrees_with_gold(metrics)


def test_audit_eie_update_when_extending_removes_the_node() -> None:
    """Gemini audit 1.1: `entered-in-error` resources leak into the graph via references,
    `medicationReference`, and incremental updates (incremental path).

    A graph is extended with a newer copy of Condition c9 that is entered in error. The converter returned
    before its re-lift cleanup, so c9 and its edges stayed. Gold over both bundles has no fact about c9.
    """
    old = condition(
        "c9", meta={"lastUpdated": "2020-01-01T00:00:00Z"}, encounter={"reference": "Encounter/e1"}
    )
    new = condition(
        "c9",
        meta={"lastUpdated": "2020-06-01T00:00:00Z"},
        verificationStatus={"coding": [{"code": EIE}]},
    )
    first, second = bundle(P, enc(), old), bundle(new)
    g, _ = build_graph(copy.deepcopy(first))
    assert "Condition/c9" in g
    _, report = build_graph(copy.deepcopy(second), graph=g)
    assert "Condition/c9" not in g
    assert not [e for e in g.edges if "Condition/c9" in (e.src, e.dst)]
    assert report.resources_entered_in_error == {"Condition": 1}
    gold = gold_facts(copy.deepcopy([first, second]))
    assert not [f for f in gold.facts if "Condition/c9" in (f.src, f.dst)]
    single, _ = build_graph(copy.deepcopy([first, second]))
    assert {e.key for e in g.edges} == {e.key for e in single.edges}


def test_audit_eie_counter_left_out_of_report_while_empty() -> None:
    """Gemini audit 1.1: `entered-in-error` resources leak into the graph via references,
    `medicationReference`, and incremental updates (recorded hashes).

    The new counter must not change the build report of a graph without such references: the report is
    stored in graph.meta, which content_sha256 hashes, and results record that hash.
    """
    _, report = build_graph(bundle(P, enc()))
    assert "references_to_entered_in_error" not in report.to_dict()


# ---- 1.2 ----------------------------------------------------------------------------------------------


def test_audit_identifier_only_context_and_medication_reference() -> None:
    """Gemini audit 1.2: Identifier-only `Reference` objects are silently dropped for
    `MedicationAdministration.context` and mis-linked as `CODED_AS` for `medicationReference`.

    S5 says identifier-only references resolve. The DURING edge was lost and CODED_AS pointed at a
    Medication node instead of the Medication's coding.
    """
    e1 = enc(identifier=[{"system": "urn:enc", "value": "ENC1"}])
    m1 = {**medication("m1", "123", "Drug A"), "identifier": [{"system": "urn:med", "value": "MED1"}]}
    ma = {
        "resourceType": "MedicationAdministration",
        "id": "ma1",
        "status": "completed",
        "subject": {"reference": "Patient/p1"},
        "context": {"type": "Encounter", "identifier": {"system": "urn:enc", "value": "ENC1"}},
        "medicationReference": {"type": "Medication", "identifier": {"system": "urn:med", "value": "MED1"}},
        "effectiveDateTime": "2020-01-01T10:30:00Z",
    }
    gold, g, _, metrics = gold_and_graph(bundle(P, e1, m1, ma))
    during = g.out_edges("MedicationAdministration/ma1", "DURING")
    assert [(e.dst, e.provenance.path) for e in during] == [
        ("Encounter/e1", "MedicationAdministration.context")
    ]
    coded = g.out_edges("MedicationAdministration/ma1", "CODED_AS")
    assert [(e.dst, e.props.get("primary")) for e in coded] == [("Concept/RXNORM|123", True)]
    assert "Medication/m1" not in g
    assert g.node("MedicationAdministration/ma1").props["display"] == "Drug A"
    assert Fact("DURING", "MedicationAdministration/ma1", "Encounter/e1") in gold.facts
    assert Fact("CODED_AS", "MedicationAdministration/ma1", f"{RX}|123") in gold.facts
    assert metrics["code_binding"]["exact"]["value"] == 1.0
    agrees_with_gold(metrics)


# ---- 1.3 ----------------------------------------------------------------------------------------------


def _obs(value: float, updated: str, *codes: str) -> dict:
    return {
        "resourceType": "Observation",
        "id": "o",
        "meta": {"lastUpdated": updated},
        "subject": {"reference": "Patient/p1"},
        "code": {"coding": [{"system": LOINC, "code": c} for c in codes or ("X",)]},
        "effectiveDateTime": "2020-01-01",
        "valueQuantity": {"value": value},
    }


def test_audit_extend_with_an_older_copy_keeps_the_newer() -> None:
    """Gemini audit 1.3: Incremental extension (`build_graph(..., graph=g)`) breaks S4 duplicate
    ordering, cross-bundle `medicationReference`, and `#contained` cleanup (S4 part).

    Extending with an older copy overwrote the newer node; a single call keeps the newer (S4).
    """
    g, _ = build_graph(bundle(P, _obs(2, "2020-06-01T00:00:00Z", "Y")))
    _, report = build_graph(bundle(_obs(1, "2020-01-02T00:00:00Z", "X")), graph=g)
    assert g.node("Observation/o").props["value"] == 2
    assert g.has_edge("Observation/o", "CODED_AS", "Concept/LOINC|Y")
    assert not g.has_edge("Observation/o", "CODED_AS", "Concept/LOINC|X")
    assert report.resources_duplicated == {"Observation": 1}
    # a newer copy in a later call still replaces it, and a tie goes to the later input (S4)
    build_graph(bundle(_obs(3, "2020-06-01T00:00:00Z", "Z")), graph=g)
    assert g.node("Observation/o").props["value"] == 3
    assert [e.dst for e in g.out_edges("Observation/o", "CODED_AS")] == ["Concept/LOINC|Z"]


def test_audit_extend_resolves_medication_and_eie_from_an_earlier_call() -> None:
    """Gemini audit 1.3: Incremental extension (`build_graph(..., graph=g)`) breaks S4 duplicate
    ordering, cross-bundle `medicationReference`, and `#contained` cleanup (cross-call part).

    A Medication indexed in call 1 and used by an order in call 2 gave a flagged stub instead of the
    Medication's code. A reference in call 2 to a resource entered in error in call 1 made a stub too.
    """
    g, _ = build_graph(bundle(P, enc("e9", status=EIE), medication("m", "123", "Drug A")))
    order = med_request("r", {"reference": "Medication/m"}, encounter={"reference": "Encounter/e9"})
    _, report = build_graph(bundle(order), graph=g)
    coded = g.out_edges("MedicationRequest/r", "CODED_AS")
    assert [(e.dst, e.props.get("primary")) for e in coded] == [("Concept/RXNORM|123", True)]
    assert not g.out_edges("MedicationRequest/r", "DURING")
    assert not report.unresolved_references
    assert report.references_to_entered_in_error == {"Encounter": 1}
    assert not any(n.props.get("unresolved") for n in g.nodes)


def _order_with_contained(cid: str, code: str, updated: str) -> dict:
    return med_request(
        "r",
        {"reference": f"#{cid}"},
        meta={"lastUpdated": updated},
        contained=[medication(cid, code, f"Drug {code}")],
    )


@pytest.mark.parametrize(("cid2", "code2"), [("c2", "222"), ("c1", "222")], ids=["new-id", "reused-id"])
def test_audit_extend_relift_replaces_contained_resources(cid2: str, code2: str) -> None:
    """Gemini audit 1.3: Incremental extension (`build_graph(..., graph=g)`) breaks S4 duplicate
    ordering, cross-bundle `medicationReference`, and `#contained` cleanup (contained part).

    Re-lifting an order left the old contained Medication node and its CODED_AS edge. With a reused
    contained id, the stale primary coding was copied onto the new order.
    """
    g, _ = build_graph(bundle(P, _order_with_contained("c1", "111", "2020-01-01T00:00:00Z")))
    build_graph(bundle(_order_with_contained(cid2, code2, "2020-06-01T00:00:00Z")), graph=g)
    contained = sorted(n.id for n in g.nodes if n.props.get("contained_in") == "MedicationRequest/r")
    assert contained == [f"MedicationRequest/r#{cid2}"]
    coded = g.out_edges("MedicationRequest/r", "CODED_AS")
    assert [(e.dst, e.props.get("primary")) for e in coded] == [(f"Concept/RXNORM|{code2}", True)]
    assert not g.in_edges("Concept/RXNORM|111")


# ---- 1.4 ----------------------------------------------------------------------------------------------


def _patient_with_org() -> Graph:
    patient = {**P, "managingOrganization": {"reference": "Organization/org"}}
    g, _ = build_graph(bundle(patient, {"resourceType": "Organization", "id": "org"}, enc("e")))
    return g


def test_audit_events_leave_out_managing_organization() -> None:
    """Gemini audit 1.4: `query.events()` and `cypher_queries.events()` return `Organization`
    (`managingOrganization`) as a patient clinical event (Python side).
    """
    g = _patient_with_org()
    assert g.has_edge("Patient/p1", "PERFORMED_BY", "Organization/org")
    assert [(e.label, e.id) for e in query.events(g, "Patient/p1")] == [("Encounter", "Encounter/e")]
    assert [e.id for e in query.events(g, "Patient/p1", include_negated=True)] == ["Encounter/e"]


@pytest.mark.neo4j
def test_audit_events_cypher_leave_out_managing_organization(neo4j_driver) -> None:
    """Gemini audit 1.4: `query.events()` and `cypher_queries.events()` return `Organization`
    (`managingOrganization`) as a patient clinical event (Cypher twin).
    """
    from medigraph import cypher_queries, neo4j_io

    g = _patient_with_org()
    neo4j_io.wipe(neo4j_driver)
    neo4j_io.load(neo4j_driver, g)
    assert cypher_queries.events(neo4j_driver, "Patient/p1") == query.events(g, "Patient/p1")
    assert [e.id for e in cypher_queries.events(neo4j_driver, "Patient/p1")] == ["Encounter/e"]


# ---- 1.5 ----------------------------------------------------------------------------------------------


def _series_graph(order: list[int]) -> Graph:
    codes = {0: ("C2",), 1: ("C1", "C2"), 2: ("C1", "C2")}
    when = {0: "2020-01-01", 1: "2020-02-01", 2: "2020-03-01"}
    obs = [
        {
            "resourceType": "Observation",
            "id": f"O{i}",
            "subject": {"reference": "Patient/p1"},
            "code": {"coding": [{"system": LOINC, "code": c} for c in codes[i]]},
            "effectiveDateTime": when[i],
        }
        for i in order
    ]
    g, _ = build_graph(bundle(P, *obs))
    g.meta["time_edges"] = add_time_edges(g)
    return g


def test_audit_time_edge_codes_do_not_depend_on_node_order() -> None:
    """Gemini audit 1.5: `Graph.content_sha256()` varies with `meta` counters and
    `temporal.add_time_edges()` produces insertion-order-dependent `codes` lists (codes part).
    """
    a, b = _series_graph([1, 2, 0]), _series_graph([0, 1, 2])
    for g in (a, b):
        edge = next(e for e in g.out_edges("Observation/O1", "NEXT_IN_SERIES") if e.dst == "Observation/O2")
        assert edge.props["codes"] == ["Observation:Concept/LOINC|C1", "Observation:Concept/LOINC|C2"]
        assert all(e.props["codes"] == sorted(e.props["codes"]) for e in g.edges if "codes" in e.props)
    assert a.content_sha256() == b.content_sha256()


def test_audit_content_sha256_covers_meta_as_documented() -> None:
    """Gemini audit 1.5: `Graph.content_sha256()` varies with `meta` counters and
    `temporal.add_time_edges()` produces insertion-order-dependent `codes` lists (meta part).

    The hash keeps covering meta (every recorded graph_sha256 was computed that way); the docstring now
    says so instead of promising equal hashes for any equal nodes and edges.
    """
    g = _series_graph([0, 1, 2])
    before, edges = g.content_sha256(), {e.key for e in g.edges}
    g.meta["time_edges"] = add_time_edges(g)
    assert {e.key for e in g.edges} == edges and g.meta["time_edges"]["replaced"] > 0
    assert g.content_sha256() != before
    assert "meta" in (Graph.content_sha256.__doc__ or "")
    assert g.builder_state and "builder_state" not in g.to_dict()  # builder-side state is never hashed


# ---- 1.9 ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "2022/03",
        "2022X03",
        "+202",
        "2022/03/05",
        "20220305",
        "6525002",
        "2022-03-05 10:00:00",
        "2022-03-05T10:00",
        "2022-3-5",
        "abcd",
    ],
)
def test_audit_timeutil_parse_rejects_malformed_dates(value: str) -> None:
    """Gemini audit 1.9: `timeutil.parse()` accepts malformed partial dates."""
    assert parse(value) is None
    with pytest.raises(ValueError, match="cannot parse after"):
        query.events(Graph(), "Patient/x", after=value)


@pytest.mark.parametrize(
    ("value", "iso"),
    [
        ("2022", "2022-01-01T00:00:00+00:00"),
        ("2022-03", "2022-03-01T00:00:00+00:00"),
        ("2022-03-05", "2022-03-05T00:00:00+00:00"),
        (" 2022-03-05 ", "2022-03-05T00:00:00+00:00"),
        ("2022-03-05T10:00:00", "2022-03-05T10:00:00+00:00"),
        ("2022-03-05T10:00:00Z", "2022-03-05T10:00:00+00:00"),
        ("2022-03-05T10:00:00.123+02:00", "2022-03-05T08:00:00.123000+00:00"),
    ],
)
def test_audit_timeutil_parse_accepts_fhir_forms(value: str, iso: str) -> None:
    """Gemini audit 1.9: `timeutil.parse()` accepts malformed partial dates (valid forms still parse)."""
    t = parse(value)
    assert t is not None and t.isoformat() == iso


def test_audit_asserted_edges_still_have_sources() -> None:
    """Gemini audit 1.1: `entered-in-error` resources leak into the graph via references,
    `medicationReference`, and incremental updates (no dangling provenance after node removal).
    """
    g, _ = build_graph(bundle(P, enc(), condition("c9", encounter={"reference": "Encounter/e1"})))
    build_graph(bundle(enc(status=EIE)), graph=g)
    assert "Encounter/e1" not in g
    for e in g.edges:
        if e.provenance.kind is Kind.ASSERTED:
            assert e.provenance.source in g, e
