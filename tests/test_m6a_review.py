"""One test per defect confirmed in the review of M6a (question suite v1, the oracles and ``medigraph
eval``, 2026-12-11). Each docstring quotes the finding's title. The trap-fixture cases for the first
finding are in tests/test_gold_fixture.py and tests/test_suite_neo4j_fixture.py. Synthetic data only."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from collections import defaultdict
from pathlib import Path

import pytest

from medigraph import cli
from medigraph.cypher.templates import TEMPLATES as CYPHER
from medigraph.eval import multihop, report, runner, stats
from medigraph.eval.normalize import answer_context, normalize
from medigraph.eval.oracle import PythonOracle
from medigraph.eval.systems import RunContext
from medigraph.fhir import build_graph
from medigraph.gold import suite as gold_suite
from medigraph.gold.facts import gold_facts
from medigraph.gold.raw import RawIndex, read_inputs
from medigraph.gold.templates import TEMPLATES
from medigraph.temporal import add_time_edges
from tests.conftest import ROOT
from tests.fixtures import make_eval_fixture as fx
from tests.test_eval_report import COMMITTED_RUNS
from tests.test_eval_runner import Recorder
from tests.test_gold_fixture import VARIANT_EXPECTED, question

EVAL = ROOT / "data" / "eval"
QUESTIONS_MD = ROOT / "docs" / "questions.md"
README = ROOT / "README.md"
PLAN = ROOT / "docs" / "PLAN.md"


def c(code: tuple[str, str, str]) -> str:
    return f"{code[0]}|{code[1]}"


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


@pytest.fixture(scope="module")
def selection() -> dict:
    return json.loads((EVAL / gold_suite.SELECTION).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def cohort_gold():
    raw, _ = read_inputs([str(ROOT / "data" / "cohort")])
    return gold_facts(raw, index=RawIndex(raw))


def _graph(bundle: dict):
    g, _ = build_graph([bundle])
    add_time_edges(g)
    return g


def _primaries(g, nid: str) -> list[str]:
    return [e.dst for e in g.out_edges(nid, "CODED_AS") if e.props.get("primary")]


# ---- 1 ----------------------------------------------------------------------------------------------
def test_coded_as_marks_the_primary_coding(cohort, cohort_gold) -> None:
    """Review finding "Oracles match a concept against any coding, but gold uses only the primary coding
    (S19/S21/D9); oracle agreement holds only because Synthea writes one coding per concept".

    The graph could not say which coding is primary, so the oracle and the Cypher matched on any coding.
    The converter now marks exactly one ``CODED_AS`` edge per coded node ``primary: true``, and on the
    cohort it is gold's primary coding for every event. The step parser reads the property map.
    """
    g = cohort.graph
    coded = {e.src for e in g.edges if e.type == "CODED_AS"}
    assert coded and all(len(_primaries(g, n)) == 1 for n in coded)
    checked = 0
    for nid, codes in cohort_gold.codes.items():
        if codes:
            (primary,) = _primaries(g, nid)
            props = g.node(primary).props
            assert f"{props['system_uri']}|{props['code']}" == codes[0], nid
            checked += 1
    assert checked > 20_000
    # the trap: a translation is never primary, a medicationReference takes the Medication's primary, and
    # the US Core assess-plan category is never a CarePlan's coding
    t = _graph(fx.bundle())
    concept = lambda x: f"Concept/{x}"  # noqa: E731
    by_system = {fx.SCT: "SNOMED", fx.RX: "RXNORM", fx.ICD10CM: "ICD10CM"}
    as_id = lambda code: concept(f"{by_system[code[0]]}|{code[1]}")  # noqa: E731
    assert _primaries(t, f"Condition/{fx.uid(22)}") == [as_id(fx.BRON)]
    assert _primaries(t, f"MedicationRequest/{fx.uid(72)}") == [as_id(fx.AMOX)]
    assert _primaries(t, f"CarePlan/{fx.uid(51)}") == [as_id(fx.RESP_CARE)]
    shape = multihop.parse(
        "MATCH (p:Patient {id: $patient})-[:HAS_CONDITION]->(c:Condition)-[:CODED_AS {primary: true}]->"
        "(k:Concept {id: $x}) MATCH (c)-[:REASON]->(y)-[:CODED_AS*0..1 {primary: true}]->(r:Concept) "
        "MATCH (c)-[:CODED_AS]->(a:Concept) RETURN DISTINCT a.system_uri + '|' + a.code AS answer"
    )
    assert [h.type for h in shape.hops] == ["CODED_AS", "REASON", "CODED_AS*0..1", "CODED_AS"]
    assert shape.traversals == 2
    for tid, t_ in CYPHER.items():  # only the answer projection may follow a CODED_AS edge without the flag
        answer = multihop.parse(t_.cypher).answer_var
        for m in re.finditer(
            r"-\[:CODED_AS(?P<len>\*0\.\.1)?(?P<flag> \{primary: true\})?\]->\((?P<v>\w+)", t_.cypher
        ):
            assert m["flag"] or m["v"] == answer, (tid, m.group(0))


# ---- 2 ----------------------------------------------------------------------------------------------
def test_secondary_coding_primary_elsewhere_is_not_penalised(cohort_gold) -> None:
    """Review finding "Scoring penalises a secondary coding that is primary on another resource, despite
    the claim that answering with every coding is not penalised".

    On the variant, D2 for "Encounter for symptom" has gold {bronchitis, I10}. The oracle names every
    coding of the two Conditions, including SNOMED hypertension, the secondary coding of Condition 99
    and the primary coding of Conditions 20 and 24. The global map cannot map it (it is primary
    elsewhere), so scoring by code string gave F1 0.8; scoring per answer event counts it as I10.
    """
    variant = fx.variant()
    oracle = PythonOracle(_graph(variant))
    items = oracle.answer(question("D2", (c(fx.SYMPTOM),))).items
    assert c(fx.HTN) in items and c(fx.HTN_ICD) in items
    cmap = gold_suite.coding_map([variant])
    assert c(fx.HTN) not in cmap["map"]
    gold = {"gold": sorted(VARIANT_EXPECTED[("D2", (c(fx.SYMPTOM),))])}
    by_string = stats.set_score(normalize(items, cmap["map"]).items, gold["gold"])
    assert by_string.f1 == pytest.approx(0.8)  # the defect
    evidence = {c(fx.BRON): [f"Condition/{fx.uid(22)}"], c(fx.HTN_ICD): [f"Condition/{fx.uid(99)}"]}
    norm, score = runner.score_answer(items, {**gold, "evidence": evidence}, cmap)
    assert score.f1 == 1.0 and norm.mapped == 2
    # A secondary coding counts as the gold item only when the evidence resource's primary coding is
    # that item (R2's evidence are procedures, whose codings are not the reason codes it answers).
    assert answer_context(["g"], {"g": ["Procedure/x"]}, {"Procedure/x": ["p", "s"]}) == {}
    assert answer_context(["g"], {"g": ["Condition/x"]}, {"Condition/x": ["g", "s"]}) == {"s": "g"}
    # the committed coding map lists every multi-coded evidence resource of the suite
    rows = _jsonl(EVAL / gold_suite.GOLD) + _jsonl(EVAL / gold_suite.DEV_ANSWERS)
    ev = {i for r in rows for ids in r["evidence"].values() for i in ids}
    want = {i: cohort_gold.codes[i] for i in sorted(ev) if len(cohort_gold.codes.get(i, [])) > 1}
    committed = json.loads((EVAL / gold_suite.CODING_MAP).read_text(encoding="utf-8"))
    assert committed["by_resource"] == want and want


# ---- 3 ----------------------------------------------------------------------------------------------
def test_lab_is_any_category_coding_and_t09_reads_value_quantity_only() -> None:
    """Review finding "Oracle and Cypher test lab category and numeric value differently from gold".

    The converter kept only the first category code, and the oracle and the Cypher accepted any numeric
    ``value``. Now every category code is kept (``categories``) with where the value came from
    (``value_type``); the trap puts a local category coding first and has a valueInteger glucose.
    """
    g = _graph(fx.bundle())
    o33 = g.node(f"Observation/{fx.uid(33)}").props
    assert o33["category"] == "chemistry" and o33["categories"] == ["chemistry", "laboratory"]
    assert o33["value_type"] == "Quantity"
    o39 = g.node(f"Observation/{fx.uid(39)}").props
    assert o39["value"] == 130 and o39["value_type"] == "Integer" and "laboratory" in o39["categories"]
    oracle = PythonOracle(g)
    met, htn = c(fx.MET), c(fx.HTN)
    assert set(oracle.answer(question("T09", (met,))).items) == {c(fx.GLU), c(fx.CRE)}  # 39 is skipped
    assert set(oracle.answer(question("T02", (htn,))).items) == {c(fx.GLU)}  # 39 is still a lab test
    for tid in ("T02", "T09", "R3"):
        assert ".category =" not in CYPHER[tid].cypher and "IN o" in CYPHER[tid].cypher.replace(
            "IN ob", "IN o"
        )
    assert CYPHER["T09"].cypher.count("value_type = 'Quantity'") == 2


# ---- 4 ----------------------------------------------------------------------------------------------
def _run(eval_dir, out, system_obj, name="oracle-python", **kw):
    return runner.run(name, out, eval_dir=eval_dir, factory=lambda n, ctx: system_obj, **kw)


@pytest.fixture
def eval_dir(tmp_path) -> Path:
    d = tmp_path / "eval"
    shutil.copytree(EVAL, d)
    return d


class Sha(Recorder):
    def __init__(self, sha: str, **kw) -> None:
        super().__init__(**kw)
        self.sha = sha

    def graph_sha256(self) -> str:
        return self.sha


def test_resume_refuses_a_crashed_run_of_another_system(eval_dir, tmp_path) -> None:
    """Review finding "`eval run --resume` after a crash mixes systems and graphs: config.json is written
    only at the end and done rows are not checked".

    config.json is now written before the first question; a resume must match the recorded system,
    suite, split, suite files, graph and options, and every existing row must name the same system.
    """
    out = tmp_path / "run"
    gold = {k: v["gold"] for k, v in runner.load_answers(EVAL, "v1", "test").items()}
    with pytest.raises(KeyboardInterrupt):
        _run(eval_dir, out, Recorder(gold, crash_at=31))
    assert json.loads((out / "config.json").read_text())["system"] == "oracle-python"  # left by the crash
    before = (out / "predictions.jsonl").read_text()
    with pytest.raises(runner.RunError, match="oracle-python"):
        _run(eval_dir, out, Recorder(), name="oracle-cypher", resume=True)
    assert (out / "predictions.jsonl").read_text() == before  # nothing was added
    # the same system on another graph
    out2 = tmp_path / "run2"
    with pytest.raises(KeyboardInterrupt):
        _run(eval_dir, out2, Sha("graph-a", answers=gold, crash_at=5))
    with pytest.raises(runner.RunError, match="graph_sha256"):
        _run(eval_dir, out2, Sha("graph-b", answers=gold), resume=True)
    m = _run(eval_dir, out2, Sha("graph-a", answers=gold), resume=True)  # the same graph may resume
    assert m["macro_f1_all"]["value"] == 1.0
    # a row from another system, or answers without a config, are refused too
    with (out2 / "predictions.jsonl").open("a") as f:
        f.write(json.dumps({"qid": "v1-001", "system": "nl2cypher", "answer": []}) + "\n")
    with pytest.raises(runner.RunError, match="nl2cypher"):
        _run(eval_dir, out2, Sha("graph-a", answers=gold), resume=True)
    out3 = tmp_path / "run3"
    out3.mkdir()
    shutil.copy(out / "predictions.jsonl", out3 / "predictions.jsonl")
    with pytest.raises(runner.RunError, match=r"config\.json is missing"):
        _run(eval_dir, out3, Recorder(gold), resume=True)


# ---- 5 ----------------------------------------------------------------------------------------------
def _best(row: dict) -> float:
    return max(stats.set_f1(s, row["gold"]) for s in row["shortcuts"].values())


def test_best_shortcut_f1_is_reported_per_template_and_overall(selection) -> None:
    """Review finding ""Discriminative" only means set inequality, so shortcut answers score up to 0.9+ F1
    on headline questions, and this is never reported".

    The best-shortcut F1 per question is now in selection_v1.json (per template and overall), in every
    metrics.json and TABLE1.md as a reference row, in the README block and in docs/questions.md.
    """
    questions = {q["qid"]: q for q in _jsonl(EVAL / gold_suite.QUESTIONS)}
    rows = _jsonl(EVAL / gold_suite.GOLD)
    per: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        per[questions[r["qid"]]["template"]].append(_best(r))
    allf = [f for fs in per.values() for f in fs]
    sel = selection["best_shortcut_f1"]
    assert sel["mean"] == round(sum(allf) / len(allf), 4) and sel["questions"] == len(allf)
    assert sel["at_or_above_flag"] == sum(f >= sel["flag"] for f in allf)
    for t, fs in per.items():
        assert sel["per_template"][t]["mean"] == round(sum(fs) / len(fs), 4), t
        assert sel["per_template"][t]["min"] == round(min(fs), 4), t
    assert sel["per_template"]["R3"]["min"] > 0.88  # the reviewer's example: R3 is close to its shortcut
    for name in COMMITTED_RUNS:
        m = json.loads((ROOT / "results" / name / "metrics.json").read_text(encoding="utf-8"))
        if m["suite"] != "v1":
            continue  # suite v2's reference row: tests/test_suite_v2_docs.py
        assert m["shortcut_reference"]["macro_f1_all"] == round(sum(allf) / len(allf), 6)
        assert "Reference, not a system: best shortcut" in (ROOT / "results" / name / "TABLE1.md").read_text()
    assert "reference, not a system: each question's best shortcut" in report.readme_block(README)
    assert f"{sel['mean']:.3f}" in README.read_text(encoding="utf-8")


# ---- 6 ----------------------------------------------------------------------------------------------
def test_unreadable_items_count_as_false_positives() -> None:
    """Review finding "Unreadable answer items are dropped instead of counted as false positives, which
    inflates precision and F1"."""
    rx = "http://www.nlm.nih.gov/research/umls/rxnorm"
    gold = {"gold": [f"{rx}|1", f"{rx}|2"], "evidence": {}}
    for junk in ("Lisinopril 10 MG", "NDC|123", "http://x|1"):  # display text, unknown short system, URI
        norm, s = runner.score_answer(["RXNORM|1", junk], gold, {})
        assert (s.tp, s.fp, s.fn) == (1, 1, 1) and s.f1 == pytest.approx(0.5), junk
    norm, s = runner.score_answer(["RXNORM|1", "x", "x"], gold, {})  # one distinct unreadable item
    assert s.fp == 1 and norm.dropped == ["x", "x"]
    q = runner.load_questions(EVAL, "v1", "test")[:1]
    answers = runner.load_answers(EVAL, "v1", "test")
    junk_only = runner.score_rows(q, answers, {q[0]["qid"]: {"answer": ["no idea"], "error": None}}, {})
    assert junk_only[0]["status"] == "answered" and junk_only[0]["fp"] == 1 and junk_only[0]["f1"] == 0.0
    assert junk_only[0]["dropped_items"] == 1


# ---- 7 ----------------------------------------------------------------------------------------------
def test_docs_name_the_v1_shortcuts_and_the_temporal_share(selection) -> None:
    """Review finding "README describes shortcut kinds that none of the 58 v1 questions use; the shift
    away from temporal questions is understated"."""
    questions = _jsonl(EVAL / gold_suite.QUESTIONS)
    temporal = [q for q in questions if q["hops"]["temporal_joins"] > 0]
    assert {q["template"] for q in temporal} == {"T09"}
    readme, doc = README.read_text(encoding="utf-8"), QUESTIONS_MD.read_text(encoding="utf-8")
    flat = lambda text: " ".join(text.split())  # noqa: E731
    assert f"only the {len(temporal)} T09 questions need a temporal join" in flat(readme)
    assert f"other {len(questions) - len(temporal)} need none" in flat(readme)
    assert f"only the {len(temporal)} T09 questions have a temporal join" in flat(doc)
    assert "dropping a time filter, using an event's own time" not in flat(readme)
    assert "does not make the suite easier" not in flat(doc)
    # the shortcut table in questions.md lists exactly the shortcuts of the v1 templates
    rows = _jsonl(EVAL / gold_suite.GOLD)
    by_q = {q["qid"]: q["template"] for q in questions}
    used: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        used[by_q[r["qid"]]] |= set(r["shortcuts"])
    section = doc.split("### Shortcuts the v1 questions use", 1)[1].split("###", 1)[0]
    table = {
        m["t"]: set(re.findall(r"`(\w+)`", m["names"]))
        for m in re.finditer(r"^\| (?P<t>[TR]\d+) \| (?P<names>[^|]+) \|$", section, re.M)
    }
    assert table == used
    assert not {"no_time_filter", "own_time"} & {n for ns in used.values() for n in ns}


# ---- 8 ----------------------------------------------------------------------------------------------
def test_prediction_rows_carry_the_synthetic_label(eval_dir, tmp_path) -> None:
    """Review finding "predictions.jsonl and the suite .jsonl files carry no data_label"."""
    _run(eval_dir, tmp_path / "run", Recorder())
    rows = runner.read_jsonl(tmp_path / "run" / "predictions.jsonl")
    assert rows and all(r["data_label"] == "synthetic" for r in rows)
    for name in COMMITTED_RUNS:
        committed = runner.read_jsonl(ROOT / "results" / name / "predictions.jsonl")
        assert committed and all(r["data_label"] == "synthetic" for r in committed), name


# ---- 9 ----------------------------------------------------------------------------------------------
def test_noop_edit_to_gold_code_leaves_the_lock_unchanged(monkeypatch) -> None:
    """Review finding "SUITE_v1.lock hashes gold source code, so the freeze breaks on any later edit to
    gold/*.py"."""
    texts = {name: (EVAL / name).read_text(encoding="utf-8") for name in gold_suite.DATA_FILES}
    manifest = hashlib.sha256((ROOT / "data" / "MANIFEST.cohort.json").read_bytes()).hexdigest()
    committed = (EVAL / gold_suite.LOCK).read_text(encoding="utf-8")
    real = Path.read_bytes

    def edited(self: Path) -> bytes:  # templates.py with one more comment line, as M6b would edit it
        data = real(self)
        return data + b"\n# a no-op comment\n" if self.name == "templates.py" else data

    monkeypatch.setattr(Path, "read_bytes", edited)
    assert (Path(gold_suite.__file__).parent / "templates.py").read_bytes().endswith(b"# a no-op comment\n")
    lock = gold_suite.lock(texts, manifest)
    assert "code" not in lock and set(lock["files"]) == set(gold_suite.DATA_FILES)
    assert gold_suite.render(gold_suite.LOCK, lock) == committed


# ---- 10 ---------------------------------------------------------------------------------------------
def test_gold_cli_finds_the_manifest_next_to_the_cohort(tmp_path, monkeypatch, capsys) -> None:
    """Review finding "`medigraph gold` silently writes a lock with cohort_manifest_sha256 null outside the
    repo root; no CLI tests for gold/eval run/score/report/explain".

    From another folder, ``medigraph gold`` finds data/MANIFEST.cohort.json next to the cohort and writes
    the committed files; a missing --manifest is an error; only --no-manifest writes null.
    """
    monkeypatch.chdir(tmp_path)
    cohort = str(ROOT / "data" / "cohort")
    assert cli.main(["gold", "--cohort", cohort, "--out", "eval"]) == 0
    for name in (*gold_suite.DATA_FILES, gold_suite.LOCK):
        assert (tmp_path / "eval" / name).read_text(encoding="utf-8") == (EVAL / name).read_text(
            encoding="utf-8"
        ), name
    assert json.loads(capsys.readouterr().out)["cohort_manifest"].endswith("MANIFEST.cohort.json")
    assert cli.main(["gold", "--cohort", cohort, "--out", "eval2", "--manifest", "nope.json"]) == 2
    assert "no cohort manifest at nope.json" in capsys.readouterr().err and not (tmp_path / "eval2").exists()
    lonely = tmp_path / "lonely" / "cohort"
    lonely.mkdir(parents=True)
    assert cli.main(["gold", "--cohort", str(lonely), "--out", "eval3"]) == 2
    assert "--no-manifest" in capsys.readouterr().err
    seen = {}

    def fake_texts(raw, manifest_sha):
        seen["sha"] = manifest_sha
        return {
            name: (EVAL / name).read_text(encoding="utf-8")
            for name in (*gold_suite.DATA_FILES, gold_suite.LOCK)
        }

    monkeypatch.setattr(gold_suite, "suite_texts", fake_texts)
    assert cli.main(["gold", "--cohort", cohort, "--out", "eval4", "--no-manifest"]) == 0
    assert seen == {"sha": None}


def test_eval_cli_run_score_report_and_explain(cohort, tmp_path, monkeypatch, capsys) -> None:
    """Review finding "`medigraph gold` silently writes a lock with cohort_manifest_sha256 null outside the
    repo root; no CLI tests for gold/eval run/score/report/explain": the eval subcommands through
    ``cli.main``."""
    monkeypatch.setattr(RunContext, "graph", lambda self: cohort.graph)  # no graph JSON written (D30)
    run = tmp_path / "results" / "py"
    assert (
        cli.main(["eval", "run", "--system", "oracle-python", "--out", str(run), "--eval-dir", str(EVAL)])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["macro_f1_all"] == 1.0
    committed = runner.read_jsonl(ROOT / "results" / "oracle-python-v1" / "predictions.jsonl")
    assert [r["answer"] for r in runner.read_jsonl(run / "predictions.jsonl")] == [
        r["answer"] for r in committed
    ]
    (run / "metrics.json").unlink()
    assert cli.main(["eval", "score", str(run), "--eval-dir", str(EVAL)]) == 0
    assert json.loads(capsys.readouterr().out)[0]["exact_match_rate"] == 1.0
    readme = tmp_path / "README.md"
    readme.write_text(f"x\n{report.START}\n{report.END}\n", encoding="utf-8")
    assert cli.main(["eval", "report", str(run), "--readme", str(readme)]) == 0
    assert "oracle-python" in readme.read_text(encoding="utf-8") and "rewrote" in capsys.readouterr().err
    assert cli.main(["eval", "report", "--results", str(tmp_path / "results")]) == 0
    assert "reference, not a system" in capsys.readouterr().out
    assert (
        cli.main(
            ["eval", "explain", "v1-001", "--eval-dir", str(EVAL), "--results", str(tmp_path / "results")]
        )
        == 0
    )
    shown = json.loads(capsys.readouterr().out)
    assert shown["qid"] == "v1-001" and [p["f1"] for p in shown["predictions"]] == [1.0]
    assert cli.main(["eval", "explain", "v1-999", "--eval-dir", str(EVAL)]) == 2


# ---- 11 ---------------------------------------------------------------------------------------------
def test_readme_example_runs_write_outside_results(tmp_path, monkeypatch) -> None:
    """Review finding "README's example `eval run --out results/my-run` breaks the README-block and rescore
    tests"."""
    outs = re.findall(r"medigraph eval run [^\n]*--out (\S+)", README.read_text(encoding="utf-8"))
    assert outs and not [o for o in outs if o.startswith("results")], outs
    assert "out/" in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    # and a stray local run under results/ no longer changes what the README-block test compares
    shutil.copytree(ROOT / "results", tmp_path / "results")
    shutil.copytree(ROOT / "results" / "oracle-python-v1", tmp_path / "results" / "my-run")
    monkeypatch.chdir(tmp_path)
    assert "my-run" in {p.name for p in report.find_runs(Path("results"))}
    committed = [Path("results") / n for n in COMMITTED_RUNS]
    assert report.block(committed) == report.readme_block(README)


# ---- 12 ---------------------------------------------------------------------------------------------
def _table(text: str, header: str) -> list[list[str]]:
    """The rows of the Markdown table whose header line starts with ``header``, as stripped cells."""
    lines = text.split(header, 1)[1].splitlines()[2:]
    rows = []
    for line in lines:
        if not line.startswith("|"):
            break
        rows.append([x.strip() for x in line.strip("|").split("|")])
    return rows


def test_questions_doc_tables_match_templates_and_selection(selection) -> None:
    """Review finding "Hand-written step table, selection counts and README suite numbers have no test
    against code and selection_v1.json"."""
    doc = QUESTIONS_MD.read_text(encoding="utf-8")
    final, per_t = selection["final_test_templates"], selection["per_template"]
    steps = _table(doc, "| id | question (the patient is given separately) |")
    # suite v1's tables cover the structured templates; the note templates (suite v2) have their own
    # tables in the doc's suite-v2 section (tests/test_suite_v2_docs.py)
    v1_templates = {t for t, x in TEMPLATES.items() if x.role in ("test", "reserve") and not x.needs_notes}
    assert {r[0] for r in steps} == v1_templates
    for tid, _, trav, temp, total, in_v1 in steps:
        t = TEMPLATES[tid]
        assert (int(trav), int(temp), int(total)) == (t.traversals, t.temporal_joins, t.steps), tid
        assert in_v1.startswith("**yes**") == (tid in final), tid
        if tid in final:
            assert re.search(rf"\({per_t[tid]}( questions)?\)", in_v1), (tid, in_v1)
    sel = _table(doc, "| template | candidates | patients | discriminative | rate | decision |")
    assert {r[0] for r in sel} == {r[0] for r in steps}
    for tid, cand, pats, disc, rate, _ in sel:
        s = selection["templates"][tid]
        assert (int(cand.replace(",", "")), int(pats), int(disc)) == (
            s["candidates"],
            s["patients"],
            s["discriminative"],
        ), tid
        assert rate == f"{s['discriminative'] / s['candidates']:.3f}", tid
    best = _table(doc, "| template | questions | mean best-shortcut F1 |")
    bs = selection["best_shortcut_f1"]
    want = {t: v for t, v in bs["per_template"].items()} | {"all": bs}
    assert {r[0] for r in best} == set(want)
    for tid, n, mean, low, high, flagged in best:
        v = want[tid]
        assert [n, mean, low, high, flagged] == [
            str(v["questions"]),
            f"{v['mean']:.3f}",
            f"{v['min']:.3f}",
            f"{v['max']:.3f}",
            str(v["at_or_above_flag"]),
        ], tid


def test_readme_and_plan_counts_match_selection(selection) -> None:
    """Review finding "Hand-written step table, selection counts and README suite numbers have no test
    against code and selection_v1.json": the counts quoted in prose outside the generated block."""
    n, disc = selection["questions"], selection["discriminative"]
    k, dev = len(selection["final_test_templates"]), selection["dev_questions"]
    flat = lambda p: " ".join(p.read_text(encoding="utf-8").split())  # noqa: E731
    readme, plan, doc = flat(README), flat(PLAN), flat(QUESTIONS_MD)
    assert f"has {n} structured questions" in readme and f"All {disc} are discriminative" in readme
    assert f"so v1 has {k} templates" in readme and f"suite v1 frozen: {n} structured questions" in readme
    assert f"frozen with {n} questions" in plan
    patients = selection["patients"]
    assert (
        f"**{n} test questions** from {k} templates, **all {disc} discriminative**, over {patients} of" in doc
    )
    assert f"{dev} dev questions ({len(selection['final_dev_templates'])} templates)" in doc
    assert f"{selection['best_shortcut_f1']['mean']:.3f}" in plan
