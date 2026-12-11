"""Committed question-suite results: metrics re-score to the committed files, and the README block
equals ``medigraph eval report --readme`` output (D29). Synthetic data only."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from medigraph.eval import report, runner
from tests.conftest import ROOT, committed_file

EVAL = ROOT / "data" / "eval"


# The committed question-suite runs, named explicitly: a run someone makes locally under results/ (the
# README's examples write to out/) must not change what these tests compare. The M7 test-split runs
# join once they are committed (scripts/run_llm_suite.sh writes exactly these folders); sorted by name,
# the order `medigraph eval report --readme README.md` uses.
# Suite v2 (the note questions) has the two oracle runs; its LLM runs join the same way once committed.
LLM_RUNS = ("longctx-v1", "nl2cypher-v1", "rag-v1", "longctx-v2", "nl2cypher-v2", "rag-v2")
_LLM_COMMITTED = [n for n in LLM_RUNS if committed_file(ROOT / "results" / n / "metrics.json")]
ORACLE_RUNS = ("oracle-cypher-v1", "oracle-python-v1", "oracle-cypher-v2", "oracle-python-v2")
# Post-hoc runs (added 2026-12-11, after the frozen test-split runs; labelled posthoc, scored by name) are
# made and committed in the same change as their tests, so they join once their folder is on disk and
# whole (tests/test_posthoc_names.py fails a folder with only some of its files). The README block shows
# them only in its separate post-hoc part.
POSTHOC_RUNS = ("longctx-v2-names", "rag-v2-names")
_POSTHOC_PRESENT = [
    n
    for n in POSTHOC_RUNS
    if all((ROOT / "results" / n / f).is_file() for f in ("metrics.json", "config.json"))
]
COMMITTED_RUNS = tuple(sorted([*ORACLE_RUNS, *_LLM_COMMITTED, *_POSTHOC_PRESENT]))


@pytest.fixture
def runs(monkeypatch) -> list[Path]:
    monkeypatch.chdir(ROOT)  # the block names runs by their path under results/
    found = report.find_runs(Path("results"))
    assert {p.name for p in found} >= set(COMMITTED_RUNS)
    return [Path("results") / name for name in COMMITTED_RUNS]


def test_readme_block_equals_report_output(runs) -> None:
    assert report.readme_block(ROOT / "README.md") == report.block(runs), (
        "stale: run `medigraph eval report --readme README.md`"
    )


def test_committed_metrics_and_table_rescore_identically(runs, tmp_path) -> None:
    for run in runs:
        copy = tmp_path / run.name
        shutil.copytree(ROOT / run, copy)
        runner.score(copy, eval_dir=EVAL)
        for name in ("metrics.json", "TABLE1.md"):
            assert (copy / name).read_text(encoding="utf-8") == (ROOT / run / name).read_text(
                encoding="utf-8"
            ), (
                run,
                name,
            )


def test_results_are_labelled_and_name_the_graph(runs, cohort, cohort_notes) -> None:
    """Suite v1 runs name the cohort graph; suite v2 runs the graph built with the injected notes."""
    shas = {"v1": cohort.graph.content_sha256(), "v2": cohort_notes.graph.content_sha256()}
    for run in runs:
        suite = json.loads((ROOT / run / "config.json").read_text(encoding="utf-8"))["suite"]
        for name in ("config.json", "metrics.json"):
            d = json.loads((ROOT / run / name).read_text(encoding="utf-8"))
            assert d["data_label"] == "synthetic" and d["graph_sha256"] == shas[suite], (run, name)
        m = json.loads((ROOT / run / "metrics.json").read_text(encoding="utf-8"))
        if m["system_kind"] == "oracle":
            assert m["note"] == "graph construction check, not question answering"
            assert m["target"] is None and m["met"] is None  # never scored against the 0.75 target
        assert "synthetic" in (ROOT / run / "README.md").read_text(encoding="utf-8").lower()


def test_rewrite_readme_replaces_only_the_block(tmp_path, runs) -> None:
    readme = tmp_path / "README.md"
    readme.write_text(f"before\n{report.START}\nSTALE-BLOCK\n{report.END}\nafter\n", encoding="utf-8")
    assert report.rewrite_readme(readme, runs)
    text = readme.read_text(encoding="utf-8")
    assert text.startswith("before\n") and text.endswith("\nafter\n") and "STALE-BLOCK" not in text
    assert not report.rewrite_readme(readme, runs)  # idempotent
    readme.write_text("no markers\n", encoding="utf-8")
    with pytest.raises(ValueError):
        report.rewrite_readme(readme, runs)


def test_posthoc_runs_never_change_the_frozen_tables(runs) -> None:
    """Everything before the post-hoc part of the block is what the frozen runs alone give, and the
    post-hoc part comes last, labelled."""
    frozen = [r for r in runs if r.name not in POSTHOC_RUNS]
    marker = "**Post-hoc (added after the runs).**"
    full, alone = report.block(runs), report.block(frozen)
    assert marker in full and full.index(marker) > full.index("NL→Cypher (targets from the proposal")
    assert full.split(marker)[0] == alone.split(marker)[0]
    assert "Cypher join shape" in full.split(marker)[1]
    if _POSTHOC_PRESENT:
        tail = full.split(marker)[1]
        assert all(f"`results/{n}`, post-hoc run" in tail for n in _POSTHOC_PRESENT)
        head = full.split(marker)[0]
        assert not any(n in head for n in POSTHOC_RUNS)
