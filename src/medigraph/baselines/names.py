"""Post-hoc name-answering baselines ``rag-names`` and ``longctx-names`` (added 2026-12-11, after the frozen
test-split runs; docs/runs.md, "Post-hoc measures").

Why: suite v2 is scored as codes, and the injected notes the baselines read hold no codes, so the frozen
RAG and long-context runs could score on v2 only by recalling exact SNOMED CT / RxNorm codes. These
variants answer with concept **names** instead, and are scored by name on the gold side
(``medigraph.eval.posthoc.score_names``).

Everything else is the frozen baseline: the same model, digest, ``num_ctx``, ``num_predict``, options,
character budget, render, retrieval (BM25, chunks, top 8) or truncation rule, ``format`` schema and
parser (the reply is still a JSON list of strings). Only the answer prompt and its few-shot answers
differ: ``prompts/posthoc/answer_names.txt`` and ``fewshot_names_v1.json`` (the same 4 dev examples, with
each answer given as the display name of its code), frozen in ``PROMPTS_posthoc.lock``. A system checks
both ``PROMPTS.lock`` and ``PROMPTS_posthoc.lock`` when it starts, and every row records both. The
budget is computed on these prompts, so where the system prompt's length differs from the frozen one,
the room for the record differs by as much. They run on suite v2 only (``medigraph.eval.systems``).
All data is synthetic.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .. import llm as llm_mod
from .. import prompting
from .longctx import LongContext
from .rag import RAG
from .render import Record

ANSWER_FORMAT_NAMES = "names"


class NamesMixin:
    """Swaps the frozen answer prompt for the post-hoc names prompt; everything else is inherited."""

    answer_file = "answer_names.txt"
    fewshot_file = "fewshot_names_v1.json"

    def __init__(
        self,
        records: Mapping[str, Record],
        llm: llm_mod.LLM,
        *,
        graph_sha256: str | None = None,
        prompt_dir: Path | None = None,
        config: Mapping[str, Any] | None = None,
        posthoc_dir: Path | None = None,
    ) -> None:
        self.posthoc_dir = posthoc_dir
        self.posthoc_lock_sha = prompting.checked_posthoc_lock_sha256(posthoc_dir, prompt_dir)
        super().__init__(records, llm, graph_sha256=graph_sha256, prompt_dir=prompt_dir, config=config)  # type: ignore[call-arg]

    def answer_dir(self) -> Path | None:
        return prompting.POSTHOC_DIR if self.posthoc_dir is None else self.posthoc_dir

    def describe(self) -> dict[str, Any]:
        out = dict(super().describe())  # type: ignore[misc]
        out["answer_format"] = ANSWER_FORMAT_NAMES
        out["posthoc_prompts_lock_sha256"] = self.posthoc_lock_sha
        return out

    def row_fields(self) -> dict[str, Any]:
        out = dict(super().row_fields())  # type: ignore[misc]
        out["locks"] = {**out["locks"], prompting.POSTHOC_LOCK_NAME: self.posthoc_lock_sha}
        return out


class RAGNames(NamesMixin, RAG):
    """The RAG baseline (``rag``'s retrieval and options) answering with names."""


class LongContextNames(NamesMixin, LongContext):
    """The long-context baseline (``longctx``'s truncation and options) answering with names."""
