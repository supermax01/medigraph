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

## Suite v2: the note questions (M6b)

Written by `medigraph gold --cohort data/cohort --out data/eval --suite v2` from raw FHIR plus the note
seeds below (the gold code never runs the extractor and never reads the graph). It asks about the facts
medigraph injected into its own synthetic notes; see
[docs/questions.md](../../docs/questions.md#suite-v2-the-note-questions).

| file | what it holds | given to systems? |
|---|---|---|
| `questions_v2.jsonl` | the 10 test questions of suite v2 (template R7), same fields as v1, `needs_notes: true`. No answers | only `text` and `patient`, one question at a time |
| `gold/gold_answers_v2.jsonl` | gold answer, evidence (the injected note ids), shortcut answers and the discriminative flag | never |
| `coding_map_v2.json` | the coding map for scoring v2 answers, built the same way as v1's | no (scoring only) |
| `selection_v2.json` | per-template counts for T05, T10 and the note reserves R7, R8, how often each shortcut gives the gold answer, every replacement, the caps shared with v1 and the combined discriminative floor | no |
| `SUITE_v2.lock` | sha256 of each v2 file above, of the cohort manifest, of `gold/notes_seeds.jsonl`, of the injected-note bundles and of `SUITE_v1.lock` | no |

There are no v2 dev questions. Building v2 rebuilds v1 in memory and writes no v1 file.

## Note seeds (M5)

`gold/notes_seeds.jsonl` holds the facts injected into the synthetic notes of
[`../cohort/notes/`](../cohort/notes/README.md): concept, exact span, assertion and surface-form bucket,
one row per fact. It is written by `medigraph notes inject --cohort data/cohort` together with those
notes, not by `medigraph gold`, and no system is ever given it. It is **not covered by
`SUITE_v1.lock`**. Suite v2's gold is computed from it, and `SUITE_v2.lock` records its sha256 as an
input (`medigraph eval` checks only the v2 suite files, so editing the seeds trips no lock check). A
test regenerates the notes and the seeds and checks both are byte-identical to the committed files
(`tests/test_notes_injector.py`), and another regenerates suite v2 from them.

## Post-hoc scoring data (added 2026-12-11)

[`posthoc/names_v2.json`](posthoc/README.md) was added after the frozen test-split runs, for a labelled
post-hoc measure: suite v2 answered with concept names and scored by name
([docs/runs.md](../../docs/runs.md#post-hoc-measures-added-after-the-test-split-runs)). It lists the
names each v2 gold concept counts under (its display, every surface form in the injector's vocabulary,
held-out forms included, and its displays in the raw cohort FHIR). It is written by
`medigraph eval posthoc names-table` from the v2 gold answers, the vocabulary and the raw cohort only,
is not covered by `SUITE_v1.lock` or `SUITE_v2.lock` but by its own `posthoc/NAMES_v2.lock` (written
after the post-hoc runs; see [posthoc/README.md](posthoc/README.md)), and no system is ever given it.
No frozen file in this folder was changed.
