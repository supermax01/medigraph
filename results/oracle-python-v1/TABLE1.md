# Table 1: oracle-python on suite v1 (test split)

All data is synthetic (Synthea); nothing here is clinically validated. This is an oracle run: a graph construction check, not question answering. It shows that the graph gives the same answers as gold, a separate reading of the raw FHIR by the same author.

Graph sha256: `728dc7dc31337acf94c856deb6bc9604fa2c94318c15cc93ee75d3b09c597ff1`.

| metric | value | 95% CI, cluster bootstrap by patient | 95% CI, iid | n | target | met |
|---|---|---|---|---|---|---|
| Multi-hop F1, discriminative questions (headline) | 1.000 | 1.000 to 1.000 | 1.000 to 1.000 | 58 (16 patients) | none (graph construction check) | n/a |
| Multi-hop F1, all questions | 1.000 | 1.000 to 1.000 | 1.000 to 1.000 | 58 (16 patients) | | |
| Micro F1, all questions | 1.000 | | | 58 | | |
| Exact-match rate | 1.000 | | | 58 | | |
| Empty answers / errors / unanswered | 0 / 0 / 0 | | | 58 | | |
| Reference, not a system: best shortcut per question, discriminative / all questions | 0.549 / 0.549 | | | 58 | | |

Per template (indicative; 10 or fewer questions each). The best-shortcut column is the mean, over the template's questions, of the highest F1 any shortcut answer scores against gold: discriminative only means no shortcut equals gold.

| template | n | macro F1 | best shortcut F1 (reference) |
|---|---|---|---|
| R1 | 10 | 1.000 | 0.180 |
| R3 | 10 | 1.000 | 0.923 |
| R4 | 10 | 1.000 | 0.459 |
| T04 | 8 | 1.000 | 0.757 |
| T07 | 10 | 1.000 | 0.351 |
| T09 | 10 | 1.000 | 0.664 |

Answer items that could not be read (each distinct one counted as a false positive): 0. Secondary codings counted as the gold item or primary coding they belong to: 3.
