# Gold vs graph disagreements (M3e, M6a, M6b)

Every disagreement between the gold facts (`src/medigraph/gold/`, raw FHIR only) and the graph
(`src/medigraph/fhir.py`) is logged here and put in one class:

- **graph bug**: the converter breaks a rule in [eval-spec.md](eval-spec.md). Fix the converter and add
  a regression test.
- **gold bug**: gold breaks a rule in the spec. Fix gold and cite the spec line.
- **spec ambiguity**: the spec did not decide the case. Amend the spec in its own commit, with the
  counts before and after.

Hand-editing gold to match the graph is not allowed. **All data is synthetic** (Synthea, plus
hand-made test bundles); nothing here is clinically validated.

## First-run values, before any fix

All runs on 2026-12-11, same gold code, same spec.

| run | converter | input | structured completeness | code binding, exact | code binding, lenient | extra edges (S25) |
|---|---|---|---|---|---|---|
| A | working tree when M3e started (M3-cohort changes in) | fixture | 1.0 (93 / 93) | 1.0 (17 / 17) | 1.0 | 0 |
| A | same | 25-patient cohort | 1.0 (142,411 / 142,411) | 1.0 (24,474 / 24,474) | 1.0 | 0 |
| B | as committed at the night's start (`ef0e820`) | 25-patient cohort | 1.0 (142,411 / 142,411) | **0.99571** (24,369 / 24,474) | 1.0 | 105 `CODED_AS` |
| C | working tree when M3e started | crafted edge-shape bundle | **0.946** (53 / 56; 3 `START_TIME` missed) | **0.889** (8 / 9) | 1.0 | 1 `CODED_AS`, 1 `PERFORMED_BY` |

- **Run A** is the first comparison gold ever made. It found nothing on the cohort.
- **Run B** runs the same gold against the converter as it was before tonight's M3-cohort part. That
  part had already fixed one Synthea shape (G0) from reading raw bundles, before gold existed. Run B
  shows the comparison would have caught it: all 105 CarePlans miss exact binding.
- **Run C** uses a crafted bundle of shapes the cohort does not contain, written after reading both
  sides for places they might differ. It is kept as
  `tests/test_structural.py::test_gold_and_converter_agree_on_edge_shapes`.

Completeness is recall, so an extra edge (G0, G3) lowers exact code binding but not completeness.

## Disagreements

| id | found by | what | count | class | resolution | regression test |
|---|---|---|---|---|---|---|
| G0 | run B | CarePlan bound the US Core `careplan-category\|assess-plan` classifier as a `CODED_AS` code next to its SNOMED code (the plan's display, read from that first category, was also empty; displays are not scored). Example: `CarePlan/08b15ddb-727e-175d-071b-1b103a58ae04`, gold `{SNOMED 53950000}`, graph adds `assess-plan` | 105 CarePlans (all in the cohort) | graph bug (S14) | fixed in the M3-cohort part, before gold existed | `test_synthea_shapes.py::test_careplan_us_core_category_is_not_its_code` |
| G1 | run C | A Period with only an `end` (`Observation.effectivePeriod`, `Condition.onsetPeriod`) stopped the start-time search, so the node had no `effective_start` even when `issued` or `recordedDate` was there | 2 in the crafted bundle; 0 in the cohort | graph bug (S16) | `_times` now takes the start from the next element when a Period has none | `test_synthea_shapes.py::test_period_with_only_an_end_falls_back_to_the_next_start` |
| G2 | run C | `Immunization.recorded` was not a start fallback, so an Immunization with only `occurrenceString` had no start | 1; 0 in the cohort | graph bug (S16) | `recorded` added to the converter's record-time fallbacks | `test_synthea_shapes.py::test_immunization_recorded_is_the_fallback_start` |
| G3 | run C | A CarePlan category CodeableConcept holding both the US Core classifier and a real code kept the classifier (G0's fix dropped only concepts made of classifier codings) | 1; 0 in the cohort | graph bug (S14) | classifier codings are dropped one by one; a concept left with no coding is dropped | `test_synthea_shapes.py::test_careplan_mixed_category_drops_only_the_us_core_coding` |
| G4 | run C (diagnostic) | A conditional reference matching two entries (two Practitioners with one NPI) resolved to whichever was indexed last, an arbitrary `PERFORMED_BY` edge | 1; 0 in the cohort | graph bug (S5) | an ambiguous identifier no longer resolves; the reference becomes a flagged, counted stub | `test_synthea_shapes.py::test_ambiguous_conditional_reference_makes_a_stub_not_an_arbitrary_edge` |
| G5 | review of M3e (crafted pair) | Two copies of one resource with the same `meta.lastUpdated`: the converter broke the tie on `meta.versionId` compared as text (`'9' > '10'`), not on input order. With v9 first and v10 second it kept v9; gold kept v10. Completeness on the pair was 4 / 5 (`START_TIME` missed) | 1 pair; 0 in the cohort (no duplicates) | graph bug (S4) | `versionId` is no longer used; on a `lastUpdated` tie the copy later in input order is kept | `test_synthea_shapes.py::test_duplicate_tie_keeps_later_copy` |
| G6 | review of M3e (crafted pair) | The converter registered identifiers from every copy of a duplicated resource, including the copy it discarded. A conditional reference through an identifier that only the older, discarded copy carried made a `PERFORMED_BY` edge; gold left it unresolved. 1 extra `PERFORMED_BY` edge (S25) | 1; 0 in the cohort (no duplicates) | graph bug (S4, S5) | identifiers are registered after indexing, from the kept copy only | `test_synthea_shapes.py::test_discarded_duplicate_identifier_does_not_resolve` |
| G7 | Gemini audit 1.1 (crafted bundles) | References to an entered-in-error resource resolved through the converter's index: a Condition whose `encounter` is entered in error got a bare Encounter node and an asserted `DURING` edge; an order whose `medicationReference` is an entered-in-error Medication took its code (primary) and display; extending a graph with a newer entered-in-error copy left the old node and its edges. Gold makes no fact and counts `references_to_entered_in_error` | 1 each; 0 in the cohort (no entered-in-error resources) | graph bug (S6, S10) | references to an entered-in-error resource make no node or edge and are counted in `BuildReport.references_to_entered_in_error` (left out of the report while empty, so recorded graph hashes stand); a newer entered-in-error copy removes the node, its contained resources and every edge touching them. Identifiers of entered-in-error resources still count for ambiguity, as in gold | `test_audit_converter_graph.py::test_audit_eie_reference_makes_no_node_or_edge`, `::test_audit_eie_medication_reference_is_not_folded`, `::test_audit_eie_update_when_extending_removes_the_node` |
| G8 | Gemini audit 1.2 (crafted bundle) | An identifier-only `MedicationAdministration.context` was ignored (`DURING` missed), and an identifier-only `medicationReference` made `CODED_AS` to a Medication node instead of the Medication's coding. Gold resolves both (S5) | 1 each; 0 in the cohort (every `context` and `medicationReference` there is literal) | graph bug (S5, S12) | identifier-only `context` resolves like any Reference; `medicationReference` resolves its identifier to the Medication and folds its code | `test_audit_converter_graph.py::test_audit_identifier_only_context_and_medication_reference` |
| G9 | Gemini audit 1.3 (crafted bundles) | `build_graph(..., graph=g)` let an older copy overwrite a newer node (S4), could not fold a Medication indexed by an earlier call (flagged stub), and left the old contained resources of a re-lifted resource, with their codes | 1 each; no build of any result uses extension (`medigraph build` and `cohort-stats` build in one call) | graph bug (S4, S12) | the builder keeps each kept copy's `lastUpdated` and the Medication and entered-in-error resources in `Graph.builder_state` (not serialised, not hashed) and applies S4 across calls; re-lifting removes the old contained nodes | `test_audit_converter_graph.py::test_audit_extend_with_an_older_copy_keeps_the_newer`, `::test_audit_extend_resolves_medication_and_eie_from_an_earlier_call`, `::test_audit_extend_relift_replaces_contained_resources` |

**Gold bugs:** none found in the gold facts. Gold matched the hand-written fixture list
(`tests/test_gold.py::test_gold_facts_on_fixture_equal_hand_written_list`) on its first run, before
any comparison with the graph. Review found one crash in the template counts (`gold/feasibility.py`,
not compared with the graph): T02 failed when none of the encounters where a condition was first
diagnosed had a start. Such a condition now gives no T02 candidate. No count on the cohort changed
(`tests/test_structural.py::test_feasibility_undated_diagnosis_encounter`).

**Spec ambiguities:** none resolved in this part. The spec decisions below change no count today but
are listed so a reader can challenge them:

- `CarePlan.activity.detail.reasonReference` (165 references in the cohort) is out of scope (S9): it
  is the reason for one activity, not for the plan. The converter does not use it either. Had the spec
  made it a plan `REASON`, those 165 would be graph misses.
- `DocumentReference` start time is `date`, when the note was written (S16). In this cohort `date`
  and `context.period.start` differ in all 1,470 notes, by 0.02 to under 1 second. Had the spec chosen
  `context.period.start`, all 1,470 note `START_TIME` facts would miss.
- `PERFORMED_BY` facts exist only for Practitioner and Organization targets (S15). No in-scope
  resource in the cohort points a performer element anywhere else. CareTeam lists the patient as a
  member, but CareTeam is out of scope.
- `Condition.verificationStatus = refuted` is not negation (S11). The cohort has none.

## What the scores do and do not show

- G0 to G6 are fixed. The cohort's numbers are the same as run A: structured completeness 1.0,
  code binding 1.0 exact and lenient. `results/structural/metrics.json` holds them. The G1 to G6 fixes
  leave the cohort graph unchanged (same `graph_sha256`, `289ef138…`), because none of those shapes
  is in it.
- G7 to G9, from the Gemini audit (2026-12-11), are fixed the same way. None of their shapes is in the
  cohort, so the graphs the results were computed on rebuild to the recorded hashes (`728dc7dc…` for
  `data/cohort`, `922512214d81…` with the injected notes), and no result changed.
- The first gold run on the cohort (run A) scored 1.0 on both metrics. No converter fix was made in
  response to gold on the cohort. The one cohort bug, G0, was fixed before gold existed, from reading
  raw bundles. The 0.99571 of run B comes from a later, retroactive run of today's gold against the
  converter as committed at the night's start (`ef0e820`). It shows the metric would have caught G0;
  it is not a value the metric found and that a fix then raised. G1 to G6 were found on crafted
  bundles, not on the cohort.
- `tests/test_structural.py::test_structural_fresh_and_floor` keeps completeness ≥ 0.95 and binding
  ≥ 0.90 as a regression floor. The first-run values stay in the table above.
- Structured completeness and code binding near 1.0 mostly confirm that the converter agrees with an
  independent reading of the same well-formed Synthea FHIR.
- Gold is separate code, written by the same author from the same spec in the same session.
  Independence is at the code level only (`tests/test_gold.py` checks the imports). The spec was
  written **after** reading the converter. Where PLAN.md was silent (code elements per type, start-time
  elements, the note's `date`), the spec mostly chose what the converter already did. Agreement on
  those rules shows that two implementations agree. It does not show that the rule is right.
- Gold checks 93,268 of the graph's 97,139 asserted edges (96.0%). The other 3,871 are edges of
  out-of-scope types (CareTeam, ImagingStudy, Device, SupplyDelivery, Location) and `HAS_VALUE`.
  `graph_coverage` in the results file lists them. `MEMBER_OF` and `DIAGNOSIS` have 0 gold facts in
  the cohort and are reported as "0 in cohort". Only the crafted bundle exercises them (1 each).

## Question suite v1 (M6a): oracles against gold

The question templates add a second comparison: the Python oracle answers each suite question from the
graph (`src/medigraph/eval/oracle.py`), and the canonical Cypher answers it from the graph loaded into
Neo4j (`src/medigraph/cypher/templates.py`); gold comes from raw FHIR (`src/medigraph/gold/templates.py`).
All three were written by the same author from the template rules in [questions.md](questions.md), in
the same session. Agreement is a graph construction check, not question answering.

### First comparison, before any reconciliation

Run on 2026-12-11 on suite v1 as frozen, against the 25-patient synthetic cohort graph
(`graph_sha256` `289ef138…`):

| comparison | questions | agreement |
|---|---|---|
| oracle-python vs gold, set-F1 | 58 test + 30 dev | F1 = 1.0 on all 88 |
| oracle-cypher vs oracle-python, answer sets | 58 test + 30 dev | equal on all 88; slowest canonical query 0.09 s |

Nothing was changed in response: there was no disagreement to reconcile. The suite was chosen before the
oracles existed, from raw-FHIR counts only (template selection never read the graph).

- Known oracle-python misses on suite v1: none.

### Trap fixture, first run before any fix

`tests/fixtures/trap/eval_trap.json` (written by `tests/fixtures/make_eval_fixture.py`) has the traps
listed in the plan; `tests/test_gold_fixture.py` holds hand-written answers for every template (34
cases). On the first run gold matched 30 of 34, and the Python oracle 28 of its 32 (D3 has no oracle).
Every miss came from one record, below (Q1). After the fix, gold, the Python oracle and the Cypher oracle
(`tests/test_suite_neo4j_fixture.py`) match all hand-written answers.

| id | found by | what | count | class | resolution | regression test |
|---|---|---|---|---|---|---|
| Q1 | trap fixture | A Condition marked `verificationStatus` = entered-in-error was kept by gold and by the converter, so it could be a "first diagnosis" (T02, R1, R6 and D2 on the fixture changed answer). S10 named only `status`, which Condition does not have | fixture: 1 Condition; cohort: 0 (all 1,114 Conditions and 31 AllergyIntolerances are `confirmed`) | spec ambiguity (S10) | S10 amended to cover `verificationStatus`; gold (`gold/facts.py`) and the converter (`fhir.py`) both skip such records. On the cohort no count changes: same graph (`289ef138…`), same structural metrics, same feasibility counts, same suite | `test_synthea_shapes.py::test_condition_verification_status_entered_in_error_makes_no_node_or_fact`, `test_gold_fixture.py` |

### Review of M6a, before any system other than the oracles ran

An independent review (2026-12-11) found two places where the Python oracle and the canonical Cypher
followed a different rule from gold. Neither shape occurs in the cohort, so on the cohort both oracles
still agree with gold on all 58 test and 30 dev questions, and no gold answer changed. Each is now a
trap case with hand-written answers, checked against gold, the Python oracle and the Cypher oracle.

| id | found by | what | count | class | resolution | regression test |
|---|---|---|---|---|---|---|
| Q2 | review | Gold matches a concept parameter, a first diagnosis (S19), an encounter type and a reason target (S21) on the primary coding only. The Python oracle and the canonical Cypher matched on any `CODED_AS` coding, and the graph could not tell which coding was primary | cohort: 0 (no parameter code is a secondary coding of any record); the trap fixture as it was then, plus one Condition coded [ICD-10-CM I10, SNOMED hypertension]: 6 of 67 candidates differed (T02, T08 twice, R1, R6, D2) | graph bug (system side: converter, oracle, Cypher) | the converter marks the `CODED_AS` edge to the primary coding `primary: true`; the oracle and the Cypher match on it (`CODED_AS {primary: true}`, and `CODED_AS*0..1 {primary: true}` after `REASON`) | `test_gold_fixture.py::test_primary_coding_variant_*`, `test_suite_neo4j_fixture.py::test_primary_coding_variant_cypher_equals_hand_written`, `test_m6a_review.py::test_coded_as_marks_the_primary_coding` |
| Q3 | review | Gold counts an Observation as a lab when any category coding is `laboratory` and reads T09 values from `valueQuantity` only. The converter kept only the first category code, which the oracle and the Cypher read, and both took any numeric `value` (a `valueInteger` too) | cohort: 0 (each of the 12,317 cohort Observations has exactly one category coding, and none has a `valueInteger`); copies of the trap fixture: a local category coding first changed 5 answers (the review counted 6), a `valueInteger` changed 1 | graph bug (system side: converter, oracle, Cypher) | the converter keeps every category code (`categories`) and where the value came from (`value_type`); the oracle and the Cypher use `'laboratory' IN categories` and `value_type = 'Quantity'`. The trap fixture now puts a local category coding first on every Observation and has a `valueInteger` glucose | `test_gold_fixture.py` (T02 and T09 cases), `test_m6a_review.py::test_lab_is_any_category_coding_and_t09_reads_value_quantity_only` |

The new edge and node props change the cohort graph's `graph_sha256` from `289ef138…` to `728dc7dc…`;
the structural metrics and every count in them are unchanged. Both oracle runs were redone on the new
graph: F1 1.0 on all 58 test questions, and the Cypher oracle equals the Python oracle on all 58 test
and 30 dev questions.

The same review found scoring and bookkeeping problems that are not gold-versus-graph disagreements and
are fixed in the scorer and the runner: a secondary coding that is primary on another record counted as
a false positive; unreadable answer items cost nothing; `--resume` could mix two systems or two graphs in
one results folder; prediction rows had no `data_label`; `SUITE_v1.lock` hashed the gold code. See
[questions.md](questions.md) for the suite files this changed (no question or gold answer changed).

**Spec amendments in M6a:** S10 (Q1) only. S14 now also says that the converter marks the primary
coding; that describes the system side and changes no rule.

## Question suite v2 (M6b): oracles against gold on the notes graph

Suite v2 asks about medigraph's own injected synthetic note facts ([questions.md](questions.md#suite-v2-the-note-questions)).
Gold comes from the injector's seeds plus raw FHIR (`src/medigraph/gold/`, never the extractor or the
graph); the Python oracle and the canonical Cypher answer from the graph built with the injected notes
(`medigraph build data/cohort data/cohort/notes`, `graph_sha256` `922512214d81…`). So on these questions
agreement also measures the graph's note extraction: the oracles can return only what the dictionary
extractor found, and a fact written in a held-out form has no `Mention` by design (D17). It is a graph
construction check on templated synthetic text, not question answering.

### First comparison, before any reconciliation

Run on 2026-12-11 on suite v2 as frozen (`SUITE_v2.lock`), after the suite was chosen from raw FHIR and
the seeds only:

| comparison | questions | agreement |
|---|---|---|
| oracle-python vs gold, set-F1 | 10 test (R7) | macro F1 0.867; 8 of 10 exact; 10 of the 12 gold items found, and no item outside gold |
| oracle-cypher vs oracle-python, answer sets | 10 test, and all 1,356 candidates of T05, T10, R7 and R8 | equal on all; the slowest canonical query took 0.005 s (local Neo4j, warm) |

Every miss, with the seed behind it (`data/eval/gold/notes_seeds.jsonl`):

| qid | template | missed gold item | surface in the note | bucket | assertion | sentence frame | why |
|---|---|---|---|---|---|---|---|
| v2-003 | R7 | SNOMED 21522001 (abdominal pain) | "tummy ache" | held_out | negated | "No {X}." | missed by design: held-out forms are left out of the extractor's lexicon (D17) |
| v2-008 | R7 | SNOMED 56018004 (wheezing) | "whistling breath" | held_out | negated | "{X}, but no {Y}." | missed by design, as above; the question's only gold item, so the answer is empty |

By bucket, over the 12 gold items of the 10 questions: display 3 of 3 found, synonym 7 of 7, held-out 0
of 2. Over every candidate of the four note templates (not only the 10 questions), the oracle's answer is
exactly gold minus the items whose seeds are all held-out forms
(`tests/test_suite_v2.py::test_python_oracle_misses_only_held_out_facts_on_every_candidate`), so the
lexicon's held-out gap is the only difference found between gold and the graph on note questions.

Nothing was changed in response: gold is never edited toward the graph, and the extractor and its
lexicon were not touched (the held-out gap is the design check of M5).

- Known oracle-python misses on suite v2: v2-003, v2-008.

### Trap fixture, note templates

The trap fixture's note "Patient denies dizziness. Reports dizziness, but no chest pain." is now tagged
as a medigraph-injected note, with hand-written seeds (`tests/fixtures/make_eval_fixture.py`), next to
four more notes: one dated exactly at hypertension's first diagnosis, one at a later encounter, one
whose only fact is written in a held-out form ("nausia"), and an untagged Synthea-like note. "Chest pain"
is not a fact: no code for it exists in the cohort or in Synthea's module JSON (D18). On the first run,
gold, the Python oracle and the Cypher oracle matched all 10 hand-written note cases
(`tests/test_gold_fixture.py`, `tests/test_suite_neo4j_fixture.py`), including the two where the oracles
are expected to miss the held-out "nausia"; with `--extract-synthea-notes` the untagged note gets a
Mention and both oracles still ignore it.

### A tooling bug found while adding the note Cypher

The D25 step parser (`src/medigraph/eval/multihop.py`) removed `//` comments before string literals, so
the `https://` inside the injected-note tag literal cut off the rest of its line and the parser lost the
note queries' later hops (T05 counted 2 traversals instead of 3). It now reads string literals and
comments in one pass. No v1 step count changed. This is not a gold-versus-graph disagreement: neither
gold nor the graph was involved (`tests/test_suite_v2.py::test_step_parser_keeps_a_double_slash_inside_a_string`).
