"""Regression tests for the Gemini audit findings on the Neo4j executor, the PyG export and PrimeKG
linking (1.6-1.8).

Everything here is made up. None of these shapes occurs in the committed runs or the cohort: no
committed NL2Cypher run returned rows of nulls only, every real PrimeKG index is a number, and no
cohort Condition is abated or resolved without an end date. So the fixes change no committed result.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from medigraph import primekg
from medigraph.export import pyg
from medigraph.fhir import build_graph
from medigraph.graph import Graph, GraphError, Kind, Provenance
from medigraph.nl2cypher import Neo4jExecutor
from tests.test_primekg import MINI, hand_graph


# ---- 1.6 -------------------------------------------------------------------------------------------
class _StubIO:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    def run_read(self, driver: Any, cypher: str, params: Any, **kw: Any) -> list[dict[str, Any]]:
        return self.rows


def _run(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ex = Neo4jExecutor(driver=None)
    ex.io = _StubIO(rows)
    return ex.run("MATCH (n) RETURN n.x AS answer", {})


@pytest.mark.parametrize(
    "rows,status,answers",
    [
        ([{"answer": None}], "empty", []),
        ([{"answer": [None]}], "empty", []),
        ([{}], "empty", []),
        ([], "empty", []),
        ([{"answer": 0}], "ok", [0]),  # a COUNT of 0 is an answer
        ([{"answer": False}], "ok", [False]),
        ([{"answer": None}, {"answer": "x"}], "ok", ["x"]),
    ],
)
def test_audit_null_only_rows_are_empty(rows, status, answers) -> None:
    """Gemini audit 1.6: `Neo4jExecutor.run()` reports null-only rows as `status="ok"` with `answers=[]`."""
    out = _run(rows)
    assert out["status"] == status
    assert out["answers"] == answers
    assert out["rows"] == len(rows)  # the raw row count is kept for diagnostics


# ---- 1.7 -------------------------------------------------------------------------------------------
def _valid_graph() -> Graph:
    g = Graph()
    g.add_node("d1", "Drug")
    g.add_node("d2", "Drug")
    g.add_edge("d1", "LINKS", "d2", Provenance(Kind.ASSERTED, "d1"))
    return g


def _files(folder) -> dict[str, str]:
    return {str(p.relative_to(folder)): p.read_text() for p in sorted(folder.rglob("*")) if p.is_file()}


@pytest.mark.parametrize("bad", ["label", "edge type", "missing endpoint"])
def test_audit_pyg_failed_export_keeps_earlier_export(tmp_path, bad: str) -> None:
    """Gemini audit 1.7: `export.pyg.export()` destroys a previous export before validating labels and
    edge types."""
    folder = tmp_path / "pyg"
    good = _valid_graph()
    pyg.export(good, folder)
    before = _files(folder)

    g = Graph()
    g.add_node("a", "Bad Label" if bad == "label" else "Drug")
    g.add_node("b", "Drug")
    etype = "BAD__TYPE" if bad == "edge type" else "LINKS"
    edge = g.add_edge("a", etype, "b", Provenance(Kind.ASSERTED, "a"))
    if bad == "missing endpoint":
        edge.dst = "nowhere"  # Graph refuses such edges, so make one by hand
    with pytest.raises(pyg.PyGExportError if bad != "missing endpoint" else GraphError):
        pyg.export(g, folder)

    assert _files(folder) == before  # the earlier export is untouched
    assert pyg.read_export(folder)["num_nodes"] == {"Drug": 2}
    pyg.export(good, folder)  # and it can still be replaced by a valid export
    assert _files(folder) == before


# ---- 1.8 -------------------------------------------------------------------------------------------
def test_audit_primekg_names_sort_mixed_indexes() -> None:
    """Gemini audit 1.8: `primekg.py`: mixed-type sort crash in `KGSubset.names()` and incomplete
    condition-active check (part 1, the sort)."""
    kg = primekg.KGSubset()
    for idx in ("10", "DB1", "2", "A0"):
        kg.drugs[idx] = primekg.KGNode(idx, f"id{idx}", "drug", "same name", "DrugBank")
    names = kg.names("drug")
    assert [n.index for n in names[primekg.key("same name")]] == ["2", "10", "A0", "DB1"]
    # all-numeric indexes (real PrimeKG) keep number order, as before the fix
    kg2 = primekg.KGSubset()
    for idx in ("10", "9", "100"):
        kg2.diseases[idx] = primekg.KGNode(idx, f"id{idx}", "disease", "x", "MONDO")
    assert [n.index for n in kg2.names("disease")[primekg.key("x")]] == ["9", "10", "100"]


def test_audit_primekg_undated_end_is_not_active() -> None:
    """Gemini audit 1.8: `primekg.py`: mixed-type sort crash in `KGSubset.names()` and incomplete
    condition-active check (part 2, the active check)."""
    kg = primekg.read_kg(MINI)
    base = primekg.contraindicated_prescriptions(primekg.link(hand_graph(), kg).graph)
    assert {r["condition"] for r in base} == {"Condition/c2001", "Condition/c2003", "Condition/c2004"}

    g = hand_graph()
    g.node("Condition/c2003").props["abated"] = True  # undated abatement (abatementBoolean etc.)
    g.node("Condition/c2004").props["clinical_status"] = "resolved"  # resolved, no abatement at all
    out = primekg.link(g, kg).graph
    now = primekg.contraindicated_prescriptions(out)
    assert {r["condition"] for r in now} == {"Condition/c2001"}
    anytime = {
        r["condition"]: r["condition_active_at_prescription"]
        for r in primekg.contraindicated_prescriptions(out, at_prescription_time=False)
    }
    assert anytime["Condition/c2003"] is False and anytime["Condition/c2004"] is False
    assert anytime["Condition/c2001"] is True


def test_audit_primekg_fhir_undated_abatement_props() -> None:
    """Gemini audit 1.8: `primekg.py`: mixed-type sort crash in `KGSubset.names()` and incomplete
    condition-active check (the converter props the active check reads)."""
    code = {"coding": [{"system": "http://snomed.info/sct", "code": "2001", "display": "x (disorder)"}]}

    def cond(cid: str, **extra: Any) -> dict[str, Any]:
        return {"resourceType": "Condition", "id": cid, "subject": {"reference": "urn:uuid:p1"},
                "code": code, "onsetDateTime": "2020-01-01T00:00:00Z", **extra}  # fmt: skip

    resolved = {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/condition-clinical",
                            "code": "resolved"}]}  # fmt: skip
    resources = [
        {"resourceType": "Patient", "id": "p1"},
        cond("c1", abatementBoolean=True),
        cond("c2", clinicalStatus=resolved),
        cond("c3"),
    ]
    bundle = {
        "resourceType": "Bundle",
        "type": "collection",
        "entry": [{"fullUrl": f"urn:uuid:{r['id']}", "resource": r} for r in resources],
    }
    g, _ = build_graph(copy.deepcopy([bundle]))
    by_fhir = {n.props.get("fhir_id"): n for n in g.nodes if n.label == "Condition"}
    assert by_fhir["c1"].props.get("abated") is True and by_fhir["c1"].props.get("effective_end") is None
    assert by_fhir["c2"].props.get("clinical_status") == "resolved"
    assert primekg._ended_undated(by_fhir["c1"]) and primekg._ended_undated(by_fhir["c2"])
    assert not primekg._ended_undated(by_fhir["c3"])
