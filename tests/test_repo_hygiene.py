"""Repo hygiene: the data size budget (D6), no large artefacts, synthetic labels, no PII-looking ids."""

from __future__ import annotations

import re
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


LOCAL_PATH_NEEDLES = ("/Users/", "/home/", "C:\\", str(Path.home()))


def test_audit_tracked_text_has_no_local_paths() -> None:
    """Gemini audit 6.2: Local developer home-directory path committed in `docs/IMPLEMENTATION.md`.

    docs/IMPLEMENTATION.md named the author's local checkout path, and the only local-path test read the
    cohort manifest alone. Every text file git tracks (except this test, which lists the needles) must
    hold no home-directory or drive path."""
    tracked = _tracked()
    if tracked is None:
        pytest.skip("not a git checkout")
    me = Path(__file__).resolve().relative_to(ROOT.resolve()).as_posix()
    bad = []
    for rel in tracked:
        if rel == me or rel.startswith(NEVER_TRACKED_DIRS):
            continue
        path = ROOT / rel
        if not path.is_file():  # deleted in the working tree, not yet committed
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:  # binary
            continue
        bad += [(rel, needle) for needle in LOCAL_PATH_NEEDLES if needle in text]
    assert not bad, bad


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


def test_env_file_is_ignored_and_never_tracked() -> None:
    """.env holds the local Neo4j password (scripts/neo4j_local.sh); only .env.example is committed."""
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".env" in ignored
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "MEDIGRAPH_NEO4J_PASSWORD=" in example and "LOCAL-ONLY" in example
    tracked = _tracked()
    if tracked is None:
        pytest.skip("not a git checkout")
    assert ".env" not in tracked


NEO4J_IMAGE_RE = re.compile(r"^\s*image:\s*(neo4j:\S+)\s*$", re.MULTILINE)


def test_neo4j_image_digest_same_in_compose_and_ci() -> None:
    """Review finding "The CI digest and the docker-compose digest are tied only by a comment".

    docker-compose.yml and the CI neo4j service must name the same image, pinned by a sha256 digest,
    and the README and docs/neo4j.md must name that image's tag, so a bump of one file alone fails.
    """
    compose = NEO4J_IMAGE_RE.findall((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    ci = NEO4J_IMAGE_RE.findall((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    assert len(compose) == 1 and len(ci) == 1, (compose, ci)
    assert compose == ci
    pinned = re.fullmatch(r"(neo4j:(\d+\.\d+\.\d+)-community)@sha256:[0-9a-f]{64}", compose[0])
    assert pinned, f"{compose[0]} is not pinned as neo4j:<x.y.z>-community@sha256:<digest>"
    tag, version = pinned.groups()
    for doc in ("README.md", "docs/neo4j.md"):
        text = (ROOT / doc).read_text(encoding="utf-8")
        assert tag in text, f"{doc} does not name {tag}"
        assert not set(re.findall(r"neo4j:\d+\.\d+\.\d+-community", text)) - {tag}, doc
    assert f"Community {version}" in (ROOT / "docs" / "neo4j.md").read_text(encoding="utf-8")


ENV_COPY_DOCS = ("README.md", "docs/neo4j.md", "docker-compose.yml")


def test_env_copy_step_is_separate_and_safe_to_rerun(tmp_path) -> None:
    """Review finding "README one-liner `cp -n .env.example .env && docker compose up -d --wait` stops on
    every run after the first".

    `cp -n` exits 1 once .env exists, so chained with && it stopped `docker compose up`, and on the
    first run it started the container before the password could be changed. The copy step must be
    its own line, must not use `cp -n`, and must exit 0 without touching an existing .env.
    """
    copy_lines = []
    for doc in ENV_COPY_DOCS:
        for line in (ROOT / doc).read_text(encoding="utf-8").splitlines():
            if "cp -n" in line:
                raise AssertionError(f"{doc}: {line.strip()!r} uses cp -n, which exits 1 once .env exists")
            if "cp .env.example .env" in line:
                assert "&&" not in line and "docker compose" not in line, (doc, line)
                copy_lines.append(line.lstrip("# ").split("  #")[0].strip())
    assert len(copy_lines) == len(ENV_COPY_DOCS), copy_lines
    assert len(set(copy_lines)) == 1, copy_lines
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("no bash")
    (tmp_path / ".env.example").write_text("MEDIGRAPH_NEO4J_PASSWORD=placeholder\n")

    def run_copy() -> None:
        proc = subprocess.run([bash, "-c", copy_lines[0]], cwd=tmp_path, capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    run_copy()  # first run: copies the example
    assert (tmp_path / ".env").read_text() == "MEDIGRAPH_NEO4J_PASSWORD=placeholder\n"
    (tmp_path / ".env").write_text("MEDIGRAPH_NEO4J_PASSWORD=my-own\n")  # the user's edit
    run_copy()  # later runs: exit 0 and leave the edited .env alone
    assert (tmp_path / ".env").read_text() == "MEDIGRAPH_NEO4J_PASSWORD=my-own\n"
