"""The frozen prompt files of the M7 systems, their few-shot set and run configuration, and ``PROMPTS.lock``.

``src/medigraph/prompts/`` holds:

* ``nl2cypher.txt``: the NL→Cypher prompt (system, example, user and repair sections);
* ``answer.txt``: the one answer prompt both baselines share (RAG and long context differ only in the
  one-line note that says what the context is);
* ``fewshot_v1.json``: the 4 hand-written few-shot examples, taken from dev questions only (D20): the
  same 4 questions for every system, as Cypher for NL→Cypher and as answer lists (with the record
  lines behind them) for the baselines;
* ``run_config.json``: the model tag and digest, ``num_ctx`` and ``num_predict`` per system, the
  calibrated characters-per-token ratio and the other options a run uses;
* ``PROMPTS.lock``: the sha256 of each file above, frozen before the first test-split call.

Systems refuse to start when a file no longer has its locked hash, and every prediction row records
the lock's own sha256. Templates use ``<<name>>`` placeholders, filled in one pass.

``src/medigraph/prompts/posthoc/`` holds the post-hoc name-answer variant of the baselines' prompt
(added 2026-12-11, after the frozen test-split runs; docs/runs.md, "Post-hoc measures"):
``answer_names.txt`` and ``fewshot_names_v1.json``, frozen in their own ``PROMPTS_posthoc.lock``, which
also records the sha256 of the ``PROMPTS.lock`` it builds on (the model, options and run configuration
come from there, unchanged). ``PROMPTS.lock`` and the files it hashes are not touched. Synthetic data
only.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import Any

PROMPT_DIR = Path(__file__).parent / "prompts"
LOCK_NAME = "PROMPTS.lock"
LOCKED_FILES = ("answer.txt", "fewshot_v1.json", "nl2cypher.txt", "run_config.json")
_SECTION = re.compile(r"^### ([A-Z_]+)\n", re.MULTILINE)
_SLOT = re.compile(r"<<([a-z_]+)>>")


class PromptLockError(ValueError):
    """A prompt file differs from PROMPTS.lock (or the lock is missing)."""


def _dir(prompt_dir: Path | None) -> Path:
    return PROMPT_DIR if prompt_dir is None else prompt_dir


def sections(name: str, prompt_dir: Path | None = None) -> dict[str, str]:
    """The ``### NAME`` sections of a template file, each without its trailing newline."""
    text = (_dir(prompt_dir) / name).read_text(encoding="utf-8")
    parts = _SECTION.split(text)
    if parts[0].strip():
        raise ValueError(f"{name}: text before the first ### section")
    return {parts[i]: parts[i + 1].rstrip("\n") for i in range(1, len(parts), 2)}


def fill(template: str, **values: str) -> str:
    """Replace each ``<<name>>`` with its value, in one pass; every slot must be given."""
    missing = sorted({m.group(1) for m in _SLOT.finditer(template)} - set(values))
    if missing:
        raise KeyError(f"template slots without a value: {missing}")
    return _SLOT.sub(lambda m: values[m.group(1)], template)


def fewshot(prompt_dir: Path | None = None, name: str = "fewshot_v1.json") -> list[dict[str, Any]]:
    return json.loads((_dir(prompt_dir) / name).read_text(encoding="utf-8"))["examples"]


def run_config(prompt_dir: Path | None = None) -> dict[str, Any]:
    return json.loads((_dir(prompt_dir) / "run_config.json").read_text(encoding="utf-8"))


def file_hashes(prompt_dir: Path | None = None) -> dict[str, str]:
    d = _dir(prompt_dir)
    return {name: hashlib.sha256((d / name).read_bytes()).hexdigest() for name in LOCKED_FILES}


def lock_text(prompt_dir: Path | None = None) -> str:
    lock = {
        "about": "sha256 of each prompt file, the few-shot set and the run configuration (D21); frozen "
        "before the first test-split LLM call. Synthetic data only.",
        "data_label": "synthetic",
        "files": file_hashes(prompt_dir),
    }
    return json.dumps(lock, indent=1, sort_keys=True) + "\n"


def write_lock(prompt_dir: Path | None = None) -> Path:
    path = _dir(prompt_dir) / LOCK_NAME
    path.write_text(lock_text(prompt_dir), encoding="utf-8")
    return path


def verify_lock(prompt_dir: Path | None = None) -> dict[str, Any]:
    """The lock, after checking every locked file; raises PromptLockError on any difference."""
    path = _dir(prompt_dir) / LOCK_NAME
    if not path.is_file():
        raise PromptLockError(f"no {path}; freeze the prompts with `medigraph prompts lock` first")
    lock = json.loads(path.read_text(encoding="utf-8"))
    now = file_hashes(prompt_dir)
    bad = [f"{k}: locked {lock['files'].get(k, '')[:12]}, found {v[:12]}" for k, v in now.items()
           if lock["files"].get(k) != v]  # fmt: skip
    if bad or set(lock["files"]) != set(now):
        raise PromptLockError(f"{path} does not match the prompt files (refusing): " + "; ".join(bad))
    return lock


def lock_sha256(prompt_dir: Path | None = None) -> str:
    return hashlib.sha256((_dir(prompt_dir) / LOCK_NAME).read_bytes()).hexdigest()


@cache
def _default_lock() -> str:
    verify_lock()
    return lock_sha256()


def checked_lock_sha256(prompt_dir: Path | None = None) -> str:
    """Verify the lock and return its sha256 (cached for the package's own prompt folder)."""
    if prompt_dir is None:
        return _default_lock()
    verify_lock(prompt_dir)
    return lock_sha256(prompt_dir)


def model_fields(info: Mapping[str, Any]) -> dict[str, Any]:
    """What a run's ``system_config`` records about its model: backend, model, digest, Ollama version,
    and for a replay the backend whose completions it replays."""
    out = {k: info.get(k) for k in ("backend", "model", "digest", "ollama_version")}
    if info.get("replays"):
        out["replays"] = info["replays"]
    return out


def check_frozen_model(config: Mapping[str, Any], info: Mapping[str, Any]) -> None:
    """Refuse the frozen model tag with another digest than the one ``run_config.json`` froze."""
    frozen_tag = str(config.get("llm", "")).partition(":")[2]
    if (
        info.get("model") == frozen_tag
        and config.get("model_digest")
        and info.get("digest") != config["model_digest"]
    ):
        raise ValueError(
            f"model {frozen_tag} has digest {info.get('digest')}, but run_config.json froze "
            f"{config['model_digest']}; the frozen runs cannot continue with another model build"
        )


# ---- the post-hoc name-answer prompts (added 2026-12-11, after the frozen test-split runs) ----------
POSTHOC_DIR = PROMPT_DIR / "posthoc"
POSTHOC_LOCK_NAME = "PROMPTS_posthoc.lock"
POSTHOC_FILES = ("answer_names.txt", "fewshot_names_v1.json")


def _posthoc_dir(posthoc_dir: Path | None) -> Path:
    return POSTHOC_DIR if posthoc_dir is None else posthoc_dir


def posthoc_file_hashes(posthoc_dir: Path | None = None) -> dict[str, str]:
    d = _posthoc_dir(posthoc_dir)
    return {name: hashlib.sha256((d / name).read_bytes()).hexdigest() for name in POSTHOC_FILES}


def posthoc_lock_text(posthoc_dir: Path | None = None, prompt_dir: Path | None = None) -> str:
    lock = {
        "about": "sha256 of the post-hoc name-answer prompt and its few-shot set (added 2026-12-11, after "
        "the frozen test-split runs; docs/runs.md, Post-hoc measures), frozen before the post-hoc model "
        "calls. base_lock is the sha256 of the frozen PROMPTS.lock whose model, options and run "
        "configuration the post-hoc runs reuse unchanged. Synthetic data only.",
        "base_lock": {LOCK_NAME: lock_sha256(prompt_dir)},
        "data_label": "synthetic",
        "files": posthoc_file_hashes(posthoc_dir),
    }
    return json.dumps(lock, indent=1, sort_keys=True) + "\n"


def write_posthoc_lock(posthoc_dir: Path | None = None, prompt_dir: Path | None = None) -> Path:
    path = _posthoc_dir(posthoc_dir) / POSTHOC_LOCK_NAME
    path.write_text(posthoc_lock_text(posthoc_dir, prompt_dir), encoding="utf-8")
    return path


def verify_posthoc_lock(posthoc_dir: Path | None = None, prompt_dir: Path | None = None) -> dict[str, Any]:
    """The post-hoc lock, after checking its files and that it builds on the current ``PROMPTS.lock``."""
    path = _posthoc_dir(posthoc_dir) / POSTHOC_LOCK_NAME
    if not path.is_file():
        raise PromptLockError(f"no {path}; freeze it with `medigraph prompts lock --posthoc` first")
    lock = json.loads(path.read_text(encoding="utf-8"))
    now = posthoc_file_hashes(posthoc_dir)
    bad = [f"{k}: locked {lock['files'].get(k, '')[:12]}, found {v[:12]}" for k, v in now.items()
           if lock["files"].get(k) != v]  # fmt: skip
    if bad or set(lock["files"]) != set(now):
        raise PromptLockError(
            f"{path} does not match the post-hoc prompt files (refusing): " + "; ".join(bad)
        )
    base = checked_lock_sha256(prompt_dir)
    if lock.get("base_lock", {}).get(LOCK_NAME) != base:
        raise PromptLockError(f"{path} was frozen on another {LOCK_NAME} than the current one (refusing)")
    return lock


def posthoc_lock_sha256(posthoc_dir: Path | None = None) -> str:
    return hashlib.sha256((_posthoc_dir(posthoc_dir) / POSTHOC_LOCK_NAME).read_bytes()).hexdigest()


def checked_posthoc_lock_sha256(posthoc_dir: Path | None = None, prompt_dir: Path | None = None) -> str:
    verify_posthoc_lock(posthoc_dir, prompt_dir)
    return posthoc_lock_sha256(posthoc_dir)
