# M7 LLM runs: frozen configuration and dev smoke runs

**All data is synthetic** (the 25-patient Synthea cohort); nothing here is clinically validated.

This page records the configuration the three M7 systems (NL→Cypher, the RAG baseline, the long-context
baseline) run with on the test split of suite v1, and what the dev-question smoke runs measured before
it was frozen, and what the test-split runs then measured. The configuration was frozen before any test
question was sent to the model and was not changed afterwards.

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

`PROMPTS.lock` (sha256 `e39d5932847dcaac553631d03457c8c4882e11f20529b26f022fad30052dc6e7`):

| file | sha256 |
|---|---|
| `nl2cypher.txt` | `87fdf1ee4f7b271b10b16d6917c50c02dc297a4dbdac86382976531a24027084` |
| `answer.txt` | `5c662c8c47dbdf77483300315f309661847894e6102cd161c058802015d19454` |
| `fewshot_v1.json` | `9a8d5dbbe0709f168ac6333c0b27592454f01deaa55b125fb132f64a2a813b49` |
| `run_config.json` | `52a07475532c96354d5844cd15edf2e52c2c6c814161fde8ab01aa91a593ba55` |

**Few-shot examples (D20):** `dev-D1-06`, `dev-D2-06`, `dev-D4-01` and `dev-D1-01`, from the dev templates
D1, D2 and D4 only, for patients with no test question. The same 4 go to every system: as hand-written
Cypher for NL→Cypher, and as answer lists with the record lines behind them for the baselines. Tests
check that the answers equal the dev gold, that the Cypher returns the dev gold on Neo4j, that the
record lines are lines of the render, and that no prompt holds a test question, a test template's
wording or a line of its canonical Cypher.

**What each system reads.** NL→Cypher reads the graph's schema (`schema_from_graph` of `out/cohort.json`,
the same graph as `results/oracle-*-v1`, sha256 `728dc7dc…`) and runs its queries on that graph loaded
into the repo-local Neo4j. The baselines read the raw FHIR bundles through `baselines/render.py`, never
the graph; their rows still record the graph's sha256 so all runs can be matched to one cohort build.

## Calibration

The characters-per-token ratio is the smallest `prompt characters / prompt_eval_count` over the 12
uncached smoke calls: 2.1296 (on a RAG prompt; the NL→Cypher prompts gave about 3.4, the long-context
prompts about 2.15). It is frozen rounded down, as 2.12. Ollama 0.40.17 reports the whole prompt in
`prompt_eval_count` even when it reuses a cached prompt prefix (only `prompt_eval_duration` drops), so
every call measures the ratio.

The budget rests on that ratio, so each baseline row also checks the server's own count at run time:
when `prompt_eval_count + num_predict` reaches `num_ctx`, or the prompt has fewer characters per token
than 2.12, Ollama may have cut the prompt, so the row is flagged `prompt_overflow`, and metrics count it
as truncated and report how many rows were flagged.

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
Commit each results folder whole: a test fails when only some of its files are committed, so the
replay checks can skip only while no run is committed.

### Suite v2 (the note questions)

`scripts/run_llm_suite.sh --suite v2` (optionally followed by system names) runs the same three systems
on suite v2 with the same frozen configuration and caps, writing `results/<system>-v2/` and logging to
`tools/logs/llm-<system>-v2.log`. It builds `out/cohort_notes.json` from `data/cohort data/cohort/notes`
(the graph with medigraph's injected synthetic notes, `graph_sha256` `922512214d81…`), loads that graph
into the repo-local Neo4j with `--wipe` before NL→Cypher, and passes the same inputs to the baselines,
whose rendered records then include the injected note text. `medigraph eval run --suite v2` refuses to
start when the graph, the Neo4j database or the rendered records hold no injected note. A later v1 run
reloads `out/cohort.json` itself, and the v1 replay tests load the plain cohort graph themselves.

The v2 runs have not been made yet. `PROMPTS.lock` was not changed for them, so two frozen instructions
do not fit note questions: the NL→Cypher prompt tells the model to end with the answer record's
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

None so far. Any change to the model, a `num_ctx`, an option or a prompt after the first test-split call
is logged here as a deviation.

## Test-split runs (suite v1, 58 questions)

Run once each with the frozen configuration above, in the plan's order, by `scripts/run_llm_suite.sh`.
Full tables: `results/<system>-v1/TABLE1.md`.

| system | macro F1, discriminative (95% CI, cluster bootstrap by patient) | other | model time |
|---|---|---|---|
| NL→Cypher | 0.170 (0.069–0.264); target ≥ 0.75 **not met** | first-attempt hallucination 0.000 (target ≤ 0.05 met), no query missing; syntax errors 0.103, empty results 0.741 | 2.7 min |
| RAG | 0.221 (0.153–0.301) | 3 unreadable replies | 9.8 min |
| long context | 0.331 (0.203–0.465) | 42 of 58 prompts truncated; 0.302 on the 16 untruncated | 34.9 min |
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
version would score the baselines on concept names, or give them the lexicon; neither was done, because
the scoring rule was frozen before the run and changing it after seeing results would be a deviation.
