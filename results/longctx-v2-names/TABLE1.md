# Table 1: longctx-names on suite v2 (test split)

All data is synthetic (Synthea, plus notes medigraph wrote itself); nothing here is clinically validated.

Graph sha256: `922512214d81cc997e54d1215ab75d848ef0f67a68b9386091c5b3be2adf59d7`.

**Post-hoc run, added 2026-12-11 after the frozen test-split runs; not one of the frozen results.** Why: suite v2 answers are scored as codes, but the injected notes the baselines read carry no codes, so the frozen long-context run could score only by recalling exact SNOMED CT / RxNorm codes. This run is the frozen `longctx` baseline (same model, options, render, retrieval or truncation, and parser) with a post-hoc answer prompt that asks for concept names (`src/medigraph/prompts/posthoc/`, frozen in `PROMPTS_posthoc.lock` before its model calls). A name counts as a gold concept when, ignoring case, spacing and punctuation, it equals the concept's display, one of its surface forms in `src/medigraph/synth/note_vocab.tsv` (held-out forms included) or a display its code has in the raw cohort FHIR (`data/eval/posthoc/names_v2.json`); any other name is a false positive. The frozen code-scored run of this baseline stays the result of record.

| metric | value | 95% CI, cluster bootstrap by patient | 95% CI, iid | n | target | met |
|---|---|---|---|---|---|---|
| Multi-hop F1, discriminative questions (headline) | 0.200 | 0.000 to 0.455 | 0.000 to 0.433 | 10 (7 patients) | none (baseline, reported) | n/a |
| Multi-hop F1, all questions | 0.200 | 0.000 to 0.455 | 0.000 to 0.433 | 10 (7 patients) | | |
| Micro F1, all questions | 0.235 | | | 10 | | |
| Exact-match rate | 0.100 | | | 10 | | |
| Empty answers / errors / unanswered | 2 / 0 / 0 | | | 10 | | |
| Answer names matched to a gold concept / matching none (false positives) | 9 / 13 | | | 10 | | |
| Matched names by where the table has them (a name can be in several) | display 1, held_out 3, synonym 5, vocab_display 1 | | | | | |
| Unreadable replies / replies cut at num_predict | 0 / 0 | | | 10 | | |
| Prompts whose server token count reached num_ctx (the server may have cut them; counted as truncated) | 0 of 10 | | | 10 | | |
| Prompts denser than the calibrated characters per token (they fit; informational, not truncation) | 0 of 10 | | | 10 | | |
| Prompts truncated (oldest lines dropped), or whose server token count reached num_ctx | 1 of 10 | | | 10 | | |
| Macro F1 on untruncated questions, discriminative / all (failed and unanswered ones score 0: 0) | 0.222 / 0.222 | | | 9 | | |
| Reference, not a system: best shortcut per question, discriminative / all questions | 0.693 / 0.693 | | | 10 | | |

Per template (indicative; 10 or fewer questions each). The best-shortcut column is the mean, over the template's questions, of the highest F1 any shortcut answer scores against gold: discriminative only means no shortcut equals gold.

| template | n | macro F1 | best shortcut F1 (reference) |
|---|---|---|---|
| R7 | 10 | 0.200 | 0.693 |

Model: `qwen3:30b-a3b-instruct-2507-q4_K_M` (backend ollama, digest `19e422b0231392335cfc49cfd172de7034bb1aeabb08aa307cce745c60b272fe`, Ollama 0.40.17), num_ctx 65536, num_predict 256; PROMPTS.lock sha256 `e39d5932847dcaac553631d03457c8c4882e11f20529b26f022fad30052dc6e7`. PROMPTS_posthoc.lock sha256 `682b477de7a3cdd9cc1fa36feb811fb4a61c5674dad989a512028463f690fc15`. One run of one local model, `qwen3:30b-a3b-instruct-2507-q4_K_M` (4-bit quantised, as its tag says), through Ollama at temperature 0, seed 16; the proposal's targets did not assume a local model.

Answer names that match no gold concept (each distinct one, after normalisation, counted as a false positive): 13. Name table: `data/eval/posthoc/names_v2.json` (sha256 `5c41fc264d0e1d61a086687d67764a98533857b98b3be2fddddf3b99365066e3`), checked against `data/eval/posthoc/NAMES_v2.lock` when scored; this run did not record the table's sha256 when it started, and the lock was written after it (data/eval/posthoc/README.md).
