# Gold answers

**Synthetic: computed from the made-up Synthea cohort in [`../../cohort/`](../../cohort/README.md); not
real people, not clinically validated.**

`gold_answers_v1.jsonl` has one row per question in `../questions_v1.jsonl`, and
`gold_answers_v2.jsonl` one per question in `../questions_v2.jsonl` (the note questions, whose
`evidence` ids are the injected notes holding each fact):

- `gold`: the answer, a set of primary `system_uri|code` strings (D9);
- `evidence`: for each answer code, the ids of the FHIR resources behind it, for spot checks;
- `shortcuts`: the answer each shortcut of the template gives (D26);
- `discriminative`: true when the gold answer differs from every shortcut answer.

`notes_seeds.jsonl` (M5) has one row per fact injected into the synthetic notes in
[`../../cohort/notes/`](../../cohort/notes/README.md), written by `medigraph notes inject` together with
the notes: `seed_id`, `patient`, `note`, `encounter`, `date`, `concept` (`system_uri|code`), `surface`
(the exact words), `bucket` (`display`, `synonym` or `held_out`), `assertion` (`present` or `negated`),
`span` (character offsets in the decoded note text) and `frame` (the sentence frame). The rules are N1-N8
in [docs/eval-spec.md](../../../docs/eval-spec.md); `src/medigraph/gold/notes.py` checks every seed
against the raw notes.

Gold comes from raw FHIR by `src/medigraph/gold/` (standard library only, never the graph). It is
separate code written by the same author from the same spec in the same session, so its independence
from the converter is at the code level only. No system under test may read this folder.
