"""Note metrics (docs/eval-spec.md N5-N8): injected note seeds vs the Mentions of a graph built with notes.

Gold is the injector's seeds, checked against the raw notes by ``medigraph.gold.notes`` (never the graph).
A seed is *found* by a mention in the same note that refers to the seed's concept (``system_uri|code``)
and whose character span overlaps the seed's span. All note text is templated and synthetic, so these
numbers are largely set by design and say nothing about real notes.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any

from ..gold.notes import BUCKETS, NoteGold
from ..graph import Graph, Kind

DATA_LABEL = "synthetic"
ABOUT = (
    "Note metrics on medigraph's injected synthetic notes. All data is synthetic (Synthea plus injected "
    "note facts); nothing here is clinically validated. Note-only facts and their wording were generated "
    "by us; recall largely reflects the held-out share by design; numbers are an upper bound. The note "
    "text is templated (fixed sentence frames and filler), and the extractor's lexicon was built from the "
    "injector's own vocabulary file (minus its held-out forms), so these values are largely set by design "
    "and say nothing about real notes."
)
DETECTION_LABEL = (
    "design check: on templated text the overall value roughly equals the share of non-held-out forms"
)
NEGATED_DETECTION_LABEL = "detection of negated seeds (a mention found)"
NEGATION_ACCURACY_LABEL = (
    "negation accuracy (negated = true among the detected ones); a missed concept is not counted as "
    "correct; 1 by construction, because every fixed negated sentence frame is tested to read as negated "
    "with each display and synonym form"
)
PRECISION_LABEL = "near 1 by construction, because filler is tested to give no hits"


@dataclass(frozen=True)
class MentionView:
    id: str
    note: str
    concept: str  # system_uri|code
    start: int
    end: int
    negated: bool


def mentions(g: Graph) -> dict[str, list[MentionView]]:
    """Mentions by note id, one view per (Mention, Concept), read through their extracted MENTIONED_IN and
    REFERS_TO edges. Negation is read from the REFERS_TO edge (the node's flag only if the edge has none),
    so each concept a mention refers to is scored with its own assertion."""
    out: dict[str, list[MentionView]] = {}
    for n in sorted(g.nodes_by_label("Mention"), key=lambda n: n.id):
        notes = [e.dst for e in g.out_edges(n.id, "MENTIONED_IN") if e.provenance.kind is Kind.EXTRACTED]
        for e in g.out_edges(n.id, "REFERS_TO"):
            c = g.node(e.dst)
            if e.provenance.kind is not Kind.EXTRACTED or c.label != "Concept":
                continue
            key = f"{c.props.get('system_uri')}|{c.props.get('code')}"
            negated = bool(e.props.get("negated", n.props.get("negated")))
            for note in notes:
                out.setdefault(note, []).append(
                    MentionView(n.id, note, key, int(n.props["start"]), int(n.props["end"]), negated)
                )
    return out


def _rate(matched: int, total: int) -> dict[str, Any]:
    return {"matched": matched, "total": total, "value": matched / total if total else None}


def _overlap(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def note_metrics(gold: NoteGold, g: Graph, *, inputs: dict[str, Any] | None = None) -> dict[str, Any]:
    """What ``medigraph eval structural --notes`` adds as ``notes`` to ``results/structural/metrics.json``."""
    by_note = mentions(g)

    def matches(seed: dict[str, Any]) -> list[MentionView]:
        span = (seed["span"][0], seed["span"][1])
        return [
            m for m in by_note.get(seed["note"], [])
            if m.concept == seed["concept"] and _overlap(span, (m.start, m.end))
        ]  # fmt: skip

    # A present seed is found when it has matching mentions and none of them is negated, which mirrors
    # negation accuracy on the negated side; one also matched by a negated mention is a miss, counted apart.
    found: Counter[str] = Counter()  # present seeds whose matching mentions are all non-negated, by bucket
    present: Counter[str] = Counter()
    found_but_negated = 0  # present seeds matched only by negated mentions
    contradictory = 0  # present seeds matched by negated and non-negated mentions
    neg_total: Counter[str] = Counter()
    neg_found: Counter[str] = Counter()
    neg_correct = 0
    for s in gold.seeds:
        ms = matches(s)
        if s["assertion"] == "present":
            present[s["bucket"]] += 1
            if ms and not any(m.negated for m in ms):
                found[s["bucket"]] += 1
            elif ms and all(m.negated for m in ms):
                found_but_negated += 1
            elif ms:
                contradictory += 1
        else:
            neg_total[s["bucket"]] += 1
            if ms:
                neg_found[s["bucket"]] += 1
                neg_correct += all(m.negated for m in ms)

    # mention precision on injected notes: a mention is correct when a seed of its note has its concept
    # and an overlapping span; "with assertion" also needs negated to equal the seed's assertion
    seeds_by_note: dict[str, list[dict[str, Any]]] = {}
    for s in gold.seeds:
        seeds_by_note.setdefault(s["note"], []).append(s)
    n_mentions = correct = correct_assertion = 0
    for note in gold.notes:
        for m in by_note.get(note, []):
            n_mentions += 1
            hit = [
                s for s in seeds_by_note.get(note, [])
                if s["concept"] == m.concept and _overlap((s["span"][0], s["span"][1]), (m.start, m.end))
            ]  # fmt: skip
            correct += bool(hit)
            correct_assertion += any((s["assertion"] == "negated") == m.negated for s in hit)
    stats = g.stats()
    n_present = sum(present.values())
    return {
        "data_label": DATA_LABEL,
        "about": ABOUT,
        "graph_sha256": g.content_sha256(),
        "graph": {"nodes": stats["nodes"], "edges": stats["edges"]},
        "graph_notes": g.meta.get("notes"),
        "inputs": inputs or {},
        "gold": gold.summary(),
        "note_only_detection": {
            "label": DETECTION_LABEL,
            "definition": "present seeds with at least one Mention in that note, referring to the seed "
            "code, with an overlapping span, and none of those Mentions negated",
            "overall": _rate(sum(found.values()), n_present),
            "by_bucket": {b: _rate(found[b], present[b]) for b in BUCKETS},
            "share_of_present_seeds_not_held_out": (
                (n_present - present["held_out"]) / n_present if n_present else None
            ),
            "present_seeds_found_only_as_negated": found_but_negated,
            "present_seeds_with_contradictory_mentions": contradictory,
        },
        "negation": {
            "detection": {
                "label": NEGATED_DETECTION_LABEL,
                "overall": _rate(sum(neg_found.values()), sum(neg_total.values())),
                "by_bucket": {b: _rate(neg_found[b], neg_total[b]) for b in BUCKETS},
            },
            "accuracy": {"label": NEGATION_ACCURACY_LABEL, **_rate(neg_correct, sum(neg_found.values()))},
        },
        "mention_precision": {
            "label": PRECISION_LABEL,
            "definition": "Mentions in injected notes that overlap a seed of that note with the same code, "
            "whatever their negation flag; with_assertion also needs the flag to equal the seed's assertion",
            **_rate(correct, n_mentions),
            "with_assertion": _rate(correct_assertion, n_mentions),
        },
        "synthea_notes": "not measured (Synthea's template notes are not extracted by default)",
    }
