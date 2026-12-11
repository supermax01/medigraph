from __future__ import annotations

import json
from pathlib import Path

import pytest

from medigraph.fhir import build_graph
from medigraph.graph import Graph
from medigraph.temporal import add_time_edges

FIX = Path(__file__).parent / "fixtures"
PAT = "Patient/00000000-0000-4000-8000-000000000001"


def pytest_configure(config: pytest.Config) -> None:
    # --basetemp=.cache/pytest (pyproject) needs its parent to exist; a fresh checkout has no .cache.
    basetemp = config.option.basetemp
    if basetemp:
        Path(basetemp).resolve().parent.mkdir(parents=True, exist_ok=True)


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


# ---- the committed Synthea cohort (synthetic; not real people) ---------------------------------------
ROOT = Path(__file__).resolve().parents[1]
COHORT_DIR = ROOT / "data" / "cohort"
MANIFEST = ROOT / "data" / "MANIFEST.cohort.json"
COHORT_TOML = ROOT / "scripts" / "cohort" / "cohort.toml"
STATS_MD = ROOT / "docs" / "cohort-stats.md"


def load_make_cohort():
    """Import scripts/cohort/make_cohort.py (a script, not a package module)."""
    import importlib.util
    import sys

    name = "medigraph_make_cohort"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "cohort" / "make_cohort.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def cohort():
    """One build of the committed cohort per test session."""
    from medigraph.cli import collect_bundles
    from medigraph.cohort_stats import build_cohort

    bundles, skipped = collect_bundles([COHORT_DIR])
    assert not skipped, skipped
    return build_cohort(bundles)


@pytest.fixture(scope="session")
def cohort_stats(cohort):
    from medigraph.cohort_stats import collect

    return collect(cohort)
