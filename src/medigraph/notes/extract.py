"""Concept mentions in note text, with negation.

``DictNegExExtractor`` ("dict-negex-v1") is the open default extractor:

* **Dictionary.** Longest case-insensitive whole-word match over ``lexicon.tsv``. Words are runs of ASCII
  letters and digits; punctuation between words is ignored, and a match never crosses a sentence end.
  Matches do not overlap: at each word the longest lexicon term starting there wins, and the scan resumes
  after it.
* **Negation.** NegEx-style rules written from the description in Chapman et al. (2001), *A simple
  algorithm for identifying negated findings and diseases in discharge summaries*, J Biomed Inform
  34(5):301-310, with our own short trigger lists (below), not NegEx's published lists:

  - a *pre-trigger* ("no", "denies", "without", ...) negates a concept starting within the 5 words after it;
  - a *post-trigger* ("ruled out", "unlikely", ...) negates a concept ending within the 3 words before it;
  - a *pseudo-trigger* ("no increase", "not only", ...) contains a trigger word but negates nothing;
  - a *terminator* ("but", "however", ...) and a sentence end (``. ! ? ;`` or a line break) stop the scope;
  - words inside a matched concept are never triggers (so "not in labor force" is a concept, not "not").

  Hypothetical and experiencer rules are left out (D16): assertion is present or negated only.

All notes this repo extracts from are synthetic.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

LEXICON_PATH = Path(__file__).with_name("lexicon.tsv")
LEXICON_COLUMNS = ("term", "system", "code", "display", "source")
WORD = re.compile(r"[A-Za-z0-9]+")
SENTENCE_END = re.compile(r"[.!?;](?=\s|$)|\n")

PRE_WINDOW = 5  # words after a pre-trigger in which a concept may start
POST_WINDOW = 3  # words before a post-trigger in which a concept may end
PRE_TRIGGERS = (
    "no", "not", "denies", "denied", "deny", "denying", "without", "negative for", "no evidence of",
    "no sign of", "no signs of", "absence of", "free of", "never had",
)  # fmt: skip
POST_TRIGGERS = (
    "ruled out",
    "absent",
    "unlikely",
    "not present",
    "not seen",
    "was negative",
    "were negative",
)
PSEUDO_TRIGGERS = (
    "no increase", "no change", "no further", "not only", "not necessarily", "not certain",
    "without difficulty", "rule out", "gram negative",
)  # fmt: skip
TERMINATORS = (
    "but", "however", "although", "though", "yet", "except", "aside from", "apart from", "still",
    "secondary to",
)  # fmt: skip


def words(text: str) -> list[str]:
    """Lower-cased words of a term, as the matcher sees them."""
    return [w.lower() for w in WORD.findall(text)]


@dataclass(frozen=True)
class Hit:
    """One concept mention: character span in the note text, the concept, and its assertion."""

    start: int
    end: int
    text: str
    system: str  # code system URI
    code: str
    display: str | None
    negated: bool


@runtime_checkable
class Extractor(Protocol):
    """What ``add_mentions`` needs: a name (stored on every Mention) and ``extract``."""

    name: str

    def extract(self, text: str) -> list[Hit]: ...


# ---- lexicon ---------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Entry:
    term: str
    system: str
    code: str
    display: str
    source: str

    @property
    def key(self) -> tuple[str, ...]:
        return tuple(words(self.term))


class LexiconError(ValueError):
    pass


class Lexicon:
    """Terms indexed by their first word; each word sequence names exactly one concept."""

    def __init__(self, entries: Iterable[Entry], sha256: str = "") -> None:
        self.entries = list(entries)
        self.sha256 = sha256
        self._by_first: dict[str, list[tuple[tuple[str, ...], Entry]]] = {}
        seen: dict[tuple[str, ...], Entry] = {}
        for e in self.entries:
            key = e.key
            if not key:
                raise LexiconError(f"lexicon term without words: {e.term!r}")
            if key in seen:
                raise LexiconError(f"lexicon term {e.term!r} repeats {seen[key].term!r}")
            seen[key] = e
            self._by_first.setdefault(key[0], []).append((key, e))
        for cands in self._by_first.values():
            cands.sort(key=lambda kv: (-len(kv[0]), kv[0]))  # longest first

    @classmethod
    def load(cls, path: str | Path = LEXICON_PATH) -> Lexicon:
        raw = Path(path).read_bytes()
        lines = [ln for ln in raw.decode("utf-8").splitlines() if ln and not ln.startswith("#")]
        if not lines or tuple(lines[0].split("\t")) != LEXICON_COLUMNS:
            raise LexiconError(f"{path}: expected columns {LEXICON_COLUMNS}")
        entries = []
        for ln in lines[1:]:
            parts = ln.split("\t")
            if len(parts) != len(LEXICON_COLUMNS):
                raise LexiconError(f"{path}: bad row {ln!r}")
            entries.append(Entry(*parts))
        return cls(entries, hashlib.sha256(raw).hexdigest())

    def match(self, toks: Sequence[str]) -> list[tuple[int, int, Entry]]:
        """Leftmost-longest, non-overlapping matches over lower-cased words: (first, end, entry)."""
        out: list[tuple[int, int, Entry]] = []
        i = 0
        while i < len(toks):
            for key, entry in self._by_first.get(toks[i], ()):
                if tuple(toks[i : i + len(key)]) == key:
                    out.append((i, i + len(key), entry))
                    i += len(key)
                    break
            else:
                i += 1
        return out


# ---- negation --------------------------------------------------------------------------------------
_PHRASES: dict[tuple[str, ...], str] = {}
for _kind, _list in (("pre", PRE_TRIGGERS), ("post", POST_TRIGGERS), ("pseudo", PSEUDO_TRIGGERS),
                     ("term", TERMINATORS)):  # fmt: skip
    for _p in _list:
        if tuple(_p.split()) in _PHRASES:
            raise LexiconError(f"trigger {_p!r} is in two lists")
        _PHRASES[tuple(_p.split())] = _kind
_MAX_PHRASE = max(len(k) for k in _PHRASES)


def triggers(toks: Sequence[str], covered: set[int]) -> list[tuple[int, int, str]]:
    """Leftmost-longest trigger phrases outside matched concepts: (first, end, kind)."""
    out: list[tuple[int, int, str]] = []
    i = 0
    while i < len(toks):
        for n in range(min(_MAX_PHRASE, len(toks) - i), 0, -1):
            kind = _PHRASES.get(tuple(toks[i : i + n]))
            if kind and not covered.intersection(range(i, i + n)):
                out.append((i, i + n, kind))
                i += n
                break
        else:
            i += 1
    return out


def negated(first: int, end: int, trig: Sequence[tuple[int, int, str]]) -> bool:
    """Whether the concept at words ``[first, end)`` of a sentence is in a negation scope."""
    stops = [a for a, _, kind in trig if kind == "term"]
    for a, b, kind in trig:
        pre = kind == "pre" and b <= first and first - b < PRE_WINDOW
        if pre and not any(b <= s < first for s in stops):
            return True
        post = kind == "post" and a >= end and a - end < POST_WINDOW
        if post and not any(end <= s < a for s in stops):
            return True
    return False


def sentence_spans(text: str) -> list[tuple[int, int]]:
    spans, start = [], 0
    for m in SENTENCE_END.finditer(text):
        spans.append((start, m.start()))
        start = m.end()
    spans.append((start, len(text)))
    return [(s, e) for s, e in spans if text[s:e].strip()]


class DictNegExExtractor:
    """Dictionary match plus NegEx-style negation (see the module docstring)."""

    name = "dict-negex-v1"

    def __init__(self, lexicon: Lexicon) -> None:
        self.lexicon = lexicon

    @classmethod
    def default(cls) -> DictNegExExtractor:
        return cls(Lexicon.load())

    @property
    def lexicon_sha256(self) -> str:
        return self.lexicon.sha256

    def extract(self, text: str) -> list[Hit]:
        hits: list[Hit] = []
        for s0, s1 in sentence_spans(text):
            # finditer with pos/endpos reports offsets into the whole text
            found = [(m.group().lower(), m.start(), m.end()) for m in WORD.finditer(text, s0, s1)]
            toks = [w for w, _, _ in found]
            concepts = self.lexicon.match(toks)
            covered = {i for a, b, _ in concepts for i in range(a, b)}
            trig = triggers(toks, covered)
            for a, b, entry in concepts:
                start, end = found[a][1], found[b - 1][2]
                hits.append(
                    Hit(start, end, text[start:end], entry.system, entry.code, entry.display or None,
                        negated(a, b, trig))
                )  # fmt: skip
        return hits
