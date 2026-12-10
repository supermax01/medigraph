from __future__ import annotations

import json
from pathlib import Path

import pytest

from medigraph.fhir import build_graph
from medigraph.graph import Graph
from medigraph.temporal import add_time_edges

FIX = Path(__file__).parent / "fixtures"
PAT = "Patient/00000000-0000-4000-8000-000000000001"


def nid(rtype: str, n: int) -> str:
    return f"{rtype}/00000000-0000-4000-8000-{n:012d}"


@pytest.fixture
def bundles() -> list[dict]:
    return [json.loads((FIX / f).read_text()) for f in ("patient_small.json", "practitioners_small.json")]


@pytest.fixture
def graph(bundles: list[dict]) -> Graph:
    g, _ = build_graph(bundles)
    add_time_edges(g)
    return g


NOTE = "DocumentReference/00000000-0000-4000-8000-000000000070"
