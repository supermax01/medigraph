"""The registry of systems ``medigraph eval run`` can evaluate.

A system is any object with ``answer(question) -> SystemAnswer`` (``medigraph.eval.oracle``) and
``close()``; it may also offer ``graph_sha256()``. Per question the runner passes it a read-only mapping
with exactly two keys, ``text`` and ``patient``; everything else a system needs (a graph, a database, a
model) it gets once, from the :class:`RunContext`, when it is created.

Entries are import paths, so this module imports no system code: ``create`` imports the one asked
for. M7 registers ``nl2cypher``, ``rag`` and ``longctx`` here with :func:`register` (or by adding them
to ``REGISTRY``). Synthetic data only.
"""

from __future__ import annotations

import importlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ORACLE_NOTE = "graph construction check, not question answering"


@dataclass(frozen=True)
class Entry:
    target: str  # "package.module:Class.factory", called with the RunContext
    kind: str  # oracle | system
    note: str = ""


REGISTRY: dict[str, Entry] = {
    "oracle-python": Entry("medigraph.eval.oracle:PythonOracle.from_context", "oracle", ORACLE_NOTE),
    "oracle-cypher": Entry("medigraph.eval.oracle:CypherOracle.from_context", "oracle", ORACLE_NOTE),
}


def register(name: str, target: str, *, kind: str = "system", note: str = "") -> None:
    if name in REGISTRY and REGISTRY[name].target != target:
        raise ValueError(f"system {name!r} is already registered as {REGISTRY[name].target}")
    REGISTRY[name] = Entry(target, kind, note)


class UnknownSystem(ValueError):
    pass


def entry(name: str) -> Entry:
    try:
        return REGISTRY[name]
    except KeyError:
        raise UnknownSystem(f"unknown system {name!r}; known: {', '.join(sorted(REGISTRY))}") from None


def create(name: str, ctx: RunContext) -> Any:
    module, _, attr = entry(name).target.partition(":")
    obj: Any = importlib.import_module(module)
    for part in attr.split("."):
        obj = getattr(obj, part)
    return obj(ctx)


@dataclass
class RunContext:
    """What systems may be built from: a graph file or cohort, Neo4j settings, free-form options."""

    graph_path: Path | None = None
    cohort: list[str] = field(default_factory=lambda: ["data/cohort"])
    env_file: Path = Path(".env")
    neo4j_uri: str | None = None
    neo4j_user: str | None = None
    neo4j_password_env: str = "MEDIGRAPH_NEO4J_PASSWORD"
    options: dict[str, Any] = field(default_factory=dict)
    _graph: Any = None

    def graph(self) -> Any:
        """The graph: read from ``graph_path``, else built from ``cohort`` as ``medigraph build`` does."""
        if self._graph is None:
            from ..graph import Graph

            if self.graph_path is not None:
                self._graph = Graph.read_json(self.graph_path)
            else:
                from ..cli import collect_bundles
                from ..fhir import build_graph
                from ..temporal import add_time_edges

                bundles, _ = collect_bundles(self.cohort)
                g, _ = build_graph(bundles)
                g.meta["time_edges"] = add_time_edges(g)
                self._graph = g
        return self._graph

    def neo4j_driver(self) -> Any:
        from .. import neo4j_io

        neo4j_io.import_driver()
        env = {**neo4j_io.read_env_file(self.env_file), **os.environ}
        settings = neo4j_io.resolve_settings(
            self.neo4j_uri, self.neo4j_user, password_env=self.neo4j_password_env, env=env
        )
        driver = neo4j_io.connect(settings)
        driver.verify_connectivity()
        return driver
