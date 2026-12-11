# Post-hoc scoring data (added 2026-12-11, after the frozen test-split runs)

**Synthetic: built from the made-up Synthea cohort in [`../../cohort/`](../../cohort/README.md) and
the notes medigraph wrote itself; not real people, not clinically validated.**

`names_v2.json` is the table the post-hoc name scoring of suite v2 uses
([docs/runs.md](../../../docs/runs.md#post-hoc-measures-added-after-the-test-split-runs)). For each of
the 8 concepts in suite v2's gold answers it lists:

- `vocab_display`: the concept's display in the injector's vocabulary
  (`src/medigraph/synth/note_vocab.tsv`, exactly as Synthea writes it);
- `surfaces`: every surface form of the concept in that vocabulary, by bucket (`display`, `synonym`,
  `held_out`). All buckets count, held-out forms included, because the note text uses them;
- `cohort_displays`: every display the concept's code has in the raw cohort FHIR (`data/cohort`), if
  the code appears there at all.

`index` maps each of those names, normalised (case-folded; every run of characters that are not letters
or digits made one space; trimmed), to its concept. No name maps to two concepts. A system's answer name
counts as a gold concept only through this index; any other name is a false positive.

It is built by `medigraph eval posthoc names-table` (`src/medigraph/gold/names.py`) from
`gold/gold_answers_v2.jsonl`, the vocabulary and the raw cohort only, never from the graph or the note
extractor's lexicon, and a test checks that it is fresh. No system is given this folder. The frozen
suite files and `SUITE_v1.lock` / `SUITE_v2.lock` are unchanged; this file is not covered by either
lock, but by its own `NAMES_v2.lock`.

**When it was fixed.** The table was written before the post-hoc model calls on 2026-12-11 (its file
time is 09:40; the first `rag-names` call was at 09:41), but its sha256 was not recorded then: the
`config.json` of `results/rag-v2-names` and `results/longctx-v2-names` does not hold it, and it first
appears in their `metrics.json`, written when they were scored after the runs. `NAMES_v2.lock` (the
table's sha256) was added later that day, after the runs' outputs had been seen. From then on scoring
refuses a names run when the table differs from the lock; a names run records the table's sha256 when
it starts (`posthoc.names_table_sha256` in its `config.json`), and scoring also refuses it when the
table differs from that record. For the two runs above, the lock fixes the table from the time it was
written; it cannot show that the table did not change between the runs and the lock.
`medigraph eval posthoc names-table --lock` rewrites the lock; a changed table is a new post-hoc
deviation.
