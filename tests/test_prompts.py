"""PROMPTS.lock and prompt leakage (D20, D21): the lock matches the prompt files, the 4 few-shot examples
are dev questions with dev-gold answers, and no prompt holds a test question, a test template wording or
canonical Cypher of a test template. Synthetic data only."""

from __future__ import annotations

import json
import shutil

import pytest

from medigraph import llm, prompting
from medigraph.baselines import common, longctx, rag
from medigraph.baselines.render import render_cohort
from medigraph.cypher.templates import TEMPLATES
from medigraph.eval import runner
from medigraph.eval.normalize import normalize
from medigraph.nl2cypher import NL2Cypher
from tests.conftest import ROOT

EVAL = ROOT / "data" / "eval"
PROMPTS = ROOT / "src" / "medigraph" / "prompts"


def test_lock_matches_the_prompt_files() -> None:
    lock = prompting.verify_lock()
    assert set(lock["files"]) == set(prompting.LOCKED_FILES) and lock["data_label"] == "synthetic"
    assert (PROMPTS / prompting.LOCK_NAME).read_text(encoding="utf-8") == prompting.lock_text()


def test_lock_refuses_a_changed_prompt(tmp_path) -> None:
    d = tmp_path / "prompts"
    shutil.copytree(PROMPTS, d)
    prompting.verify_lock(d)
    (d / "answer.txt").write_text((d / "answer.txt").read_text() + "\nmore", encoding="utf-8")
    with pytest.raises(prompting.PromptLockError, match=r"answer\.txt"):
        prompting.verify_lock(d)
    with pytest.raises(prompting.PromptLockError):
        rag.RAG({}, llm.LLM(llm.FakeBackend()), prompt_dir=d)


def test_run_config_is_the_planned_one() -> None:
    cfg = prompting.run_config()
    assert cfg["data_label"] == "synthetic" and cfg["temperature"] == 0 and cfg["seed"] == 16
    s = cfg["systems"]
    assert s["nl2cypher"]["num_ctx"] == s["rag"]["num_ctx"] == 16384  # one num_ctx, no reload (D22)
    assert (
        s["nl2cypher"]["num_predict"] == 512 and s["rag"]["num_predict"] == s["longctx"]["num_predict"] == 256
    )
    assert s["longctx"]["num_ctx"] in (65536, 32768)  # 32768 only if the 4 h rule fired
    assert (s["rag"]["bm25_k1"], s["rag"]["bm25_b"], s["rag"]["chunk_lines"], s["rag"]["top_k"]) == (
        1.2,
        0.75,
        20,
        8,
    )
    assert s["nl2cypher"]["query_timeout_s"] == 10 and s["nl2cypher"]["repair_rounds"] == 1
    assert 1.0 < cfg["chars_per_token"] < 5.0 and cfg["headroom"] == 0.1
    assert cfg["llm"].startswith("ollama:") and len(cfg["model_digest"]) == 64


# ---- the few-shot set ----------------------------------------------------------------------------
def test_fewshot_examples_are_dev_questions_with_dev_gold() -> None:
    examples = prompting.fewshot()
    assert len(examples) == 4
    dev_q = {q["qid"]: q for q in runner.load_questions(EVAL, "v1", "dev")}
    dev_a = runner.load_answers(EVAL, "v1", "dev")
    assert {ex["template"] for ex in examples} == {"D1", "D2", "D4"}  # 3 dev templates only
    for ex in examples:
        q = dev_q[ex["qid"]]
        assert q["split"] == "dev" and q["template"] == ex["template"]
        assert ex["question"] == q["text"] and ex["patient"] == q["patient"]
        assert sorted(normalize(ex["answer"]).items) == sorted(dev_a[ex["qid"]]["gold"]), ex["qid"]


def test_fewshot_excerpts_are_lines_of_the_render() -> None:
    records = render_cohort([ROOT / "data" / "cohort"])
    for ex in prompting.fewshot():
        lines = set(records[ex["patient"]].lines())
        assert ex["excerpt"] and all(line in lines for line in ex["excerpt"]), ex["qid"]
        for code in ex["answer"]:  # every answer code is shown in the excerpt
            assert any(f" {code} " in line for line in ex["excerpt"]), (ex["qid"], code)


def test_fewshot_pairs_are_disjoint_from_test_questions() -> None:
    test = runner.load_questions(EVAL, "v1", "test")
    dev = {q["qid"]: q for q in runner.load_questions(EVAL, "v1", "dev")}
    test_pairs = {(q["patient"], json.dumps(q["params"], sort_keys=True)) for q in test}
    for ex in prompting.fewshot():
        q = dev[ex["qid"]]
        assert (q["patient"], json.dumps(q["params"], sort_keys=True)) not in test_pairs
        assert ex["template"] not in {q["template"] for q in test}


# ---- leakage -------------------------------------------------------------------------------------
def _test_templates() -> list[str]:
    test = runner.load_questions(EVAL, "v1", "test")
    return sorted({q["template"] for q in test} | {t for t in TEMPLATES if t[0] in "TR"})


def _rendered_prompts(cohort_graph) -> list[str]:
    """Every prompt text the systems build, for a dev question (the system prompts are question-free)."""
    from medigraph.neo4j_io import schema_from_graph

    records = render_cohort([ROOT / "data" / "cohort"])
    ex = prompting.fewshot()[0]
    out = []
    nl = NL2Cypher(schema_from_graph(cohort_graph), None, llm.LLM(llm.FakeBackend()))
    out.append(nl.system)
    for cls in (rag.RAG, longctx.LongContext):
        s, u, _ = cls(records, llm.LLM(llm.FakeBackend())).prompt(ex["patient"], ex["question"])
        out += [s, u]
    return out


def test_no_test_question_wording_or_canonical_cypher_in_any_prompt(cohort) -> None:
    files = [(PROMPTS / name).read_text(encoding="utf-8") for name in prompting.LOCKED_FILES]
    texts = files + _rendered_prompts(cohort.graph)
    test = runner.load_questions(EVAL, "v1", "test")
    for t in texts:
        for q in test:
            assert q["text"] not in t, q["qid"]
    for tid in _test_templates():
        tpl = TEMPLATES[tid]
        head = tpl.wording.split("{")[0].strip()  # the fixed opening words of the test wording
        canonical_lines = [x.strip() for x in tpl.cypher.splitlines() if len(x.strip()) > 25]
        for t in texts:
            assert head not in t, (tid, head)
            assert tpl.cypher not in t, tid
            for line in canonical_lines:
                assert line not in t, (tid, line)


def test_system_prompts_are_shared_by_every_question() -> None:
    """The question goes last, in the user message: the system prompt is one prefix for the whole run."""
    records = render_cohort([ROOT / "data" / "cohort"])
    sys_rag = rag.RAG(records, llm.LLM(llm.FakeBackend()))
    pid = next(iter(records))
    s1, _, _ = sys_rag.prompt(pid, "Which vaccines were given?")
    s2, _, _ = sys_rag.prompt(pid, "Which procedures were done?")
    assert s1 == s2 == common.system_prompt()
