"""pytest plugin: with MEDIGRAPH_REQUIRE_NEO4J=1, a Neo4j test cannot pass by being skipped.

The CI ``neo4j`` job sets the flag. Then:

* selecting no test marked ``neo4j`` is a usage error (a typo in ``-m`` cannot select nothing);
* a skip of a ``neo4j``-marked test (no driver, no server, no password) is reported as a failure.

Registered by ``tests/conftest.py``; ``tests/test_neo4j_unit.py`` checks it with pytester.
"""

from __future__ import annotations

import os

import pytest

REQUIRE_ENV = "MEDIGRAPH_REQUIRE_NEO4J"


def required() -> bool:
    return os.environ.get(REQUIRE_ENV, "") == "1"


@pytest.hookimpl(trylast=True)  # after -m / -k deselection
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if required() and not any(item.get_closest_marker("neo4j") for item in items):
        raise pytest.UsageError(f"{REQUIRE_ENV}=1 but no test marked neo4j was selected (use -m neo4j)")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]):
    report = yield
    if (
        report.skipped
        and required()
        and item.get_closest_marker("neo4j") is not None
        and not hasattr(report, "wasxfail")
    ):
        reason = report.longrepr[2] if isinstance(report.longrepr, tuple) else str(report.longrepr)
        report.outcome = "failed"
        report.longrepr = f"{REQUIRE_ENV}=1 turns this skip into a failure: {reason}"
    return report
