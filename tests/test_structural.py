"""Structural metrics (M3e): committed results are fresh and above the floor; the metrics move as they should.

All data is synthetic. The floor (completeness >= 0.95, binding >= 0.90) is a regression floor; the
cohort scored 1.0 on the first gold run. First-run values are in docs/eval-disagreements.md.
"""

from __future__ import annotations

import copy
import json

import pytest

from medigraph.cli import main, structural_results
from medigraph.eval import spec
from medigraph.eval.metrics import GraphView, code_binding, completeness, structural_metrics
from medigraph.fhir import build_graph
from medigraph.gold.facts import gold_facts
from medigraph.gold.feasibility import feasibility
from medigraph.gold.raw import read_inputs
from medigraph.graph import Graph, Kind, Provenance
from medigraph.temporal import add_time_edges
from tests.conftest import FIX, ROOT

RESULTS = ROOT / "results" / "structural"
COMPLETENESS_FLOOR, BINDING_FLOOR = 0.95, 0.90


def _roundtrip(obj: dict) -> dict:
    return json.loads(json.dumps(obj, sort_keys=True))


def test_structural_fresh_and_floor(cohort, cohort_notes, monkeypatch) -> None:
    """results/structural/metrics.json equals a fresh run on the committed cohort, and clears the floor.

    Since M5 the file also holds the note metrics (its ``notes`` section, computed on the graph built with
    the injected notes); the structural numbers still come from the graph of data/cohort alone.
    """
    monkeypatch.chdir(ROOT)  # the results file records the cohort path as given: data/cohort
    fresh = _roundtrip(
        structural_results(
            ["data/cohort"],
            cohort.graph,
            notes=["data/cohort/notes"],
            seeds="data/eval/gold/notes_seeds.jsonl",
            notes_graph=cohort_notes.graph,
        )
    )
    committed = json.loads((RESULTS / "metrics.json").read_text(encoding="utf-8"))
    assert committed == fresh, (
        "stale: run `medigraph eval structural --cohort data/cohort --notes data/cohort/notes`"
    )
    assert committed["data_label"] == "synthetic"
    assert committed["graph_sha256"] == cohort.graph.content_sha256()
    sc, cb = committed["structured_completeness"], committed["code_binding"]
    assert sc["micro"] >= COMPLETENESS_FLOOR, sc["missed_by_type"]
    assert cb["exact"]["value"] >= BINDING_FLOOR, cb["exact_miss_examples"]
    for t in spec.EXPECTED_EMPTY:  # reported as "0 in cohort", never as 1.0
        assert sc["by_type"][t] == {"matched": 0, "total": 0, "value": None, "note": "0 in cohort"}


def test_feasibility_fresh(monkeypatch) -> None:
    monkeypatch.chdir(ROOT)
    raw, skipped = read_inputs(["data/cohort"])
    fresh = feasibility(raw)
    fresh["inputs"] = {
        "cohort": ["data/cohort"],
        "bundles": len(raw),
        "skipped_non_bundle_files": len(skipped),
    }
    committed = json.loads((RESULTS / "feasibility.json").read_text(encoding="utf-8"))
    assert committed == _roundtrip(fresh), "stale: run `medigraph eval feasibility --cohort data/cohort`"
    assert committed["data_label"] == "synthetic"


# ---- sensitivity on the hand-made fixture --------------------------------------------------------
@pytest.fixture
def fixture_pair():
    raw, _ = read_inputs([FIX])
    g, _ = build_graph(copy.deepcopy(raw))
    add_time_edges(g)
    return gold_facts(raw), g


def _scores(gold, g) -> tuple[dict, dict]:
    view = GraphView(g)
    return completeness(gold, view), code_binding(gold, view)


def test_fixture_scores_one(fixture_pair) -> None:
    gold, g = fixture_pair
    sc, cb = _scores(gold, g)
    assert (sc["matched"], sc["total"]) == (93, 93)
    assert (cb["exact"]["matched"], cb["denominator"]) == (17, 17)


@pytest.mark.parametrize("k", [1, 3, 13])
def test_metric_sensitivity_dropped_during_edges(fixture_pair, k: int) -> None:
    gold, g = fixture_pair
    during = sorted(e.key for e in g.edges if e.type == "DURING")
    n = len(during)
    assert n == 13
    for key in during[:k]:
        g.remove_edge(*key)
    sc, _ = _scores(gold, g)
    assert sc["by_type"]["DURING"]["matched"] == n - k  # DURING completeness falls by exactly k/N
    assert sc["by_type"]["DURING"]["value"] == (n - k) / n
    assert sc["matched"] == 93 - k and sc["micro"] == (93 - k) / 93
    assert sc["missed_by_type"] == {"DURING": k}


def test_metric_sensitivity_one_changed_code(fixture_pair) -> None:
    gold, g = fixture_pair
    enc = "Encounter/00000000-0000-4000-8000-000000000010"
    (edge,) = g.out_edges(enc, "CODED_AS")
    g.remove_edge(*edge.key)
    g.add_node("Concept/SNOMED|1", "Concept", system="SNOMED", system_uri="http://snomed.info/sct", code="1")
    g.add_edge(enc, "CODED_AS", "Concept/SNOMED|1", edge.provenance)
    sc, cb = _scores(gold, g)
    assert cb["exact"]["matched"] == cb["denominator"] - 1 == 16  # binding falls by exactly 1/N
    assert cb["lenient"]["matched"] == 16
    assert sc["by_type"]["CODED_AS"]["matched"] == 16
    assert cb["exact_miss_examples"][0]["event"] == enc


def test_metric_sensitivity_extra_coding_hurts_exact_not_lenient(fixture_pair) -> None:
    """The night-start converter bound CarePlan's assess-plan classifier: exact binding caught it."""
    gold, g = fixture_pair
    enc = "Encounter/00000000-0000-4000-8000-000000000010"
    g.add_node("Concept/X|y", "Concept", system="X", system_uri="urn:x", code="y")
    g.add_edge(enc, "CODED_AS", "Concept/X|y", Provenance(Kind.ASSERTED, enc, "Encounter.type"))
    sc, cb = _scores(gold, g)
    assert cb["exact"]["matched"] == 16 and cb["lenient"]["matched"] == 17
    assert sc["micro"] == 1.0  # completeness is recall: an extra edge does not lower it
    view = GraphView(g)
    from medigraph.eval.metrics import extra_edges

    assert extra_edges(gold, view)["by_type"] == {"CODED_AS": 1}


def test_metric_sensitivity_times_labels_and_kinds(fixture_pair) -> None:
    gold, g = fixture_pair
    cond = g.node("Condition/00000000-0000-4000-8000-000000000020")
    cond.props["effective_start"] = "2021-03-01T14:00:00+00:00"  # same instant, other offset: still a match
    assert _scores(gold, g)[0]["by_type"]["START_TIME"]["matched"] == 17
    cond.props["effective_start"] = "2021-03-01T09:00:00"  # local time read as UTC: a different instant
    assert _scores(gold, g)[0]["by_type"]["START_TIME"]["matched"] == 16
    g.node("DocumentReference/00000000-0000-4000-8000-000000000070").label = "DocumentReference"
    assert _scores(gold, g)[0]["by_type"]["EVENT"]["matched"] == 18
    # an edge only counts when it is asserted
    e = g.out_edges("Procedure/00000000-0000-4000-8000-000000000060", "REASON")[0]
    g.remove_edge(*e.key)
    g.add_edge(e.src, e.type, e.dst, Provenance(Kind.INFERRED, e.src, rule="test"))
    assert _scores(gold, g)[0]["by_type"]["REASON"]["matched"] == 2


def test_negated_patient_link_needs_the_not_edge() -> None:
    raw, _ = read_inputs([FIX])
    mr = next(e["resource"] for e in raw[0]["entry"] if e["resource"]["id"].endswith("000000000030"))
    mr["doNotPerform"] = True
    gold = gold_facts(raw)
    g, _ = build_graph(raw)
    sc, _ = _scores(gold, g)
    assert sc["by_type"]["PATIENT_LINK"]["matched"] == 17  # the converter wrote NOT_PRESCRIBED
    pat, mid = "Patient/00000000-0000-4000-8000-000000000001", mr["resourceType"] + "/" + mr["id"]
    g.remove_edge(pat, "NOT_PRESCRIBED", mid)
    g.add_edge(pat, "PRESCRIBED", mid, Provenance(Kind.ASSERTED, mid, "MedicationRequest.subject"))
    assert _scores(gold, g)[0]["by_type"]["PATIENT_LINK"]["matched"] == 16


# ---- CLI and the graph hash ----------------------------------------------------------------------
def test_cli_eval_structural_on_fixture(tmp_path, capsys) -> None:
    out = tmp_path / "metrics.json"
    assert main(["eval", "structural", "--cohort", str(FIX), "-o", str(out)]) == 0
    m = json.loads(out.read_text(encoding="utf-8"))
    assert m["data_label"] == "synthetic" and len(m["graph_sha256"]) == 64
    assert m["structured_completeness"]["micro"] == 1.0
    assert json.loads(capsys.readouterr().out)["code_binding"] == {"exact": 1.0, "lenient": 1.0}


def test_cli_eval_feasibility_on_fixture(tmp_path) -> None:
    out = tmp_path / "f.json"
    assert main(["eval", "feasibility", "--cohort", str(FIX), "-o", str(out)]) == 0
    f = json.loads(out.read_text(encoding="utf-8"))
    assert f["data_label"] == "synthetic"
    assert f["templates"]["T05"]["status"].startswith("needs injected note facts")
    # Fixture: clopidogrel's prescribing encounter has no report; ibuprofen's has the metabolic panel.
    assert f["templates"]["T04"]["candidates"] == 1


def test_structural_metrics_carry_label_and_hash(fixture_pair) -> None:
    gold, g = fixture_pair
    m = structural_metrics(gold, g)
    assert m["data_label"] == "synthetic" and m["graph_sha256"] == g.content_sha256()


def test_content_sha256_ignores_insertion_order_but_not_content() -> None:
    def make(order: list[str]) -> Graph:
        g = Graph()
        for nid in order:
            g.add_node(nid, "X", v=nid)
        for a, b in (("a", "b"), ("b", "c")):
            g.add_edge(a, "R", b, Provenance(Kind.ASSERTED, a, "p"))
        return g

    g1, g2 = make(["a", "b", "c"]), make(["c", "a", "b"])
    assert g1.content_sha256() == g2.content_sha256() == Graph.from_dict(g1.to_dict()).content_sha256()
    g2.node("c").props["v"] = "changed"
    assert g1.content_sha256() != g2.content_sha256()


# ---- crafted edge shapes: gold and the converter agree (docs/eval-disagreements.md G1-G4) ---------
def _edge_shape_bundle() -> dict:
    """Shapes absent from the cohort. Before the G1-G4 fixes: 53/56 facts, binding 8/9 (synthetic)."""
    sct, rx, npi = "http://snomed.info/sct", "http://www.nlm.nih.gov/research/umls/rxnorm", "urn:npi"
    us_core = "http://hl7.org/fhir/us/core/CodeSystem/careplan-category"

    def ref(i: str) -> dict:
        return {"reference": f"urn:uuid:{i}"}

    def code(system: str, c: str) -> dict:
        return {"coding": [{"system": system, "code": c}]}

    resources = [
        {"resourceType": "Patient", "id": "p", "managingOrganization": ref("org")},
        {"resourceType": "Organization", "id": "org"},
        {"resourceType": "Practitioner", "id": "d1", "identifier": [{"system": npi, "value": "1"}]},
        {"resourceType": "Practitioner", "id": "d2", "identifier": [{"system": npi, "value": "1"}]},
        {
            "resourceType": "Encounter",
            "id": "e",
            "subject": ref("p"),
            "period": {"start": "2020-01-01T10:00:00Z"},
            "type": [code(sct, "1"), code(sct, "2")],
            "participant": [{"individual": {"reference": f"Practitioner?identifier={npi}|1"}}],  # G4
            "diagnosis": [{"condition": ref("c1")}],
        },
        {  # G2: no occurrenceDateTime; `recorded` is the fallback
            "resourceType": "Immunization",
            "id": "i",
            "status": "completed",
            "patient": ref("p"),
            "encounter": ref("e"),
            "vaccineCode": code("http://hl7.org/fhir/sid/cvx", "140"),
            "occurrenceString": "last autumn",
            "recorded": "2020-01-01T10:05:00Z",
        },
        {  # G1: a period with only an end
            "resourceType": "Observation",
            "id": "o",
            "status": "final",
            "subject": ref("p"),
            "encounter": ref("e"),
            "code": code("http://loinc.org", "2160-0"),
            "effectivePeriod": {"end": "2020-01-01T10:20:00Z"},
            "issued": "2020-01-01T10:30:00Z",
            "hasMember": [ref("o2")],
        },
        {
            "resourceType": "Observation",
            "id": "o2",
            "status": "final",
            "subject": ref("p"),
            "code": code("http://loinc.org", "2093-3"),
            "effectiveDateTime": "2020-01-01T10:10:00.1234567Z",
        },
        {  # G1 again, on onsetPeriod
            "resourceType": "Condition",
            "id": "c1",
            "subject": ref("p"),
            "encounter": ref("e"),
            "code": code(sct, "44054006"),
            "onsetPeriod": {"end": "2019-12-01"},
            "recordedDate": "2019-12-15",
        },
        {  # G3: one CodeableConcept mixing the US Core classifier and a real code
            "resourceType": "CarePlan",
            "id": "cp",
            "status": "active",
            "intent": "plan",
            "subject": ref("p"),
            "encounter": ref("e"),
            "period": {"start": "2020-01-01"},
            "addresses": [ref("c1")],
            "category": [
                {"coding": [{"system": us_core, "code": "assess-plan"}, {"system": sct, "code": "7"}]}
            ],
        },
        {
            "resourceType": "Procedure",
            "id": "pr",
            "status": "not-done",
            "subject": ref("p"),
            "encounter": ref("e"),
            "code": code(sct, "3"),
            "performedDateTime": "2020-01",
            "reasonReference": [ref("o")],
            "performer": [{"actor": ref("org")}],
        },
        {
            "resourceType": "MedicationRequest",
            "id": "mr",
            "status": "active",
            "intent": "order",
            "subject": ref("p"),
            "contained": [{"resourceType": "Medication", "id": "m", "code": code(rx, "9")}],
            "medicationReference": {"reference": "#m"},
            "authoredOn": "2020-01-01T05:00:00-05:00",
            "requester": ref("org"),
            "reasonCode": [code(sct, "44054006")],
        },
        {
            "resourceType": "DocumentReference",
            "id": "n",
            "status": "current",
            "subject": ref("p"),
            "type": code("http://loinc.org", "34117-2"),
            "context": {"encounter": [ref("e")], "period": {"start": "2020-01-01T10:00:00Z"}},
            "author": [ref("d1")],
        },
    ]
    entries = [{"fullUrl": f"urn:uuid:{r['id']}", "resource": r} for r in resources]
    return {"resourceType": "Bundle", "type": "collection", "entry": entries}


def test_gold_and_converter_agree_on_edge_shapes() -> None:
    gold = gold_facts([_edge_shape_bundle()])
    g, _ = build_graph([_edge_shape_bundle()])
    m = structural_metrics(gold, g)
    sc, cb = m["structured_completeness"], m["code_binding"]
    assert (sc["matched"], sc["total"]) == (56, 56), sc["miss_examples"]
    assert sc["by_type"]["MEMBER_OF"]["total"] == 1 and sc["by_type"]["DIAGNOSIS"]["total"] == 1
    assert (cb["exact"]["matched"], cb["denominator"]) == (9, 9), cb["exact_miss_examples"]
    extra = m["graph_edges_without_gold_fact"]
    assert extra["by_type"] == {}  # before G3/G4: a CODED_AS to assess-plan and a PERFORMED_BY to d2
    assert extra["edges_to_unresolved_stubs"] == {"PERFORMED_BY": 1}  # the ambiguous NPI (G4)
    assert gold.counts["unresolved_by_element"] == {"Encounter.participant.individual": 1}


def test_every_results_file_is_labelled_synthetic() -> None:
    files = [p for p in (ROOT / "results").rglob("*.json") if "raw" not in p.parts]
    assert files
    for p in files:
        assert json.loads(p.read_text(encoding="utf-8")).get("data_label") == "synthetic", p
    for folder in {p.parent for p in files}:
        assert "synthetic" in (folder / "README.md").read_text(encoding="utf-8").lower(), folder
    # every row of every results .jsonl (predictions.jsonl; M7 adds llm_cache.jsonl) carries it too
    rows = [p for p in (ROOT / "results").rglob("*.jsonl") if "raw" not in p.parts]
    assert rows
    for p in rows:
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines()):
            if line.strip():
                assert json.loads(line).get("data_label") == "synthetic", (p, i)


def test_feasibility_undated_diagnosis_encounter() -> None:
    """Review finding "Feasibility crashes (ValueError) when a diagnosis encounter has no period.start".

    T02 took min() over the starts of the encounters where a condition was first diagnosed. When none
    had a start (Encounter.period is optional) or none was linked to the patient, min() got an empty
    sequence and `medigraph eval feasibility` failed. Such a condition now gives no T02 candidate.
    """

    def ref(i: str) -> dict:
        return {"reference": f"urn:uuid:{i}"}

    def bundle(*resources: dict) -> dict:
        entries = [{"fullUrl": f"urn:uuid:{r['id']}", "resource": r} for r in resources]
        return {"resourceType": "Bundle", "type": "collection", "entry": entries}

    p, p2 = {"resourceType": "Patient", "id": "p"}, {"resourceType": "Patient", "id": "p2"}
    e2 = {"resourceType": "Encounter", "id": "e2", "subject": ref("p"), "period": {"start": "2021-01-01"}}
    cond = {
        "resourceType": "Condition",
        "id": "c",
        "subject": ref("p"),
        "encounter": ref("e1"),
        "code": {"coding": [{"system": "http://snomed.info/sct", "code": "1", "display": "X"}]},
        "onsetDateTime": "2020-01-01",
    }
    undated = {"resourceType": "Encounter", "id": "e1", "subject": ref("p")}
    other_patients = {**undated, "subject": ref("p2"), "period": {"start": "2019-01-01"}}
    no_patient = {"resourceType": "Encounter", "id": "e1", "period": {"start": "2019-01-01"}}
    for case in ([p, undated, e2, cond], [p, p2, other_patients, e2, cond], [p, no_patient, e2, cond]):
        t02 = feasibility([bundle(*case)])["templates"]["T02"]
        assert t02["candidates_all"] == 0, t02
    dated = {**undated, "period": {"start": "2020-01-01T09:00:00Z"}}  # control: a dated one counts
    assert feasibility([bundle(p, dated, e2, cond)])["templates"]["T02"]["candidates_all"] == 1


# ---- honest wording of the structural results (review findings on the docs) ----------------------
def _flat(path) -> str:
    """A doc's text with line breaks folded, so phrases wrapped across lines still match."""
    return " ".join(path.read_text(encoding="utf-8").split())


def test_docs_first_run_not_after_fixes() -> None:
    """Review finding "Docs say the converter was fixed until it hit the floor; the first gold run on
    the cohort was already 1.0".

    Run A, the first gold run on the cohort, scored 1.0 / 1.0. G0 was fixed before gold existed, and
    0.9957 is a later, retroactive run against the night-start converter. The docs must not present
    the 1.0 as reached "after fixes" or 0.9957 as the pre-fix value the metric found.
    """
    docs = {name: _flat(ROOT / name) for name in ("README.md", "docs/PLAN.md", "docs/eval-disagreements.md")}
    for name, text in docs.items():
        for phrase in ("fixed until", "after fixes", "fixed where they disagreed", "before tonight's fixes"):
            assert phrase not in text, (name, phrase)
        assert "first gold run" in text, name
        assert "retroactive" in text, name  # 0.9957 is named for what it is
    readme_lines = (ROOT / "README.md").read_text(encoding="utf-8").splitlines()
    status_row = next(ln for ln in readme_lines if ln.startswith("| Structural"))
    assert "first gold run" in status_row and "after fixes" not in status_row


def test_independence_caveat_in_readme_and_metrics(fixture_pair) -> None:
    """Review finding "README independence claim leaves out that the spec copies the converter's own
    choices".

    The spec was written after reading the converter and, where PLAN.md was silent, mostly follows its
    choices. README, the metrics `about` text and the results README must say so, and the README must
    not claim the graph is "never graded against itself".
    """
    caveat, limit = "written after reading the converter", "not that the rules are right"
    readme = _flat(ROOT / "README.md")
    assert "never graded against itself" not in readme
    committed = json.loads((RESULTS / "metrics.json").read_text(encoding="utf-8"))
    gold, g = fixture_pair
    for where, text in (
        ("README.md", readme),
        ("results/structural/README.md", _flat(RESULTS / "README.md")),
        ("docs/eval-spec.md", _flat(ROOT / "docs" / "eval-spec.md")),
        ("metrics.json about", committed["about"]),
        ("structural_metrics about", structural_metrics(gold, g)["about"]),
    ):
        assert caveat in text and limit in text, where
