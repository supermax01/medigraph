"""M8 RDF export: rdflib (dev group) parses it, the triple count is the formula, provenance survives on
sampled edges, and ids with ``|``, ``#`` and ``/`` are percent-encoded."""

from __future__ import annotations

import json
import math
import random
import re
from urllib.parse import unquote

import pytest
import rdflib
from rdflib import Literal, URIRef

from medigraph import cli
from medigraph.export import rdf
from medigraph.graph import Graph, Kind, Provenance
from tests.conftest import ROOT

MG = rdflib.Namespace(rdf.NS)
RDF_TYPE = URIRef(rdf.RDF + "type")
OBS = "Observation/o:1 2"
CONCEPT = "Concept/SNOMED|38341003#x/y"
PAT = "Patient/p|1#a/b"
NOTE = "Note/n#1"


def tricky_graph() -> Graph:
    """Ids with every character the IRI scheme must escape, and every literal type."""
    g = Graph()
    g.add_node(PAT, "Patient", gender="female", birth_date="1970-01-01")
    g.add_node(CONCEPT, "Concept", system="SNOMED", code="38341003",
               display='Say "hi"\nnew line\ttab \\ back é ✓ <tag>')  # fmt: skip
    obs = g.add_node(
        OBS, "Observation", value=1.5, flag=False, count=3, big=10**20, tiny=1e-300, nan=float("nan"),
        neg_inf=float("-inf"), components=[{"code": "a", "value": 1}], tags=["x|y", "z"],
        src="clash", prop_x="clash too", ctrl="a\x01b\x7fc",
    )  # fmt: skip
    obs.props["id"] = "not the node id"  # add_node's own argument is called id
    g.add_node(NOTE, "Note", text="")
    g.add_node("PrimeKG/DrugBank:DB00316", "PrimeKG", name="Acetaminophen")
    asserted = Provenance(Kind.ASSERTED, OBS, "Observation.subject")
    g.add_edge(PAT, "HAS_FINDING", OBS, asserted)
    g.add_edge(OBS, "CODED_AS", CONCEPT, Provenance(Kind.ASSERTED, OBS, "Observation.code"), primary=True)
    g.add_edge(OBS, "DURING", NOTE, Provenance(Kind.DERIVED, OBS, "", "same-day"), codes=["a", "b"])
    extracted = Provenance(Kind.EXTRACTED, "Note/n#1#0-5", "text", "dict-negex-v1")
    g.add_edge(NOTE, "REFERS_TO", CONCEPT, extracted)
    knowledge = Provenance(Kind.KNOWLEDGE, "PrimeKG kg.csv", "name", "exact-name-v1")
    g.add_edge(CONCEPT, "CROSS_REF", "PrimeKG/DrugBank:DB00316", knowledge, via=["a|b"])
    return g


def expected_count(g: Graph) -> int:
    """The formula, written out independently of rdf.triple_count."""
    return 3 + sum(2 + len(n.props) for n in g.nodes) + sum(9 + len(e.props) for e in g.edges)


def parse(text: str, fmt: str) -> rdflib.Graph:
    out = rdflib.Graph()
    out.parse(data=text, format=fmt)
    return out


@pytest.fixture(params=["fixture", "tricky"])
def any_graph(request, graph: Graph) -> Graph:
    return graph if request.param == "fixture" else tricky_graph()


def test_rdflib_parses_turtle_and_ntriples_with_the_formula_count(any_graph: Graph) -> None:
    g = any_graph
    ttl = parse(rdf.to_text(g, "turtle"), "turtle")
    nt_text = rdf.to_text(g, "ntriples")
    nt = parse(nt_text, "nt")
    assert len(ttl) == len(nt) == rdf.triple_count(g) == expected_count(g)
    assert len(nt_text.splitlines()) == expected_count(g)  # one triple per line, none repeated
    assert set(ttl) == set(nt)  # the two writers say the same thing (no blank nodes to rename)


def test_export_is_deterministic(graph: Graph) -> None:
    assert rdf.to_text(graph) == rdf.to_text(Graph.from_dict(graph.to_dict()))


def test_ids_with_pipe_hash_slash_are_escaped() -> None:
    g = tricky_graph()
    assert rdf.node_iri("Concept/SNOMED|1#2") == "urn:medigraph:Concept%2FSNOMED%7C1%232"
    for n in g.nodes:
        iri = rdf.node_iri(n.id)
        tail = iri.removeprefix(rdf.NODE_PREFIX)
        assert not set(tail) & set('|#/: <>"{}'), iri
        assert unquote(tail) == n.id
    text = rdf.to_text(g, "ntriples")
    for iri in re.findall(r"<(urn:medigraph:[^>]*)>", text):
        assert "|" not in iri and "#" not in iri and "/" not in iri and " " not in iri, iri
    parsed = parse(text, "nt")
    for n in g.nodes:
        assert (URIRef(rdf.node_iri(n.id)), MG.id, Literal(n.id)) in parsed
    for e in g.edges:  # urn:medigraph:edge:<src>:<TYPE>:<dst>, each part percent-encoded
        parts = rdf.edge_iri(e).removeprefix(rdf.EDGE_PREFIX).split(":")
        assert [unquote(p) for p in parts] == [e.src, e.type, e.dst]


def _check_edge(parsed: rdflib.Graph, e) -> None:
    s = URIRef(rdf.edge_iri(e))
    src, dst = URIRef(rdf.node_iri(e.src)), URIRef(rdf.node_iri(e.dst))
    assert (src, MG[e.type], dst) in parsed  # the direct triple
    assert set(parsed.objects(s, RDF_TYPE)) == {MG.Edge}
    assert set(parsed.objects(s, MG.src)) == {src}
    assert set(parsed.objects(s, MG.type)) == {MG[e.type]}
    assert set(parsed.objects(s, MG.dst)) == {dst}
    p = e.provenance
    assert set(parsed.objects(s, MG.provKind)) == {Literal(p.kind.value)}
    assert set(parsed.objects(s, MG.provSource)) == {Literal(p.source)}
    assert set(parsed.objects(s, MG.provPath)) == {Literal(p.path)}
    assert set(parsed.objects(s, MG.provRule)) == {Literal(p.rule)}
    for k, v in e.props.items():
        (o,) = parsed.objects(s, MG[rdf.prop_key(k)])
        assert (json.loads(str(o)) if isinstance(v, list) else o.toPython()) == v


def test_provenance_survives_on_sampled_edges(graph: Graph) -> None:
    parsed = parse(rdf.to_text(graph), "turtle")
    edges = sorted(graph.edges, key=lambda e: e.key)
    for e in random.Random(16).sample(edges, min(25, len(edges))):
        _check_edge(parsed, e)
    tricky = tricky_graph()
    parsed = parse(rdf.to_text(tricky), "turtle")
    for e in tricky.edges:  # every kind: asserted, derived, extracted, knowledge
        _check_edge(parsed, e)


def test_cohort_triple_count_and_sampled_edges(cohort) -> None:
    """The real 25-patient synthetic cohort graph: the streamed triples number exactly the formula,
    and 40 sampled edge resources, written as N-Triples, parse with their provenance intact."""
    g = cohort.graph
    assert sum(1 for _ in rdf.triples(g)) == rdf.triple_count(g) == expected_count(g)
    edges = sorted(g.edges, key=lambda e: e.key)
    sample = random.Random(16).sample(edges, 40)
    lines = []
    for e in sample:
        s, po = rdf._edge_group(e)
        lines += [f"{rdf._nt(s)} {rdf._nt(p)} {rdf._nt(o)} ." for p, o in po]
        lines.append(f"<{rdf.node_iri(e.src)}> <{rdf.term(e.type)}> <{rdf.node_iri(e.dst)}> .")
    parsed = parse("\n".join(lines) + "\n", "nt")
    for e in sample:
        _check_edge(parsed, e)


def test_cohort_triple_count_matches_docs(cohort) -> None:
    """Finding: "Cohort export numbers in README/PLAN/exports.md are not pinned by any test". Every
    triple count README.md, docs/PLAN.md and docs/exports.md give for the cohort graph is the number the
    writer produces for it."""
    n = rdf.triple_count(cohort.graph)
    for path in (ROOT / "README.md", ROOT / "docs" / "PLAN.md", ROOT / "docs" / "exports.md"):
        text = " ".join(path.read_text(encoding="utf-8").split())
        found = {int(x.replace(",", "")) for x in re.findall(r"(\d[\d,]*) (?:Turtle )?triples", text)}
        assert found == {n}, (path, found, n)


def test_literals_round_trip() -> None:
    g = tricky_graph()
    parsed = parse(rdf.to_text(g), "turtle")
    obs, concept = URIRef(rdf.node_iri(OBS)), URIRef(rdf.node_iri(CONCEPT))

    def one(s, key):
        (o,) = parsed.objects(s, MG[key])
        return o

    assert one(obs, "value") == Literal(1.5, datatype=URIRef(rdf.XSD + "double"))
    assert one(obs, "flag").toPython() is False
    assert one(obs, "count").toPython() == 3 and one(obs, "big").toPython() == 10**20
    assert one(obs, "tiny").toPython() == 1e-300
    assert math.isnan(float(one(obs, "nan"))) and float(one(obs, "neg_inf")) == float("-inf")
    text = rdf.to_text(g)  # written in xsd:double's lexical forms (rdflib normalises them on parsing)
    assert 'mg:nan "NaN"^^xsd:double' in text and 'mg:neg_inf "-INF"^^xsd:double' in text
    assert json.loads(str(one(obs, "components"))) == [{"code": "a", "value": 1}]
    assert one(obs, "tags").datatype == URIRef(rdf.RDF + "JSON")
    assert json.loads(str(one(obs, "tags"))) == ["x|y", "z"]
    assert str(one(obs, "ctrl")) == "a\x01b\x7fc"
    assert str(one(concept, "display")) == g.node(CONCEPT).props["display"]
    # data keys named like the export's own terms are renamed, so the node keeps one mg:id: its id
    assert set(parsed.objects(obs, MG.id)) == {Literal(OBS)}
    assert str(one(obs, "prop_id")) == "not the node id"
    assert str(one(obs, "prop_src")) == "clash" and str(one(obs, "prop_prop_x")) == "clash too"
    assert str(one(URIRef(rdf.node_iri(NOTE)), "text")) == ""
    assert set(parsed.objects(obs, RDF_TYPE)) == {MG.Observation}
    (sha,) = parsed.objects(URIRef(rdf.GRAPH_IRI), MG.graphSha256)
    assert str(sha) == g.content_sha256()


def test_refuses_labels_and_types_that_clash_with_export_terms() -> None:
    g = Graph()
    g.add_node("x", "Edge")
    with pytest.raises(rdf.RDFExportError, match="clashes"):
        rdf.to_text(g)
    g = Graph()
    g.add_node("a", "Thing")
    g.add_node("b", "Thing")
    g.add_edge("a", "src", "b", Provenance(Kind.ASSERTED, "a"))
    with pytest.raises(rdf.RDFExportError, match="clashes"):
        rdf.to_text(g)


def test_cli_export_rdf_writes_turtle_and_ntriples(tmp_path, graph: Graph, capsys) -> None:
    src = tmp_path / "g.json"
    graph.write_json(src)
    for name, fmt in (("graph.ttl", "turtle"), ("graph.nt", "nt")):
        out = tmp_path / name
        assert cli.main(["export", "rdf", str(src), "-o", str(out)]) == 0
        summary = json.loads(capsys.readouterr().out)
        assert summary["triples"] == expected_count(graph)
        assert summary["format"] == ("turtle" if fmt == "turtle" else "ntriples")
        assert len(parse(out.read_text(encoding="utf-8"), fmt)) == expected_count(graph)
    out = tmp_path / "forced.txt"
    assert cli.main(["export", "rdf", str(src), "-o", str(out), "--format", "ntriples"]) == 0
    assert len(parse(out.read_text(encoding="utf-8"), "nt")) == expected_count(graph)
