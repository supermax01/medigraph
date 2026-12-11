"""The RAG and long-context baselines: the raw-FHIR render (deterministic, never the graph), BM25 against
hand-computed scores, chunking, truncation that keeps the newest lines, the prompt budget against
num_ctx for every suite patient, and the answer parser. Fake LLM only. Synthetic data only."""

from __future__ import annotations

import ast
import json
import math
import subprocess
import sys

import pytest

from medigraph import llm, prompting
from medigraph.baselines import common, longctx, rag, render
from medigraph.baselines.render import Entry, Record
from medigraph.eval import runner
from tests.conftest import FIX, ROOT

COHORT = ROOT / "data" / "cohort"
EVAL = ROOT / "data" / "eval"
SRC = ROOT / "src" / "medigraph"


@pytest.fixture(scope="module")
def records() -> dict[str, Record]:
    return render.render_cohort([COHORT])


# ---- render --------------------------------------------------------------------------------------
def test_render_is_deterministic(records) -> None:
    again = render.render_cohort([COHORT])
    assert {k: v.text() for k, v in again.items()} == {k: v.text() for k, v in records.items()}
    assert len(records) == 25


def test_render_does_not_import_the_graph() -> None:
    tree = ast.parse((SRC / "baselines" / "render.py").read_text(encoding="utf-8"))
    mods = [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    mods += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    assert not [m for m in mods if m and ("graph" in m or "fhir" in m or m.startswith("medigraph"))], mods
    code = (
        "import sys, medigraph.baselines.render\n"
        "print(sorted(m for m in sys.modules if m.startswith('medigraph')))"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    assert "medigraph.graph" not in out.stdout and "medigraph.fhir" not in out.stdout, out.stdout


def test_render_lines_on_the_fixture() -> None:
    recs = render.render_cohort([FIX / "patient_small.json", FIX / "practitioners_small.json"])
    (rec,) = recs.values()
    text = rec.text()
    assert rec.header.startswith("Patient Patient/00000000-0000-4000-8000-000000000001")
    lines = rec.lines()[1:]
    assert lines == sorted(lines, key=lambda x: x[:10].replace("?", "9"))  # time order, undated last
    assert any(" Encounter SNOMED|" in x for x in lines)
    assert any(" at e" in x for x in lines) and any(" in r" in x for x in lines)
    assert "o3 Observation LOINC|2160-0" in text and "= 0.9 mg/dL at e1" in text
    assert "m1 MedicationRequest RXNORM|314076" in text and "at e1 for c1 by pr1" in text
    assert "Claim" not in text and "ExplanationOfBenefit" not in text  # billing is not record of care
    raw = json.dumps(json.loads((FIX / "patient_small.json").read_text()))
    if '"doNotPerform": true' in raw or '"not-done"' in raw:
        assert "[not done]" in text


def test_render_codes_are_primary_codings_with_short_systems(records) -> None:
    assert any("[laboratory]" in x for r in records.values() for x in r.lines())
    allowed = set(render.SHORT_SYSTEMS.values())
    for rec in records.values():
        for line in rec.lines()[1:]:
            parts = line.split(" ")
            if len(parts) > 3 and "|" in parts[3]:
                assert parts[3].split("|")[0] in allowed, line


def test_synthea_template_notes_are_left_out(records) -> None:
    for rec in records.values():
        text = rec.text()
        assert " DocumentReference " not in text
        assert '"History and physical note"' not in text
        assert not any(e.note for e in rec.entries)  # no medigraph-injected notes in suite v1's cohort


# ---- chunks and BM25 -----------------------------------------------------------------------------
def _record(n_lines: int, notes_at: tuple[int, ...] = ()) -> Record:
    entries = []
    for i in range(n_lines):
        if i in notes_at:
            entries.append(Entry(None, [f"note header {i}", "note text"], note=True))
        entries.append(Entry(None, [f"line {i}"]))
    return Record("Patient/x", "Patient Patient/x", entries)


def test_chunks_are_20_lines_and_notes_stand_alone() -> None:
    cs = rag.chunks(_record(45, notes_at=(30,)), 20)
    assert [len(c.lines) for c in cs] == [20, 10, 2, 15]
    assert [c.id for c in cs] == list(range(len(cs)))
    note_chunks = [c for c in cs if c.lines[0].startswith("note header")]
    assert len(note_chunks) == 1 and note_chunks[0].lines == ("note header 30", "note text")


def test_bm25_matches_hand_computed_scores() -> None:
    docs = [["a", "b", "b"], ["b", "c"], ["c", "c", "c", "d"]]
    bm = rag.BM25(docs, k1=1.2, b=0.75)
    n, avgdl = 3, 9 / 3

    def idf(df: int) -> float:
        return math.log((n - df + 0.5) / (df + 0.5) + 1)

    def term(tf: int, dl: int, df: int) -> float:
        return idf(df) * tf * 2.2 / (tf + 1.2 * (1 - 0.75 + 0.75 * dl / avgdl))

    assert bm.score(["b"], 0) == pytest.approx(term(2, 3, 2))
    assert bm.score(["b", "c"], 1) == pytest.approx(term(1, 2, 2) + term(1, 2, 2))
    assert bm.score(["c", "c"], 2) == pytest.approx(term(3, 4, 2))  # a repeated query term counts once
    assert bm.score(["z"], 0) == 0.0
    assert bm.top(["b"], 2) == [(0, pytest.approx(term(2, 3, 2))), (1, pytest.approx(term(1, 2, 2)))]
    assert [i for i, _ in bm.top(["z"], 3)] == [0, 1, 2]  # ties broken by chunk number


def test_truncation_keeps_the_newest_lines() -> None:
    rec = _record(10)
    kept, dropped = longctx.newest_that_fit(rec, room=sum(len(f"line {i}") + 1 for i in range(6, 10)))
    assert kept == ["line 6", "line 7", "line 8", "line 9"] and dropped == 6
    kept, dropped = longctx.newest_that_fit(rec, room=10**6)
    assert len(kept) == 10 and dropped == 0


# ---- the answer parser ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "items"),
    [
        ('["LOINC|1", "LOINC|2"]', ["LOINC|1", "LOINC|2"]),
        ('```json\n["SNOMED|3"]\n```', ["SNOMED|3"]),
        ('Answer: ["RXNORM|4"] because the record says so.', ["RXNORM|4"]),
        ('{"answer": ["CVX|5", "CVX|5"]}', ["CVX|5"]),
        ("[]", []),
    ],
)
def test_parse_answer(text, items) -> None:
    assert common.parse_answer(text) == (items, None)


def test_parse_answer_failure() -> None:
    assert common.parse_answer("I do not know") == ([], "no JSON list in the reply")


# ---- prompt budget (D22) -------------------------------------------------------------------------
def _suite_cases() -> list[tuple[str, str]]:
    qs = runner.load_questions(EVAL, "v1", "test") + runner.load_questions(EVAL, "v1", "dev")
    return [(q["patient"], q["text"]) for q in qs]


@pytest.mark.parametrize("cls", [rag.RAG, longctx.LongContext], ids=["rag", "longctx"])
def test_prompt_budget_fits_num_ctx_for_every_suite_question(records, cls) -> None:
    system = cls(records, llm.LLM(llm.FakeBackend()))
    cfg = prompting.run_config()
    opts = cfg["systems"][cls.name]
    # the character budget, read back as tokens at the calibrated ratio, leaves room for the reply
    assert system.budget / cfg["chars_per_token"] + opts["num_predict"] <= opts["num_ctx"]
    truncated = 0
    for pid, text in _suite_cases():
        s, u, info = system.prompt(pid, text)
        assert len(s) + len(u) <= system.budget, (pid, text)
        truncated += bool(info.get("truncated"))
    if cls is rag.RAG:
        assert opts["num_ctx"] == cfg["systems"]["nl2cypher"]["num_ctx"]  # one num_ctx: no reload
    else:
        assert opts["num_ctx"] in (65536, 32768)


def test_baseline_answer_with_the_fake_llm(records) -> None:
    fake = llm.FakeBackend(['["SNOMED|160968000"]'])
    system = rag.RAG(records, llm.LLM(fake))
    pid = "Patient/0b1a80e8-0159-a279-db1a-0928ced5e745"
    text = 'Which conditions were recorded during "Well child visit (procedure)" encounters?'
    ans = system.answer({"text": text, "patient": pid})
    assert ans.items == ["SNOMED|160968000"] and ans.info["parse_error"] is None
    req = fake.requests[0]
    assert req.format == common.ANSWER_FORMAT and req.num_ctx == 16384 and req.max_tokens == 256
    assert req.user.rstrip().endswith("Answer with a JSON list of codes.")
    assert len(ans.info["chunks_used"]) <= 8 and ans.info["prompt_chars"] <= system.budget
    assert system.row_fields()["locks"] == {"PROMPTS.lock": prompting.lock_sha256()}
    lc = longctx.LongContext(records, llm.LLM(llm.FakeBackend(["nonsense"])))
    a2 = lc.answer({"text": "Which vaccines?", "patient": pid})
    assert a2.items == [] and a2.info["parse_error"] and "truncated" in a2.info
    _, u, _ = lc.prompt(pid, "Which vaccines?")
    assert u.index(records[pid].header) < u.index("Question: Which vaccines?")  # record first, question last


# ---- review fixes (each test names the finding it covers) ------------------------------------------
def _before_question(user: str) -> str:
    return user[: user.rindex("\n\nQuestion: ")]


def test_longctx_truncation_same_for_every_question_of_a_patient(records) -> None:
    """Regression: "Long-context truncation depends on question length, so questions for one patient do
    not share a prompt prefix". Every suite question about a patient gets the same record, and two
    questions of very different length for one truncated patient get identical context lines."""
    lc = longctx.LongContext(records, llm.LLM(llm.FakeBackend()))
    seen: dict[str, set[tuple[int, str]]] = {}
    for pid, text in _suite_cases():
        s, u, info = lc.prompt(pid, text)
        seen.setdefault(pid, set()).add((info["lines_dropped"], s + _before_question(u)))
    assert all(len(v) == 1 for v in seen.values()), {p: sorted(d for d, _ in v) for p, v in seen.items()}
    truncated = sorted(p for p, v in seen.items() if next(iter(v))[0] > 0)
    assert truncated  # the check covers truncated records, where the cut point could move
    pid = truncated[0]
    short, long = "Which vaccines?", "Which of the " + "very " * 60 + "many vaccines were given?"
    assert len(long) > 300
    _, u1, i1 = lc.prompt(pid, short)
    _, u2, i2 = lc.prompt(pid, long)
    assert i1["truncated"] and i1["lines_dropped"] == i2["lines_dropped"]
    assert _before_question(u1) == _before_question(u2)
    # a question longer than the allowance still fits the budget, and the row says its cut may differ
    longest = "Which " + "x" * (common.QUESTION_ALLOWANCE + 100) + "?"
    _, _, i3 = lc.prompt(pid, longest)
    assert i3["question_over_allowance"] and i3["prompt_chars"] <= lc.budget
    assert lc.describe()["question_allowance_chars"] == common.QUESTION_ALLOWANCE


def _scored(f1: dict[str, float], disc: bool = True) -> list[dict]:
    return [{"qid": q, "f1": v, "discriminative": disc} for q, v in f1.items()]


def test_untruncated_f1_keeps_errors_and_unanswered() -> None:
    """Regression: "Long-context 'F1 on untruncated questions' leaves out errored and unanswered
    questions, so it is inflated". With the runner's per-question plan, an untruncated question that
    errored or was never reached stays in the subset and scores 0."""
    from medigraph.eval import llm_metrics

    questions = [{"qid": q} for q in ("a", "b", "c", "d")]
    preds = {
        "a": {"qid": "a", "answer": ["X|1"], "info": {"truncated": False}, "error": None},
        "b": {"qid": "b", "answer": [], "info": {}, "error": "RuntimeError: timed out"},
        # c: never reached (budget); d: answered, truncated
        "d": {"qid": "d", "answer": ["X|2"], "info": {"truncated": True}, "error": None},
    }
    scored = _scored({"a": 1.0, "b": 0.0, "c": 0.0, "d": 1.0})
    plan = {q: {"truncated": q == "d", "lines_dropped": 5 if q == "d" else 0} for q in "abcd"}
    m = llm_metrics.baseline_metrics("longctx", questions, preds, scored, plan)
    u = m["untruncated"]
    assert m["truncated_prompts"] == 1 and u["n"] == 3 and u["failed_or_unanswered"] == 2
    assert u["macro_f1_all"] == pytest.approx(1 / 3) and u["truncation_unknown"] == 0
    legacy = llm_metrics.baseline_metrics("longctx", questions, preds, scored)  # a run with no plan
    assert legacy["untruncated"]["n"] == 1 and legacy["untruncated"]["truncation_unknown"] == 2


def test_untruncated_f1_keeps_errors_and_unanswered_through_the_runner(records, tmp_path) -> None:
    """Regression: "Long-context 'F1 on untruncated questions' leaves out errored and unanswered
    questions, so it is inflated": the runner records the plan for every question in config.json, so
    the subset is the same size whether or not the questions were answered."""
    import shutil

    eval_dir = tmp_path / "eval"
    shutil.copytree(EVAL, eval_dir)
    n = {"calls": 0}

    def flaky(req: llm.Request) -> str:
        n["calls"] += 1
        if n["calls"] % 3 == 0:
            raise RuntimeError("no reply")  # a system error: recorded, scores 0
        return "[]"

    def make(name, ctx):
        return longctx.LongContext(records, llm.LLM(llm.FakeBackend(flaky)), graph_sha256="g" * 64)

    ticks = iter(range(0, 10**6, 30))
    out = tmp_path / "lc"
    m = runner.run("longctx", out, eval_dir=eval_dir, split="dev", max_minutes=8,
                   clock=lambda: next(ticks), factory=make)  # fmt: skip
    plan = json.loads((out / "config.json").read_text())["plan"]
    assert len(plan) == 30 and all(set(v) == {"truncated", "lines_dropped"} for v in plan.values())
    bl = m["llm"]["baseline"]
    assert m["n"]["errors"] > 0 and m["n"]["unanswered"] > 0
    assert bl["truncated_prompts"] == sum(v["truncated"] for v in plan.values())
    assert bl["untruncated"]["n"] == 30 - bl["truncated_prompts"]
    assert bl["untruncated"]["failed_or_unanswered"] > 0 and bl["untruncated"]["truncation_unknown"] == 0


class _CountingBackend(llm.FakeBackend):
    """A fake model that reports a chosen prompt token count, as Ollama's ``prompt_eval_count`` does."""

    def __init__(self, tokens) -> None:
        super().__init__(["[]"])
        self.tokens = tokens

    def complete(self, req: llm.Request) -> llm.Completion:
        comp = super().complete(req)
        chars = len(req.system) + len(req.user)
        return llm.Completion(**{**comp.__dict__, "prompt_tokens": self.tokens(chars, req)})


def test_prompt_overflow_at_num_ctx_flagged_and_counted_as_truncated(records, tmp_path) -> None:
    """Regression: "Nothing checks at run time that the prompt fit num_ctx; silent Ollama truncation
    would be recorded as 'untruncated'". A row whose server token count reaches num_ctx is flagged and
    counted as truncated (Ollama cuts a prompt to num_ctx and then reports about num_ctx tokens)."""
    import shutil

    lc = longctx.LongContext(records, llm.LLM(llm.FakeBackend()))
    ctx, pred = lc.opts["num_ctx"], lc.opts["num_predict"]
    assert lc.prompt_check(100_000, None) == {
        "prompt_overflow": None,
        "chars_per_token_seen": None,
        "denser_than_calibrated": None,
    }
    assert lc.prompt_check(100_000, 100_000 // 3)["prompt_overflow"] is False
    assert lc.prompt_check(100_000, ctx - pred)["prompt_overflow"] is True  # the server cut it at num_ctx
    eval_dir = tmp_path / "eval"
    shutil.copytree(EVAL, eval_dir)

    def make_with(tokens):
        def make(name, ctx_):
            return longctx.LongContext(records, llm.LLM(_CountingBackend(tokens)), graph_sha256="g" * 64)

        return make

    # 1.8 characters per token, and Ollama cuts the prompt at num_ctx: only the rows that reach it flag
    out = tmp_path / "lc"
    m = runner.run("longctx", out, eval_dir=eval_dir, split="dev",
                   factory=make_with(lambda chars, req: min(req.num_ctx, int(chars / 1.8))))  # fmt: skip
    rows = runner.read_jsonl(out / "predictions.jsonl")
    reached = {r["qid"] for r in rows if r["info"]["llm"][0]["prompt_tokens"] + pred >= ctx}
    assert reached and all(r["info"]["prompt_overflow"] is (r["qid"] in reached) for r in rows)
    bl = m["llm"]["baseline"]
    cut = {r["qid"] for r in rows if r["info"]["truncated"]} | reached
    assert bl["prompt_overflow"] == len(reached) and bl["truncated_prompts"] == len(cut)
    assert bl["untruncated"]["n"] == len(rows) - len(cut)
    assert "| Prompts whose server token count reached num_ctx" in (out / "TABLE1.md").read_text()
    # a server that reports a full context for every prompt: prompts the budget left whole count as cut
    out = tmp_path / "lc-full"
    m = runner.run("longctx", out, eval_dir=eval_dir, split="dev",
                   factory=make_with(lambda chars, req: req.num_ctx))  # fmt: skip
    rows = runner.read_jsonl(out / "predictions.jsonl")
    assert all(r["info"]["prompt_overflow"] is True for r in rows)
    assert any(not r["info"]["truncated"] for r in rows)  # the budget alone would have said "untruncated"
    bl = m["llm"]["baseline"]
    assert bl["prompt_overflow"] == 30 and bl["truncated_prompts"] == 30 and bl["untruncated"]["n"] == 0


def test_audit_dense_prompt_under_num_ctx_is_not_truncated(records) -> None:
    """Gemini audit 2.2 / 4.2: "`prompt_overflow` bug falsely classifies 8 untruncated `longctx-v1`
    prompts (and 3 `rag-v1` prompts) as truncated" and "`test_baselines.py` codifies the buggy
    `prompt_overflow` heuristic". A prompt with fewer characters per token than the calibrated ratio
    that fits num_ctx is not an overflow (a cut lowers the server's count and so raises the ratio); it is
    reported as denser than calibrated. Scoring ignores a stale stored ``prompt_overflow`` flag and
    recomputes it from the recorded token count, so such a row stays in the untruncated subset."""
    from medigraph.eval import llm_metrics

    lc = longctx.LongContext(records, llm.LLM(llm.FakeBackend()))
    ctx, pred, cpt = lc.opts["num_ctx"], lc.opts["num_predict"], lc.config["chars_per_token"]
    dense = int(20_000 / (cpt - 0.2))  # fewer characters per token than calibrated, and it fits
    check = lc.prompt_check(20_000, dense)
    assert (
        dense + pred < ctx and check["prompt_overflow"] is False and check["denser_than_calibrated"] is True
    )
    assert lc.prompt_check(100_000, 100_000 // 3)["denser_than_calibrated"] is False

    # rows as the pre-run code wrote them: v1-026 of longctx-v1 (35,203 tokens, 2.117 chars/token, no
    # line dropped) carried prompt_overflow True
    cfg = {"num_ctx": 65536, "num_predict": 256, "chars_per_token": 2.12}
    stale = {"prompt_overflow": True, "prompt_chars": 74_500, "truncated": False,
             "llm": [{"prompt_tokens": 35_203, "prompt_chars": 74_500}]}  # fmt: skip
    cut = {**stale, "llm": [{"prompt_tokens": 65_400, "prompt_chars": 130_000}], "prompt_chars": 130_000}
    qs = [{"qid": "a"}, {"qid": "b"}]
    preds = {"a": {"qid": "a", "info": stale}, "b": {"qid": "b", "info": cut}}
    scored = [
        {"qid": "a", "f1": 1.0, "discriminative": True},
        {"qid": "b", "f1": 0.0, "discriminative": True},
    ]
    plan = {"a": {"truncated": False}, "b": {"truncated": False}}
    bl = llm_metrics.baseline_metrics("longctx", qs, preds, scored, plan, cfg)
    assert bl["prompt_overflow"] == 1 and bl["truncated_prompts"] == 1  # only b reached num_ctx
    assert bl["prompts_denser_than_calibrated"] == 2
    assert bl["untruncated"]["n"] == 1 and bl["untruncated"]["macro_f1_all"] == 1.0
    # with no run settings or no token count, the stored flag is all there is
    assert llm_metrics.baseline_metrics("longctx", qs, preds, scored, plan)["prompt_overflow"] == 2


def test_audit_committed_truncation_counts_are_corrected() -> None:
    """Gemini audit 3.1: "Docs and `TABLE1.md` falsely claim "42 of 58 prompts had their oldest lines
    dropped"". The committed longctx-v1 run re-scores to 34 of 58 truncated (the plan's count; no prompt
    reached num_ctx) and 0.329 on 24 untruncated questions, rag-v1 to 0 overflows, and no doc or
    summary still states the old figures as current."""
    m = json.loads((ROOT / "results" / "longctx-v1" / "metrics.json").read_text())["llm"]["baseline"]
    assert (
        m["prompt_overflow"] == 0
        and m["truncated_prompts"] == 34
        and m["prompts_denser_than_calibrated"] == 14
    )
    assert m["untruncated"]["n"] == 24 and m["untruncated"]["macro_f1_all"] == 0.329298
    config = json.loads((ROOT / "results" / "longctx-v1" / "config.json").read_text())
    assert sum(bool(p["truncated"]) for p in config["plan"].values()) == 34
    rag = json.loads((ROOT / "results" / "rag-v1" / "metrics.json").read_text())["llm"]["baseline"]
    assert rag["prompt_overflow"] == 0 and rag["prompts_denser_than_calibrated"] == 3
    summary = json.loads((ROOT / "results" / "final" / "summary.json").read_text())
    lc = summary["multihop"]["v1"]["longctx"]
    assert (lc["truncated_prompts"], lc["f1_untruncated"], lc["n_untruncated"]) == (34, 0.329298, 24)
    for doc in ("README.md", "docs/REPORT.md", "docs/runs.md", "results/longctx-v1/TABLE1.md"):
        text = (ROOT / doc).read_text(encoding="utf-8")
        for stale in ("42 of 58 prompts had their oldest lines dropped", "42 of 58 prompts truncated",
                      "| 42 of 58 |", "42 of 58, 0.302", "0.302 on the 16 untruncated"):  # fmt: skip
            assert stale not in text, (doc, stale)


def test_audit_prompt_tokens_note_is_accurate() -> None:
    """Gemini audit 3.3: "All 8 committed LLM `metrics.json` files carry a factually false
    `prompt_tokens` note". Ollama 0.40.17 counts the whole prompt in ``prompt_eval_count`` even when it
    reuses a cached prefix, so ``calls.prompt_tokens`` is the total prompt size; the note says so in the
    scorer and in every committed LLM run."""
    from medigraph.eval import llm_metrics

    note = llm_metrics.call_stats([], {})["note"]
    assert "not counted again" not in note and "whole prompt" in note and "cached prefix" in note
    runs = sorted(p.parent for p in (ROOT / "results").glob("*/metrics.json"))
    llm_runs = [r for r in runs if "llm" in json.loads((r / "metrics.json").read_text())]
    assert len(llm_runs) >= 8
    for run in llm_runs:
        assert json.loads((run / "metrics.json").read_text())["llm"]["calls"]["note"] == note, run.name
