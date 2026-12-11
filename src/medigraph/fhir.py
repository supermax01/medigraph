"""Lift a FHIR R4 Bundle into a medigraph :class:`~medigraph.graph.Graph`.

Every edge produced here is ``Kind.ASSERTED``: it mirrors a reference or coded field that is
present in the bundle, and its provenance names the resource and FHIR element it came from.
Anything the builder cannot use is counted in :class:`BuildReport`, never dropped silently.
"""

from __future__ import annotations

import base64
import binascii
import gzip
import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .graph import Graph, Kind, Provenance
from .timeutil import parse, to_iso

# Short, stable names for the code systems Synthea and US Core use.
SYSTEMS: dict[str, str] = {
    "http://snomed.info/sct": "SNOMED",
    "http://loinc.org": "LOINC",
    "http://www.nlm.nih.gov/research/umls/rxnorm": "RXNORM",
    "http://hl7.org/fhir/sid/cvx": "CVX",
    "http://hl7.org/fhir/sid/icd-10-cm": "ICD10CM",
    "http://hl7.org/fhir/sid/icd-10": "ICD10",  # what Synthea v4.0.0 writes
    "http://www.ada.org/cdt": "CDT",  # dental procedure codes (Synthea v4.0.0 dental module)
    "http://www.ama-assn.org/go/cpt": "CPT",
    "http://unitsofmeasure.org": "UCUM",
    "http://dicom.nema.org/resources/ontology/DCM": "DCM",
    # Synthea's ImagingStudy.series.modality system: the page that lists DICOM CID 29 (modalities)
    "http://dicom.nema.org/medical/dicom/current/output/chtml/part16/sect_CID_29.html": "DICOM-CID29",
}

# Billing and audit resources carry no clinical facts of their own; skipped unless asked for.
DEFAULT_EXCLUDE = frozenset({"Claim", "ExplanationOfBenefit", "Provenance"})

# The edge from the patient to each kind of record. Anything else gets HAS_RECORD.
PATIENT_EDGE: dict[str, str] = {
    "Encounter": "HAS_ENCOUNTER",
    "Condition": "HAS_CONDITION",
    "Observation": "HAS_FINDING",
    "MedicationRequest": "PRESCRIBED",
    "MedicationAdministration": "ADMINISTERED",
    "MedicationStatement": "TAKES",
    "MedicationDispense": "DISPENSED",
    "Procedure": "UNDERWENT",
    "Immunization": "RECEIVED",
    "AllergyIntolerance": "HAS_ALLERGY",
    "DiagnosticReport": "HAS_REPORT",
    "DocumentReference": "HAS_NOTE",
    "CarePlan": "HAS_CAREPLAN",
    "CareTeam": "HAS_CARETEAM",
    "Goal": "HAS_GOAL",
    "Device": "HAS_DEVICE",
    "ImagingStudy": "HAS_IMAGING",
    "SupplyDelivery": "SUPPLIED",
}
# Edge types from a patient to one of its events (eval: query.events and its Cypher twin): the
# PATIENT_EDGE types, HAS_RECORD, and their NOT_ twins for negated events. A patient's other out-edges,
# such as PERFORMED_BY to its managingOrganization, do not point at events.
_EVENT_BASE = (*PATIENT_EDGE.values(), "HAS_RECORD")
EVENT_EDGE_TYPES = frozenset(_EVENT_BASE) | frozenset(f"NOT_{t}" for t in _EVENT_BASE)

# The element that holds the "what is this" code, per resource type.
CODE_ELEMENT: dict[str, str] = {
    "Condition": "code",
    "Observation": "code",
    "Procedure": "code",
    "AllergyIntolerance": "code",
    "DiagnosticReport": "code",
    "Immunization": "vaccineCode",
    "Encounter": "type",
    "MedicationRequest": "medicationCodeableConcept",
    "MedicationAdministration": "medicationCodeableConcept",
    "MedicationStatement": "medicationCodeableConcept",
    "MedicationDispense": "medicationCodeableConcept",
    "Medication": "code",
    "DocumentReference": "type",
    "CarePlan": "category",
    "Device": "type",
    "Goal": "description",
    "ImagingStudy": "procedureCode",
}
# US Core puts a fixed "assess-plan" classification first in every CarePlan.category (Synthea
# does too). It says nothing about which plan it is, so it is kept as the ``category`` prop and
# left out of CODED_AS and the display.
US_CORE_CAREPLAN_CATEGORY = "http://hl7.org/fhir/us/core/CodeSystem/careplan-category"
MEDICATION_TYPES = frozenset(
    {"MedicationRequest", "MedicationAdministration", "MedicationStatement", "MedicationDispense"}
)

# Node labels: the FHIR resource type, except notes, which get their own label.
LABEL_OVERRIDES = {"DocumentReference": "Note"}

# Statuses that mean "this did not happen" (kept, flagged negated) or "this record is wrong" (skipped).
NOT_DONE_STATUSES = frozenset({"not-done", "not-taken", "declined"})
ERROR_STATUS = "entered-in-error"


def entered_in_error(res: dict[str, Any]) -> bool:
    """``status`` entered-in-error, or a ``verificationStatus`` coding entered-in-error (eval-spec S10).

    Condition and AllergyIntolerance have no ``status``; ``verificationStatus`` is how they say it.
    """
    if res.get("status") == ERROR_STATUS:
        return True
    vs = res.get("verificationStatus")
    return isinstance(vs, dict) and any(
        isinstance(c, dict) and c.get("code") == ERROR_STATUS for c in _as_list(vs.get("coding"))
    )


def _as_list(x: Any) -> list[Any]:
    """FHIR elements that are 0..1 in one resource are 0..* in another; accept both shapes."""
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


@dataclass
class BuildReport:
    """What the builder did, so nothing is dropped silently."""

    resources_seen: Counter[str] = field(default_factory=Counter)
    resources_skipped: Counter[str] = field(default_factory=Counter)
    resources_duplicated: Counter[str] = field(default_factory=Counter)
    resources_entered_in_error: Counter[str] = field(default_factory=Counter)
    resources_negated: Counter[str] = field(default_factory=Counter)
    resources_synthetic_id: Counter[str] = field(default_factory=Counter)
    entries_without_resource: int = 0
    unresolved_references: Counter[str] = field(default_factory=Counter)
    references_to_excluded: Counter[str] = field(default_factory=Counter)
    references_to_entered_in_error: Counter[str] = field(default_factory=Counter)
    notes_decoded: int = 0
    notes_undecodable: int = 0
    notes_url_unresolved: int = 0

    # Counters added after graphs were recorded. They are left out of to_dict() while empty, so a build
    # that never meets the case writes the same build report, and the same graph content_sha256, as
    # before (graph.meta["build_reports"] is part of the hash).
    _OMIT_IF_EMPTY = frozenset({"references_to_entered_in_error"})

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in self.__dict__.items():
            if k in self._OMIT_IF_EMPTY and not v:
                continue
            out[k] = dict(sorted(v.items())) if isinstance(v, Counter) else v
        return out


def concept_id(system: str, code: str) -> str:
    return f"Concept/{SYSTEMS.get(system, system)}|{code}"


def read_json_file(path: str | Path) -> Any:
    """Parse a ``.json`` or gzip-compressed ``.json.gz`` file."""
    p = Path(path)
    if p.name.endswith(".gz"):
        with gzip.open(p, "rb") as f:
            return json.loads(f.read().decode("utf-8"))
    return json.loads(p.read_text(encoding="utf-8"))


def is_bundle(data: Any) -> bool:
    return isinstance(data, dict) and data.get("resourceType") == "Bundle"


def load_bundles(paths: Iterable[str | Path]) -> list[dict[str, Any]]:
    """Read FHIR Bundle files (``.json`` or ``.json.gz``); anything that is not a Bundle is an error."""
    out = []
    for p in paths:
        data = read_json_file(p)
        if not is_bundle(data):
            got = data.get("resourceType") if isinstance(data, dict) else type(data).__name__
            raise ValueError(f"{p}: expected a FHIR Bundle, got {got!r}")
        out.append(data)
    return out


_NO_LAST_UPDATED = datetime.min.replace(tzinfo=UTC)


def _version_key(res: dict[str, Any]) -> tuple[bool, datetime]:
    """Order of copies of one resource (eval-spec S4): by ``meta.lastUpdated`` as a UTC instant, a copy
    without it older than any copy with it. ``versionId`` is not used; equal keys are a tie, and the
    caller keeps the copy that comes later in input order."""
    updated = parse((res.get("meta") or {}).get("lastUpdated"))
    return (updated is not None, updated or _NO_LAST_UPDATED)


def _record(res: dict[str, Any]) -> dict[str, Any]:
    """What a later ``build_graph(..., graph=g)`` call needs of a resource indexed now: its version key
    (S4), whether it is entered in error (S10), how references reach it (S5) and, for a Medication,
    its code (S12). Medication and entered-in-error resources never become nodes, so this is the only
    trace of them."""
    rec = {k: res[k] for k in ("resourceType", "id", "status", "verificationStatus") if k in res}
    updated = (res.get("meta") or {}).get("lastUpdated")
    if updated:
        rec["meta"] = {"lastUpdated": updated}
    if res.get("_full_urls"):
        rec["_full_urls"] = list(res["_full_urls"])
    if res.get("identifier"):
        rec["identifier"] = res["identifier"]
    if res["resourceType"] == "Medication" and "code" in res:
        rec["code"] = res["code"]
    return rec


class _Builder:
    def __init__(self, graph: Graph, exclude: frozenset[str]) -> None:
        self.g = graph
        self.exclude = exclude
        self.report = BuildReport()
        self.by_ref: dict[str, dict[str, Any]] = {}  # canonical "Type/id" -> resource
        self.canon: dict[str, str] = {}  # any alias (fullUrl, Type/id) -> canonical "Type/id"
        self.by_identifier: dict[tuple[str, str, str], str] = {}  # (type, system, value) -> canonical
        self.ambiguous: set[tuple[str, str, str]] = set()  # identifiers that more than one resource carries
        self.prior: dict[str, dict[str, Any]] = {}  # canonical -> record from an earlier call (_record)
        self.contained_of: dict[str, list[str]] = {}  # owner node id -> its contained node ids
        self._seed_from_graph()

    def _register_identifier(self, key: tuple[str, str, str], canonical: str) -> None:
        if self.by_identifier.get(key, canonical) != canonical:
            self.ambiguous.add(key)
        self.by_identifier[key] = canonical

    def _seed_from_graph(self) -> None:
        """When extending a graph, references to nodes already in it must resolve to them.

        Resources an earlier ``build_graph`` call indexed also come back from ``graph.builder_state``:
        their ``lastUpdated``, so an older copy in this call loses (S4), and the Medication and
        entered-in-error resources, which have no node, so references to them fold (S12) or drop (S10)
        as in a single call. A graph read back from JSON has no builder state; it is seeded from its
        nodes only.
        """
        for n in self.g.nodes:
            owner = n.props.get("contained_in")
            if owner and "#" in n.id:
                self.contained_of.setdefault(owner, []).append(n.id)
            if n.props.get("unresolved") or "resource_type" not in n.props or "#" in n.id:
                continue
            self.canon[n.id] = n.id
            for system, value in n.props.get("identifiers", []) or []:
                self._register_identifier((n.props["resource_type"], system, value), n.id)
            for alias in n.props.get("full_urls", []) or []:
                self.canon[alias] = n.id
        for canonical, rec in self.g.builder_state.get("records", {}).items():
            self.prior[canonical] = self.by_ref[canonical] = rec
            self.canon[canonical] = canonical
            for alias in rec.get("_full_urls", []):
                self.canon[alias] = canonical
            for ident in _as_list(rec.get("identifier")):
                if isinstance(ident, dict) and ident.get("system") and ident.get("value"):
                    self._register_identifier(
                        (rec["resourceType"], ident["system"], ident["value"]), canonical
                    )

    def save_state(self, kept: list[dict[str, Any]]) -> None:
        """Record this call's kept copies in ``graph.builder_state`` for a later extending call."""
        records = self.g.builder_state.setdefault("records", {})
        for res in kept:
            if not res.get("_synthetic_id"):  # positional ids would collide with a later call's
                records[f"{res['resourceType']}/{res['id']}"] = _record(res)

    def _is_eie(self, canonical: str) -> bool:
        """The kept copy of ``canonical`` is entered in error (S10): references to it make no edge."""
        res = self.by_ref.get(canonical)
        return res is not None and entered_in_error(res)

    # ---- indexing ----------------------------------------------------------
    def index(self, bundles: list[dict[str, Any]]) -> list[dict[str, Any]]:
        order: list[str] = []
        seen: set[str] = set()
        for bi, b in enumerate(bundles):
            for ei, entry in enumerate(b.get("entry", []) or []):
                res = entry.get("resource") if isinstance(entry, dict) else None
                if not isinstance(res, dict) or not res.get("resourceType"):
                    self.report.entries_without_resource += 1
                    continue
                rtype, rid = res["resourceType"], res.get("id")
                full = entry.get("fullUrl") or ""
                synthetic = False
                if not rid and full:
                    rid = full.rsplit(":", 1)[-1].rsplit("/", 1)[-1] or None
                if not rid:  # a valid R4 transaction POST may have neither; keep it, flagged
                    rid, synthetic = f"_anon-{bi}-{ei}", True
                    self.report.resources_synthetic_id[rtype] += 1
                res = {**res, "id": rid}
                if synthetic:
                    res["_synthetic_id"] = True
                canonical = f"{rtype}/{rid}"
                if canonical in self.by_ref:  # an earlier copy in this call, or one an earlier call kept
                    self.report.resources_duplicated[rtype] += 1
                    # S4: the later lastUpdated wins; on a tie the copy later in input order wins.
                    if _version_key(res) < _version_key(self.by_ref[canonical]):
                        res = self.by_ref[canonical]  # keep the newer copy already indexed
                if canonical not in seen:
                    seen.add(canonical)
                    order.append(canonical)
                self.by_ref[canonical] = res
                self.canon[canonical] = canonical
                if full:
                    self.canon[full] = canonical
                    res.setdefault("_full_urls", [])
                    if full not in res["_full_urls"]:
                        res["_full_urls"] = [*res["_full_urls"], full]
        # A resource whose copy from an earlier call is still the newest is not lifted again (S4).
        order = [c for c in order if self.by_ref[c] is not self.prior.get(c)]
        # Identifiers come from the kept copy only (S4, S5): a copy that lost the duplicate check must
        # not leave an identifier behind for conditional references to resolve through.
        for canonical in order:
            res = self.by_ref[canonical]
            rtype = res["resourceType"]
            for ident in _as_list(res.get("identifier")):
                if isinstance(ident, dict) and ident.get("system") and ident.get("value"):
                    self._register_identifier((rtype, ident["system"], ident["value"]), canonical)
        return [self.by_ref[c] for c in order]

    def resolve(self, ref: str) -> str | None:
        """Resolve a literal, urn:uuid, absolute or conditional reference to a canonical id."""
        if ref in self.canon:
            return self.canon[ref]
        if "?identifier=" in ref:  # e.g. Practitioner?identifier=http://hl7.org/fhir/sid/us-npi|999
            rtype, _, query = ref.partition("?identifier=")
            system, _, value = query.partition("|")
            return self._by_identifier((rtype.rsplit("/", 1)[-1], system, value))
        if "/" in ref:  # absolute URL ending in Type/id, or Type/id/_history/n
            parts = ref.split("/")
            if "_history" in parts:
                parts = parts[: parts.index("_history")]
            return self.canon.get("/".join(parts[-2:]))
        return None

    def resolve_identifier(self, ident: dict[str, Any], rtype: str | None) -> str | None:
        system, value = ident.get("system"), ident.get("value")
        if not system or not value:
            return None
        if rtype:
            return self._by_identifier((rtype, system, value))
        keys = [k for k in self.by_identifier if k[1] == system and k[2] == value]
        hits = {self.by_identifier[k] for k in keys}
        if len(hits) != 1 or any(k in self.ambiguous for k in keys):
            return None  # ambiguous matches never make an edge
        return hits.pop()

    def _by_identifier(self, key: tuple[str, str, str]) -> str | None:
        """The one resource carrying this identifier; None when none or several do (never pick one)."""
        return None if key in self.ambiguous else self.by_identifier.get(key)

    # ---- helpers -----------------------------------------------------------
    @staticmethod
    def label(rtype: str) -> str:
        return LABEL_OVERRIDES.get(rtype, rtype)

    def _stub(self, stub_id: str, rtype: str, **props: Any) -> str:
        self.g.add_node(stub_id, self.label(rtype), unresolved=True, **props)
        self.report.unresolved_references[rtype] += 1
        return stub_id

    def target_of(self, owner: str, ref_obj: Any, contained: dict[str, str]) -> str | None:
        """Node id a Reference points at, creating a flagged stub when it cannot be resolved.

        Returns None for references to excluded resource types (counted) and for empty references.
        """
        if not isinstance(ref_obj, dict):
            return None
        ref = ref_obj.get("reference")
        declared_type = ref_obj.get("type")
        if not ref:
            ident = ref_obj.get("identifier")
            if not isinstance(ident, dict) or not ident.get("value"):
                return None
            target = self.resolve_identifier(ident, declared_type)
            if target is None:
                rtype = declared_type or "Unknown"
                if rtype in self.exclude:
                    self.report.references_to_excluded[rtype] += 1
                    return None
                key = f"{rtype}?identifier={ident.get('system', '')}|{ident['value']}"
                return self._stub(f"Unresolved/{key}", rtype, reference=key)
        elif ref.startswith("#"):
            if ref in contained:
                return contained[ref]
            return self._stub(f"Unresolved/{owner}{ref}", declared_type or "Unknown", reference=ref)
        else:
            target = self.resolve(ref)
            if target is None:
                head = ref.split("?", 1)[0]
                parts = [p for p in head.split("/") if p]
                rtype = declared_type or (parts[-2] if len(parts) >= 2 else parts[0] if parts else "")
                if not rtype or not rtype[:1].isupper() or rtype.startswith("urn"):
                    rtype = "Unknown"
                if rtype in self.exclude:
                    self.report.references_to_excluded[rtype] += 1
                    return None
                return self._stub(f"Unresolved/{ref}", rtype, reference=ref)
        rtype = target.split("/", 1)[0]
        if rtype in self.exclude:
            self.report.references_to_excluded[rtype] += 1
            return None
        if self._is_eie(target):  # S6, S10: no node, no edge; counted
            self.report.references_to_entered_in_error[rtype] += 1
            return None
        if target not in self.g:
            self.g.add_node(target, self.label(rtype))
        return target

    def link(
        self,
        owner: str,
        ref_obj: Any,
        etype: str,
        path: str,
        contained: dict[str, str],
        *,
        reverse: bool = False,
    ) -> str | None:
        target = self.target_of(owner, ref_obj, contained)
        if target is None:
            return None
        prov = Provenance(Kind.ASSERTED, owner, path)
        if reverse:
            self.g.add_edge(target, etype, owner, prov)
        else:
            self.g.add_edge(owner, etype, target, prov)
        return target

    def add_codes(self, owner: str, cc: Any, etype: str, path: str) -> list[str]:
        """Link a node to one Concept per coding in a CodeableConcept, Coding, or list of them.

        For ``CODED_AS``, the edge to the first coding (the primary coding, D9 and eval-spec S14) gets
        ``primary: true``, unless the node already has a primary ``CODED_AS`` edge. Questions match a
        concept parameter, a first diagnosis, an encounter type or a reason target on the primary
        coding only (docs/questions.md), so the graph has to say which coding that is.
        """
        ids: list[str] = []
        mark = etype == "CODED_AS" and not any(
            e.props.get("primary") for e in self.g.out_edges(owner, "CODED_AS")
        )
        for item in _as_list(cc):
            if not isinstance(item, dict):
                continue
            codings = item.get("coding") if "coding" in item else [item]  # a bare Coding
            for coding in _as_list(codings):
                if not isinstance(coding, dict):
                    continue
                system, code = coding.get("system"), coding.get("code")
                if not system or not code:
                    continue
                cid = concept_id(system, code)
                self.g.add_node(
                    cid,
                    "Concept",
                    system=SYSTEMS.get(system, system),
                    system_uri=system,
                    code=code,
                    display=coding.get("display") or item.get("text"),
                )
                extra = {"primary": True} if mark and not ids else {}
                self.g.add_edge(owner, etype, cid, Provenance(Kind.ASSERTED, owner, path), **extra)
                ids.append(cid)
        return ids

    # ---- per-resource ------------------------------------------------------
    def lift_contained(self, owner: str, res: dict[str, Any]) -> dict[str, str]:
        """Contained resources become nodes scoped to their owner: ``Owner/id#cid``."""
        out: dict[str, str] = {}
        for c in _as_list(res.get("contained")):
            if not isinstance(c, dict) or not c.get("resourceType") or not c.get("id"):
                continue
            cid = f"{owner}#{c['id']}"
            ctype = c["resourceType"]
            self.g.add_node(cid, self.label(ctype), **_core_props(c), contained_in=owner)
            if cid not in self.contained_of.setdefault(owner, []):
                self.contained_of[owner].append(cid)
            element = CODE_ELEMENT.get(ctype)
            if element and element in c:
                self.add_codes(cid, c[element], "CODED_AS", f"{owner}.contained[{c['id']}].{element}")
            out[f"#{c['id']}"] = cid
        return out

    def lift(self, res: dict[str, Any]) -> None:
        rtype, rid = res["resourceType"], res["id"]
        self.report.resources_seen[rtype] += 1
        if rtype in self.exclude:
            self.report.resources_skipped[rtype] += 1
            return
        nid = f"{rtype}/{rid}"
        if entered_in_error(res):
            self.report.resources_entered_in_error[rtype] += 1
            if nid in self.g:
                # Extending a graph: this newer copy retracts a resource an earlier call lifted (S4,
                # S10). Its node, its contained resources and every edge touching them go.
                self._drop_contained(nid)
                self.g.remove_node(nid)
            return
        props = _core_props(res)
        if res.get("_synthetic_id"):
            props["synthetic_id"] = True
        if res.get("_full_urls"):
            props["full_urls"] = res["_full_urls"]
        idents = [
            [i["system"], i["value"]]
            for i in _as_list(res.get("identifier"))
            if isinstance(i, dict) and i.get("system") and i.get("value")
        ]
        if idents:
            props["identifiers"] = idents
        negated = bool(res.get("doNotPerform")) or res.get("status") in NOT_DONE_STATUSES
        if negated:
            props["negated"] = True
            self.report.resources_negated[rtype] += 1
        if rtype == "DocumentReference":
            text = self._note_text(res)
            if text is not None:
                props["text"] = text
        existing = self.g.get(nid)
        if existing is not None and existing.props.get("resource_type"):
            # Re-lift of a resource already in the graph (extending a graph): newest wins, and the
            # old version's own asserted edges go with it. Every edge whose provenance source is this
            # resource touches its node, so only the node's own edges are scanned.
            existing.props.clear()
            self.g.remove_edges(
                lambda e: e.provenance.kind is Kind.ASSERTED and e.provenance.source == nid, at=nid
            )
            self._drop_contained(nid)  # the new version's contained resources replace the old ones
        self.g.add_node(nid, self.label(rtype), **props)
        contained = self.lift_contained(nid, res)
        L = lambda ref, etype, path, **kw: self.link(nid, ref, etype, path, contained, **kw)  # noqa: E731

        # what it is
        element = CODE_ELEMENT.get(rtype)
        if element and element in res:
            self.add_codes(nid, _code_value(res), "CODED_AS", f"{rtype}.{element}")
        if rtype in MEDICATION_TYPES and isinstance(res.get("medicationReference"), dict):
            self._medication_reference(nid, rtype, res["medicationReference"], contained)
        if rtype == "Observation" and "valueCodeableConcept" in res:
            self.add_codes(nid, res["valueCodeableConcept"], "HAS_VALUE", "Observation.valueCodeableConcept")
        if rtype == "SupplyDelivery":
            item = (res.get("suppliedItem") or {}).get("itemCodeableConcept")
            if item:
                self.add_codes(nid, item, "CODED_AS", "SupplyDelivery.suppliedItem.itemCodeableConcept")
        if rtype == "ImagingStudy":
            for s in _as_list(res.get("series")):
                if isinstance(s, dict):
                    self.add_codes(nid, s.get("modality"), "MODALITY", "ImagingStudy.series.modality")
                    self.add_codes(nid, s.get("bodySite"), "BODY_SITE", "ImagingStudy.series.bodySite")

        # whose it is
        subject = res.get("subject") or res.get("patient")
        if subject and rtype != "Patient":
            subj_path = f"{rtype}.subject" if "subject" in res else f"{rtype}.patient"
            base = PATIENT_EDGE.get(rtype, "HAS_RECORD")
            L(subject, f"NOT_{base}" if negated else base, subj_path, reverse=True)

        # when: the encounter it happened in
        ctx = res.get("context")
        if res.get("encounter"):
            enc_refs, enc_path = _as_list(res["encounter"]), f"{rtype}.encounter"
        elif isinstance(ctx, dict) and ("reference" in ctx or isinstance(ctx.get("identifier"), dict)):
            # MedicationAdministration/Statement/Dispense.context: a literal or identifier-only Reference
            enc_refs, enc_path = [ctx], f"{rtype}.context"
        elif isinstance(ctx, dict) and ctx.get("encounter"):  # DocumentReference.context.encounter
            enc_refs, enc_path = _as_list(ctx["encounter"]), f"{rtype}.context.encounter"
        else:
            enc_refs, enc_path = [], ""
        for e in enc_refs:
            ref = (e.get("reference") or e.get("type") or "") if isinstance(e, dict) else ""
            etype = "IN_EPISODE" if "EpisodeOfCare" in str(ref) else "DURING"
            L(e, etype, enc_path)

        # who
        for p in _as_list(res.get("participant")):
            if not isinstance(p, dict):
                continue
            for key in ("individual", "member", "actor"):
                if key in p:
                    L(p[key], "PERFORMED_BY", f"{rtype}.participant.{key}")
                    break
            if "onBehalfOf" in p:
                L(p["onBehalfOf"], "PERFORMED_BY", f"{rtype}.participant.onBehalfOf")
        for p in _as_list(res.get("performer")):
            if isinstance(p, dict):
                L(p.get("actor", p), "PERFORMED_BY", f"{rtype}.performer")
        for key in ("serviceProvider", "requester", "recorder", "asserter", "author", "managingOrganization"):
            for r in _as_list(res.get(key)):
                L(r, "PERFORMED_BY", f"{rtype}.{key}")

        # why
        for r in _as_list(res.get("reasonReference")):
            L(r, "REASON", f"{rtype}.reasonReference")
        if res.get("reasonCode"):
            self.add_codes(nid, res["reasonCode"], "REASON", f"{rtype}.reasonCode")
        for a in _as_list(res.get("addresses")):
            L(a, "REASON", f"{rtype}.addresses")
        for d in _as_list(res.get("diagnosis")):
            if isinstance(d, dict):
                L(d.get("condition"), "DIAGNOSIS", f"{rtype}.diagnosis.condition")

        # structure
        if rtype == "DiagnosticReport":
            for r in _as_list(res.get("result")):
                L(r, "RESULT_OF", "DiagnosticReport.result", reverse=True)
        if rtype == "Observation":
            for m in _as_list(res.get("hasMember")):
                L(m, "MEMBER_OF", "Observation.hasMember", reverse=True)

    def _medication_reference(
        self, nid: str, rtype: str, ref_obj: dict[str, Any], contained: dict[str, str]
    ) -> None:
        ref = ref_obj.get("reference", "")
        if ref.startswith("#") and ref in contained:
            med_node = self.g.node(contained[ref])
            med_edges = self.g.out_edges(med_node.id, "CODED_AS")
            codes = [e.dst for e in med_edges]
            for e in med_edges:  # the Medication's primary coding is the order's primary coding
                self.g.add_edge(
                    nid,
                    "CODED_AS",
                    e.dst,
                    Provenance(Kind.ASSERTED, nid, f"{rtype}.medicationReference→contained"),
                    **({"primary": True} if e.props.get("primary") else {}),
                )
            if med_node.props.get("display"):
                self.g.node(nid).props.setdefault("display", med_node.props["display"])
            if codes:
                return
        if ref:
            target = self.resolve(ref)
        elif isinstance(ref_obj.get("identifier"), dict):  # identifier-only Reference (S5)
            target = self.resolve_identifier(ref_obj["identifier"], ref_obj.get("type") or "Medication")
        else:
            target = None
        med = self.by_ref.get(target or "")
        if med is not None and entered_in_error(med):  # S10: no code, no edge; counted
            self.report.references_to_entered_in_error[med["resourceType"]] += 1
            return
        if med and "code" in med:
            self.add_codes(nid, med["code"], "CODED_AS", f"{rtype}.medicationReference→Medication.code")
            med_display = _display(med)
            if med_display:
                self.g.node(nid).props.setdefault("display", med_display)
        else:
            self.link(nid, ref_obj, "CODED_AS", f"{rtype}.medicationReference", contained)

    def _drop_contained(self, owner: str) -> None:
        for cid in self.contained_of.pop(owner, []):
            self.g.remove_node(cid)

    def _note_text(self, res: dict[str, Any]) -> str | None:
        for content in _as_list(res.get("content")):
            att = (content or {}).get("attachment") or {}
            ctype = str(att.get("contentType", "text/plain"))
            if not ctype.startswith("text/"):
                continue
            data = att.get("data")
            if not data and att.get("url"):
                binary = self.by_ref.get(self.resolve(att["url"]) or "")
                data = binary.get("data") if binary else None
                if not data:
                    self.report.notes_url_unresolved += 1
                    continue
            if not data:
                continue
            try:  # base64Binary may legally contain line breaks
                text = base64.b64decode("".join(str(data).split()), validate=True).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError, ValueError):
                self.report.notes_undecodable += 1
                continue
            self.report.notes_decoded += 1
            return text
        return None


def _core_props(res: dict[str, Any]) -> dict[str, Any]:
    """Pull the time, status and value fields medigraph queries on."""
    rtype = res["resourceType"]
    p: dict[str, Any] = {"resource_type": rtype, "fhir_id": res.get("id")}
    status = res.get("status")
    if isinstance(status, str):
        p["status"] = status
    for key in ("clinicalStatus", "verificationStatus"):
        cc = res.get(key)
        if isinstance(cc, dict):
            codes = [
                c.get("code") for c in _as_list(cc.get("coding")) if isinstance(c, dict) and c.get("code")
            ]
            if codes:
                p[_snake(key)] = codes[0]
    if res.get("doNotPerform") is True:
        p["do_not_perform"] = True
    start, end, start_source = _times(res)
    p["effective_start"] = to_iso(start)
    p["effective_end"] = to_iso(end)
    if start_source:
        p["start_source"] = start_source
    if rtype == "Condition" and (
        res.get("abatementBoolean") is True
        or any(k in res for k in ("abatementAge", "abatementRange", "abatementString"))
        or p["effective_end"]
    ):
        p["abated"] = True
    if rtype == "Patient":
        p["gender"] = res.get("gender")
        p["birth_date"] = res.get("birthDate")
        p["deceased"] = res.get("deceasedDateTime") or res.get("deceasedBoolean")
    if rtype == "Observation":
        vq = res.get("valueQuantity")
        if isinstance(vq, dict) and "value" in vq:
            p["value"] = vq["value"]
            p["value_type"] = "Quantity"
            p["unit"] = vq.get("unit") or vq.get("code")
        for k in ("valueString", "valueBoolean", "valueInteger"):
            if k in res:
                p["value"] = res[k]
                p["value_type"] = k[len("value") :]  # which value[x] the value came from
        comps = res.get("component")
        if comps:
            p["components"] = [_component(c) for c in _as_list(comps) if isinstance(c, dict)]
    if rtype == "Encounter" and isinstance(res.get("class"), dict):
        p["class"] = res["class"].get("code")
    if rtype in ("Observation", "Condition"):
        category = _first_code(res.get("category"))
        if category:
            p["category"] = category
            p["categories"] = _all_codes(res.get("category"))  # "is it a lab": any category coding
    if rtype == "CarePlan":
        us_core = [
            c
            for cc in _as_list(res.get("category"))
            if isinstance(cc, dict)
            for c in _as_list(cc.get("coding"))
            if isinstance(c, dict) and c.get("system") == US_CORE_CAREPLAN_CATEGORY and c.get("code")
        ]
        if us_core:
            p["category"] = str(us_core[0]["code"])
    if rtype == "DocumentReference":
        tags = [
            f"{t['system']}|{t['code']}"
            for t in _as_list((res.get("meta") or {}).get("tag"))
            if isinstance(t, dict) and t.get("system") and t.get("code")
        ]
        if tags:
            p["tags"] = tags
        if isinstance(res.get("description"), str) and res["description"]:
            p["description"] = res["description"]
    display = _display(res)
    if display:
        p["display"] = display
    return p


def _first_code(ccs: Any) -> str | None:
    """The code of the first coding of the first CodeableConcept that has one."""
    for cc in _as_list(ccs):
        if not isinstance(cc, dict):
            continue
        for c in _as_list(cc.get("coding")):
            if isinstance(c, dict) and c.get("code"):
                return str(c["code"])
    return None


def _all_codes(ccs: Any) -> list[str]:
    """Every distinct code of every coding of every CodeableConcept, in document order."""
    out: dict[str, None] = {}
    for cc in _as_list(ccs):
        if isinstance(cc, dict):
            for c in _as_list(cc.get("coding")):
                if isinstance(c, dict) and c.get("code"):
                    out[str(c["code"])] = None
    return list(out)


def _component(c: dict[str, Any]) -> dict[str, Any]:
    coding = (_as_list((c.get("code") or {}).get("coding")) or [{}])[0]
    vq = c.get("valueQuantity") or {}
    return {
        "code": coding.get("code"),
        "display": coding.get("display"),
        "value": vq.get("value"),
        "unit": vq.get("unit"),
    }


def _without_system(ccs: Any, system: str) -> list[Any]:
    """CodeableConcepts minus every coding in ``system``; a concept left with no coding is dropped."""
    out: list[Any] = []
    for cc in _as_list(ccs):
        if not isinstance(cc, dict) or not isinstance(cc.get("coding"), list):
            out.append(cc)
            continue
        kept = [c for c in cc["coding"] if not (isinstance(c, dict) and c.get("system") == system)]
        if kept:
            out.append({**cc, "coding": kept})
        elif len(kept) == len(cc["coding"]):  # it had no codings to begin with (text only)
            out.append(cc)
    return out


def _code_value(res: dict[str, Any]) -> Any:
    """The CodeableConcept(s) that say what a resource is (its CODE_ELEMENT), minus classifier codings."""
    element = CODE_ELEMENT.get(res["resourceType"])
    value = res.get(element) if element else None
    if res["resourceType"] == "CarePlan":
        value = _without_system(value, US_CORE_CAREPLAN_CATEGORY)
    return value


def _display(res: dict[str, Any]) -> str | None:
    """Text of the first code CodeableConcept that has any, else its first coding display."""
    for cc in _as_list(_code_value(res)):
        if not isinstance(cc, dict):
            continue
        if cc.get("text"):
            return cc["text"]
        for c in _as_list(cc.get("coding")):
            if isinstance(c, dict) and c.get("display"):
                return c["display"]
    return None


# Point-in-time elements, most specific first. Fallbacks (record dates) are reported in start_source.
_START_KEYS = (
    "effectiveDateTime",
    "performedDateTime",
    "onsetDateTime",
    "occurrenceDateTime",
    "authoredOn",
    "started",
    "effectiveInstant",
    "whenHandedOver",
    "issued",
)
_FALLBACK_KEYS = ("recordedDate", "date", "created", "dateAsserted", "recorded")


def _times(res: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """(start, end, start_source) using the element FHIR R4 defines for the resource type.

    ``start_source`` is set when the start is a record date rather than a clinical time. A Period
    with only an ``end`` gives the end; the start then comes from the next element that has one.
    """
    start = end = source = None
    for period_key in ("period", "effectivePeriod", "performedPeriod", "onsetPeriod"):
        per = res.get(period_key)
        if isinstance(per, dict) and (per.get("start") or per.get("end")):
            start, end = per.get("start"), per.get("end")
            break
    if not start:
        for key in _START_KEYS:
            if res.get(key):
                start = res[key]
                break
        else:
            for key in _FALLBACK_KEYS:
                if res.get(key):
                    start, source = res[key], key
                    break
            else:
                ctx = res.get("context")
                if isinstance(ctx, dict) and isinstance(ctx.get("period"), dict):
                    start = ctx["period"].get("start")
                    end = end or ctx["period"].get("end")
    if res.get("resourceType") == "Condition":
        ab_period = res.get("abatementPeriod") or {}
        end = res.get("abatementDateTime") or ab_period.get("end") or ab_period.get("start") or end
    return start, end, source


def _snake(name: str) -> str:
    return "".join("_" + c.lower() if c.isupper() else c for c in name).lstrip("_")


def build_graph(
    bundles: dict[str, Any] | list[dict[str, Any]],
    *,
    exclude: Iterable[str] = DEFAULT_EXCLUDE,
    graph: Graph | None = None,
) -> tuple[Graph, BuildReport]:
    """Build (or extend) a graph from one or more FHIR R4 bundles.

    Pass the patient bundle together with any practitioner/organisation bundles so that
    references between them resolve; unresolved references become stub nodes flagged
    ``unresolved=True`` and are counted in the report. When ``graph`` is given, references to
    resources already in it resolve to the existing nodes, and the rules of a single call hold across
    calls: a copy older than the one an earlier call kept is ignored and counted as a duplicate (S4),
    a newer copy replaces the old node with its contained resources, a newer entered-in-error copy
    removes it, and Medication and entered-in-error resources from an earlier call are folded or
    dropped (S10, S12). That needs ``graph.builder_state``, which only a graph built in this process
    has; a graph read back from JSON is extended from its nodes alone.
    """
    if isinstance(bundles, dict):
        bundles = [bundles]
    g = graph if graph is not None else Graph()
    b = _Builder(g, frozenset(exclude))
    kept = b.index(bundles)
    for res in kept:
        if res["resourceType"] == "Medication":  # folded into CODED_AS of the orders that use it
            b.report.resources_seen["Medication"] += 1
            continue
        b.lift(res)
    b.save_state(kept)
    g.meta.setdefault("build_reports", []).append(b.report.to_dict())
    return g, b.report
