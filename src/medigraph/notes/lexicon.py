"""Build ``lexicon.tsv``, the dictionary of the default note extractor.

Terms come from two places, and the file's header says so:

1. **The cohort's displays:** the primary coding (D9) of every Condition, AllergyIntolerance,
   MedicationRequest and MedicationAdministration (a medication's code through ``medicationReference``
   too), with the SNOMED semantic tag ("(finding)", "(disorder)", ...) removed.
2. **The injector's vocabulary file** (``src/medigraph/synth/note_vocab.tsv``): its ``display`` and
   ``synonym`` forms. Its ``held_out`` forms are left out on purpose (D17). The file is read as data; this
   package never imports the injector. Reading it makes the lexicon tuned to the generator, so detection
   on the injected notes is a design check, not a measure of how the extractor would do on real notes.

A word sequence that would name two concepts is dropped and counted, unless one of them comes from the
vocabulary file, which is an error (the vocabulary must not collide with the cohort). All data is synthetic.
"""

from __future__ import annotations

import csv
import re
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from .extract import LEXICON_COLUMNS, Entry, LexiconError, words

VOCAB_PATH = Path(__file__).resolve().parents[1] / "synth" / "note_vocab.tsv"
LEXICON_BUCKETS = ("display", "synonym")  # never held_out
SNOMED = "http://snomed.info/sct"
_TAG = re.compile(r"\s*\([^()]*\)\s*$")
COHORT_ELEMENTS = {
    "Condition": "code",
    "AllergyIntolerance": "code",
    "MedicationRequest": "medicationCodeableConcept",
    "MedicationAdministration": "medicationCodeableConcept",
}


def _list(x: Any) -> list[Any]:
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def _primary(cc: Any) -> dict[str, Any] | None:
    for c in _list(cc.get("coding") if isinstance(cc, dict) else None):
        if isinstance(c, dict) and c.get("system") and c.get("code") and c.get("display"):
            return c
    return None


def term_of(system: str, display: str) -> str:
    """The words a note would use for a display: SNOMED's trailing semantic tag removed."""
    return _TAG.sub("", display) if system == SNOMED else display


def cohort_entries(bundles: Iterable[dict[str, Any]]) -> list[Entry]:
    """One entry per (term, concept, resource type) among the cohort's primary codings."""
    bundles = list(bundles)
    meds: dict[str, dict[str, Any]] = {}
    for b in bundles:
        for e in _list(b.get("entry")):
            r = e.get("resource") if isinstance(e, dict) else None
            if isinstance(r, dict) and r.get("resourceType") == "Medication" and r.get("id"):
                meds[f"Medication/{r['id']}"] = r
                if e.get("fullUrl"):
                    meds[str(e["fullUrl"])] = r
    out: set[Entry] = set()
    for b in bundles:
        for e in _list(b.get("entry")):
            r = e.get("resource") if isinstance(e, dict) else None
            rtype = r.get("resourceType") if isinstance(r, dict) else None
            if rtype not in COHORT_ELEMENTS:
                continue
            c = _primary(r.get(COHORT_ELEMENTS[rtype]))
            if c is None and isinstance(r.get("medicationReference"), dict):
                med = meds.get(str(r["medicationReference"].get("reference")))
                c = _primary(med.get("code")) if med else None
            if c is None:
                continue
            term = term_of(c["system"], c["display"])
            if words(term):
                out.add(Entry(term, c["system"], str(c["code"]), c["display"], f"cohort {rtype}"))
    return sorted(out, key=lambda x: (x.key, x.system, x.code, x.source, x.term))


def vocab_entries(path: str | Path = VOCAB_PATH) -> tuple[list[Entry], list[str]]:
    """Entries for the vocabulary's display and synonym forms, and its held-out surfaces (for checks)."""
    lines = [ln for ln in Path(path).read_text(encoding="utf-8").splitlines() if not ln.startswith("#")]
    entries, held_out = [], []
    for row in csv.DictReader(lines, delimiter="\t", quoting=csv.QUOTE_NONE):
        if row["bucket"] in LEXICON_BUCKETS:
            entries.append(
                Entry(row["surface"], row["system"], row["code"], row["display"], f"vocab {row['bucket']}")
            )
        else:
            held_out.append(row["surface"])
    return entries, held_out


def build_lexicon(
    bundles: Sequence[dict[str, Any]], vocab_path: str | Path = VOCAB_PATH
) -> tuple[list[Entry], dict[str, int]]:
    """The lexicon rows (one per word sequence, sorted) and counts for the file header."""
    vocab, _ = vocab_entries(vocab_path)
    groups: dict[tuple[str, ...], list[Entry]] = {}
    for e in [*cohort_entries(bundles), *vocab]:
        groups.setdefault(e.key, []).append(e)
    rows: list[Entry] = []
    counts = {"cohort_only": 0, "vocab_only": 0, "both": 0, "dropped_ambiguous": 0}
    for key in sorted(groups):
        es = groups[key]
        concepts = {(e.system, e.code) for e in es}
        from_vocab = any(e.source.startswith("vocab") for e in es)
        if len(concepts) > 1:
            if from_vocab:
                raise LexiconError(f"vocabulary term {' '.join(key)!r} collides with {sorted(concepts)}")
            counts["dropped_ambiguous"] += 1
            continue
        system, code = concepts.pop()
        vocab_display = sorted({e.display for e in es if e.source.startswith("vocab")})
        display = (vocab_display or sorted({e.display for e in es}))[0]
        sources = sorted({e.source for e in es})
        rows.append(Entry(min(e.term for e in es), system, code, display, ",".join(sources)))
        from_cohort = any(s.startswith("cohort") for s in sources)
        counts["both" if from_vocab and from_cohort else "vocab_only" if from_vocab else "cohort_only"] += 1
    return rows, counts


HEADER = """\
# Lexicon of medigraph's dictionary note extractor (dict-negex-v1). Written by `medigraph notes lexicon`;
# do not edit by hand. Synthetic data only.
# Terms come from (1) the displays of the cohort's conditions, allergies and medications (primary coding,
# SNOMED semantic tag removed) and (2) the display and synonym forms of src/medigraph/synth/note_vocab.tsv,
# the vocabulary the note injector writes from. The injector's held-out forms (lay terms, abbreviations,
# misspellings, brand names) are left out on purpose, so the extractor is expected to miss them (D17).
# Because the lexicon reads the injector's vocabulary, detection on the injected notes is a design check of
# templated synthetic text, not a measure of how this extractor would do on real notes.
"""


def lexicon_text(rows: Sequence[Entry], counts: dict[str, int]) -> str:
    out = [
        HEADER,
        f"# terms: {len(rows)} (cohort only {counts['cohort_only']}, vocabulary only "
        f"{counts['vocab_only']}, both {counts['both']}); dropped because they would name two concepts: "
        f"{counts['dropped_ambiguous']}\n",
        "\t".join(LEXICON_COLUMNS) + "\n",
    ]
    for r in rows:
        fields = (r.term, r.system, r.code, r.display, r.source)
        if any("\t" in f or "\n" in f for f in fields):
            raise LexiconError(f"tab or line break in lexicon row {fields}")
        out.append("\t".join(fields) + "\n")
    return "".join(out)
