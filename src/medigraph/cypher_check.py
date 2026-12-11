"""A static check of a Cypher query against a graph schema, without Neo4j.

Verdicts (:func:`check`):

* ``write_rejected``: the query contains a write or admin clause (``CREATE``, ``MERGE``, ``SET``,
  ``DELETE``, ``REMOVE``, ``DROP``, ``LOAD CSV``, ``CALL dbms…``, ``CALL apoc…``) as a whole word
  outside string literals; a name that only starts with one (``AS created``) or stands in a name's
  place (``c.set``, ``AS set``, ``{set: …}``) is not a write. It is never run.
* ``hallucinated``: it names a label, relationship type or property key that the schema does not
  have anywhere (:func:`medigraph.neo4j_io.schema_from_graph`, plus the loader's own ``:Entity`` and
  ``:MedigraphMeta``).
* ``ok``: neither.

How identifiers are read, after string literals and comments are removed (so a quoted display such as
``'Body mass index (BMI) [Ratio]'`` is never read as a label or property):

* labels and properties in node patterns ``(v:Label {key: …})``, types and properties in relationship
  patterns ``-[r:TYPE|OTHER*1..2 {key: …}]->``, and label tests ``v:Label`` elsewhere;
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

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

IDENT = r"(?:[A-Za-z_][A-Za-z0-9_]*|`[^`]+`)"
_NODE = re.compile(
    rf"(?<![\w`])\(\s*(?P<var>{IDENT})?\s*"
    rf"(?P<labels>(?::\s*!?{IDENT}(?:\s*[:&|]\s*!?{IDENT})*)?)\s*"
    r"(?P<props>\{[^{}]*\})?\s*\)"
)
_REL = re.compile(
    rf"-\s*\[\s*(?P<var>{IDENT})?\s*"
    rf"(?P<types>(?::\s*!?{IDENT}(?:\s*\|\s*:?\s*!?{IDENT})*)?)\s*"
    r"(?P<len>\*\s*\d*\s*(?:\.\.\s*\d*)?)?\s*"
    r"(?P<props>\{[^{}]*\})?\s*\]"
)
_NAME = re.compile(IDENT)
_MAP_KEY = re.compile(rf"(?:^|[{{,])\s*(?P<key>{IDENT})\s*:")
_LABEL_TEST = re.compile(
    rf"(?<![\w`$.:])(?P<var>{IDENT})\s*:\s*(?P<labels>!?{IDENT}(?:\s*[:&|]\s*!?{IDENT})*)"
)
_CHAIN = re.compile(rf"(?<![\w`$.])(?P<chain>{IDENT}(?:\s*\.\s*{IDENT})+)")
_MAP_LITERAL = re.compile(rf"\{{\s*(?:\}}|{IDENT}\s*:|\.\s*{IDENT}|\*)[^{{}}]*\}}")
# A write or admin clause keyword as a whole word (so aliases such as `created`, `settled` or
# `deleted_count` are not writes), and not in a name's place: not a property (`c.set`), a label
# (`:Set`), a parameter (`$set`), an alias (`AS set`) or a map key (`{set: 1}`). Matched on the query
# with its whitespace collapsed to single spaces, so `AS  set` is still an alias.
WRITE_CLAUSES = re.compile(
    r"(?<![\w.:$`])(?<!\bAS )(?P<w>CREATE|MERGE|SET|DELETE|REMOVE|DROP|LOAD\s+CSV|CALL\s+dbms|CALL\s+apoc)"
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
    """Labels and relationship types with their property keys (from ``schema_from_graph``)."""

    labels: Mapping[str, frozenset[str]]
    types: Mapping[str, frozenset[str]]

    @classmethod
    def from_dict(cls, schema: Mapping[str, Any], *, loader: bool = True) -> Schema:
        labels = {k: frozenset(v) for k, v in schema["labels"].items()}
        if loader:
            node_keys = frozenset().union(*labels.values()) if labels else frozenset()
            labels[schema.get("entity_label", "Entity")] = node_keys
            labels.update(LOADER_LABELS)
        types = {k: frozenset(v) for k, v in schema["relationship_types"].items()}
        return cls(labels, types)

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
    writes = sorted({m.group("w").upper() for m in WRITE_CLAUSES.finditer(no_ticks)})

    node_vars: dict[str, set[str]] = {}
    rel_vars: dict[str, set[str]] = {}
    labels_used: list[str] = []
    types_used: list[str] = []
    props: list[tuple[str, str, str]] = []  # (key, kind node|rel, owner description)
    strict: list[tuple[str, set[str], str]] = []  # (key, labels or types, "node"|"rel")

    def blank(m: re.Match[str]) -> str:
        return " " * (m.end() - m.start())

    # relationship patterns first (their brackets cannot hold node patterns), then node patterns
    for m in _REL.finditer(text):
        var = _name(m.group("var")) if m.group("var") else None
        types = [t.lstrip("!") for t in _names(m.group("types") or "")]
        types_used += types
        if var:
            rel_vars.setdefault(var, set()).update(types)
        for key in _map_keys(m.group("props")):
            props.append((key, "rel", var or "?"))
            strict.append((key, set(types), "rel"))
    text = _REL.sub(blank, text)
    for m in _NODE.finditer(text):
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
    text = _NODE.sub(blank, text)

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
