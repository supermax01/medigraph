# Question suite (evaluation data)

**Everything here is synthetic: the questions are generated from the 25-patient Synthea cohort in
[`../cohort/`](../cohort/README.md), which describes made-up people, not real ones.** Nothing here is
clinically validated.

The suite v1 files in the table below are written by
`medigraph gold --cohort data/cohort --out data/eval --suite v1` from raw FHIR only (the gold code never
reads the graph). [docs/questions.md](../../docs/questions.md) gives each template's meaning, its step
count and how the suite was chosen.

| file | what it holds | given to systems? |
|---|---|---|
| `questions_v1.jsonl` | the 58 test questions of suite v1: id, template, patient, text, parameters, step count. No answers | only `text` and `patient`, one question at a time |
| `gold/gold_answers_v1.jsonl` | gold answer, evidence ids, shortcut answers and the discriminative flag per question | never |
| `dev_questions_v1.jsonl`, `dev_answers_v1.jsonl` | 30 dev questions (templates D1, D2, D4) with answers: the only source of few-shot examples | the 4 few-shot examples, the same for every system |
| `coding_map_v1.json` | how scoring reads secondary codings (D9): every coding of the evidence resources that have more than one (`by_resource`), and a global secondary-to-primary map | no (scoring only) |
| `selection_v1.json` | per-template feasibility and discriminative counts, every template replacement with its reason, and how close the best shortcut comes to gold (`best_shortcut_f1`) | no |
| `SUITE_v1.lock` | sha256 of each file above and of the cohort manifest (not of the code: the freeze commit records that) | no |

`medigraph eval run` and `medigraph eval score` refuse to run when a locked file's hash differs.

## Note seeds (M5), not part of suite v1

`gold/notes_seeds.jsonl` holds the facts injected into the synthetic notes of
[`../cohort/notes/`](../cohort/notes/README.md): concept, exact span, assertion and surface-form bucket,
one row per fact. It is written by `medigraph notes inject --cohort data/cohort` together with those
notes, not by `medigraph gold`, and no system is ever given it. It is **not covered by
`SUITE_v1.lock`**: editing it trips no lock check. A test regenerates the notes and the seeds and checks
both are byte-identical to the committed files (`tests/test_notes_injector.py`).
