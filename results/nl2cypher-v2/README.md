# nl2cypher-v2: nl2cypher on suite v2 (test split)

All data is synthetic (Synthea, plus notes medigraph wrote itself); nothing here is clinically validated.

Model: `qwen3:30b-a3b-instruct-2507-q4_K_M` (digest `19e422b0231392335cfc49cfd172de7034bb1aeabb08aa307cce745c60b272fe`). One run of one local model, `qwen3:30b-a3b-instruct-2507-q4_K_M` (4-bit quantised, as its tag says), through Ollama at temperature 0, seed 16; the proposal's targets did not assume a local model.

- `config.json`: the system, the suite lock hashes it ran against, and the graph's sha256.
- `predictions.jsonl`: one row per question: the raw answer items, any error, seconds; for LLM systems also what each attempt did, the model digest and the lock hashes.
- `metrics.json` and `TABLE1.md`: scores; `medigraph eval score results/nl2cypher-v2` recomputes them.
- `llm_cache.jsonl`: every model reply, keyed by sha256 of the backend, model, digest, options and prompt (long prompts are stored as hashes only). `MEDIGRAPH_LLM=replay:results/nl2cypher-v2` re-runs the system from it without the model.
