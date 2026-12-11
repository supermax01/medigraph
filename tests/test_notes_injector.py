"""The note injector (M5): synthetic notes with note-only facts, and their seeds.

Checks the committed ``data/cohort/notes/`` and ``data/eval/gold/notes_seeds.jsonl`` against a fresh
injection and against the raw cohort FHIR. All of it is synthetic: made-up text about made-up Synthea
patients.
"""

from __future__ import annotations

import base64
import gzip
import json
import re
import tomllib
import uuid
from collections import Counter
from pathlib import Path

import pytest

from medigraph.gold.raw import parse_time
from medigraph.synth import notes as synth
from tests.conftest import COHORT_DIR, COHORT_TOML, NOTES_DIR, ROOT, SEEDS

JAR = ROOT / "tools" / "synthea" / "synthea-with-dependencies.jar"


@pytest.fixture(scope="module")
def fresh() -> synth.Injection:
    return synth.inject_cohort([COHORT_DIR])


@pytest.fixture(scope="module")
def committed() -> dict[str, dict]:
    return {p.name: json.loads(p.read_text(encoding="utf-8")) for p in sorted(NOTES_DIR.glob("*.json"))}


@pytest.fixture(scope="module")
def seeds() -> list[dict]:
    return [json.loads(line) for line in SEEDS.read_text(encoding="utf-8").splitlines()]


@pytest.fixture(scope="module")
def raw() -> dict[str, dict]:
    """Patient id -> that patient's raw cohort bundle."""
    out = {}
    for f in sorted(COHORT_DIR.glob("*.json.gz")):
        b = json.loads(gzip.decompress(f.read_bytes()))
        pats = [e["resource"] for e in b["entry"] if e["resource"]["resourceType"] == "Patient"]
        if len(pats) == 1:
            out[pats[0]["id"]] = b
    return out


def _docs(committed: dict[str, dict]) -> dict[str, dict]:
    return {
        f"DocumentReference/{e['resource']['id']}": e["resource"]
        for b in committed.values()
        for e in b["entry"]
    }


def _text(doc: dict) -> str:
    return base64.b64decode(doc["content"][0]["attachment"]["data"]).decode("utf-8")


# ---- determinism ---------------------------------------------------------------------------------
def test_regeneration_is_byte_identical(fresh) -> None:
    """`medigraph notes inject --cohort data/cohort` gives exactly the committed files."""
    assert sorted(fresh.bundles) == sorted(p.name for p in NOTES_DIR.glob("*.json")), "stale notes folder"
    for name, text in fresh.bundles.items():
        assert (NOTES_DIR / name).read_text(encoding="utf-8") == text, f"stale: {name}"
    assert SEEDS.read_text(encoding="utf-8") == synth.dumps_seeds(fresh.seeds), "stale notes_seeds.jsonl"


def test_seed_matches_cohort_toml_and_manifest() -> None:
    with open(COHORT_TOML, "rb") as f:
        assert tomllib.load(f)["seeds"]["notes"] == synth.SEED == 1601
    assert json.loads((ROOT / "data" / "MANIFEST.cohort.json").read_text())["seeds"]["notes"] == synth.SEED


def test_ids_are_uuid5(committed, seeds) -> None:
    for name, b in committed.items():
        pid = name.removesuffix(".json")
        assert b["id"] == str(uuid.uuid5(synth.NAMESPACE, f"{pid}/bundle"))
        assert [e["resource"]["id"] for e in b["entry"]] == [synth.note_id(pid, i) for i in (1, 2, 3)]
        for e in b["entry"]:
            assert e["fullUrl"] == f"urn:uuid:{e['resource']['id']}"
    for s in seeds:
        pid, _, i, _, j = s["seed_id"].split("/")
        assert s["note"] == f"DocumentReference/{synth.note_id(pid, int(i))}" and int(j) >= 1


# ---- the notes -----------------------------------------------------------------------------------
def test_every_note_is_tagged_and_shaped_as_specified(committed, raw) -> None:
    for name, b in committed.items():
        pid = name.removesuffix(".json")
        assert b["resourceType"] == "Bundle" and b["type"] == "collection"
        assert len(b["entry"]) == 3
        encounters = {e["resource"]["id"]: e["resource"] for e in raw[pid]["entry"]
                      if e["resource"]["resourceType"] == "Encounter"}  # fmt: skip
        for e in b["entry"]:
            doc = e["resource"]
            assert doc["resourceType"] == "DocumentReference"
            assert doc["meta"]["tag"] == [synth.INJECTED_TAG]
            assert doc["description"] == "SYNTHETIC injected note-only fact (medigraph)"
            assert doc["type"] == {"coding": [synth.NOTE_TYPE]}
            assert doc["subject"] == {"reference": f"Patient/{pid}"}
            (enc_ref,) = doc["context"]["encounter"]
            enc = encounters[enc_ref["reference"].removeprefix("Encounter/")]
            assert doc["date"] == enc["period"]["start"]  # the encounter start, as written
            (content,) = doc["content"]
            assert content["attachment"]["contentType"] == "text/plain"
            assert _text(doc).startswith(synth.HEADER)


def test_note_type_code_is_unused_in_the_cohort() -> None:
    blob = b"".join(gzip.decompress(f.read_bytes()) for f in sorted(COHORT_DIR.glob("*.json.gz")))
    assert f'"code":"{synth.NOTE_TYPE["code"]}"'.encode() not in blob
    assert synth.NOTE_TYPE["code"].encode() not in blob


def test_no_codes_in_the_text(committed) -> None:
    vocab_codes = {c.code for c in synth.load_vocab()} | {synth.NOTE_TYPE["code"]}
    for doc in _docs(committed).values():
        text = _text(doc)
        assert text.isascii()
        assert not re.search(r"\d{4,}|\d+-\d", text), text  # SNOMED / RxNorm / LOINC-shaped digits
        assert not vocab_codes & set(re.findall(r"[A-Za-z0-9-]+", text)), text
        assert "|" not in text and "http" not in text


def test_three_notes_per_patient_at_the_planned_encounters(committed, raw) -> None:
    """2 notes at encounters with a reason (T05); 1 at an encounter after a condition's first onset (T10);
    three different encounters. This is a coarse check (any condition's onset); the T10 note itself,
    against its own anchor condition, is checked by tests/test_m5_review.py::test_t10_note_contract."""
    assert len(committed) == 25
    for name, b in committed.items():
        pid = name.removesuffix(".json")
        res = [e["resource"] for e in raw[pid]["entry"]]
        enc = {r["id"]: r for r in res if r["resourceType"] == "Encounter"}
        onsets = [parse_time(r.get("onsetDateTime") or r.get("recordedDate")) for r in res
                  if r["resourceType"] == "Condition"]  # fmt: skip
        used = [
            e["resource"]["context"]["encounter"][0]["reference"].removeprefix("Encounter/")
            for e in b["entry"]
        ]
        assert len(set(used)) == 3
        with_reason = [u for u in used if enc[u].get("reasonCode") or enc[u].get("reasonReference")]
        after_onset = [u for u in used if parse_time(enc[u]["period"]["start"]) > min(onsets)]
        assert len(with_reason) >= 2 and after_onset, pid
        dates = [parse_time(e["resource"]["date"]) for e in b["entry"]]
        assert dates == sorted(dates)


# ---- the seeds -----------------------------------------------------------------------------------
def test_seed_fields(seeds) -> None:
    assert seeds and all(tuple(sorted(s)) == tuple(sorted(synth.SEED_FIELDS)) for s in seeds)
    assert len({s["seed_id"] for s in seeds}) == len(seeds)


def test_every_seed_span_slices_to_its_surface(committed, seeds) -> None:
    docs = _docs(committed)
    for s in seeds:
        doc = docs[s["note"]]
        start, end = s["span"]
        assert _text(doc)[start:end] == s["surface"], s["seed_id"]
        assert s["date"] == doc["date"]
        assert s["encounter"] == doc["context"]["encounter"][0]["reference"]
        assert s["patient"] == doc["subject"]["reference"]


def _codes(x, out: set[str]) -> set[str]:
    """Every system|code anywhere in a FHIR structure (this test's own walk, not the injector's)."""
    if isinstance(x, dict):
        if "system" in x and "code" in x:
            out.add(f"{x['system']}|{x['code']}")
        for v in x.values():
            _codes(v, out)
    elif isinstance(x, list):
        for v in x:
            _codes(v, out)
    return out


def test_each_seed_code_is_absent_from_that_patients_structured_record(raw, seeds) -> None:
    """D18: a fact goes only to a patient whose structured record lacks its code (checked on raw FHIR)."""
    codes = {pid: _codes(b, set()) for pid, b in raw.items()}
    for s in seeds:
        assert s["concept"] not in codes[s["patient"].removeprefix("Patient/")], s["seed_id"]


def test_facts_per_note_negation_share_and_frames(seeds) -> None:
    per_note = Counter(s["note"] for s in seeds)
    assert set(per_note.values()) <= {2, 3} and len(per_note) == 75
    negated = sum(s["assertion"] == "negated" for s in seeds) / len(seeds)
    assert 0.2 <= negated <= 0.4  # about 30%
    frames = {f.template: f.assertion for f in synth.FRAMES}
    for s in seeds:
        if s["frame"] == synth.PAIR_FRAME.template:
            continue
        assert frames[s["frame"]] == s["assertion"], s
    pairs = Counter(s["note"] for s in seeds if s["frame"] == synth.PAIR_FRAME.template)
    assert set(pairs.values()) <= {2}  # one present and one negated fact per pair sentence
    for note in pairs:
        in_pair = [s for s in seeds if s["note"] == note and s["frame"] == synth.PAIR_FRAME.template]
        assert sorted(s["assertion"] for s in in_pair) == ["negated", "present"]
    # each note: at least one present fact (reason notes) or at least one negated fact (after-condition note)
    by_patient: dict[str, list[set[str]]] = {}
    for note in per_note:
        group = [s for s in seeds if s["note"] == note]
        by_patient.setdefault(group[0]["patient"], []).append({s["assertion"] for s in group})
    for patient, notes in by_patient.items():
        assert sum("present" in a for a in notes) >= 2 and any("negated" in a for a in notes), patient


def test_no_concept_twice_for_one_patient(seeds) -> None:
    pairs = Counter((s["patient"], s["concept"]) for s in seeds)
    assert max(pairs.values()) == 1


# ---- the vocabulary (D17, D18) -------------------------------------------------------------------
def test_vocabulary_shape() -> None:
    vocab = synth.load_vocab()
    assert len(vocab) >= 20
    groups = Counter(c.group for c in vocab)
    assert set(groups) <= set(synth.GROUPS)
    forms = [f for c in vocab for f in c.forms]
    share = sum(f.bucket == "held_out" for f in forms) / len(forms)
    assert 0.25 <= share <= 0.35, share  # about 30% held out
    for c in vocab:
        assert 3 <= len(c.forms) <= 5
        assert [f.bucket for f in c.forms].count("display") == 1
        assert c.source.startswith("modules/") and c.source.endswith(".json")
        display_form = next(f.surface for f in c.forms if f.bucket == "display")
        if c.system == "http://snomed.info/sct":
            tagless = re.sub(r"\s*\([^()]*\)$", "", c.display)
            assert display_form == tagless[:1].lower() + tagless[1:]
        else:
            assert display_form == c.display


def test_vocabulary_codes_come_from_synthea_module_json() -> None:
    """D18, checked against the jar (local only: the jar is not in the repo or in CI)."""
    import zipfile

    if not JAR.is_file():
        pytest.skip("the Synthea jar is not downloaded (scripts/fetch_tools.sh); CI has no jar")
    systems = {"http://snomed.info/sct": "SNOMED-CT", "http://www.nlm.nih.gov/research/umls/rxnorm": "RxNorm",
               "http://loinc.org": "LOINC"}  # fmt: skip
    with zipfile.ZipFile(JAR) as z:
        names = set(z.namelist())
        checks = [(c.source, c.system, c.code, c.display) for c in synth.load_vocab()]
        checks.append((synth.NOTE_TYPE_SOURCE, *synth.NOTE_TYPE.values()))
        for source, system, code, display in checks:
            assert source in names, source
            module = json.loads(z.read(source))
            assert _has_coding(module, systems[system], code, display), (source, code, display)


def _has_coding(x, system: str, code: str, display: str) -> bool:
    if isinstance(x, dict):
        if x.get("system") == system and str(x.get("code")) == code and x.get("display") == display:
            return True
        return any(_has_coding(v, system, code, display) for v in x.values())
    if isinstance(x, list):
        return any(_has_coding(v, system, code, display) for v in x)
    return False


def test_family_history_group_is_empty_and_documented() -> None:
    """Neither the cohort nor Synthea's module JSON has a family-history code; D18 forbids typing one."""
    assert not [c for c in synth.load_vocab() if c.group == "family_history"]
    header = synth.VOCAB_PATH.read_text(encoding="utf-8")
    assert "family_history has no rows" in header


def test_injected_tag_is_the_same_everywhere() -> None:
    from medigraph.baselines import render
    from medigraph.gold import notes as gold_notes
    from medigraph.notes import graph_notes

    tag = (synth.INJECTED_TAG["system"], synth.INJECTED_TAG["code"])
    assert render.INJECTED_TAG == tag == gold_notes.INJECTED_TAG
    assert "|".join(tag) == graph_notes.INJECTED_TAG


def test_notes_folder_readme_says_synthetic() -> None:
    text = (NOTES_DIR / "README.md").read_text(encoding="utf-8").lower()
    assert "synthetic" in text and "not real" in text


def test_inject_refuses_a_patient_without_two_encounters_with_a_reason() -> None:
    bundle = {"resourceType": "Bundle", "entry": [{"resource": {"resourceType": "Patient", "id": "p"}}]}
    with pytest.raises(synth.InjectError, match="encounters with a reason"):
        synth.inject([bundle], synth.load_vocab())


def test_check_text_refuses_codes_and_non_ascii() -> None:
    with pytest.raises(synth.InjectError):
        synth.check_text("Reports 84229001.")
    with pytest.raises(synth.InjectError):
        synth.check_text("LOINC 70006-2")
    with pytest.raises(synth.InjectError):
        synth.check_text("café")
    synth.check_text("Takes Ibuprofen 200 MG Oral Tablet at home.\n")


def test_write_reports_stale_files(tmp_path, fresh) -> None:
    (tmp_path / "old.json").write_text("{}")
    written = synth.write(fresh, tmp_path, tmp_path / "seeds.jsonl")
    assert len(written) == 26
    assert synth.stale_files(fresh, tmp_path) == ["old.json"]
    assert Path(tmp_path / "seeds.jsonl").read_text() == SEEDS.read_text()
