"""The cohort with its injected notes (M5): the graph built with notes, its Mentions, the note metrics,
and the guarantee that the default cohort build (and with it every committed v1 result) did not change.

All data is synthetic (Synthea plus injected note facts).
"""

from __future__ import annotations

import json
import re
from collections import Counter

from medigraph.baselines.render import render_cohort
from medigraph.cli import build
from medigraph.gold.notes import note_gold, read_seeds
from medigraph.gold.raw import read_inputs
from medigraph.graph import Kind
from medigraph.notes.graph_notes import INJECTED_TAG
from tests.conftest import COHORT_DIR, COHORT_GRAPH_SHA256, NOTES_DIR, ROOT, SEEDS

RESULTS = ROOT / "results"


# ---- the default build is untouched ----------------------------------------------------------------
def test_default_cohort_build_keeps_its_hash(cohort) -> None:
    """`medigraph build data/cohort` does not read data/cohort/notes/ and records nothing about notes."""
    assert cohort.graph.content_sha256() == COHORT_GRAPH_SHA256
    built = build([COHORT_DIR])
    assert "notes" not in built.graph.meta
    assert built.notes == {"notes": 1470, "injected_notes": 0, "other_notes": 1470}
    assert built.graph.content_sha256() == COHORT_GRAPH_SHA256


def test_committed_v1_results_record_the_default_graph() -> None:
    files = [RESULTS / "structural" / "metrics.json"]
    files += sorted(RESULTS.glob("*-v1/config.json")) + sorted(RESULTS.glob("*-v1/metrics.json"))
    assert len(files) == 11
    for f in files:
        assert json.loads(f.read_text(encoding="utf-8"))["graph_sha256"] == COHORT_GRAPH_SHA256, f


def test_v1_renders_leave_injected_notes_out_unless_asked() -> None:
    """Suite v1 baselines render data/cohort only; injected notes enter a render only when the notes folder
    is passed (for suite v2)."""
    plain = render_cohort([COHORT_DIR])
    with_notes = render_cohort([COHORT_DIR, NOTES_DIR])
    assert not any("[injected-note-fact]" in r.text() for r in plain.values())
    assert sum(r.text().count("[injected-note-fact]") for r in with_notes.values()) == 75
    for pid, rec in plain.items():  # every line of the plain render is still there, unchanged
        assert not Counter(rec.lines()) - Counter(with_notes[pid].lines()), pid


# ---- the graph with notes --------------------------------------------------------------------------
def test_note_bundles_resolve(cohort_notes) -> None:
    assert cohort_notes.report.unresolved_references == {}
    assert cohort_notes.report.entries_without_resource == 0
    assert cohort_notes.bundles == 27 + 25
    notes = [n for n in cohort_notes.graph.nodes_by_label("Note") if INJECTED_TAG in n.props.get("tags", [])]
    assert len(notes) == 75
    g = cohort_notes.graph
    for n in notes:
        (enc,) = [e.dst for e in g.out_edges(n.id, "DURING")]
        assert g.node(enc).props["effective_start"] == n.props["effective_start"]  # date = encounter start
        assert [e.src for e in g.in_edges(n.id, "HAS_NOTE")] and n.props["description"].startswith(
            "SYNTHETIC"
        )


def test_meta_notes_counts(cohort_notes) -> None:
    meta = cohort_notes.graph.meta["notes"]
    assert meta == cohort_notes.notes
    assert meta["extractor"] == "dict-negex-v1" and meta["extract_synthea_notes"] is False
    assert (meta["injected_notes"], meta["other_notes"], meta["notes_extracted"]) == (75, 1470, 75)
    mentions = list(cohort_notes.graph.nodes_by_label("Mention"))
    assert meta["mentions"] == len(mentions)
    assert meta["mentions_negated"] == sum(m.props["negated"] for m in mentions)


def test_every_extracted_span_slices_to_the_mention_text(cohort_notes) -> None:
    g = cohort_notes.graph
    extracted = [e for e in g.edges if e.provenance.kind is Kind.EXTRACTED]
    assert extracted and {e.type for e in extracted} == {"MENTIONED_IN", "REFERS_TO"}
    for e in extracted:
        m = g.node(e.src)
        assert m.label == "Mention"
        note_id, span = e.provenance.source.rsplit("#", 1)
        start, end = (int(x) for x in span.split("-"))
        assert g.node(note_id).props["text"][start:end] == m.props["text"]
        assert (start, end) == (m.props["start"], m.props["end"]) and m.id == f"Mention/{e.provenance.source}"


def test_mentions_only_in_injected_notes_and_never_positive_facts(cohort_notes) -> None:
    g = cohort_notes.graph
    for m in g.nodes_by_label("Mention"):
        (mi,) = g.out_edges(m.id, "MENTIONED_IN")
        (rt,) = g.out_edges(m.id, "REFERS_TO")
        assert INJECTED_TAG in g.node(mi.dst).props["tags"]
        assert rt.props["negated"] is m.props["negated"]
        assert not g.in_edges(m.id)
    # extraction added only Mention nodes, the Concepts they refer to, and their two edge types
    assert {e.type for e in g.edges if e.provenance.kind is Kind.EXTRACTED} == {"MENTIONED_IN", "REFERS_TO"}


def test_notes_graph_builds_the_same_twice(cohort_notes) -> None:
    assert build([COHORT_DIR, NOTES_DIR]).graph.content_sha256() == cohort_notes.graph.content_sha256()


def test_extract_synthea_notes_opt_in(cohort_notes) -> None:
    g = build([COHORT_DIR, NOTES_DIR], extract_synthea_notes=True).graph
    meta = g.meta["notes"]
    assert meta["extract_synthea_notes"] is True and meta["notes_extracted"] == 1545
    assert meta["mentions"] > cohort_notes.notes["mentions"]


# ---- note metrics ----------------------------------------------------------------------------------
def test_note_gold_reads_raw_notes_only() -> None:
    raw, _ = read_inputs([COHORT_DIR, NOTES_DIR])
    gold = note_gold(raw, read_seeds(SEEDS))
    assert len(gold.notes) == 75 and len(gold.seeds) == sum(1 for _ in SEEDS.open())


def test_note_metrics_carry_their_labels_and_their_own_graph_hash(cohort_notes) -> None:
    n = json.loads((RESULTS / "structural" / "metrics.json").read_text(encoding="utf-8"))["notes"]
    assert n["data_label"] == "synthetic"
    assert n["graph_sha256"] == cohort_notes.graph.content_sha256() != COHORT_GRAPH_SHA256
    assert n["note_only_detection"]["label"] == (
        "design check: on templated text the overall value roughly equals the share of non-held-out forms"
    )
    assert (
        n["mention_precision"]["label"] == "near 1 by construction, because filler is tested to give no hits"
    )
    assert n["negation"]["detection"]["label"] == "detection of negated seeds (a mention found)"
    assert "a missed concept is not counted as correct" in n["negation"]["accuracy"]["label"]
    assert "recall largely reflects the held-out share by design; numbers are an upper bound" in n["about"]
    assert "say nothing about real notes" in n["about"]


def test_readme_note_numbers_match_the_metrics() -> None:
    n = json.loads((RESULTS / "structural" / "metrics.json").read_text(encoding="utf-8"))["notes"]
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    det = n["note_only_detection"]
    neg = n["negation"]
    prec = n["mention_precision"]
    gold = n["gold"]
    expected = [
        f"{gold['injected_notes']} notes for the 25 patients, holding {gold['seeds']} facts",
        f"{det['overall']['matched']} of {det['overall']['total']} present note-only facts",
        f"{neg['detection']['overall']['matched']} of {neg['detection']['overall']['total']} negated facts",
        f"{neg['accuracy']['matched']} of {neg['accuracy']['total']} found negated facts",
        f"{prec['matched']} of {prec['total']} mentions",
    ]
    flat = re.sub(r"\s+", " ", readme)
    for phrase in expected:
        assert phrase in flat, phrase
    assert "say nothing about real notes" in flat and "templated synthetic text" in flat


def test_docs_note_numbers_match_the_files() -> None:
    """docs/notes.md quotes counts from the metrics, the lexicon header and the vocabulary; keep them true."""
    from collections import Counter as C

    from medigraph.notes.extract import LEXICON_PATH
    from medigraph.synth.notes import load_vocab

    doc = re.sub(r"\s+", " ", (ROOT / "docs" / "notes.md").read_text(encoding="utf-8"))
    n = json.loads((RESULTS / "structural" / "metrics.json").read_text(encoding="utf-8"))["notes"]
    vocab = load_vocab()
    forms = C(f.bucket for c in vocab for f in c.forms)
    groups = C(c.group for c in vocab)
    header = LEXICON_PATH.read_text(encoding="utf-8").splitlines()
    (count_line,) = [ln for ln in header if ln.startswith("# terms: ")]
    terms, cohort_only, vocab_only, both = (int(x) for x in re.findall(r"\d+", count_line)[:4])
    gold = n["gold"]
    det, neg, prec = n["note_only_detection"], n["negation"], n["mention_precision"]
    expected = [
        f"| symptom (SNOMED CT findings) | {groups['symptom']} |",
        f"| otc_medication (RxNorm) | {groups['otc_medication']} |",
        f"| family_history | {groups['family_history']} |",
        f"total is {len(vocab)} concepts",
        f"{sum(forms.values())} in all: {forms['display']} `display`",
        f"{forms['synonym']} `synonym` (hand-written) and {forms['held_out']} `held_out`",
        f"{gold['by_assertion']['negated']} of {gold['seeds']} here",
        f"{gold['injected_notes']} notes for 25 patients, {gold['seeds']} facts: "
        f"{gold['by_bucket']['display']} display, {gold['by_bucket']['synonym']} synonym and "
        f"{gold['by_bucket']['held_out']} held-out forms",
        f"{terms} terms ({cohort_only} from the cohort only, {vocab_only} from the vocabulary only, "
        f"{both} from both)",
        f"`{n['graph_sha256'][:12]}…`",
        f"| {det['overall']['matched']} of {det['overall']['total']} ",
        f"| {neg['detection']['overall']['matched']} of {neg['detection']['overall']['total']} ",
        f"| {neg['accuracy']['matched']} of {neg['accuracy']['total']} ",
        f"| {prec['matched']} of {prec['total']} ",
        f"Synthea's {n['graph_notes']['other_notes']:,} template notes",
    ]
    for phrase in expected:
        assert phrase in doc, phrase


def test_note_metrics_refuse_a_graph_without_the_notes(cohort) -> None:
    import pytest

    from medigraph.cli import note_results

    with pytest.raises(ValueError, match="lacks 75 injected notes"):
        note_results([COHORT_DIR], [NOTES_DIR], SEEDS, cohort.graph)
