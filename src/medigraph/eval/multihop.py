"""Step counts of a Cypher query under D25, read from the query text.

D25: a *step* is a traversal between event nodes, or from an event to a concept, excluding the Patient
scoping edge and the final answer projection. Temporal joins are counted separately. A test template
needs at least 3 steps, at least 2 of them traversals.

How the text is read (``parse``):

* string literals and ``//`` comments are removed first, in one left-to-right scan, so a ``//`` inside
  a string (``'https://...'``) is part of the string, not a comment;
* every relationship pattern between two node patterns, ``(a:A)-[:T]->(b:B)`` or ``<-[:T]-``, is a hop,
  with or without a property map (``-[:CODED_AS {primary: true}]->``);
  a variable's label comes from any node pattern that names one, ``*`` if none does; ``UNWIND xs AS y``
  after ``collect(x) AS xs`` makes ``y`` the same variable as ``x``;
* a hop with a Patient end is a scoping edge and is not counted;
* the answer projection is the last hop, in text order, whose target is the variable the query returns
  as ``answer``; it is not counted;
* a variable-length hop that may have length 0 (``*0..1``) may not be traversed at all, so it is not
  counted (the count is a floor, never an overstatement);
* a temporal join is a comparison (``<``, ``>``, ``<=``, ``>=``, ``=``) whose two sides are both times:
  ``v.start_ms``, or a name bound by ``AS`` to ``min(v.start_ms)``, ``max(v.start_ms)``, ``v.start_ms``
  or another such name. A comparison with a query parameter (``$before_ms``) is a time filter, not a
  join.

All data this repo evaluates on is synthetic.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_LITERAL_OR_COMMENT = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|//[^\n]*")
_NODE = re.compile(r"\(\s*(?P<var>[A-Za-z_]\w*)?\s*(?::\s*(?P<label>[A-Za-z_]\w*))?\s*(?:\{[^{}]*\})?\s*\)")
_REL = re.compile(
    r"\s*(?P<left><)?-\[\s*(?:[A-Za-z_]\w*)?\s*:\s*(?P<type>[A-Z_]+)(?P<len>\*\d*(?:\.\.\d*)?)?\s*"
    r"(?:\{[^{}]*\})?\s*\]-(?P<right>>)?\s*"
)
_ANSWER = re.compile(r"\bRETURN\s+DISTINCT\s+(?P<var>[A-Za-z_]\w*)\.system_uri\b", re.IGNORECASE)
_COLLECT = re.compile(
    r"\bcollect\(\s*(?:DISTINCT\s+)?(?P<x>[A-Za-z_]\w*)\s*\)\s+AS\s+(?P<xs>[A-Za-z_]\w*)", re.I
)
_UNWIND = re.compile(r"\bUNWIND\s+(?P<xs>[A-Za-z_]\w*)\s+AS\s+(?P<y>[A-Za-z_]\w*)", re.IGNORECASE)
_ITEM_AS = re.compile(
    r"(?P<expr>(?:min|max)\(\s*[A-Za-z_]\w*\.start_ms\s*\)|[A-Za-z_]\w*(?:\.start_ms)?)\s+AS\s+(?P<alias>[A-Za-z_]\w*)",
    re.I,
)
_COMPARE = re.compile(
    r"(?<![\w.$])(?P<l>\$?[A-Za-z_]\w*(?:\.\w+)?)\s*(?P<op><=|>=|<>|=~|<|>|=)\s*(?P<r>\$?[A-Za-z_]\w*(?:\.\w+)?)(?![\w(\[])"
)


@dataclass(frozen=True)
class ParsedHop:
    src: str
    src_label: str
    type: str  # with its length suffix for variable-length hops, e.g. CODED_AS*0..1
    dst: str
    dst_label: str

    @property
    def zero_min(self) -> bool:
        return "*" in self.type and (self.type.split("*", 1)[1].startswith("0") or self.type.endswith("*"))


@dataclass(frozen=True)
class Shape:
    hops: tuple[ParsedHop, ...]  # every hop except the Patient scoping edges, in text order
    patient_hops: int
    answer_var: str | None
    answer_hop: ParsedHop | None
    traversals: int
    temporal_joins: int

    @property
    def steps(self) -> int:
        return self.traversals + self.temporal_joins

    @property
    def meets_d25(self) -> bool:
        return self.steps >= 3 and self.traversals >= 2


def clean(cypher: str) -> str:
    """The query with each string literal replaced by ``''`` and each ``//`` comment removed."""
    return _LITERAL_OR_COMMENT.sub(lambda m: "" if m.group().startswith("//") else "''", cypher)


def _aliases(text: str) -> dict[str, str]:
    lists = {m["xs"]: m["x"] for m in _COLLECT.finditer(text)}
    return {m["y"]: lists[m["xs"]] for m in _UNWIND.finditer(text) if m["xs"] in lists}


def _time_names(text: str) -> set[str]:
    names: set[str] = set()
    changed = True
    while changed:
        changed = False
        for m in _ITEM_AS.finditer(text):
            expr, alias = m["expr"], m["alias"]
            if (".start_ms" in expr or expr in names) and alias not in names:
                names.add(alias)
                changed = True
    return names


def _is_time(atom: str, names: set[str]) -> bool:
    return not atom.startswith("$") and (atom.endswith(".start_ms") or atom in names)


def temporal_joins(cypher: str) -> int:
    text = clean(cypher)
    names = _time_names(text)
    return sum(
        1
        for m in _COMPARE.finditer(text)
        if m["op"] not in ("<>", "=~") and _is_time(m["l"], names) and _is_time(m["r"], names)
    )


def parse(cypher: str) -> Shape:
    text = clean(cypher)
    alias = _aliases(text)
    nodes = list(_NODE.finditer(text))
    labels: dict[str, str] = {}
    names: list[str] = []
    for i, m in enumerate(nodes):
        var = alias.get(m["var"], m["var"]) if m["var"] else f"_anon{i}"
        names.append(var)
        if m["label"]:
            labels[var] = m["label"]
    hops: list[ParsedHop] = []
    patient = 0
    for i in range(len(nodes) - 1):
        gap = _REL.fullmatch(text, nodes[i].end(), nodes[i + 1].start())
        if gap is None:
            continue
        a, b = names[i], names[i + 1]
        if gap["left"] and not gap["right"]:
            src, dst = b, a
        elif gap["right"] and not gap["left"]:
            src, dst = a, b
        else:
            raise ValueError(
                f"undirected or doubly directed relationship near {text[nodes[i].start() :][:60]!r}"
            )
        rtype = gap["type"] + (gap["len"] or "")
        if "Patient" in (labels.get(src), labels.get(dst)):
            patient += 1
            continue
        hops.append(ParsedHop(src, "", rtype, dst, ""))
    hops = [ParsedHop(h.src, labels.get(h.src, "*"), h.type, h.dst, labels.get(h.dst, "*")) for h in hops]
    m = _ANSWER.search(text)
    answer_var = alias.get(m["var"], m["var"]) if m else None
    answer_hop = next((h for h in reversed(hops) if h.dst == answer_var), None)
    traversals = sum(1 for h in hops if h is not answer_hop and not h.zero_min)
    return Shape(tuple(hops), patient, answer_var, answer_hop, traversals, temporal_joins(cypher))
