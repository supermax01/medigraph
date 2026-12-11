"""Answer normalisation for scoring: every answer item becomes a primary ``system_uri|code`` (D9).

Systems may answer with concept node ids (``Concept/RXNORM|123``), short forms (``RXNORM|123``), full
``system_uri|code`` strings, or node dicts (``{"system_uri": ..., "code": ...}``, ``{"system": "RXNORM",
"code": ...}``, ``{"id": "Concept/RXNORM|123"}``). ``SYSTEMS`` is this module's own copy of the short
names (written by hand, not imported from the converter).

Secondary codings (an ICD-10 translation next to SNOMED, a second LOINC code) are scored per answer
event, not per code string (:func:`answer_context`): a secondary coding of a resource that is evidence
for a gold item, and whose primary coding is that gold item, counts as that gold item, even when the
same code is the primary coding of some other resource. Any other secondary coding is mapped through
the suite's global coding map (``data/eval/coding_map_v1.json``, built from raw FHIR by
``medigraph gold``), which leaves out codes that are primary anywhere and codes seen next to two
primaries. Items that cannot be read, or that name an unknown short system, are dropped and counted;
scoring counts each distinct dropped item as a false positive (``medigraph.eval.runner``). Synthetic
data only.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

SYSTEMS: dict[str, str] = {
    "SNOMED": "http://snomed.info/sct",
    "SCT": "http://snomed.info/sct",
    "LOINC": "http://loinc.org",
    "RXNORM": "http://www.nlm.nih.gov/research/umls/rxnorm",
    "CVX": "http://hl7.org/fhir/sid/cvx",
    "ICD10CM": "http://hl7.org/fhir/sid/icd-10-cm",
    "ICD10": "http://hl7.org/fhir/sid/icd-10",
    "CDT": "http://www.ada.org/cdt",
    "CPT": "http://www.ama-assn.org/go/cpt",
    "UCUM": "http://unitsofmeasure.org",
    "DCM": "http://dicom.nema.org/resources/ontology/DCM",
}


@dataclass
class Normalized:
    items: frozenset[str]
    dropped: list[str] = field(default_factory=list)  # items that could not be read (as text)
    mapped: int = 0  # secondary codings mapped to their primary


def _from_text(text: str) -> str | None:
    text = text.strip()
    if text.startswith("Concept/"):
        text = text[len("Concept/") :]
    system, sep, code = text.rpartition("|")
    if not sep or not system or not code.strip():
        return None
    system, code = system.strip(), code.strip()
    if "://" in system or system.startswith("urn:"):
        return f"{system}|{code}"
    uri = SYSTEMS.get(system.upper())
    return f"{uri}|{code}" if uri else None


def item(x: Any) -> str | None:
    """One answer item as ``system_uri|code``, or None when it cannot be read."""
    if isinstance(x, str):
        return _from_text(x)
    if isinstance(x, Mapping):
        if isinstance(x.get("system_uri"), str) and x.get("code") is not None:
            return _from_text(f"{x['system_uri']}|{x['code']}")
        if isinstance(x.get("system"), str) and x.get("code") is not None:
            return _from_text(f"{x['system']}|{x['code']}")
        if isinstance(x.get("id"), str):
            return _from_text(x["id"])
        if isinstance(x.get("answer"), str):
            return _from_text(x["answer"])
    return None


def answer_context(
    gold: Iterable[str], evidence: Mapping[str, Iterable[str]], by_resource: Mapping[str, Iterable[str]]
) -> dict[str, str]:
    """Secondary coding -> gold item, for one question.

    ``evidence`` maps each gold item to the ids of the resources behind it (the gold row's
    ``evidence``); ``by_resource`` maps a resource id to all its codings, primary first (the coding
    map's ``by_resource``). A secondary coding of an evidence resource whose primary coding is the gold
    item counts as that gold item. Codes that are themselves gold items are never remapped. When one
    secondary coding belongs to evidence of two gold items, the first gold item in sorted order wins.
    """
    gold_set = set(gold)
    out: dict[str, str] = {}
    for g in sorted(gold_set):
        for rid in sorted(evidence.get(g, ())):
            codes = list(by_resource.get(rid, ()))
            if not codes or codes[0] != g:  # only codings of an answer event, never of other evidence
                continue
            for c in codes[1:]:
                if c not in gold_set:
                    out.setdefault(c, g)
    return out


def normalize(
    items: Iterable[Any] | None,
    coding_map: Mapping[str, str] | None = None,
    *,
    context: Mapping[str, str] | None = None,
) -> Normalized:
    """The set of primary codes an answer names; unreadable items are dropped and counted.

    ``context`` (from :func:`answer_context`) is tried first, then the global ``coding_map``.
    """
    out: set[str] = set()
    dropped: list[str] = []
    mapped = 0
    cmap = coding_map or {}
    ctx = context or {}
    for x in items or []:
        code = item(x)
        if code is None:
            dropped.append(str(x)[:200])
            continue
        if code in ctx:
            code = ctx[code]
            mapped += 1
        elif code in cmap:
            code = cmap[code]
            mapped += 1
        out.add(code)
    return Normalized(frozenset(out), dropped, mapped)
