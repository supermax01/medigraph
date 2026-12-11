"""Unit tests for scripts/cohort/make_cohort.py on a tiny fake Synthea output folder (no Java)."""

from __future__ import annotations

import base64
import copy
import gzip
import hashlib
import json
from pathlib import Path

import pytest

from tests.conftest import load_make_cohort

mc = load_make_cohort()
V2 = "http://terminology.hl7.org/CodeSystem/v2-0203"
NPI = "http://hl7.org/fhir/sid/us-npi"
SYN = "https://github.com/synthetichealth/synthea"
NOTE = base64.b64encode(b"note text").decode()


def cfg(**select) -> dict:
    c = mc.load_config()
    c = copy.deepcopy(c)
    c["select"].update(
        {"patients": 2, "min_encounters": 1, "min_conditions": 1, "min_medication_requests": 1, **select}
    )
    return c


def ident(code: str, value: str) -> dict:
    return {"type": {"coding": [{"system": V2, "code": code}]}, "system": f"urn:{code}", "value": value}


def patient_bundle(
    pid: str, *, dead: bool = False, encounters: int = 1, npi: str = "1", org: str = "o1"
) -> dict:
    pat = {
        "resourceType": "Patient",
        "id": pid,
        "identifier": [
            {"system": SYN, "value": pid},
            ident("MR", pid),
            ident("SS", "999-00-0000"),
            ident("DL", "S999"),
            ident("PPN", "X999X"),
        ],
    }
    if dead:
        pat["deceasedDateTime"] = "2020-01-01T00:00:00Z"
    res = [pat]
    for i in range(encounters):
        res.append(
            {
                "resourceType": "Encounter",
                "id": f"{pid}-e{i}",
                "subject": {"reference": f"urn:uuid:{pid}"},
                "participant": [{"individual": {"reference": f"Practitioner?identifier={NPI}|{npi}"}}],
                "serviceProvider": {"reference": f"Organization?identifier={SYN}|{org}"},
            }
        )
    res += [
        {"resourceType": "Condition", "id": f"{pid}-c", "subject": {"reference": f"urn:uuid:{pid}"}},
        {"resourceType": "MedicationRequest", "id": f"{pid}-m", "subject": {"reference": f"urn:uuid:{pid}"}},
        {"resourceType": "Claim", "id": f"{pid}-claim"},
        {"resourceType": "ExplanationOfBenefit", "id": f"{pid}-eob"},
        {"resourceType": "Provenance", "id": f"{pid}-prov"},
        {
            "resourceType": "DiagnosticReport",
            "id": f"{pid}-dr",
            "presentedForm": [{"contentType": "text/plain; charset=utf-8", "data": NOTE}],
        },
        {
            "resourceType": "DiagnosticReport",
            "id": f"{pid}-dr-unique",
            "presentedForm": [{"contentType": "text/plain", "data": base64.b64encode(b"only here").decode()}],
        },
        {
            "resourceType": "DocumentReference",
            "id": f"{pid}-doc",
            "content": [{"attachment": {"contentType": "text/plain; charset=utf-8", "data": NOTE}}],
        },
    ]
    return {
        "resourceType": "Bundle",
        "type": "transaction",
        "entry": [{"fullUrl": f"urn:uuid:{r['id']}", "resource": r} for r in res],
    }


def provider_bundles() -> dict[str, dict]:
    def org(oid):
        return {"resourceType": "Organization", "id": oid, "identifier": [{"system": SYN, "value": oid}]}

    def loc(lid, oid):
        return {
            "resourceType": "Location",
            "id": lid,
            "identifier": [{"system": SYN, "value": lid}],
            "managingOrganization": {"identifier": {"system": SYN, "value": oid}},
        }

    def doc(npi):
        return {
            "resourceType": "Practitioner",
            "id": f"d{npi}",
            "identifier": [{"system": NPI, "value": npi}],
        }

    def role(npi, oid):
        return {
            "resourceType": "PractitionerRole",
            "id": f"r{npi}",
            "practitioner": {"identifier": {"system": NPI, "value": npi}},
            "organization": {"identifier": {"system": SYN, "value": oid}},
        }

    def b(*rs):
        entries = [{"fullUrl": f"urn:uuid:{r['id']}", "resource": r} for r in rs]
        return {"resourceType": "Bundle", "type": "batch", "entry": entries}

    return {
        "hospitalInformation1767225600000.json": b(org("o1"), org("o2"), org("o3"), loc("l1", "o1")),
        "practitionerInformation1767225600000.json": b(doc("1"), doc("2"), role("1", "o3"), role("2", "o2")),
    }


def fake_output(tmp_path: Path) -> Path:
    """Patients in file order that is not id order; one dead, one with no encounter, one too big."""
    fhir = tmp_path / "run" / "out" / "fhir"
    fhir.mkdir(parents=True)
    bundles = {
        "Zed_p4.json": patient_bundle("p4"),
        "Amy_p1.json": patient_bundle("p1", dead=True),
        "Bob_p2.json": patient_bundle("p2", encounters=0),
        "Cat_p3.json": patient_bundle("p3", encounters=3),
        "Dan_p5.json": patient_bundle("p5"),
        **provider_bundles(),
    }
    for name, bundle in bundles.items():
        (fhir / name).write_text(json.dumps(bundle, indent=2))
    return fhir


def test_selection_follows_d3_in_patient_id_order(tmp_path) -> None:
    fhir = fake_output(tmp_path)
    c = cfg(max_resources=8)  # p3 (3 encounters) has 9 resources after slimming, the others 7
    outputs, manifest = mc.slim(fhir, c)
    rows = {r["patient_id"]: r for r in manifest["selection"]["candidates"]}
    assert [r["patient_id"] for r in manifest["selection"]["candidates"]] == ["p1", "p2", "p3", "p4", "p5"]
    assert rows["p1"]["reasons"] == ["deceased"]
    assert rows["p2"]["reasons"] == ["encounters < 1"]
    assert rows["p3"]["resources"] == 9 and rows["p3"]["reasons"] == ["resources after slimming > 8"]
    assert rows["p4"]["resources"] == 7
    assert rows["p4"]["kept"] and rows["p5"]["kept"]
    patients = sorted(n for n, info in manifest["files"].items() if info["kind"] == "patient")
    assert patients == ["p4.json.gz", "p5.json.gz"] == sorted(n for n in outputs if n[1].isdigit())
    assert "hospitalInformation.json.gz" in outputs and "practitionerInformation.json.gz" in outputs


def test_not_enough_patients_stops(tmp_path) -> None:
    with pytest.raises(SystemExit, match="only 2 of 5 patients"):
        mc.slim(fake_output(tmp_path), cfg(patients=3, max_resources=8))


def test_slim_strips_billing_pii_identifiers_and_duplicate_note_copies(tmp_path) -> None:
    outputs, manifest = mc.slim(fake_output(tmp_path), cfg())
    bundle = outputs["p4.json.gz"]
    types = [e["resource"]["resourceType"] for e in bundle["entry"]]
    assert not {"Claim", "ExplanationOfBenefit", "Provenance"} & set(types)
    pat = bundle["entry"][0]["resource"]
    codes = [c["code"] for i in pat["identifier"] for c in (i.get("type") or {}).get("coding", [])]
    assert codes == ["MR"] and len(pat["identifier"]) == 2
    reports = {
        e["resource"]["id"]: e["resource"]
        for e in bundle["entry"]
        if e["resource"]["resourceType"] == "DiagnosticReport"
    }
    assert "presentedForm" not in reports["p4-dr"]  # same text is in the DocumentReference
    assert reports["p4-dr-unique"]["presentedForm"]  # no copy elsewhere: kept
    st = manifest["stripped"]
    assert st["patient_identifiers_removed"] == {"DL": 2, "PPN": 2, "SS": 2}
    assert st["resources_removed_from_kept_patients"] == {
        "Claim": 2,
        "ExplanationOfBenefit": 2,
        "Provenance": 2,
    }
    assert st["diagnostic_report_presented_form_stripped"] == 2
    assert st["diagnostic_report_presented_form_kept"] == 2


def test_provider_bundles_are_pruned_to_what_kept_patients_reach(tmp_path) -> None:
    outputs, manifest = mc.slim(fake_output(tmp_path), cfg())
    hosp = {e["resource"]["id"] for e in outputs["hospitalInformation.json.gz"]["entry"]}
    prac = {e["resource"]["id"] for e in outputs["practitionerInformation.json.gz"]["entry"]}
    # kept patients reference Practitioner npi 1 and Organization o1; role r1 belongs to d1 and
    # points at o3, so o3 stays too. d2, r2 and o2 are only reachable from nobody kept.
    assert prac == {"d1", "r1"}
    assert hosp == {"o1", "o3"}
    assert manifest["stripped"]["provider_bundles"]["dropped"] == {
        "Location": 1,
        "Organization": 1,
        "Practitioner": 1,
        "PractitionerRole": 1,
    }


def test_location_is_kept_when_a_patient_references_it(tmp_path) -> None:
    fhir = fake_output(tmp_path)
    p = json.loads((fhir / "Zed_p4.json").read_text())
    p["entry"][1]["resource"]["location"] = [{"location": {"reference": f"Location?identifier={SYN}|l1"}}]
    (fhir / "Zed_p4.json").write_text(json.dumps(p))
    outputs, _ = mc.slim(fhir, cfg())
    assert "l1" in {e["resource"]["id"] for e in outputs["hospitalInformation.json.gz"]["entry"]}


def test_write_cohort_is_canonical_reproducible_and_removes_stale_files(tmp_path) -> None:
    outputs, manifest = mc.slim(fake_output(tmp_path), cfg())
    cohort, man = tmp_path / "data" / "cohort", tmp_path / "data" / "MANIFEST.cohort.json"
    cohort.mkdir(parents=True)
    (cohort / "stale.json.gz").write_bytes(b"x")
    (cohort / "README.md").write_text("synthetic")
    mc.write_cohort(outputs, manifest, cohort, man)
    assert not (cohort / "stale.json.gz").exists() and (cohort / "README.md").exists()
    first = {p.name: p.read_bytes() for p in cohort.glob("*.json.gz")}
    m = json.loads(man.read_text())
    for name, blob in first.items():
        assert blob[4:8] == b"\x00\x00\x00\x00", "gzip mtime must be 0"
        raw = gzip.decompress(blob)
        assert hashlib.sha256(raw).hexdigest() == m["files"][name]["sha256"]
        assert (
            raw
            == json.dumps(json.loads(raw), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        )
    # a second slim of the same output gives the same manifest and the same files
    outputs2, manifest2 = mc.slim(fake_output(tmp_path / "again"), cfg())
    assert manifest2 == manifest
    mc.write_cohort(outputs2, manifest2, cohort, man)
    assert {p.name: p.read_bytes() for p in cohort.glob("*.json.gz")} == first


def test_unexpected_file_in_output_is_an_error(tmp_path) -> None:
    fhir = fake_output(tmp_path)
    (fhir / "something.json").write_text(json.dumps({"resourceType": "Bundle", "entry": []}))
    with pytest.raises(ValueError, match="unexpected file"):
        mc.slim(fhir, cfg())


def test_synthea_argv_has_the_planned_flags(tmp_path) -> None:
    c = mc.load_config()
    argv = mc.synthea_argv(c, Path("/x/synthea.jar"), tmp_path, population=None, threads=None)
    joined = " ".join(argv)
    for part in ("-s 16", "-cs 16", "-r 20260101", "-e 20260101", "-p 40", "-a 45-85"):
        assert part in joined
    assert argv[-1] == "Massachusetts"
    assert f"--exporter.baseDirectory={tmp_path / 'out'}/" in argv
    assert "--exporter.years_of_history=10" in argv
    assert "--generate.thread_pool_size=1" in argv
    assert f"-Djava.io.tmpdir={tmp_path / 'tmp'}" in argv
    assert "-p 1" in " ".join(mc.synthea_argv(c, Path("j"), tmp_path, population=1, threads=None))


def test_display_paths_hide_local_folders() -> None:
    run = mc.REPO / "output" / "synthea" / "run"
    assert mc._display_path(f"{run}/out/", run) == "<run>/out/"
    assert mc._display_path(f"{mc.REPO}/tools/x.jar") == "<repo>/tools/x.jar"


def test_verify_jar_refuses_a_wrong_hash(tmp_path) -> None:
    c = copy.deepcopy(mc.load_config())
    jar = tmp_path / "fake.jar"
    jar.write_bytes(b"not synthea")
    c["synthea"]["jar_path"] = str(jar)  # absolute: REPO / abs == abs
    with pytest.raises(SystemExit, match="does not match"):
        mc.verify_jar(c)


def test_audit_check_fails_when_reruns_differ_from_the_committed_cohort(
    tmp_path, monkeypatch, capsys
) -> None:
    """Gemini audit 5.1: `make_cohort.py --check` exits 0 even when Synthea reruns differ from the committed
    cohort.

    ``cmd_check`` recorded ``differs_from_committed`` in its report but set the exit code only from the
    run-to-run comparison, so two identical reruns that drifted from the committed cohort passed. Synthea
    is stubbed: each "run" slims to a given manifest."""
    c = copy.deepcopy(mc.load_config())
    c["output"]["manifest"] = "MANIFEST.cohort.json"
    c["output"]["raw_dir"] = "raw"
    (tmp_path / "raw").mkdir()
    monkeypatch.setattr(mc, "REPO", tmp_path)
    committed = {"files": {"a.json.gz": {"sha256": "1"}, "b.json.gz": {"sha256": "2"}}, "selection": {"k": 1}}
    drifted = {"files": {"a.json.gz": {"sha256": "1"}, "b.json.gz": {"sha256": "X"}}, "selection": {"k": 1}}

    def check(run_a: dict, run_b: dict, *, with_committed: bool = True) -> tuple[int, dict]:
        manifest = tmp_path / "MANIFEST.cohort.json"
        manifest.unlink(missing_ok=True)
        if with_committed:
            manifest.write_text(json.dumps(committed))
        slims = {"check-a": run_a, "check-b": run_b}
        monkeypatch.setattr(mc, "cmd_run", lambda _cfg, name, threads=None: tmp_path / "raw" / name)
        monkeypatch.setattr(mc, "_fhir_dir", lambda raw: raw)
        monkeypatch.setattr(mc, "_run_info", lambda raw: {"elapsed_s": 1.0})
        monkeypatch.setattr(mc, "slim", lambda fhir, _cfg, _info: ({}, copy.deepcopy(slims[fhir.name])))
        rc = mc.cmd_check(c)
        capsys.readouterr()
        return rc, json.loads((tmp_path / "raw" / "check-report.json").read_text())

    rc, rep = check(committed, committed)
    assert rc == 0 and rep["differs_from_committed"] == [] and rep["identical_between_runs"]
    rc, rep = check(drifted, drifted)  # the reruns agree with each other but not with the committed cohort
    assert rep["identical_between_runs"] and rep["differs_from_committed"] == ["b.json.gz"]
    assert rc == 1
    rc, rep = check(committed, drifted)
    assert rc == 1 and rep["differing_files"] == ["b.json.gz"]
    rc, _ = check(committed, {**committed, "selection": {"k": 2}})  # same files, other patients selected
    assert rc == 1
    rc, rep = check(drifted, drifted, with_committed=False)  # no committed manifest yet: nothing to compare
    assert rc == 0 and rep["differs_from_committed"] is None
