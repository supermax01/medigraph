# Question suites v1 and v2: templates, steps and selection

Suite v1 is the structured part of the multi-hop evaluation (M6a in
[IMPLEMENTATION.md](IMPLEMENTATION.md), decisions D9 to D26); suite v2 asks about medigraph's injected
note facts (M6b, [below](#suite-v2-the-note-questions)). **All data is synthetic** (the 25-patient
Synthea cohort in [`data/cohort/`](../data/cohort/README.md), plus notes medigraph wrote itself);
nothing here is clinically validated.

- **58 test questions** from 6 templates, **all 58 discriminative**, over 16 of the 25 patients:
  [`data/eval/questions_v1.jsonl`](../data/eval/questions_v1.jsonl) (no answers) and
  [`data/eval/gold/gold_answers_v1.jsonl`](../data/eval/gold/gold_answers_v1.jsonl).
- **Discriminative only means that no shortcut gives exactly the gold answer.** The closest shortcut
  still scores a mean set-F1 of 0.549 over the 58 questions, and 0.923 on R3 (see "How close the
  shortcuts come").
- **v1 is mostly non-temporal:** only the 10 T09 questions have a temporal join; the other 48 have
  none. The templates that failed selection include four of the plan's five temporal templates.
- The plan's target was 80 questions from 8 templates. It was **missed**: five of the eight planned
  templates failed the selection rules, and only three reserves passed (see "Selection").
- 30 dev questions (3 templates) for few-shot examples: `data/eval/dev_*_v1.jsonl`.
- Suite v2 (the note questions) has **10 questions, all discriminative**, from one template, R7, a note
  reserve: both planned note templates, T05 and T10, failed the same selection rules. The plan's target
  was 20. Over v1 and v2 together, 68 questions are discriminative, above the plan's floor of 62. See
  [Suite v2](#suite-v2-the-note-questions).

Gold is computed from raw FHIR by `src/medigraph/gold/` (standard library only, never the graph). It is
separate code, but written by the same author from the same rules in the same session, so its
independence from the converter is at the code level only.

## Common rules

These follow [eval-spec.md](eval-spec.md) S17 to S22 and apply to every template.

- **Answers** are sets of concepts written `system_uri|code`, using each answer event's **primary
  coding** only (the first coding of its code element, D9).
- **Scoring** is set-F1 per question, read per answer event, not per code string. A secondary coding of
  a resource that is evidence for a gold item, and whose primary coding is that gold item, counts as
  that gold item, even when the same code is the primary coding of some other record (`by_resource` in
  [`coding_map_v1.json`](../data/eval/coding_map_v1.json)). Other secondary codings go through the
  global `map`, which leaves out codes that are primary anywhere and codes seen next to two primaries.
  So naming every coding of a right answer event is not penalised, but a secondary coding of an event
  that is behind no gold item is a false positive. An answer item that cannot be read (display text, a
  string without `|`, an unknown short system) is dropped and counted as a false positive.
- **Matching on the primary coding.** A concept parameter, a first diagnosis, an encounter type and a
  `reasonReference` / `addresses` target are matched on the record's primary coding only, on every
  side: gold, the Python oracle and the canonical Cypher. In the graph, the converter marks the
  `CODED_AS` edge to a record's primary coding `primary: true`. A `reasonCode` matches on any of its
  codings (S21).
- **Lab tests** are Observations with `laboratory` in any coding of any `category` (the graph keeps
  them all as `categories`). T09 compares only values that came from `valueQuantity` (the graph's
  `value_type` is `Quantity`); an Observation with, say, `valueInteger` is still a lab test for the
  other templates.
- **Question text** quotes the exact display of each concept parameter and never contains a code (D10).
  A display shared by two codes, or a code with two displays, in the cohort is not used (S22; no
  candidate in v1 was dropped for this). Dates are written `YYYY-MM-DD` and mean 00:00 UTC.
- **The patient's records** are the records linked to the patient that are not negated (S11:
  `doNotPerform`, `not-done`, `not-taken`, `declined`) and not entered in error (S10). **The patient's
  encounters** (for "the next encounter", "the last encounter before a date", "encounters of a type")
  are the patient's own such Encounters. **An event's encounter** (its `DURING` target) is used as it is.
- **Times** are UTC instants; a partial date takes its earliest instant; "after" and "before" are
  strict (S17, S18). "First diagnosis" of a code is the earliest Condition start (onset, else
  `recordedDate`) among the patient's Conditions with that primary code (S19). "The next encounter" is
  every encounter at the next distinct start (S20).
- **"For X"** is matched at code level: a record is for X when one of its `reasonCode` codings is X, or
  one of its `reasonReference` / `addresses` targets has X as its primary coding (S21).
- **Encounter type** ("a {type} encounter") means the `Encounter.type` display (SNOMED), never
  `Encounter.class`.

## Templates

Steps follow D25: a step is a traversal between event nodes, or from an event to a concept, not counting
the Patient scoping edge or the final answer projection; temporal joins are counted separately. A test
template needs at least 3 steps, at least 2 of them traversals. The counts are read from each template's
canonical Cypher (`src/medigraph/cypher/templates.py`) by `src/medigraph/eval/multihop.py`, and must equal
the gold side's declared counts (`tests/test_suite.py`); this table must equal both
(`tests/test_m6a_review.py`).

| id | question (the patient is given separately) | traversals | temporal joins | steps | in v1 |
|---|---|---|---|---|---|
| T01 | Which medications were prescribed at encounters whose stated reason was "{condition}"? | 2 | 0 | 2 | no: fails D25 and the discriminative rule |
| T02 | Which lab tests were done at the first encounter after the one where "{condition}" was first diagnosed? | 3 | 3 | 6 | no: discriminative rate 0.154 |
| T03 | Which medications were prescribed for "{a}" after "{b}" was first diagnosed? | 2 | 1 | 3 | no: discriminative rate 0.008 |
| T04 | Which results appear in diagnostic reports from encounters where "{drug}" was prescribed? | 4 | 0 | 4 | **yes** (8 questions) |
| T06 | Which vaccines were given at encounters after "{condition}" was first diagnosed? | 2 | 1 | 3 | no: discriminative rate 0.000 |
| T07 | Which care plans address conditions that "{drug}" was prescribed for? | 3 | 0 | 3 | **yes** (10) |
| T08 | Which procedures were done for conditions first diagnosed during a "{encounter_type}" encounter? | 5 | 1 | 6 | no: discriminative rate 0.015 |
| T09 | Which lab tests had a higher value at the first measurement after "{drug}" was first prescribed than at the last measurement before? | 2 | 4 | 6 | **yes** (10) |
| R1 | Which medications were prescribed by a practitioner who diagnosed "{condition}"? | 4 | 0 | 4 | **yes** (10), replaces T01 |
| R2 | What were the reasons for procedures done after "{drug}" was first prescribed? | 2 | 1 | 3 | no: discriminative rate 0.397 |
| R3 | Which lab tests appear in diagnostic reports from encounters where "{condition}" was diagnosed? | 4 | 0 | 4 | **yes** (10), replaces T02 |
| R4 | Which medications were prescribed at encounters where "{procedure}" was performed? | 3 | 0 | 3 | **yes** (10), replaces T03 |
| R5 | Which procedures were done for conditions that "{drug}" was prescribed for? | 3 | 0 | 3 | no: 18 candidates, rate 0.444 |
| R6 | Which medications were prescribed for conditions diagnosed during "{encounter_type}" encounters? | 4 | 0 | 4 | no: discriminative rate 0.459 |

What each template means (and its shortcuts, D26):

- **T01.** Encounters whose `reasonCode` (or `reasonReference` target) has the condition code; the
  MedicationRequests DURING them. Shortcuts: the drugs' own reasons (`own_reason`); medications at the
  encounters where the condition was recorded.
- **T02.** The first diagnosis of the condition; t0 = the earliest start of the encounters those first
  Conditions are DURING; the patient's encounters at the next distinct start after t0; laboratory
  Observations DURING them. Shortcuts: labs at every later encounter (drops "first"); the first lab
  results after t0 by their own time (`own_time`); labs at the diagnosis encounter.
- **T03.** MedicationRequests for A (S21) whose own start is strictly after the first diagnosis of B.
  Shortcuts: no time filter; every medication after B's first diagnosis, whatever it was for.
- **T04.** The encounters of the MedicationRequests with the drug code; the patient's DiagnosticReports
  DURING them; the Observations in those reports' `result`. Shortcuts: every Observation at those
  encounters; the reports' own codes.
- **T06.** Immunizations DURING an encounter that starts strictly after the first diagnosis. Shortcuts:
  no time filter; the vaccine's own time (`own_time`).
- **T07.** The condition codes the drug's MedicationRequests are for; CarePlans whose `addresses` are
  for one of them; the CarePlans' SNOMED codes (the US Core `assess-plan` category is dropped on both
  sides, S14). Shortcuts: every care plan; care plans DURING the prescribing encounters.
- **T08.** Condition codes whose first diagnosis is DURING an encounter with that `Encounter.type`
  primary code; Procedures for one of them. Shortcuts: procedures DURING those diagnosis encounters;
  no time filter (any diagnosis, not the first).
- **T09.** t0 = the earliest MedicationRequest with the drug code. For each lab code (laboratory
  Observations with a numeric `valueQuantity`), the measurements at the last time strictly before t0 and
  at the first time strictly after it; the code is an answer when each time has one distinct value and
  the later value is higher. Shortcuts: every lab measured after t0; any later value higher than any
  earlier one (drops "first" and "last").
- **R1.** Practitioners on the encounters (`participant.individual`) where any Condition with the code
  was recorded; MedicationRequests, at any time, with one of them as a performer (requester). Shortcuts:
  medications at those encounters; medications for the condition.
- **R2.** Procedures whose own start is strictly after the first MedicationRequest with the drug code;
  their reasons. Shortcuts: reasons of every procedure; the drug's own reasons.
- **R3.** The patient's DiagnosticReports DURING the encounters where any Condition with the code was
  recorded; the laboratory Observations in their `result`. Shortcuts: every lab at those encounters; the
  reports' own codes.
- **R4.** The encounters of the patient's Procedures with that code; MedicationRequests DURING them.
  Shortcuts: medications for the procedures' reasons; medications at every encounter with any procedure.
- **R5.** The condition codes the drug is for; Procedures for one of them. Shortcuts: procedures DURING
  the prescribing encounters; every procedure that has a reason.
- **R6.** Condition codes recorded DURING an encounter of that type; MedicationRequests for one of them.
  Shortcuts: medications DURING those encounters; every medication that has a reason.

A question is **discriminative** only when its gold answer differs from every shortcut answer (D26).

### Shortcuts the v1 questions use

| template | shortcuts |
|---|---|
| R1 | `meds_at_diagnosis_encounters`, `meds_for_condition` |
| R3 | `all_labs_at_encounters`, `report_codes` |
| R4 | `meds_for_procedure_reasons`, `meds_at_any_procedure_encounter` |
| T04 | `all_observations`, `report_codes` |
| T07 | `all_care_plans`, `care_plans_at_prescribing_encounters` |
| T09 | `all_labs_after`, `any_rise` |

All of them are template-specific near misses. None is D26's "drop the time filter" or "the event's
own time instead of the encounter time": the templates with those shortcuts (T02, T03, T06, T08, R2)
all failed selection. T09's two shortcuts loosen its time rule instead (every lab measured after the
first prescription; any later value higher than any earlier one).

### How close the shortcuts come

For each question, the best shortcut is the one whose answer scores the highest set-F1 against gold.
These numbers are in `data/eval/selection_v1.json` (`best_shortcut_f1`), and every Table 1 has them as
a reference row (it is not a system; nothing ran).

| template | questions | mean best-shortcut F1 | lowest | highest | questions at 0.75 or above |
|---|---|---|---|---|---|
| R1 | 10 | 0.180 | 0.000 | 0.800 | 1 |
| R3 | 10 | 0.923 | 0.889 | 0.960 | 10 |
| R4 | 10 | 0.459 | 0.100 | 0.889 | 2 |
| T04 | 8 | 0.757 | 0.400 | 0.966 | 5 |
| T07 | 10 | 0.351 | 0.286 | 0.667 | 0 |
| T09 | 10 | 0.664 | 0.462 | 0.941 | 2 |
| all | 58 | 0.549 | 0.000 | 0.966 | 20 |

So the headline F1 on R3 can barely tell multi-hop reasoning from its shortcut: returning every lab at
the diagnosis encounters, without the hop through the diagnostic reports, scores at least 0.88 on every
R3 question. T04 is close behind. The selection rule was not changed after these numbers were seen
(D26 is applied as written); they are reported instead, and a result on R3 or T04 should be read next
to them.

## Selection

All counts are from raw FHIR only (`data/eval/selection_v1.json`). A candidate is a (patient,
parameters) pair whose gold answer has 1 to 15 codes and whose displays are unambiguous.

**Rules.** A planned test template is replaced by the next unused reserve that passes when it fails
D25, has fewer than 20 candidates, or has a discriminative rate under 50%. Sampling uses
`random.Random(1602)`: discriminative candidates first, at most 2 questions per (template, patient) and
6 per patient, the template with the fewest patients picking first.

| template | candidates | patients | discriminative | rate | decision |
|---|---|---|---|---|---|
| T01 | 84 | 24 | 30 | 0.357 | replaced by R1 (D25: 2 steps; rate under 0.5) |
| T02 | 65 | 22 | 10 | 0.154 | replaced by R3 |
| T03 | 1,320 | 20 | 10 | 0.008 | replaced by R4 |
| T04 | 27 | 5 | 27 | 1.000 | kept; only 8 questions possible under the per-patient cap |
| T06 | 674 | 25 | 0 | 0.000 | dropped: no reserve left that passes |
| T07 | 30 | 14 | 15 | 0.500 | kept (exactly at the threshold) |
| T08 | 67 | 24 | 1 | 0.015 | dropped: no reserve left that passes |
| T09 | 84 | 21 | 81 | 0.964 | kept |
| R1 | 547 | 25 | 433 | 0.792 | used for T01 |
| R2 | 219 | 23 | 87 | 0.397 | not used: rate under 0.5 |
| R3 | 142 | 24 | 90 | 0.634 | used for T02 |
| R4 | 303 | 24 | 255 | 0.842 | used for T03 |
| R5 | 18 | 11 | 8 | 0.444 | not used: 18 candidates, rate under 0.5 |
| R6 | 37 | 20 | 17 | 0.459 | not used: rate under 0.5 |

Why the planned templates fail on this data, from the per-shortcut counts:

- **T02 and T06:** Synthea stamps a visit's labs and vaccines with the visit's start, so "the event's own
  time" gives the same answer as the encounter time (T02: 53 of 65; T06: 674 of 674). The plan expected
  this for T06.
- **T03 and T08:** most patients have each condition code recorded once, so "first diagnosed" changes
  nothing: dropping the time filter gives the gold answer in 1,300 of 1,320 (T03) and 66 of 67 (T08).
- **T01** has 2 steps (an encounter's reason, then the medications DURING it), below D25's 3, and its
  medications usually share the encounter's reason (`own_reason` equals gold in 29 of 84).

**Deviations from the plan, and the order they happened in:**

1. A first selection pass used a broader shortcut set: it added "the encounter time instead of the
   event's own time" (the reverse of D26's own-time shortcut) to T03 and R2, and worded R1 and R3 with
   "first diagnosed", adding a "drop the first" shortcut. With that set only T04, T07 and T09 passed and
   every reserve failed (R1 0.038, R2 0.110, R3 0.165): 28 questions. The final set keeps to D26's three
   kinds as written (drop the time filter; the event's own time instead of the encounter time; one
   template-specific) and to the plan's wording of R1 and R3, which has no "first". In the end, though,
   no final template has a shortcut of the first two kinds: the templates that had them failed (see
   "Shortcuts the v1 questions use").
2. The plan has three reserves for the expected two replacements; five templates failed. Three more
   reserves (R4, R5, R6) were written from the same schema and rules before their counts were seen; R4
   passed and R5, R6 did not. With no passing reserve left, T06 and T08 are dropped, and v1 has 6
   templates and 58 questions instead of 80.
3. A review of M6a (2026-12-11), before any system other than the two oracles had run, changed three
   suite files and none of the questions. `coding_map_v1.json` gained `by_resource` (scoring per answer
   event), `selection_v1.json` gained `best_shortcut_f1`, and `SUITE_v1.lock` lost the hashes of the
   gold code (see below), so the lock's hashes of those files changed. `questions_v1.jsonl`,
   `gold_answers_v1.jsonl` and both dev files are byte for byte the same, with the same hashes.

The failed templates were not a random loss. Five of the plan's eight templates have a temporal join
(T02, T03, T06, T08, T09); four of those five failed, and their replacements (R1, R3, R4) have none.
So v1 mostly tests structural multi-hop reasoning: only T09's 10 questions have a temporal join, and the
other 48 have none.

## Dev templates (few-shot only)

Dev questions are the only source of few-shot examples (D20). A dev template may not share a
**relationship path** with a final test template: no run of 3 consecutive hops (relationship type,
direction and end labels, read on the canonical Cypher's pattern) may appear in both. Three is D25's
minimum, so no dev example shows a whole test-sized traversal. This is checked on the gold side's
declared hops and on hops parsed from the Cypher (`tests/test_suite.py`).

| id | question | in v1 |
|---|---|---|
| D1 | Which medications were prescribed at the last encounter before {date}? | yes |
| D2 | Which conditions were recorded during "{encounter_type}" encounters? | yes (it shares the run Concept ← Encounter ← Condition → Concept with T08, which is not in v1) |
| D3 | Which vaccines were given at encounters with "{organization}"? | no: the graph has no organization names (provider names were dropped from the plan), so no system could resolve the parameter |
| D4 | Which care plans were started during "{encounter_type}" encounters? | yes, replaces D3 |
| D5, D6 | vaccines / procedures at the last encounter before {date} | not needed |

Dev questions (10 per template) share no (patient, parameters) pair with a test question.

## Oracles and what agreement means

`medigraph eval run --system oracle-python` answers each question in Python over the graph, and
`--system oracle-cypher` runs the canonical Cypher on the graph loaded into Neo4j. Like every system,
each oracle sees only the question text and the patient id: it recognises the template from the
wording, resolves the quoted displays to Concept nodes, and answers from the graph. Agreement with gold
is a **graph construction check, not question answering**: it shows that two implementations by one
author agree (D13), not that either is right. Results and the record of disagreements are in
[eval-disagreements.md](eval-disagreements.md).

## Suite v2: the note questions

Suite v2 asks about the facts medigraph injected into its own synthetic notes (M5,
[notes.md](notes.md)): facts that exist only in note text, whose seeds are gold. It was built after M5
with the rules of suite v1 and frozen by `data/eval/SUITE_v2.lock` before any LLM was asked a v2
question. Gold comes from the seeds (`data/eval/gold/notes_seeds.jsonl`, checked against the raw note
bundles, eval-spec N2) plus the raw encounters, conditions and DocumentReferences; it never runs the
extractor and never reads the graph (a test checks that building v2 loads neither).

- **10 test questions**, all from **R7**, **all 10 discriminative**, over 7 patients:
  [`data/eval/questions_v2.jsonl`](../data/eval/questions_v2.jsonl) and
  [`data/eval/gold/gold_answers_v2.jsonl`](../data/eval/gold/gold_answers_v2.jsonl). There are no v2 dev
  questions: the few-shot examples are suite v1's, frozen in `PROMPTS.lock`. They are disjoint from v2
  by (patient, parameters) pair, not by patient: `dev-D2-06`'s patient is the subject of `v2-004` and
  `v2-005`, and its excerpt shows the 2022-04-12 "Acute viral pharyngitis" encounter whose note holds
  `v2-004`'s gold fact. The excerpt has no note text and no gold or shortcut code of either question
  ([runs.md](runs.md) "Few-shot overlap with suite v2" gives the scores with and without `v2-004`).
- The plan's target was **20 questions from T05 and T10. It was missed**: both failed the 50%
  discriminative rule (see "Selection, v2"). T05 was replaced by the note reserve R7; T10 was dropped.
- **v2 has no temporal join**: R7 has 3 traversals and none. T10 and R8, the note templates with one,
  failed selection.
- The closest shortcut scores a mean set-F1 of 0.693 on the 10 questions (lowest 0.667, highest 0.800).
- **Combined floor.** The plan asks for at least 50 discriminative questions in v1 and at least 62 over
  v1 and v2 together. v1 has 58 and v2 has 10, so **68: met**.

### Rules for the note questions

These add to the common rules above.

- **Medigraph-injected notes** are the `DocumentReference`s tagged `injected-note-fact` (eval-spec N1).
  In the graph they are the `Note` nodes with that tag in `tags`; Synthea's own notes never count.
- **"Documented as present"** means a seed with assertion `present` in one of those notes;
  **"explicitly denied"** means a seed with assertion `negated`. In the graph: the Concept that a
  `Mention` in such a note `REFERS_TO`, with that edge's `negated` false or true (eval-spec N8 reads
  negation from that edge). A finding reported in one sentence and denied in another counts as both
  (the trap fixture has one; in the cohort no concept is seeded twice for one patient, N4).
- **"Encounters for X"** uses the "for X" rule above on the encounter's `reasonCode` and
  `reasonReference`. **"Notes written after X was first diagnosed"** compares the note's `date` (S16)
  with the first diagnosis (S19), strictly.
- **Answers** are the concepts of the injected facts (`system_uri|code` from the vocabulary, D18): 20
  symptoms (SNOMED CT findings) and 7 over-the-counter medications (RxNorm). A medication is reported
  ("Takes X at home.", "Reports using X.") or denied ("Not taking X.", "Denies taking X.") like a
  finding, and it is an answer the same way, so the questions ask for "findings or medications"; a
  system that leaves the drugs out misses part of gold. In suite v2, 2 of the 10 questions have a
  medication in their gold answer: v2-001 (its only item) and v2-006 (one of two). The note text holds
  no codes, so a system has to map the words to codes (the graph's extractor does this with its
  lexicon).
- **What the oracles can see.** The oracles answer from the graph, so on note questions they return
  only what the dictionary extractor found. A fact written in a held-out form (lay term, abbreviation,
  misspelling, brand name) has no `Mention` by design (D17), so the oracles miss it and agreement with
  gold is below 1 for that reason alone (see "Oracles on suite v2").

### Note templates

| id | note question (the patient is given separately) | traversals | temporal joins | steps | in v2 |
|---|---|---|---|---|---|
| T05 | Which findings or medications were documented as present in medigraph-injected notes at encounters for "{reason}"? | 3 | 0 | 3 | no: discriminative rate 0.397 |
| T10 | Which findings or medications were explicitly denied in medigraph-injected notes written after "{condition}" was first diagnosed? | 2 | 1 | 3 | no: discriminative rate 0.133 |
| R7 | Which findings or medications were explicitly denied in medigraph-injected notes at encounters for "{reason}"? | 3 | 0 | 3 | **yes** (10), replaces T05 |
| R8 | Which findings or medications were documented as present in medigraph-injected notes written after "{condition}" was first diagnosed? | 2 | 1 | 3 | no: discriminative rate 0.291 |

- **T05.** Encounters whose stated reason is the code (as T01); the injected notes DURING them; their
  present findings. Shortcuts: every present finding in any of the patient's injected notes
  (`all_affirmed_findings`, the plan's); every finding in those notes, denied ones included
  (`ignore_assertion`).
- **T10.** The first diagnosis of the condition; the injected notes written strictly after it; their
  denied findings. Shortcuts: every denied finding in any injected note (`all_denied_findings`, the
  plan's, D26's "drop the time filter"); every finding in those notes, present ones included
  (`ignore_assertion`).
- **R7** is T05's anchor with T10's assertion (denied findings at encounters for the reason), with
  shortcuts `all_denied_findings` and `ignore_assertion`. **R8** is T10's anchor with T05's assertion
  (present findings in notes written after the first diagnosis), with shortcuts
  `all_affirmed_findings` (drop the time filter) and `ignore_assertion`.

D26's second kind, "the encounter's time instead of the event's own time", is not declared for T10 or
R8: the injector dates each note at its encounter's start (N1), so it would equal gold on every
candidate. T05 and R7 have no time filter.

### Selection, v2

All counts are from raw FHIR plus the seeds only (`data/eval/selection_v2.json`). The rules are suite
v1's: a candidate has a gold answer of 1 to 15 codes and quotable displays; a template is replaced by
the next unused reserve that passes when it fails D25, has fewer than 20 candidates or a discriminative
rate under 50%; `random.Random(1602)`, discriminative candidates first, at most 2 questions per
(template, patient). The cap of 6 questions per patient is counted **over v1 and v2 together** (three
patients already had 6 in v1), and no question may share a (patient, parameters) pair with a v1 dev
question. `max_per_patient_with_v1` in the selection file is the largest v1-plus-v2 count among the
patients v2 chose (patients only in v1 are left out, so it shows whether v2's sampling kept the cap): 6,
reached by two of the 7 v2 patients.

| v2 template | candidates | patients | discriminative | rate | decision |
|---|---|---|---|---|---|
| T05 | 58 | 25 | 23 | 0.397 | replaced by R7 (rate under 0.5) |
| T10 | 617 | 25 | 82 | 0.133 | dropped: R8, the only reserve left, failed too |
| R7 | 25 | 16 | 19 | 0.760 | used for T05 |
| R8 | 656 | 25 | 191 | 0.291 | not used: rate under 0.5 |

How often each shortcut gives exactly the gold answer (`shortcut_equals_gold` in the selection file):

| v2 template | first shortcut | second shortcut |
|---|---|---|
| T05 | `all_affirmed_findings`: 0 of 58 | `ignore_assertion`: 35 of 58 |
| T10 | `all_denied_findings`: 535 of 617 | `ignore_assertion`: 7 of 617 |
| R7 | `all_denied_findings`: 6 of 25 | `ignore_assertion`: 2 of 25 |
| R8 | `all_affirmed_findings`: 429 of 656 | `ignore_assertion`: 46 of 656 |

Why the planned templates fail on these notes, which medigraph wrote itself:

- **T05:** the injector gives every reason-encounter note one present fact and negates each other fact
  with probability 0.3 (N4), so most of those notes hold no denied fact, and ignoring negation gives the
  gold answer on 35 of 58 candidates. Those questions do not test negation. With the plan's shortcut
  alone T05 would have passed (it never gives the gold answer); the decision rests on the second
  shortcut, which was declared before any count was computed.
- **T10:** most conditions are first diagnosed before all three of the patient's notes, so dropping the
  time filter gives the gold answer on 535 of 617 candidates (the same failure as T03 and T08 in v1).

**Deviations from the plan, in the order they happened:**

1. Each note template got a second, template-specific shortcut, `ignore_assertion`, so that it has two
   like every v1 template (the plan's table lists one per note template). It was chosen because
   negation is the one thing note questions add, and declared before any v2 count was computed.
2. T05 and T10 failed, and the plan names no note reserves. Following suite v1's precedent (R4 to R6,
   written when the plan's reserves ran out), two note reserves were written **after** T05 and T10
   failed and **before** their own counts were computed: the other two cells of T05's and T10's
   anchor-by-assertion grid, with the same kinds of shortcut. Their outcome was predictable from the
   injector's design, and a reader should know that: every note the injector placed at a reason
   encounter holds a present fact, so ignoring negation rarely gives R7's gold answer (2 of 25
   candidates), and dropping the time filter was bound to fail R8 for the same reason as T10 (it gives
   R8's gold answer on 429 of 656). R7 passed and replaced T05; R8 failed, so T10 was dropped.
3. Suite v2 has 10 questions from one template instead of 20 from two.

The step parser (`medigraph.eval.multihop`) had a bug that the note Cypher exposed: it removed `//`
comments before string literals, so the `https://` in the injected-note tag cut off the rest of the
line. It now reads strings and comments in one pass; no v1 count changed
(`tests/test_suite_v2.py::test_step_parser_keeps_a_double_slash_inside_a_string`).

### How close the shortcuts come, v2

| v2 template | questions | mean best-shortcut F1 | lowest | highest | questions at 0.75 or above |
|---|---|---|---|---|---|
| R7 | 10 | 0.693 | 0.667 | 0.800 | 2 |

### Oracles on suite v2

On the graph built with the injected notes (`medigraph build data/cohort data/cohort/notes`,
`graph_sha256` `922512214d81…`), the Python oracle and the canonical Cypher give the same answer on
all 10 questions, and on every candidate of T05, T10, R7 and R8. Against gold they score macro F1
0.867, 8 of 10 questions exact: they found 10 of the 12 gold items and named nothing else. The 2
missed items are facts written in held-out forms ("tummy ache", "whistling breath"), which the
extractor's lexicon leaves out by design (D17); on every candidate of the four note templates the
oracles' answer is exactly gold minus such items. This is a check of the graph and its note
extraction on templated synthetic text, not question answering. Details and the first comparison are in
[eval-disagreements.md](eval-disagreements.md).

### What the frozen prompts mean for v2

`PROMPTS.lock` was frozen for suite v1 and was not changed for v2. Two of its instructions do not fit
note questions, which matters when the LLM systems run v2:

- the NL→Cypher prompt tells the model to end every query with the answer record's
  `CODED_AS {primary: true}` concept, but a note finding is a `Mention` whose concept is reached by
  `REFERS_TO` (the schema block, built from the graph, does list `Mention`, `MENTIONED_IN` and
  `REFERS_TO`);
- the baselines' prompt asks for codes "written exactly as they appear in the record", but injected note
  text holds no codes, so the RAG and long-context baselines can answer a v2 question only with codes
  they recall.

The v2 runs were made with these frozen prompts, and all three LLM systems score 0.000 on v2
([runs.md](runs.md)). Two labelled post-hoc measures were added after those runs: a check of the joins
in the committed Cypher queries, and the two baselines asked for concept names (a separate prompt file
and lock) and scored by name ([runs.md](runs.md#post-hoc-measures-added-after-the-test-split-runs)).
Neither changes a suite file or an existing lock.

## Files, lock and regeneration

```bash
uv run medigraph gold --cohort data/cohort --out data/eval --suite v1   # questions, gold, dev, lock
uv run medigraph eval run --system oracle-python --graph out/cohort.json --out results/oracle-python-v1
uv run medigraph eval run --system oracle-cypher --out results/oracle-cypher-v1   # after neo4j load
uv run medigraph eval report --readme README.md
uv run medigraph eval explain v1-001

# suite v2 (the note questions): notes and seeds are found next to the cohort folder
uv run medigraph gold --cohort data/cohort --out data/eval --suite v2
uv run medigraph build data/cohort data/cohort/notes -o out/cohort_notes.json
uv run medigraph eval run --system oracle-python --suite v2 --graph out/cohort_notes.json \
  --out results/oracle-python-v2
uv run medigraph neo4j load out/cohort_notes.json --wipe
uv run medigraph eval run --system oracle-cypher --suite v2 --out results/oracle-cypher-v2
uv run medigraph eval explain v2-001 --suite v2
```

`medigraph eval run --suite v2` builds or renders from `data/cohort data/cohort/notes` unless `--cohort`
says otherwise, and stops before the first question when its graph, its Neo4j database or its rendered
records hold no injected note. `scripts/run_llm_suite.sh --suite v2` runs the three LLM systems on v2
the same way (the notes graph loaded into Neo4j with `--wipe` for NL→Cypher), writing
`results/<system>-v2/`.

`SUITE_v2.lock` holds the sha256 of each v2 suite file (what `medigraph eval` checks), of the cohort
manifest, of the seeds file, of the injected-note bundles (canonical JSON) and of `SUITE_v1.lock`, since
v2 shares the per-patient cap with v1. Building v2 rebuilds v1 in memory and writes no v1 file: every
v1 file is byte for byte as frozen in M6a.

`SUITE_v1.lock` holds the sha256 of each suite file and of the cohort manifest. It holds no hash of the
gold code: an edit to `src/medigraph/gold/` that leaves the questions and answers the same (a comment, a
template for suite v2) must not change a frozen lock. The commit that froze the suite records the code
(D21). `medigraph gold` reads the manifest from `MANIFEST.cohort.json` next to the cohort folder
(`data/MANIFEST.cohort.json` for `--cohort data/cohort`) or from `--manifest`, and stops when it is
missing; only `--no-manifest` writes `cohort_manifest_sha256: null`. `medigraph eval run` and `score`
refuse to work when a suite file's hash differs; a test regenerates every file and compares it byte for
byte.
