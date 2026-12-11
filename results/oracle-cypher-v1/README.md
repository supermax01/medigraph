# oracle-cypher-v1: oracle-cypher on suite v1 (test split)

All data is synthetic (Synthea); nothing here is clinically validated.

This is an oracle run: a graph construction check, not question answering. The oracle reads the question text, resolves the quoted displays in the graph and answers from the graph; agreement with gold (computed from the raw FHIR by separate code by the same author) shows that two implementations agree, not that either is right.

- `config.json`: the system, the suite lock hashes it ran against, and the graph's sha256.
- `predictions.jsonl`: one row per question: the raw answer items, any error, seconds.
- `metrics.json` and `TABLE1.md`: scores; `medigraph eval score results/oracle-cypher-v1` recomputes them.
