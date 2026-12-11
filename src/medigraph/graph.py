"""Typed property graph with provenance on every edge.

This is medigraph's single source of truth. Exporters (JSON, Neo4j, RDF) read from it;
nothing writes back.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "0.1"


class Kind(StrEnum):
    """How an edge came to exist. Downstream users must be able to tell these apart."""

    ASSERTED = "asserted"  # a reference or field present in the FHIR resource
    EXTRACTED = "extracted"  # found in note text by an extractor
    DERIVED = "derived"  # computed deterministically (e.g. time order)
    INFERRED = "inferred"  # produced by a rule; soft, never ground truth
    KNOWLEDGE = "knowledge"  # imported from an external knowledge source


@dataclass(frozen=True, slots=True)
class Provenance:
    """Where an edge came from.

    ``source`` names the FHIR resource (``Observation/123``) or note span (``Note/9#40-52``)
    that justified the edge; ``path`` the FHIR element or rule that produced it.
    """

    kind: Kind
    source: str
    path: str = ""
    rule: str = ""

    def to_dict(self) -> dict[str, str]:
        d = {"kind": self.kind.value, "source": self.source}
        if self.path:
            d["path"] = self.path
        if self.rule:
            d["rule"] = self.rule
        return d

    @classmethod
    def from_dict(cls, d: dict[str, str]) -> Provenance:
        return cls(Kind(d["kind"]), d["source"], d.get("path", ""), d.get("rule", ""))


@dataclass(slots=True)
class Node:
    id: str
    label: str
    props: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "label": self.label, "props": self.props}


@dataclass(slots=True)
class Edge:
    src: str
    type: str
    dst: str
    provenance: Provenance
    props: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.src, self.type, self.dst)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "src": self.src,
            "type": self.type,
            "dst": self.dst,
            "provenance": self.provenance.to_dict(),
        }
        if self.props:
            d["props"] = self.props
        return d


class GraphError(ValueError):
    pass


class Graph:
    """A directed multigraph keyed by (src, type, dst); at most one edge per key."""

    def __init__(self) -> None:
        self._nodes: dict[str, Node] = {}
        self._edges: dict[tuple[str, str, str], Edge] = {}
        # Adjacency as insertion-ordered dicts used as sets: removal is O(1), order is stable.
        self._out: dict[str, dict[tuple[str, str, str], None]] = defaultdict(dict)
        self._in: dict[str, dict[tuple[str, str, str], None]] = defaultdict(dict)
        self.meta: dict[str, Any] = {"schema_version": SCHEMA_VERSION}
        # What ``fhir.build_graph`` needs to extend this graph in a later call (``graph=g``): the kept
        # copy's ``meta.lastUpdated`` per resource (S4), and the Medication and entered-in-error
        # resources that never become nodes. Builder-side only: not serialised, not hashed, and lost
        # in a JSON round trip.
        self.builder_state: dict[str, Any] = {}

    # ---- nodes -------------------------------------------------------------
    def add_node(self, id: str, label: str, **props: Any) -> Node:
        """Add a node, or merge props into an existing node with the same id and label."""
        props = {k: v for k, v in props.items() if v is not None}
        existing = self._nodes.get(id)
        if existing is None:
            node = Node(id, label, props)
            self._nodes[id] = node
            return node
        if existing.label != label:
            raise GraphError(f"node {id!r} already exists with label {existing.label!r}, not {label!r}")
        for k, v in props.items():
            existing.props.setdefault(k, v)
        return existing

    def remove_node(self, id: str) -> bool:
        """Remove a node and every edge touching it. False when there is no such node."""
        if id not in self._nodes:
            return False
        self.remove_edges(lambda e: True, at=id)
        del self._nodes[id]
        self._out.pop(id, None)
        self._in.pop(id, None)
        return True

    def node(self, id: str) -> Node:
        try:
            return self._nodes[id]
        except KeyError:
            raise GraphError(f"no node {id!r}") from None

    def get(self, id: str) -> Node | None:
        return self._nodes.get(id)

    def __contains__(self, id: object) -> bool:
        return id in self._nodes

    @property
    def nodes(self) -> Iterable[Node]:
        return self._nodes.values()

    def nodes_by_label(self, label: str) -> Iterator[Node]:
        return (n for n in self._nodes.values() if n.label == label)

    # ---- edges -------------------------------------------------------------
    def add_edge(self, src: str, type: str, dst: str, provenance: Provenance, **props: Any) -> Edge:
        """Add an edge. Both endpoints must exist. A repeated (src, type, dst) keeps the first edge."""
        if src not in self._nodes:
            raise GraphError(f"edge {type} source {src!r} is not a node")
        if dst not in self._nodes:
            raise GraphError(f"edge {type} target {dst!r} is not a node")
        key = (src, type, dst)
        existing = self._edges.get(key)
        if existing is not None:
            return existing
        edge = Edge(src, type, dst, provenance, {k: v for k, v in props.items() if v is not None})
        self._edges[key] = edge
        self._out[src][key] = None
        self._in[dst][key] = None
        return edge

    def remove_edge(self, src: str, type: str, dst: str) -> bool:
        key = (src, type, dst)
        if self._edges.pop(key, None) is None:
            return False
        del self._out[src][key]
        del self._in[dst][key]
        return True

    def remove_edges(self, predicate: Callable[[Edge], bool], *, at: str | None = None) -> int:
        """Remove every edge matching ``predicate``; with ``at``, only edges touching that node."""
        if at is None:
            candidates: Iterable[Edge] = self._edges.values()
        else:
            keys = dict.fromkeys([*self._out.get(at, ()), *self._in.get(at, ())])  # a self-loop once
            candidates = [self._edges[k] for k in keys]
        doomed = [e.key for e in candidates if predicate(e)]
        for key in doomed:
            self.remove_edge(*key)
        return len(doomed)

    @property
    def edges(self) -> Iterable[Edge]:
        return self._edges.values()

    def has_edge(self, src: str, type: str, dst: str) -> bool:
        return (src, type, dst) in self._edges

    def out_edges(self, id: str, type: str | None = None) -> list[Edge]:
        return [self._edges[k] for k in self._out.get(id, ()) if type is None or k[1] == type]

    def in_edges(self, id: str, type: str | None = None) -> list[Edge]:
        return [self._edges[k] for k in self._in.get(id, ()) if type is None or k[1] == type]

    def successors(self, id: str, type: str | None = None) -> list[Node]:
        return [self._nodes[e.dst] for e in self.out_edges(id, type)]

    def predecessors(self, id: str, type: str | None = None) -> list[Node]:
        return [self._nodes[e.src] for e in self.in_edges(id, type)]

    # ---- summary & serialisation ------------------------------------------
    def stats(self) -> dict[str, Any]:
        return {
            "nodes": len(self._nodes),
            "edges": len(self._edges),
            "nodes_by_label": dict(sorted(Counter(n.label for n in self._nodes.values()).items())),
            "edges_by_type": dict(sorted(Counter(e.type for e in self._edges.values()).items())),
            "edges_by_kind": dict(
                sorted(Counter(e.provenance.kind.value for e in self._edges.values()).items())
            ),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "meta": self.meta,
            "nodes": [n.to_dict() for n in self._nodes.values()],
            "edges": [e.to_dict() for e in self._edges.values()],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Graph:
        g = cls()
        g.meta = dict(d.get("meta", {}))
        for n in d["nodes"]:
            g.add_node(n["id"], n["label"], **n.get("props", {}))
        for e in d["edges"]:
            g.add_edge(
                e["src"], e["type"], e["dst"], Provenance.from_dict(e["provenance"]), **e.get("props", {})
            )
        return g

    def content_sha256(self) -> str:
        """sha256 of the canonical JSON: nodes by id, edges by key, sorted keys, compact separators.

        The hash covers ``meta`` as well as nodes and edges, so the build counts it holds (the build
        reports, ``time_edges``, ``notes``) are part of it. Graphs with equal nodes, edges and meta give
        the same hash whatever the build order or file layout (results files record it). Equal nodes
        and edges with different meta do not: re-running ``add_time_edges`` on a graph that already has
        chains changes ``meta["time_edges"]["replaced"]`` and so the hash. The inputs are kept as they
        are because every recorded ``graph_sha256`` was computed this way.
        """
        d = self.to_dict()
        d["nodes"] = sorted(d["nodes"], key=lambda n: n["id"])
        d["edges"] = sorted(d["edges"], key=lambda e: (e["src"], e["type"], e["dst"]))
        blob = json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def to_json(self) -> str:
        """The text ``write_json`` writes: compact JSON (D30)."""
        return json.dumps(self.to_dict(), separators=(",", ":")) + "\n"

    @classmethod
    def from_json(cls, text: str) -> Graph:
        """The graph ``read_json`` reads from ``text``."""
        return cls.from_dict(json.loads(text))

    def write_json(self, path: str | Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.to_json())

    @classmethod
    def read_json(cls, path: str | Path) -> Graph:
        return cls.from_json(Path(path).read_text())
