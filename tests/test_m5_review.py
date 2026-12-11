"""One test (or a few) per defect confirmed in the review of M5 (injected synthetic note facts, the open
extractor and the note metrics, 2026-12-11). Each docstring quotes the finding's title. All data and
note text here is synthetic: made-up test text, or medigraph's own notes about made-up Synthea patients.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import random
import re
import shlex
import shutil
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import pytest

from medigraph import cli
from medigraph.eval import note_metrics as nm
from medigraph.gold.notes import NoteGold
from medigraph.gold.raw import parse_time
from medigraph.graph import Graph, GraphError, Kind, Provenance
from medigraph.notes.extract import DictNegExExtractor, Lexicon
from medigraph.notes.graph_notes import add_mentions
from medigraph.notes.medcat_adapter import MedCATExtractor
from medigraph.synth import notes as synth
from tests.conftest import COHORT_DIR, FIX, NOTES_DIR, ROOT, SEEDS
from tests.test_notes_extract import FakeCAT, _graph, _note

RESULTS = ROOT / "results" / "structural"
EVAL = ROOT / "data" / "eval"


def flat(path: Path) -> str:
    """A doc's text with line breaks folded, so phrases wrapped across lines still match."""
    return " ".join(path.read_text(encoding="utf-8").split())


# ---- Finding: "After-condition (T10) note placement and its forced negated fact are never actually
# tested" -----------------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def fresh() -> synth.Injection:
    return synth.inject_cohort([COHORT_DIR])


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


def _first_onsets(bundle: dict) -> dict[str, datetime]:
    """This test's own reading of S19: primary code -> earliest onset (onsetDateTime, else
    onsetPeriod.start, else recordedDate) over the patient's Conditions that are not entered in error."""
    out: dict[str, datetime] = {}
    for e in bundle["entry"]:
        r = e["resource"]
        if r["resourceType"] != "Condition" or r.get("status") == "entered-in-error":
            continue
        vs = [c.get("code") for c in (r.get("verificationStatus") or {}).get("coding", [])]
        if "entered-in-error" in vs:
            continue
        coding = r["code"]["coding"][0]
        when = r.get("onsetDateTime") or (r.get("onsetPeriod") or {}).get("start") or r.get("recordedDate")
        t = parse_time(when)
        key = f"{coding['system']}|{coding['code']}"
        out[key] = min(t, out.get(key, t))
    return out


def test_t10_note_contract(fresh, raw) -> None:
    """Review finding "After-condition (T10) note placement and its forced negated fact are never actually
    tested".

    The old test compared note encounters with the earliest onset of *any* condition, which every note on
    the cohort passes, and only asked that *some* note of a patient hold a negated fact. The injector now
    returns its plan (each note's purpose, and for the after-condition note the anchor condition and its
    first onset). This test checks the plan against the raw FHIR: the after-condition note's encounter
    starts strictly after that condition's first onset (read here independently), and that very note holds
    a negated seed; each reason note sits at an encounter with a reason and holds a present seed.
    """
    for name, text in fresh.bundles.items():  # the plan describes the committed notes
        assert (NOTES_DIR / name).read_text(encoding="utf-8") == text, f"stale: {name}"
    seeds_by_note: dict[str, list[dict]] = {}
    for s in fresh.seeds:
        seeds_by_note.setdefault(s["note"], []).append(s)
    by_patient: dict[str, list[dict]] = {}
    for p in fresh.plans:
        by_patient.setdefault(p["patient"], []).append(p)
    assert len(by_patient) == len(raw) == 25 and len(fresh.plans) == 75
    for patient, plans in by_patient.items():
        pid = patient.removeprefix("Patient/")
        committed = json.loads((NOTES_DIR / f"{pid}.json").read_text(encoding="utf-8"))
        docs = [e["resource"] for e in committed["entry"]]
        assert [p["note"] for p in plans] == [f"DocumentReference/{d['id']}" for d in docs]
        assert [p["encounter"] for p in plans] == [d["context"]["encounter"][0]["reference"] for d in docs]
        assert Counter(p["purpose"] for p in plans) == {"reason": 2, "after_condition": 1}, patient
        encounters = {
            f"Encounter/{e['resource']['id']}": e["resource"]
            for e in raw[pid]["entry"]
            if e["resource"]["resourceType"] == "Encounter"
        }
        onsets = _first_onsets(raw[pid])
        for p in plans:
            enc = encounters[p["encounter"]]
            assertions = {s["assertion"] for s in seeds_by_note[p["note"]]}
            if p["purpose"] == "reason":
                assert enc.get("reasonCode") or enc.get("reasonReference"), p
                assert p["anchor_condition"] is None and "present" in assertions, p
                continue
            onset = onsets[p["anchor_condition"]]
            assert p["anchor_onset"] == onset.isoformat(), p
            assert parse_time(enc["period"]["start"]) > onset, p  # strictly after the anchor's first onset
            assert "negated" in assertions, p  # the forced negated fact sits in this very note


def _enc(day: int, eid: str, reason: str | None = None) -> synth.Encounter:
    start = datetime(2020, 1, day, 9, tzinfo=UTC)
    return synth.Encounter(start, start.isoformat(), eid, reason)


def test_after_condition_note_strictly_after_onset() -> None:
    """Review finding "After-condition (T10) note placement and its forced negated fact are never actually
    tested": the placement rule itself, on a crafted record where ``>=`` or a random encounter would show.

    The two reason notes must take A and B (the only encounters with a reason). Condition X's first onset
    equals C's start, so only D is strictly after it; condition Y's first onset equals D's start, so no
    encounter is strictly after Y and Y can never be the anchor. Over 200 RNG seeds the after-condition
    note is always D, anchored on X.
    """
    sct = "http://snomed.info/sct"
    a, b, c, d = _enc(1, "a", f"{sct}|1"), _enc(2, "b", f"{sct}|2"), _enc(3, "c"), _enc(4, "d")
    rec = synth.PatientRecord(
        "p", encounters=[a, b, c, d], first_onsets={f"{sct}|10": c.start, f"{sct}|20": d.start}
    )
    for i in range(200):
        plans = synth._pick_encounters(rec, random.Random(i))
        assert [(p.encounter.id, p.purpose) for p in plans] == [
            ("a", "reason"), ("b", "reason"), ("d", "after_condition")
        ]  # fmt: skip
        assert (plans[2].anchor, plans[2].anchor_onset) == (f"{sct}|10", c.start)


def test_after_condition_note_has_forced_negation() -> None:
    """Review finding "After-condition (T10) note placement and its forced negated fact are never actually
    tested": the forced position (N4), for every note size and many RNG states."""
    for k in synth.FACTS_PER_NOTE:
        for i in range(300):
            assert "negated" in synth._assertions(k, "after_condition", random.Random(i)), (k, i)
            assert "present" in synth._assertions(k, "reason", random.Random(i)), (k, i)


# ---- Findings: "Regeneration command in results/structural/README.md now drops the notes section and
# makes the freshness test fail" and "Documented command to regenerate results/structural/metrics.json
# now writes a stale file"; and "No test covers the CLI paths that regenerate the committed note
# artefacts (`notes inject`, `eval structural --notes/--notes-graph`)" -------------------------------------
def _readme_commands(path: Path) -> list[list[str]]:
    """The medigraph commands of the first ```bash block, as argv lists (``uv run medigraph`` dropped)."""
    (block,) = re.findall(r"```bash\n(.*?)```", path.read_text(encoding="utf-8"), re.S)[:1]
    out = []
    for line in block.replace("\\\n", " ").splitlines():
        argv = shlex.split(line, comments=True)
        if argv[:3] == ["uv", "run", "medigraph"]:
            out.append(argv[3:])
    return out


def test_structural_readme_commands_reproduce_metrics(tmp_path, monkeypatch, capsys) -> None:
    """Review findings "Regeneration command in results/structural/README.md now drops the notes section
    and makes the freshness test fail" and "Documented command to regenerate
    results/structural/metrics.json now writes a stale file"; also "No test covers the CLI paths that
    regenerate the committed note artefacts (`notes inject`, `eval structural --notes/--notes-graph`)".

    Runs the README's `build` and `eval structural` commands as written, through the CLI, from the repo
    root. Graph JSON goes through the same text as `write_json`/`read_json` (`Graph.to_json` /
    `Graph.from_json`) but stays in memory (tests write no graph JSON, D30), so the `--graph` and
    `--notes-graph` paths and their JSON round trip of Mention props and `meta.notes` are exercised. Only
    `-o` is added, so the committed file is not touched. The output must equal the committed file.
    """
    commands = _readme_commands(RESULTS / "README.md")
    builds = [c for c in commands if c[0] == "build"]
    (structural,) = [c for c in commands if c[:2] == ["eval", "structural"]]
    assert len(builds) == 2 and "--notes" in structural and "--notes-graph" in structural
    assert "-o" not in structural and "--output" not in structural
    store: dict[str, str] = {}
    monkeypatch.setattr(Graph, "write_json", lambda self, path: store.__setitem__(str(path), self.to_json()))
    monkeypatch.setattr(Graph, "read_json", classmethod(lambda cls, path: cls.from_json(store[str(path)])))
    monkeypatch.chdir(ROOT)
    for argv in builds:
        assert cli.main(argv) == 0, argv
    out = tmp_path / "metrics.json"
    assert cli.main([*structural, "-o", str(out)]) == 0
    capsys.readouterr()
    assert out.read_text(encoding="utf-8") == (RESULTS / "metrics.json").read_text(encoding="utf-8")


def test_docs_eval_structural_commands_include_notes() -> None:
    """Review findings "Regeneration command in results/structural/README.md now drops the notes section
    and makes the freshness test fail" and "Documented command to regenerate
    results/structural/metrics.json now writes a stale file": every documented `eval structural` run on
    the cohort passes `--notes data/cohort/notes`, since without it the `notes` section is left out."""
    pattern = re.compile(r"medigraph eval structural (--cohort data/cohort.*?)(?=`|#|uv run|$)")
    for name in ("README.md", "results/structural/README.md", "docs/eval-spec.md", "docs/IMPLEMENTATION.md"):
        text = flat(ROOT / name).replace("\\ ", "")
        found = pattern.findall(text)
        assert found, name
        for cmd in found:
            assert "--notes data/cohort/notes" in cmd, (name, cmd)


def test_cli_notes_inject_default_run_reproduces_committed_files(tmp_path, monkeypatch, capsys) -> None:
    """Review finding "No test covers the CLI paths that regenerate the committed note artefacts (`notes
    inject`, `eval structural --notes/--notes-graph`)".

    `medigraph notes inject --cohort data/cohort`, run through the CLI in a scratch copy of the repo layout
    (so the real files are never written), uses the default notes folder and the default seeds path and
    gives exactly the committed notes and seeds.
    """
    cohort = tmp_path / "data" / "cohort"
    cohort.mkdir(parents=True)
    for f in sorted(COHORT_DIR.glob("*.json.gz")):
        shutil.copyfile(f, cohort / f.name)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["notes", "inject", "--cohort", "data/cohort"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["stale_files"] == [] and printed["files"] == 26
    written = sorted(p.name for p in (cohort / "notes").iterdir())
    assert written == sorted(p.name for p in NOTES_DIR.glob("*.json"))
    for name in written:
        assert (cohort / "notes" / name).read_text() == (NOTES_DIR / name).read_text(), name
    assert (tmp_path / cli.DEFAULT_SEEDS).read_text() == SEEDS.read_text()


def test_eval_structural_seeds_need_notes(tmp_path, capsys) -> None:
    """Review finding "No test covers the CLI paths that regenerate the committed note artefacts (`notes
    inject`, `eval structural --notes/--notes-graph`)": `--seeds` or `--notes-graph` without `--notes` is a
    usage error (exit 2), checked before any graph file is read, and nothing is written."""
    out = tmp_path / "m.json"
    for extra in (["--seeds", str(tmp_path / "s.jsonl")], ["--notes-graph", str(tmp_path / "missing.json")]):
        assert cli.main(["eval", "structural", "--cohort", str(FIX), *extra, "-o", str(out)]) == 2
        assert "--seeds and --notes-graph need --notes" in capsys.readouterr().err
        assert not out.exists()


# ---- Finding: "`medigraph notes inject --cohort <file>` crashes with an uncaught traceback, and the
# default --seeds overwrites committed gold" -----------------------------------------------------------
FIRST_PATIENT = "08b15ddb-727e-175d-f09a-32c746cd3879"


@pytest.fixture
def one_bundle(tmp_path) -> Path:
    """A scratch copy of one synthetic patient bundle of the cohort."""
    d = tmp_path / "one"
    d.mkdir()
    src = COHORT_DIR / f"{FIRST_PATIENT}.json.gz"
    shutil.copyfile(src, d / src.name)
    return d / src.name


def test_notes_inject_file_cohort_needs_out(one_bundle, tmp_path, capsys) -> None:
    """Review finding "`medigraph notes inject --cohort <file>` crashes with an uncaught traceback, and the
    default --seeds overwrites committed gold": a file as `--cohort` used to give `<file>/notes` and a
    NotADirectoryError traceback. Now it asks for `--out` (exit 2, a `medigraph: error:` line), and with
    `--out` and `--seeds` it works."""
    seeds = tmp_path / "s.jsonl"
    assert cli.main(["notes", "inject", "--cohort", str(one_bundle), "--seeds", str(seeds)]) == 2
    err = capsys.readouterr().err
    assert err.startswith("medigraph: error:") and "--out" in err and "Traceback" not in err
    assert not seeds.exists()
    out = tmp_path / "notes"
    argv = ["notes", "inject", "--cohort", str(one_bundle), "--out", str(out), "--seeds", str(seeds)]
    assert cli.main(argv) == 0
    capsys.readouterr()
    assert [p.name for p in out.iterdir()] == [f"{FIRST_PATIENT}.json"]
    rows = [json.loads(line) for line in seeds.read_text().splitlines()]
    assert rows and {r["patient"] for r in rows} == {f"Patient/{FIRST_PATIENT}"}


def test_notes_inject_never_overwrites_gold_seeds_by_default(one_bundle, tmp_path, monkeypatch, capsys):
    """Review finding "`medigraph notes inject --cohort <file>` crashes with an uncaught traceback, and the
    default --seeds overwrites committed gold": the default seeds path (the committed gold file, relative
    to the working folder) is written only by the documented run `--cohort data/cohort` without `--out`.
    A scratch `--out`, another cohort folder, or part of the cohort needs an explicit `--seeds`; the run is
    refused before anything is written."""
    sha = hashlib.sha256(SEEDS.read_bytes()).hexdigest()
    monkeypatch.chdir(tmp_path)
    gold = tmp_path / cli.DEFAULT_SEEDS
    gold.parent.mkdir(parents=True)
    gold.write_text("sentinel\n")
    other = tmp_path / "other"
    other.mkdir()
    shutil.copyfile(one_bundle, other / one_bundle.name)
    default_cohort = tmp_path / "data" / "cohort"
    default_cohort.mkdir()
    shutil.copyfile(one_bundle, default_cohort / one_bundle.name)
    cases = [
        ["--cohort", "other"],  # another cohort folder: its notes would not match the committed gold
        ["--cohort", "other", "--out", "scratch"],  # a trial run into a scratch folder
        ["--cohort", "data/cohort", "--out", "scratch"],  # the default cohort, but a scratch --out
        ["--cohort", "data/cohort", str(other / one_bundle.name), "--out", "scratch"],  # several inputs
    ]
    for args in cases:
        assert cli.main(["notes", "inject", *args]) == 2, args
        err = capsys.readouterr().err
        assert err.startswith("medigraph: error:") and "--seeds" in err, (args, err)
        assert gold.read_text() == "sentinel\n", args
        assert not (tmp_path / "scratch").exists() and not (other / "notes").exists(), args
    assert hashlib.sha256(SEEDS.read_bytes()).hexdigest() == sha  # the real gold file is untouched


def test_main_reports_os_errors(one_bundle, tmp_path, capsys) -> None:
    """Review finding "`medigraph notes inject --cohort <file>` crashes with an uncaught traceback, and the
    default --seeds overwrites committed gold": main() catches every OSError (NotADirectoryError,
    FileExistsError, ...), not only FileNotFoundError, and prints `medigraph: error:` with exit code 2."""
    blocker = tmp_path / "a_file"
    blocker.write_text("not a folder\n")
    argv = ["notes", "inject", "--cohort", str(one_bundle.parent), "--out", str(blocker),
            "--seeds", str(tmp_path / "s.jsonl")]  # fmt: skip
    assert cli.main(argv) == 2
    err = capsys.readouterr().err
    assert err.startswith("medigraph: error:") and "Traceback" not in err
    assert cli.main(["notes", "inject", "--cohort", str(tmp_path / "nope"), "--seeds", "x"]) == 2
    assert "no such file or folder" in capsys.readouterr().err


# ---- Finding: "Two hits on the same span with different codes merge into one Mention with conflicting
# negation; counts disagree with the graph" ----------------------------------------------------------
def _entity(cui: str, presence: str) -> dict:
    return {"start": 7, "end": 12, "cui": cui, "meta_anns": {"Presence": {"value": presence}}}


def test_same_span_hits_share_one_mention() -> None:
    """Review finding "Two hits on the same span with different codes merge into one Mention with
    conflicting negation; counts disagree with the graph": hits on one span give one Mention, a repeated
    concept is kept once, each other concept gets its own REFERS_TO edge with the Mention's negation, and
    the counts equal the graph."""
    text = "Denies cough.\n"
    cat = FakeCAT({0: _entity("111", "False"), 1: _entity("222", "False"), 2: _entity("111", "False")})
    g = _graph(_note("inj-1", text, tagged=True))
    counts = add_mentions(g, MedCATExtractor(cat))
    mentions = list(g.nodes_by_label("Mention"))
    assert counts["mentions"] == len(mentions) == 1 and counts["mentions_negated"] == 1
    (m,) = mentions
    assert m.id == "Mention/DocumentReference/inj-1#7-12" and m.props["negated"] is True
    refers = sorted((e.dst, e.props["negated"]) for e in g.out_edges(m.id, "REFERS_TO"))
    assert refers == [("Concept/SNOMED|111", True), ("Concept/SNOMED|222", True)]
    views = nm.mentions(g)["DocumentReference/inj-1"]
    assert sorted((v.concept.rsplit("|", 1)[1], v.negated) for v in views) == [("111", True), ("222", True)]


def test_same_span_conflicting_negation_is_refused(capsys) -> None:
    """Review finding "Two hits on the same span with different codes merge into one Mention with
    conflicting negation; counts disagree with the graph": hits on one span that disagree on negation
    used to keep the first hit's flag on the node while each edge kept its own; now they are refused."""
    cat = FakeCAT({0: _entity("111", "True"), 1: _entity("222", "False")})
    g = _graph(_note("inj-1", "Denies cough.\n", tagged=True))
    with pytest.raises(GraphError, match="disagree on negation"):
        add_mentions(g, MedCATExtractor(cat))


def _note_graph(text: str, mentions: list[tuple[str, int, int, str, bool, bool]]) -> Graph:
    """A Note with hand-made Mentions: (mention id suffix, start, end, code, node negated, edge negated)."""
    g = Graph()
    note = "DocumentReference/n1"
    g.add_node(note, "Note", text=text)
    for suffix, start, end, code, node_neg, edge_neg in mentions:
        mid, cid = f"Mention/{note}#{suffix}", f"Concept/SNOMED|{code}"
        g.add_node(mid, "Mention", text=text[start:end], start=start, end=end, negated=node_neg)
        g.add_node(cid, "Concept", system="SNOMED", system_uri="http://snomed.info/sct", code=code)
        prov = Provenance(Kind.EXTRACTED, f"{note}#{start}-{end}", "x", "test")
        g.add_edge(mid, "MENTIONED_IN", note, prov)
        g.add_edge(mid, "REFERS_TO", cid, prov, negated=edge_neg)
    return g


def test_note_metrics_read_negation_from_refers_to() -> None:
    """Review finding "Two hits on the same span with different codes merge into one Mention with
    conflicting negation; counts disagree with the graph": note_metrics reads each concept's negation from
    its REFERS_TO edge, not from the Mention node."""
    g = _note_graph("Denies cough.\n", [("7-12", 7, 12, "111", False, True)])
    (view,) = nm.mentions(g)["DocumentReference/n1"]
    assert view.negated is True


# ---- Finding: "data/eval/README.md implies SUITE_v1.lock covers notes_seeds.jsonl, which it does not" --
def test_eval_readme_lock_covers_rows_above_it() -> None:
    """Review finding "data/eval/README.md implies SUITE_v1.lock covers notes_seeds.jsonl, which it does
    not": every file in a table row above the `SUITE_v1.lock` row (which says it holds the "sha256 of each
    file above") is in the lock; the seeds are described apart, as not locked and written by
    `medigraph notes inject`."""
    readme = (EVAL / "README.md").read_text(encoding="utf-8")
    lock = json.loads((EVAL / "SUITE_v1.lock").read_text(encoding="utf-8"))
    rows = [ln for ln in readme.splitlines() if ln.startswith("| `")]
    (lock_row,) = [i for i, ln in enumerate(rows) if ln.startswith("| `SUITE_v1.lock`")]
    assert "each file above" in rows[lock_row]
    above = [name for ln in rows[:lock_row] for name in re.findall(r"`([^`]+)`", ln.split("|")[1])]
    assert above and all(name in lock["files"] for name in above), (above, sorted(lock["files"]))
    assert "gold/notes_seeds.jsonl" not in lock["files"]
    text = flat(EVAL / "README.md")
    assert "not covered by `SUITE_v1.lock`" in text
    assert "`medigraph notes inject --cohort data/cohort`" in text


# ---- Finding: "Negation accuracy of 1.0 is fixed by a unit test, but unlike precision it carries no 'by
# construction' label" ----------------------------------------------------------------------------------
def test_frames_read_with_their_assertion_for_every_detectable_form() -> None:
    """Review finding "Negation accuracy of 1.0 is fixed by a unit test, but unlike precision it carries no
    'by construction' label": what makes the label true. Every frame, filled with every display and
    synonym form (the forms the lexicon holds) of its groups, gives a hit of that concept with the frame's
    assertion; so does the pair frame, for every pair of detectable symptom forms of two concepts."""
    ex = DictNegExExtractor(Lexicon.load())
    vocab = synth.load_vocab()

    def detectable(c: synth.Concept) -> list[str]:
        return [f.surface for f in c.forms if f.bucket != "held_out"]

    for c in vocab:
        for surface in detectable(c):
            for frame in synth.FRAMES:
                if c.group in frame.groups:
                    text, _ = synth._fill(frame.template, {"X": surface})
                    flags = {h.negated for h in ex.extract(text) if h.code == c.code}
                    assert flags == {frame.assertion == "negated"}, text
    symptoms = [c for c in vocab if c.group in synth.PAIR_FRAME.groups]
    for cx in symptoms:
        for cy in symptoms:
            if cx is cy:
                continue
            for x in detectable(cx):
                for y in detectable(cy):
                    text, _ = synth._fill(synth.PAIR_FRAME.template, {"X": x, "Y": y})
                    hits = ex.extract(text)
                    assert {h.negated for h in hits if h.code == cx.code} == {False}, text
                    assert {h.negated for h in hits if h.code == cy.code} == {True}, text


def test_negation_accuracy_label_says_by_construction() -> None:
    """Review finding "Negation accuracy of 1.0 is fixed by a unit test, but unlike precision it carries no
    'by construction' label": the label in the code and in the results file, the README sentence and the
    docs table all say it."""
    assert "1 by construction" in nm.NEGATION_ACCURACY_LABEL
    n = json.loads((RESULTS / "metrics.json").read_text(encoding="utf-8"))["notes"]
    acc = n["negation"]["accuracy"]
    assert acc["label"] == nm.NEGATION_ACCURACY_LABEL
    readme = flat(ROOT / "README.md")
    sentence = f"{acc['matched']} of {acc['total']} found negated facts (1 by construction"
    assert sentence in readme
    assert "Negation accuracy is 1 by construction" in readme
    doc = (ROOT / "docs" / "notes.md").read_text(encoding="utf-8")
    (row,) = [ln for ln in doc.splitlines() if ln.startswith("| negation")]
    assert "1 by construction" in row


# ---- Finding: "Note-only detection and headline precision can be gamed by emitting both polarities for
# one span" ---------------------------------------------------------------------------------------------
def test_contradictory_mentions_do_not_count_as_found() -> None:
    """Review finding "Note-only detection and headline precision can be gamed by emitting both polarities
    for one span".

    A present seed matched by a non-negated and a negated mention (overlapping spans) used to count as
    found. Now a present seed is found only when none of its matching mentions is negated (mirroring
    negation accuracy); the contradictory one is a miss, counted apart. A clean present seed still counts.
    """
    text = "Reports cough.\nDenies fever.\nReports nausea.\n"
    note = "DocumentReference/n1"
    cough, fever, nausea = (text.index(w) for w in ("cough", "fever", "nausea"))
    g = _note_graph(
        text,
        [
            ("a", cough, cough + 5, "1", False, False),  # present seed, both polarities
            ("b", cough + 1, cough + 5, "1", True, True),
            ("c", fever, fever + 5, "2", True, True),  # negated seed, both polarities
            ("d", fever, fever + 4, "2", False, False),
            ("e", nausea, nausea + 6, "3", False, False),  # a clean present seed
        ],
    )

    def seed(i: int, start: int, end: int, code: str, assertion: str) -> dict:
        return {"seed_id": f"p/note/1/fact/{i}", "patient": "Patient/p", "note": note,
                "encounter": "Encounter/e", "date": "2020-01-01", "concept": f"http://snomed.info/sct|{code}",
                "surface": text[start:end], "bucket": "display", "assertion": assertion, "span": [start, end],
                "frame": "x"}  # fmt: skip

    gold = NoteGold(
        [seed(1, cough, cough + 5, "1", "present"), seed(2, fever, fever + 5, "2", "negated"),
         seed(3, nausea, nausea + 6, "3", "present")],
        {note: text},
    )  # fmt: skip
    m = nm.note_metrics(gold, g)
    det = m["note_only_detection"]
    assert (det["overall"]["matched"], det["overall"]["total"]) == (1, 2)
    assert det["present_seeds_with_contradictory_mentions"] == 1
    assert det["present_seeds_found_only_as_negated"] == 0
    assert m["negation"]["detection"]["overall"]["matched"] == 1  # a mention was found
    assert (m["negation"]["accuracy"]["matched"], m["negation"]["accuracy"]["total"]) == (0, 1)
    prec = m["mention_precision"]
    assert (prec["matched"], prec["total"]) == (5, 5)  # the polarity-blind figure
    assert prec["with_assertion"]["matched"] == 3  # a, c, e


def test_readme_quotes_precision_with_assertion() -> None:
    """Review finding "Note-only detection and headline precision can be gamed by emitting both polarities
    for one span": the README quotes the precision that also needs the negation flag to match, next to
    the polarity-blind figure."""
    n = json.loads((RESULTS / "metrics.json").read_text(encoding="utf-8"))["notes"]
    prec, wa = n["mention_precision"], n["mention_precision"]["with_assertion"]
    phrase = (
        f"{prec['matched']} of {prec['total']} mentions matched an injected fact (also {wa['matched']} of "
        f"{wa['total']} counting the negation flag)"
    )
    assert phrase in flat(ROOT / "README.md")
    assert n["note_only_detection"]["present_seeds_with_contradictory_mentions"] == 0
