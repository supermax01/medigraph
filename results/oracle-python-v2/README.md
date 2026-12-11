# oracle-python-v2: oracle-python on suite v2 (test split)

All data is synthetic (Synthea, plus notes medigraph wrote itself); nothing here is clinically validated.

This is an oracle run: a graph construction check, not question answering. The oracle reads the question text, resolves the quoted displays in the graph and answers from the graph, so on these note questions it can only return what the note extractor found. Gold is computed by separate code by the same author from medigraph's injected-note seeds plus the raw FHIR, and never runs the extractor. A fact written in a held-out form has no Mention by design (D17), so the oracle misses it: it does not give gold's answer on every question (below F1 1.0: v2-003, v2-008; docs/eval-disagreements.md explains each miss). Agreement shows that two implementations agree, not that either is right.

- `config.json`: the system, the suite lock hashes it ran against, and the graph's sha256.
- `predictions.jsonl`: one row per question: the raw answer items, any error, seconds.
- `metrics.json` and `TABLE1.md`: scores; `medigraph eval score results/oracle-python-v2` recomputes them.
