"""NL→Cypher with the fake LLM and a fake executor: code-block extraction, the repair loop, first-attempt
vs after-repair accounting, and the prompt. No model, no Neo4j. Synthetic data only."""

from __future__ import annotations

from typing import Any

import pytest

from medigraph import llm, prompting
from medigraph.eval import llm_metrics
from medigraph.neo4j_io import schema_from_graph
from medigraph.nl2cypher import NL2Cypher, answers_from_rows, extract_cypher, schema_block

PID = "Patient/00000000-0000-4000-8000-000000000001"
GOOD = (
    "MATCH (p:Patient {id: $patient})-[:PRESCRIBED]->(m:MedicationRequest)\n"
    "MATCH (m)-[:CODED_AS {primary: true}]->(c:Concept)\n"
    "RETURN DISTINCT c.system_uri + '|' + c.code AS answer"
)
HALLUCINATED = "MATCH (p:Patient {id: $patient})-[:TAKES]->(d:Drug) RETURN d.code AS answer"
WRITE = "MATCH (p:Patient {id: $patient}) SET p.x = 1 RETURN p.id AS answer"
BROKEN = "MATCH (p:Patient {id: $patient}) RETURN"


def fenced(q: str) -> str:
    return f"Here you go:\n```cypher\n{q}\n```\n"


class FakeExecutor:
    """Answers EXPLAIN and runs from a script keyed by query text."""

    def __init__(self, results: dict[str, Any] | None = None) -> None:
        self.results = results or {}
        self.explained: list[str] = []
        self.ran: list[tuple[str, dict]] = []

    def explain(self, cypher: str, params: dict) -> dict:
        self.explained.append(cypher)
        if cypher == BROKEN:
            return {
                "ok": False,
                "syntax_error": "Neo.ClientError.Statement.SyntaxError: Invalid input",
                "codes": [],
            }
        unknown = ["label", "type"] if ":Drug" in cypher else []
        return {"ok": True, "codes": ["01N50"] if unknown else [], "unknown_kinds": unknown}

    def run(self, cypher: str, params: dict) -> dict:
        self.ran.append((cypher, dict(params)))
        return self.results.get(cypher, {"status": "ok", "rows": 1, "answers": ["http://x|1"]})


@pytest.fixture(scope="module")
def schema(graph_module) -> dict:
    return schema_from_graph(graph_module)


@pytest.fixture(scope="module")
def graph_module():
    import json

    from medigraph.fhir import build_graph
    from medigraph.temporal import add_time_edges
    from tests.conftest import FIX

    bundles = [json.loads((FIX / f).read_text()) for f in ("patient_small.json", "practitioners_small.json")]
    g, _ = build_graph(bundles)
    add_time_edges(g)
    return g


def make(schema, replies, executor=None) -> tuple[NL2Cypher, llm.FakeBackend]:
    fake = llm.FakeBackend(list(replies))
    return NL2Cypher(schema, executor or FakeExecutor(), llm.LLM(fake), graph_sha256="g"), fake


# ---- extraction ----------------------------------------------------------------------------------
def test_extract_cypher() -> None:
    assert extract_cypher(fenced(GOOD + ";")) == GOOD
    assert extract_cypher("```\nMATCH (n) RETURN n\n```") == "MATCH (n) RETURN n"
    assert extract_cypher("Sure. MATCH (n) RETURN n;") == "MATCH (n) RETURN n"
    assert extract_cypher("I cannot answer that.") is None
    assert extract_cypher("```cypher\n```") is None


def test_answers_from_rows() -> None:
    assert answers_from_rows([{"answer": "b"}, {"answer": "a"}, {"answer": "a"}, {"answer": None}]) == [
        "a",
        "b",
    ]
    assert answers_from_rows([{"x": ["c", "d"]}]) == ["c", "d"]


# ---- the repair loop -----------------------------------------------------------------------------
def test_good_first_attempt_needs_no_repair(schema) -> None:
    sys_, fake = make(schema, [fenced(GOOD)])
    ans = sys_.answer({"text": "Which medications?", "patient": PID})
    assert ans.items == ["http://x|1"]
    assert ans.info["final"] == "first" and ans.info["repair"] is None
    assert ans.info["first"]["check"]["verdict"] == "ok" and ans.info["first"]["problem"] is None
    assert len(fake.requests) == 1
    req = fake.requests[0]
    assert req.max_tokens == 512 and req.num_ctx == 16384 and req.temperature == 0.0 and req.seed == 16
    assert PID in req.user and "Which medications?" in req.user


def test_hallucinated_first_attempt_is_repaired(schema) -> None:
    ex = FakeExecutor({HALLUCINATED: {"status": "empty", "rows": 0, "answers": []}})
    sys_, fake = make(schema, [fenced(HALLUCINATED), fenced(GOOD)], ex)
    ans = sys_.answer({"text": "q", "patient": PID})
    first, repair = ans.info["first"], ans.info["repair"]
    assert first["check"]["verdict"] == "hallucinated" and "Drug" in first["problem"]
    assert first["run"]["status"] == "empty"  # it still ran (read-only), so its result is known
    assert repair["check"]["verdict"] == "ok" and ans.info["final"] == "repair"
    assert ans.items == ["http://x|1"]
    assert "TAKES" in fake.requests[1].user and "not in the schema" in fake.requests[1].user
    assert fake.requests[1].system == fake.requests[0].system  # the shared prefix


def test_write_is_never_run_and_is_repaired(schema) -> None:
    ex = FakeExecutor()
    sys_, _ = make(schema, [fenced(WRITE), fenced(GOOD)], ex)
    ans = sys_.answer({"text": "q", "patient": PID})
    assert ans.info["first"]["check"]["verdict"] == "write_rejected"
    assert ans.info["first"]["run"] is None and ans.info["first"]["explain"] is None
    assert all(c != WRITE for c, _ in ex.ran) and WRITE not in ex.explained
    assert ans.info["final"] == "repair"


def test_no_query_and_syntax_errors_are_repaired_once(schema) -> None:
    sys_, fake = make(schema, ["I am not sure.", fenced(BROKEN)])
    ans = sys_.answer({"text": "q", "patient": PID})
    assert ans.info["first"]["cypher"] is None and "no Cypher" in ans.info["first"]["problem"]
    assert ans.info["repair"]["explain"]["syntax_error"]
    assert ans.info["final"] == "none" and ans.items == []
    assert len(fake.requests) == 2  # one repair round only


def test_runtime_error_is_repaired_and_empty_result_is_an_answer(schema) -> None:
    ex = FakeExecutor({GOOD: {"status": "runtime_error", "error": "boom"}})
    other = GOOD.replace("DISTINCT ", "")
    sys_, _ = make(schema, [fenced(GOOD), fenced(other)], ex)
    ans = sys_.answer({"text": "q", "patient": PID})
    assert ans.info["first"]["run"]["status"] == "runtime_error" and ans.info["final"] == "repair"
    ex2 = FakeExecutor({GOOD: {"status": "empty", "rows": 0, "answers": []}})
    sys2, fake2 = make(schema, [fenced(GOOD)], ex2)
    ans2 = sys2.answer({"text": "q", "patient": PID})
    assert ans2.items == [] and ans2.info["final"] == "first" and ans2.info["repair"] is None
    assert len(fake2.requests) == 1


def test_patient_is_bound_as_a_parameter(schema) -> None:
    ex = FakeExecutor()
    sys_, _ = make(schema, [fenced(GOOD)], ex)
    sys_.answer({"text": "q", "patient": PID})
    assert ex.ran == [(GOOD, {"patient": PID})]


# ---- accounting ----------------------------------------------------------------------------------
def test_first_attempt_and_after_repair_accounting(schema) -> None:
    replies = {
        "q1": [fenced(GOOD)],  # ok first time
        "q2": [fenced(HALLUCINATED), fenced(GOOD)],  # hallucinated, repaired
        "q3": ["no idea", "still no idea"],  # no query twice
        "q4": [fenced(WRITE), fenced(HALLUCINATED)],  # write, then hallucinated
    }
    preds = {}
    for qid, rs in replies.items():
        sys_, _ = make(
            schema, rs, FakeExecutor({HALLUCINATED: {"status": "empty", "rows": 0, "answers": []}})
        )
        a = sys_.answer({"text": qid, "patient": PID})
        preds[qid] = {"qid": qid, "answer": a.items, "info": a.info, "error": None, "seconds": 1.0}
    questions = [{"qid": q} for q in [*replies, "q5"]]  # q5 never answered (budget)
    m = llm_metrics.nl2cypher_metrics(questions, preds, lambda q, items: 1.0 if items else 0.0, {})
    assert m["n"] == 5 and m["unanswered"] == 1
    assert m["hallucination"]["count"] == 1 and m["hallucination"]["rate"] == 0.2  # q2 only
    assert m["hallucination"]["met"] is False
    assert m["no_query_count"] == 2 and m["no_query_rate"] == 0.4  # q3 and q5
    assert m["first_attempt"]["write_rejected_rate"] == 0.2  # q4
    assert m["after_repair"]["repairs"] == 3
    assert m["after_repair"]["hallucination_rate"] == 0.2  # q4's repair
    assert m["after_repair"]["no_query_rate"] == 0.4
    assert m["first_attempt"]["macro_f1_all"] == pytest.approx(1 / 5)  # only q1's first attempt answered
    ea = m["explain_agreement"]
    assert ea["queries"] == 4 and ea["agree"] == 4  # the fake EXPLAIN flags :Drug like the checker


# ---- the prompt ----------------------------------------------------------------------------------
def test_prompt_holds_schema_rules_examples_and_contract(schema) -> None:
    sys_, fake = make(schema, [fenced(GOOD)])
    sys_.answer({"text": "Which medications?", "patient": PID})
    system = fake.requests[0].system
    assert schema_block(schema) in system
    assert "RETURN DISTINCT c.system_uri + '|' + c.code AS answer" in system
    assert "CODED_AS {primary: true}" in system and "start_ms" in system and "negated" in system
    assert "injected-note-fact" in system
    for ex in prompting.fewshot():
        assert ex["question"] in system and ex["cypher"] in system and ex["patient"] in system
    assert "<<" not in system and "<<" not in fake.requests[0].user


def test_schema_block_lists_every_label_type_and_pattern(schema) -> None:
    block = schema_block(schema)
    for label in schema["labels"]:
        assert f"(:{label}) " in block
    for t in schema["relationship_types"]:
        assert f"[:{t}] " in block
    assert all(f"(:{s})-[:{t}]->(:{d})" in block for s, t, d in schema["patterns"])


def test_refuses_the_frozen_model_with_another_digest(schema) -> None:
    cfg = prompting.run_config()
    tag = cfg["llm"].partition(":")[2]
    with pytest.raises(ValueError, match="froze"):
        NL2Cypher(schema, FakeExecutor(), llm.LLM(llm.FakeBackend(["x"], model=tag)))


# ---- review fixes (each test names the finding it covers) ------------------------------------------
def test_extract_cypher_ignores_prose_keywords(schema) -> None:
    """Regression: "extract_cypher's no-fence fallback treats words like 'match' or 'with' in prose as
    the start of the query"."""
    q = "MATCH (p:Patient {id: $patient}) RETURN p.id AS answer"
    assert extract_cypher(f"To answer this, I match the patient's encounters first:\n{q}") == q
    assert extract_cypher(f"Here is the query with the primary coding:\n{q}") == q
    assert extract_cypher(f"Here is the query with the primary coding: {q}") == q  # upper case wins
    assert extract_cypher(f"I match them like this:\n  {q};") == q
    assert extract_cypher("The query:\nmatch (n) return n") == "match (n) return n"  # lower-case Cypher
    assert extract_cypher("I cannot match that to the schema, with regret.") is None
    # end to end: the first attempt is the query, checked ok, run, and needs no repair
    sys_, fake = make(schema, [f"To answer this, I match the patient's prescriptions first:\n{GOOD}"])
    ans = sys_.answer({"text": "q", "patient": PID})
    assert ans.info["first"]["cypher"] == GOOD and ans.info["first"]["problem"] is None
    assert ans.info["repair"] is None and ans.info["final"] == "first" and len(fake.requests) == 1


class ClockExecutor(FakeExecutor):
    """A fake Neo4j where each query takes a fixed number of seconds and a timeout applies."""

    def __init__(self, seconds: dict[str, float], timeout_s: float) -> None:
        super().__init__()
        self.seconds, self.timeout_s = seconds, timeout_s

    def run(self, cypher: str, params: dict) -> dict:
        if self.seconds.get(cypher, 0.1) > self.timeout_s:
            self.ran.append((cypher, dict(params)))
            return {"status": "timeout", "error": "Neo.ClientError.Transaction.TransactionTimedOut: slow"}
        return super().run(cypher, params)


def _view(att):
    from tests.test_llm_replay import _attempt_view

    return _attempt_view(att)


def test_replay_executor_keeps_committed_timeouts(schema, tmp_path) -> None:
    """Regression: "The neo4j job's NL->Cypher replay depends on a 10 s wall-clock timeout, so it can fail
    on slower or faster hardware". A query that timed out in the recorded run but finishes on the
    replaying machine (and one that finished but would time out at 10 s there) replays to the recorded
    attempts, because the replay reuses recorded timeouts and runs the rest with a generous timeout."""
    from medigraph.nl2cypher import REPLAY_TIMEOUT_S, ReplayExecutor

    slow = GOOD.replace("RETURN DISTINCT", "WITH c RETURN DISTINCT")
    cases = {"slow-in-run": {slow: 12.0}, "slow-in-replay": {slow: 8.0}}
    for name, recorded_seconds in cases.items():
        folder = tmp_path / name
        recorder = NL2Cypher(schema, ClockExecutor(recorded_seconds, 10.0),
                             llm.LLM(llm.FakeBackend([fenced(slow), fenced(GOOD)]), folder / llm.CACHE_FILE),
                             graph_sha256="g")  # fmt: skip
        ans = recorder.answer({"text": "q", "patient": PID})
        row = {"qid": "q1", "answer": ans.items, "info": ans.info, "error": None}
        assert (ans.info["first"]["run"]["status"] == "timeout") == (name == "slow-in-run")
        replay_seconds = {slow: 20.0 - recorded_seconds[slow]}  # 12 s -> 8 s, 8 s -> 12 s
        naive = NL2Cypher(schema, ClockExecutor(replay_seconds, 10.0),
                          llm.LLM(llm.ReplayBackend(folder)), graph_sha256="g")  # fmt: skip
        try:
            other = naive.answer({"text": "q", "patient": PID}).info
            assert _view(other["first"]) != _view(ans.info["first"])  # the clock decided another branch
        except llm.LLMError as exc:
            assert "replay miss" in str(exc)  # a repair prompt the recorded run never sent
        ex = ReplayExecutor.from_rows(ClockExecutor(replay_seconds, REPLAY_TIMEOUT_S), [row])
        again = NL2Cypher(schema, ex, llm.LLM(llm.ReplayBackend(folder)), graph_sha256="g")
        got = again.answer({"text": "q", "patient": PID})
        assert got.items == ans.items and got.info["final"] == ans.info["final"], name
        for k in ("first", "repair"):
            assert _view(got.info[k]) == _view(ans.info[k]), (name, k)
    # a recorded timeout is keyed by patient: the same query for another patient still runs
    ex = ReplayExecutor.from_rows(FakeExecutor(), [row_with_timeout(slow, PID)])
    assert ex.run(slow, {"patient": PID})["status"] == "timeout"
    assert ex.run(slow, {"patient": "Patient/other"})["status"] == "ok"


def row_with_timeout(cypher: str, patient: str) -> dict:
    run = {"status": "timeout", "error": "timed out"}
    return {"qid": "q", "info": {"first": {"cypher": cypher, "patient": patient, "run": run}, "repair": None}}


def test_replay_executor_is_used_for_replay_runs(tmp_path) -> None:
    """Regression: "The neo4j job's NL->Cypher replay depends on a 10 s wall-clock timeout, so it can fail
    on slower or faster hardware": a run whose LLM replays a results folder gets the replay executor
    (recorded timeouts, generous timeout); a live run gets Neo4j with the frozen timeout."""
    import json

    from medigraph.nl2cypher import REPLAY_TIMEOUT_S, Neo4jExecutor, ReplayExecutor, executor_for

    folder = tmp_path / "run"
    folder.mkdir()
    (folder / llm.CACHE_FILE).write_text(json.dumps({
        "key": "k", "backend": "ollama", "model": "m", "digest": "d", "text": "x"}) + "\n")  # fmt: skip
    (folder / "predictions.jsonl").write_text(json.dumps(row_with_timeout("MATCH (n) RETURN n", PID)) + "\n")
    driver = object()
    ex = executor_for(driver, llm.LLM(llm.ReplayBackend(folder)), 10)
    assert isinstance(ex, ReplayExecutor) and ex.inner.timeout_s == REPLAY_TIMEOUT_S
    assert ex.timeouts == {("MATCH (n) RETURN n", PID): {"status": "timeout", "error": "timed out"}}
    live = executor_for(driver, llm.LLM(llm.FakeBackend()), 10)
    assert isinstance(live, Neo4jExecutor) and live.timeout_s == 10


def _row(verdict: str | None) -> dict:
    """A prediction row whose first attempt wrote a query with this checker verdict (None: no query)."""
    first: dict = {"cypher": None}
    if verdict is not None:
        first = {"cypher": "MATCH (n) RETURN n", "check": {"verdict": verdict}}
    return {"answer": [], "error": None, "info": {"first": first, "repair": None}}


def test_hallucination_met_not_improved_by_missing_queries_in_the_metric() -> None:
    """Regression: "Hallucination-rate 'met' verdict improves when questions produce no query
    (unanswered, errored or no Cypher)", with the reviewer's cases: a run cut after 20 of 58 questions
    with 2 hallucinated queries, and a run that writes no query at all."""
    qs = [{"qid": f"q{i:02d}"} for i in range(58)]

    def metric(preds: dict) -> dict:
        return llm_metrics.nl2cypher_metrics(qs, preds, lambda q, items: 0.0, {})["hallucination"]

    cut = {q["qid"]: _row("hallucinated" if i < 2 else "ok") for i, q in enumerate(qs[:20])}
    h = metric(cut)
    assert h["rate"] == pytest.approx(2 / 58, abs=1e-6) and h["rate_among_queries"] == 0.1
    assert h["met"] is None and h["not_judged"] == "partial run: 38 of 58 questions unanswered or failed"
    h = metric({})
    assert h["rate"] == 0.0 and h["met"] is None and h["not_judged"].startswith("partial run")
    h = metric({q["qid"]: _row(None) for q in qs})  # complete, but no query written at all
    assert h["rate"] == 0.0 and h["met"] is None and h["not_judged"] == "no query was written"
    errored = {q["qid"]: {"answer": [], "error": "RuntimeError: x", "info": {}} for q in qs}
    assert metric(errored)["met"] is None
    h = metric({q["qid"]: _row("hallucinated" if i < 2 else "ok") for i, q in enumerate(qs)})
    assert h["met"] is True and h["judged_on"] == "rate_among_queries"  # 2 of 58 queries
    few = {q["qid"]: _row(("hallucinated" if i < 2 else "ok") if i < 30 else None) for i, q in enumerate(qs)}
    h = metric(few)  # complete; 2 of the 30 queries written hallucinate: 0.067, though 2 / 58 = 0.034
    assert h["rate"] <= 0.05 and h["met"] is False and h["judged_on"] == "rate_among_queries"
    over = {q["qid"]: _row("hallucinated" if i < 5 else "ok") for i, q in enumerate(qs[:20])}
    h = metric(over)  # partial, but 5 / 58 is already over the target: more answers cannot lower it
    assert h["met"] is False and h["judged_on"] == "rate" and h["not_judged"] is None
