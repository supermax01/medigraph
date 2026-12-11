from __future__ import annotations

import json
import os
import time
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
    # MEDIGRAPH_REQUIRE_NEO4J=1 turns skipped neo4j tests into failures (tests/require_neo4j.py).
    from tests import require_neo4j

    if not config.pluginmanager.is_registered(require_neo4j):
        config.pluginmanager.register(require_neo4j, "medigraph-require-neo4j")


@pytest.hookimpl(tryfirst=True)  # before -m deselection, so -m "not cohort" works
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    for item in items:
        if {"cohort", "cohort_notes"} & set(getattr(item, "fixturenames", ())):
            item.add_marker(pytest.mark.cohort)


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


NOTES_DIR = COHORT_DIR / "notes"  # injected synthetic notes (M5); not read when COHORT_DIR is given alone
SEEDS = ROOT / "data" / "eval" / "gold" / "notes_seeds.jsonl"
# graph_sha256 that every committed v1 result records for `medigraph build data/cohort` (M5 must keep it)
COHORT_GRAPH_SHA256 = "728dc7dc31337acf94c856deb6bc9604fa2c94318c15cc93ee75d3b09c597ff1"


@pytest.fixture(scope="session")
def cohort_notes():
    """One build of the cohort plus its injected notes folder, as `medigraph build data/cohort
    data/cohort/notes` does it (default dict extractor)."""
    from medigraph.cli import build

    return build([COHORT_DIR, NOTES_DIR])


@pytest.fixture(scope="session")
def cohort_stats(cohort):
    from medigraph.cohort_stats import collect

    return collect(cohort)


# ---- a live Neo4j for the -m neo4j tests -------------------------------------------------------------
NEO4J_TEST_LOCK = ROOT / ".cache" / "neo4j-tests.lock"
LOCK_TIMEOUT_ENV = "MEDIGRAPH_NEO4J_LOCK_TIMEOUT"
DEFAULT_LOCK_TIMEOUT = 300.0


def neo4j_settings():
    """MEDIGRAPH_NEO4J_* from the environment, else from the repo's gitignored .env (local runs)."""
    from medigraph import neo4j_io

    return neo4j_io.resolve_settings(env={**neo4j_io.read_env_file(ROOT / ".env"), **os.environ})


def acquire_neo4j_test_lock(path: Path, timeout: float, poll: float = 0.25):
    """Take an exclusive ``flock`` on ``path`` for this process, waiting up to ``timeout`` seconds.

    Returns the open lock file (closing it, or the process ending, releases the lock), or None on a
    platform without ``fcntl``. Raises TimeoutError naming the holder if another process keeps it.
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows; CI and the author's machine have fcntl
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
    f = open(path, "r+", encoding="utf-8")  # noqa: SIM115 - held open for the whole session
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                f.seek(0)
                holder = f.read().strip() or "another process"
                f.close()
                raise TimeoutError(
                    f"another -m neo4j test session ({holder}) holds {path} and did not release it "
                    f"within {timeout:g} s. "
                    "Only one session can use the test database at a time, because each test module "
                    f"wipes and reloads it. Wait for it to finish, or raise {LOCK_TIMEOUT_ENV}."
                ) from None
            time.sleep(poll)
    f.seek(0)
    f.truncate()
    f.write(f"pid {os.getpid()}\n")
    f.flush()
    return f


@pytest.fixture(scope="session")
def neo4j_driver():
    """A driver for the test Neo4j, or a skip (a failure under MEDIGRAPH_REQUIRE_NEO4J=1).

    The session holds an exclusive lock on ``.cache/neo4j-tests.lock`` while it uses the database, so
    two ``-m neo4j`` sessions started from this checkout run one after the other instead of wiping
    each other's loads; a second session waits up to ``MEDIGRAPH_NEO4J_LOCK_TIMEOUT`` seconds (default
    300), then fails with a message. The lock does not cover other checkouts, other machines or a
    ``medigraph neo4j load`` run at the same time.

    Tests clear the database with ``neo4j_io.wipe``. It refuses a database with nodes that are neither
    :Entity nor :MedigraphMeta, or with more nodes or relationships than the last medigraph load
    recorded, but it cannot see property changes on loaded nodes and deletes those. Point these tests
    only at a database that holds nothing but medigraph loads.
    """
    pytest.importorskip("neo4j", reason="the neo4j extra is not installed (uv sync --extra neo4j)")
    from medigraph import neo4j_io

    settings = neo4j_settings()
    if not settings.password:
        pytest.skip(f"no {settings.password_env} in the environment or in .env")
    driver = neo4j_io.connect(settings, connection_timeout=5.0)
    try:
        driver.verify_connectivity()
    except Exception as exc:
        driver.close()
        pytest.skip(f"no Neo4j reachable at {settings.uri}: {exc}")
    try:
        lock = acquire_neo4j_test_lock(
            NEO4J_TEST_LOCK, float(os.environ.get(LOCK_TIMEOUT_ENV) or DEFAULT_LOCK_TIMEOUT)
        )
    except TimeoutError as exc:
        driver.close()
        pytest.fail(str(exc), pytrace=False)
    try:
        yield driver
    finally:
        driver.close()
        if lock is not None:
            lock.close()


def committed_file(path: Path) -> bool:
    """Whether ``path`` is tracked by git (a committed result), not just present on disk.

    A run still going under results/ (scripts/run_llm_suite.sh) must not count as committed. Outside a
    git checkout, a file that exists counts.
    """
    import shutil
    import subprocess

    if not path.is_file():
        return False
    git = shutil.which("git")
    if git is None or not (ROOT / ".git").exists():
        return True
    proc = subprocess.run(
        [git, "ls-files", "--error-unmatch", str(path.relative_to(ROOT))], cwd=ROOT, capture_output=True
    )
    return proc.returncode == 0
