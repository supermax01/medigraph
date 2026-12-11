"""Load a medigraph :class:`~medigraph.graph.Graph` into Neo4j 5, read it back, and query it read-only.

The official ``neo4j`` driver is an optional extra (``uv sync --extra neo4j``) and is imported only by
the functions that talk to a server. Everything that turns a graph into Cypher and parameters
(:func:`node_batches`, :func:`edge_batches`, :func:`schema_from_graph` and the flattening helpers) is
pure Python and needs no driver.

How a graph is stored:

* Every node gets the label ``:Entity`` (one uniqueness constraint on ``id``) plus its medigraph label.
* Properties that Neo4j can store (strings, integers within 64 bits, floats, booleans, and lists whose
  items all have one of those types) are stored as they are. Anything else (maps, nested or mixed
  lists) is stored as a JSON string under ``<key>_json``.
* Nodes with a parseable ``effective_start`` / ``effective_end`` also get ``start_ms`` / ``end_ms``
  (UTC epoch milliseconds, partial dates at their earliest instant), so Cypher can compare times
  across timezone offsets. FHIR strings are kept unchanged for display.
* Edge provenance becomes ``prov_kind``, ``prov_source``, ``prov_path`` and ``prov_rule`` on the
  relationship (empty strings where the provenance has no path or rule).
* One ``:MedigraphMeta`` node records ``schema_version``, ``graph_sha256``
  (:meth:`Graph.content_sha256`), the graph's ``meta`` as ``meta_json``, the node and relationship
  counts per label and type as ``counts_json``, and ``load_complete``.

Labels and relationship types are the only values written into query text; they are checked
against ``^[A-Z][A-Za-z]*$`` and ``^[A-Z][A-Z_]*$`` first. Everything else travels as parameters.

What the safety checks can and cannot see (:func:`database_state`): :func:`load` and :func:`wipe`
refuse a non-empty database that has a node that is neither ``:Entity`` nor ``:MedigraphMeta``, does
not have exactly one ``:MedigraphMeta`` node, or has more ``:Entity`` nodes or relationships (in
total, per label or per type) than the last load recorded in ``counts_json``. A property someone set
or changed on a loaded node or relationship, or a node or relationship swapped for another of the
same label or type, passes those checks, and :func:`wipe` deletes it with the graph.
:func:`read_back` refuses any database whose content no longer hashes to the recorded
``graph_sha256``, so such changes cannot come back as the graph. Loads take no lock: do not run two
loads or wipes against one database at the same time.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

from . import __version__
from .graph import SCHEMA_VERSION, Edge, Graph, Kind, Node, Provenance
from .timeutil import parse

BATCH_SIZE = 5000
ENTITY = "Entity"
META_LABEL = "MedigraphMeta"
JSON_SUFFIX = "_json"
LABEL_RE = re.compile(r"[A-Z][A-Za-z]*")
TYPE_RE = re.compile(r"[A-Z][A-Z_]*")
RESERVED_LABELS = frozenset({ENTITY, META_LABEL})
RESERVED_NODE_KEYS = frozenset({"id", "start_ms", "end_ms"})
PROV_KEYS = ("prov_kind", "prov_source", "prov_path", "prov_rule")
TIME_KEYS = (("effective_start", "start_ms"), ("effective_end", "end_ms"))
CONSTRAINT_NAME = "medigraph_entity_id"

DEFAULT_URI = "bolt://127.0.0.1:7687"
DEFAULT_USER = "neo4j"
URI_ENV = "MEDIGRAPH_NEO4J_URI"
USER_ENV = "MEDIGRAPH_NEO4J_USER"
PASSWORD_ENV = "MEDIGRAPH_NEO4J_PASSWORD"

_INT64_MIN, _INT64_MAX = -(2**63), 2**63 - 1
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MS = timedelta(milliseconds=1)
MISSING_DRIVER = (
    "the Neo4j driver is not installed; install the optional extra with "
    "'uv sync --extra neo4j' (or pip install 'medigraph[neo4j]')"
)


class Neo4jIOError(RuntimeError):
    """A load or read that medigraph refuses or cannot do (refusals, missing extra, bad graph)."""


class MissingDriverError(Neo4jIOError):
    pass


def import_driver() -> ModuleType:
    """The ``neo4j`` package, imported on first use, with a clear error if the extra is missing."""
    try:
        import neo4j
    except ImportError as exc:
        raise MissingDriverError(MISSING_DRIVER) from exc
    return neo4j


def driver_exceptions() -> tuple[type[BaseException], ...]:
    """The driver's own error classes, for callers that turn them into one message."""
    neo4j = import_driver()
    return (neo4j.exceptions.Neo4jError, neo4j.exceptions.DriverError)


# ---- names and values --------------------------------------------------------------------------
def check_label(label: str) -> str:
    """Return ``label`` if it is safe to write into query text, else raise."""
    if not isinstance(label, str) or not LABEL_RE.fullmatch(label):
        raise Neo4jIOError(f"node label {label!r} does not match ^[A-Z][A-Za-z]*$")
    if label in RESERVED_LABELS:
        raise Neo4jIOError(f"node label {label!r} is reserved by the Neo4j loader")
    return label


def check_type(rel_type: str) -> str:
    """Return ``rel_type`` if it is safe to write into query text, else raise."""
    if not isinstance(rel_type, str) or not TYPE_RE.fullmatch(rel_type):
        raise Neo4jIOError(f"relationship type {rel_type!r} does not match ^[A-Z][A-Z_]*$")
    return rel_type


def _scalar(v: Any) -> bool:
    t = type(v)
    if t is int:
        return _INT64_MIN <= v <= _INT64_MAX
    return t in (str, float, bool)


def storable(v: Any) -> bool:
    """True if Neo4j can store ``v`` as a property as it is (no ``_json`` needed)."""
    if _scalar(v):
        return True
    if type(v) is list:
        return all(_scalar(x) and type(x) is type(v[0]) for x in v)
    return False


def to_epoch_ms(value: Any) -> int | None:
    """UTC epoch milliseconds for a FHIR date/dateTime string (sub-millisecond digits are floored)."""
    if not isinstance(value, str):
        return None
    t = parse(value)
    if t is None:
        return None
    return (t - _EPOCH) // _MS


def _dump(owner: str, key: str, value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise Neo4jIOError(f"{owner}: property {key!r} cannot be stored or written as JSON: {exc}") from exc


def _flatten(owner: str, props: Mapping[str, Any], reserved: frozenset[str] | tuple[str, ...]) -> dict:
    out: dict[str, Any] = {}
    for k, v in props.items():
        if not isinstance(k, str):
            raise Neo4jIOError(f"{owner}: property key {k!r} is not a string")
        if k in reserved or k.endswith(JSON_SUFFIX):
            raise Neo4jIOError(f"{owner}: property key {k!r} is reserved by the Neo4j loader")
        if storable(v):
            out[k] = list(v) if type(v) is list else v
        else:
            out[k + JSON_SUFFIX] = _dump(owner, k, v)
    return out


def _unflatten(props: Mapping[str, Any], drop: frozenset[str] | tuple[str, ...]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in props.items():
        if k in drop:
            continue
        if k.endswith(JSON_SUFFIX):
            out[k[: -len(JSON_SUFFIX)]] = json.loads(v)
        else:
            out[k] = v
    return out


def flatten_node(node: Node) -> dict[str, Any]:
    """The parameter row for one node: ``{"id": ..., "props": {...}}``, ready for Neo4j."""
    props = _flatten(node.id, node.props, RESERVED_NODE_KEYS)
    for src, dst in TIME_KEYS:
        ms = to_epoch_ms(node.props.get(src))
        if ms is not None:
            props[dst] = ms
    return {"id": node.id, "props": props}


def flatten_edge(edge: Edge) -> dict[str, Any]:
    """The parameter row for one edge: ``{"src", "dst", "props"}``; props include the provenance."""
    owner = f"({edge.src})-[{edge.type}]->({edge.dst})"
    props = _flatten(owner, edge.props, PROV_KEYS)
    p = edge.provenance
    props.update(prov_kind=p.kind.value, prov_source=p.source, prov_path=p.path, prov_rule=p.rule)
    return {"src": edge.src, "dst": edge.dst, "props": props}


def unflatten_node_props(props: Mapping[str, Any]) -> dict[str, Any]:
    """Inverse of :func:`flatten_node` for the stored properties (drops ``id`` and the ``*_ms`` keys)."""
    return _unflatten(props, RESERVED_NODE_KEYS)


def unflatten_edge_props(props: Mapping[str, Any]) -> tuple[dict[str, Any], Provenance]:
    """Inverse of :func:`flatten_edge`: the edge props and its :class:`Provenance`."""
    prov = Provenance(
        Kind(props["prov_kind"]),
        props["prov_source"],
        props.get("prov_path") or "",
        props.get("prov_rule") or "",
    )
    return _unflatten(props, PROV_KEYS), prov


# ---- batches (pure) ----------------------------------------------------------------------------
def node_cypher(label: str) -> str:
    check_label(label)
    return (
        "UNWIND $rows AS r\n"
        f"MERGE (n:{ENTITY} {{id: r.id}})\n"
        f"SET n:{label}, n += r.props\n"
        "RETURN count(n) AS written"
    )


def edge_cypher(rel_type: str) -> str:
    check_type(rel_type)
    return (
        "UNWIND $rows AS r\n"
        f"MATCH (a:{ENTITY} {{id: r.src}})\n"
        f"MATCH (b:{ENTITY} {{id: r.dst}})\n"
        f"MERGE (a)-[e:{rel_type}]->(b)\n"
        "SET e += r.props\n"
        "RETURN count(e) AS written"
    )


def _chunks(rows: list[dict[str, Any]], size: int) -> Iterator[list[dict[str, Any]]]:
    for i in range(0, len(rows), size):
        yield rows[i : i + size]


def node_batches(g: Graph, batch_size: int = BATCH_SIZE) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """``(cypher, rows)`` per batch of at most ``batch_size`` nodes, one label per batch, ids sorted."""
    by_label: dict[str, list[Node]] = defaultdict(list)
    for n in g.nodes:
        by_label[n.label].append(n)
    for label in sorted(by_label):
        cypher = node_cypher(label)
        rows = [flatten_node(n) for n in sorted(by_label[label], key=lambda n: n.id)]
        for chunk in _chunks(rows, batch_size):
            yield cypher, chunk


def edge_batches(g: Graph, batch_size: int = BATCH_SIZE) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """``(cypher, rows)`` per batch of at most ``batch_size`` edges, one type per batch, keys sorted."""
    by_type: dict[str, list[Edge]] = defaultdict(list)
    for e in g.edges:
        by_type[e.type].append(e)
    for rel_type in sorted(by_type):
        cypher = edge_cypher(rel_type)
        rows = [flatten_edge(e) for e in sorted(by_type[rel_type], key=lambda e: (e.src, e.dst))]
        for chunk in _chunks(rows, batch_size):
            yield cypher, chunk


# ---- schema ------------------------------------------------------------------------------------
def _schema_dict(
    labels: Mapping[str, set[str]], rels: Mapping[str, set[str]], patterns: set[tuple[str, str, str]]
) -> dict[str, Any]:
    return {
        "entity_label": ENTITY,
        "labels": {k: sorted(labels[k]) for k in sorted(labels)},
        "relationship_types": {k: sorted(rels[k]) for k in sorted(rels)},
        "patterns": [list(p) for p in sorted(patterns)],
    }


def schema_from_graph(g: Graph) -> dict[str, Any]:
    """The schema a load of ``g`` creates, computed without Neo4j (same flattening as the loader).

    ``labels`` maps each label to its stored property keys (``id`` included), ``relationship_types``
    each type to its keys (provenance included), and ``patterns`` lists ``[src label, type, dst label]``.
    """
    labels: dict[str, set[str]] = defaultdict(set)
    rels: dict[str, set[str]] = defaultdict(set)
    patterns: set[tuple[str, str, str]] = set()
    for n in g.nodes:
        labels[n.label].update(flatten_node(n)["props"], ("id",))
    for e in g.edges:
        rels[e.type].update(flatten_edge(e)["props"])
        patterns.add((g.node(e.src).label, e.type, g.node(e.dst).label))
    return _schema_dict(labels, rels, patterns)


# ---- settings and connection -------------------------------------------------------------------
def read_env_file(path: str | Path) -> dict[str, str]:
    """``KEY=VALUE`` lines of a ``.env`` file (``#`` comments, ``export`` and quotes allowed)."""
    p = Path(path)
    if not p.is_file():
        return {}
    out: dict[str, str] = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key] = value
    return out


@dataclass(frozen=True)
class Settings:
    uri: str
    user: str
    password: str | None
    password_env: str = PASSWORD_ENV

    def __repr__(self) -> str:  # never show the password
        return f"Settings(uri={self.uri!r}, user={self.user!r}, password_env={self.password_env!r})"


def resolve_settings(
    uri: str | None = None,
    user: str | None = None,
    *,
    password_env: str = PASSWORD_ENV,
    env: Mapping[str, str] | None = None,
) -> Settings:
    """Connection settings: explicit values, then ``env`` (default ``os.environ``), then defaults."""
    env = os.environ if env is None else env
    return Settings(
        uri=uri or env.get(URI_ENV) or DEFAULT_URI,
        user=user or env.get(USER_ENV) or DEFAULT_USER,
        password=env.get(password_env) or None,
        password_env=password_env,
    )


def connect(settings: Settings, **config: Any) -> Any:
    """A driver for ``settings``, with notifications down to INFORMATION enabled (for :func:`explain`)."""
    if not settings.password:
        raise Neo4jIOError(
            f"no Neo4j password: set {settings.password_env} in the environment (or in the .env file)"
        )
    neo4j = import_driver()
    config.setdefault("notifications_min_severity", "INFORMATION")
    return neo4j.GraphDatabase.driver(settings.uri, auth=(settings.user, settings.password), **config)


def wait_for_neo4j(settings: Settings, *, timeout: float = 180.0, interval: float = 2.0) -> float:
    """Block until Neo4j answers ``RETURN 1``; return the seconds waited. Wrong credentials fail at once."""
    neo4j = import_driver()
    exc_mod = neo4j.exceptions
    start = time.monotonic()
    last: BaseException | None = None
    while True:
        try:
            with connect(settings, connection_timeout=min(10.0, max(1.0, timeout))) as driver:
                driver.verify_connectivity()
                with driver.session() as s:
                    s.execute_read(lambda tx: tx.run("RETURN 1").consume())
            return time.monotonic() - start
        except exc_mod.AuthError:
            raise
        except (exc_mod.ServiceUnavailable, exc_mod.SessionExpired, exc_mod.TransientError, OSError) as exc:
            last = exc
        if time.monotonic() - start + interval > timeout:
            raise TimeoutError(f"Neo4j at {settings.uri} did not answer within {timeout:.0f} s: {last}")
        time.sleep(interval)


# ---- talking to a server -----------------------------------------------------------------------
def _quiet_session(driver: Any) -> Any:
    """A session for medigraph's own queries: no server notifications (an empty database would
    otherwise log "label does not exist" warnings for :Entity and :MedigraphMeta)."""
    return driver.session(notifications_min_severity="OFF")


def _write(driver: Any, cypher: str, params: Mapping[str, Any] | None = None) -> tuple[list[dict], Any]:
    def work(tx: Any) -> tuple[list[dict], Any]:
        result = tx.run(cypher, dict(params or {}))
        rows = [r.data() for r in result]
        return rows, result.consume().counters

    with _quiet_session(driver) as s:
        return s.execute_write(work)


def _read_all(driver: Any, cypher: str, params: Mapping[str, Any] | None = None) -> list[dict]:
    """A read query with no timeout (whole-graph reads such as :func:`read_back`)."""

    def work(tx: Any) -> list[dict]:
        return [r.data() for r in tx.run(cypher, dict(params or {}))]

    with _quiet_session(driver) as s:
        return s.execute_read(work)


def run_read(
    driver: Any,
    cypher: str,
    params: Mapping[str, Any] | None = None,
    *,
    timeout_s: float = 10.0,
    quiet: bool = False,
) -> list[dict[str, Any]]:
    """Run ``cypher`` in a read transaction with a server-side timeout; rows as dicts.

    Neo4j rejects any write in a read transaction (``Neo.ClientError.Statement.AccessMode``), and stops
    the transaction after ``timeout_s`` seconds (``...TransactionTimedOutClientConfiguration``).
    ``quiet`` turns off server notifications, which the driver otherwise logs as warnings (for
    example "property key does not exist" when no node has an optional property such as ``negated``);
    use :func:`explain` to collect them instead.
    """
    neo4j = import_driver()

    @neo4j.unit_of_work(timeout=timeout_s)
    def work(tx: Any) -> list[dict[str, Any]]:
        return [r.data() for r in tx.run(cypher, dict(params or {}))]

    with _quiet_session(driver) if quiet else driver.session() as s:
        return s.execute_read(work)


_EXPLAIN_PREFIX = re.compile(r"\s*(EXPLAIN|PROFILE)\b", re.IGNORECASE)


def explain(driver: Any, cypher: str, params: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """``EXPLAIN`` the query (nothing runs) and return the server's notifications.

    Each item comes from ``summary.gql_status_objects`` (notifications only): ``gql_status`` (for
    example ``01N50`` unknown label, ``01N51`` unknown relationship type, ``01N52`` unknown property
    key), ``severity``, ``classification``, ``description`` and ``position`` (line, column and offset
    in ``cypher`` as given). A syntax error raises the driver's ``CypherSyntaxError``. The driver also
    logs each notification on the ``neo4j.notifications`` logger; configure logging to silence it.
    """
    if _EXPLAIN_PREFIX.match(cypher):
        raise ValueError("pass the query without EXPLAIN or PROFILE")
    prefix = "EXPLAIN "

    def work(tx: Any) -> Any:
        return tx.run(prefix + cypher, dict(params or {})).consume()

    with driver.session(notifications_min_severity="INFORMATION") as s:
        summary = s.execute_read(work)
    out = []
    for status in summary.gql_status_objects:
        if not status.is_notification:
            continue
        pos = status.position
        out.append(
            {
                "gql_status": status.gql_status,
                "severity": status.raw_severity,
                "classification": status.raw_classification,
                "description": status.status_description,
                "position": None
                if pos is None
                else {  # positions as in the query the caller passed, without the prefix
                    "line": pos.line,
                    "column": pos.column - len(prefix) if pos.line == 1 else pos.column,
                    "offset": pos.offset - len(prefix),
                },
            }
        )
    return out


def schema(driver: Any) -> dict[str, Any]:
    """The live schema of a loaded graph, in the shape of :func:`schema_from_graph`."""
    labels: dict[str, set[str]] = defaultdict(set)
    rels: dict[str, set[str]] = defaultdict(set)
    rows = _read_all(
        driver,
        f"MATCH (n:{ENTITY}) WITH [l IN labels(n) WHERE l <> '{ENTITY}'] AS ls, keys(n) AS ks "
        "UNWIND ls AS label UNWIND ks AS key RETURN label, collect(DISTINCT key) AS keys",
    )
    for r in rows:
        labels[r["label"]].update(r["keys"])
    patterns = {
        (r["src"], r["type"], r["dst"])
        for r in _read_all(
            driver,
            f"MATCH (a:{ENTITY})-[e]->(b:{ENTITY}) "
            f"RETURN DISTINCT [l IN labels(a) WHERE l <> '{ENTITY}'][0] AS src, type(e) AS type, "
            f"[l IN labels(b) WHERE l <> '{ENTITY}'][0] AS dst",
        )
    }
    for _, rel_type, _ in patterns:
        rels.setdefault(rel_type, set())  # a type with no properties still belongs in the schema
    for r in _read_all(
        driver,
        f"MATCH (:{ENTITY})-[e]->(:{ENTITY}) WITH type(e) AS type, keys(e) AS ks "
        "UNWIND ks AS key RETURN type, collect(DISTINCT key) AS keys",
    ):
        rels[r["type"]].update(r["keys"])
    return _schema_dict(labels, rels, patterns)


def graph_counts(g: Graph) -> dict[str, Any]:
    """The counts a load of ``g`` records on the meta node (``counts_json``)."""
    stats = g.stats()
    return {
        "nodes": stats["nodes"],
        "relationships": stats["edges"],
        "nodes_by_label": stats["nodes_by_label"],
        "relationships_by_type": stats["edges_by_type"],
    }


def _recorded_counts(meta: Mapping[str, Any]) -> dict[str, Any] | None:
    """The meta node's ``counts_json``, or None if it is missing or malformed."""
    try:
        counts = json.loads(meta["counts_json"])
        return {
            "nodes": int(counts["nodes"]),
            "relationships": int(counts["relationships"]),
            "nodes_by_label": {str(k): int(v) for k, v in counts["nodes_by_label"].items()},
            "relationships_by_type": {str(k): int(v) for k, v in counts["relationships_by_type"].items()},
        }
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def count_surplus(
    recorded: Mapping[str, Any] | None,
    *,
    entity_nodes: int,
    nodes_by_label: Mapping[str, int],
    relationships: int,
    relationships_by_type: Mapping[str, int],
) -> tuple[str, ...]:
    """What a database holds beyond the counts its last medigraph load recorded (pure).

    Fewer nodes or relationships than recorded is fine (a load or a wipe that stopped half way);
    more of anything, or a label or type the load never wrote, means someone else added data.
    ``nodes_by_label`` counts :Entity nodes per extra label (a node with two labels counts twice).
    """
    if recorded is None:
        return (f"the {META_LABEL} node records no node and relationship counts to check against",)
    out = []
    if entity_nodes > recorded["nodes"]:
        out.append(f"{entity_nodes} :{ENTITY} nodes where the load wrote {recorded['nodes']}")
    labels = recorded["nodes_by_label"]
    for label, n in sorted(nodes_by_label.items()):
        if n > labels.get(label, 0):
            out.append(f"{n} :{label} nodes where the load wrote {labels.get(label, 0)}")
    if relationships > recorded["relationships"]:
        out.append(f"{relationships} relationships where the load wrote {recorded['relationships']}")
    types = recorded["relationships_by_type"]
    for rel_type, n in sorted(relationships_by_type.items()):
        if n > types.get(rel_type, 0):
            out.append(f"{n} :{rel_type} relationships where the load wrote {types.get(rel_type, 0)}")
    return tuple(out)


@dataclass(frozen=True)
class DatabaseState:
    nodes: int
    medigraph_nodes: int  # :Entity nodes
    meta: dict[str, Any] | None  # the :MedigraphMeta node's properties, if exactly one exists
    meta_nodes: int
    foreign_nodes: int  # nodes that are neither :Entity nor :MedigraphMeta
    surplus: tuple[str, ...] = ()  # beyond the meta node's recorded counts (see count_surplus)

    @property
    def empty(self) -> bool:
        return self.nodes == 0

    @property
    def is_medigraph(self) -> bool:
        """Nothing medigraph cannot account for: one meta node, no node that is not :Entity, and no
        more :Entity nodes or relationships (in total, per label, per type) than the load recorded.
        Property changes on loaded nodes and relationships are not visible here."""
        return self.meta_nodes == 1 and self.foreign_nodes == 0 and not self.surplus


def database_state(driver: Any) -> DatabaseState:
    row = _read_all(
        driver,
        "MATCH (n) RETURN count(n) AS nodes, "
        f"count(CASE WHEN n:{ENTITY} THEN 1 END) AS entity, "
        f"count(CASE WHEN n:{META_LABEL} THEN 1 END) AS meta, "
        f"count(CASE WHEN NOT n:{ENTITY} AND NOT n:{META_LABEL} THEN 1 END) AS foreign",
    )[0]
    meta = None
    surplus: tuple[str, ...] = ()
    if row["meta"] == 1:
        meta = _read_all(driver, f"MATCH (m:{META_LABEL}) RETURN properties(m) AS p")[0]["p"]
        labels = _read_all(
            driver,
            f"MATCH (n:{ENTITY}) UNWIND [l IN labels(n) WHERE l <> '{ENTITY}'] AS label "
            "RETURN label, count(*) AS n",
        )
        types = _read_all(driver, "MATCH ()-[e]->() RETURN type(e) AS type, count(*) AS n")
        surplus = count_surplus(
            _recorded_counts(meta),
            entity_nodes=row["entity"],
            nodes_by_label={r["label"]: r["n"] for r in labels},
            relationships=sum(r["n"] for r in types),
            relationships_by_type={r["type"]: r["n"] for r in types},
        )
    return DatabaseState(row["nodes"], row["entity"], meta, row["meta"], row["foreign"], surplus)


def _foreign_message(state: DatabaseState) -> str:
    found = [
        f"{state.nodes} nodes",
        f"{state.meta_nodes} {META_LABEL} nodes",
        f"{state.foreign_nodes} nodes that are neither :{ENTITY} nor :{META_LABEL}",
        *state.surplus,
    ]
    return (
        f"the database holds data medigraph did not load ({'; '.join(found)}). medigraph loads into and "
        "wipes only an empty database or one holding nothing but its own last load, checked by labels "
        "and by node and relationship counts (property changes are not visible to this check). "
        "Use an empty database."
    )


def wipe(driver: Any, *, batch_size: int = BATCH_SIZE) -> int:
    """Delete a medigraph graph (``:Entity`` and ``:MedigraphMeta`` nodes) and return the count.

    Refuses unless the database is empty or :func:`database_state` finds nothing but medigraph's
    last load. That check cannot see property changes on loaded nodes or relationships; this
    deletes them with the graph.
    """
    state = database_state(driver)
    if not (state.empty or state.is_medigraph):
        raise Neo4jIOError(_foreign_message(state))
    # Mark the load unfinished first, so read_back refuses a half-wiped graph. Then delete the
    # :Entity nodes, and the meta node last, so an interrupted wipe still reads as medigraph's
    # (one meta node, nothing foreign, counts at most the recorded ones) and can be run again.
    _write(driver, f"MATCH (m:{META_LABEL}) SET m.load_complete = false")
    deleted = 0
    while True:
        rows, _ = _write(
            driver,
            f"MATCH (n:{ENTITY}) WITH n LIMIT $limit DETACH DELETE n RETURN count(*) AS deleted",
            {"limit": batch_size},
        )
        deleted += rows[0]["deleted"]
        if rows[0]["deleted"] == 0:
            break
    rows, _ = _write(driver, f"MATCH (m:{META_LABEL}) DETACH DELETE m RETURN count(*) AS deleted")
    return deleted + rows[0]["deleted"]


def ensure_constraint(driver: Any) -> None:
    _write(
        driver,
        f"CREATE CONSTRAINT {CONSTRAINT_NAME} IF NOT EXISTS FOR (n:{ENTITY}) REQUIRE n.id IS UNIQUE",
    )


def _write_meta(driver: Any, g: Graph, sha: str, *, complete: bool) -> None:
    _write(
        driver,
        f"MERGE (m:{META_LABEL} {{name: 'medigraph'}}) "
        "SET m.schema_version = $schema_version, m.graph_sha256 = $sha, m.meta_json = $meta, "
        "m.counts_json = $counts, m.load_complete = $complete, m.medigraph_version = $version",
        {
            "schema_version": str(g.meta.get("schema_version", SCHEMA_VERSION)),
            "sha": sha,
            "meta": _dump(META_LABEL, "meta", g.meta),
            "counts": _dump(META_LABEL, "counts", graph_counts(g)),
            "complete": complete,
            "version": __version__,
        },
    )


def load(driver: Any, g: Graph, *, wipe_first: bool = False, batch_size: int = BATCH_SIZE) -> dict[str, Any]:
    """Load ``g`` with batched ``UNWIND ... MERGE``; loading the same graph again changes nothing.

    Refuses a database where :func:`database_state` finds data medigraph did not load (with or
    without ``wipe_first``), and one that holds a different medigraph graph unless ``wipe_first`` is
    set. Takes no lock: two loads or wipes running against one database at once can leave a mixed
    graph, which :func:`read_back` then refuses.
    Returns counts, including ``nodes_created`` and ``relationships_created`` for this run.
    """
    # Build every batch first: a bad label, type or property fails before anything is written.
    nodes = list(node_batches(g, batch_size))
    edges = list(edge_batches(g, batch_size))
    sha = g.content_sha256()

    state = database_state(driver)
    if not (state.empty or state.is_medigraph):
        raise Neo4jIOError(_foreign_message(state))
    deleted = 0
    if wipe_first:
        deleted = wipe(driver, batch_size=batch_size)
    elif state.meta is not None and state.meta.get("graph_sha256") != sha:
        raise Neo4jIOError(
            f"the database holds a different medigraph graph (graph_sha256 "
            f"{str(state.meta.get('graph_sha256'))[:12]}..., this one {sha[:12]}...); "
            "pass --wipe (wipe_first=True) to replace it"
        )
    ensure_constraint(driver)
    _write_meta(driver, g, sha, complete=False)
    nodes_created = rels_created = 0
    for cypher, rows in nodes:
        out, counters = _write(driver, cypher, {"rows": rows})
        if out[0]["written"] != len(rows):  # pragma: no cover - MERGE always writes every row
            raise Neo4jIOError(f"wrote {out[0]['written']} of {len(rows)} nodes")
        nodes_created += counters.nodes_created
    for cypher, rows in edges:
        out, counters = _write(driver, cypher, {"rows": rows})
        if out[0]["written"] != len(rows):
            raise Neo4jIOError(f"wrote {out[0]['written']} of {len(rows)} relationships; endpoints missing")
        rels_created += counters.relationships_created
    _write_meta(driver, g, sha, complete=True)
    stats = g.stats()
    return {
        "nodes": stats["nodes"],
        "relationships": stats["edges"],
        "nodes_created": nodes_created,
        "relationships_created": rels_created,
        "node_batches": len(nodes),
        "relationship_batches": len(edges),
        "wiped_nodes": deleted,
        "graph_sha256": sha,
        "schema_version": str(g.meta.get("schema_version", SCHEMA_VERSION)),
    }


def read_back(driver: Any) -> Graph:
    """Rebuild the loaded :class:`Graph` from Neo4j (the inverse of :func:`load`).

    Raises :class:`Neo4jIOError` unless the last load finished (``load_complete``) and the rebuilt
    graph hashes to the ``graph_sha256`` that load recorded. A database changed after the load (a
    wipe that stopped half way, another process loading or wiping at the same time, or edits) is
    refused instead of coming back as part of a graph.
    """
    state = database_state(driver)
    if not state.is_medigraph or state.meta is None:
        raise Neo4jIOError("the database holds no complete medigraph load to read back")
    if not state.meta.get("load_complete"):
        raise Neo4jIOError("the last medigraph load did not finish; load it again")
    nodes = _read_all(
        driver,
        f"MATCH (n:{ENTITY}) RETURN n.id AS id, [l IN labels(n) WHERE l <> '{ENTITY}'] AS labels, "
        "properties(n) AS props",
    )
    edges = _read_all(
        driver,
        f"MATCH (a:{ENTITY})-[e]->(b:{ENTITY}) RETURN a.id AS src, type(e) AS type, b.id AS dst, "
        "properties(e) AS props",
    )
    g = Graph()
    g.meta = json.loads(state.meta["meta_json"])
    for r in sorted(nodes, key=lambda r: r["id"]):
        if len(r["labels"]) != 1:
            raise Neo4jIOError(f"node {r['id']!r} has labels {r['labels']}; expected one besides :{ENTITY}")
        g.add_node(r["id"], r["labels"][0], **unflatten_node_props(r["props"]))
    for r in sorted(edges, key=lambda r: (r["src"], r["type"], r["dst"])):
        props, prov = unflatten_edge_props(r["props"])
        g.add_edge(r["src"], r["type"], r["dst"], prov, **props)
    recorded = state.meta.get("graph_sha256")
    got = g.content_sha256()
    if got != recorded:
        raise Neo4jIOError(
            f"the graph in Neo4j ({g.stats()['nodes']} nodes, {g.stats()['edges']} relationships, "
            f"graph_sha256 {got[:12]}...) is not the one the last load recorded "
            f"({str(recorded)[:12]}...): the database changed after that load (a wipe that stopped "
            "half way, another process loading or wiping at the same time, or edits); load it again "
            "with --wipe"
        )
    return g


__all__ = [
    "BATCH_SIZE",
    "ENTITY",
    "META_LABEL",
    "DatabaseState",
    "MissingDriverError",
    "Neo4jIOError",
    "Settings",
    "check_label",
    "check_type",
    "connect",
    "count_surplus",
    "database_state",
    "edge_batches",
    "explain",
    "flatten_edge",
    "flatten_node",
    "graph_counts",
    "import_driver",
    "load",
    "node_batches",
    "read_back",
    "read_env_file",
    "resolve_settings",
    "run_read",
    "schema",
    "schema_from_graph",
    "storable",
    "to_epoch_ms",
    "unflatten_edge_props",
    "unflatten_node_props",
    "wait_for_neo4j",
    "wipe",
]
