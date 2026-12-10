from __future__ import annotations

import itertools
import json

from medigraph import cli
from medigraph.fhir import build_graph
from medigraph.graph import Graph, Kind
from medigraph.query import events, explain, patients, series, started_after, timeline
from medigraph.temporal import add_time_edges
from medigraph.timeutil import parse
from tests.conftest import FIX, PAT, nid

CREAT = "Concept/LOINC|2160-0"


def test_parse_handles_partial_dates_and_offsets() -> None:
    assert parse("2022") < parse("2022-02") < parse("2022-02-03")
    assert parse("2022-05-10T14:00:00-04:00") == parse("2022-05-10T18:00:00Z")
    assert parse("not a date") is None and parse(None) is None


def test_encounters_are_chained_in_order(graph: Graph) -> None:
    encs = [nid("Encounter", n) for n in (10, 11, 12, 13)]
    for a, b in itertools.pairwise(encs):
        assert graph.has_edge(a, "PRECEDES", b)
    precedes = [e for e in graph.edges if e.type == "PRECEDES"]
    assert len(precedes) == 3
    assert all(e.provenance.kind is Kind.DERIVED and e.provenance.rule for e in precedes)


def test_series_chain_per_code(graph: Graph) -> None:
    assert graph.has_edge(nid("Observation", 40), "NEXT_IN_SERIES", nid("Observation", 41))
    assert graph.has_edge(nid("Observation", 41), "NEXT_IN_SERIES", nid("Observation", 42))
    values = [e.value for e in series(graph, PAT, CREAT)]
    assert values == [0.9, 1.2, 1.6]


def test_time_edges_are_idempotent(graph: Graph) -> None:
    before = graph.stats()
    add_time_edges(graph)
    assert graph.stats() == before


def test_same_timestamp_events_are_not_ordered() -> None:
    bundle = {
        "resourceType": "Bundle",
        "type": "collection",
        "entry": [{"resource": {"resourceType": "Patient", "id": "p"}}]
        + [
            {
                "resource": {
                    "resourceType": "Encounter",
                    "id": f"e{i}",
                    "subject": {"reference": "Patient/p"},
                    "period": {"start": "2020-01-01T00:00:00Z"},
                }
            }
            for i in range(3)
        ],
    }
    g, _ = build_graph(bundle)
    counts = add_time_edges(g)
    assert counts["PRECEDES"] == 0


def test_undated_events_are_counted() -> None:
    bundle = {
        "resourceType": "Bundle",
        "type": "collection",
        "entry": [
            {"resource": {"resourceType": "Patient", "id": "p"}},
            {"resource": {"resourceType": "Encounter", "id": "e", "subject": {"reference": "Patient/p"}}},
        ],
    }
    g, _ = build_graph(bundle)
    assert add_time_edges(g)["undated_skipped"] == 1


def test_meds_started_after_stroke(graph: Graph) -> None:
    after = started_after(graph, PAT, nid("Condition", 21))
    names = [e.display for e in after]
    assert names == ["clopidogrel 75 MG Oral Tablet", "Ibuprofen 600 MG Oral Tablet"]


def test_the_motivating_question(graph: Graph) -> None:
    """'Has anything started after the 2022 stroke coincided with a rising creatinine trend?'

    Answered by traversal: meds started after the stroke onset, then creatinine results
    after each start, compared with the last result before it.

    Ibuprofen is not flagged: it was ordered at 11:15, after that visit's 11:10 creatinine
    draw, so no result follows it yet. Time order is kept to the minute, not the day.
    """
    stroke = nid("Condition", 21)
    flagged = []
    for med in started_after(graph, PAT, stroke):
        before = events(graph, PAT, code=CREAT, before=med.start)
        after = events(graph, PAT, code=CREAT, after=med.start)
        if before and after and after[-1].value > before[-1].value:
            flagged.append(med.display)
    assert flagged == ["clopidogrel 75 MG Oral Tablet"]


def test_timeline_and_filters(graph: Graph) -> None:
    assert patients(graph) == [PAT]
    assert [e.id for e in timeline(graph, PAT)] == [nid("Encounter", n) for n in (10, 11, 12, 13)]
    in_2022 = events(graph, PAT, label="Encounter", after="2022-01-01", before="2023-01-01")
    assert len(in_2022) == 2


def test_explain_shows_provenance(graph: Graph) -> None:
    rows = explain(graph, nid("MedicationRequest", 31))
    reason = [r for r in rows if "REASON" in r["edge"]]
    assert reason and reason[0]["path"] == "MedicationRequest.reasonReference"


def test_cli_build_and_query(tmp_path, capsys) -> None:
    out = tmp_path / "g.json"
    rc = cli.main(
        ["build", str(FIX / "patient_small.json"), str(FIX / "practitioners_small.json"), "-o", str(out)]
    )
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["nodes"] > 20 and summary["build"]["resources_skipped"] == {"Claim": 1}
    rc = cli.main(["query", str(out), "series", "--code", CREAT])
    assert rc == 0
    rows = json.loads(capsys.readouterr().out)
    assert [r["value"] for r in rows] == [0.9, 1.2, 1.6]


def test_cli_reports_errors_without_traceback(tmp_path, capsys) -> None:
    out = tmp_path / "g.json"
    cli.main(["build", str(FIX / "patient_small.json"), "-o", str(out)])
    capsys.readouterr()
    rc = cli.main(["query", str(out), "after", "--anchor", "Condition/nope"])
    assert rc == 2
    assert "no node" in capsys.readouterr().err
