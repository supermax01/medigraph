"""The long-context baseline: the patient's whole rendered record in the prompt, the question last.

The system prompt and the record come first and the question last, so questions about the same
patient share a prompt prefix that Ollama can reuse. ``num_ctx`` is 65536 (``run_config.json``). When
the record does not fit the character budget, its **oldest** entries are dropped until it does (a note
is dropped whole), and the row is flagged ``truncated`` with the number of lines dropped. The room
for the record reserves a fixed allowance for the question (``common.QUESTION_ALLOWANCE``), so the cut,
and with it the shared prefix, is the same for every question about a patient (a question longer
than the allowance, none in suite v1, would get its own cut). Whether a question's prompt is
truncated is known before any model call (:meth:`LongContext.plan`; the runner records it for every
question), so metrics report F1 on all untruncated questions, failed and unanswered ones included.
Dropping the oldest lines works against this baseline (old diagnoses can matter); patient-restricted
context and the compact render work for it.

All data is synthetic.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .common import Baseline
from .render import Record


def newest_that_fit(record: Record, room: int) -> tuple[list[str], int]:
    """The record body's lines with the oldest entries dropped until they fit ``room`` characters
    (one newline per line); returns the lines and how many lines were dropped."""
    entries = list(record.entries)
    sizes = [sum(len(line) + 1 for line in e.lines) for e in entries]
    total = sum(sizes)
    start = 0
    while start < len(entries) and total > room:
        total -= sizes[start]
        start += 1
    kept = [line for e in entries[start:] for line in e.lines]
    dropped = sum(len(e.lines) for e in entries[:start])
    return kept, dropped


class LongContext(Baseline):
    name = "longctx"
    kind = "baseline"

    def context(self, record: Record, question: str, room: int) -> tuple[list[str], dict[str, Any]]:
        lines, dropped = newest_that_fit(record, room)
        info = {
            "lines_total": sum(len(e.lines) for e in record.entries),
            "lines_dropped": dropped,
            "truncated": dropped > 0,
        }
        return lines, info

    def plan(self, question: Mapping[str, str]) -> dict[str, Any]:
        """Whether the question's prompt is truncated, from the prompt build alone (no model call)."""
        _, _, info = self.prompt(question["patient"], question["text"])
        return {"truncated": info["truncated"], "lines_dropped": info["lines_dropped"]}
