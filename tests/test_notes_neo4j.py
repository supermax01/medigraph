"""Live Neo4j tests on the cohort graph built with its injected notes (M5): Cypher can filter Notes on the
injected tag and reach Mentions, and the load reads back losslessly. Run with ``pytest -m neo4j``.

All data is synthetic (Synthea plus injected note facts).
"""

from __future__ import annotations

import pytest

from medigraph import neo4j_io
from medigraph.neo4j_io import read_back, run_read
from medigraph.notes.graph_notes import INJECTED_TAG

pytestmark = pytest.mark.neo4j


@pytest.fixture(scope="module")
def g(cohort_notes):
    return cohort_notes.graph


@pytest.fixture(scope="module")
def driver(neo4j_driver, g):
    """The database cleared, then the cohort-with-notes graph loaded once for this module."""
    neo4j_io.wipe(neo4j_driver)
    summary = neo4j_io.load(neo4j_driver, g)
    assert summary["nodes_created"] == g.stats()["nodes"]
    return neo4j_driver


def test_cypher_filters_notes_on_the_injected_tag(driver) -> None:
    rows = run_read(
        driver,
        "MATCH (n:Note) RETURN count(CASE WHEN $tag IN n.tags THEN 1 END) AS injected, "
        "count(CASE WHEN n.tags IS NULL OR NOT $tag IN n.tags THEN 1 END) AS other",
        {"tag": INJECTED_TAG},
    )
    assert rows == [{"injected": 75, "other": 1470}]


def test_cypher_reaches_mentions_through_injected_notes(driver, g) -> None:
    rows = run_read(
        driver,
        "MATCH (p:Patient)-[:HAS_NOTE]->(n:Note)<-[:MENTIONED_IN]-(m:Mention)-[r:REFERS_TO]->(c:Concept) "
        "WHERE $tag IN n.tags RETURN count(DISTINCT m) AS mentions, count(DISTINCT p) AS patients, "
        "count(CASE WHEN m.negated AND r.negated THEN 1 END) AS negated, "
        "count(CASE WHEN r.prov_kind = 'extracted' THEN 1 END) AS extracted",
        {"tag": INJECTED_TAG},
    )
    meta = g.meta["notes"]
    assert rows == [
        {
            "mentions": meta["mentions"],
            "patients": 25,
            "negated": meta["mentions_negated"],
            "extracted": meta["mentions"],
        }
    ]


def test_read_back_is_lossless(driver, g) -> None:
    assert read_back(driver).content_sha256() == g.content_sha256()
