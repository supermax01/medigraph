# M7 LLM runs: frozen configuration and dev smoke runs

**All data is synthetic** (the 25-patient Synthea cohort); nothing here is clinically validated.

This page records the configuration the three M7 systems (NL→Cypher, the RAG baseline, the long-context
baseline) run with on the test split of suite v1, and what the dev-question smoke runs measured before
it was frozen, and what the test-split runs then measured. The configuration was frozen before any test
question was sent to the model and was not changed afterwards. Two measures added after the runs, each
labelled post-hoc, are at the end ([Post-hoc measures](#post-hoc-measures-added-after-the-test-split-runs)).

## Frozen configuration

The model, options and prompts are in `src/medigraph/prompts/` and are hashed into
`src/medigraph/prompts/PROMPTS.lock` (D21). Each system checks the lock when it starts, refuses the
frozen model tag with any other digest, and records the lock's sha256 in every prediction row; scoring a
run refuses when the lock has changed since the run. `medigraph prompts check` verifies the lock.

| setting | value |
|---|---|
| model | `qwen3:30b-a3b-instruct-2507-q4_K_M` (Qwen3 30B-A3B Instruct 2507: a mixture-of-experts model with 30.5B parameters in total and about 3B active per token, 4-bit `Q4_K_M` quantisation) |
| model digest (`/api/tags`) | `19e422b0231392335cfc49cfd172de7034bb1aeabb08aa307cce745c60b272fe` |
| server | Ollama 0.40.17, a repo-local server on `127.0.0.1:11435` with `OLLAMA_MODELS=.cache/ollama/models` (set by the repo's `mise.toml`) |
| sampling | temperature 0, seed 16 |
| `think` | sent as `false`: Ollama's `/api/show` lists the `thinking` capability for this tag; any `<think>` block would be stripped |
| `keep_alive` | 30 minutes |
| NL→Cypher | `num_ctx` 16384, `num_predict` 512, query timeout 10 s, one repair round |
| RAG | `num_ctx` 16384 (the same as NL→Cypher, so the model is not reloaded between them), `num_predict` 256, BM25 k1 1.2 and b 0.75, 20-line chunks, top 8 |
| long context | `num_ctx` 65536, `num_predict` 256 |
| prompt budget | characters per token 2.12, 10% headroom: at most `(num_ctx - num_predict) × 2.12 × 0.9` prompt characters, which is 30,772 for RAG and 124,554 for long context. 500 of them are kept for the question (the longest suite v1 question has 239), so what is cut does not depend on the question and every question about a patient gets the same context |
| answers | NL→Cypher: `RETURN DISTINCT c.system_uri + '\|' + c.code AS answer` on the primary coding; baselines: a JSON list of strings (Ollama `format` schema) |

`PROMPTS.lock` freezes the prompt templates, the few-shot set and `run_config.json` only. The code
that renders prompts (`baselines/render.py`, `nl2cypher.schema_block`, `QUESTION_ALLOWANCE`) is not
locked; it is fingerprinted per run instead, as `records_sha256`, `schema_block_sha256` and
`question_allowance_chars` in `config.json` `system_config`, and a resume refuses a run whose
`system_config` changed. The suite locks also record inputs outside their `files`: scoring and runs
check `SUITE_v2.lock`'s `suite_v1_lock_sha256` and `notes_seeds_sha256` against the files, and the
cohort manifest and notes bundles are pinned by the tests that rebuild the graphs to their recorded
sha256.

`PROMPTS.lock` (sha256 `e39d5932847dcaac553631d03457c8c4882e11f20529b26f022fad30052dc6e7`):

| file | sha256 |
|---|---|
| `nl2cypher.txt` | `87fdf1ee4f7b271b10b16d6917c50c02dc297a4dbdac86382976531a24027084` |
| `answer.txt` | `5c662c8c47dbdf77483300315f309661847894e6102cd161c058802015d19454` |
| `fewshot_v1.json` | `9a8d5dbbe0709f168ac6333c0b27592454f01deaa55b125fb132f64a2a813b49` |
| `run_config.json` | `52a07475532c96354d5844cd15edf2e52c2c6c814161fde8ab01aa91a593ba55` |

**Few-shot examples (D20):** `dev-D1-06`, `dev-D2-06`, `dev-D4-01` and `dev-D1-01`, from the dev templates
D1, D2 and D4 only, for patients with no suite v1 test question (the set was frozen before suite v2
existed). The same 4 go to every system: as hand-written Cypher for NL→Cypher, and as answer lists with
the record lines behind them for the baselines. Tests check that the answers equal the dev gold, that
the Cypher returns the dev gold on Neo4j, that the record lines are lines of the render, and that no
prompt holds a test question, a test template's wording or a line of its canonical Cypher.

**Few-shot overlap with suite v2.** Suites are kept apart from the few-shot set by (patient, params)
pair, not by patient, and suite v2 reuses this frozen set. `dev-D2-06`'s patient (`48b9e5a5…`) is the
subject of two of the 10 v2 test questions, `v2-004` and `v2-005`. The example's excerpt, which every
system's prompt holds, includes that patient's 2022-04-12 `e31` encounter for "Acute viral pharyngitis"
and its condition line: the encounter reason `v2-004` asks about, and the encounter whose injected
note holds `v2-004`'s gold fact (`v2-005`'s note is at a 1978 encounter that the excerpt does not
show). The excerpt holds no note text, and none of the gold or shortcut codes of either question
(gold: SNOMED 25064002, head pain, for `v2-004` and SNOMED 56018004, wheezing, for `v2-005`), so no
answer is shown. The same lines are in that patient's own record, which every system reads anyway (the rag-v2-names prompt for `v2-004` retrieved
them, and the note saying "Head pain was ruled out", by BM25 on the question alone). The overlap cannot
be undone without changing `PROMPTS.lock` or `SUITE_v2.lock`, so it is disclosed. Its effect, as a
labelled sensitivity line (the frozen numbers stay the headline): `v2-005` scored 0 for every LLM
system; `v2-004` scored 0 for every frozen LLM run, so their v2 macro F1 is 0.000 with or without it;
the post-hoc `rag-v2-names` scored 1.0 on `v2-004`, so its 0.427 is 0.363 without that question, and
`longctx-v2-names` (0 on `v2-004`) goes from 0.200 to 0.222. A test now pins the overlap to exactly
these two questions, so any new overlap in a later suite fails
(`test_prompts.py::test_audit_fewshot_patient_overlap_is_known`).

**What each system reads.** NL→Cypher reads the graph's schema (`schema_from_graph` of `out/cohort.json`,
the same graph as `results/oracle-*-v1`, sha256 `728dc7dc…`) and runs its queries on that graph loaded
into the repo-local Neo4j. The baselines read the raw FHIR bundles through `baselines/render.py`, never
the graph; their rows still record the graph's sha256 so all runs can be matched to one cohort build.

**What the render does not show.** It prints dates only, no time of day. Lines are ordered by the full
UTC instant, so same-day order is kept, but an exact tie is not visible: a record at exactly another's
instant prints after it and reads as later. One question depends on such a tie: in `v1-022` (T09), 30
numeric lab Observations share the first Humulin prescription's exact instant, and gold's strict
before/after rule leaves them out. A perfect reader of the render would score about 0.75 F1 on that
question, so the render caps baseline macro F1 about 0.004 below 1.0 on suite v1. The committed
answers were nowhere near that limit (RAG 0.154 on `v1-022`, long context 0 with an unreadable reply).
The render also leaves out `Encounter.reasonReference`, a prescription's `recorder` and `performer`,
contained Medications and `Condition.abatementPeriod.end`, and does not apply S4 duplicate handling;
the committed cohort has none of these (0 of each, checked by `tests/test_render_cohort_coverage.py`),
so no committed prompt lost anything to them.

## Calibration

The characters-per-token ratio is the smallest `prompt characters / prompt_eval_count` over the 12
uncached smoke calls: 2.1296 (on a RAG prompt; the NL→Cypher prompts gave about 3.4, the long-context
prompts about 2.15). It is frozen rounded down, as 2.12. Ollama 0.40.17 reports the whole prompt in
`prompt_eval_count` even when it reuses a cached prompt prefix (only `prompt_eval_duration` drops), so
every call measures the ratio.

The budget rests on that ratio, so each baseline row also checks the server's own count at run time:
when `prompt_eval_count + num_predict` reaches `num_ctx`, Ollama may have cut the prompt, so the row is
flagged `prompt_overflow`, and metrics count it as truncated and report how many rows were flagged.
Since Ollama counts the whole prompt and cuts a prompt to `num_ctx`, a cut shows up as a count that
reaches `num_ctx`. A prompt with fewer characters per token than 2.12 still fit; it only used more of
the 10% headroom than calibrated, and metrics report how many there were, apart from truncation
(`prompts_denser_than_calibrated`). The code frozen before the runs also flagged those dense prompts as
`prompt_overflow`. That cannot detect a cut (a cut lowers the server's count, which raises the ratio),
and scoring now recomputes the flag from each row's recorded token count (see
[Deviations](#deviations)).

## Dev smoke runs

`mise exec -- uv run python scripts/llm_smoke.py --graph out/cohort.json --out output/smoke` (output in
the gitignored `output/smoke/`). It unloads the model first, so the first call is cold, then runs 5 dev
questions through NL→Cypher, the same 5 through RAG, and 2 dev questions for one patient through long
context. Numbers from the run on the frozen configuration (Apple M5 Pro, 48 GB):

| system | dev questions | first (cold) call | later calls | F1 on these dev questions |
|---|---|---|---|---|
| NL→Cypher | dev-D1-02, dev-D2-01, dev-D4-02, dev-D1-07, dev-D2-08 | 4.7 s (1.3 s of it loading the model) | 1.4 to 1.8 s, mean 1.52 s | 1.0 on all 5 |
| RAG | the same 5 | 9.5 s | 7.7 to 9.5 s, mean 8.74 s | 0.0, 1.0, 0.4, 1.0, 0.67 |
| long context | dev-D1-08, dev-D4-08 (one patient, record truncated) | 157.8 s for 57,916 prompt tokens (about 372 tokens/s) | 0.56 s: the cached prefix was reused | 0.0, 0.0 |

The smoke runs were made before the 500-character question allowance was added to the budget. With
it, the smoke patient's long-context prompt is 458 characters shorter (3 more of its oldest lines are
dropped, 1,212 of 2,160 instead of 1,209); the RAG prompts, which set the calibrated ratio, are
unchanged.

These F1 values are **not results**. The dev questions come from the same three templates as the
few-shot examples, so NL→Cypher only had to vary a worked example; and long context's patient has the
longest-but-two record in the cohort, whose older lines (including the 2016 encounter the first question
asks about) were dropped to fit.

**Projected wall time for the 58 test questions:** NL→Cypher about 91 s plus repairs, RAG about 508 s,
long context about 2,098 s (one cold prompt per patient, at the measured 372 tokens/s, plus a cached
call for each further question), so about 0.75 h in all. The plan's rule (if the projected total is
over 4 h, switch long context to a 32k context before any test-split call) did **not** fire, and long
context stays at `num_ctx` 65536.

**Truncation expected on the test split** (from the budget, no model call): long context drops the
oldest lines for 7 of the 16 test patients, which covers 34 of the 58 questions; it drops between 2.5%
and 72% of those records' lines, the same lines for every question about a patient. The runner records
this for every question before any model call (`plan` in `config.json`), so metrics report long-context
F1 on all 24 untruncated questions too, with failed or unanswered ones scored 0. RAG's 8 retrieved
chunks fit the budget for every suite question (the largest prompt is 29,174 characters).

## Running the test split

`scripts/run_llm_suite.sh` runs the three systems in the plan's order (NL→Cypher with Neo4j up, then RAG,
then long context), each with `--resume` and its own `--max-minutes` cap (defaults 30, 45 and 150
minutes: under the 4 h total, long context at most 2.5 h, D23), writing `results/<system>-v1/`. It
re-runs itself under `mise exec`, refuses any Ollama server other than the repo-local one, never starts
one, rebuilds `out/cohort.json` (deterministic) and reloads it into the repo-local Neo4j before
NL→Cypher. Questions a run never reaches score 0 and are counted, and the run is labelled partial
(`partial_run` in `metrics.json`, a line in `TABLE1.md` and its `README.md`, and a label next to the
run's name in the README results block). If the model server fails mid-run, the run stops at once with
no row for the question it was on, because a model error is not the system's answer; running the
script again resumes from there. Questions without a query cannot hallucinate, so they never help
the hallucination target: a partial run is marked not met when its rate over all questions is already
above 0.05 and is otherwise not judged, and a complete run is judged on the rate among the queries it
wrote. Both rates are shown.

After the runs: `medigraph eval report --readme README.md`, commit `results/<system>-v1/` (each folder
stays under 2 MB; long prompts are stored in `llm_cache.jsonl` as hashes only). CI then re-scores the
committed RAG and long-context runs and replays them from their caches, and the `neo4j` job re-executes
the committed NL→Cypher queries (a query the run recorded as timed out is replayed as timed out, and
the others run with a 120 s timeout, so the CI machine's speed cannot change which repairs happen).
Commit each results folder whole: a test fails when only some of its files are committed, and every
published run folder is listed in `tests/test_llm_replay.py` (`PUBLISHED_RUNS`), so a missing or
uncommitted run fails the replay and rescore tests instead of skipping them. A replay is compared with
the committed rows on every row and recorded field (answers, errors, the whole `info` but its timing
block, and each NL→Cypher attempt's query, checker verdict, `EXPLAIN` result and run status).

The repo-local Ollama server is not started by any script. To make one: `brew install ollama` (the
binary; the runs used 0.40.17), `mise exec -- ollama serve &` (mise.toml sets `OLLAMA_HOST` and
`OLLAMA_MODELS`), `mise exec -- ollama pull qwen3:30b-a3b-instruct-2507-q4_K_M`, then check that
`/api/tags` shows the digest in the table above; a registry tag can move, and another digest is not the
frozen model.

### Suite v2 (the note questions)

`scripts/run_llm_suite.sh --suite v2` (optionally followed by system names) runs the same three systems
on suite v2 with the same frozen configuration and caps, writing `results/<system>-v2/` and logging to
`tools/logs/llm-<system>-v2.log`. It builds `out/cohort_notes.json` from `data/cohort data/cohort/notes`
(the graph with medigraph's injected synthetic notes, `graph_sha256` `922512214d81…`), loads that graph
into the repo-local Neo4j with `--wipe` before NL→Cypher, and passes the same inputs to the baselines,
whose rendered records then include the injected note text. `medigraph eval run --suite v2` refuses to
start when the graph, the Neo4j database or the rendered records hold no injected note. A later v1 run
reloads `out/cohort.json` itself, and the v1 replay tests load the plain cohort graph themselves.

`PROMPTS.lock` was not changed for the v2 runs (results below), so two frozen instructions do not fit
note questions: the NL→Cypher prompt tells the model to end with the answer record's
`CODED_AS {primary: true}` concept, while a note finding is a `Mention` whose concept is reached by
`REFERS_TO` (the schema block from the notes graph does list `Mention`, `MENTIONED_IN` and `REFERS_TO`);
and the baselines' prompt asks for codes as they appear in the record, while injected note text holds
no codes. Changing either would change `PROMPTS.lock` after test-split calls were made, so it is left as
it is and reported here; read v2 LLM results with it in mind.

## Optional: an Anthropic re-run (not made)

`llm.py` also has an Anthropic backend. It runs only with `--backend anthropic` **and**
`ANTHROPIC_API_KEY` set, and has no default model id: you name one with `--llm anthropic:<model id>`.
The Messages API takes no seed and no output schema, so such a run is not bit-comparable with the
Ollama runs and needs its own results folder. It has been tested against a local fake server only; no
real Anthropic call has been made (there is no key, and it costs money).

## Deviations

No change was made to the model, a `num_ctx`, an option or a frozen prompt after the first test-split
call. `PROMPTS.lock` and the files it hashes, `SUITE_v1.lock`, `SUITE_v2.lock`, the question and gold
files, and the predictions, caches and configurations of the frozen runs are unchanged. Their
`metrics.json` and `TABLE1.md` were re-scored from those predictions once, after the scoring
correction below.

Logged after the test-split calls (the two post-hoc measures are described in
[Post-hoc measures](#post-hoc-measures-added-after-the-test-split-runs) below; the two scoring
corrections change no prediction and no headline number):

| logged | deviation | why |
|---|---|---|
| 2026-12-11 | **Post-hoc measure 1, Cypher join shape.** A new check in `cypher_check.py` and new files `results/nl2cypher-v1/posthoc.json` and `results/nl2cypher-v2/posthoc.json`, computed from the committed queries; no model call | The frozen hallucination rate checks only that labels, relationship types and properties exist. NL→Cypher's queries mostly used real names joined in the wrong direction or between the wrong labels and returned nothing, so a hallucination rate of 0.000 sat next to F1 0.170 |
| 2026-12-11 | **Post-hoc measure 2, suite v2 scored by concept name.** A new answer prompt and few-shot answers in `src/medigraph/prompts/posthoc/`, frozen in their own `PROMPTS_posthoc.lock`; a gold-side name table (locked in `NAMES_v2.lock` only after the runs); one new run each of the two baselines on the 10 v2 test questions (`results/rag-v2-names`, `results/longctx-v2-names`); NL→Cypher's v2 code answers put on the same concept basis | Suite v2 is scored as codes, and the injected notes the baselines read hold none, so RAG and long context could score only by recalling exact SNOMED CT / RxNorm codes (the design flaw described under the v2 results) |

| 2026-12-11 | **Scoring correction after Gemini audit: baseline truncation.** `prompt_overflow` is recomputed at scoring time from each row's recorded `prompt_tokens` and the run's `num_ctx` / `num_predict` (`prompt_tokens + num_predict >= num_ctx`); rows whose prompt only had fewer characters per token than 2.12 are reported apart (`prompts_denser_than_calibrated`) and no longer counted as truncated. Re-scored with `medigraph eval score`, no model call. longctx-v1: prompts flagged `prompt_overflow` 14 → 0, truncated prompts 42 → 34 of 58, macro F1 on the untruncated questions 0.302 (n = 16) → 0.329 (n = 24). rag-v1: `prompt_overflow` 3 → 0. The v2 and names runs: 0 → 0. Headline F1 of every run unchanged | The code frozen before the runs (`b4dc817`) also flagged prompts that tokenised more densely than the calibrated ratio. That can never detect a cut: Ollama counts the whole prompt and cuts to `num_ctx`, so a cut shows as a count reaching `num_ctx`, and a cut lowers the count, which raises the ratio. No prompt reached `num_ctx` (the largest long-context prompt was 59,443 of 65,536 tokens). 8 long-context prompts that dropped no line (`v1-006`, `-018`, `-024`, `-034`, `-026`, `-036`, `-044`, `-045`; 35,194 to 53,149 tokens) were counted as truncated. Predictions and caches unchanged |
| 2026-12-11 | **Scoring correction after Gemini audit: `calls.note`.** The note next to `calls.prompt_tokens` in the 8 LLM `metrics.json` files said "a reused prompt prefix is not counted again" → it now says the sum counts the whole prompt of every call (Ollama 0.40.17 reports the whole prompt in `prompt_eval_count` even when it reuses a cached prefix), so it is the total prompt size, not the tokens computed | The old note contradicted the server's behaviour described under Calibration; the numbers themselves are unchanged |

Both post-hoc measures were decided on after the frozen results had been seen, which is why they are labelled post-hoc
everywhere they appear. They are shown next to the frozen numbers and never replace them; the frozen
numbers stay the headline.

## Test-split runs (suite v1, 58 questions)

Run once each with the frozen configuration above, in the plan's order, by `scripts/run_llm_suite.sh`.
Full tables: `results/<system>-v1/TABLE1.md`.

| system | macro F1, discriminative (95% CI, cluster bootstrap by patient) | other | model time |
|---|---|---|---|
| NL→Cypher | 0.170 (0.069–0.264); target ≥ 0.75 **not met** | first-attempt hallucination 0.000 (target ≤ 0.05 met), no query missing; syntax errors 0.103, empty results 0.741 | 2.7 min |
| RAG | 0.221 (0.153–0.301) | 3 unreadable replies | 9.8 min |
| long context | 0.331 (0.203–0.465) | 34 of 58 prompts truncated; 0.329 on the 24 untruncated | 34.9 min |
| best shortcut (reference, no system) | 0.549 | | |

**Why NL→Cypher scores low with no hallucinations.** The hallucination metric only asks whether every
label, relationship type and property in the query exists in the schema. In this run the model almost
always used real names but wired them wrongly: for example `(enc)-[:PRESCRIBED]->(rx)` where the graph has
`(p)-[:PRESCRIBED]->(rx)-[:DURING]->(enc)`, or the report's own code where the question asked for the
observations in it. Those queries pass the checker and return nothing. So a 0.000 hallucination rate here
does not mean the queries were right; the F1 is the measure that matters. No prompt was changed after
these runs; any later prompt change would be a new, labelled run.

## Test-split runs (suite v2, 10 note questions)

Run once each with the same frozen configuration, on the notes graph (sha `922512214d81…`) for NL→Cypher
and with the injected notes in the baselines' records. Full tables: `results/<system>-v2/TABLE1.md`.

| system | macro F1, discriminative (n = 10, 7 patients) | note |
|---|---|---|
| oracle-python / oracle-cypher (graph construction check) | 0.867 | both misses are held-out surface forms |
| NL→Cypher | 0.000; target ≥ 0.75 **not met** | hallucination 0.000 (met). Queries reversed `MENTIONED_IN` (the graph has Mention → Note) and joined the mentioned concepts to structured records, which by design never hold these facts |
| RAG | 0.000 | not a fair measure, see below |
| long context | 0.000 | not a fair measure, see below |

**Design flaw in v2 for the baselines (found after the run).** Answers are scored as codes
(`system|code`), and the injected notes carry no codes by design (the injector writes plain text such as
"No exhaustion."). RAG and long context see only that text, so they can score above 0 only if the model
recalls the exact SNOMED CT or RxNorm code for each finding. NL→Cypher can reach the codes through the
extractor's `REFERS_TO` edges; the baselines have no such path. The v2 baseline numbers therefore say
nothing about how well those systems read notes, and v2 is not a fair three-way comparison. A fair
version would score the baselines on concept names, or give them the lexicon; neither was done for
these runs, because the scoring rule was frozen before the run and changing it after seeing results
would be a deviation. A name-scored version was added afterwards as a labelled post-hoc measure, with one
new run of each baseline, and is reported apart
([Post-hoc measures](#post-hoc-measures-added-after-the-test-split-runs)); these frozen numbers stand.

## Post-hoc measures (added after the test-split runs)

Two measures were added on 2026-12-11, after the frozen test-split runs had been made and their
results seen (see [Deviations](#deviations)). Each is labelled post-hoc wherever it appears (its files,
`medigraph eval report`, the README results block, which shows them in a separate "Post-hoc (added
after the runs)" part after the frozen tables). Neither replaces a frozen number.

### 1. Cypher join shape (no model calls)

**Why.** The frozen hallucination rate asks only whether each label, relationship type and property in
a query exists in the schema. In the v1 run the model almost always used real names but joined them
wrongly, so its queries passed that check and returned nothing: a hallucination rate of 0.000 next to
an F1 of 0.170.

**What it checks.** `medigraph.cypher_check.join_shape` reads every relationship pattern of a query
(in `MATCH`, `WHERE`, `EXISTS` or a pattern comprehension) and, when both endpoint labels are known,
looks its `(source label, type, target label)` up in the schema's triples (`patterns` of
`schema_from_graph`, which the live `neo4j_io.schema` returns too; a `-m neo4j` test checks that the two
agree on the cohort graph and on the notes graph). The schema block the frozen NL→Cypher prompt shows
is unchanged (a test checks its hash against the committed runs). Per pattern:

- `shape_ok`: the triple exists in the arrow's direction (an undirected pattern: in either direction);
- `wrong_direction`: only the reversed triple exists;
- `wrong_endpoints`: no relationship of that type joins those labels in either direction;
- `unchecked`: an endpoint has no label in its scope (see below), the relationship has no type, a label
  or type is not in the schema (the hallucination rate counts those), it is a variable-length path that
  may be longer than one hop (`*`, `*1..3`; the labels in between are unknown), or it sits next to a
  node pattern the regular expressions cannot read (an inline `WHERE` such as
  `(e:Encounter WHERE e.id = 1)`, a nested map): such a relationship is still counted, as "relationship
  pattern not understood". Coverage is the share of patterns checked; an error in an unchecked pattern
  is not counted.

An endpoint's labels are those in its node pattern plus every label bound to its variable in the same
scope (node patterns, `WHERE x:Label`, and through `WITH x`, `WITH x AS y`, `WITH collect(x) AS y` and
`UNWIND xs AS y`); the loader's `Entity` label is ignored. Each `UNION` branch is its own scope, and a
`WITH` keeps only the variables it lists: a name that a later clause uses again after a `WITH` dropped
it, or in another `UNION` branch, is a new node that Neo4j matches with any label, so it has no label
there. Inside a subquery body (`CALL { … }`, `EXISTS { … }`), whose scoping the check does not model,
only the labels written in the node pattern count. Several labels or types count as a fit when any
combination is a triple, so the check does not call a join wrong because of a label it cannot place.
A variable-length path of at most one hop (`*0..1`, `*1`) is checked as one hop, and one that may have
length 0 also fits when both ends share a label. A query is a **join-shape error** when it has at least
one `wrong_direction` or `wrong_endpoints` pattern. Rates are over all questions of the split, like the
hallucination rate. Every canonical query (v1, v2 and dev templates, and the 4 few-shot queries) is
`shape_ok`, and crafted wrong-direction and wrong-endpoint queries are flagged (tests). The check reads
the query with regular expressions, not a Cypher parser, so unusual syntax can be misread, and a
`shape_ok` query can still be wrong in other ways (a wrong concept, a wrong time filter).

`medigraph eval posthoc join-shape results/nl2cypher-v1 results/nl2cypher-v2` writes
`results/<run>/posthoc.json` from each run's committed predictions and the schema of the run's own
graph (it refuses a graph whose sha256 differs from the run's); a test recomputes both files.

| run | hallucination rate, first attempt (frozen) | join-shape errors, first attempt | queries with a wrong direction / with wrong endpoints | empty results with a join-shape error | after one repair | patterns checked |
|---|---|---|---|---|---|---|
| NL→Cypher, suite v1 | 0.000 (0 of 58) | **0.586 (34 of 58)** | 11 / 33 | 32 of 43 | 0.586 (34 of 58) | 370 of 371 (0.997) |
| NL→Cypher, suite v2 | 0.000 (0 of 10) | **1.000 (10 of 10)** | 10 / 10 | 2 of 2 | 1.000 (10 of 10) | 72 of 110 (0.655) |

On v1, 34 of the 58 first-attempt queries join at least one pair of labels in a way the graph never
does, such as `(:Encounter)-[:PRESCRIBED]->(:MedicationRequest)` (the graph has
`(:Patient)-[:PRESCRIBED]->(:MedicationRequest)-[:DURING]->(:Encounter)`). Of the 43 queries that ran and
returned nothing, 32 have such an error; the other 11 have none the check can see. The 9 queries that
returned rows have none. The repair round, which runs only after a failure the frozen checks see, left
the rate unchanged. On v2 every first-attempt query has both kinds:
`(:Encounter)-[:HAS_NOTE]->(:Note)` (the graph has `(:Patient)-[:HAS_NOTE]->(:Note)-[:DURING]->(:Encounter)`)
and `(:Note)-[:MENTIONED_IN]->(:Mention)` (the graph has Mention → Note). There is no target for this
measure.

**Coverage.** On v1 the check placed 370 of the 371 first-attempt patterns; the one it could not is in
v1-027, which uses `obs` again after a `WITH` that dropped it. On v2 it placed only 72 of the 110: 9 of
the 10 queries have a second or third `UNION` branch that uses `p`, `enc` or `concept` without binding
it there, and in 6 of them the first branch also uses `p` and `enc` again after `WITH DISTINCT concept
AS c` or `WITH concept` dropped them. In Neo4j each of those is a new node that matches anything, so
those patterns are unchecked and an error in them is not counted; the v2 error rate (10 of 10) comes
from the patterns the check could place. (A review found that an earlier draft of the check took a
variable's labels from anywhere in the query, across `UNION` branches and past a `WITH` that dropped
it, and so reported full coverage on both runs; the error counts above are the same either way.)

### 2. Suite v2 scored by concept name (one new run of each baseline)

**Why.** Suite v2 answers are scored as codes (`system|code`), and the injected notes the baselines read
hold no codes, so the frozen RAG and long-context v2 runs could score only by recalling exact SNOMED CT
or RxNorm codes (the design flaw described under the v2 results above).

**What changed, and what did not.** Two post-hoc systems, `rag-names` and `longctx-names`, are the frozen
baselines with one difference: the answer prompt asks for concept names. Model, digest, `num_ctx`,
`num_predict`, options, character budget, render, retrieval (BM25, 20-line chunks, top 8) or truncation
rule, Ollama `format` schema and parser (a JSON list of strings) are the frozen ones, read from the
unchanged `run_config.json`. `src/medigraph/prompts/posthoc/answer_names.txt` is `answer.txt` with two
lines changed: the answer instruction ("a JSON list of the names of the answer entries: an entry's name
exactly as it appears in quotes in the record ..., or, for something that appears only in the text of a
note, the words the note uses for it") and the last line ("Answer with a JSON list of names."). Its
few-shot examples (`fewshot_names_v1.json`) are the same 4 dev examples with each answer code replaced by
the display its excerpt line shows (so `dev-D2-06`'s patient overlap with `v2-004` and `v2-005`,
described under [Frozen configuration](#frozen-configuration), applies to these runs too). Both files
are frozen in their own `PROMPTS_posthoc.lock` (sha256
`682b477de7a3cdd9cc1fa36feb811fb4a61c5674dad989a512028463f690fc15`), which also records the sha256 of the
`PROMPTS.lock` it builds on; `PROMPTS.lock` is unchanged. The systems check both locks when they start,
run on suite v2 only, and every row records both locks. The budget is computed on the new system
prompt, so long context's record cut can differ from the frozen run's by the difference in prompt
length (1 of the 10 prompts is truncated, as in the frozen run).

**How names are scored (gold side).** `medigraph eval posthoc names-table` writes
`data/eval/posthoc/names_v2.json` (sha256 `5c41fc264d0e1d61a086687d67764a98533857b98b3be2fddddf3b99365066e3`)
from the v2 gold answers, the injector's vocabulary and the raw cohort only (`src/medigraph/gold/names.py`,
standard library and `medigraph.gold` only; never the graph or the extractor's lexicon). For each of the
8 gold concepts it lists the vocabulary display, every surface form in `note_vocab.tsv` in all buckets
(display, synonym and held_out: the note text uses all of them) and every display the code has in the
raw cohort FHIR. A predicted name counts as a gold concept when, case-folded and with every run of
characters that are not letters or digits made one space, it equals one of those names; any other name
is a false positive (each distinct one once). Then set-F1 per question, macro F1 on the discriminative
questions with the same cluster bootstrap (10,000 resamples, seed 1603), exactly as for codes. Both
prompt files were written, and their hashes recorded in `PROMPTS_posthoc.lock`, before the post-hoc model
calls. The table was written before them too (its file time is 09:40; the first call was at 09:41), but
its sha256 was **not** recorded then: neither run's `config.json` holds it, and it first appears in
their `metrics.json`, written when they were scored after the runs. `data/eval/posthoc/NAMES_v2.lock`
was added later on 2026-12-11, after the runs' outputs had been seen and a review pointed out the gap.
Since then scoring refuses a names run when the table differs from the lock, a names run records the
table's sha256 when it starts (`posthoc.names_table_sha256` in `config.json`), and scoring also refuses
when the table differs from that record. For these two runs the lock fixes the table from that point on;
it cannot show that the table was unchanged between the runs and the lock. A test checks the table is
fresh (it equals what `medigraph.gold.names` builds now).

**NL→Cypher on the same basis.** NL→Cypher answers with codes and was not re-run. On the concept basis
a code that is a gold concept's code counts as that concept (the identity mapping, after the code score's
own normalisation), so its score there **equals its code score** by construction; `posthoc.json` in
`results/nl2cypher-v2` records it, and a test checks the equality on every question.

**The runs.** 2026-12-11, `rag-names` from 09:41 (46 s for 10 questions) and then `longctx-names` until
09:51 (519 s), one model at a time on the repo-local Ollama 0.40.17 (127.0.0.1:11435) with the frozen
model digest `19e422b02313…`:

```bash
mise exec -- uv run medigraph eval run --system rag-names --suite v2 --graph out/cohort_notes.json \
  --cohort data/cohort data/cohort/notes --out results/rag-v2-names --resume --max-minutes 45
mise exec -- uv run medigraph eval run --system longctx-names --suite v2 --graph out/cohort_notes.json \
  --cohort data/cohort data/cohort/notes --out results/longctx-v2-names --resume --max-minutes 150
```

Both answered all 10 questions with no unreadable reply. CI re-scores both runs from their committed
predictions and replays them from their `llm_cache.jsonl`.

| system | answers | macro F1, discriminative (n = 10, 7 patients; 95% CI, cluster bootstrap) | exact match | frozen run of the same system, scored as codes |
|---|---|---|---|---|
| NL→Cypher (concept basis, equal to its code score) | codes | 0.000 (0.000–0.000) | 0.000 | 0.000 |
| RAG, post-hoc `rag-names` | names | **0.427** (0.222–0.647) | 0.200 | 0.000 |
| long context, post-hoc `longctx-names` | names | **0.200** (0.000–0.455) | 0.100 | 0.000 |

Paired differences on this basis (cluster bootstrap): RAG minus long context 0.227 (0.050 to 0.425), RAG
minus NL→Cypher 0.427 (0.222 to 0.647), long context minus NL→Cypher 0.200 (0.000 to 0.455).

**How to read these numbers.**

- They are post-hoc: the names prompt and the scoring rule were written after the frozen v2 results
  (all 0.000) had been seen. They are not frozen results and do not replace the frozen v2 numbers.
- Asked for names, both baselines returned some gold note facts (RAG scores above 0 on 6 of the 10
  questions, long context on 3), which the frozen code-scored runs could not show, because the notes
  hold no codes. These are still 10 questions on 7 patients, from one template, on notes medigraph wrote itself from fixed sentence
  frames, so the confidence intervals are wide and the numbers say nothing about real notes.
- The rule accepts held-out forms (lay terms, brand names such as "Allegra"), which the graph's extractor
  misses by design, so on this basis a baseline can match facts the graph cannot (the oracles score
  0.867 on v2 because of those misses).
- The rule is exact after normalisation. Answers that copy the note's sentence instead of the finding
  match nothing and count as false positives: 3 of RAG's 11 unmatched names and 5 of long context's 13
  contain a name from the table (for example "Head pain was ruled out", "Denies exhaustion",
  "No nasal congestion"). They were scored under the rule as frozen; no looser rule was scored.
- The prompt asks for "the words the note uses" for facts that appear only in notes, which a
  names answer needs; the frozen prompt had no such instruction because it asked for codes.
