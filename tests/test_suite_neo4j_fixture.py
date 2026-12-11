"""-m neo4j: the canonical Cypher of every template on the trap fixture equals the hand-written answers
of tests/test_gold_fixture.py (two encounters at one start, a timezone pair, partial dates, an
entered-in-error Condition, a doNotPerform order, a medicationReference, an older duplicate, SNOMED plus
ICD-10-CM codings, a local category coding before the laboratory one, a valueInteger lab, injected notes
with a denied-and-reported finding, a note at exactly a first diagnosis and a held-out form), and on the
variant whose extra Condition has another Condition's primary coding as its secondary coding. The note
templates run on the graph ``medigraph build`` makes of the fixture (Mentions included), and also on the
one built with ``--extract-synthea-notes``, where the untagged note must still be ignored.
Synthetic data only."""

from __future__ import annotations

import json

import pytest

from medigraph import neo4j_io
from medigraph.eval import runner
from medigraph.eval.normalize import normalize
from medigraph.eval.oracle import CypherOracle
from medigraph.fhir import build_graph
from medigraph.gold import suite as gold_suite
from medigraph.gold.templates import TEMPLATES, records
from medigraph.graph import Graph
from medigraph.temporal import add_time_edges
from tests.fixtures import make_eval_fixture as fx
from tests.test_gold_fixture import (
    NOTE_TEMPLATES,
    ORACLE_CASES,
    ORACLE_EXPECTED,
    PAT,
    TRAP,
    VARIANT_EXPECTED,
    question,
    trap_graph,
)

pytestmark = pytest.mark.neo4j


def _graph(bundle: dict) -> Graph:
    g, _ = build_graph([bundle])
    add_time_edges(g)
    return g


def _loaded(driver, g: Graph) -> CypherOracle:
    """A Cypher oracle on ``g``, (re)loading the database when it holds another graph."""
    oracle = CypherOracle(driver)
    if oracle.graph_sha256() != g.content_sha256():
        neo4j_io.wipe(driver)
        neo4j_io.load(driver, g)
    return oracle


@pytest.fixture(scope="module")
def trap() -> dict:
    return json.loads(TRAP.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def trap_g() -> Graph:
    return trap_graph()  # with the Mentions of the injected notes, as `medigraph build` makes it


@pytest.fixture(scope="module")
def variant_graph() -> Graph:
    return _graph(fx.variant())


@pytest.mark.parametrize(("tid", "params"), ORACLE_CASES, ids=lambda x: str(x))
def test_cypher_oracle_equals_hand_written(neo4j_driver, trap, trap_g, tid, params) -> None:
    oracle = _loaded(neo4j_driver, trap_g)
    cmap = gold_suite.coding_map([trap])["map"]
    ans = oracle.answer(question(tid, params))
    assert normalize(ans.items, cmap).items == ORACLE_EXPECTED[(tid, params)]


@pytest.mark.parametrize(
    ("tid", "params"), sorted(k for k in ORACLE_CASES if k[0] in NOTE_TEMPLATES), ids=lambda x: str(x)
)
def test_note_cypher_reads_only_injected_notes(neo4j_driver, trap, tid, params) -> None:
    """With ``--extract-synthea-notes`` the untagged note has a Mention too; the canonical Cypher filters
    Notes on the injected-note-fact tag, so the answers stay the hand-written ones."""
    oracle = _loaded(neo4j_driver, trap_graph(extract_synthea_notes=True))
    ans = oracle.answer(question(tid, params))
    assert normalize(ans.items, gold_suite.coding_map([trap])["map"]).items == ORACLE_EXPECTED[(tid, params)]


@pytest.mark.parametrize(("tid", "params"), sorted(VARIANT_EXPECTED), ids=lambda x: str(x))
def test_primary_coding_variant_cypher_equals_hand_written(neo4j_driver, variant_graph, tid, params) -> None:
    """Review finding "Oracles match a concept against any coding, but gold uses only the primary coding
    (S19/S21/D9); oracle agreement holds only because Synthea writes one coding per concept": the
    canonical Cypher matches parameters, first diagnoses, encounter types and reason targets on the
    ``CODED_AS {primary: true}`` edge, and scores exactly the hand-written answers on the variant."""
    oracle = _loaded(neo4j_driver, variant_graph)
    variant = fx.variant()
    expected = VARIANT_EXPECTED[(tid, params)]
    evidence = {k: sorted(v) for k, v in TEMPLATES[tid].answer(records([variant])[PAT], params).items()}
    norm, score = runner.score_answer(
        oracle.answer(question(tid, params)).items,
        {"gold": sorted(expected), "evidence": evidence},
        gold_suite.coding_map([variant]),
    )
    assert norm.items == expected and score.f1 == 1.0
