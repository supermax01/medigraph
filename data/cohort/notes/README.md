# Injected synthetic notes (M5)

**Synthetic test data, written by medigraph about the made-up Synthea patients in [`../`](../README.md);
not real people, not real clinical notes.** Nothing here is clinically validated.

One FHIR collection Bundle per patient, `<Patient.id>.json`, each holding 3 `DocumentReference` notes:

- 2 at encounters that have a stated reason, and 1 at an encounter strictly after the first onset of one of
  the patient's conditions;
- each note carries 2 or 3 facts (about 30% of them negated) that exist **only in the note text**: every
  fact's code is one that patient's structured record lacks;
- the text is templated: a fixed header line saying it is synthetic, fixed filler sentences, and fixed
  sentence frames such as "Denies X." or "X, but no Y.", filled from `src/medigraph/synth/note_vocab.tsv`;
- each note has `meta.tag` `https://github.com/supermax01/medigraph/synthetic|injected-note-fact`, the
  description `SYNTHETIC injected note-only fact (medigraph)`, the LOINC type `70006-2` (taken from
  Synthea's module JSON and not used anywhere in the cohort), `subject` and `context.encounter`
  references, a `date` equal to the encounter start, and base64 `text/plain` content with no codes in it.

The facts themselves (concept, exact character span, assertion, surface-form bucket) are gold and live
apart from these system inputs, in [`../../eval/gold/notes_seeds.jsonl`](../../eval/gold/README.md).

`medigraph build data/cohort` reads `data/cohort/` non-recursively, so it does **not** read this folder;
pass it explicitly to build the graph with notes:

```bash
uv run medigraph build data/cohort data/cohort/notes -o out/cohort_notes.json
```

Regenerate (deterministic: `random.Random(1601)` and `uuid5` ids; a test checks the files are
byte-identical):

```bash
uv run medigraph notes inject --cohort data/cohort
```

How the facts and the extractor are defined and scored: [docs/notes.md](../../../docs/notes.md) and
[docs/eval-spec.md](../../../docs/eval-spec.md) (section 7).
