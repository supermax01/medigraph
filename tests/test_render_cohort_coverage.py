"""The raw-FHIR render's known gaps stay absent from the committed cohort.

``baselines/render.py`` does not render ``Encounter.reasonReference``, a prescription's ``recorder`` or
``performer``, practitioner references that do not start with ``Practitioner``, ``#contained``
Medications, S4 duplicates, ``Condition.abatementPeriod`` or a second ``verificationStatus`` coding.
The committed baseline runs were made with the render as it is, so it is not changed; this guard fails
loudly if a cohort with such fields is ever used, instead of letting the baselines silently see less
than gold and the graph do. Synthetic data only.
"""

from __future__ import annotations

from collections import Counter

from medigraph.baselines.render import _resources, read_bundles
from tests.conftest import ROOT

COHORT = [ROOT / "data" / "cohort", ROOT / "data" / "cohort" / "notes"]


def _practitioner(ref: object) -> bool:
    r = ref.get("reference") if isinstance(ref, dict) else None
    return isinstance(r, str) and r.startswith("Practitioner")


def render_gaps(inputs) -> tuple[Counter, Counter]:
    """Counts of the fields the render leaves out, and of what it does render (for scale)."""
    gaps: Counter = Counter()
    seen: Counter = Counter()
    ids: Counter = Counter()
    for bundle in read_bundles(inputs):
        for _, r in _resources(bundle):
            t = r["resourceType"]
            ids[(t, r.get("id"))] += 1
            gaps["contained"] += bool(r.get("contained"))
            gaps["entered_in_error"] += r.get("status") == "entered-in-error"
            if t == "Encounter":
                gaps["encounter_reasonReference"] += bool(r.get("reasonReference"))
                seen["encounter_reasonCode"] += bool(r.get("reasonCode"))
                for p in r.get("participant") or []:
                    seen["encounter_participants"] += 1
                    gaps["participant_not_practitioner"] += not _practitioner(p.get("individual"))
            elif t == "MedicationRequest":
                gaps["medrequest_recorder_or_performer"] += bool(r.get("recorder") or r.get("performer"))
                if r.get("requester"):
                    seen["medrequest_requester"] += 1
                    gaps["requester_not_practitioner"] += not _practitioner(r["requester"])
                med = (r.get("medicationReference") or {}).get("reference")
                if isinstance(med, str):
                    seen["medicationReference"] += 1
                    gaps["contained_medication_reference"] += med.startswith("#")
            elif t == "Condition":
                gaps["condition_abatementPeriod"] += bool(r.get("abatementPeriod"))
                gaps["verification_status_codings_over_1"] += (
                    len((r.get("verificationStatus") or {}).get("coding") or []) > 1
                )
                ver = ((r.get("verificationStatus") or {}).get("coding") or [{}])[0].get("code")
                gaps["entered_in_error"] += ver == "entered-in-error"
    gaps["duplicate_type_id"] = sum(1 for n in ids.values() if n > 1)
    return gaps, seen


def test_audit_render_gaps_absent_from_the_cohort() -> None:
    """Gemini audit 2.4: "`baselines/render.py` omits time-of-day and several FHIR fields that gold and the
    graph preserve". The field omissions cannot change a committed prompt only while the cohort has none
    of those fields; this pins every count at 0 (and the rendered counterparts at their committed
    sizes, so the guard is not vacuous). The time-of-day limit is disclosed in render.py, docs/runs.md
    and docs/REPORT.md."""
    gaps, seen = render_gaps(COHORT)
    assert all(n == 0 for n in gaps.values()), +gaps
    assert seen == Counter(
        encounter_reasonCode=734,
        encounter_participants=1470,
        medrequest_requester=969,
        medicationReference=129,
    )
    doc = (ROOT / "src" / "medigraph" / "baselines" / "render.py").read_text(encoding="utf-8")
    assert "Dates only, no time of day" in doc and "v1-022" in doc
    for name in ("docs/runs.md", "docs/REPORT.md"):
        assert "v1-022" in (ROOT / name).read_text(encoding="utf-8"), name
