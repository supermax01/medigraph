"""What the two baselines share: the answer prompt, its 4 dev examples, the answer parser, the character
budget, and the system class around them (D20, D22).

Both baselines send one request per question: the shared system prompt (instructions and the same 4
few-shot examples NL→Cypher gets, here as answer lists with the record lines behind them), then the
context (retrieved chunks for RAG, the whole record for long context) and the question last. Ollama's
``format`` is a JSON-schema list of strings, and :func:`parse_answer` still accepts code fences,
``{"answer": [...]}`` and trailing prose. A reply that cannot be read as a list scores 0.

Prompts are budgeted in characters: ``(num_ctx - num_predict) * chars_per_token * (1 - headroom)``, with
the ratio calibrated on the dev smoke runs and frozen in ``run_config.json``. The room left for the
context reserves a fixed :data:`QUESTION_ALLOWANCE` for the question (or the question's length, if it is
longer), so what is cut does not depend on the question's length, and all questions about one patient
see the same context (long context: the same record, so one shared prompt prefix).

Ollama truncates an over-long prompt silently. The budget is meant to decide what is cut, and the row
says so (``truncated``), but the budget rests on a ratio measured on 12 smoke calls. So every row also
checks the server's own prompt token count: when ``prompt_tokens + num_predict`` reaches ``num_ctx``,
the server may have cut the prompt; the row is flagged ``prompt_overflow`` and metrics count it as
truncated. Ollama 0.40.17 reports the whole prompt in ``prompt_eval_count`` (a reused prefix
included), and when it cuts a prompt it cuts it to ``num_ctx``, so its count then reaches ``num_ctx``:
that test is the one that can see a cut. A prompt with fewer characters per token than the frozen
ratio only used more of the budget's headroom than calibrated; it is recorded as
``denser_than_calibrated`` and is not a sign of a cut (a cut lowers the count, which raises the ratio).
The code frozen before the runs also flagged such prompts as ``prompt_overflow``; scoring recomputes
the flag from the recorded token count (:func:`medigraph.eval.llm_metrics.baseline_metrics`), so the
stored flag of the committed runs is not used (docs/runs.md, Deviations). All data is synthetic.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .. import llm as llm_mod
from .. import prompting
from ..eval.systems import SystemAnswer
from .render import Record, render_cohort

ANSWER_FORMAT: dict[str, Any] = {"type": "array", "items": {"type": "string"}}
_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
REPLY_KEEP = 2000  # characters of the raw reply kept in a prediction row
QUESTION_ALLOWANCE = 500  # prompt characters reserved for the question (suite v1's longest has 239)


def budget_chars(num_ctx: int, num_predict: int, chars_per_token: float, headroom: float) -> int:
    """How many prompt characters fit: the context minus the reply, at the calibrated ratio, less headroom."""
    return int((num_ctx - num_predict) * chars_per_token * (1.0 - headroom))


def prompt_overflow(prompt_tokens: int, num_predict: int, num_ctx: int) -> bool:
    """Whether the server's prompt token count and the reply reach ``num_ctx``: the only count at which
    Ollama cuts a prompt (it cuts to ``num_ctx`` and then reports about ``num_ctx`` tokens)."""
    return prompt_tokens + num_predict >= num_ctx


def parse_answer(text: str) -> tuple[list[str], str | None]:
    """The answer items of a reply, and an error string when it holds no JSON list."""
    t = text.strip()
    m = _FENCE.search(t)
    if m:
        t = m.group(1).strip()
    value: Any = None
    try:
        value = json.loads(t)
    except json.JSONDecodeError:
        dec = json.JSONDecoder()
        for i, ch in enumerate(t):
            if ch in "[{":
                try:
                    value, _ = dec.raw_decode(t[i:])
                    break
                except json.JSONDecodeError:
                    continue
    if isinstance(value, dict):
        value = next(
            (value[k] for k in ("answer", "answers", "codes") if isinstance(value.get(k), list)), None
        )
    if not isinstance(value, list):
        return [], "no JSON list in the reply"
    out: list[str] = []
    for x in value:
        if isinstance(x, str) and x.strip() and x.strip() not in out:
            out.append(x.strip())
    return out, None


ANSWER_FILE = "answer.txt"
FEWSHOT_FILE = "fewshot_v1.json"


def format_examples(
    prompt_dir: Path | None = None, *, answer_file: str = ANSWER_FILE, fewshot_file: str = FEWSHOT_FILE
) -> str:
    tmpl = prompting.sections(answer_file, prompt_dir)["EXAMPLE"]
    return "\n\n".join(
        prompting.fill(
            tmpl,
            question=ex["question"],
            excerpt="\n".join(ex["excerpt"]),
            answer=json.dumps(ex["answer"]),
        )
        for ex in prompting.fewshot(prompt_dir, fewshot_file)
    )


def system_prompt(
    prompt_dir: Path | None = None, *, answer_file: str = ANSWER_FILE, fewshot_file: str = FEWSHOT_FILE
) -> str:
    s = prompting.sections(answer_file, prompt_dir)
    examples = format_examples(prompt_dir, answer_file=answer_file, fewshot_file=fewshot_file)
    return prompting.fill(s["SYSTEM"], examples=examples)


def user_prompt(
    kind: str,
    context: Sequence[str],
    question: str,
    prompt_dir: Path | None = None,
    *,
    answer_file: str = ANSWER_FILE,
) -> str:
    s = prompting.sections(answer_file, prompt_dir)
    note = s["RAG_CONTEXT" if kind == "rag" else "LONGCTX_CONTEXT"]
    return prompting.fill(s["USER"], context_note=note, context="\n".join(context), question=question)


def records_sha256(records: Mapping[str, Record]) -> str:
    h = hashlib.sha256()
    for pid in sorted(records):
        h.update(records[pid].text().encode("utf-8"))
    return h.hexdigest()


class Baseline:
    """A baseline system: the patient's rendered record, a context strategy, one LLM call per question."""

    name = "baseline"
    kind = "baseline"
    order_by_patient = True  # questions grouped by patient, so the prompt prefix is reused
    answer_file = ANSWER_FILE  # the answer prompt and few-shot set (the post-hoc names variant swaps them)
    fewshot_file = FEWSHOT_FILE

    def __init__(
        self,
        records: Mapping[str, Record],
        llm: llm_mod.LLM,
        *,
        graph_sha256: str | None = None,
        prompt_dir: Path | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> None:
        self.records = records
        self.llm = llm
        self.prompt_dir = prompt_dir
        self.lock_sha = prompting.checked_lock_sha256(prompt_dir)
        self.config = dict(config or prompting.run_config(prompt_dir))
        self.opts = dict(self.config["systems"][self.name])
        self.system = system_prompt(
            self.answer_dir(), answer_file=self.answer_file, fewshot_file=self.fewshot_file
        )
        self.budget = budget_chars(
            self.opts["num_ctx"],
            self.opts["num_predict"],
            self.config["chars_per_token"],
            self.config["headroom"],
        )
        self._graph_sha = graph_sha256
        self._records_sha = records_sha256(records)
        self._info = llm.info()
        prompting.check_frozen_model(self.config, self._info)

    # -- construction from a run ------------------------------------------------------------------
    @classmethod
    def from_context(cls, ctx: Any) -> Baseline:
        records = render_cohort(ctx.cohort)
        if getattr(ctx, "notes_required", False) and not any(
            e.note for r in records.values() for e in r.entries
        ):
            from ..eval.systems import NOTES_HINT, NotesMissing

            inputs = " ".join(map(str, ctx.cohort))
            raise NotesMissing(
                f"these questions need the injected notes, but the records of {inputs} hold none: "
                f"{NOTES_HINT}"
            )
        llm = llm_mod.from_env(
            ctx.options.get("llm"),
            default=prompting.run_config()["llm"],
            backend_flag=ctx.options.get("backend"),
            cache_dir=getattr(ctx, "run_dir", None),
        )
        graph_sha = ctx.graph().content_sha256() if ctx.graph_path is not None else None
        return cls(records, llm, graph_sha256=graph_sha)

    def answer_dir(self) -> Path | None:
        """Where the answer prompt and few-shot files are (the frozen prompt folder by default)."""
        return self.prompt_dir

    def user_prompt(self, context: Sequence[str], question: str) -> str:
        return user_prompt(self.name, context, question, self.answer_dir(), answer_file=self.answer_file)

    # -- what each baseline decides ---------------------------------------------------------------
    def context(self, record: Record, question: str, room: int) -> tuple[list[str], dict[str, Any]]:
        raise NotImplementedError

    # -- the system interface ---------------------------------------------------------------------
    def graph_sha256(self) -> str | None:
        return self._graph_sha

    def describe(self) -> dict[str, Any]:
        return {
            **prompting.model_fields(self._info),
            "num_ctx": self.opts["num_ctx"],
            "num_predict": self.opts["num_predict"],
            "temperature": self.config["temperature"],
            "seed": self.config["seed"],
            "options": {k: v for k, v in sorted(self.opts.items())},
            "chars_per_token": self.config["chars_per_token"],
            "headroom": self.config["headroom"],
            "budget_chars": self.budget,
            "question_allowance_chars": QUESTION_ALLOWANCE,
            "prompts_lock_sha256": self.lock_sha,
            "records_sha256": self._records_sha,
            "reads": "raw FHIR bundles (baselines/render.py), not the graph",
        }

    def row_fields(self) -> dict[str, Any]:
        return {
            "model_digest": self._info.get("digest"),
            "graph_sha256": self._graph_sha,
            "locks": {prompting.LOCK_NAME: self.lock_sha},
        }

    def room(self, record: Record, question: str) -> int:
        """Characters left for the context: the budget less the system prompt, the user prompt's fixed
        text and the record header, and the question allowance (or the question, if it is longer)."""
        fixed = len(self.system) + len(self.user_prompt([record.header], ""))
        return self.budget - fixed - max(QUESTION_ALLOWANCE, len(question))

    def prompt(self, patient: str, question: str) -> tuple[str, str, dict[str, Any]]:
        record = self.records.get(patient)
        if record is None:
            raise KeyError(f"no record for {patient}")
        lines, info = self.context(record, question, self.room(record, question))
        user = self.user_prompt([record.header, *lines], question)
        info["prompt_chars"] = len(self.system) + len(user)
        info["budget_chars"] = self.budget
        if len(question) > QUESTION_ALLOWANCE:
            info["question_over_allowance"] = True  # this question's context may differ from its patient's
        if info["prompt_chars"] > self.budget:
            raise ValueError(f"prompt of {info['prompt_chars']} characters exceeds the budget {self.budget}")
        return self.system, user, info

    def prompt_check(self, prompt_chars: int, prompt_tokens: int | None) -> dict[str, Any]:
        """The server's prompt token count against ``num_ctx`` and the frozen characters-per-token ratio.

        ``prompt_overflow`` is True when the prompt and the reply do not fit ``num_ctx`` by the server's
        count (so Ollama may have cut the prompt); None when the backend reports no token count.
        ``denser_than_calibrated`` (informational, never counted as truncation) is True when the prompt
        has fewer characters per token than the budget assumes: it fit, with less headroom than planned.
        """
        if not prompt_tokens:
            return {"prompt_overflow": None, "chars_per_token_seen": None, "denser_than_calibrated": None}
        seen = prompt_chars / prompt_tokens
        return {
            "prompt_overflow": prompt_overflow(prompt_tokens, self.opts["num_predict"], self.opts["num_ctx"]),
            "chars_per_token_seen": round(seen, 4),
            "denser_than_calibrated": seen < self.config["chars_per_token"],
        }

    def answer(self, question: Mapping[str, str]) -> SystemAnswer:
        system, user, info = self.prompt(question["patient"], question["text"])
        comp = self.llm.complete(
            system,
            user,
            max_tokens=self.opts["num_predict"],
            num_ctx=self.opts["num_ctx"],
            temperature=self.config["temperature"],
            seed=self.config["seed"],
            format=ANSWER_FORMAT,
        )
        items, err = parse_answer(comp.text)
        info.update(
            llm=[comp.summary(len(system) + len(user))],
            parse_error=err,
            reply=comp.text[:REPLY_KEEP],
            reply_truncated=comp.truncated,
            **self.prompt_check(len(system) + len(user), comp.prompt_tokens),
        )
        return SystemAnswer(items, info)

    def close(self) -> None:
        pass
