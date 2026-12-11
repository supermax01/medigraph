"""Gold for injected note facts (docs/eval-spec.md N1-N4): the injector's seeds, checked against raw FHIR.

The seeds (``data/eval/gold/notes_seeds.jsonl``) are written by the injector together with the notes. This
module reads them and the raw note bundles only, never the graph, and imports only the standard library
and ``medigraph.gold.*`` (D12). It refuses seeds that do not match the notes: a seed whose note is missing
or untagged, whose patient, encounter or date differ from the note's, or whose span does not slice to its
surface. All data is synthetic.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .raw import GoldShapeError, RawIndex, as_list

INJECTED_TAG = ("https://github.com/supermax01/medigraph/synthetic", "injected-note-fact")
SEED_FIELDS = frozenset(
    {"seed_id", "patient", "note", "encounter", "date", "concept", "surface", "bucket", "assertion", "span",
     "frame"}
)  # fmt: skip
BUCKETS = ("display", "synonym", "held_out")
ASSERTIONS = ("present", "negated")


def read_seeds(path: str | Path) -> list[dict[str, Any]]:
    return parse_seeds(Path(path).read_text(encoding="utf-8"), str(path))


def parse_seeds(text: str, where: str = "seeds") -> list[dict[str, Any]]:
    """The rows of a seeds file's text (one JSON object per line, exactly the N2 fields)."""
    rows = []
    for i, line in enumerate(text.splitlines(), start=1):
        if line.strip():
            row = json.loads(line)
            if not isinstance(row, dict) or set(row) != SEED_FIELDS:
                raise GoldShapeError(f"{where}:{i}: a seed has exactly the fields {sorted(SEED_FIELDS)}")
            rows.append(row)
    return rows


def is_injected(res: dict[str, Any]) -> bool:
    return any(
        isinstance(t, dict) and (t.get("system"), t.get("code")) == INJECTED_TAG
        for t in as_list((res.get("meta") or {}).get("tag"))
    )


def note_text(res: dict[str, Any], where: str) -> str:
    """The first ``text/*`` attachment's base64 data, decoded as UTF-8."""
    for content in as_list(res.get("content")):
        att = (content or {}).get("attachment") or {}
        if str(att.get("contentType", "")).startswith("text/") and att.get("data"):
            try:
                return base64.b64decode("".join(str(att["data"]).split()), validate=True).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError) as exc:
                raise GoldShapeError(f"{where}: undecodable note text: {exc}") from None
    raise GoldShapeError(f"{where}: injected note without text/* data")


@dataclass
class NoteGold:
    """The checked seeds and the injected notes they sit in (note id -> text)."""

    seeds: list[dict[str, Any]]
    notes: dict[str, str] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        return {
            "injected_notes": len(self.notes),
            "seeds": len(self.seeds),
            "by_assertion": dict(sorted(Counter(s["assertion"] for s in self.seeds).items())),
            "by_bucket": dict(sorted(Counter(s["bucket"] for s in self.seeds).items())),
            "by_assertion_and_bucket": dict(
                sorted(Counter(f"{s['assertion']}/{s['bucket']}" for s in self.seeds).items())
            ),
        }


def note_gold(bundles: list[dict[str, Any]], seeds: list[dict[str, Any]]) -> NoteGold:
    """Check every seed against the raw injected notes (N2) and return them with the note texts."""
    idx = RawIndex(bundles)
    notes: dict[str, dict[str, Any]] = {}
    texts: dict[str, str] = {}
    for item in idx:
        if item.rtype == "DocumentReference" and is_injected(item.res):
            notes[item.node_id] = item.res
            texts[item.node_id] = note_text(item.res, item.node_id)
    seen_ids: set[str] = set()
    with_seeds: set[str] = set()
    for s in seeds:
        where = f"seed {s['seed_id']}"
        if s["seed_id"] in seen_ids:
            raise GoldShapeError(f"{where}: repeated seed_id")
        seen_ids.add(s["seed_id"])
        res = notes.get(s["note"])
        if res is None:
            raise GoldShapeError(f"{where}: {s['note']} is not an injected note in the inputs")
        if idx.resolve(res.get("subject"), f"{s['note']}.subject") != s["patient"]:
            raise GoldShapeError(f"{where}: the note's subject is not {s['patient']}")
        encs = [
            idx.resolve(r, f"{s['note']}.context.encounter")
            for r in as_list((res.get("context") or {}).get("encounter"))
        ]
        if encs != [s["encounter"]]:
            raise GoldShapeError(f"{where}: the note's encounter is {encs}, not {s['encounter']}")
        if res.get("date") != s["date"]:
            raise GoldShapeError(f"{where}: the note's date is {res.get('date')!r}, not {s['date']!r}")
        start, end = s["span"]
        if not (
            isinstance(start, int) and isinstance(end, int) and 0 <= start < end <= len(texts[s["note"]])
        ):
            raise GoldShapeError(f"{where}: span {s['span']} is outside the note text")
        if texts[s["note"]][start:end] != s["surface"]:
            raise GoldShapeError(
                f"{where}: span {s['span']} is {texts[s['note']][start:end]!r}, not {s['surface']!r}"
            )
        if s["bucket"] not in BUCKETS or s["assertion"] not in ASSERTIONS or "|" not in s["concept"]:
            raise GoldShapeError(f"{where}: bad bucket, assertion or concept")
        with_seeds.add(s["note"])
    missing = sorted(set(notes) - with_seeds)
    if missing:
        raise GoldShapeError(f"injected notes without seeds: {missing[:3]}")
    return NoteGold(sorted(seeds, key=lambda s: s["seed_id"]), dict(sorted(texts.items())))
