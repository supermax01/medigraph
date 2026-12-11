"""Note mentions into the graph: ``Mention`` nodes with ``MENTIONED_IN`` and ``REFERS_TO`` edges.

``add_mentions(g, extractor)`` runs an extractor over the text of ``Note`` nodes and adds, per hit span:

* a node ``Mention/<note id>#<start>-<end>`` with props ``text``, ``start``, ``end``, ``negated`` and
  ``extractor``;
* ``MENTIONED_IN`` Mention -> Note and ``REFERS_TO`` Mention -> Concept (the edge also carries ``negated``),
  both ``Kind.EXTRACTED``, with the note span ``<note id>#<start>-<end>`` as provenance source and the
  extractor's name as rule.

Hits on the same span (only an adapter gives them) share that one Mention: a repeated concept is kept
once, each other concept gets its own ``REFERS_TO`` edge, and hits that disagree on negation are refused
(``GraphError``), so a Mention's ``negated`` always equals that of its ``REFERS_TO`` edges and the
``mentions`` count always equals the number of Mention nodes.

A negated mention stays a ``Mention {negated: true}``; nothing here turns a mention into a positive fact
(no patient-level or event-level edge is ever added). By default only notes tagged
``injected-note-fact`` are read: Synthea's template notes restate the structured record, so they are
counted but not extracted unless ``synthea_notes=True`` (``--extract-synthea-notes``).
"""

from __future__ import annotations

from typing import Any

from ..fhir import SYSTEMS, concept_id
from ..graph import Graph, GraphError, Kind, Node, Provenance
from .extract import Extractor, Hit

INJECTED_TAG = "https://github.com/supermax01/medigraph/synthetic|injected-note-fact"
NOTE_LABEL = "Note"
MENTION_LABEL = "Mention"
TEXT_PATH = "DocumentReference.content.attachment.data"


def is_injected(note: Node) -> bool:
    return INJECTED_TAG in (note.props.get("tags") or [])


def count_notes(g: Graph) -> dict[str, int]:
    notes = list(g.nodes_by_label(NOTE_LABEL))
    injected = sum(is_injected(n) for n in notes)
    return {"notes": len(notes), "injected_notes": injected, "other_notes": len(notes) - injected}


def add_mentions(g: Graph, extractor: Extractor | None, *, synthea_notes: bool = False) -> dict[str, Any]:
    """Extract from the eligible notes; returns counts (what ``medigraph build`` stores in ``meta.notes``).

    With ``extractor=None`` (``--extractor none``) nothing is extracted and only notes are counted.
    """
    counts: dict[str, Any] = {
        "extractor": extractor.name if extractor is not None else "none",
        "extract_synthea_notes": synthea_notes,
        **count_notes(g),
        "notes_extracted": 0,
        "notes_without_text": 0,
        "mentions": 0,
        "mentions_negated": 0,
    }
    sha = getattr(extractor, "lexicon_sha256", None)
    if sha:
        counts["lexicon_sha256"] = sha
    if extractor is None:
        return counts
    concepts: set[str] = set()
    for note in sorted(g.nodes_by_label(NOTE_LABEL), key=lambda n: n.id):
        if not (is_injected(note) or synthea_notes):
            continue
        text = note.props.get("text")
        if not isinstance(text, str):
            counts["notes_without_text"] += 1
            continue
        counts["notes_extracted"] += 1
        for (start, end), hits in _hits_by_span(extractor, note.id, text):
            negated = hits[0].negated
            span = f"{note.id}#{start}-{end}"
            mid = f"{MENTION_LABEL}/{span}"
            g.add_node(
                mid,
                MENTION_LABEL,
                text=hits[0].text,
                start=start,
                end=end,
                negated=negated,
                extractor=extractor.name,
            )
            prov = Provenance(Kind.EXTRACTED, span, TEXT_PATH, extractor.name)
            g.add_edge(mid, "MENTIONED_IN", note.id, prov)
            for hit in hits:
                cid = concept_id(hit.system, hit.code)
                g.add_node(
                    cid,
                    "Concept",
                    system=SYSTEMS.get(hit.system, hit.system),
                    system_uri=hit.system,
                    code=hit.code,
                    display=hit.display,
                )
                g.add_edge(mid, "REFERS_TO", cid, prov, negated=negated)
                concepts.add(cid)
            counts["mentions"] += 1
            counts["mentions_negated"] += int(negated)
    counts["concepts"] = len(concepts)
    return counts


def _hits_by_span(extractor: Extractor, note_id: str, text: str) -> list[tuple[tuple[int, int], list[Hit]]]:
    """The extractor's hits on ``text`` grouped by span, in span order: one ``Mention`` per span.

    A Mention has one negation flag, which its ``REFERS_TO`` edges repeat, so hits on one span must agree
    on negation (else ``GraphError``). Hits on one span with the same concept are one hit; hits on one
    span with different concepts give one Mention with a ``REFERS_TO`` edge per concept. The default
    dictionary extractor never gives two hits on one span; an adapter (MedCAT) may.
    """
    by_span: dict[tuple[int, int], dict[tuple[str, str], Hit]] = {}
    for hit in extractor.extract(text):
        if text[hit.start : hit.end] != hit.text:
            raise GraphError(f"{extractor.name}: span {hit.start}-{hit.end} of {note_id} is not {hit.text!r}")
        same_span = by_span.setdefault((hit.start, hit.end), {})
        if any(h.negated != hit.negated for h in same_span.values()):
            raise GraphError(
                f"{extractor.name}: hits on span {hit.start}-{hit.end} of {note_id} disagree on negation; "
                "a Mention has one negation flag"
            )
        same_span.setdefault((hit.system, hit.code), hit)
    return [(span, list(hits.values())) for span, hits in sorted(by_span.items())]
