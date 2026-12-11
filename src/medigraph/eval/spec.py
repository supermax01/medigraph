"""How each gold fact type shows up in the graph: hand-copied from the schema table in docs/PLAN.md.

This module must not import ``medigraph.fhir`` (checked by ``tests/test_gold.py``): the mapping is
the schema contract written down a second time, not read from the converter.
"""

from __future__ import annotations

ASSERTED = "asserted"

# Node label per FHIR resource type: the type itself, except DocumentReference (PLAN.md "Graph schema").
LABEL_OVERRIDES = {"DocumentReference": "Note"}

# Patient -> event edge per resource type (PLAN.md edge table, first row; negated events get NOT_<type>).
PATIENT_EDGE = {
    "Encounter": "HAS_ENCOUNTER",
    "Condition": "HAS_CONDITION",
    "Observation": "HAS_FINDING",
    "MedicationRequest": "PRESCRIBED",
    "MedicationAdministration": "ADMINISTERED",
    "Procedure": "UNDERWENT",
    "Immunization": "RECEIVED",
    "AllergyIntolerance": "HAS_ALLERGY",
    "DiagnosticReport": "HAS_REPORT",
    "DocumentReference": "HAS_NOTE",
    "CarePlan": "HAS_CAREPLAN",
}
NEGATED_PREFIX = "NOT_"

# Fact type -> (edge type, what the fact's dst is matched against). Direction is always fact.src -> fact.dst,
# except PATIENT_LINK, whose src is the Patient. "node": dst is a node id; "concept": dst is
# "system_uri|code" of a Concept node; "node_or_concept": REASON (qual "ref" or "code").
EDGE_FACTS: dict[str, tuple[str, str]] = {
    "DURING": ("DURING", "node"),
    "CODED_AS": ("CODED_AS", "concept"),
    "REASON": ("REASON", "node_or_concept"),
    "RESULT_OF": ("RESULT_OF", "node"),  # Observation -> DiagnosticReport
    "MEMBER_OF": ("MEMBER_OF", "node"),  # member Observation -> panel Observation
    "PERFORMED_BY": ("PERFORMED_BY", "node"),
    "DIAGNOSIS": ("DIAGNOSIS", "node"),  # Encounter -> Condition
}
NODE_FACTS = ("EVENT", "START_TIME")  # EVENT: node + label; START_TIME: node prop below
START_PROP = "effective_start"
CONCEPT_LABEL = "Concept"

# Fact types the cohort is expected to have none of (reported as "0 in cohort", never as 1.0).
EXPECTED_EMPTY = ("MEMBER_OF", "DIAGNOSIS")


def label_for(resource_type: str) -> str:
    return LABEL_OVERRIDES.get(resource_type, resource_type)


def patient_edge(resource_type: str, *, negated: bool) -> str | None:
    base = PATIENT_EDGE.get(resource_type)
    if base is None:
        return None
    return NEGATED_PREFIX + base if negated else base
