# Gold answers

**Synthetic: computed from the made-up Synthea cohort in [`../../cohort/`](../../cohort/README.md); not
real people, not clinically validated.**

`gold_answers_v1.jsonl` has one row per question in `../questions_v1.jsonl`:

- `gold`: the answer, a set of primary `system_uri|code` strings (D9);
- `evidence`: for each answer code, the ids of the FHIR resources behind it, for spot checks;
- `shortcuts`: the answer each shortcut of the template gives (D26);
- `discriminative`: true when the gold answer differs from every shortcut answer.

Gold comes from raw FHIR by `src/medigraph/gold/` (standard library only, never the graph). It is
separate code written by the same author from the same spec in the same session, so its independence
from the converter is at the code level only. No system under test may read this folder.
