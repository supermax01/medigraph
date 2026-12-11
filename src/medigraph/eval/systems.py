"""The registry of systems ``medigraph eval run`` can evaluate.

A system is any object with ``answer(question) -> SystemAnswer`` (``medigraph.eval.oracle``) and
``close()``; it may also offer ``graph_sha256()``. Per question the runner passes it a read-only mapping
with exactly two keys, ``text`` and ``patient``; everything else a system needs (a graph, a database, a
model) it gets once, from the :class:`RunContext`, when it is created.

Entries are import paths, so this module imports no system code: ``create`` imports the one asked
for. M7 registered ``nl2cypher`` (kind ``system``), and ``rag`` and ``longctx`` (kind ``baseline``).
The post-hoc ``rag-names`` and ``longctx-names`` (added 2026-12-11, after the frozen test-split runs;
docs/runs.md, "Post-hoc measures") are those baselines answering with concept names; they run on
suite v2 only (``Entry.suites``), are labelled post-hoc (``Entry.posthoc``) and are scored by name.

A system may also offer ``describe()`` (recorded in ``config.json`` as ``system_config`` and compared
on ``--resume``), ``row_fields()`` (merged into every prediction row: model digest, graph sha256, lock
hashes) and ``order_by_patient`` (questions are then answered grouped by patient, so a prompt prefix
can be reused).

The runner sets ``RunContext.notes_required`` when the suite's questions need the injected notes
(suite v2). A graph without injected notes then raises (``graph()``), and so do the Cypher oracle on a
database without them and a baseline whose rendered records hold no injected note, because every
answer would be empty. Synthetic data only.
"""

from __future__ import annotations

import importlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ORACLE_NOTE = "graph construction check, not question answering"
INJECTED_TAG = "https://github.com/supermax01/medigraph/synthetic|injected-note-fact"
NOTES_HINT = (
    "build the graph with the injected notes (`medigraph build data/cohort data/cohort/notes -o "
    "out/cohort_notes.json`) and pass it with --graph, or give --cohort data/cohort data/cohort/notes"
)


class NotesMissing(ValueError):
    """Note questions (suite v2) asked of a graph, database or record without the injected notes."""


@dataclass(frozen=True)
class SystemAnswer:
    """What a system returns for one question: answer items, plus anything worth recording."""

    items: list[Any]
    info: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Entry:
    target: str  # "package.module:Class.factory", called with the RunContext
    kind: str  # oracle | system | baseline
    note: str = ""
    suites: tuple[str, ...] | None = None  # the suites it may run on (None: any)
    posthoc: str = ""  # why a post-hoc system was added after the frozen runs ("" for frozen systems)
    base: str = ""  # the frozen system a post-hoc variant derives from (its metrics follow that one's)


REGISTRY: dict[str, Entry] = {
    "oracle-python": Entry("medigraph.eval.oracle:PythonOracle.from_context", "oracle", ORACLE_NOTE),
    "oracle-cypher": Entry("medigraph.eval.oracle:CypherOracle.from_context", "oracle", ORACLE_NOTE),
    "nl2cypher": Entry(
        "medigraph.nl2cypher:NL2Cypher.from_context",
        "system",
        "one local LLM writes Cypher from the question, checked against the schema, run read-only on Neo4j",
    ),
    "rag": Entry(
        "medigraph.baselines.rag:RAG.from_context",
        "baseline",
        "baseline: BM25 over 20-line chunks of the raw-FHIR render, top 8 chunks, one local LLM",
    ),
    "longctx": Entry(
        "medigraph.baselines.longctx:LongContext.from_context",
        "baseline",
        "baseline: the whole raw-FHIR render in context (oldest lines dropped to fit), one local LLM",
    ),
    "rag-names": Entry(
        "medigraph.baselines.names:RAGNames.from_context",
        "baseline",
        "post-hoc baseline: rag's retrieval and settings, answering with concept names (scored by name)",
        suites=("v2",),
        posthoc=(
            "suite v2 answers are scored as codes, but the injected notes the baselines read carry no "
            "codes, so the frozen RAG run could score only by recalling exact SNOMED CT / RxNorm codes"
        ),
        base="rag",
    ),
    "longctx-names": Entry(
        "medigraph.baselines.names:LongContextNames.from_context",
        "baseline",
        "post-hoc baseline: longctx's whole-record context and settings, answering with concept names "
        "(scored by name)",
        suites=("v2",),
        posthoc=(
            "suite v2 answers are scored as codes, but the injected notes the baselines read carry no "
            "codes, so the frozen long-context run could score only by recalling exact SNOMED CT / "
            "RxNorm codes"
        ),
        base="longctx",
    ),
}
LLM_SYSTEMS = ("nl2cypher", "rag", "longctx", "rag-names", "longctx-names")


def base_system(name: str) -> str:
    """The frozen system a registered post-hoc variant derives from, else the name itself."""
    e = REGISTRY.get(name)
    return e.base if e is not None and e.base else name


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
    run_dir: Path | None = None  # the results folder of the run (set by the runner; LLM caches go there)
    notes_required: bool = False  # set by the runner when the questions need the injected notes (v2)
    _graph: Any = None

    def graph(self) -> Any:
        """The graph: read from ``graph_path``, else built from ``cohort`` as ``medigraph build`` does."""
        if self._graph is None:
            from ..graph import Graph

            if self.graph_path is not None:
                self._graph = Graph.read_json(self.graph_path)
            else:
                from ..cli import build

                self._graph = build(self.cohort).graph
        if self.notes_required and not has_injected_notes(self._graph):
            where = self.graph_path or " ".join(map(str, self.cohort))
            raise NotesMissing(f"these questions need the injected notes, but {where} has none: {NOTES_HINT}")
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


def has_injected_notes(g: Any) -> bool:
    """Whether the graph holds a Note tagged ``injected-note-fact`` (what the note questions read)."""
    return any(INJECTED_TAG in (n.props.get("tags") or ()) for n in g.nodes_by_label("Note"))
