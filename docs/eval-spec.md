# Evaluation spec (structural gold, M3e)

The rulebook that both sides implement: the gold builder in `src/medigraph/gold/` (reads raw FHIR
bundles only) and the converter in `src/medigraph/fhir.py` (builds the graph). The metrics in
`src/medigraph/eval/metrics.py` compare the two. Rule numbers (S1, S2, ...) are cited by the gold code
and by [eval-disagreements.md](eval-disagreements.md).

**All data is synthetic (Synthea); nothing here is clinically validated.** Gold is computed by
separate code written by the same author from this spec in the same session, so independence is at
the code level only. This spec was written after reading the converter; where PLAN.md was silent
(code elements per type, start-time elements, the note's `date`), it mostly follows the converter's
choices. Scores near 1.0 mostly confirm that the converter agrees with a second reading of the same
well-formed Synthea FHIR: they show that two implementations agree, not that the rules are right.

## 1. Input

- **S1.** Gold reads the same files `medigraph build` reads: `*.json` and `*.json.gz` FHIR R4 Bundles,
  files given by name or folders read non-recursively in name order. A file in a folder that parses
  but is not a Bundle (a manifest, say) is skipped and counted. A file given by name must be a Bundle.
- **S2.** An entry without a `resource` object that has a `resourceType` is counted and ignored.

## 2. Identity and references

- **S3. Node id.** A resource's id is `Type/<id>`. If `id` is missing, the last segment of `fullUrl`
  (after the last `:` or `/`) is used. A resource with neither is *unaddressable*: counted, no facts.
- **S4. Duplicates.** When the same `Type/<id>` appears more than once, the copy with the later
  `meta.lastUpdated` (compared as UTC instants) is kept. A copy without `lastUpdated` is older than
  any copy with one. On a tie the copy that comes later in input order is kept. Duplicates are counted.
- **S5. Reference forms.** A Reference is an object with a string `reference` or an `identifier`
  object. These forms resolve:
  - an entry's `fullUrl` (for Synthea, `urn:uuid:<id>`);
  - `Type/<id>`, or an absolute URL ending in `Type/<id>` with an optional `/_history/<n>`;
  - conditional `Type?identifier=<system>|<value>`, matched against `(Type, identifier.system,
    identifier.value)` of every entry;
  - identifier-only `{"identifier": {"system", "value"}}`, with `type` when given; without `type` it
    must match exactly one entry;
  - `#<id>`, only for `medicationReference` to a contained Medication (S12).
  A conditional or identifier reference that matches more than one entry does not resolve.
- **S6. Unresolved references.** A reference that reaches no entry makes no fact and is counted by
  element. A reference that reaches an out-of-scope resource (S9) or an entered-in-error resource
  (S10) also makes no fact and is counted.
- **S7. Shape errors.** Gold raises `GoldShapeError` on an unexpected shape *inside an in-scope
  element*: a Reference that is not an object with `reference` or `identifier`; a reference element
  not listed in S8 or S9; a code element that is not a CodeableConcept; a coding in a code element
  without both `system` and `code`; a time that does not match the FHIR date/dateTime/instant grammar;
  a reference whose target has the wrong resource type for its fact (for example a `subject` that is
  not a Patient); a resource type that is neither in scope nor on the allow-list. This forces a spec
  decision instead of a silent drop.

## 3. Scope

- **S8. In-scope resource types.** Patient, Encounter, Condition, Observation, MedicationRequest,
  MedicationAdministration, Procedure, Immunization, AllergyIntolerance, DiagnosticReport,
  DocumentReference, CarePlan, Practitioner, Organization. Medication is read only through
  `medicationReference` (S12) and is not a node of its own.
- **S9. Out-of-scope allow-list.** Counted, no facts:
  - resource types: CareTeam, Goal, ImagingStudy, Device, SupplyDelivery, Location, PractitionerRole,
    Claim, ExplanationOfBenefit, Provenance;
  - reference elements of in-scope resources: `Encounter.location.location`, `Procedure.location`,
    `Immunization.location`, `DocumentReference.custodian`, `CarePlan.careTeam`, and everything
    under `CarePlan.activity` (an activity's reason is the reason for that activity, not for the
    plan, and an activity is not a node);
  - contained resources other than a Medication used by `medicationReference`;
  - coded elements that are not code elements (S14): `Observation.valueCodeableConcept`
    (`HAS_VALUE`), categories, statuses. They are not scored here.
- **S10. Entered in error.** A resource with `status` `entered-in-error`, or with a
  `verificationStatus` coding `entered-in-error` (how Condition and AllergyIntolerance, which have no
  `status`, say it), makes no facts at all. *Amended in M6a (Q1 in
  [eval-disagreements.md](eval-disagreements.md)): the rule first named only `status`.*
- **S11. Negation.** A resource is negated when `doNotPerform` is `true` or its `status` is
  `not-done`, `not-taken` or `declined`. A negated resource keeps all its facts; only its patient link
  is marked negated (S13). `Condition.verificationStatus = refuted` is **not** treated as negation
  (a spec decision; the cohort has none).
- **S12. Medication.** `medicationCodeableConcept` gives the codes of a MedicationRequest or
  MedicationAdministration. `medicationReference` gives the codings of the referenced Medication's
  `code`, whether the Medication is a bundle entry or contained. Both elements on one resource is a
  shape error, and so is any other reference element that reaches a Medication.

## 4. Fact types

Every fact names the node ids it connects. Concepts are written `system_uri|code` (D9).

| fact | from | facts per resource | graph form (see `eval/spec.py`) |
|---|---|---|---|
| `EVENT` | every addressable in-scope resource except Medication | 1 | node with that id; label = resource type, except DocumentReference → `Note` |
| `PATIENT_LINK` | `subject`, or `patient` for AllergyIntolerance and Immunization | 0..1 | asserted edge Patient → event, type by resource type (`HAS_ENCOUNTER`, ...), `NOT_` prefix when negated |
| `DURING` | `encounter`; `MedicationAdministration.context`; `DocumentReference.context.encounter` | 0..n | asserted `DURING` event → Encounter |
| `CODED_AS` | the code element (S14), every coding | 0..n | asserted `CODED_AS` event → Concept with that `system_uri` and `code` |
| `REASON` | `reasonReference`, `CarePlan.addresses` (to the resource), `reasonCode` (every coding, to the concept) | 0..n | asserted `REASON` event → resource or Concept |
| `RESULT_OF` | `DiagnosticReport.result` | 0..n | asserted `RESULT_OF` Observation → DiagnosticReport |
| `MEMBER_OF` | `Observation.hasMember` | 0..n | asserted `MEMBER_OF` member Observation → panel Observation |
| `PERFORMED_BY` | S15 | 0..n | asserted `PERFORMED_BY` event → Practitioner or Organization |
| `DIAGNOSIS` | `Encounter.diagnosis.condition` | 0..n | asserted `DIAGNOSIS` Encounter → Condition |
| `START_TIME` | S16 | 0..1 | node prop `effective_start`, equal as a UTC instant |

- **S13. Patient link.** The target must be a Patient. The fact is marked negated when S11 applies.
- **S14. Code elements.** Condition, Observation, Procedure, AllergyIntolerance, DiagnosticReport:
  `code`. Immunization: `vaccineCode`. Encounter: `type`. DocumentReference: `type`.
  MedicationRequest and MedicationAdministration: S12. CarePlan: `category`, minus every coding in
  the US Core careplan-category system (`http://hl7.org/fhir/us/core/CodeSystem/careplan-category`,
  the fixed `assess-plan` classifier, which says nothing about which plan it is). Patient,
  Practitioner and Organization have no code element. The **primary coding** is the first coding
  that remains (D9). On the system side the converter marks the `CODED_AS` edge to it
  `primary: true`, so graph queries can match on the primary coding as S19 and S21 do (the question
  templates, docs/questions.md). Code binding (S24) compares the whole coding set and does not read
  the flag.
- **S15. Performers.** Only targets that are a Practitioner or an Organization make a fact; other
  target types are counted. Elements read:

  | resource | elements |
  |---|---|
  | Encounter | `participant.individual`, `serviceProvider` |
  | DiagnosticReport, Observation | `performer` |
  | Procedure, Immunization, MedicationAdministration | `performer.actor` |
  | MedicationRequest | `requester`, `recorder`, `performer` |
  | Condition, AllergyIntolerance | `recorder`, `asserter` |
  | DocumentReference | `author` |
  | CarePlan | `author` |
  | Patient | `managingOrganization` |

- **S16. Start time.** The first element present, per resource type (clinical time first, record
  time as the fallback):

  | resource | elements, in order |
  |---|---|
  | Encounter | `period.start` |
  | Condition, AllergyIntolerance | `onsetDateTime`, `onsetPeriod.start`, `recordedDate` |
  | Observation | `effectiveDateTime`, `effectivePeriod.start`, `effectiveInstant`, `issued` |
  | DiagnosticReport | `effectiveDateTime`, `effectivePeriod.start`, `issued` |
  | Procedure | `performedDateTime`, `performedPeriod.start` |
  | Immunization | `occurrenceDateTime`, `recorded` |
  | MedicationRequest | `authoredOn` |
  | MedicationAdministration | `effectiveDateTime`, `effectivePeriod.start` |
  | DocumentReference | `date` (when the note was written), `context.period.start` |
  | CarePlan | `period.start`, `created` |

  Patient, Practitioner and Organization have no start time. A resource with none of its elements
  has no `START_TIME` fact and is counted as undated.

## 5. Times

- **S17.** Times are compared as UTC instants. A dateTime without a timezone is read as UTC. A
  partial date (`2022`, `2022-03`, `2022-03-04`) takes its earliest instant. Fractional seconds are
  kept to the microsecond; further digits are dropped.
- **S18.** "After" means strictly later. "Before" means strictly earlier.
- **S19.** "First diagnosis" of a condition code is the earliest start (S16: onset, falling back to
  `recordedDate`) over the patient's Conditions with that code as primary coding.
- **S20.** "Next encounter" after an encounter is every encounter of the same patient at the next
  distinct start time (ties are all included).
- **S21.** "Prescribed for X" is matched at code level: a MedicationRequest is for X when one of its
  `reasonReference` targets has X as primary coding, or one of its `reasonCode` codings is X.
  Synthea's `reasonReference` points to the first Condition in the bundle with that code, not
  necessarily the one diagnosed at that visit.
- **S22. Display ambiguity.** Questions quote displays (D10). A display shared by more than one code,
  or a code with more than one display, in the cohort is ambiguous, and question templates skip it.

## 6. Metrics

- **S23. Structured completeness** = matched gold facts / all gold facts, micro-averaged over all fact
  types, and also per fact type. A fact matches when the graph has its form from the table in
  section 4 (an **asserted** edge, the node and label, or an equal UTC instant). The graph's time
  strings are read with the converter's own parser (`medigraph.timeutil`), so a parse difference
  shows up as a miss. A fact type with 0 gold facts is reported as "0 in cohort", never as 1.0.
- **S24. Code binding** = the share of gold events with at least one `CODED_AS` fact whose graph
  `CODED_AS` set (asserted edges to Concept nodes, as `system_uri|code`) equals the gold set. Patient,
  Mention and stub nodes are never in the denominator (gold has no codes for them). A missing node
  counts as an empty set, and a `CODED_AS` edge to a node that is not a Concept never matches. The
  lenient variant counts an event as bound when the gold primary coding is in the graph set.
- **S25. Diagnostics** (not part of any metric):
  - graph edges of a scored type that leave a gold event but match no gold fact, by edge type, with
    examples. Edges to unresolved stub nodes are counted on their own line: gold counts those
    references as unresolved (S6);
  - coverage: how many of the graph's asserted edges a gold fact checks, and the rest by
    `source label:edge type` (out-of-scope types and unscored edge types such as `HAS_VALUE`).
- **S26.** Every results file carries `data_label: "synthetic"`. Every result computed from a graph also
  carries `graph_sha256`, the sha256 of the graph's canonical JSON (`Graph.content_sha256()`: nodes by
  id, edges by key, sorted keys, compact separators). `feasibility.json` has no `graph_sha256` on
  purpose: it is computed from raw FHIR only (D11), so no graph is involved.
