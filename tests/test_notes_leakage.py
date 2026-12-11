"""Leakage checks for M5: the extractor cannot see the injector or the gold seeds.

- ``medigraph.notes`` imports neither ``medigraph.synth`` (the injector) nor ``medigraph.gold``;
- the lexicon, recomputed from the cohort and the vocabulary, equals the committed one and has no
  held-out form;
- the injector's filler, header and sentence frames give no lexicon hit; held-out forms give none either;
- no system-side module names a gold file (string literals or globs).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from medigraph.cli import collect_bundles
from medigraph.notes.extract import LEXICON_PATH, DictNegExExtractor, Lexicon, words
from medigraph.notes.lexicon import VOCAB_PATH, build_lexicon, lexicon_text, vocab_entries
from medigraph.synth import notes as synth
from tests.conftest import COHORT_DIR, ROOT

SRC = ROOT / "src" / "medigraph"
NOTES_PKG = SRC / "notes"


def _imports(path: Path, src: Path = SRC) -> list[str]:
    """Absolute module names a file imports (relative imports resolved against its package under ``src``)."""
    out = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            out += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                pkg = path.relative_to(src.parent).with_suffix("").parts[: -node.level]
                base = ".".join([*pkg, base] if base else pkg)
            out += [base] + [f"{base}.{a.name}" for a in node.names]
    return out


@pytest.mark.parametrize("path", sorted(NOTES_PKG.glob("*.py")), ids=lambda p: p.name)
def test_notes_package_does_not_import_the_injector_or_gold(path: Path) -> None:
    bad = [m for m in _imports(path) if m.startswith(("medigraph.synth", "medigraph.gold", "medigraph.eval"))]
    assert not bad, (path.name, bad)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id in {"__import__", "importlib"}]


def test_import_checker_resolves_relative_imports(tmp_path) -> None:
    fake = tmp_path / "medigraph" / "notes" / "x.py"
    fake.parent.mkdir(parents=True)
    fake.write_text("from ..synth import notes\nfrom . import extract\n")
    found = _imports(fake, tmp_path / "medigraph")
    assert "medigraph.synth.notes" in found and "medigraph.notes.extract" in found


# ---- the lexicon -----------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def recomputed() -> tuple[list, dict]:
    bundles, _ = collect_bundles([COHORT_DIR])
    return build_lexicon(bundles, VOCAB_PATH)


def test_committed_lexicon_is_fresh(recomputed) -> None:
    rows, counts = recomputed
    assert LEXICON_PATH.read_text(encoding="utf-8") == lexicon_text(rows, counts), (
        "stale: run `medigraph notes lexicon --cohort data/cohort`"
    )


def test_recomputed_lexicon_has_zero_held_out_rows(recomputed) -> None:
    rows, _ = recomputed
    _, held_out = vocab_entries(VOCAB_PATH)
    assert held_out
    keys = {tuple(words(r.term)) for r in rows}
    assert not [h for h in held_out if tuple(words(h)) in keys]
    assert not [r for r in rows if "held_out" in r.source]


def test_lexicon_names_its_sources_plainly() -> None:
    head = LEXICON_PATH.read_text(encoding="utf-8").split("\nterm\t", 1)[0]
    assert "src/medigraph/synth/note_vocab.tsv" in head and "held-out forms" in head
    assert "design check" in head and "not a measure of how this extractor would do on real notes" in head


# ---- what the extractor finds in the injector's fixed text -----------------------------------------
@pytest.fixture(scope="module")
def extractor() -> DictNegExExtractor:
    return DictNegExExtractor(Lexicon.load())


def test_filler_gives_zero_hits(extractor) -> None:
    assert len(synth.FILLER) >= 9
    for sentence in synth.FILLER:
        assert extractor.extract(sentence) == [], sentence
    for frame in (*synth.FRAMES, synth.PAIR_FRAME):
        bare = frame.template.replace("{X}", "").replace("{Y}", "")
        assert extractor.extract(bare) == [], frame.template


def test_held_out_forms_give_zero_hits(extractor) -> None:
    for concept in synth.load_vocab():
        for form in concept.forms:
            hits = extractor.extract(form.surface)
            if form.bucket == "held_out":
                assert hits == [], (concept.name, form.surface, hits)
            else:  # display and synonym forms are found whole, with their own code
                assert [(h.text, h.code, h.system) for h in hits] == [
                    (form.surface, concept.code, concept.system)
                ]


def test_frames_carry_their_assertion(extractor) -> None:
    """Every fixed frame, filled with each display form of its groups, reads with the intended assertion."""
    for concept in synth.load_vocab():
        surface = next(f.surface for f in concept.forms if f.bucket == "display")
        for frame in synth.FRAMES:
            if concept.group not in frame.groups:
                continue
            text, _ = synth._fill(frame.template, {"X": surface})
            (hit,) = extractor.extract(text)
            assert hit.negated is (frame.assertion == "negated"), text
    text, _ = synth._fill(synth.PAIR_FRAME.template, {"X": "fever", "Y": "cough"})
    assert [(h.text, h.negated) for h in extractor.extract(text)] == [("Fever", False), ("cough", True)]


# ---- gold paths in system-side modules -------------------------------------------------------------
GOLD_PATH_PARTS = ("data/eval/gold", "eval/gold", "gold_answers", "notes_seeds", "dev_answers")
SYSTEM_SIDE = ("fhir.py", "notes/*.py", "nl2cypher.py", "llm.py", "baselines/*.py", "neo4j_io.py")


def gold_literals(path: Path) -> list[str]:
    """String literals (globs included) that reach the gold folder or name a gold file."""
    bad = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value.replace("\\", "/")
            # a gold folder or file name, or a path glob (no spaces) that could reach gold
            glob = "*" in value and "gold" in value and not any(c.isspace() for c in value)
            if glob or any(part in value for part in GOLD_PATH_PARTS):
                bad.append(node.value)
    return bad


def test_gold_literal_scan_catches_violations(tmp_path) -> None:
    f = tmp_path / "x.py"
    f.write_text("A = 'data/eval/gold/notes_seeds.jsonl'\nB = '**/gold*/*.jsonl'\nC = 'fine'\n")
    assert gold_literals(f) == ["data/eval/gold/notes_seeds.jsonl", "**/gold*/*.jsonl"]


@pytest.mark.parametrize("pattern", SYSTEM_SIDE)
def test_system_side_modules_name_no_gold_path(pattern: str) -> None:
    files = sorted(SRC.glob(pattern))
    assert files, pattern
    for f in files:
        assert not gold_literals(f), (f.relative_to(SRC).as_posix(), gold_literals(f))
