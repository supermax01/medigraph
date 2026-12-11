# longctx-v2-names: longctx-names on suite v2 (test split)

All data is synthetic (Synthea, plus notes medigraph wrote itself); nothing here is clinically validated.

**Post-hoc run, added 2026-12-11 after the frozen test-split runs; not one of the frozen results.** Why: suite v2 answers are scored as codes, but the injected notes the baselines read carry no codes, so the frozen long-context run could score only by recalling exact SNOMED CT / RxNorm codes. This run is the frozen `longctx` baseline (same model, options, render, retrieval or truncation, and parser) with a post-hoc answer prompt that asks for concept names (`src/medigraph/prompts/posthoc/`, frozen in `PROMPTS_posthoc.lock` before its model calls). A name counts as a gold concept when, ignoring case, spacing and punctuation, it equals the concept's display, one of its surface forms in `src/medigraph/synth/note_vocab.tsv` (held-out forms included) or a display its code has in the raw cohort FHIR (`data/eval/posthoc/names_v2.json`); any other name is a false positive. The frozen code-scored run of this baseline stays the result of record.

Model: `qwen3:30b-a3b-instruct-2507-q4_K_M` (digest `19e422b0231392335cfc49cfd172de7034bb1aeabb08aa307cce745c60b272fe`). One run of one local model, `qwen3:30b-a3b-instruct-2507-q4_K_M` (4-bit quantised, as its tag says), through Ollama at temperature 0, seed 16; the proposal's targets did not assume a local model.

- `config.json`: the system, the suite lock hashes it ran against, and the graph's sha256.
- `predictions.jsonl`: one row per question: the raw answer items, any error, seconds; for LLM systems also what each attempt did, the model digest and the lock hashes.
- `metrics.json` and `TABLE1.md`: scores; `medigraph eval score results/longctx-v2-names` recomputes them.
- `llm_cache.jsonl`: every model reply, keyed by sha256 of the backend, model, digest, options and prompt (long prompts are stored as hashes only). `MEDIGRAPH_LLM=replay:results/longctx-v2-names` re-runs the system from it without the model.
