# Table 1: oracle-python on suite v2 (test split)

All data is synthetic (Synthea, plus notes medigraph wrote itself); nothing here is clinically validated. This is an oracle run: a graph construction check, not question answering. On this suite gold is computed by separate code by the same author from medigraph's injected-note seeds plus the raw FHIR; it never runs the note extractor. The oracle can only return what the extractor found, and the extractor misses facts written in held-out forms by design (D17). It does not give gold's answer on every question: below F1 1.0 here are v2-003, v2-008 (docs/eval-disagreements.md explains each miss).

Graph sha256: `922512214d81cc997e54d1215ab75d848ef0f67a68b9386091c5b3be2adf59d7`.

| metric | value | 95% CI, cluster bootstrap by patient | 95% CI, iid | n | target | met |
|---|---|---|---|---|---|---|
| Multi-hop F1, discriminative questions (headline) | 0.867 | 0.625 to 1.000 | 0.667 to 1.000 | 10 (7 patients) | none (graph construction check) | n/a |
| Multi-hop F1, all questions | 0.867 | 0.625 to 1.000 | 0.667 to 1.000 | 10 (7 patients) | | |
| Micro F1, all questions | 0.909 | | | 10 | | |
| Exact-match rate | 0.800 | | | 10 | | |
| Empty answers / errors / unanswered | 1 / 0 / 0 | | | 10 | | |
| Reference, not a system: best shortcut per question, discriminative / all questions | 0.693 / 0.693 | | | 10 | | |

Per template (indicative; 10 or fewer questions each). The best-shortcut column is the mean, over the template's questions, of the highest F1 any shortcut answer scores against gold: discriminative only means no shortcut equals gold.

| template | n | macro F1 | best shortcut F1 (reference) |
|---|---|---|---|
| R7 | 10 | 0.867 | 0.693 |

Answer items that could not be read (each distinct one counted as a false positive): 0. Secondary codings counted as the gold item or primary coding they belong to: 0.
