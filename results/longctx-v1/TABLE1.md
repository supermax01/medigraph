# Table 1: longctx on suite v1 (test split)

All data is synthetic (Synthea); nothing here is clinically validated.

Graph sha256: `728dc7dc31337acf94c856deb6bc9604fa2c94318c15cc93ee75d3b09c597ff1`.

| metric | value | 95% CI, cluster bootstrap by patient | 95% CI, iid | n | target | met |
|---|---|---|---|---|---|---|
| Multi-hop F1, discriminative questions (headline) | 0.331 | 0.203 to 0.465 | 0.230 to 0.436 | 58 (16 patients) | none (baseline, reported) | n/a |
| Multi-hop F1, all questions | 0.331 | 0.203 to 0.465 | 0.230 to 0.436 | 58 (16 patients) | | |
| Micro F1, all questions | 0.240 | | | 58 | | |
| Exact-match rate | 0.172 | | | 58 | | |
| Empty answers / errors / unanswered | 14 / 0 / 0 | | | 58 | | |
| Unreadable replies / replies cut at num_predict | 6 / 6 | | | 58 | | |
| Prompts whose server token count reached num_ctx (the server may have cut them; counted as truncated) | 0 of 58 | | | 58 | | |
| Prompts denser than the calibrated characters per token (they fit; informational, not truncation) | 14 of 58 | | | 58 | | |
| Prompts truncated (oldest lines dropped), or whose server token count reached num_ctx | 34 of 58 | | | 58 | | |
| Macro F1 on untruncated questions, discriminative / all (failed and unanswered ones score 0: 0) | 0.329 / 0.329 | | | 24 | | |
| Reference, not a system: best shortcut per question, discriminative / all questions | 0.549 / 0.549 | | | 58 | | |

Per template (indicative; 10 or fewer questions each). The best-shortcut column is the mean, over the template's questions, of the highest F1 any shortcut answer scores against gold: discriminative only means no shortcut equals gold.

| template | n | macro F1 | best shortcut F1 (reference) |
|---|---|---|---|
| R1 | 10 | 0.353 | 0.180 |
| R3 | 10 | 0.000 | 0.923 |
| R4 | 10 | 0.721 | 0.459 |
| T04 | 8 | 0.083 | 0.757 |
| T07 | 10 | 0.500 | 0.351 |
| T09 | 10 | 0.280 | 0.664 |

Model: `qwen3:30b-a3b-instruct-2507-q4_K_M` (backend ollama, digest `19e422b0231392335cfc49cfd172de7034bb1aeabb08aa307cce745c60b272fe`, Ollama 0.40.17), num_ctx 65536, num_predict 256; PROMPTS.lock sha256 `e39d5932847dcaac553631d03457c8c4882e11f20529b26f022fad30052dc6e7`. One run of one local model, `qwen3:30b-a3b-instruct-2507-q4_K_M` (4-bit quantised, as its tag says), through Ollama at temperature 0, seed 16; the proposal's targets did not assume a local model.

Answer items that could not be read (each distinct one counted as a false positive): 0. Secondary codings counted as the gold item or primary coding they belong to: 0.
