# Table 1: nl2cypher on suite v1 (test split)

All data is synthetic (Synthea); nothing here is clinically validated.

Graph sha256: `728dc7dc31337acf94c856deb6bc9604fa2c94318c15cc93ee75d3b09c597ff1`.

| metric | value | 95% CI, cluster bootstrap by patient | 95% CI, iid | n | target | met |
|---|---|---|---|---|---|---|
| Multi-hop F1, discriminative questions (headline) | 0.170 | 0.069 to 0.264 | 0.081 to 0.269 | 58 (16 patients) | ≥ 0.75 | not met |
| Multi-hop F1, all questions | 0.170 | 0.069 to 0.264 | 0.081 to 0.269 | 58 (16 patients) | | |
| Micro F1, all questions | 0.133 | | | 58 | | |
| Exact-match rate | 0.155 | | | 58 | | |
| Empty answers / errors / unanswered | 47 / 0 / 0 | | | 58 | | |
| Cypher hallucination rate, first attempt | 0.000 (0 of 58) | | | 58 | ≤ 0.05 | met |
| Cypher hallucination rate among the first-attempt queries written | 0.000 (0 of 58) | | | 58 | | |
| No query produced, first attempt (shown next to the hallucination rate) | 0.000 (0 of 58) | | | 58 | | |
| Strict per-label hallucination rate, first attempt (checker only) | 0.017 | | | 58 | | |
| First attempt: write rejected / syntax error / runtime error (incl. timeouts) / empty result | 0.000 / 0.103 / 0.000 / 0.741 | | | 58 | | |
| After one repair round: hallucination rate / no query (6 repairs) | 0.000 / 0.000 | | | 58 | | |
| Macro F1 from first-attempt queries only, discriminative / all | 0.155 / 0.155 | | | 58 | | |
| Checker coverage (property references checked) | 1.000 | | | 448 | | |
| EXPLAIN agreement (labels, types, global property keys) | 1.000 (55 of 55; checker only 0, EXPLAIN only 0) | | | 55 | | |
| Reference, not a system: best shortcut per question, discriminative / all questions | 0.549 / 0.549 | | | 58 | | |

Per template (indicative; 10 or fewer questions each). The best-shortcut column is the mean, over the template's questions, of the highest F1 any shortcut answer scores against gold: discriminative only means no shortcut equals gold.

| template | n | macro F1 | best shortcut F1 (reference) |
|---|---|---|---|
| R1 | 10 | 0.000 | 0.180 |
| R3 | 10 | 0.000 | 0.923 |
| R4 | 10 | 0.000 | 0.459 |
| T04 | 8 | 0.000 | 0.757 |
| T07 | 10 | 0.900 | 0.351 |
| T09 | 10 | 0.085 | 0.664 |

Model: `qwen3:30b-a3b-instruct-2507-q4_K_M` (backend ollama, digest `19e422b0231392335cfc49cfd172de7034bb1aeabb08aa307cce745c60b272fe`, Ollama 0.40.17), num_ctx 16384, num_predict 512; PROMPTS.lock sha256 `e39d5932847dcaac553631d03457c8c4882e11f20529b26f022fad30052dc6e7`. One run of one local model, `qwen3:30b-a3b-instruct-2507-q4_K_M` (4-bit quantised, as its tag says), through Ollama at temperature 0, seed 16; the proposal's targets did not assume a local model.

Answer items that could not be read (each distinct one counted as a false positive): 0. Secondary codings counted as the gold item or primary coding they belong to: 0.
