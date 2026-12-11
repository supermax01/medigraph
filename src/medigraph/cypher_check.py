"""A static check of a Cypher query against a graph schema, without Neo4j.

Verdicts (:func:`check`):

* ``write_rejected``: the query contains a write clause (``CREATE``, ``INSERT``, ``MERGE``, ``SET``,
  ``DELETE``, ``REMOVE``, ``DROP``, ``LOAD CSV``), an admin command (``SHOW``, ``GRANT``,
  ``REVOKE``, ``DENY``, ``ALTER``, ``RENAME``, ``TERMINATE``, ``START DATABASE``,
  ``STOP DATABASE``) or a procedure call (``CALL db…``, ``CALL dbms…``, ``CALL apoc…``, any
  ``CALL name…``; a ``CALL { … }`` or ``CALL (x) { … }`` subquery is not a procedure call) as a whole
  word outside string literals. A backticked name is a name, never a keyword (``AS `set```), and
  still names a procedure (``CALL `dbms`.components()`` is a procedure call); a name that only starts
  with one (``AS created``) or stands in a name's place (``c.set``, ``AS set``, ``{set: …}``) is not a
  write. It is never run.
* ``hallucinated``: it names a label, relationship type or property key that the schema does not
  have anywhere (:func:`medigraph.neo4j_io.schema_from_graph`, plus the loader's own ``:Entity`` and
  ``:MedigraphMeta``).
* ``ok``: neither.

How identifiers are read, after string literals and comments are removed (so a quoted display such as
``'Body mass index (BMI) [Ratio]'`` is never read as a label or property):

* labels and properties in node patterns ``(v:Label {key: …})``, types and properties in relationship
  patterns ``-[r:TYPE|OTHER*1..2 {key: …}]->``, and label tests ``v:Label`` elsewhere; a node or
  relationship pattern may end in an inline ``WHERE`` (``(:Label WHERE …)``, ``-[:TYPE WHERE …]->``),
  whose condition is then read like any other ``WHERE``;
* property accesses ``v.key`` **only when ``v`` is bound in a pattern** (or by a label test). A key
  read from any other name (an ``UNWIND`` or ``collect`` alias, a list-comprehension variable) or
  inside a map literal in ``RETURN`` / ``WITH`` is *unknown-skip*: not checked, but counted, and the
  share of property references actually checked is reported as ``coverage``. Function namespaces
  (``date.truncate(…)``) and parameters (``$x.y``) are not property accesses.

Two strengths: the verdict uses **global** names (a property key exists on some label or type, which is
also what Neo4j's ``EXPLAIN`` warnings can see), and ``strict_unknown`` additionally checks a property
on the labels (or types) its variable is bound to. A variable bound without a label is checked
against every node key. The scanner is a set of regular expressions, not a Cypher parser: unusual
syntax (quantified path patterns, a function name followed by a space before its parenthesis) can be
misread. Synthetic data only.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

IDENT = r"(?:[A-Za-z_][A-Za-z0-9_]*|`[^`]+`)"
_NODE_HEAD = (
    rf"(?<![\w`])\(\s*(?P<var>{IDENT})?\s*"
    rf"(?P<labels>(?::\s*!?{IDENT}(?:\s*[:&|]\s*!?{IDENT})*)?)\s*"
    r"(?P<props>\{[^{}]*\})?\s*"
)
_REL_HEAD = (
    rf"-\s*\[\s*(?P<var>{IDENT})?\s*"
    rf"(?P<types>(?::\s*!?{IDENT}(?:\s*\|\s*:?\s*!?{IDENT})*)?)\s*"
    r"(?P<len>\*\s*\d*\s*(?:\.\.\s*\d*)?)?\s*"
    r"(?P<props>\{[^{}]*\})?\s*"
)
_NODE = re.compile(_NODE_HEAD + r"\)")
_REL = re.compile(_REL_HEAD + r"\]")
# check() also reads patterns that end in an inline WHERE (Cypher 5: `(:Label WHERE …)`,
# `-[:TYPE WHERE …]->`); the condition may hold parentheses (node) or brackets (relationship) nested
# two deep. join_shape keeps _NODE and _REL, for which such a pattern is "not understood".
_NODE_CHECK = re.compile(_NODE_HEAD + r"(?P<where>(?i:WHERE)\b(?:[^()]|\((?:[^()]|\([^()]*\))*\))*)?\s*\)")
_REL_CHECK = re.compile(
    _REL_HEAD + r"(?P<where>(?i:WHERE)\b(?:[^\[\]]|\[(?:[^\[\]]|\[[^\[\]]*\])*\])*)?\s*\]"
)
_NAME = re.compile(IDENT)
_MAP_KEY = re.compile(rf"(?:^|[{{,])\s*(?P<key>{IDENT})\s*:")
_LABEL_TEST = re.compile(
    rf"(?<![\w`$.:])(?P<var>{IDENT})\s*:\s*(?P<labels>!?{IDENT}(?:\s*[:&|]\s*!?{IDENT})*)"
)
_CHAIN = re.compile(rf"(?<![\w`$.])(?P<chain>{IDENT}(?:\s*\.\s*{IDENT})+)")
_MAP_LITERAL = re.compile(rf"\{{\s*(?:\}}|{IDENT}\s*:|\.\s*{IDENT}|\*)[^{{}}]*\}}")
# A write clause, admin command or procedure call keyword as a whole word (so aliases such as
# `created`, `settled` or `deleted_count` are not writes), and not in a name's place: not a property
# (`c.set`), a label (`:Set`), a parameter (`$set`), an alias (`AS set`) or a map key (`{set: 1}`).
# `CALL` counts when a name follows it, plain or backticked: every procedure (`db.*`, `dbms.*`,
# `apoc.*`, `` `dbms`.x() ``, …) is rejected, a subquery (`CALL { … }`, `CALL (x) { … }`) is not.
# Matched on the query with each backticked name replaced by ``` `` ``` (so a backticked name is never
# read as a keyword, but still counts as the name after `CALL`) and its whitespace collapsed to single
# spaces, so `AS  set` is still an alias.
WRITE_CLAUSES = re.compile(
    r"(?<![\w.:$`])(?<!\bAS )"
    r"(?P<w>CREATE|INSERT|MERGE|SET|DELETE|REMOVE|DROP|LOAD\s+CSV|SHOW|GRANT|REVOKE|DENY|ALTER|RENAME|"
    r"TERMINATE|START\s+DATABASE|STOP\s+DATABASE|CALL(?=\s*[\w`]))"
    r"\b(?!\s*:)",
    re.IGNORECASE,
)
KEYWORDS = frozenset(
    {"MATCH", "OPTIONAL", "WHERE", "WITH", "RETURN", "UNWIND", "AND", "OR", "NOT", "XOR", "AS", "IN",
     "IS", "NULL", "DISTINCT", "ORDER", "BY", "LIMIT", "SKIP", "CASE", "WHEN", "THEN", "ELSE", "END",
     "TRUE", "FALSE", "ASC", "DESC", "CALL", "YIELD", "EXISTS", "COUNT", "UNION", "ALL", "STARTS",
     "ENDS", "CONTAINS"}
)  # fmt: skip
LOADER_LABELS: dict[str, frozenset[str]] = {
    "MedigraphMeta": frozenset(
        {"schema_version", "graph_sha256", "meta_json", "counts_json", "load_complete", "medigraph_version"}
    ),
}


def _name(token: str) -> str:
    return token[1:-1] if token.startswith("`") and token.endswith("`") else token


def strip_literals(cypher: str) -> str:
    """The query with comments removed and every string literal replaced by ``''``."""
    out: list[str] = []
    i, n = 0, len(cypher)
    while i < n:
        c = cypher[i]
        if c in "'\"":
            j = i + 1
            while j < n and cypher[j] != c:
                j += 2 if cypher[j] == "\\" else 1
            out.append("''")
            i = j + 1
        elif cypher.startswith("//", i):
            j = cypher.find("\n", i)
            i = n if j < 0 else j
        elif cypher.startswith("/*", i):
            j = cypher.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
        elif c == "`":
            j = cypher.find("`", i + 1)
            j = n - 1 if j < 0 else j
            out.append(cypher[i : j + 1])
            i = j + 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


@dataclass(frozen=True)
class Schema:
    """Labels and relationship types with their property keys (from ``schema_from_graph``), and the
    ``(source label, type, target label)`` triples of its ``patterns`` (used by :func:`join_shape`)."""

    labels: Mapping[str, frozenset[str]]
    types: Mapping[str, frozenset[str]]
    patterns: frozenset[tuple[str, str, str]] = frozenset()
    entity: str = "Entity"

    @classmethod
    def from_dict(cls, schema: Mapping[str, Any], *, loader: bool = True) -> Schema:
        labels = {k: frozenset(v) for k, v in schema["labels"].items()}
        entity = schema.get("entity_label", "Entity")
        if loader:
            node_keys = frozenset().union(*labels.values()) if labels else frozenset()
            labels[entity] = node_keys
            labels.update(LOADER_LABELS)
        types = {k: frozenset(v) for k, v in schema["relationship_types"].items()}
        patterns = frozenset((str(s), str(t), str(d)) for s, t, d in schema.get("patterns") or ())
        return cls(labels, types, patterns, entity)

    def node_keys(self) -> frozenset[str]:
        return frozenset().union(*self.labels.values()) if self.labels else frozenset()

    def rel_keys(self) -> frozenset[str]:
        return frozenset().union(*self.types.values()) if self.types else frozenset()


@dataclass
class CheckResult:
    verdict: str  # ok | hallucinated | write_rejected
    writes: list[str] = field(default_factory=list)
    unknown: list[dict[str, str]] = field(default_factory=list)  # absent from the schema everywhere
    strict_unknown: list[dict[str, str]] = field(default_factory=list)  # also: absent on the bound label
    labels: list[str] = field(default_factory=list)
    types: list[str] = field(default_factory=list)
    properties: list[str] = field(default_factory=list)
    checked: int = 0  # property references checked
    skipped: int = 0  # property references not checked (unknown-skip)

    @property
    def coverage(self) -> float:
        total = self.checked + self.skipped
        return 1.0 if total == 0 else self.checked / total

    @property
    def strict_hallucinated(self) -> bool:
        return bool(self.strict_unknown)

    def unknown_kinds(self) -> set[str]:
        """Which kinds of names are unknown: label, type, property (for EXPLAIN agreement)."""
        return {u["kind"] for u in self.unknown}

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "writes": self.writes,
            "unknown": self.unknown,
            "strict_unknown": self.strict_unknown,
            "strict_hallucinated": self.strict_hallucinated,
            "labels": self.labels,
            "types": self.types,
            "properties": self.properties,
            "checked": self.checked,
            "skipped": self.skipped,
            "coverage": round(self.coverage, 6),
        }


def _names(text: str) -> list[str]:
    return [_name(m.group(0)) for m in _NAME.finditer(text)]


def _map_keys(props: str | None) -> list[str]:
    return [_name(m.group("key")) for m in _MAP_KEY.finditer(props)] if props else []


def check(cypher: str, schema: Schema | Mapping[str, Any]) -> CheckResult:
    """Check one query; see the module docstring for what is read and how."""
    sch = schema if isinstance(schema, Schema) else Schema.from_dict(schema)
    text = strip_literals(cypher)
    no_ticks = re.sub(r"\s+", " ", re.sub(r"`[^`]*`", "``", text))
    writes = sorted({re.sub(r"\s+", " ", m.group("w").upper()) for m in WRITE_CLAUSES.finditer(no_ticks)})

    node_vars: dict[str, set[str]] = {}
    rel_vars: dict[str, set[str]] = {}
    labels_used: list[str] = []
    types_used: list[str] = []
    props: list[tuple[str, str, str]] = []  # (key, kind node|rel, owner description)
    strict: list[tuple[str, set[str], str]] = []  # (key, labels or types, "node"|"rel")

    def blank(m: re.Match[str]) -> str:
        """Blank a pattern but keep its inline WHERE condition, which is read like any other WHERE (and
        may itself hold patterns, read on the next pass)."""
        if m.group("where") is None:
            return " " * (m.end() - m.start())
        a, b = m.span("where")
        return " " * (a - m.start()) + m.group("where") + " " * (m.end() - b)

    # relationship patterns first (their brackets cannot hold node patterns), then node patterns; each
    # repeated until none is left, for patterns inside an inline WHERE
    while rels := list(_REL_CHECK.finditer(text)):
        for m in rels:
            var = _name(m.group("var")) if m.group("var") else None
            types = [t.lstrip("!") for t in _names(m.group("types") or "")]
            types_used += types
            if var:
                rel_vars.setdefault(var, set()).update(types)
            for key in _map_keys(m.group("props")):
                props.append((key, "rel", var or "?"))
                strict.append((key, set(types), "rel"))
        text = _REL_CHECK.sub(blank, text)
    while nodes := list(_NODE_CHECK.finditer(text)):
        for m in nodes:
            var = _name(m.group("var")) if m.group("var") else None
            if var and var.upper() in KEYWORDS and not m.group("labels"):
                continue
            labels = [t.lstrip("!") for t in _names(m.group("labels") or "")]
            labels_used += labels
            if var:
                node_vars.setdefault(var, set()).update(labels)
            for key in _map_keys(m.group("props")):
                props.append((key, "node", var or "?"))
                strict.append((key, set(labels), "node"))
        text = _NODE_CHECK.sub(blank, text)

    # map literals (RETURN {a: x.b}, map projections): their property reads are unknown-skip
    skipped = 0
    while True:
        m = _MAP_LITERAL.search(text)
        if m is None:
            break
        skipped += len(_CHAIN.findall(m.group(0)))
        text = text[: m.start()] + " " * (m.end() - m.start()) + text[m.end() :]

    for m in _LABEL_TEST.finditer(text):
        var = _name(m.group("var"))
        if var.upper() in KEYWORDS:
            continue
        labels = [t.lstrip("!") for t in _names(m.group("labels"))]
        labels_used += labels
        if var not in rel_vars:
            node_vars.setdefault(var, set()).update(labels)

    for m in _CHAIN.finditer(text):
        after = text[m.end() :].lstrip()
        if after.startswith("("):  # a namespaced function: date.truncate(...), apoc.coll.sum(...)
            continue
        parts = [_name(p.strip()) for p in m.group("chain").split(".")]
        var, key = parts[0], parts[1]
        if var in node_vars:
            props.append((key, "node", var))
            strict.append((key, node_vars[var], "node"))
        elif var in rel_vars:
            props.append((key, "rel", var))
            strict.append((key, rel_vars[var], "rel"))
        else:
            skipped += 1

    unknown: list[dict[str, str]] = []
    for lab in sorted(set(labels_used)):
        if lab not in sch.labels:
            unknown.append({"kind": "label", "name": lab})
    for t in sorted(set(types_used)):
        if t not in sch.types:
            unknown.append({"kind": "type", "name": t})
    all_keys = sch.node_keys() | sch.rel_keys()
    for key in sorted({k for k, _, _ in props}):
        if key not in all_keys:
            unknown.append({"kind": "property", "name": key})
    strict_unknown = list(unknown)
    seen = {(u["kind"], u["name"]) for u in unknown}
    for key, owners, kind in strict:
        if key not in all_keys:
            continue  # already unknown everywhere
        known_owners = [o for o in owners if o in (sch.labels if kind == "node" else sch.types)]
        if known_owners:
            pool = frozenset().union(
                *((sch.labels if kind == "node" else sch.types)[o] for o in known_owners)
            )
        else:
            pool = sch.node_keys() if kind == "node" else sch.rel_keys()
        if key not in pool:
            owner = "|".join(sorted(owners)) or kind
            item = ("property", f"{owner}.{key}")
            if item not in seen:
                seen.add(item)
                strict_unknown.append({"kind": "property", "name": f"{owner}.{key}"})

    verdict = "write_rejected" if writes else ("hallucinated" if unknown else "ok")
    return CheckResult(
        verdict=verdict,
        writes=writes,
        unknown=unknown,
        strict_unknown=strict_unknown,
        labels=sorted(set(labels_used)),
        types=sorted(set(types_used)),
        properties=sorted({k for k, _, _ in props}),
        checked=len(props),
        skipped=skipped,
    )


def describe(result: CheckResult) -> str:
    """A one-line problem statement for a repair prompt (empty when the query is ok)."""
    if result.verdict == "write_rejected":
        return f"it writes to the database ({', '.join(result.writes)}); only read queries are allowed"
    if result.verdict == "hallucinated":
        names = ", ".join(f"{u['kind']} {u['name']}" for u in result.unknown)
        return f"it uses names that are not in the schema: {names}"
    return ""


# ---- join shape (a post-hoc measure, added 2026-12-11 after the frozen test-split runs) -------------
#
# The hallucination verdict above only asks whether each name exists. A query can use only real names
# and still join them in a way the graph never does, e.g. ``(enc:Encounter)-[:PRESCRIBED]->(rx)`` where
# the graph has ``(:Patient)-[:PRESCRIBED]->(:MedicationRequest)-[:DURING]->(:Encounter)``; such a query
# passes the name check and returns nothing. :func:`join_shape` checks every relationship pattern whose
# two endpoint labels are known against the schema's ``(source label, type, target label)`` triples
# (``patterns`` of ``schema_from_graph``; the live ``neo4j_io.schema`` returns the same triples).
SHAPE_VERDICTS = ("shape_ok", "wrong_direction", "wrong_endpoints", "unchecked")
_CONNECTOR = re.compile(r"\s*(?P<left><)?\s*-\s*(?:\[(?P<body>[^\[\]]*)\])?\s*-\s*(?P<right>>)?\s*")
_REL_BODY = re.compile(
    rf"\s*(?P<var>{IDENT})?\s*"
    rf"(?P<types>(?::\s*!?{IDENT}(?:\s*\|\s*:?\s*!?{IDENT})*)?)\s*"
    r"(?P<len>\*\s*\d*\s*(?:\.\.\s*\d*)?)?\s*"
    r"(?P<props>\{[^{}]*\})?\s*"
)
_TOKEN = re.compile(rf"(?P<neg>!?)\s*(?P<name>{IDENT})")
_UNWIND_AS = re.compile(rf"\bUNWIND\s+(?P<x>{IDENT})\s+AS\s+(?P<y>{IDENT})", re.IGNORECASE)
# Clause keywords that bound a scope, read only at the top level (outside every bracket and brace) and
# not in a name's place (`x.with`, `:Union`, `$with`, `{with: 1}`, `AS with`); `STARTS WITH` and
# `ENDS WITH` are string operators, not clauses.
_NOT_A_NAME = r"(?<![\w.:$`])"
_KW_UNION = re.compile(_NOT_A_NAME + r"UNION(?:\s+ALL)?\b(?!\s*:)", re.IGNORECASE)
_KW_WITH = re.compile(_NOT_A_NAME + r"WITH\b(?!\s*:)", re.IGNORECASE)
_KW_AFTER_WITH = re.compile(  # where a WITH's projection list ends
    _NOT_A_NAME + r"(?:WHERE|ORDER\s+BY|SKIP|LIMIT|OPTIONAL\s+MATCH|MATCH|UNWIND|CALL|RETURN|WITH|UNION|"
    r"CREATE|MERGE|DELETE|DETACH|SET|REMOVE|FOREACH|LOAD\s+CSV|FINISH)\b(?!\s*:)",
    re.IGNORECASE,
)
_SUBQUERY_OPEN = re.compile(  # CALL { … }, CALL (x) { … }, EXISTS { … }, COUNT { … }, COLLECT { … }
    _NOT_A_NAME + r"(?:CALL|EXISTS|COUNT|COLLECT)\s*(?:\([^()]*\)\s*)?\{", re.IGNORECASE
)
_PREV_WORD = re.compile(rf"(?P<w>{IDENT})\s*$")
_ITEM_VAR = re.compile(rf"\s*(?P<x>{IDENT})\s*")
_ITEM_ALIAS = re.compile(rf"\s*(?P<x>{IDENT})\s+AS\s+(?P<y>{IDENT})\s*", re.IGNORECASE)
_ITEM_COLLECT = re.compile(
    rf"\s*collect\s*\(\s*(?:DISTINCT\s+)?(?P<x>{IDENT})\s*\)\s+AS\s+(?P<y>{IDENT})\s*", re.IGNORECASE
)
_ITEM_OTHER = re.compile(rf".*\bAS\s+(?P<y>{IDENT})\s*", re.IGNORECASE | re.DOTALL)
# A bracketless relationship (`-->`, `<--`, `--`) between the closing and opening parentheses of two node
# patterns; bracketed ones are found with _REL. Used to count relationships no pattern was read for.
_BARE_REL = re.compile(r"(?<=\))\s*(?P<left><)?\s*-\s*-\s*(?P<right>>)?\s*(?=\()")
_REL_TAIL = re.compile(r"\s*-\s*(?P<right>>)?")
_UNCHECKED_NO_TYPE = "no relationship type (any type matches)"
_UNCHECKED_NO_LABEL = "an endpoint has no label in its scope"
_UNCHECKED_UNKNOWN = "a label or type not in the schema (the hallucination rate counts it)"
_UNCHECKED_LONG = "a variable-length path of more than one hop (the labels in between are unknown)"
_UNCHECKED_UNREAD = "relationship pattern not understood"


def _tokens(expr: str | None) -> tuple[list[str], bool]:
    """The positive names of a label or type expression, and whether it negates any (``!X``)."""
    names: list[str] = []
    negated = False
    for m in _TOKEN.finditer(expr or ""):
        if m.group("neg"):
            negated = True
        else:
            names.append(_name(m.group("name")))
    return names, negated


def _hops(spec: str | None) -> tuple[int, int | None]:
    """(min, max) hops of a relationship pattern: ``(1, 1)`` when fixed, ``max`` None when unbounded.
    ``*`` is 1 or more, ``*3`` exactly 3, ``*..3`` 1 to 3, ``*0..1`` 0 or 1, ``*2..`` 2 or more."""
    if not spec:
        return 1, 1
    s = re.sub(r"\s+", "", spec)[1:]
    if not s:
        return 1, None
    if ".." in s:
        lo, hi = s.split("..", 1)
        return (int(lo) if lo else 1), (int(hi) if hi else None)
    return int(s), int(s)


@dataclass
class ShapeResult:
    """The join-shape verdict of one query and of each of its relationship patterns.

    ``verdict``: ``wrong_endpoints`` when some checked pattern has no triple with its type between its
    labels in either direction; else ``wrong_direction`` when some checked pattern exists only reversed;
    else ``shape_ok`` when at least one pattern was checked; else ``unchecked``.
    """

    verdict: str
    patterns: list[dict[str, Any]] = field(default_factory=list)

    def count(self, verdict: str) -> int:
        return sum(p["verdict"] == verdict for p in self.patterns)

    @property
    def checked(self) -> int:
        return len(self.patterns) - self.count("unchecked")

    @property
    def coverage(self) -> float | None:
        return self.checked / len(self.patterns) if self.patterns else None

    @property
    def wrong(self) -> bool:
        return bool(self.count("wrong_direction") or self.count("wrong_endpoints"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "patterns": self.patterns,
            "checked": self.checked,
            "unchecked": self.count("unchecked"),
            "wrong_direction": self.count("wrong_direction"),
            "wrong_endpoints": self.count("wrong_endpoints"),
        }


def _depths(masked: str) -> list[int]:
    """The bracket depth (``()``, ``[]``, ``{}`` together) in front of each character."""
    out, d = [], 0
    for c in masked:
        if c in ")]}":
            d = max(d - 1, 0)
        out.append(d)
        if c in "([{":
            d += 1
    return out


def _top_level(
    rx: re.Pattern[str], masked: str, depth: list[int], start: int, end: int
) -> list[re.Match[str]]:
    """Matches of a clause keyword outside every bracket, and not after ``AS``, ``STARTS`` or ``ENDS``."""
    out = []
    for m in rx.finditer(masked, start, end):
        if depth[m.start()] != 0:
            continue
        prev = _PREV_WORD.search(masked, start, m.start())
        if prev is not None and prev.group("w").upper() in {"AS", "STARTS", "ENDS"}:
            continue
        out.append(m)
    return out


def _split_top(masked: str, depth: list[int], start: int, end: int) -> list[str]:
    """``masked[start:end]`` split at its top-level commas."""
    parts, last = [], start
    for i in range(start, end):
        if masked[i] == "," and depth[i] == 0:
            parts.append(masked[last:i])
            last = i + 1
    parts.append(masked[last:end])
    return parts


def _subquery_spans(masked: str) -> list[tuple[int, int]]:
    """The ``{…}`` bodies of ``CALL``, ``EXISTS``, ``COUNT`` and ``COLLECT`` subqueries."""
    spans = []
    for m in _SUBQUERY_OPEN.finditer(masked):
        d, i = 0, m.end() - 1
        while i < len(masked):
            if masked[i] == "{":
                d += 1
            elif masked[i] == "}":
                d -= 1
                if d == 0:
                    break
            i += 1
        spans.append((m.end() - 1, i + 1))
    return spans


@dataclass
class _Carry:
    """What one ``WITH`` passes on: every variable (``*``), these same-name variables, and aliases."""

    star: bool = False
    same: list[str] = field(default_factory=list)
    aliases: list[tuple[str, str]] = field(default_factory=list)  # (old name, new name): labels flow on
    fresh: list[str] = field(default_factory=list)  # new names of other expressions: no labels


def _carry(items: list[str]) -> _Carry:
    out = _Carry()
    for i, item in enumerate(items):
        if i == 0:
            item = re.sub(r"^\s*DISTINCT\b", "", item, flags=re.IGNORECASE)
        if item.strip() == "*":
            out.star = True
        elif (m := _ITEM_VAR.fullmatch(item)) is not None:
            if m.group("x").upper() not in KEYWORDS:
                out.same.append(_name(m.group("x")))
        elif (m := _ITEM_ALIAS.fullmatch(item) or _ITEM_COLLECT.fullmatch(item)) is not None:
            x, y = _name(m.group("x")), _name(m.group("y"))
            if x == y:
                out.same.append(x)
            else:
                out.aliases.append((x, y))
        elif (m := _ITEM_OTHER.fullmatch(item)) is not None:
            out.fresh.append(_name(m.group("y")))
    return out


def _endpoint_labels(text: str, nodes: list[re.Match[str]]) -> list[set[str]]:
    """The labels each node pattern of ``nodes`` may have (``text`` has its literals stripped): its own,
    plus those bound to its variable **in the same scope**.

    Scopes: each ``UNION`` branch is its own query. Within one, every top-level ``WITH`` starts a new
    scope that keeps only the variables it projects: ``WITH x`` (the same variable: labels are shared
    both ways), ``WITH x AS y`` and ``WITH collect(x) AS y`` (labels of ``x`` reach ``y``), ``WITH *``
    (all). Any other variable named after a ``WITH`` is a new one. Within a scope, labels come from node
    patterns and label tests (``WHERE x:Label``) and reach ``y`` through ``UNWIND xs AS y``. A node
    pattern inside a subquery body (``CALL { … }``, ``EXISTS { … }``, ``COUNT { … }``,
    ``COLLECT { … }``), whose scoping is not modelled, has only its own labels, and labels written
    there reach nothing outside it.
    """
    masked = re.sub(r"`[^`]*`", lambda m: "`" + "_" * (len(m.group(0)) - 2) + "`", text)
    depth = _depths(masked)
    subqueries = _subquery_spans(masked)

    def in_subquery(pos: int) -> bool:
        return any(a <= pos < b for a, b in subqueries)

    def blank(m: re.Match[str]) -> str:
        return " " * (m.end() - m.start())

    rest = _NODE.sub(blank, _REL.sub(blank, text))
    while (lit := _MAP_LITERAL.search(rest)) is not None:  # {key: value} is not a label test
        rest = rest[: lit.start()] + " " * (lit.end() - lit.start()) + rest[lit.end() :]
    # (position, variable, labels) bindings, and (position, from, to) UNWIND links
    binds: list[tuple[int, str, list[str]]] = [
        (m.start(), _name(m.group("var")), _tokens(m.group("labels"))[0]) for m in nodes if m.group("var")
    ]
    binds += [
        (m.start(), _name(m.group("var")), _tokens(m.group("labels"))[0])
        for m in _LABEL_TEST.finditer(rest)
        if m.group("var").upper() not in KEYWORDS
    ]
    unwinds = [(m.start(), _name(m.group("x")), _name(m.group("y"))) for m in _UNWIND_AS.finditer(text)]
    binds = [b for b in binds if not in_subquery(b[0])]
    unwinds = [u for u in unwinds if not in_subquery(u[0])]

    cuts = [0, *(m.end() for m in _top_level(_KW_UNION, masked, depth, 0, len(masked))), len(masked) + 1]
    ids: dict[tuple[int, str], int] = {}  # (scope, variable) -> identity; scopes numbered across the query
    labels: dict[int, set[str]] = {}
    edges: list[tuple[int, int]] = []
    scope_starts: list[int] = []  # the first position of each scope, in order
    counter = itertools.count()

    def ident(scope: int, var: str) -> int:
        if (scope, var) not in ids:
            ids[(scope, var)] = next(counter)
        return ids[(scope, var)]

    for p0, p1 in itertools.pairwise(cuts):
        end = min(p1, len(masked))
        # scope boundaries: where each top-level WITH's projection list ends; the list itself is read in
        # the scope before it (its expressions use that scope's variables)
        bounds = [p0]
        carries: list[_Carry] = []
        for w in _top_level(_KW_WITH, masked, depth, p0, end):
            nxt = _top_level(_KW_AFTER_WITH, masked, depth, w.end(), end)
            stop = nxt[0].start() if nxt else end
            if stop <= bounds[-1]:
                continue
            carries.append(_carry(_split_top(masked, depth, w.end(), stop)))
            bounds.append(stop)
        bounds.append(end)
        first = len(scope_starts)
        for k, (s0, s1) in enumerate(itertools.pairwise(bounds)):
            scope = first + k
            scope_starts.append(s0)
            if k:
                c, prev = carries[k - 1], scope - 1
                carried = [v for (sc, v) in list(ids) if sc == prev] if c.star else c.same
                for v in carried:
                    ids[(scope, v)] = ident(prev, v)
                for x, y in c.aliases:
                    edges.append((ident(prev, x), ident(scope, y)))
                for y in c.fresh:
                    ident(scope, y)
            for pos, var, labs in binds:
                if s0 <= pos < s1:
                    labels.setdefault(ident(scope, var), set()).update(labs)
            for pos, x, y in unwinds:
                if s0 <= pos < s1:
                    edges.append((ident(scope, x), ident(scope, y)))
    changed = True
    while changed:
        changed = False
        for a, b in edges:
            new = labels.get(a, set()) - labels.get(b, set())
            if new:
                labels.setdefault(b, set()).update(new)
                changed = True

    out = []
    for m in nodes:
        own = set(_tokens(m.group("labels"))[0])
        if m.group("var") and not in_subquery(m.start()):
            scope = max(i for i, s in enumerate(scope_starts) if s <= m.start())
            own |= labels.get(ident(scope, _name(m.group("var"))), set())
        out.append(own)
    return out


def join_shape(cypher: str, schema: Schema | Mapping[str, Any]) -> ShapeResult:
    """Check each relationship pattern ``(a)-[:T]->(b)`` of a query against the schema's triples.

    How it reads the query (after string literals and comments are removed, with the regular
    expressions of :func:`check`, so the same limits apply: it is not a Cypher parser):

    * A *pattern* is a relationship between two node patterns in a chain, in ``MATCH``, ``WHERE``,
      ``EXISTS`` or a pattern comprehension alike: ``-[..]->``, ``<-[..]-``, ``-[..]-`` and the
      bracketless ``-->``, ``<--``, ``--``.
    * An endpoint's labels are the labels written in its node pattern plus every label bound to its
      variable **in the same scope** (node patterns, label tests such as ``WHERE x:Condition``, and
      through ``WITH x``, ``WITH x AS y``, ``WITH collect(x) AS y`` and ``UNWIND xs AS y``). Each
      ``UNION`` branch is its own scope, and a ``WITH`` keeps only the variables it projects: a name
      that a ``WITH`` drops and a later clause uses again is a new, unlabelled node. Inside a subquery
      body (``CALL { … }``, ``EXISTS { … }``) only the labels written in the node pattern count (see
      :func:`_endpoint_labels`). The loader's ``Entity`` label, which every node has, is ignored.
    * Several labels on one endpoint (``(x:A:B)``, ``(x:A|B)``, or a variable that is bound to different
      labels in different clauses of one scope) and several types (``[:T|U]``) count as one match when
      **any** combination is a schema triple. This is lenient on purpose: the check does not call a join
      wrong because of a label it cannot place.
    * A pattern is ``unchecked`` (and lowers coverage) when an endpoint has no label, the relationship
      has no type, a label or type is not in the schema (that is a hallucination, counted by the
      hallucination rate instead), or it is a variable-length path that may be longer than one hop
      (``*``, ``*1..3``, ``*2``): the labels of the nodes in between are unknown.
    * Every relationship in the query counts, including one whose neighbouring node pattern the
      expressions cannot read (an inline ``WHERE`` such as ``(e:Encounter WHERE e.id = 1)``, a nested
      map ``{x: {y: 1}}``): it is ``unchecked``, "relationship pattern not understood", so it lowers
      coverage instead of disappearing from the total.
    * Variable-length paths of at most one hop (``*0..1``, ``*1``, ``*..1``) are checked as one hop; one
      that may have length 0 (``*0..1``) is also ``shape_ok`` when its two endpoints share a label (the
      zero-length match is one node), and ``*0`` alone is only that.
    * Directed: ``shape_ok`` when the triple exists in the arrow's direction, ``wrong_direction`` when
      only the reversed triple exists, ``wrong_endpoints`` when neither does (no relationship of that
      type joins those labels either way). Undirected (``-[..]-``, or arrows on both ends):
      ``shape_ok`` when either direction exists, else ``wrong_endpoints``.
    """
    sch = schema if isinstance(schema, Schema) else Schema.from_dict(schema)
    text = strip_literals(cypher)
    nodes = list(_NODE.finditer(text))
    bound = _endpoint_labels(text, nodes)
    known_labels = set(sch.labels) - {sch.entity}

    def endpoint(i: int) -> set[str]:
        return bound[i] - {sch.entity}

    def written(labels: set[str] | None) -> str:
        if labels is None:  # a node pattern that was not read
            return "(?)"
        return "(" + (":" + "|".join(sorted(labels)) if labels else "") + ")"

    def shown(left: set[str] | None, types: list[str], spec: str, arrow: str, right: set[str] | None) -> str:
        rel = "[" + (":" + "|".join(types) if types else "") + spec + "]"
        return written(left) + {"->": f"-{rel}->", "<-": f"<-{rel}-", "-": f"-{rel}-"}[arrow] + written(right)

    def direction(left: str | None, right: str | None) -> str:
        return "<-" if left and not right else "->" if right and not left else "-"

    found: list[tuple[int, dict[str, Any]]] = []  # (position, pattern), sorted by position at the end
    gaps: list[tuple[int, int]] = []
    for i, (a, b) in enumerate(itertools.pairwise(nodes)):
        gap = _CONNECTOR.fullmatch(text, a.end(), b.start())
        if gap is None:
            continue
        gaps.append((a.end(), b.start()))
        left, right = endpoint(i), endpoint(i + 1)
        arrow = direction(gap.group("left"), gap.group("right"))
        body = _REL_BODY.fullmatch(gap.group("body") or "")
        types = _tokens(body.group("types"))[0] if body else []
        spec = re.sub(r"\s+", "", body.group("len")) if body and body.group("len") else ""
        verdict, reason = _pattern_verdict(sch, known_labels, body, types, left, right, arrow)
        found.append((a.end(), {"pattern": shown(left, types, spec, arrow, right), "verdict": verdict,
                                "reason": reason}))  # fmt: skip

    def read(start: int, end: int) -> bool:
        return any(g0 <= start and end <= g1 for g0, g1 in gaps)

    # every relationship no pattern was read for (next to a node pattern the expressions cannot read)
    for m in _REL.finditer(text):
        if read(m.start(), m.end()):
            continue
        before = text[: m.start()].rstrip()
        tail = _REL_TAIL.match(text, m.end())
        types = _tokens(m.group("types"))[0]
        spec = re.sub(r"\s+", "", m.group("len") or "")
        arrow = direction("<" if before.endswith("<") else None, tail.group("right") if tail else None)
        found.append((m.start(), {"pattern": shown(None, types, spec, arrow, None), "verdict": "unchecked",
                                  "reason": _UNCHECKED_UNREAD}))  # fmt: skip
    for m in _BARE_REL.finditer(text):
        if not read(m.start(), m.end()):
            arrow = direction(m.group("left"), m.group("right"))
            found.append((m.start(), {"pattern": shown(None, [], "", arrow, None), "verdict": "unchecked",
                                      "reason": _UNCHECKED_UNREAD}))  # fmt: skip
    out = [p for _, p in sorted(found, key=lambda x: x[0])]
    res = ShapeResult("unchecked", out)
    if res.count("wrong_endpoints"):
        res.verdict = "wrong_endpoints"
    elif res.count("wrong_direction"):
        res.verdict = "wrong_direction"
    elif res.checked:
        res.verdict = "shape_ok"
    return res


def _pattern_verdict(
    sch: Schema,
    known_labels: set[str],
    body: re.Match[str] | None,
    types: list[str],
    left: set[str],
    right: set[str],
    arrow: str,
) -> tuple[str, str | None]:
    if body is None:
        return "unchecked", _UNCHECKED_UNREAD
    if not types:
        return "unchecked", _UNCHECKED_NO_TYPE
    if not left or not right:
        return "unchecked", _UNCHECKED_NO_LABEL
    kt = [t for t in types if t in sch.types]
    kl, kr = left & known_labels, right & known_labels
    if not kt or not kl or not kr:
        return "unchecked", _UNCHECKED_UNKNOWN
    lo, hi = _hops(body.group("len"))
    if hi is None or hi > 1:
        return "unchecked", _UNCHECKED_LONG
    zero = lo == 0 and bool(kl & kr)  # a zero-length match: both ends are the same node
    if hi == 0:
        return ("shape_ok", None) if zero else ("wrong_endpoints", "a zero-length path joins two labels")
    src, dst = (kr, kl) if arrow == "<-" else (kl, kr)

    def exists(s_labels: set[str], d_labels: set[str]) -> bool:
        return any((s, t, d) in sch.patterns for s in s_labels for t in kt for d in d_labels)

    forward = exists(src, dst) or (arrow == "-" and exists(dst, src))
    if forward or zero:
        return "shape_ok", None
    if arrow != "-" and exists(dst, src):
        return "wrong_direction", "the schema has this relationship only in the other direction"
    return "wrong_endpoints", "the schema has no relationship of this type between these labels"
