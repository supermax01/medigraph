# Table 1: longctx on suite v2 (test split)

All data is synthetic (Synthea, plus notes medigraph wrote itself); nothing here is clinically validated.

Graph sha256: `922512214d81cc997e54d1215ab75d848ef0f67a68b9386091c5b3be2adf59d7`.

| metric | value | 95% CI, cluster bootstrap by patient | 95% CI, iid | n | target | met |
|---|---|---|---|---|---|---|
| Multi-hop F1, discriminative questions (headline) | 0.000 | 0.000 to 0.000 | 0.000 to 0.000 | 10 (7 patients) | none (baseline, reported) | n/a |
| Multi-hop F1, all questions | 0.000 | 0.000 to 0.000 | 0.000 to 0.000 | 10 (7 patients) | | |
| Micro F1, all questions | 0.000 | | | 10 | | |
| Exact-match rate | 0.000 | | | 10 | | |
| Empty answers / errors / unanswered | 4 / 0 / 0 | | | 10 | | |
| Unreadable replies / replies cut at num_predict | 0 / 0 | | | 10 | | |
| Prompts whose server token count reached num_ctx (the server may have cut them; counted as truncated) | 0 of 10 | | | 10 | | |
| Prompts denser than the calibrated characters per token (they fit; informational, not truncation) | 0 of 10 | | | 10 | | |
| Prompts truncated (oldest lines dropped), or whose server token count reached num_ctx | 1 of 10 | | | 10 | | |
| Macro F1 on untruncated questions, discriminative / all (failed and unanswered ones score 0: 0) | 0.000 / 0.000 | | | 9 | | |
| Reference, not a system: best shortcut per question, discriminative / all questions | 0.693 / 0.693 | | | 10 | | |

Per template (indicative; 10 or fewer questions each). The best-shortcut column is the mean, over the template's questions, of the highest F1 any shortcut answer scores against gold: discriminative only means no shortcut equals gold.

| template | n | macro F1 | best shortcut F1 (reference) |
|---|---|---|---|
| R7 | 10 | 0.000 | 0.693 |

Model: `qwen3:30b-a3b-instruct-2507-q4_K_M` (backend ollama, digest `19e422b0231392335cfc49cfd172de7034bb1aeabb08aa307cce745c60b272fe`, Ollama 0.40.17), num_ctx 65536, num_predict 256; PROMPTS.lock sha256 `e39d5932847dcaac553631d03457c8c4882e11f20529b26f022fad30052dc6e7`. One run of one local model, `qwen3:30b-a3b-instruct-2507-q4_K_M` (4-bit quantised, as its tag says), through Ollama at temperature 0, seed 16; the proposal's targets did not assume a local model.

Answer items that could not be read (each distinct one counted as a false positive): 0. Secondary codings counted as the gold item or primary coding they belong to: 0.
