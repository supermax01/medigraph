"""The post-hoc join-shape check (added 2026-12-11) reads ``(source label, type, target label)`` triples from
``schema_from_graph``; on a live Neo4j the same triples come back from ``neo4j_io.schema``, for the
committed synthetic cohort graph and for the graph built with its injected notes. On the live database,
the committed NL→Cypher run's join-shape verdicts are also the same with the live schema. Run with
``pytest -m neo4j``. Synthetic data only.
"""

from __future__ import annotations

import json

import pytest

from medigraph import neo4j_io
from medigraph.cypher.templates import TEMPLATES
from medigraph.cypher_check import Schema, join_shape
from tests.conftest import ROOT
from tests.test_cypher_check import NOTE_TIDS

pytestmark = pytest.mark.neo4j


def triples(schema: dict) -> set[tuple[str, str, str]]:
    return {(s, t, d) for s, t, d in schema["patterns"]}


@pytest.mark.parametrize("which", ["cohort", "cohort_notes"])
def test_live_schema_triples_equal_schema_from_graph(request, neo4j_driver, which) -> None:
    g = request.getfixturevalue(which).graph
    neo4j_io.wipe(neo4j_driver)
    neo4j_io.load(neo4j_driver, g)
    live, offline = neo4j_io.schema(neo4j_driver), neo4j_io.schema_from_graph(g)
    assert triples(live) == triples(offline) and len(triples(live)) == len(live["patterns"])
    assert triples(live)  # 68 on the cohort graph, 70 with the notes
    if which == "cohort_notes":
        assert ("Mention", "MENTIONED_IN", "Note") in triples(live)
        assert ("Note", "MENTIONED_IN", "Mention") not in triples(live)
    # the canonical queries are shape_ok on the live schema too, and so are the verdicts of the committed run
    sch = Schema.from_dict(live)
    for tid, tpl in TEMPLATES.items():
        if (tid in NOTE_TIDS) == (which == "cohort_notes"):
            assert join_shape(tpl.cypher, sch).verdict == "shape_ok", tid
    run = ROOT / "results" / ("nl2cypher-v2" if which == "cohort_notes" else "nl2cypher-v1")
    ph = json.loads((run / "posthoc.json").read_text(encoding="utf-8"))
    rows = {
        r["qid"]: r for r in (json.loads(x) for x in (run / "predictions.jsonl").read_text().splitlines())
    }
    for q in ph["join_shape"]["per_question"]:
        first = (rows[q["qid"]].get("info") or {}).get("first") or {}
        if first.get("cypher") is not None:
            assert join_shape(first["cypher"], sch).verdict == q["first"], q["qid"]
