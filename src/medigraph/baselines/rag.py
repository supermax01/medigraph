"""The chunked-RAG baseline: BM25 over 20-line chunks of the patient's rendered record, top 8 in context.

* Chunks: the record's lines (``render.py``, raw FHIR) in time order, 20 lines per chunk; each injected
  note is a chunk of its own. The record's header line goes into every prompt, not into a chunk.
* Retrieval is limited to the question's patient (in the baseline's favour). Pure-Python BM25 with
  k1 = 1.2 and b = 0.75 (``run_config.json``): ``idf = ln((N - n + 0.5) / (n + 0.5) + 1)``, summed over
  each distinct lower-case alphanumeric token of the question; ties are broken by chunk number.
* The top 8 chunks go into the prompt in record order (oldest first). If they do not fit the character
  budget (``num_ctx`` 16384), the lowest-ranked are left out and the row counts them.

All data is synthetic.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .common import Baseline
from .render import Record

_TOKEN = re.compile(r"[a-z0-9]+")


def tokens(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


@dataclass(frozen=True)
class Chunk:
    id: int
    lines: tuple[str, ...]

    @property
    def chars(self) -> int:
        return sum(len(line) + 1 for line in self.lines)


def chunks(record: Record, size: int = 20) -> list[Chunk]:
    """The record body in chunks of ``size`` lines; each note is its own chunk."""
    out: list[Chunk] = []
    buf: list[str] = []

    def flush() -> None:
        if buf:
            out.append(Chunk(len(out), tuple(buf)))
            buf.clear()

    for e in record.entries:
        if e.note:
            flush()
            out.append(Chunk(len(out), tuple(e.lines)))
            continue
        for line in e.lines:
            buf.append(line)
            if len(buf) == size:
                flush()
    flush()
    return out


class BM25:
    def __init__(self, docs: Sequence[Sequence[str]], *, k1: float = 1.2, b: float = 0.75) -> None:
        self.k1, self.b = k1, b
        self.tf = [Counter(d) for d in docs]
        self.len = [len(d) for d in docs]
        self.avgdl = (sum(self.len) / len(docs)) if docs else 0.0
        df: Counter[str] = Counter()
        for c in self.tf:
            df.update(c.keys())
        n = len(docs)
        self.idf = {t: math.log((n - k + 0.5) / (k + 0.5) + 1.0) for t, k in df.items()}

    def score(self, query: Sequence[str], i: int) -> float:
        tf, dl = self.tf[i], self.len[i]
        s = 0.0
        for t in dict.fromkeys(query):  # each distinct query term once
            f = tf.get(t, 0)
            if f:
                norm = f + self.k1 * (1 - self.b + self.b * dl / self.avgdl) if self.avgdl else f + self.k1
                s += self.idf[t] * f * (self.k1 + 1) / norm
        return s

    def top(self, query: Sequence[str], k: int) -> list[tuple[int, float]]:
        scored = [(i, self.score(query, i)) for i in range(len(self.tf))]
        scored.sort(key=lambda x: (-x[1], x[0]))
        return scored[:k]


class RAG(Baseline):
    name = "rag"
    kind = "baseline"

    def context(self, record: Record, question: str, room: int) -> tuple[list[str], dict[str, Any]]:
        cs = chunks(record, self.opts["chunk_lines"])
        index = BM25([tokens("\n".join(c.lines)) for c in cs], k1=self.opts["bm25_k1"], b=self.opts["bm25_b"])
        ranked = index.top(tokens(question), self.opts["top_k"])
        chosen = list(ranked)
        sep = 1  # the blank line between chunks
        while chosen and sum(cs[i].chars + sep for i, _ in chosen) > room:
            chosen.pop()  # drop the lowest-ranked chunk that does not fit
        lines: list[str] = []
        for i, _ in sorted(chosen):
            lines += ["", *cs[i].lines]
        info = {
            "chunks_total": len(cs),
            "retrieved": [{"chunk": i, "score": round(s, 4)} for i, s in ranked],
            "chunks_used": sorted(i for i, _ in chosen),
            "chunks_dropped_for_budget": len(ranked) - len(chosen),
        }
        return lines, info
