"""RDF export: a hand-written Turtle and N-Triples writer (stdlib only, no rdflib at run time).

The mapping, kept simple so the triple count is a formula (:func:`triple_count`):

- A node is the IRI ``urn:medigraph:<id>``, with the id percent-encoded (every character outside
  ``A-Z a-z 0-9 - . _ ~`` becomes ``%XX``, so ``|``, ``#``, ``/`` and ``:`` never appear raw). It gets
  ``rdf:type mg:<Label>``, ``mg:id "<id>"`` and one triple per property: ``mg:<key> <literal>``.
- Terms live in ``https://github.com/supermax01/medigraph/ns#`` (prefix ``mg:``).
- Literals: ``str`` plain, ``bool`` ``xsd:boolean``, ``int`` ``xsd:integer``, ``float`` ``xsd:double``;
  lists and dicts are one JSON text literal typed ``rdf:JSON`` (order kept, nothing split up).
- An edge is a direct triple ``<src> mg:<TYPE> <dst>`` plus an ``mg:Edge`` resource,
  ``urn:medigraph:edge:<src>:<TYPE>:<dst>`` (each part percent-encoded), with ``mg:src``, ``mg:type``
  (the predicate IRI ``mg:<TYPE>``), ``mg:dst``, the four provenance fields ``mg:provKind``,
  ``mg:provSource``, ``mg:provPath`` and ``mg:provRule`` (always written; an empty path or rule is
  ``""``), and one triple per edge property.
- One ``mg:Graph`` resource, ``urn:medigraph:meta:graph``, records ``mg:schemaVersion`` and
  ``mg:graphSha256`` (the content hash of the exported graph).

A data key that equals one of the export's own predicate names (``id``, ``src``, ``type``, ``dst``,
``provKind`` …), or starts with ``prop_``, is written as ``mg:prop_<key>``, so no data key can be
mistaken for an export term. A label or edge type that would clash with the export's own terms is
refused.
"""

from __future__ import annotations

import io
import json
import math
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import quote

from ..graph import Edge, Graph, Node

NS = "https://github.com/supermax01/medigraph/ns#"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
XSD = "http://www.w3.org/2001/XMLSchema#"
PREFIXES = (("mg", NS), ("rdf", RDF), ("xsd", XSD))

NODE_PREFIX = "urn:medigraph:"
EDGE_PREFIX = "urn:medigraph:edge:"  # node IRIs never hold a raw ':' after the prefix, so no clash
GRAPH_IRI = "urn:medigraph:meta:graph"

STRUCTURAL = frozenset(
    {"id", "src", "type", "dst", "provKind", "provSource", "provPath", "provRule", "schemaVersion",
     "graphSha256"}
)  # fmt: skip
CLASSES = frozenset({"Edge", "Graph"})
TRIPLES_PER_NODE = 2  # rdf:type, mg:id (plus one per property)
TRIPLES_PER_EDGE = 9  # direct triple, rdf:type mg:Edge, src, type, dst, 4 provenance (plus one per property)
GRAPH_TRIPLES = 3  # rdf:type mg:Graph, schemaVersion, graphSha256

FORMATS = ("turtle", "ntriples")
_LOCAL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")

# A term is ("iri", value) or ("lit", lexical form, datatype IRI or None for a plain string).
Term = tuple[str, ...]


class RDFExportError(ValueError):
    pass


def pct(text: str) -> str:
    """Percent-encode everything outside the URI unreserved set (RFC 3986), as UTF-8."""
    return quote(text, safe="")


def node_iri(node_id: str) -> str:
    return NODE_PREFIX + pct(node_id)


def edge_iri(e: Edge) -> str:
    return f"{EDGE_PREFIX}{pct(e.src)}:{pct(e.type)}:{pct(e.dst)}"


def prop_key(key: str) -> str:
    """The local name a data key is written under (injective; see the module docstring)."""
    return f"prop_{key}" if key in STRUCTURAL or key.startswith("prop_") else key


def term(local: str) -> str:
    return NS + pct(local)


def _iri(value: str) -> Term:
    return ("iri", value)


def literal(value: Any) -> Term:
    if isinstance(value, bool):
        return ("lit", "true" if value else "false", XSD + "boolean")
    if isinstance(value, int):
        return ("lit", str(value), XSD + "integer")
    if isinstance(value, float):
        if math.isnan(value):
            lex = "NaN"
        elif math.isinf(value):
            lex = "INF" if value > 0 else "-INF"
        else:
            lex = repr(value)
        return ("lit", lex, XSD + "double")
    if isinstance(value, str):
        return ("lit", value, None)
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return ("lit", text, RDF + "JSON")


def _check_names(g: Graph) -> None:
    for label in {n.label for n in g.nodes}:
        if label in CLASSES:
            raise RDFExportError(f"label {label!r} clashes with the export's class mg:{label}")
    for etype in {e.type for e in g.edges}:
        if etype in STRUCTURAL:
            raise RDFExportError(f"edge type {etype!r} clashes with the export's predicate mg:{etype}")


def _props(props: dict[str, Any]) -> list[tuple[Term, Term]]:
    return [(_iri(term(prop_key(k))), literal(v)) for k, v in sorted(props.items()) if v is not None]


def _node_group(g: Graph, n: Node) -> tuple[Term, list[tuple[Term, Term]]]:
    po: list[tuple[Term, Term]] = [
        (_iri(RDF + "type"), _iri(term(n.label))),
        (_iri(term("id")), literal(n.id)),
        *_props(n.props),
    ]
    for e in sorted(g.out_edges(n.id), key=lambda e: (e.type, e.dst)):
        po.append((_iri(term(e.type)), _iri(node_iri(e.dst))))
    return _iri(node_iri(n.id)), po


def _edge_group(e: Edge) -> tuple[Term, list[tuple[Term, Term]]]:
    p = e.provenance
    po: list[tuple[Term, Term]] = [
        (_iri(RDF + "type"), _iri(term("Edge"))),
        (_iri(term("src")), _iri(node_iri(e.src))),
        (_iri(term("type")), _iri(term(e.type))),
        (_iri(term("dst")), _iri(node_iri(e.dst))),
        (_iri(term("provKind")), literal(p.kind.value)),
        (_iri(term("provSource")), literal(p.source)),
        (_iri(term("provPath")), literal(p.path)),
        (_iri(term("provRule")), literal(p.rule)),
        *_props(e.props),
    ]
    return _iri(edge_iri(e)), po


def groups(g: Graph) -> Iterator[tuple[Term, list[tuple[Term, Term]]]]:
    """(subject, [(predicate, object), ...]) in a fixed order: the graph resource, nodes by id (each
    with its outgoing direct edge triples), then edge resources by (src, type, dst)."""
    _check_names(g)
    yield (
        _iri(GRAPH_IRI),
        [
            (_iri(RDF + "type"), _iri(term("Graph"))),
            (_iri(term("schemaVersion")), literal(str(g.meta.get("schema_version", "")))),
            (_iri(term("graphSha256")), literal(g.content_sha256())),
        ],
    )
    for n in sorted(g.nodes, key=lambda n: n.id):
        yield _node_group(g, n)
    for e in sorted(g.edges, key=lambda e: e.key):
        yield _edge_group(e)


def triples(g: Graph) -> Iterator[tuple[Term, Term, Term]]:
    for s, po in groups(g):
        for p, o in po:
            yield s, p, o


def triple_count(g: Graph) -> int:
    """How many triples the export holds: 3 + Σ nodes (2 + properties) + Σ edges (9 + properties)."""
    nodes = sum(TRIPLES_PER_NODE + sum(v is not None for v in n.props.values()) for n in g.nodes)
    edges = sum(TRIPLES_PER_EDGE + sum(v is not None for v in e.props.values()) for e in g.edges)
    return GRAPH_TRIPLES + nodes + edges


_ECHAR = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def escape_string(text: str) -> str:
    """Escape a literal's lexical form for a double-quoted Turtle / N-Triples string."""
    out = []
    for ch in text:
        if ch in _ECHAR:
            out.append(_ECHAR[ch])
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(ch)
    return "".join(out)


def _nt(t: Term) -> str:
    if t[0] == "iri":
        return f"<{t[1]}>"
    lex = f'"{escape_string(t[1])}"'
    return lex if t[2] is None else f"{lex}^^<{t[2]}>"


def _short_iri(iri: str) -> str:
    for prefix, ns in PREFIXES:
        if iri.startswith(ns) and _LOCAL.match(iri[len(ns) :]):
            return f"{prefix}:{iri[len(ns) :]}"
    return f"<{iri}>"


def _ttl(t: Term, *, predicate: bool = False) -> str:
    if t[0] == "iri":
        # rdf:type's "a" shorthand is only valid in predicate position
        return "a" if predicate and t[1] == RDF + "type" else _short_iri(t[1])
    lex = f'"{escape_string(t[1])}"'
    return lex if t[2] is None else f"{lex}^^{_short_iri(t[2])}"


def write_ntriples(g: Graph, out: TextIO) -> int:
    n = 0
    for s, p, o in triples(g):
        out.write(f"{_nt(s)} {_nt(p)} {_nt(o)} .\n")
        n += 1
    return n


def write_turtle(g: Graph, out: TextIO) -> int:
    for prefix, ns in PREFIXES:
        out.write(f"@prefix {prefix}: <{ns}> .\n")
    n = 0
    for s, po in groups(g):
        out.write("\n" + _ttl(s))
        sep = " "
        for p, o in po:
            out.write(f"{sep}{_ttl(p, predicate=True)} {_ttl(o)}")
            sep = " ;\n    "
            n += 1
        out.write(" .\n")
    return n


def format_for(path: str | Path, fmt: str | None = None) -> str:
    if fmt is not None:
        if fmt not in FORMATS:
            raise RDFExportError(f"unknown RDF format {fmt!r}; choose one of {', '.join(FORMATS)}")
        return fmt
    return "ntriples" if str(path).endswith(".nt") else "turtle"


def write(g: Graph, path: str | Path, fmt: str | None = None) -> dict[str, Any]:
    """Write ``g`` to ``path`` as Turtle (default) or N-Triples (``.nt`` or ``fmt="ntriples"``)."""
    fmt = format_for(path, fmt)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        n = write_turtle(g, f) if fmt == "turtle" else write_ntriples(g, f)
    expected = triple_count(g)
    if n != expected:  # pragma: no cover - a writer bug; the tests pin the formula
        raise RDFExportError(f"wrote {n} triples, expected {expected}")
    return {"output": str(path), "format": fmt, "triples": n, "bytes": path.stat().st_size}


def to_text(g: Graph, fmt: str = "turtle") -> str:
    """The export as one string, for small graphs and tests."""
    buf = io.StringIO()
    if format_for("x", fmt) == "turtle":
        write_turtle(g, buf)
    else:
        write_ntriples(g, buf)
    return buf.getvalue()
