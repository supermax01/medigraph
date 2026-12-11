"""Optional link from a medigraph graph to PrimeKG's drugs, diseases and contraindications (M8).

PrimeKG is the Precision Medicine Knowledge Graph of Chandak, Huang and Zitnik (Sci Data 10, 67,
2023), published on Harvard Dataverse (doi:10.7910/DVN/IXA7BM). ``kg.csv`` is its edge list, one row
per edge with both end nodes spelled out, and every edge stored in both directions. No PrimeKG row is
committed to this repo (D27); ``scripts/fetch_primekg.py`` downloads the file into ``.cache/primekg``.

What :func:`read_kg` keeps, streaming the file with :mod:`csv`: the ``drug`` and ``disease`` nodes, and
the ``contraindication`` rows, with each reverse-direction copy (disease, drug) collapsed into the
(drug, disease) pair it repeats.

What :func:`link` adds, to a **copy** of the graph (the input is never changed), all with
``Kind.KNOWLEDGE``, source ``PrimeKG kg.csv`` and rule ``exact-name-v1``:

- ``PrimeKG`` nodes (``PrimeKG/<source>:<id>``) for the PrimeKG drugs and diseases that matched;
- ``CROSS_REF`` from an RxNorm Concept to a PrimeKG drug whose name equals, ignoring case, one of the
  ingredients :func:`ingredients` reads from the Concept's display;
- ``CROSS_REF`` from a SNOMED CT Concept that codes a Condition to a PrimeKG disease whose name equals,
  ignoring case, the display minus its semantic tag (:func:`disease_name`);
- ``CONTRAINDICATES`` from the RxNorm Concept to the SNOMED CT Concept when PrimeKG has a
  contraindication row for the matched drug and disease. The direction follows PrimeKG's
  (drug, disease) rows: the drug is listed as contraindicated for the disease.

No fuzzy matching, no salt or synonym handling: a name either matches exactly or not at all. A graph
that is already linked (it has ``PrimeKG`` nodes or ``meta.primekg``) is refused, so every edge the
summary counts as added is new.

An RxNorm Concept counts as *linked* when at least one of its ingredients matched, and as *fully
linked* when every ingredient parsed from its display matched; a partly linked combination product gets
no ``CROSS_REF`` and no ``CONTRAINDICATES`` edge for its unmatched ingredients.

The results (the summary and every demo-query row) carry a ``data_label``: the input graph's own
``meta.data_label`` when it has one, otherwise ``"synthetic"``, stated as an assumption in
``data_label_basis`` (graphs built by ``medigraph build`` carry no label; this project builds them from
synthetic Synthea cohorts only). The note says "not clinical advice", and "synthetic data" only when the
label is ``synthetic``. Nothing here has been reviewed for precision.
"""

from __future__ import annotations

import csv
import hashlib
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .graph import Graph, Kind, Node, Provenance
from .query import patients
from .timeutil import parse

KG_DOI = "doi:10.7910/DVN/IXA7BM"
KG_FILE_ID = 6180620
KG_URL = f"https://dataverse.harvard.edu/api/access/datafile/{KG_FILE_ID}"
KG_BYTES = 981_751_236
KG_MD5 = "aac8191d4fbc5bf09cdf8c3c78b4e75f"
DEFAULT_KG = Path(".cache/primekg/kg.csv")

SOURCE = "PrimeKG kg.csv"
RULE = "exact-name-v1"
LABEL = "PrimeKG"
NOT_ADVICE = "not clinical advice"
DATA_LABEL = "synthetic"
ASSUMED_LABEL = (
    "assumed: the input graph carries no data_label; medigraph builds its graphs from synthetic Synthea "
    "cohorts"
)
HEADER = (
    "relation", "display_relation", "x_index", "x_id", "x_type", "x_name", "x_source",
    "y_index", "y_id", "y_type", "y_name", "y_source",
)  # fmt: skip
KEEP_TYPES = ("drug", "disease")
CONTRAINDICATION = "contraindication"

RXNORM = "http://www.nlm.nih.gov/research/umls/rxnorm"
SNOMED = "http://snomed.info/sct"
DRUG_PATH = "Concept.display ingredient == PrimeKG drug name"
DISEASE_PATH = "Concept.display minus semantic tag == PrimeKG disease name"
CONTRA_PATH = "relation=contraindication (drug, disease)"


class PrimeKGError(ValueError):
    pass


def data_label(g: Graph) -> tuple[str, str]:
    """The graph's data label and where it came from: ``meta.data_label``; else the
    ``meta.primekg.data_label`` the link recorded; else ``"synthetic"``, stated as an assumption."""
    label = g.meta.get("data_label")
    if isinstance(label, str) and label:
        return label, "input graph meta.data_label"
    recorded = g.meta.get("primekg")
    if isinstance(recorded, dict) and isinstance(recorded.get("data_label"), str) and recorded["data_label"]:
        return recorded["data_label"], "meta.primekg.data_label"
    return DATA_LABEL, ASSUMED_LABEL


def note(label: str) -> str:
    """``synthetic data, not clinical advice`` for synthetic data; otherwise only ``not clinical advice``."""
    return f"synthetic data, {NOT_ADVICE}" if label == DATA_LABEL else NOT_ADVICE


# ---- names -------------------------------------------------------------------------------------------
# RxNorm strength units (the unit of a strength token, optionally per a second unit: MG/ML, UNT/ML).
_UNIT = r"(?:MG|MCG|MEQ|MMOL|UNT|ML|ACTUAT|HR|BAU|PNU|AU|IR|CELLS|SQ-HDM|%)(?:/(?:ML|MG|ACTUAT|HR|L))?"
_STRENGTH = re.compile(rf"(?<![\w.])\d+(?:\.\d+)?\s*{_UNIT}(?![\w/])")
# Before the ingredient: an NDA label, a quantity or release prefix ("0.4 ML", "24 HR", "120 ACTUAT"),
# or a pack component count ("{21 (", "7 (").
_PREFIX = re.compile(rf"^(?:NDA\d+\s+|\{{?\s*\d+\s*\(\s*|\d+(?:\.\d+)?\s*{_UNIT}\s+)+")
_BRAND = re.compile(r"\s*\[[^\]]*\]\s*$")
_COMPONENT_SPLIT = " / "

# SNOMED CT semantic tags (the parenthesised word(s) that end a fully specified name).
SEMANTIC_TAGS = frozenset(
    {
        "disorder", "finding", "situation", "procedure", "morphologic abnormality", "body structure",
        "observable entity", "qualifier value", "regime/therapy", "event", "person", "substance",
        "product", "organism", "physical object", "record artifact", "environment", "social concept",
        "attribute", "assessment scale", "cell", "cell structure", "clinical drug", "medicinal product",
        "medicinal product form", "occupation", "specimen", "staging scale", "tumor staging",
        "physical force", "geographic location", "life style", "ethnic group", "racial group",
        "religion/philosophy", "disposition", "role", "dose form",
    }
)  # fmt: skip
_TAG = re.compile(r"\s+\(([^()]+)\)\s*$")


def ingredients(display: str | None) -> tuple[str, ...]:
    """The ingredient names in an RxNorm display, in order, without repeats.

    A trailing ``[Brand]`` is dropped and the display is split into components on ``" / "`` (a
    combination product names each ingredient with its own strength). In each component, quantity,
    release and pack prefixes (``24 HR``, ``0.4 ML``, ``{21 (``) are stripped and the ingredient is the
    text before the first strength token (``325 MG``, ``100 UNT/ML``), or the whole component when it
    has none. Salt and form words stay: ``metoprolol succinate 50 MG ...`` gives ``metoprolol
    succinate``.
    """
    if not display:
        return ()
    out: list[str] = []
    for comp in _BRAND.sub("", display.strip()).split(_COMPONENT_SPLIT):
        comp = _PREFIX.sub("", comp.strip())
        m = _STRENGTH.search(comp)
        name = _trim(comp[: m.start()] if m else comp)
        if name and name.casefold() not in {x.casefold() for x in out}:
            out.append(name)
    return tuple(out)


_PAIRS = {")": "(", "}": "{", "(": ")", "{": "}"}


def _trim(text: str) -> str:
    """Strip spaces, commas, semicolons and unbalanced brackets from both ends (a pack component
    leaves ``... Tablet)``); balanced ones stay: ``protamine sulfate (USP)``."""
    s = text.strip(" ,;")
    while s and s[-1] in ")}" and s.count(s[-1]) > s.count(_PAIRS[s[-1]]):
        s = s[:-1].rstrip(" ,;")
    while s and s[0] in "({" and s.count(s[0]) > s.count(_PAIRS[s[0]]):
        s = s[1:].lstrip(" ,;")
    return s


def semantic_tag(display: str | None) -> str | None:
    m = _TAG.search(display or "")
    return m.group(1) if m and m.group(1) in SEMANTIC_TAGS else None


def disease_name(display: str | None) -> str:
    """A SNOMED CT display minus its semantic tag: ``Essential hypertension (disorder)`` gives
    ``Essential hypertension``. Only a known tag is removed (``Severe anxiety (panic)`` stays)."""
    text = (display or "").strip()
    return _TAG.sub("", text).strip() if semantic_tag(text) else text


def key(name: str) -> str:
    """The match key: exact, ignoring case only."""
    return name.casefold()


# ---- reading kg.csv ----------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class KGNode:
    index: str
    id: str
    type: str
    name: str
    source: str

    @property
    def node_id(self) -> str:
        return f"{LABEL}/{self.source}:{self.id}"


@dataclass
class KGSubset:
    drugs: dict[str, KGNode] = field(default_factory=dict)  # by PrimeKG node index
    diseases: dict[str, KGNode] = field(default_factory=dict)
    contraindications: set[tuple[str, str]] = field(default_factory=set)  # (drug index, disease index)
    counts: dict[str, int] = field(default_factory=dict)

    def names(self, kind: str) -> dict[str, list[KGNode]]:
        nodes = self.drugs if kind == "drug" else self.diseases
        out: dict[str, list[KGNode]] = defaultdict(list)

        # numeric indexes (all of PrimeKG's) in number order, then any others by text: one key type,
        # so a mixed set cannot raise TypeError
        def order(n: KGNode) -> tuple[int, int, str]:
            return (0, int(n.index), "") if n.index.isdigit() else (1, 0, n.index)

        for n in sorted(nodes.values(), key=order):
            out[key(n.name)].append(n)
        return dict(out)


def read_kg(path: str | Path) -> KGSubset:
    """Stream ``kg.csv``: keep drug and disease nodes and the contraindication pairs.

    Raises on a header that is not PrimeKG's, a row with the wrong number of fields, or a node index
    that comes back with a different id, type or name.
    """
    kg = KGSubset()
    seen: dict[tuple[str, str], int] = {}  # (drug, disease) -> bit 1 forward row, bit 2 reverse row
    c: Counter[str] = Counter()
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        if tuple(header or ()) != HEADER:
            raise PrimeKGError(f"{path}: header is not PrimeKG's kg.csv header: {header}")
        for line, row in enumerate(reader, start=2):
            if len(row) != len(HEADER):
                raise PrimeKGError(f"{path}:{line}: {len(row)} fields, expected {len(HEADER)}")
            rel, _, xi, xid, xt, xn, xs, yi, yid, yt, yn, ys = row
            c["rows"] += 1
            for idx, nid, ntype, name, src in ((xi, xid, xt, xn, xs), (yi, yid, yt, yn, ys)):
                if ntype not in KEEP_TYPES:
                    continue
                table = kg.drugs if ntype == "drug" else kg.diseases
                known = table.get(idx)
                if known is None:
                    table[idx] = KGNode(idx, nid, ntype, name, src)
                elif (known.id, known.name, known.source) != (nid, name, src):
                    raise PrimeKGError(f"{path}:{line}: node index {idx} differs from its first row")
            if rel != CONTRAINDICATION:
                continue
            c["contraindication_rows"] += 1
            if (xt, yt) == ("drug", "disease"):
                pair, bit = (xi, yi), 1
                c["forward_rows"] += 1
            elif (xt, yt) == ("disease", "drug"):
                pair, bit = (yi, xi), 2
                c["reverse_rows"] += 1
            else:
                c["other_type_rows"] += 1
                continue
            if pair in seen:
                c["duplicate_rows_collapsed"] += 1
                if seen[pair] & bit:
                    c["same_direction_repeats"] += 1
            seen[pair] = seen.get(pair, 0) | bit
    kg.contraindications = set(seen)
    for bits in seen.values():
        c[{1: "pairs_forward_only", 2: "pairs_reverse_only", 3: "pairs_both_directions"}[bits]] += 1
    kg.counts = {
        "rows": c["rows"],
        "drug_nodes": len(kg.drugs),
        "disease_nodes": len(kg.diseases),
        "contraindication_rows": c["contraindication_rows"],
        "forward_rows": c["forward_rows"],
        "reverse_rows": c["reverse_rows"],
        "other_type_rows": c["other_type_rows"],
        "contraindication_pairs": len(seen),
        "duplicate_rows_collapsed": c["duplicate_rows_collapsed"],
        "same_direction_repeats": c["same_direction_repeats"],
        "pairs_both_directions": c["pairs_both_directions"],
        "pairs_forward_only": c["pairs_forward_only"],
        "pairs_reverse_only": c["pairs_reverse_only"],
    }
    return kg


def md5_file(path: str | Path, chunk: int = 1 << 20) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        while block := f.read(chunk):
            h.update(block)
    return h.hexdigest()


def kg_file_info(path: str | Path, *, md5: bool = True) -> dict[str, Any]:
    """Name, size and (optionally) md5 of the kg file, and whether they match the Dataverse file."""
    p = Path(path)
    info: dict[str, Any] = {"file": p.name, "bytes": p.stat().st_size, "dataverse_file_id": KG_FILE_ID}
    if md5:
        info["md5"] = md5_file(p)
        info["matches_dataverse_md5"] = info["md5"] == KG_MD5
    return info


# ---- linking -----------------------------------------------------------------------------------------
@dataclass
class LinkResult:
    graph: Graph
    summary: dict[str, Any]
    links: list[dict[str, Any]]  # one row per CROSS_REF edge
    contraindications: list[dict[str, Any]]  # one row per CONTRAINDICATES edge


def drug_concepts(g: Graph) -> list[Node]:
    return sorted(
        (n for n in g.nodes_by_label("Concept") if n.props.get("system_uri") == RXNORM),
        key=lambda n: n.id,
    )


def disease_concepts(g: Graph) -> list[Node]:
    """SNOMED CT Concepts that code at least one Condition."""
    out = []
    for n in g.nodes_by_label("Concept"):
        if n.props.get("system_uri") != SNOMED:
            continue
        if any(g.node(e.src).label == "Condition" for e in g.in_edges(n.id, "CODED_AS")):
            out.append(n)
    return sorted(out, key=lambda n: n.id)


def _count(g: Graph, label: str) -> int:
    return sum(1 for _ in g.nodes_by_label(label))


def _edge_count(g: Graph, etype: str) -> int:
    return sum(1 for e in g.edges if e.type == etype)


def _ratio(a: int, b: int) -> float | None:
    return round(a / b, 4) if b else None


def prescription_counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    """What :func:`contraindicated_prescriptions` rows amount to. A row is one (prescription, drug code,
    condition code, Condition) match, so one prescription can give several rows (one per condition)."""
    return {
        "prescriptions": len({r["medication_request"] for r in rows}),
        "prescription_condition_pairs": len({(r["medication_request"], r["condition"]) for r in rows}),
        "rows": len(rows),
        "patients": len({r["patient"] for r in rows}),
    }


def ensure_unlinked(g: Graph) -> None:
    """Raise :class:`PrimeKGError` when ``g`` is already linked (it has ``PrimeKG`` nodes or
    ``meta.primekg``): linking it again would add no edges and overwrite the recorded summary."""
    if "primekg" in g.meta or _count(g, LABEL):
        raise PrimeKGError(
            "the graph is already linked to PrimeKG (it has PrimeKG nodes or meta.primekg); "
            "link the graph medigraph build wrote instead"
        )


def link(g: Graph, kg: KGSubset, *, kg_info: dict[str, Any] | None = None) -> LinkResult:
    """Link a copy of ``g`` to ``kg``; ``g`` itself is left unchanged. An already-linked ``g`` is
    refused (:func:`ensure_unlinked`)."""
    ensure_unlinked(g)
    label, label_basis = data_label(g)
    out = Graph.from_json(g.to_json())  # a deep copy: nothing below can reach g's dicts or lists
    drug_names, disease_names = kg.names("drug"), kg.names("disease")
    links: list[dict[str, Any]] = []
    drug_links: dict[str, list[str]] = defaultdict(list)  # PrimeKG drug index -> Concept ids
    disease_links: dict[str, list[str]] = defaultdict(list)

    def cross_ref(concept: Node, kn: KGNode, matched: str, path: str) -> None:
        out.add_node(kn.node_id, LABEL, name=kn.name, primekg_type=kn.type, primekg_id=kn.id,
                     primekg_source=kn.source, primekg_index=kn.index)  # fmt: skip
        out.add_edge(concept.id, "CROSS_REF", kn.node_id, Provenance(Kind.KNOWLEDGE, SOURCE, path, RULE),
                     matched=matched)  # fmt: skip
        links.append({"concept": concept.id, "display": concept.props.get("display"), "matched": matched,
                      "primekg": kn.node_id, "primekg_name": kn.name, "primekg_type": kn.type})  # fmt: skip

    drugs = drug_concepts(out)
    ingredient_keys: set[str] = set()
    ingredient_hits: set[str] = set()
    unparsed = 0
    drugs_linked = drugs_fully_linked = drugs_partly_linked = 0
    for concept in drugs:
        ings = ingredients(concept.props.get("display"))
        unparsed += not ings
        matched = 0  # ingredients of this concept that matched a PrimeKG drug
        for ing in ings:
            ingredient_keys.add(key(ing))
            hits = drug_names.get(key(ing), ())
            for kn in hits:
                ingredient_hits.add(key(ing))
                cross_ref(concept, kn, ing, DRUG_PATH)
                drug_links[kn.index].append(concept.id)
            matched += bool(hits)
        drugs_linked += matched > 0
        drugs_fully_linked += bool(ings) and matched == len(ings)
        drugs_partly_linked += 0 < matched < len(ings)

    diseases = disease_concepts(out)
    diseases_linked = 0
    ambiguous = 0
    by_tag: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for concept in diseases:
        display = concept.props.get("display")
        name = disease_name(display)
        tag = semantic_tag(display) or "(no tag)"
        by_tag[tag][1] += 1
        matches = disease_names.get(key(name), []) if name else []
        ambiguous += len(matches) > 1
        for kn in matches:
            cross_ref(concept, kn, name, DISEASE_PATH)
            disease_links[kn.index].append(concept.id)
        if matches:
            diseases_linked += 1
            by_tag[tag][0] += 1

    via: dict[tuple[str, str], list[str]] = defaultdict(list)
    for d_idx, s_idx in kg.contraindications:
        if d_idx in drug_links and s_idx in disease_links:
            for rx in drug_links[d_idx]:
                for sn in disease_links[s_idx]:
                    via[(rx, sn)].append(f"{kg.drugs[d_idx].node_id}|{kg.diseases[s_idx].node_id}")
    contraindications = []
    for (rx, sn), pairs in sorted(via.items()):
        out.add_edge(rx, "CONTRAINDICATES", sn, Provenance(Kind.KNOWLEDGE, SOURCE, CONTRA_PATH, RULE),
                     via=sorted(set(pairs)))  # fmt: skip
        contraindications.append({"drug": rx, "drug_display": out.node(rx).props.get("display"),
                                  "disease": sn, "disease_display": out.node(sn).props.get("display"),
                                  "via": sorted(set(pairs))})  # fmt: skip

    summary: dict[str, Any] = {
        "data_label": label,
        "data_label_basis": label_basis,
        "note": note(label),
        "source": SOURCE,
        "rule": RULE,
        "kg": {**(kg_info or {}), **kg.counts},
        "drugs": {
            "rxnorm_concepts": len(drugs),
            "linked_means": "at least one ingredient parsed from the display matched a PrimeKG drug",
            "linked": drugs_linked,
            "coverage": _ratio(drugs_linked, len(drugs)),
            "fully_linked": drugs_fully_linked,
            "full_coverage": _ratio(drugs_fully_linked, len(drugs)),
            "partly_linked": drugs_partly_linked,
            "no_ingredient_parsed": unparsed,
            "distinct_ingredients": len(ingredient_keys),
            "distinct_ingredients_linked": len(ingredient_hits),
            "ingredient_coverage": _ratio(len(ingredient_hits), len(ingredient_keys)),
        },
        "diseases": {
            "snomed_condition_concepts": len(diseases),
            "linked": diseases_linked,
            "coverage": _ratio(diseases_linked, len(diseases)),
            "matched_more_than_one_primekg_disease": ambiguous,
            "by_semantic_tag": {t: {"linked": v[0], "concepts": v[1]} for t, v in sorted(by_tag.items())},
        },
        "added": {  # counted in the output graph, so only edges that were not there before
            "primekg_nodes": _count(out, LABEL) - _count(g, LABEL),
            "cross_ref_edges": _edge_count(out, "CROSS_REF") - _edge_count(g, "CROSS_REF"),
            "contraindicates_edges": _edge_count(out, "CONTRAINDICATES") - _edge_count(g, "CONTRAINDICATES"),
        },
    }
    out.meta["primekg"] = summary  # before the demo query, which reads the data label from it
    summary["contraindicated_prescriptions"] = {
        "condition_active_at_prescription": prescription_counts(contraindicated_prescriptions(out)),
        "condition_at_any_time": prescription_counts(
            contraindicated_prescriptions(out, at_prescription_time=False)
        ),
    }
    return LinkResult(out, summary, links, contraindications)


# ---- demo query ----------------------------------------------------------------------------------------
def contraindicated_prescriptions(
    g: Graph, patient_id: str | None = None, *, at_prescription_time: bool = True
) -> list[dict[str, Any]]:
    """Prescriptions of a drug PrimeKG lists as contraindicated for a condition the patient has a
    Condition record for. Not clinical advice; every row carries the graph's ``data_label``.

    A MedicationRequest (the patient's ``PRESCRIBED`` edge, so not a "do not prescribe" record) counts
    when one of its codes has a ``CONTRAINDICATES`` edge to a code of one of the patient's Conditions.
    With ``at_prescription_time`` (default) the Condition must have started at or before the
    prescription's start and not ended by then; without it, any of the patient's Conditions counts.
    A Condition with no end date that is still marked as over (``abated`` from an undated FHIR
    abatement, or a ``clinical_status`` of resolved, inactive or remission) has an unknown end, so it
    is not counted as active at the prescription.

    One row per (prescription, drug code, condition code, Condition) match: a prescription with two
    matching Conditions gives two rows (:func:`prescription_counts` counts prescriptions and pairs).
    """
    label = data_label(g)[0]
    rows = []
    for pid in [patient_id] if patient_id else patients(g):
        by_code: dict[str, list[Node]] = defaultdict(list)
        for cond in g.successors(pid, "HAS_CONDITION"):
            for e in g.out_edges(cond.id, "CODED_AS"):
                by_code[e.dst].append(cond)
        for mr in g.successors(pid, "PRESCRIBED"):
            t = parse(mr.props.get("effective_start"))
            for coded in g.out_edges(mr.id, "CODED_AS"):
                for ci in g.out_edges(coded.dst, "CONTRAINDICATES"):
                    for cond in by_code.get(ci.dst, ()):
                        onset = parse(cond.props.get("effective_start"))
                        end = parse(cond.props.get("effective_end"))
                        active = (
                            t is not None
                            and onset is not None
                            and onset <= t
                            and (end > t if end is not None else not _ended_undated(cond))
                        )
                        if at_prescription_time and not active:
                            continue
                        rows.append(
                            {
                                "patient": pid,
                                "medication_request": mr.id,
                                "prescribed": mr.props.get("effective_start"),
                                "drug": coded.dst,
                                "drug_display": g.node(coded.dst).props.get("display"),
                                "condition": cond.id,
                                "condition_code": ci.dst,
                                "condition_display": g.node(ci.dst).props.get("display"),
                                "condition_onset": cond.props.get("effective_start"),
                                "condition_end": cond.props.get("effective_end"),
                                "condition_active_at_prescription": active,
                                "primekg_via": ci.props.get("via", []),
                                "data_label": label,
                                "note": note(label),
                            }
                        )
    rows.sort(key=lambda r: (r["patient"], parse(r["prescribed"]) or _LAST, r["medication_request"],
                             r["condition"]))  # fmt: skip
    return rows


_LAST = datetime.max.replace(tzinfo=UTC)
_OVER = frozenset({"resolved", "inactive", "remission"})


def _ended_undated(cond: Node) -> bool:
    """Whether a Condition is marked as over (abated, or resolved/inactive/remission) though it has
    no end date."""
    return bool(cond.props.get("abated")) or cond.props.get("clinical_status") in _OVER
