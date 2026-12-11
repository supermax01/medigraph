"""Structured gold facts from raw FHIR (docs/eval-spec.md S8-S16).

``gold_facts(bundles)`` reads the bundles only, never the graph, and returns every fact the spec
defines with the element it came from. Rule numbers in comments point at the spec.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from .raw import GoldShapeError, Item, RawIndex, as_list, parse_time, reference_paths, utc_text

FACT_TYPES = (
    "EVENT",
    "PATIENT_LINK",
    "DURING",
    "CODED_AS",
    "REASON",
    "RESULT_OF",
    "MEMBER_OF",
    "PERFORMED_BY",
    "DIAGNOSIS",
    "START_TIME",
)

# S8
IN_SCOPE = frozenset(
    {
        "Patient",
        "Encounter",
        "Condition",
        "Observation",
        "MedicationRequest",
        "MedicationAdministration",
        "Procedure",
        "Immunization",
        "AllergyIntolerance",
        "DiagnosticReport",
        "DocumentReference",
        "CarePlan",
        "Practitioner",
        "Organization",
    }
)
FOLDED = frozenset({"Medication"})  # S12: read through medicationReference only
# S9
OUT_OF_SCOPE_TYPES = frozenset(
    {
        "CareTeam",
        "Goal",
        "ImagingStudy",
        "Device",
        "SupplyDelivery",
        "Location",
        "PractitionerRole",
        "Claim",
        "ExplanationOfBenefit",
        "Provenance",
    }
)
OUT_OF_SCOPE_ELEMENTS = frozenset(
    {
        "Encounter.location.location",
        "Procedure.location",
        "Immunization.location",
        "DocumentReference.custodian",
        "CarePlan.careTeam",
    }
)
OUT_OF_SCOPE_PREFIXES = ("CarePlan.activity.",)

NOT_DONE = frozenset({"not-done", "not-taken", "declined"})  # S11
ERROR = "entered-in-error"  # S10


def entered_in_error(res: dict[str, Any]) -> bool:
    """S10: ``status`` entered-in-error, or a ``verificationStatus`` coding entered-in-error (Condition,
    AllergyIntolerance: their only way to say it)."""
    if res.get("status") == ERROR:
        return True
    vs = res.get("verificationStatus")
    return isinstance(vs, dict) and any(
        isinstance(c, dict) and c.get("code") == ERROR for c in as_list(vs.get("coding"))
    )


US_CORE_CAREPLAN = "http://hl7.org/fhir/us/core/CodeSystem/careplan-category"  # S14
LABELS = {"DocumentReference": "Note"}

# S13: the patient element per type (absent: no patient link)
PATIENT_ELEMENT = {
    "Encounter": "subject",
    "Condition": "subject",
    "Observation": "subject",
    "MedicationRequest": "subject",
    "MedicationAdministration": "subject",
    "Procedure": "subject",
    "DiagnosticReport": "subject",
    "DocumentReference": "subject",
    "CarePlan": "subject",
    "AllergyIntolerance": "patient",
    "Immunization": "patient",
}
# DURING elements (single Reference unless marked many)
ENCOUNTER_ELEMENT = {
    "Condition": ("encounter", False),
    "Observation": ("encounter", False),
    "MedicationRequest": ("encounter", False),
    "Procedure": ("encounter", False),
    "DiagnosticReport": ("encounter", False),
    "Immunization": ("encounter", False),
    "AllergyIntolerance": ("encounter", False),
    "CarePlan": ("encounter", False),
    "MedicationAdministration": ("context", False),
    "DocumentReference": ("context.encounter", True),
}
# S14: code element per type (MedicationRequest/Administration: S12)
CODE_ELEMENT = {
    "Condition": "code",
    "Observation": "code",
    "Procedure": "code",
    "AllergyIntolerance": "code",
    "DiagnosticReport": "code",
    "Immunization": "vaccineCode",
    "Encounter": "type",
    "DocumentReference": "type",
    "CarePlan": "category",
}
MEDICATION_TYPES = frozenset({"MedicationRequest", "MedicationAdministration"})
REASON_TYPES = frozenset(
    {"Encounter", "Procedure", "MedicationRequest", "MedicationAdministration", "Immunization"}
)
# S15: (element path, holds a list). ``performer.actor`` paths are backbones whose ``actor`` is read.
PERFORMER_ELEMENTS: dict[str, tuple[tuple[str, bool], ...]] = {
    "Encounter": (("participant.individual", True), ("serviceProvider", False)),
    "DiagnosticReport": (("performer", True),),
    "Observation": (("performer", True),),
    "Procedure": (("performer.actor", True),),
    "Immunization": (("performer.actor", True),),
    "MedicationAdministration": (("performer.actor", True),),
    "MedicationRequest": (("requester", False), ("recorder", False), ("performer", False)),
    "Condition": (("recorder", False), ("asserter", False)),
    "AllergyIntolerance": (("recorder", False), ("asserter", False)),
    "DocumentReference": (("author", True),),
    "CarePlan": (("author", False),),
    "Patient": (("managingOrganization", False),),
}
PROVIDER_TYPES = frozenset({"Practitioner", "Organization"})
# S16
START_ELEMENTS: dict[str, tuple[str, ...]] = {
    "Encounter": ("period.start",),
    "Condition": ("onsetDateTime", "onsetPeriod.start", "recordedDate"),
    "AllergyIntolerance": ("onsetDateTime", "onsetPeriod.start", "recordedDate"),
    "Observation": ("effectiveDateTime", "effectivePeriod.start", "effectiveInstant", "issued"),
    "DiagnosticReport": ("effectiveDateTime", "effectivePeriod.start", "issued"),
    "Procedure": ("performedDateTime", "performedPeriod.start"),
    "Immunization": ("occurrenceDateTime", "recorded"),
    "MedicationRequest": ("authoredOn",),
    "MedicationAdministration": ("effectiveDateTime", "effectivePeriod.start"),
    "DocumentReference": ("date", "context.period.start"),
    "CarePlan": ("period.start", "created"),
}


def _read_paths(rtype: str) -> frozenset[str]:
    """Every reference element gold reads for a resource type (anything else must be on S9's list)."""
    paths: set[str] = set()
    if rtype in PATIENT_ELEMENT:
        paths.add(PATIENT_ELEMENT[rtype])
    if rtype in ENCOUNTER_ELEMENT:
        paths.add(ENCOUNTER_ELEMENT[rtype][0])
    if rtype in MEDICATION_TYPES:
        paths.add("medicationReference")
    if rtype in REASON_TYPES:
        paths.add("reasonReference")
    if rtype == "CarePlan":
        paths.add("addresses")
    if rtype == "DiagnosticReport":
        paths.add("result")
    if rtype == "Observation":
        paths.add("hasMember")
    if rtype == "Encounter":
        paths.add("diagnosis.condition")
    paths.update(p for p, _ in PERFORMER_ELEMENTS.get(rtype, ()))
    return frozenset(f"{rtype}.{p}" for p in paths)


@dataclass(frozen=True, order=True)
class Fact:
    """One gold fact. ``qual`` is ``negated`` on a negated patient link, ``ref``/``code`` on REASON."""

    type: str
    src: str
    dst: str
    qual: str = ""

    def to_list(self) -> list[str]:
        return [self.type, self.src, self.dst, self.qual]


@dataclass
class GoldFacts:
    facts: dict[Fact, str] = field(default_factory=dict)  # fact -> evidence "Type/id.element"
    codes: dict[str, list[str]] = field(default_factory=dict)  # event id -> codes, primary first
    labels: dict[str, str] = field(default_factory=dict)  # event id -> node label
    counts: dict[str, Counter[str]] = field(default_factory=dict)

    def count(self, group: str, key: str, n: int = 1) -> None:
        self.counts.setdefault(group, Counter())[key] += n

    def add(self, fact: Fact, evidence: str) -> None:
        self.facts.setdefault(fact, evidence)

    def by_type(self) -> dict[str, int]:
        c = Counter(f.type for f in self.facts)
        return {t: c.get(t, 0) for t in FACT_TYPES}

    def summary(self) -> dict[str, Any]:
        return {
            "facts": len(self.facts),
            "facts_by_type": self.by_type(),
            "events_with_codes": sum(1 for v in self.codes.values() if v),
            "counts": {g: dict(sorted(c.items())) for g, c in sorted(self.counts.items())},
        }


def _get(res: dict[str, Any], path: str) -> list[Any]:
    """Values at a dotted path, flattening lists on the way."""
    values: list[Any] = [res]
    for key in path.split("."):
        nxt: list[Any] = []
        for v in values:
            if isinstance(v, dict) and key in v:
                nxt.extend(as_list(v[key]))
        values = nxt
    return values


def _codings(value: Any, where: str) -> list[str]:
    """``system|code`` of every coding in a CodeableConcept or list of them (S7, S14)."""
    out: list[str] = []
    for cc in as_list(value):
        if not isinstance(cc, dict) or ("system" in cc and "code" in cc and "coding" not in cc):
            raise GoldShapeError(f"{where}: not a CodeableConcept: {cc!r}")
        coding = cc.get("coding", [])
        if not isinstance(coding, list):
            raise GoldShapeError(f"{where}: coding is not a list")
        for c in coding:
            if not isinstance(c, dict) or not isinstance(c.get("system"), str) or not c.get("code"):
                raise GoldShapeError(f"{where}: coding without system and code: {c!r}")
            out.append(f"{c['system']}|{c['code']}")
    return out


class _Gold:
    def __init__(self, index: RawIndex) -> None:
        self.ix = index
        self.out = GoldFacts()

    # ---- references ------------------------------------------------------------------------------
    def target(self, ref_obj: Any, where: str, element: str) -> Item | None:
        """The in-scope, not-entered-in-error item a Reference reaches; None (counted) otherwise (S6)."""
        node_id = self.ix.resolve(ref_obj, where)
        if node_id is None:
            self.out.count("unresolved_by_element", element)
            return None
        item = self.ix.get(node_id)
        assert item is not None
        if item.rtype not in IN_SCOPE and item.rtype not in FOLDED:
            self.out.count("references_to_out_of_scope", item.rtype)
            return None
        if entered_in_error(item.res):
            self.out.count("references_to_entered_in_error", item.rtype)
            return None
        return item

    def targets(self, item: Item, path: str, *, many: bool) -> list[tuple[Item, str]]:
        """(target item, evidence) for every resolvable Reference at ``path`` of ``item``."""
        if not many and "." not in path and isinstance(item.res.get(path), list):
            raise GoldShapeError(f"{item.node_id}.{path}: expected one Reference, got a list")
        where, element = f"{item.node_id}.{path}", f"{item.rtype}.{path}"
        out = []
        for ref in _get(item.res, path):
            t = self.target(ref, where, element)
            if (
                t is not None and t.rtype in FOLDED
            ):  # S12: a Medication is reached by medicationReference only
                raise GoldShapeError(f"{where}: reaches a {t.rtype}")
            if t is not None:
                out.append((t, where))
        return out

    # ---- per resource ----------------------------------------------------------------------------
    def check_reference_elements(self, item: Item) -> None:
        """Every Reference must sit in an element gold reads or one on the allow-list (S7, S9)."""
        read = _read_paths(item.rtype)
        for path, _ in reference_paths(item.res):
            if path in read:
                continue
            if path in OUT_OF_SCOPE_ELEMENTS or path.startswith(OUT_OF_SCOPE_PREFIXES):
                self.out.count("out_of_scope_elements", path)
                continue
            raise GoldShapeError(f"{item.node_id}: reference element {path} is neither read nor allow-listed")

    def lift(self, item: Item) -> None:
        rtype, res, nid = item.rtype, item.res, item.node_id
        if rtype in OUT_OF_SCOPE_TYPES:
            self.out.count("out_of_scope_types", rtype)
            return
        if rtype in FOLDED:
            self.out.count("folded", rtype)
            return
        if rtype not in IN_SCOPE:
            raise GoldShapeError(f"{nid}: resource type {rtype} is neither in scope nor allow-listed")
        if entered_in_error(res):  # S10
            self.out.count("entered_in_error", rtype)
            return
        self.check_reference_elements(item)
        for c in as_list(res.get("contained")):
            ctype = c.get("resourceType") if isinstance(c, dict) else None
            if ctype != "Medication":
                self.out.count("out_of_scope_contained", str(ctype))

        label = LABELS.get(rtype, rtype)
        self.out.labels[nid] = label
        self.out.add(Fact("EVENT", nid, label), nid)
        negated = res.get("doNotPerform") is True or res.get("status") in NOT_DONE  # S11
        if negated:
            self.out.count("negated", rtype)

        # S13
        if rtype in PATIENT_ELEMENT:
            for t, where in self.targets(item, PATIENT_ELEMENT[rtype], many=False):
                if t.rtype != "Patient":
                    raise GoldShapeError(f"{where}: patient link to a {t.rtype}")
                self.out.add(Fact("PATIENT_LINK", t.node_id, nid, "negated" if negated else ""), where)

        # DURING
        if rtype in ENCOUNTER_ELEMENT:
            path, many = ENCOUNTER_ELEMENT[rtype]
            for t, where in self.targets(item, path, many=many):
                if t.rtype != "Encounter":
                    raise GoldShapeError(f"{where}: encounter link to a {t.rtype}")
                self.out.add(Fact("DURING", nid, t.node_id), where)

        # CODED_AS (S12, S14)
        codes = self.codes(item)
        if codes is not None:
            self.out.codes[nid] = codes
            element = "medicationReference" if "medicationReference" in res else "medicationCodeableConcept"
            evidence = f"{nid}.{CODE_ELEMENT.get(rtype, element)}"
            for code in codes:
                self.out.add(Fact("CODED_AS", nid, code), evidence)

        # REASON
        if rtype in REASON_TYPES or rtype == "CarePlan":
            for path in ("reasonReference", "addresses"):
                for t, where in self.targets(item, path, many=True):
                    self.out.add(Fact("REASON", nid, t.node_id, "ref"), where)
        if rtype in REASON_TYPES:
            for code in _codings(res.get("reasonCode"), f"{nid}.reasonCode"):
                self.out.add(Fact("REASON", nid, code, "code"), f"{nid}.reasonCode")

        # RESULT_OF, MEMBER_OF, DIAGNOSIS
        if rtype == "DiagnosticReport":
            for t, where in self.targets(item, "result", many=True):
                if t.rtype != "Observation":
                    raise GoldShapeError(f"{where}: result is a {t.rtype}")
                self.out.add(Fact("RESULT_OF", t.node_id, nid), where)
        if rtype == "Observation":
            for t, where in self.targets(item, "hasMember", many=True):
                if t.rtype != "Observation":
                    raise GoldShapeError(f"{where}: hasMember is a {t.rtype}")
                self.out.add(Fact("MEMBER_OF", t.node_id, nid), where)
        if rtype == "Encounter":
            for t, where in self.targets(item, "diagnosis.condition", many=True):
                if t.rtype != "Condition":
                    self.out.count("diagnosis_not_condition", t.rtype)
                    continue
                self.out.add(Fact("DIAGNOSIS", nid, t.node_id), where)

        # S15
        for path, many in PERFORMER_ELEMENTS.get(rtype, ()):
            if path.endswith(".actor"):
                for p in _get(res, path.removesuffix(".actor")):
                    if not isinstance(p, dict) or "actor" not in p:
                        raise GoldShapeError(f"{nid}.{path}: performer without actor")
            for t, where in self.targets(item, path, many=many):
                if t.rtype not in PROVIDER_TYPES:
                    self.out.count("performer_not_provider", t.rtype)
                    continue
                self.out.add(Fact("PERFORMED_BY", nid, t.node_id), where)

        # S16
        if rtype in START_ELEMENTS:
            for path in START_ELEMENTS[rtype]:
                values = _get(res, path)
                if values:
                    if len(values) != 1:
                        raise GoldShapeError(f"{nid}.{path}: more than one time")
                    when = parse_time(values[0], f"{nid}.{path}")
                    self.out.add(Fact("START_TIME", nid, utc_text(when)), f"{nid}.{path}")
                    break
            else:
                self.out.count("undated", rtype)

    def codes(self, item: Item) -> list[str] | None:
        """Ordered distinct codes of the code element, or None when the type has none (S12, S14)."""
        rtype, res, nid = item.rtype, item.res, item.node_id
        if rtype in MEDICATION_TYPES:
            has_cc, has_ref = "medicationCodeableConcept" in res, "medicationReference" in res
            if has_cc and has_ref:
                raise GoldShapeError(f"{nid}: both medicationCodeableConcept and medicationReference")
            if has_cc:
                found = _codings(res["medicationCodeableConcept"], f"{nid}.medicationCodeableConcept")
            elif has_ref:
                med = self.medication(item)
                if med is None:
                    return []
                found = _codings(med.get("code"), f"{nid}.medicationReference→Medication.code")
            else:
                return []
        elif rtype in CODE_ELEMENT:
            element = CODE_ELEMENT[rtype]
            found = _codings(res.get(element), f"{nid}.{element}")
            if rtype == "CarePlan":
                found = [c for c in found if not c.startswith(US_CORE_CAREPLAN + "|")]
        else:
            return None
        return list(dict.fromkeys(found))

    def medication(self, item: Item) -> dict[str, Any] | None:
        ref_obj = item.res["medicationReference"]
        where = f"{item.node_id}.medicationReference"
        ref = ref_obj.get("reference") if isinstance(ref_obj, dict) else None
        if isinstance(ref, str) and ref.startswith("#"):
            for c in as_list(item.res.get("contained")):
                if isinstance(c, dict) and c.get("id") == ref[1:]:
                    if c.get("resourceType") != "Medication":
                        raise GoldShapeError(f"{where}: contained {c.get('resourceType')}, not Medication")
                    return c
            self.out.count("unresolved_by_element", f"{item.rtype}.medicationReference")
            return None
        t = self.target(ref_obj, where, f"{item.rtype}.medicationReference")
        if t is None:
            return None
        if t.rtype != "Medication":
            raise GoldShapeError(f"{where}: reaches a {t.rtype}, not a Medication")
        return t.res


def gold_facts(bundles: list[dict[str, Any]], *, index: RawIndex | None = None) -> GoldFacts:
    """Every structured gold fact in the bundles (docs/eval-spec.md section 4)."""
    index = index if index is not None else RawIndex(bundles)
    g = _Gold(index)
    for key, n in index.counts.items():
        g.out.count("input", key, n)
    for item in index:
        g.lift(item)
    return g.out
