"""Optional adapter: a MedCAT v2 ``CAT`` object as a medigraph note ``Extractor`` (D19).

Not run against a real model pack; needs your own licence. MedCAT model packs built on SNOMED CT or UMLS
come under those terminologies' licences, so this repo ships none, does not declare MedCAT as an extra,
and tests the adapter only with a fake ``CAT`` object that has the same ``get_entities`` shape. MedCAT is
imported lazily, only by :meth:`MedCATExtractor.load`.

The adapter reads ``cat.get_entities(text)``: a dict whose ``"entities"`` value maps ids to dicts with
``start``, ``end``, ``cui`` and optionally ``pretty_name`` and ``meta_anns``. ``cui`` is taken as a code in
``system`` (SNOMED CT by default, which fits a SNOMED-based concept database). A mention is negated when
one of its meta-annotations has a value listed in ``negated_values`` for that annotation's name, for
example a MetaCAT model named ``Presence`` that says ``False``. Which meta-annotation models a pack has
depends on the pack; set ``negated_values`` to match yours.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

from .extract import Hit

SNOMED = "http://snomed.info/sct"
DEFAULT_NEGATED_VALUES: Mapping[str, Collection[str]] = {"Presence": ("False",), "Negation": ("Negated",)}


class MedCATExtractor:
    """Duck-typed wrapper around anything with MedCAT's ``get_entities(text)``."""

    name = "medcat-v2-adapter"

    def __init__(
        self,
        cat: Any,
        *,
        system: str = SNOMED,
        negated_values: Mapping[str, Collection[str]] = DEFAULT_NEGATED_VALUES,
    ) -> None:
        if not callable(getattr(cat, "get_entities", None)):
            raise TypeError("the CAT object has no get_entities(text) method")
        self.cat = cat
        self.system = system
        self.negated_values = {k: frozenset(v) for k, v in negated_values.items()}

    @classmethod
    def load(cls, model_pack: str | Path, **kwargs: Any) -> MedCATExtractor:
        """Load a MedCAT v2 model pack (your own, licensed). Needs ``pip install 'medcat>=2'``."""
        try:
            from medcat.cat import CAT  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover - MedCAT is never installed here
            raise ImportError(
                "--extractor medcat needs MedCAT v2 (pip install 'medcat>=2') and your own licensed pack"
            ) from exc
        return cls(CAT.load_model_pack(str(model_pack)), **kwargs)  # pragma: no cover

    def _negated(self, meta_anns: Any) -> bool:
        if not isinstance(meta_anns, Mapping):
            return False
        for name, ann in meta_anns.items():
            value = ann.get("value") if isinstance(ann, Mapping) else ann
            if str(value) in self.negated_values.get(str(name), ()):
                return True
        return False

    def extract(self, text: str) -> list[Hit]:
        result = self.cat.get_entities(text)
        entities = result.get("entities", {}) if isinstance(result, Mapping) else {}
        hits = []
        for ent in entities.values():
            start, end = int(ent["start"]), int(ent["end"])
            if not 0 <= start < end <= len(text):
                continue  # a span outside the text cannot be checked against it
            hits.append(
                Hit(
                    start,
                    end,
                    text[start:end],
                    self.system,
                    str(ent["cui"]),
                    ent.get("pretty_name") or None,
                    self._negated(ent.get("meta_anns")),
                )
            )
        return sorted(hits, key=lambda h: (h.start, h.end, h.code))
