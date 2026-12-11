"""scripts/fetch_tools.sh checks its downloads with sha256sum or shasum, whichever the host has.

Nothing is downloaded: the script's hash-check helper runs on a small local file, with stand-in tools on
``PATH``. Synthetic data only.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.conftest import ROOT

SCRIPT = ROOT / "scripts" / "fetch_tools.sh"


def _helper() -> str:
    m = re.search(r"^sha256_check\(\) \{\n.*?^\}\n", SCRIPT.read_text(encoding="utf-8"), re.S | re.M)
    assert m, "scripts/fetch_tools.sh has no sha256_check helper"
    return m.group(0)


def _stub(folder: Path, name: str) -> None:
    """A stand-in tool that says its name and arguments and reads the check lines."""
    path = folder / name
    path.write_text(f'#!/bin/sh\necho "{name} $*"\nwhile read -r x; do echo "$x"; done\n', encoding="utf-8")
    path.chmod(0o755)


def _run(path_dirs: list[Path], line: str, cwd: Path) -> subprocess.CompletedProcess:
    bash = shutil.which("bash")
    assert bash
    return subprocess.run([bash, "-c", _helper() + "sha256_check"], input=line, text=True, cwd=cwd,
                          capture_output=True, env={"PATH": ":".join(map(str, path_dirs))})  # fmt: skip


def test_audit_fetch_tools_checks_with_sha256sum_or_shasum(tmp_path) -> None:
    """Gemini audit 5.2: Fresh-clone reproducibility gaps in `scripts/fetch_tools.sh` and live LLM re-run
    scripts.

    The script called only ``shasum -a 256 -c -``, which minimal Linux hosts without Perl lack. It now
    uses ``sha256sum -c -`` where there is one and falls back to ``shasum -a 256 -c -``; both calls go
    through the one helper."""
    text = SCRIPT.read_text(encoding="utf-8")
    assert text.count("shasum -a 256 -c -") == 1 and text.count("sha256sum -c -") == 1  # in the helper only
    assert text.count("| sha256_check") == 2
    both, only_shasum = tmp_path / "both", tmp_path / "only_shasum"
    for folder, tools in ((both, ("sha256sum", "shasum")), (only_shasum, ("shasum",))):
        folder.mkdir()
        for t in tools:
            _stub(folder, t)
    line = "ab  some/file\n"
    out = _run([both], line, tmp_path)
    assert out.returncode == 0 and out.stdout == "sha256sum -c -\n" + line, out
    out = _run([only_shasum], line, tmp_path)
    assert out.returncode == 0 and out.stdout == "shasum -a 256 -c -\n" + line, out


@pytest.mark.parametrize("tool", ["sha256sum", "shasum"])
def test_fetch_tools_hash_check_accepts_the_right_hash_and_refuses_a_wrong_one(tool, tmp_path) -> None:
    """With the real tool (where the host has it) the helper passes a matching file and fails another."""
    real = shutil.which(tool)
    if real is None:
        pytest.skip(f"{tool} is not on this host")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / tool).symlink_to(real)
    f = tmp_path / "tool.bin"
    f.write_bytes(b"synthetic test bytes\n")
    sha = hashlib.sha256(f.read_bytes()).hexdigest()
    # shasum is a Perl script, so it also needs perl on PATH (only perl's folder is added; on a host
    # where that folder also holds sha256sum, the helper prefers sha256sum, which is the intended order)
    perl = shutil.which("perl")
    path = [bin_dir] + ([Path(perl).parent] if tool == "shasum" and perl else [])
    assert _run(path, f"{sha}  tool.bin\n", tmp_path).returncode == 0
    assert _run(path, f"{'0' * 64}  tool.bin\n", tmp_path).returncode != 0
