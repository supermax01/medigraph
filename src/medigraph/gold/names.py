"""The names each suite-v2 gold concept may be written as: a post-hoc scoring table (added 2026-12-11).

Suite v2 gold is a set of ``system_uri|code`` concepts, but the injected notes the baselines read hold no
codes, only words. For the post-hoc name-scored baselines (docs/runs.md, "Post-hoc measures") each
gold concept gets the names it counts under:

* its display in the injector's vocabulary (``src/medigraph/synth/note_vocab.tsv``, exactly as Synthea
  writes it), and every surface form of it there, in **all** buckets (``display``, ``synonym`` and
  ``held_out``): the note text uses all of them, so a reader of the notes may answer with any;
* its display wherever the code appears in the raw cohort FHIR (``data/cohort``), if anywhere.

Names are compared after :func:`normal`: case-folded, every run of characters that are not letters or
digits turned into one space, trimmed. The table must give each normalised name one concept; a name
that would name two raises.

This module reads the vocabulary file, the gold answers and the raw cohort bundles only; it never reads
the graph or the note extractor's lexicon, and it imports only the standard library and
``medigraph.gold.*`` (D12). All data is synthetic.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from .raw import GoldShapeError, read_inputs

VOCAB_PATH = Path(__file__).resolve().parents[1] / "synth" / "note_vocab.tsv"
VOCAB_REL = "src/medigraph/synth/note_vocab.tsv"
TABLE_REL = "data/eval/posthoc/names_v2.json"
ADDED = "2026-12-11"
BUCKETS = ("display", "synonym", "held_out")
_NON_ALNUM = re.compile(r"[\W_]+", re.UNICODE)


def normal(name: str) -> str:
    """A name for comparison: case-folded, each run of non-letters/digits one space, trimmed."""
    return _NON_ALNUM.sub(" ", str(name).casefold()).strip()


def read_vocab(path: str | Path = VOCAB_PATH) -> list[dict[str, str]]:
    """The rows of the injector's vocabulary file (comment lines skipped, the header row as keys)."""
    lines = [x for x in Path(path).read_text(encoding="utf-8").splitlines() if x and not x.startswith("#")]
    header = lines[0].split("\t")
    rows = []
    for i, line in enumerate(lines[1:], start=2):
        cells = line.split("\t")
        if len(cells) != len(header):
            raise GoldShapeError(f"{path}: data row {i} has {len(cells)} cells, not {len(header)}")
        rows.append(dict(zip(header, cells, strict=True)))
    return rows


def gold_concepts(gold_rows: Iterable[Mapping[str, Any]]) -> list[str]:
    return sorted({c for r in gold_rows for c in r["gold"]})


def cohort_displays(bundles: Iterable[Any], codes: Iterable[str]) -> dict[str, list[str]]:
    """Every display a coding with one of ``codes`` (``system|code``) carries in the bundles."""
    wanted = set(codes)
    found: dict[str, set[str]] = defaultdict(set)

    def walk(x: Any) -> None:
        if isinstance(x, dict):
            system, code, display = x.get("system"), x.get("code"), x.get("display")
            if isinstance(system, str) and isinstance(code, str) and isinstance(display, str):
                key = f"{system}|{code}"
                if key in wanted:
                    found[key].add(display)
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(list(bundles))
    return {k: sorted(v) for k, v in sorted(found.items())}


def build_table(
    gold_rows: Iterable[Mapping[str, Any]],
    vocab: list[dict[str, str]],
    cohort: Mapping[str, list[str]],
    *,
    gold_files: Mapping[str, str] | None = None,
    vocab_sha256: str | None = None,
) -> dict[str, Any]:
    """The name table: per gold concept its names by source, and ``index`` from normalised name to concept."""
    concepts: dict[str, Any] = {}
    index: dict[str, str] = {}
    for key in gold_concepts(gold_rows):
        rows = [r for r in vocab if f"{r['system']}|{r['code']}" == key]
        if not rows:
            raise GoldShapeError(f"gold concept {key} is not in the note vocabulary")
        displays = sorted({r["display"] for r in rows})
        if len(displays) != 1:
            raise GoldShapeError(f"gold concept {key} has several vocabulary displays: {displays}")
        surfaces = {b: sorted({r["surface"] for r in rows if r["bucket"] == b}) for b in BUCKETS}
        unknown = sorted({r["bucket"] for r in rows} - set(BUCKETS))
        if unknown:
            raise GoldShapeError(f"gold concept {key}: unknown vocabulary buckets {unknown}")
        concepts[key] = {
            "vocab_display": displays[0],
            "surfaces": surfaces,
            "cohort_displays": list(cohort.get(key, [])),
        }
        names = [displays[0], *(s for b in BUCKETS for s in surfaces[b]), *cohort.get(key, [])]
        for name in names:
            n = normal(name)
            if not n:
                continue
            if index.setdefault(n, key) != key:
                raise GoldShapeError(f"the name {name!r} would name both {index[n]} and {key}")
    return {
        "about": (
            "Post-hoc scoring table (added "
            + ADDED
            + ", after the frozen suite-v2 test-split runs): the names each suite-v2 gold concept "
            "counts under when a system answers with concept names. A name counts as a concept when, "
            "case-folded and with every run of non-letters/digits made one space, it equals the "
            "concept's vocabulary display, one of its surface forms in the injector's vocabulary (all "
            "buckets: display, synonym, held_out), or a display its code has in the raw cohort FHIR. "
            "Built by medigraph.gold.names from the gold answers, the vocabulary and the raw cohort "
            "only (never the graph or the extractor). Synthetic data."
        ),
        "added": ADDED,
        "data_label": "synthetic",
        "sources": {
            "gold": dict(sorted((gold_files or {}).items())),
            "vocabulary": {VOCAB_REL: vocab_sha256} if vocab_sha256 else {},
            "cohort": "data/cohort (raw FHIR codings: system, code, display)",
        },
        "normalisation": "casefold; each run of characters that are not letters or digits -> one space; trim",
        "concepts": concepts,
        "index": dict(sorted(index.items())),
    }


def table_from_files(eval_dir: str | Path, cohort: Iterable[str | Path]) -> dict[str, Any]:
    """The suite-v2 name table from ``eval_dir``'s v2 gold answers, the vocabulary and the raw cohort."""
    eval_dir = Path(eval_dir)
    gold_path = eval_dir / "gold" / "gold_answers_v2.jsonl"
    text = gold_path.read_text(encoding="utf-8")
    gold_rows = [json.loads(x) for x in text.splitlines() if x.strip()]
    bundles, _ = read_inputs(cohort)
    codes = gold_concepts(gold_rows)
    return build_table(
        gold_rows,
        read_vocab(),
        cohort_displays(bundles, codes),
        gold_files={"gold/gold_answers_v2.jsonl": hashlib.sha256(text.encode("utf-8")).hexdigest()},
        vocab_sha256=hashlib.sha256(VOCAB_PATH.read_bytes()).hexdigest(),
    )


def table_text(table: Mapping[str, Any]) -> str:
    return json.dumps(table, indent=1, sort_keys=True, ensure_ascii=False) + "\n"
