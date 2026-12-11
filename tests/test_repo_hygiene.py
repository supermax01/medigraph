"""Repo hygiene: the data size budget (D6), no large artefacts, synthetic labels, no PII-looking ids."""

from __future__ import annotations

import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from tests.conftest import COHORT_DIR, COHORT_TOML, MANIFEST, ROOT

DATA = ROOT / "data"
FORBIDDEN_SUFFIXES = (".jar", ".gguf", ".safetensors")
FORBIDDEN_NAMES = ("kg.csv",)
NEVER_TRACKED_DIRS = ("tools/", "output/", ".cache/", "out/")
PII_ID_TYPES = {"SS", "DL", "PPN"}
PII_SYSTEMS = {"http://hl7.org/fhir/sid/us-ssn", "http://hl7.org/fhir/sid/passport-USA"}


def _budget() -> dict[str, int]:
    with open(COHORT_TOML, "rb") as f:
        return tomllib.load(f)["budget"]


def _files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


def _tracked() -> list[str] | None:
    git = shutil.which("git")
    if git is None:
        return None
    proc = subprocess.run([git, "ls-files", "-z"], cwd=ROOT, capture_output=True)
    if proc.returncode != 0:
        return None
    return [p for p in proc.stdout.decode().split("\0") if p]


def test_size_budget() -> None:
    b = _budget()
    cohort = sum(p.stat().st_size for p in _files(COHORT_DIR))
    data = sum(p.stat().st_size for p in _files(DATA))
    biggest = max(_files(DATA), key=lambda p: p.stat().st_size)
    assert cohort <= b["cohort_dir_max_bytes"], f"data/cohort is {cohort:,} bytes"
    assert data <= b["data_dir_max_bytes"], f"data/ is {data:,} bytes"
    assert biggest.stat().st_size <= b["file_max_bytes"], f"{biggest} is {biggest.stat().st_size:,} bytes"


def test_no_large_artefacts_tracked() -> None:
    tracked = _tracked()
    if tracked is None:
        pytest.skip("not a git checkout")
    bad = [p for p in tracked if p.endswith(FORBIDDEN_SUFFIXES) or Path(p).name in FORBIDDEN_NAMES]
    assert not bad, bad
    assert not [p for p in tracked if p.startswith(NEVER_TRACKED_DIRS)]


def test_no_large_artefacts_in_committed_folders() -> None:
    """Works without git: the folders that get committed hold no model, jar or PrimeKG files."""
    for folder in ("data", "docs", "scripts", "src", "tests"):
        for p in _files(ROOT / folder):
            assert not p.name.endswith(FORBIDDEN_SUFFIXES) and p.name not in FORBIDDEN_NAMES, p


def test_every_data_folder_has_a_synthetic_readme() -> None:
    folders = {p.parent for p in _files(DATA)}
    assert COHORT_DIR in folders
    for folder in sorted(folders):
        readme = folder / "README.md"
        assert readme.is_file(), f"{folder} has no README.md"
        assert "synthetic" in readme.read_text(encoding="utf-8").lower(), readme


def test_no_patient_identifier_of_type_ss_dl_or_ppn(cohort) -> None:
    patients = 0
    for b in cohort.bundles:
        for e in b["entry"]:
            res = e["resource"]
            for ident in res.get("identifier", []) or []:
                codes = {c.get("code") for c in (ident.get("type") or {}).get("coding", [])}
                assert not codes & PII_ID_TYPES, (res["resourceType"], res.get("id"), codes)
                assert ident.get("system") not in PII_SYSTEMS, (res["resourceType"], res.get("id"))
            patients += res["resourceType"] == "Patient"
    assert patients == 25


def test_manifest_is_labelled_and_has_no_local_paths() -> None:
    text = MANIFEST.read_text(encoding="utf-8")
    assert '"synthetic": true' in text
    for needle in ("/Users/", "/home/", "C:\\\\", str(Path.home())):
        assert needle not in text, needle


def test_pytest_tmp_path_stays_in_repo(tmp_path, tmp_path_factory) -> None:
    """Review findings "pytest writes temp files outside the repo (system TMPDIR)" and "New M3 tests
    write scratch files outside the repo (pytest's default tmp_path in $TMPDIR)".

    pytest's tmp_path defaulted to the system temp folder; pyproject's addopts now sets --basetemp to
    the gitignored .cache/pytest, so the suite's scratch files stay inside the repo.
    """
    root = ROOT.resolve()
    base = tmp_path_factory.getbasetemp().resolve()
    assert tmp_path.resolve().is_relative_to(root), tmp_path
    assert base.is_relative_to(root) and base.name == "pytest" and base.parent.name == ".cache", base
    with open(ROOT / "pyproject.toml", "rb") as f:
        addopts = tomllib.load(f)["tool"]["pytest"]["ini_options"]["addopts"]
    assert "--basetemp=.cache/pytest" in addopts.split()
