"""The note extractor (M5): dictionary match, NegEx-style negation, Mentions in the graph, the MedCAT adapter.

All text here is made up for the tests. A small hand-made lexicon keeps these cases independent of the
committed lexicon.tsv.
"""

from __future__ import annotations

import base64
import json

import pytest

from medigraph import cli
from medigraph.fhir import build_graph
from medigraph.graph import Graph, Kind
from medigraph.notes.extract import (
    DictNegExExtractor,
    Entry,
    Extractor,
    Lexicon,
    LexiconError,
    sentence_spans,
)
from medigraph.notes.graph_notes import INJECTED_TAG, add_mentions
from medigraph.notes.medcat_adapter import MedCATExtractor
from tests.conftest import FIX, PAT

SCT = "http://snomed.info/sct"
TERMS = {
    "fever": "1",
    "cough": "2",
    "pain": "3",
    "abdominal pain": "4",
    "headache": "5",
    "nausea": "6",
    "fatigue": "7",
    "not in labor force": "8",
    "shortness of breath": "9",
    "pneumonia": "10",
}


@pytest.fixture(scope="module")
def ex() -> DictNegExExtractor:
    return DictNegExExtractor(Lexicon([Entry(t, SCT, c, t.title(), "test") for t, c in TERMS.items()]))


def found(ex: DictNegExExtractor, text: str) -> dict[str, bool]:
    """term -> negated, for every hit (the hit text lower-cased)."""
    return {h.text.lower(): h.negated for h in ex.extract(text)}


# ---- negation: about 15 cases (pre, post, pseudo, terminators, two findings, windows) ----------------
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Denies fever.", {"fever": True}),  # pre-trigger
        ("No cough.", {"cough": True}),
        ("Without nausea.", {"nausea": True}),
        ("Negative for headache.", {"headache": True}),  # two-word pre-trigger
        ("Fever was ruled out.", {"fever": True}),  # post-trigger
        ("Cough unlikely.", {"cough": True}),
        ("Reports fatigue, but no nausea.", {"fatigue": False, "nausea": True}),  # "but" ends nothing before
        ("No fever, but cough persists.", {"fever": True, "cough": False}),  # "but" ends the scope
        ("No fever, however cough persists.", {"fever": True, "cough": False}),
        ("Denies fever and cough.", {"fever": True, "cough": True}),  # two findings in one sentence
        ("Fever, but denies cough.", {"fever": False, "cough": True}),
        ("No increase in cough.", {"cough": False}),  # pseudo-trigger
        ("Not only fatigue but also nausea.", {"fatigue": False, "nausea": False}),
        ("Rule out pneumonia.", {"pneumonia": False}),  # hypothetical: not negation (D16)
        ("Denies chest wall injury. Reports headache.", {"headache": False}),  # a sentence end stops scope
        ("No new complaints today; she reports headache.", {"headache": False}),  # so does ";"
        ("No complaints at the clinic visit and later fever.", {"fever": False}),  # 7 words: past the window
        ("No complaints at visit, fever.", {"fever": True}),  # 4 words after the trigger: inside it
        ("Fever on arrival and yesterday was ruled out.", {"fever": False}),  # post-trigger too far
        ("Fever absent.", {"fever": True}),
    ],
)
def test_negation_cases(ex, text, expected) -> None:
    assert found(ex, text) == expected


def test_words_inside_a_concept_are_not_triggers(ex) -> None:
    hits = ex.extract("Not in labor force. Reports cough.")
    assert [(h.text, h.negated) for h in hits] == [("Not in labor force", False), ("cough", False)]


# ---- dictionary --------------------------------------------------------------------------------------
def test_longest_match_wins(ex) -> None:
    (hit,) = ex.extract("Complains of abdominal pain.")
    assert (hit.text, hit.code) == ("abdominal pain", "4")
    assert [h.code for h in ex.extract("Pain in the knee.")] == ["3"]


def test_span_offsets_are_exact_and_case_is_kept(ex) -> None:
    text = "Header line.\nReports Shortness of  Breath today.\nNo FEVER.\n"
    hits = ex.extract(text)
    assert [(h.start, h.end) for h in hits] == [(21, 41), (52, 57)]
    for h in hits:
        assert text[h.start : h.end] == h.text
    assert [h.text for h in hits] == ["Shortness of  Breath", "FEVER"]  # case-insensitive, spaces ignored
    assert [h.negated for h in hits] == [False, True]


def test_whole_words_only(ex) -> None:
    assert ex.extract("Painful feverish coughs.") == []


def test_no_match_across_a_sentence_end(ex) -> None:
    assert [h.text for h in ex.extract("Abdominal. Pain")] == ["Pain"]


def test_sentence_spans_keep_decimal_points() -> None:
    text = "Takes 2.5 mg daily. Then stop"
    assert [text[s:e] for s, e in sentence_spans(text)] == ["Takes 2.5 mg daily", " Then stop"]


def test_lexicon_rejects_a_repeated_term() -> None:
    with pytest.raises(LexiconError):
        Lexicon([Entry("Fever", SCT, "1", "Fever", "a"), Entry("fever", SCT, "2", "Fever", "b")])


def test_extractors_satisfy_the_protocol(ex) -> None:
    assert isinstance(ex, Extractor)
    assert isinstance(MedCATExtractor(FakeCAT({})), Extractor)


# ---- Mentions in the graph ---------------------------------------------------------------------------
def _note(nid: str, text: str, *, tagged: bool) -> dict:
    res = {
        "resourceType": "DocumentReference",
        "id": nid,
        "status": "current",
        "subject": {"reference": PAT},
        "content": [
            {"attachment": {"contentType": "text/plain", "data": base64.b64encode(text.encode()).decode()}}
        ],
    }
    if tagged:
        system, code = INJECTED_TAG.split("|")
        res["meta"] = {"tag": [{"system": system, "code": code}]}
    return res


def _graph(*notes: dict) -> Graph:
    bundles = [json.loads((FIX / f).read_text()) for f in ("patient_small.json", "practitioners_small.json")]
    bundles.append(
        {"resourceType": "Bundle", "type": "collection", "entry": [{"resource": n} for n in notes]}
    )
    g, _ = build_graph(bundles)
    return g


def test_mentions_nodes_edges_and_provenance(ex) -> None:
    g = _graph(_note("inj-1", "Reports fever, but no cough.\n", tagged=True))
    counts = add_mentions(g, ex)
    assert counts["mentions"] == 2 and counts["mentions_negated"] == 1 and counts["notes_extracted"] == 1
    note = "DocumentReference/inj-1"
    fever, cough = g.node(f"Mention/{note}#8-13"), g.node(f"Mention/{note}#22-27")
    assert fever.props == {
        "text": "fever",
        "start": 8,
        "end": 13,
        "negated": False,
        "extractor": "dict-negex-v1",
    }
    assert cough.props["negated"] is True
    for m in (fever, cough):
        (mi,) = g.out_edges(m.id, "MENTIONED_IN")
        (rt,) = g.out_edges(m.id, "REFERS_TO")
        assert mi.dst == note and rt.dst.startswith("Concept/SNOMED|")
        for e in (mi, rt):
            assert e.provenance.kind is Kind.EXTRACTED
            assert e.provenance.source == m.id.removeprefix("Mention/")  # the note span
            assert e.provenance.rule == "dict-negex-v1"
        assert rt.props == {"negated": m.props["negated"]}
        assert len(g.out_edges(m.id)) == 2 and not g.in_edges(m.id)


def test_a_negated_mention_creates_no_positive_edge(ex) -> None:
    g = _graph(_note("inj-1", "Denies cough.\n", tagged=True))
    before = {e.key for e in g.edges}
    add_mentions(g, ex)
    added = [e for e in g.edges if e.key not in before]
    assert sorted(e.type for e in added) == ["MENTIONED_IN", "REFERS_TO"]
    assert all(e.provenance.kind is Kind.EXTRACTED and e.src.startswith("Mention/") for e in added)
    (rt,) = [e for e in added if e.type == "REFERS_TO"]
    assert rt.props["negated"] is True and g.node(rt.src).props["negated"] is True
    # nothing reaches the concept except the negated mention: no patient, note or event edge
    assert [e.src for e in g.in_edges(rt.dst)] == [rt.src]


def test_extractor_none_creates_no_mentions() -> None:
    g = _graph(_note("inj-1", "Reports fever.\n", tagged=True))
    counts = add_mentions(g, None)
    assert counts["extractor"] == "none" and counts["mentions"] == 0 and counts["injected_notes"] == 1
    assert not list(g.nodes_by_label("Mention"))


def test_synthea_notes_give_no_mentions_by_default(ex) -> None:
    g = _graph(_note("plain-1", "Reports fever.\n", tagged=False), _note("inj-1", "No cough.\n", tagged=True))
    counts = add_mentions(g, ex)
    assert counts["notes_extracted"] == 1 and counts["other_notes"] == 2  # the fixture's own note + plain-1
    assert {e.dst for e in g.edges if e.type == "MENTIONED_IN"} == {"DocumentReference/inj-1"}
    g2 = _graph(_note("plain-1", "Reports fever.\n", tagged=False))
    counts2 = add_mentions(g2, ex, synthea_notes=True)
    assert "DocumentReference/plain-1" in {e.dst for e in g2.edges if e.type == "MENTIONED_IN"}
    assert counts2["extract_synthea_notes"] is True


def test_a_hit_whose_span_does_not_slice_to_its_text_is_refused() -> None:
    class Liar:
        name = "liar"

        def extract(self, text):
            from medigraph.notes.extract import Hit

            return [Hit(0, 3, "xyz", SCT, "1", None, False)]

    g = _graph(_note("inj-1", "Reports fever.\n", tagged=True))
    with pytest.raises(ValueError, match="span 0-3"):
        add_mentions(g, Liar())


# ---- the CLI -----------------------------------------------------------------------------------------
def _dirs(tmp_path, *notes: dict):
    d = tmp_path / "cohort"
    d.mkdir()
    for name in ("patient_small", "practitioners_small"):
        (d / f"{name}.json").write_bytes((FIX / f"{name}.json").read_bytes())
    nd = d / "notes"
    nd.mkdir()
    (nd / "n.json").write_text(
        json.dumps(
            {"resourceType": "Bundle", "type": "collection", "entry": [{"resource": n} for n in notes]}
        )
    )
    return d, nd


def test_cli_build_extractor_choices(tmp_path, capsys) -> None:
    d, nd = _dirs(tmp_path, _note("inj-1", "Reports fever. Denies cough.\n", tagged=True))
    plain, dict_, none = (tmp_path / f"{x}.json" for x in ("plain", "dict", "none"))
    assert cli.main(["build", str(d), "-o", str(plain)]) == 0
    assert cli.main(["build", str(d), str(nd), "-o", str(dict_)]) == 0
    assert cli.main(["build", str(d), str(nd), "--extractor", "none", "-o", str(none)]) == 0
    capsys.readouterr()
    g_plain, g_dict, g_none = (Graph.read_json(p) for p in (plain, dict_, none))
    assert "notes" not in g_plain.meta  # no injected notes: nothing recorded, graph as before M5
    assert g_dict.meta["notes"]["extractor"] == "dict-negex-v1"
    assert g_dict.meta["notes"]["injected_notes"] == 1 and g_dict.meta["notes"]["lexicon_sha256"]
    assert not list(g_none.nodes_by_label("Mention")) and g_none.meta["notes"]["extractor"] == "none"


def test_cli_build_without_injected_notes_equals_a_plain_build(tmp_path, capsys) -> None:
    out = tmp_path / "g.json"
    assert cli.main(["build", str(FIX), "-o", str(out)]) == 0
    capsys.readouterr()
    g, _ = build_graph(
        [json.loads((FIX / f).read_text()) for f in ("patient_small.json", "practitioners_small.json")]
    )
    from medigraph.temporal import add_time_edges

    g.meta["time_edges"] = add_time_edges(g)
    assert Graph.read_json(out).content_sha256() == g.content_sha256()


def test_cli_medcat_needs_a_model_pack(tmp_path, capsys) -> None:
    assert cli.main(["build", str(FIX), "--extractor", "medcat", "-o", str(tmp_path / "x.json")]) == 2
    assert "--medcat-model" in capsys.readouterr().err


# ---- the MedCAT adapter with a fake CAT (D19) --------------------------------------------------------
class FakeCAT:
    """Has MedCAT's get_entities shape; no model, no MedCAT."""

    def __init__(self, entities: dict) -> None:
        self.entities = entities
        self.calls: list[str] = []

    def get_entities(self, text: str) -> dict:
        self.calls.append(text)
        return {"entities": self.entities, "tokens": []}


def test_medcat_adapter_with_a_fake_cat() -> None:
    text = "Reports fever. Denies cough.\n"
    cat = FakeCAT(
        {
            1: {"start": 22, "end": 27, "cui": "49727002", "pretty_name": "Cough",
                "meta_anns": {"Presence": {"value": "False", "confidence": 0.9, "name": "Presence"}}},
            0: {"start": 8, "end": 13, "cui": "386661006", "pretty_name": "Fever",
                "meta_anns": {"Presence": {"value": "True", "confidence": 0.9, "name": "Presence"}}},
            2: {"start": 40, "end": 45, "cui": "1", "pretty_name": "outside the text"},
        }
    )  # fmt: skip
    hits = MedCATExtractor(cat).extract(text)
    assert cat.calls == [text]
    assert [(h.text, h.code, h.system, h.negated, h.display) for h in hits] == [
        ("fever", "386661006", SCT, False, "Fever"),
        ("cough", "49727002", SCT, True, "Cough"),
    ]
    g = _graph(_note("inj-1", text, tagged=True))
    counts = add_mentions(g, MedCATExtractor(cat))
    assert counts["extractor"] == "medcat-v2-adapter" and counts["mentions"] == 2
    assert g.node("Mention/DocumentReference/inj-1#22-27").props["negated"] is True
    assert g.has_edge("Mention/DocumentReference/inj-1#8-13", "REFERS_TO", "Concept/SNOMED|386661006")


def test_medcat_adapter_negation_names_are_configurable() -> None:
    cat = FakeCAT({0: {"start": 0, "end": 5, "cui": "9", "meta_anns": {"Status": {"value": "Other"}}}})
    assert MedCATExtractor(cat).extract("fever")[0].negated is False
    assert MedCATExtractor(cat, negated_values={"Status": ["Other"]}).extract("fever")[0].negated is True


def test_medcat_adapter_refuses_an_object_without_get_entities() -> None:
    with pytest.raises(TypeError):
        MedCATExtractor(object())


def test_medcat_adapter_docstring_says_it_is_untested_on_real_packs() -> None:
    from medigraph.notes import medcat_adapter

    assert "not run against a real model pack; needs your own licence" in medcat_adapter.__doc__.lower()
