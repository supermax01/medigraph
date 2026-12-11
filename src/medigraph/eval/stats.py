"""Scores for the question suite: set-F1 per question, macro and micro F1, exact match, and bootstrap CIs.

* Per question: set-F1 of the predicted and gold code sets. An empty answer, an error, a timeout or an
  unanswered question scores 0.
* Headline: macro F1 (the mean per-question F1) on the discriminative questions (D26), with a 95%
  **cluster bootstrap** CI that resamples patients (D24: 10,000 resamples, seed 1603). The iid
  bootstrap CI (resampling questions) is reported next to it.
* Paired differences between two systems resample the same patients for both.

Pure standard library; all data this repo scores is synthetic.
"""

from __future__ import annotations

import random
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

RESAMPLES = 10_000
SEED = 1603


@dataclass(frozen=True)
class Score:
    tp: int
    fp: int
    fn: int

    @property
    def precision(self) -> float:
        return self.tp / (self.tp + self.fp) if self.tp + self.fp else 0.0

    @property
    def recall(self) -> float:
        return self.tp / (self.tp + self.fn) if self.tp + self.fn else 0.0

    @property
    def f1(self) -> float:
        """2PR / (P + R), computed as 2tp / (2tp + fp + fn) so that, say, 3 of 4 is exactly 0.75."""
        return 2 * self.tp / (2 * self.tp + self.fp + self.fn) if self.tp else 0.0

    @property
    def exact(self) -> bool:
        return self.fp == 0 and self.fn == 0 and self.tp > 0


def set_score(predicted: Iterable[str], gold: Iterable[str]) -> Score:
    p, g = set(predicted), set(gold)
    return Score(len(p & g), len(p - g), len(g - p))


def set_f1(predicted: Iterable[str], gold: Iterable[str]) -> float:
    return set_score(predicted, gold).f1


def macro(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def micro(scores: Sequence[Score]) -> float | None:
    if not scores:
        return None
    return Score(sum(s.tp for s in scores), sum(s.fp for s in scores), sum(s.fn for s in scores)).f1


def _percentile(sorted_values: Sequence[float], q: float) -> float:
    """Linear-interpolation percentile of an already sorted list (q in [0, 1])."""
    if not sorted_values:
        raise ValueError("no values")
    pos = q * (len(sorted_values) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def _ci(values: list[float]) -> list[float]:
    values.sort()
    return [round(_percentile(values, 0.025), 6), round(_percentile(values, 0.975), 6)]


def cluster_bootstrap(
    rows: Sequence[tuple[str, float]], *, resamples: int = RESAMPLES, seed: int = SEED
) -> list[float] | None:
    """95% CI of the macro mean of (cluster, value) rows, resampling clusters with replacement."""
    if not rows:
        return None
    by: dict[str, list[float]] = defaultdict(list)
    for cluster, v in rows:
        by[cluster].append(v)
    clusters = sorted(by)
    sums = [sum(by[c]) for c in clusters]
    counts = [len(by[c]) for c in clusters]
    rng = random.Random(seed)
    k = len(clusters)
    means = []
    for _ in range(resamples):
        s = n = 0.0
        for _ in range(k):
            i = rng.randrange(k)
            s += sums[i]
            n += counts[i]
        means.append(s / n)
    return _ci(means)


def iid_bootstrap(
    values: Sequence[float], *, resamples: int = RESAMPLES, seed: int = SEED
) -> list[float] | None:
    if not values:
        return None
    rng = random.Random(seed)
    k = len(values)
    return _ci([sum(values[rng.randrange(k)] for _ in range(k)) / k for _ in range(resamples)])


def paired_cluster_bootstrap(
    rows: Sequence[tuple[str, float, float]], *, resamples: int = RESAMPLES, seed: int = SEED
) -> dict[str, Any] | None:
    """Mean difference (a - b) over (cluster, a, b) rows, with a 95% CI that resamples clusters."""
    if not rows:
        return None
    by: dict[str, list[float]] = defaultdict(list)
    for cluster, a, b in rows:
        by[cluster].append(a - b)
    diff = sum(d for ds in by.values() for d in ds) / len(rows)
    return {
        "mean_difference": round(diff, 6),
        "ci95_cluster": cluster_bootstrap(
            [(c, d) for c, ds in by.items() for d in ds], resamples=resamples, seed=seed
        ),
        "n": len(rows),
        "clusters": len(by),
    }


def summary(
    rows: Sequence[dict[str, Any]], *, resamples: int = RESAMPLES, seed: int = SEED
) -> dict[str, Any]:
    """Macro F1 with both CIs over per-question rows that carry ``patient`` and ``f1``."""
    values = [r["f1"] for r in rows]
    value = macro(values)
    return {
        "value": round(value, 6) if value is not None else None,
        "ci95_cluster": cluster_bootstrap(
            [(r["patient"], r["f1"]) for r in rows], resamples=resamples, seed=seed
        ),
        "ci95_iid": iid_bootstrap(values, resamples=resamples, seed=seed),
        "n": len(rows),
        "clusters": len({r["patient"] for r in rows}),
    }
