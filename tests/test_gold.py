"""Gold facts (medigraph.gold): independence from the converter, and hand-checked facts on the fixture.

The fixture is fully synthetic (tests/fixtures/make_fixture.py). The expected list below was written
by hand from the fixture and docs/eval-spec.md, not from the gold code's output or the graph.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from medigraph.gold.facts import Fact, gold_facts
from medigraph.gold.raw import GoldShapeError, RawIndex, parse_time, read_inputs, utc_text
from tests.conftest import FIX, ROOT

GOLD_DIR = ROOT / "src" / "medigraph" / "gold"
SCT, LOINC, RX = "http://snomed.info/sct", "http://loinc.org", "http://www.nlm.nih.gov/research/umls/rxnorm"
US_CORE = "http://hl7.org/fhir/us/core/CodeSystem/careplan-category"
MED_CODE = {"coding": [{"system": RX, "code": "7"}]}


def n(rtype: str, k: int) -> str:
    return f"{rtype}/00000000-0000-4000-8000-{k:012d}"


# ---- independence (D12) --------------------------------------------------------------------------
def _imports(path: Path) -> list[tuple[int, str]]:
    """(relative level, module) for every import statement in a file."""
    out = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            out.extend((0, a.name) for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            out.append((node.level, node.module or ""))
    return out


def test_gold_independent_ast() -> None:
    """gold/ imports only the standard library and medigraph.gold.*, and never imports dynamically."""
    files = sorted(GOLD_DIR.glob("*.py"))
    assert {f.name for f in files} >= {
        "__init__.py",
        "raw.py",
        "facts.py",
        "feasibility.py",
        "templates.py",
        "suite.py",
    }
    for f in files:
        for level, module in _imports(f):
            if level == 0:
                top = module.split(".")[0]
                ok = (
                    top in sys.stdlib_module_names
                    or module == "medigraph.gold"
                    or module.startswith("medigraph.gold.")
                )
            else:
                ok = level == 1  # from . / from .raw: inside the gold package only
            assert ok, f"{f.name}: import of {'.' * level}{module}"
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                assert node.id not in {"__import__", "importlib"}, f"{f.name}: dynamic import"


def _modules_after_import(*modules: str) -> list[str]:
    code = (
        "import json, sys\n"
        + "".join(f"import {m}\n" for m in modules)
        + "print(json.dumps(sorted(m for m in sys.modules if m.split('.')[0] == 'medigraph')))"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    return json.loads(proc.stdout)


GOLD_MODULES = {
    "medigraph",
    "medigraph.gold",
    "medigraph.gold.raw",
    "medigraph.gold.facts",
    "medigraph.gold.feasibility",
    "medigraph.gold.notes",  # the note seeds' checks (M5); the templates read seeds through it (M6b)
    "medigraph.gold.templates",
    "medigraph.gold.suite",
}


def test_gold_independent_sys_modules() -> None:
    """Importing all of gold loads no other medigraph module."""
    loaded = _modules_after_import(
        "medigraph.gold.raw",
        "medigraph.gold.facts",
        "medigraph.gold.feasibility",
        "medigraph.gold.templates",
        "medigraph.gold.suite",
    )
    assert set(loaded) <= GOLD_MODULES, loaded


def test_gold_suite_run_loads_no_other_medigraph_module() -> None:
    """Building a whole question suite (on the trap fixture) still loads only gold modules."""
    code = (
        "import json, sys\n"
        "from medigraph.gold.raw import read_inputs\n"
        "from medigraph.gold.suite import suite_texts\n"
        "raw, _ = read_inputs(['tests/fixtures/trap'])\n"
        "texts = suite_texts(raw, None)\n"
        "assert texts\n"
        "print(json.dumps(sorted(m for m in sys.modules if m.split('.')[0] == 'medigraph')))"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    assert set(json.loads(proc.stdout)) <= GOLD_MODULES, proc.stdout


def test_eval_spec_does_not_import_the_converter() -> None:
    for level, module in _imports(ROOT / "src" / "medigraph" / "eval" / "spec.py"):
        assert level == 0 and module.split(".")[0] in sys.stdlib_module_names, module
    loaded = _modules_after_import("medigraph.eval.spec")
    assert "medigraph.fhir" not in loaded and "medigraph.temporal" not in loaded, loaded


def test_eval_metrics_does_not_import_the_converter() -> None:
    loaded = _modules_after_import("medigraph.eval.metrics")
    assert not {"medigraph.fhir", "medigraph.temporal", "medigraph.cohort_stats"} & set(loaded), loaded


# ---- gold facts on the fixture, by hand ----------------------------------------------------------
PAT, PRAC = n("Patient", 1), n("Practitioner", 900)
ENC = {10: ("185349003", "2021-03-01T14:00:00"), 11: ("183452005", "2022-05-10T18:00:00"),
       12: ("185389009", "2022-06-14T14:00:00"), 13: ("185349003", "2023-02-20T16:00:00")}  # fmt: skip


def _fixture_expected() -> set[Fact]:
    f: set[Fact] = {Fact("EVENT", PAT, "Patient"), Fact("EVENT", PRAC, "Practitioner")}

    def event(rtype: str, k: int, label: str, code: str, utc: str, enc: int | None) -> str:
        eid = n(rtype, k)
        f.add(Fact("EVENT", eid, label))
        f.add(Fact("PATIENT_LINK", PAT, eid))
        f.add(Fact("CODED_AS", eid, code))
        f.add(Fact("START_TIME", eid, f"{utc}.000000Z"))
        if enc is not None:
            f.add(Fact("DURING", eid, n("Encounter", enc)))
        return eid

    # Four encounters: type code, period.start in UTC (-05:00 / -04:00 offsets), the practitioner.
    for k, (code, utc) in ENC.items():
        f.add(Fact("PERFORMED_BY", event("Encounter", k, "Encounter", f"{SCT}|{code}", utc, None), PRAC))
    # Conditions: onsetDateTime.
    event("Condition", 20, "Condition", f"{SCT}|38341003", "2021-03-01T14:00:00", 10)
    event("Condition", 21, "Condition", f"{SCT}|230690007", "2022-05-10T18:00:00", 11)
    # Prescriptions: authoredOn; 30 has a requester; 32's code comes from Medication/33.
    mr30 = event("MedicationRequest", 30, "MedicationRequest", f"{RX}|314076", "2021-03-01T14:00:00", 10)
    mr31 = event("MedicationRequest", 31, "MedicationRequest", f"{RX}|309362", "2022-05-12T13:00:00", 11)
    event("MedicationRequest", 32, "MedicationRequest", f"{RX}|197806", "2023-02-20T16:15:00", 13)
    f |= {Fact("PERFORMED_BY", mr30, PRAC), Fact("REASON", mr30, n("Condition", 20), "ref")}
    f.add(Fact("REASON", mr31, n("Condition", 21), "ref"))
    # Observations: effectiveDateTime.
    for k, enc, utc in ((40, 10, "2021-03-01T14:10:00"), (41, 12, "2022-06-14T14:10:00"),
                        (42, 13, "2023-02-20T16:10:00")):  # fmt: skip
        event("Observation", k, "Observation", f"{LOINC}|2160-0", utc, enc)
    event("Observation", 43, "Observation", f"{LOINC}|85354-9", "2021-03-01T14:05:00", 10)
    event("Observation", 44, "Observation", f"{LOINC}|72166-2", "2021-03-01T14:05:00", 10)
    # The metabolic panel report holds Observation/42 (its second result is unresolvable: no fact).
    dr = event("DiagnosticReport", 50, "DiagnosticReport", f"{LOINC}|24323-8", "2023-02-20T16:10:00", 13)
    f.add(Fact("RESULT_OF", n("Observation", 42), dr))
    # The head CT: performedPeriod.start, reason the stroke.
    pr = event("Procedure", 60, "Procedure", f"{SCT}|77477000", "2022-05-10T19:00:00", 11)
    f.add(Fact("REASON", pr, n("Condition", 21), "ref"))
    # The note: label Note, time from `date` (S16), author, context.encounter.
    note = event("DocumentReference", 70, "Note", f"{LOINC}|34117-2", "2022-06-14T14:40:00", 12)
    f.add(Fact("PERFORMED_BY", note, PRAC))
    # Medication/33 is folded (no EVENT); Claim/80 is out of scope (no facts).
    return f


def test_gold_facts_on_fixture_equal_hand_written_list() -> None:
    bundles, skipped = read_inputs([FIX])
    assert not skipped
    gold = gold_facts(bundles)
    assert set(gold.facts) == _fixture_expected()
    assert len(gold.facts) == 93
    assert gold.counts["unresolved_by_element"] == {"DiagnosticReport.result": 1}
    assert gold.counts["out_of_scope_types"] == {"Claim": 1}
    assert gold.counts["folded"] == {"Medication": 1}
    assert gold.codes[n("MedicationRequest", 32)] == [f"{RX}|197806"]


# ---- unit rules ----------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("value", "utc"),
    [
        ("2022", "2022-01-01T00:00:00.000000Z"),
        ("2022-03", "2022-03-01T00:00:00.000000Z"),
        ("2022-03-04", "2022-03-04T00:00:00.000000Z"),
        ("2022-03-04T23:30:00+02:00", "2022-03-04T21:30:00.000000Z"),
        ("2022-03-04T23:30:00-05:00", "2022-03-05T04:30:00.000000Z"),
        ("2022-03-04T10:00:00.342-05:00", "2022-03-04T15:00:00.342000Z"),
        ("2022-03-04T10:00:00.1234567Z", "2022-03-04T10:00:00.123456Z"),
        ("2022-03-04T10:00:00", "2022-03-04T10:00:00.000000Z"),
    ],
)
def test_parse_time_rules(value: str, utc: str) -> None:
    assert utc_text(parse_time(value)) == utc


@pytest.mark.parametrize("value", ["2022-3-4", "2022-03-04T10:00Z", "yesterday", "2022-02-30", 20220101])
def test_parse_time_rejects_non_fhir(value: object) -> None:
    with pytest.raises(GoldShapeError):
        parse_time(value)


def _bundle(*resources: dict, urls: bool = True) -> dict:
    entries = []
    for r in resources:
        e: dict = {"resource": r}
        if urls and r.get("id"):
            e["fullUrl"] = f"urn:uuid:{r['id']}"
        entries.append(e)
    return {"resourceType": "Bundle", "type": "collection", "entry": entries}


P = {"resourceType": "Patient", "id": "p1", "identifier": [{"system": "urn:s", "value": "v1"}]}
DOC = {"resourceType": "Practitioner", "id": "d1", "identifier": [{"system": "urn:npi", "value": "9"}]}


def test_reference_forms_resolve() -> None:
    ix = RawIndex([_bundle(P, DOC)])
    for ref in (
        {"reference": "urn:uuid:p1"},
        {"reference": "Patient/p1"},
        {"reference": "https://example.org/fhir/Patient/p1/_history/3"},
        {"reference": "Patient?identifier=urn:s|v1"},
        {"identifier": {"system": "urn:s", "value": "v1"}},
        {"identifier": {"system": "urn:s", "value": "v1"}, "type": "Patient"},
    ):
        assert ix.resolve(ref, "t") == "Patient/p1", ref
    assert ix.resolve({"reference": "Patient/nope"}, "t") is None
    assert ix.resolve({"identifier": {"system": "urn:s", "value": "v1"}, "type": "Group"}, "t") is None
    with pytest.raises(GoldShapeError):
        ix.resolve("Patient/p1", "t")
    with pytest.raises(GoldShapeError):
        ix.resolve({"display": "only a name"}, "t")


def test_duplicates_keep_the_later_last_updated_then_the_later_copy() -> None:
    old = {"resourceType": "Condition", "id": "c", "meta": {"lastUpdated": "2024-01-02T00:00:00Z"}, "x": 1}
    new = {
        "resourceType": "Condition",
        "id": "c",
        "meta": {"lastUpdated": "2024-01-01T23:00:00-02:00"},
        "x": 2,
    }
    bare = {"resourceType": "Condition", "id": "c", "x": 3}
    assert RawIndex([_bundle(old, new)]).get("Condition/c").res["x"] == 2  # 01:00Z on the 2nd is later
    assert RawIndex([_bundle(new, old)]).get("Condition/c").res["x"] == 2
    assert RawIndex([_bundle(old, bare)]).get("Condition/c").res["x"] == 1  # no lastUpdated is older
    tie = {**old, "x": 4}
    ix = RawIndex([_bundle(old, tie)])
    assert ix.get("Condition/c").res["x"] == 4 and ix.counts["duplicates"] == 1


def _enc(**kw) -> dict:
    return {"resourceType": "Encounter", "id": "e1", "subject": {"reference": "urn:uuid:p1"},
            "period": {"start": "2020-01-01T10:00:00Z"}, **kw}  # fmt: skip


def test_negated_record_keeps_its_facts_and_marks_the_link() -> None:
    mr = {
        "resourceType": "MedicationRequest",
        "id": "m1",
        "status": "completed",
        "doNotPerform": True,
        "medicationCodeableConcept": {"coding": [{"system": RX, "code": "1"}]},
        "subject": {"reference": "urn:uuid:p1"},
        "encounter": {"reference": "urn:uuid:e1"},
        "authoredOn": "2020-01-01",
    }
    gold = gold_facts([_bundle(P, _enc(), mr)])
    assert Fact("PATIENT_LINK", "Patient/p1", "MedicationRequest/m1", "negated") in gold.facts
    assert Fact("DURING", "MedicationRequest/m1", "Encounter/e1") in gold.facts
    assert Fact("CODED_AS", "MedicationRequest/m1", f"{RX}|1") in gold.facts
    assert gold.counts["negated"] == {"MedicationRequest": 1}


def test_entered_in_error_makes_no_facts_and_references_to_it_none() -> None:
    cond = {
        "resourceType": "Condition",
        "id": "c1",
        "status": "entered-in-error",
        "code": {"coding": [{"system": SCT, "code": "1"}]},
        "subject": {"reference": "urn:uuid:p1"},
    }
    gold = gold_facts([_bundle(P, cond, _enc(reasonReference=[{"reference": "urn:uuid:c1"}]))])
    assert not [f for f in gold.facts if "Condition/c1" in (f.src, f.dst)]
    assert gold.counts["entered_in_error"] == {"Condition": 1}
    assert gold.counts["references_to_entered_in_error"] == {"Condition": 1}


def test_careplan_drops_us_core_classifier_codings() -> None:
    plan = {
        "resourceType": "CarePlan",
        "id": "cp",
        "subject": {"reference": "urn:uuid:p1"},
        "category": [
            {"coding": [{"system": US_CORE, "code": "assess-plan"}]},
            {"coding": [{"system": SCT, "code": "735985000"}]},
        ],
        "activity": [{"detail": {"reasonReference": [{"reference": "urn:uuid:zzz"}]}}],
    }
    gold = gold_facts([_bundle(P, plan)])
    assert gold.codes["CarePlan/cp"] == [f"{SCT}|735985000"]
    assert gold.counts["out_of_scope_elements"] == {"CarePlan.activity.detail.reasonReference": 1}
    assert "unresolved_by_element" not in gold.counts  # out-of-scope references are not even resolved


def test_contained_medication_reference() -> None:
    mr = {
        "resourceType": "MedicationRequest",
        "id": "m1",
        "contained": [{"resourceType": "Medication", "id": "med", "code": MED_CODE}],
        "medicationReference": {"reference": "#med"},
        "subject": {"reference": "urn:uuid:p1"},
        "authoredOn": "2020-01-01",
    }
    gold = gold_facts([_bundle(P, mr)])
    assert gold.codes["MedicationRequest/m1"] == [f"{RX}|7"]


@pytest.mark.parametrize(
    "bad",
    [
        _enc(type=[{"system": SCT, "code": "1"}]),  # a bare Coding where a CodeableConcept belongs
        _enc(type=[{"coding": [{"code": "1"}]}]),  # a coding without a system
        _enc(subject=[{"reference": "urn:uuid:p1"}]),  # a list where one Reference belongs
        _enc(subject={"reference": "urn:uuid:d1"}),  # a patient link to a Practitioner
        _enc(partOf={"reference": "urn:uuid:p1"}),  # a reference element neither read nor allow-listed
        _enc(period={"start": "01/02/2020"}),  # not a FHIR dateTime
        _enc(
            reasonReference=[{"reference": "urn:uuid:med"}]
        ),  # a Medication reached outside medicationReference
        {"resourceType": "EpisodeOfCare", "id": "x"},  # a resource type neither in scope nor allow-listed
    ],
)
def test_unexpected_shapes_raise(bad: dict) -> None:
    med = {"resourceType": "Medication", "id": "med", "code": MED_CODE}
    with pytest.raises(GoldShapeError):
        gold_facts([_bundle(P, DOC, med, bad)])


def test_out_of_scope_types_are_counted_not_raised() -> None:
    team = {"resourceType": "CareTeam", "id": "t", "participant": [{"member": {"reference": "urn:uuid:p1"}}]}
    gold = gold_facts([_bundle(P, team)])
    assert gold.counts["out_of_scope_types"] == {"CareTeam": 1}
    assert set(gold.facts) == {Fact("EVENT", "Patient/p1", "Patient")}
