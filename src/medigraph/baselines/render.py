"""A compact text render of one patient's record, read from the **raw FHIR bundles** (not the graph).

The RAG and long-context baselines read this text. It is built from the bundle files with the standard
library only: this module never imports ``medigraph.graph`` or the converter, so the baselines cannot
benefit from anything the graph adds.

One line per resource of care, in time order (UTC; an encounter before the records at its start
instant; undated resources last):

    <YYYY-MM-DD> <short id> <type> <SYSTEM|code> "<display>" [details]

* Short ids are per patient and per type, numbered in time order (``e17`` is the patient's 17th
  encounter, ``c3`` a condition, ``m4`` a medication request, ``o12`` an observation, ``r5`` a
  diagnostic report, ``p9`` a procedure, ``i2`` an immunization, ``cp1`` a care plan, ``pr2`` a
  practitioner, ...).
* The code is the resource's primary coding (the first coding of its code element; a medication's
  code through ``medicationReference``; a care plan's first category coding that is not the US Core
  ``assess-plan`` classifier), with short system names (``SNOMED``, ``LOINC``, ``RXNORM``, ``CVX``, ...).
* Details: ``at e3`` (the encounter), ``for c12`` (a ``reasonReference`` / ``addresses`` target) or
  ``for SNOMED|… "…"`` (a ``reasonCode``), ``in r5`` (an observation that is a result of report r5),
  ``by pr2`` (encounter participants, a prescription's requester, a report's performer),
  ``[laboratory]`` (observation categories), ``= 5.2 mg/dL`` (a value), ``components: LOINC|… = …``
  (component codes and values, without their displays), ``until 2020-01-01``,
  ``reason …`` (an encounter's reason codes), and ``[not done]`` / ``[entered-in-error]`` markers.
* Notes injected by medigraph (``meta.tag`` ``injected-note-fact``, M5) appear as a header line plus
  their text, as one paragraph. Synthea's template notes (``DocumentReference`` and the note-type
  ``DiagnosticReport`` twins, whose text was stripped) are left out, as are providers, locations,
  billing and ``Medication`` resources (their codes appear on the prescriptions).

What the render does not show (known limits; the committed baseline runs were made with it as it is,
so changing its output would change their prompts and cache keys):

* Dates only, no time of day. Lines are ordered by the full UTC instant, so same-day order is kept,
  but a tie at one instant is not visible: a record at exactly another's instant prints after it (an
  encounter first, then by resource type) and reads as later. In suite v1 this matters for one
  question, v1-022 (T09): 30 numeric lab Observations share the first Humulin prescription's exact
  instant, which gold's strict before/after rule leaves out; a perfect reader of the render would
  score about 0.75 F1 on it. No other v1 or v2 question depends on such a tie.
* ``Encounter.reasonReference``, a MedicationRequest's ``recorder`` and ``performer``, a practitioner
  reference that does not start with ``Practitioner``, ``#contained`` Medications, S4 duplicate
  handling, ``Condition.abatementPeriod.end`` and any ``verificationStatus`` coding after the first.
  The committed cohort (``data/cohort`` plus ``data/cohort/notes``) has none of these:
  0 Encounter ``reasonReference`` (734 with ``reasonCode``), all 1,470 encounter participants and all
  969 prescription requesters are ``Practitioner`` references, 0 ``recorder`` / ``performer``, 0
  contained resources (all 129 ``medicationReference`` values are bundle entries), 0 duplicate
  type/id pairs, 0 ``abatementPeriod``, 0 multi-coding ``verificationStatus``, 0 entered-in-error
  resources. ``tests/test_render_cohort_coverage.py`` keeps those counts at 0.

All data this repo renders is synthetic (Synthea).
"""

from __future__ import annotations

import base64
import gzip
import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SHORT_SYSTEMS: dict[str, str] = {  # this module's own copy (the converter is not imported)
    "http://snomed.info/sct": "SNOMED",
    "http://loinc.org": "LOINC",
    "http://www.nlm.nih.gov/research/umls/rxnorm": "RXNORM",
    "http://hl7.org/fhir/sid/cvx": "CVX",
    "http://hl7.org/fhir/sid/icd-10-cm": "ICD10CM",
    "http://hl7.org/fhir/sid/icd-10": "ICD10",
    "http://www.ada.org/cdt": "CDT",
    "http://www.ama-assn.org/go/cpt": "CPT",
    "http://unitsofmeasure.org": "UCUM",
    "http://dicom.nema.org/resources/ontology/DCM": "DCM",
}
PREFIX: dict[str, str] = {
    "Encounter": "e",
    "Condition": "c",
    "Observation": "o",
    "MedicationRequest": "m",
    "MedicationAdministration": "ma",
    "Procedure": "p",
    "Immunization": "i",
    "DiagnosticReport": "r",
    "CarePlan": "cp",
    "CareTeam": "ct",
    "AllergyIntolerance": "a",
    "Device": "d",
    "ImagingStudy": "im",
    "SupplyDelivery": "s",
    "DocumentReference": "n",
}
NOT_RECORD = frozenset(
    {"Patient", "Medication", "Organization", "Practitioner", "PractitionerRole", "Location", "Claim",
     "ExplanationOfBenefit", "Provenance", "Bundle"}
)  # fmt: skip
CODE_ELEMENT: dict[str, str] = {
    "Encounter": "type",
    "Immunization": "vaccineCode",
    "MedicationRequest": "medicationCodeableConcept",
    "MedicationAdministration": "medicationCodeableConcept",
    "CarePlan": "category",
    "Device": "type",
    "ImagingStudy": "procedureCode",
    "DocumentReference": "type",
}
CAREPLAN_CLASSIFIER = "http://hl7.org/fhir/us/core/CodeSystem/careplan-category"
INJECTED_TAG = ("https://github.com/supermax01/medigraph/synthetic", "injected-note-fact")
NOT_DONE = frozenset({"not-done", "not-taken", "declined"})
_PERIODS = ("period", "effectivePeriod", "performedPeriod", "onsetPeriod", "occurrencePeriod")
_STARTS = (
    "effectiveDateTime", "performedDateTime", "onsetDateTime", "occurrenceDateTime", "authoredOn", "started",
    "effectiveInstant", "whenHandedOver", "issued", "recordedDate", "date", "created",
)  # fmt: skip
UNDATED = "????-??-??"


# ---- reading bundle files ------------------------------------------------------------------------
def read_bundle_file(path: Path) -> Any:
    raw = path.read_bytes()
    if path.name.endswith(".gz"):
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def read_bundles(inputs: Sequence[str | Path]) -> list[dict[str, Any]]:
    """FHIR Bundles from files and folders (a folder: its ``*.json`` / ``*.json.gz``, not recursive,
    sorted by name; files there that are not Bundles, such as a manifest, are skipped)."""
    out: list[dict[str, Any]] = []
    for p in inputs:
        path = Path(p)
        files = (
            sorted(f for f in path.iterdir() if f.is_file() and f.name.endswith((".json", ".json.gz")))
            if path.is_dir()
            else [path]
        )
        for f in files:
            data = read_bundle_file(f)
            if isinstance(data, dict) and data.get("resourceType") == "Bundle":
                out.append(data)
    return out


def _resources(bundle: Mapping[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    for e in bundle.get("entry") or []:
        r = e.get("resource") if isinstance(e, dict) else None
        if isinstance(r, dict) and r.get("resourceType"):
            yield str(e.get("fullUrl") or ""), r


# ---- small FHIR helpers --------------------------------------------------------------------------
def _list(x: Any) -> list[Any]:
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def _instant(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    v = value.strip()
    try:
        if len(v) == 4:
            return datetime(int(v), 1, 1, tzinfo=UTC)
        if len(v) == 7:
            return datetime(int(v[:4]), int(v[5:7]), 1, tzinfo=UTC)
        if len(v) == 10:
            return datetime(int(v[:4]), int(v[5:7]), int(v[8:10]), tzinfo=UTC)
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).astimezone(UTC)


def start_of(res: Mapping[str, Any]) -> datetime | None:
    for key in _PERIODS:
        per = res.get(key)
        if isinstance(per, dict) and per.get("start"):
            return _instant(per["start"])
    for key in _STARTS:
        if res.get(key):
            return _instant(res[key])
    ctx = res.get("context")
    if isinstance(ctx, dict) and isinstance(ctx.get("period"), dict):
        return _instant(ctx["period"].get("start"))
    return None


def _day(t: datetime | None) -> str:
    return t.strftime("%Y-%m-%d") if t else UNDATED


def short_code(system: str, code: str) -> str:
    return f"{SHORT_SYSTEMS.get(system, system)}|{code}"


def _codings(value: Any, *, skip_system: str | None = None) -> list[dict[str, Any]]:
    out = []
    for cc in _list(value):
        if not isinstance(cc, dict):
            continue
        for c in _list(cc.get("coding")):
            if isinstance(c, dict) and c.get("system") and c.get("code") and c.get("system") != skip_system:
                out.append({**c, "_text": cc.get("text")})
    return out


def _coded(value: Any, *, skip_system: str | None = None) -> str | None:
    """``SYSTEM|code "display"`` of the first coding, or None."""
    cs = _codings(value, skip_system=skip_system)
    if not cs:
        return None
    c = cs[0]
    display = c.get("display") or c.get("_text") or ""
    return f'{short_code(c["system"], str(c["code"]))} "{display}"'


def _value(res: Mapping[str, Any]) -> str:
    vq = res.get("valueQuantity")
    if isinstance(vq, dict) and vq.get("value") is not None:
        return f"= {vq['value']} {vq.get('unit') or vq.get('code') or ''}".rstrip()
    if isinstance(res.get("valueCodeableConcept"), dict):
        return (
            f"= {_coded(res['valueCodeableConcept']) or json.dumps(res['valueCodeableConcept'].get('text'))}"
        )
    for key in ("valueString", "valueBoolean", "valueInteger", "valueDateTime"):
        if key in res:
            return f"= {json.dumps(res[key])}"
    return ""


# ---- the record ----------------------------------------------------------------------------------
@dataclass
class Entry:
    start: datetime | None
    lines: list[str]  # one line, or a note header plus its text lines
    note: bool = False


@dataclass
class Record:
    patient: str  # "Patient/<id>"
    header: str
    entries: list[Entry] = field(default_factory=list)

    def lines(self) -> list[str]:
        return [self.header, *(line for e in self.entries for line in e.lines)]

    def text(self) -> str:
        return "\n".join(self.lines()) + "\n"


class _Index:
    """References inside one patient's bundles: fullUrl and ``Type/id`` to resource."""

    def __init__(self, resources: Iterable[tuple[str, dict[str, Any]]]) -> None:
        self.by_ref: dict[str, dict[str, Any]] = {}
        for full_url, r in resources:
            if full_url:
                self.by_ref[full_url] = r
            if r.get("id"):
                self.by_ref[f"{r['resourceType']}/{r['id']}"] = r

    def get(self, ref: Any) -> dict[str, Any] | None:
        if isinstance(ref, dict):
            ref = ref.get("reference")
        return self.by_ref.get(ref) if isinstance(ref, str) else None


def _is_template_note(res: Mapping[str, Any]) -> bool:
    """Synthea's note twins: DocumentReferences without the medigraph tag, and note-type reports."""
    if res["resourceType"] == "DocumentReference":
        return not _is_injected(res)
    if res["resourceType"] == "DiagnosticReport":
        profiles = (res.get("meta") or {}).get("profile") or []
        return any(str(p).endswith("diagnosticreport-note") for p in profiles)
    return False


def _is_injected(res: Mapping[str, Any]) -> bool:
    return any(
        isinstance(t, dict) and (t.get("system"), t.get("code")) == INJECTED_TAG
        for t in (res.get("meta") or {}).get("tag") or []
    )


def _note_text(res: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    for c in res.get("content") or []:
        att = (c or {}).get("attachment") or {}
        if att.get("data"):
            out += base64.b64decode(att["data"]).decode("utf-8", "replace").strip().splitlines()
    return [line.rstrip() for line in out if line.strip()]


def render_patient(patient: Mapping[str, Any], resources: Sequence[tuple[str, dict[str, Any]]]) -> Record:
    """The record of one patient from the resources of their bundle(s)."""
    pid = f"Patient/{patient['id']}"
    header = (
        f"Patient {pid}: {patient.get('gender') or 'unknown gender'}, born {patient.get('birthDate') or '?'}"
    )
    idx = _Index(resources)
    meds = {k: v for k, v in idx.by_ref.items() if v.get("resourceType") == "Medication"}
    care = [
        r
        for _, r in resources
        if r["resourceType"] not in NOT_RECORD and not _is_template_note(r) and r is not patient
    ]
    keyed = [(start_of(r), r) for r in care]

    def order(x: tuple[datetime | None, dict[str, Any]]) -> tuple:
        t, r = x
        return (t is None, t or datetime.min.replace(tzinfo=UTC), r["resourceType"] != "Encounter",
                r["resourceType"], str(r.get("id") or ""))  # fmt: skip

    keyed.sort(key=order)
    sid: dict[int, str] = {}
    counts: dict[str, int] = {}
    for _, r in keyed:
        prefix = PREFIX.get(r["resourceType"], "x")
        counts[prefix] = counts.get(prefix, 0) + 1
        sid[id(r)] = f"{prefix}{counts[prefix]}"
    practitioners: dict[str, str] = {}

    def ref_id(ref: Any) -> str | None:
        target = idx.get(ref)
        return sid.get(id(target)) if target is not None else None

    def by(ref: Any) -> str | None:
        r = ref.get("reference") if isinstance(ref, dict) else None
        if not isinstance(r, str) or not r.startswith("Practitioner"):
            return None
        if r not in practitioners:
            practitioners[r] = f"pr{len(practitioners) + 1}"
        return practitioners[r]

    def reasons(res: Mapping[str, Any], *keys: str) -> list[str]:
        out = []
        for key in keys:
            for ref in _list(res.get(key)):
                t = ref_id(ref)
                if t:
                    out.append(f"for {t}")
        for cc in _list(res.get("reasonCode")):
            c = _coded(cc)
            if c:
                out.append(f"for {c}")
        return out

    entries: list[Entry] = []
    for start, r in keyed:
        rtype = r["resourceType"]
        details: list[str] = []
        if rtype in ("MedicationRequest", "MedicationAdministration"):
            code = _coded(r.get("medicationCodeableConcept"))
            if code is None:
                med = idx.get(r.get("medicationReference")) or meds.get(
                    str((r.get("medicationReference") or {}).get("reference"))
                )
                code = _coded((med or {}).get("code"))
        elif rtype == "CarePlan":
            code = _coded(r.get("category"), skip_system=CAREPLAN_CLASSIFIER)
        elif rtype == "SupplyDelivery":
            code = _coded((r.get("suppliedItem") or {}).get("itemCodeableConcept"))
        else:
            code = _coded(r.get(CODE_ELEMENT.get(rtype, "code")))
        if rtype == "Observation":
            cats = sorted({c["code"] for c in _codings(r.get("category"))})
            if cats:
                details.append(f"[{', '.join(cats)}]")
            if v := _value(r):
                details.append(v)
            comps = []
            for comp in r.get("component") or []:
                cs = _codings(comp.get("code"))
                if cs:  # component codes without their (long) displays, to keep lines short
                    comps.append(f"{short_code(cs[0]['system'], str(cs[0]['code']))} {_value(comp)}".rstrip())
            if comps:
                details.append("components: " + "; ".join(comps))
        enc = r.get("encounter") or (r.get("context") if isinstance(r.get("context"), dict) else None)
        if rtype == "DocumentReference":
            enc = ((r.get("context") or {}).get("encounter") or [None])[0]
        if (e := ref_id(enc)) is not None:
            details.append(f"at {e}")
        if rtype == "Observation":
            pass  # "in rN" is added below from the reports' result lists
        if rtype == "Encounter":
            cls = (r.get("class") or {}).get("code")
            if cls:
                details.append(f"class {cls}")
            rs = [c for cc in _list(r.get("reasonCode")) if (c := _coded(cc))]
            if rs:
                details.append("reason " + "; ".join(rs))
            docs = [d for p in r.get("participant") or [] if (d := by(p.get("individual")))]
            if docs:
                details.append("by " + ", ".join(dict.fromkeys(docs)))
        elif rtype in ("MedicationRequest", "MedicationAdministration", "Procedure", "CareTeam"):
            details += reasons(r, "reasonReference")
        elif rtype == "CarePlan":
            details += reasons(r, "addresses")
        if rtype == "MedicationRequest" and (d := by(r.get("requester"))):
            details.append(f"by {d}")
        if rtype == "DiagnosticReport":
            docs = [d for p in r.get("performer") or [] if (d := by(p))]
            if docs:
                details.append("by " + ", ".join(dict.fromkeys(docs)))
        if rtype == "ImagingStudy":
            for s in (r.get("series") or [])[:1]:
                if m := s.get("modality"):
                    details.append(f"modality {short_code(m.get('system', ''), m.get('code', ''))}")
                if b := _coded(s.get("bodySite")):
                    details.append(f"body site {b}")
        end = None
        if rtype == "Condition":
            end = _instant(r.get("abatementDateTime")) or _instant(
                (r.get("abatementPeriod") or {}).get("start")
            )
        elif isinstance(r.get("period"), dict) and rtype in ("CarePlan", "CareTeam"):
            end = _instant(r["period"].get("end"))
        if end is not None:
            details.append(f"until {_day(end)}")
        status = str(r.get("status") or "")
        ver = ((r.get("verificationStatus") or {}).get("coding") or [{}])[0].get("code")
        if status == "entered-in-error" or ver == "entered-in-error":
            details.append("[entered-in-error]")
        elif r.get("doNotPerform") is True or status in NOT_DONE:
            details.append("[not done]")
        head = f"{_day(start)} {sid[id(r)]} {rtype}" + (f" {code}" if code else "")
        if rtype == "DocumentReference":
            entries.append(
                Entry(start, [" ".join([head, *details, "[injected-note-fact]"]), *_note_text(r)], True)
            )
        else:
            entries.append(Entry(start, [" ".join([head, *details])]))
    # observations name the report they are a result of ("in r5")
    in_report: dict[str, list[str]] = {}
    for _, r in keyed:
        if r["resourceType"] == "DiagnosticReport":
            for ref in r.get("result") or []:
                t = idx.get(ref)
                if t is not None and id(t) in sid:
                    in_report.setdefault(sid[id(t)], []).append(sid[id(r)])
    for e in entries:
        parts = e.lines[0].split(" ", 2)
        if len(parts) > 2 and parts[1] in in_report:
            e.lines[0] += " in " + ", ".join(in_report[parts[1]])
    return Record(pid, header, entries)


def patient_resources(bundles: Iterable[Mapping[str, Any]]) -> dict[str, tuple[dict[str, Any], list]]:
    """Per patient id: the Patient resource and every resource of the bundles that belong to them.

    A bundle with exactly one Patient belongs to that patient; a bundle without one (an injected-notes
    bundle) belongs to the patient its resources' ``subject`` names. Provider bundles name no patient.
    """
    out: dict[str, tuple[dict[str, Any], list]] = {}
    pending: list[list[tuple[str, dict[str, Any]]]] = []
    for b in bundles:
        res = list(_resources(b))
        pats = [r for _, r in res if r["resourceType"] == "Patient"]
        if len(pats) == 1:
            pid = f"Patient/{pats[0]['id']}"
            prev = out.get(pid)
            out[pid] = (pats[0], (prev[1] if prev else []) + res)
        else:
            pending.append(res)
    for res in pending:
        for full_url, r in res:
            subj = (r.get("subject") or {}).get("reference") if isinstance(r.get("subject"), dict) else None
            if not isinstance(subj, str):
                continue
            pid = subj if subj.startswith("Patient/") else f"Patient/{subj.removeprefix('urn:uuid:')}"
            if pid in out:
                out[pid][1].append((full_url, r))
    return out


def render_cohort(inputs: Sequence[str | Path]) -> dict[str, Record]:
    """Every patient's record from bundle files or folders (as ``medigraph build`` reads them)."""
    return {
        pid: render_patient(patient, res)
        for pid, (patient, res) in sorted(patient_resources(read_bundles(inputs)).items())
    }
