# Notes: injected note-only facts and the open extractor (M5)

**Everything here is synthetic.** The cohort is made-up Synthea patients, and the notes described below
were written by medigraph itself from fixed templates. Nothing here is clinically validated, and the note
metrics say nothing about how the extractor would do on real clinical notes.

Synthea's own notes are template text built from the same structured record, so they hold no fact the
record lacks. To test note extraction at all, medigraph injects notes whose facts exist only in the note
text, keeps the facts (the *seeds*) apart as gold, and scores an open extractor against them. The rules
both sides follow are N1-N8 in [eval-spec.md](eval-spec.md#7-note-facts-m5).

## Vocabulary

[`src/medigraph/synth/note_vocab.tsv`](../src/medigraph/synth/note_vocab.tsv): one row per surface form,
with its concept, code, display, bucket and source.

| group | concepts | where the codes come from |
|---|---:|---|
| symptom (SNOMED CT findings) | 20 | Synthea v4.0.0 module JSON (`covid19/symptoms.json`, the allergy modules, `congestive_heart_failure.json`, `cerebral_palsy.json`) |
| otc_medication (RxNorm) | 7 | Synthea v4.0.0 module JSON (`medications/otc_antihistamine.json`, `medications/otc_pain_reliever.json`) |
| family_history | 0 | none: neither the cohort FHIR nor Synthea's module JSON has a family-history code |

- **No code was typed from memory (D18).** Every code and display appears in the named module file inside
  the checked Synthea jar; a local test reads the jar to confirm it (CI has no jar, so there it is
  skipped). Some of the codes also occur in the cohort FHIR. The note type, LOINC `70006-2` "Medication
  management note", also comes from the module JSON (`heart/acs_discharge_meds.json`) and occurs nowhere in
  the cohort; it was the closest note-type code found there.
- **"OTC supplements" became OTC medications.** The plan asked for over-the-counter supplements, but
  Synthea's module JSON has no supplement codes, so the group uses the products of Synthea's OTC
  antihistamine and pain-reliever modules.
- **Family history has no concepts.** D16 makes family history its own SNOMED concept, and D18 allows only
  codes already in the cohort or Synthea's modules; there is none, so the group is empty and the total
  is 27 concepts (at least 20 were required).
- **Surface forms.** Each concept has 3-5 forms, 87 in all: 27 `display` (the display itself, SNOMED
  semantic tag removed), 32 `synonym` (hand-written) and 28 `held_out` (32%): lay terms ("worn out",
  "tummy ache"), abbreviations ("SOB", "HA"), misspellings ("nausia", "diarhea") and brand names
  ("Advil", "Claritin"). Held-out forms are kept out of the extractor's lexicon on purpose (D17).

## Injector

`medigraph notes inject --cohort data/cohort` ([`src/medigraph/synth/notes.py`](../src/medigraph/synth/notes.py))
writes `data/cohort/notes/<Patient.id>.json` and `data/eval/gold/notes_seeds.jsonl`. It uses only
`random.Random(1601)` and `uuid5` ids, and a test checks that a rerun gives byte-identical files. Only
that exact run writes the committed seeds file; any other run (a scratch `--out`, part of the cohort)
must name its own `--seeds`, and a `--cohort` that is not one folder needs `--out`.

- Per patient, 3 notes: 2 at encounters with a stated reason (for question template T05) and 1 at an
  encounter strictly after the first onset of one of the patient's conditions (for T10). The files do
  not say which note is which; the injector returns that plan in memory (purpose, and for the T10 note
  the condition and its first onset), and a test checks each T10 note against the raw FHIR.
- Each note has 2 or 3 facts, each from a concept that patient's structured record lacks (checked against
  every coding in the raw bundle), with a surface form drawn uniformly from the concept's forms.
- About 30% of facts are negated (53 of 179 here, 30%). Facts sit in fixed frames: "Reports X.",
  "Complains of X.", "Positive for X.", "Takes X at home.", "Reports using X." (present); "Denies X.",
  "No X.", "X was ruled out.", "Denies taking X.", "Not taking X." (negated); and "X, but no Y."
  (X present, Y negated).
- Around the facts: a fixed header line ("SYNTHETIC NOTE: made-up test text ...") and filler sentences
  from a fixed list. A test checks that the header, the filler and the frames give zero lexicon hits.
- The result: 75 notes for 25 patients, 179 facts: 52 display, 68 synonym and 59 held-out forms.
- Suite v2 (M6b) uses neither T05 nor T10 in the end: on these notes both failed the selection rules,
  partly because of the design above. For T05, most reason-encounter note sets hold no denied fact: on
  35 of the 58 T05 candidates they hold none, so ignoring negation gives the gold answer (the other 23
  do hold one). Its 10 questions come from the note reserve R7
  ([questions.md](questions.md#suite-v2-the-note-questions)).

## Extractor

[`src/medigraph/notes/`](../src/medigraph/notes/) is system side. It never imports the injector or the
gold code and never names a gold file (tests check both).

- **`DictNegExExtractor` ("dict-negex-v1"):** longest case-insensitive whole-word match over
  [`lexicon.tsv`](../src/medigraph/notes/lexicon.tsv), then NegEx-style negation rules written from the
  description in Chapman et al. (2001) with our own short trigger lists: pre-triggers ("no", "denies",
  "without", ...) within 5 words before a concept, post-triggers ("ruled out", "unlikely", ...) within 3
  words after it, pseudo-triggers ("no increase", "not only", "rule out", ...) that negate nothing, and
  terminators ("but", "however", ...) and sentence ends that stop the scope. Assertion is present or
  negated only (D16).
- **The lexicon reads the injector's vocabulary file.** `medigraph notes lexicon --cohort data/cohort`
  builds it from (1) the displays of the cohort's conditions, allergies and medications (primary coding,
  SNOMED semantic tag removed) and (2) the `display` and `synonym` forms of `note_vocab.tsv`, leaving out
  every `held_out` form: 313 terms (254 from the cohort only, 48 from the vocabulary only, 11 from both).
  Because part of the lexicon is the generator's own word list, detection on the injected notes is a
  design check, not a measure of the extractor. A test recomputes the lexicon and checks that it equals
  the committed file and holds no held-out form.
- **Mentions in the graph:** `add_mentions` adds `Mention/<note id>#<start>-<end>` nodes with `text`,
  `start`, `end`, `negated` and `extractor`, and `MENTIONED_IN` (to the Note) and `REFERS_TO` (to the
  Concept, also carrying `negated`) edges of kind `extracted`, whose provenance source is the note span.
  A negated mention never becomes a positive fact: extraction adds no patient-level or event-level edge.
  Hits on one span (only an adapter gives them; the dictionary's matches never overlap) share one
  Mention: a repeated concept is kept once, each other concept gets its own `REFERS_TO` edge, and hits
  that disagree on negation are refused.
- **Only injected notes by default.** Notes tagged `injected-note-fact` are extracted; Synthea's 1,470
  template notes are counted only. `medigraph build ... --extract-synthea-notes` turns them on.
- **`--extractor {dict,medcat,none}`** on `medigraph build` (default `dict`). `medcat` wraps a MedCAT v2
  `CAT` object ([`medcat_adapter.py`](../src/medigraph/notes/medcat_adapter.py), D19): it is not run
  against a real model pack and needs your own licence; MedCAT is not a declared extra, and the adapter is
  tested with a fake `CAT` object only. `none` extracts nothing.
- **What the graph records.** When the input holds injected notes (or `--extract-synthea-notes` is
  given), the counts go into `meta.notes`. A build without injected notes records nothing, so
  `medigraph build data/cohort` gives exactly the graph it gave before M5 (`graph_sha256`
  `728dc7dc…`, the graph every committed suite v1 result was run on). The graph with notes is built with
  `medigraph build data/cohort data/cohort/notes -o out/cohort_notes.json` and has its own hash
  (`922512214d81…`), recorded with the note metrics.

## Results (templated synthetic text; largely set by design)

From `results/structural/metrics.json` (`notes`), on the graph built with the injected notes:

| metric | value | label |
|---|---|---|
| note-only detection, present seeds | 85 of 126 (0.675): display 40 of 40, synonym 45 of 45, held-out 0 of 41 | design check: on templated text the overall value roughly equals the share of non-held-out forms (here 0.675); a present seed also matched by a negated mention is a miss |
| detection of negated seeds | 35 of 53 (0.660): display 12 of 12, synonym 23 of 23, held-out 0 of 18 | a mention found, whatever its negation flag |
| negation accuracy | 35 of 35 (1.0) | `negated = true` among the detected negated seeds; a missed concept is not counted as correct; 1 by construction, because every fixed negated sentence frame is tested to read as negated with each display and synonym form |
| mention precision on injected notes | 120 of 120 (1.0); also 120 of 120 with the assertion | near 1 by construction, because filler is tested to give no hits; the first figure ignores the negation flag, the second needs it to match |

Read these as checks that the pieces fit together, not as performance: the extractor finds every form
its lexicon was given and none it was not, and the fixed frames are ones its negation rules handle. On
real notes, with free wording, misspellings, lists, hypotheticals and family history, all four numbers
would be lower, by an amount these runs cannot tell. Precision on Synthea's own notes was not measured.
