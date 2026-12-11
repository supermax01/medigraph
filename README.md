# medigraph

Turn one patient's FHIR health record into a knowledge graph you can ask multi-hop questions of,
with every edge pointing back to the record or note text that justifies it.

> **Early work in progress, not a release.** Uses synthetic (made-up) patient data from [Synthea](https://github.com/synthetichealth/synthea).
> Not clinically validated. Not for real patients. Not affiliated with or endorsed by HL7, NLM or Neo4j.

**Contents:** [What it is](#what-it-is) · [Why](#why) · [How it works](#how-it-works) · [Try it](#try-it) ·
[Graph schema](#graph-schema) · [Evaluation](#evaluation) · [Status](#status) · [Background](#background)

## What it is

A FHIR R4 record is already a graph: each lab result points to its patient, its visit and its code.
But you can't easily ask that graph questions that cross several links, such as
*"which medicines were started after the stroke, and did any lab trend change after them?"*

medigraph reads a FHIR bundle and builds a typed graph:

- **Event nodes** for each fact about the patient (visits, conditions, lab results, prescriptions, procedures, note mentions).
- **Concept nodes** for each code (SNOMED CT, RxNorm, LOINC), shared between patients.
- **Edges** that keep the FHIR links, add time order (`PRECEDES` between visits, `NEXT_IN_SERIES` between results
  for the same test or drug), and mark anything inferred as inferred.
- **Provenance** on every edge: the FHIR resource, or the note text, that justified it.

## Why

- **Multi-hop questions** need structure: plain chunk-based retrieval loses the links and the time order between facts.
- **Every fact is traceable.** No edge exists without a pointer to its source, so answers can be checked.
- **Honest about what is guessed.** Edges from the record, from notes, from time order and from rules are labelled differently.
- **Measured.** An evaluation suite (in progress) scores completeness, code accuracy, multi-hop answer F1 and
  how often plain-English-to-Cypher translation makes things up.

## How it works

1. **Read** a FHIR R4 `Bundle` (from Synthea, a FHIR server's `$everything`, or a file).
2. **Lift** every resource into an event node and resolve its references into edges.
3. **Bind** codes to shared concept nodes (SNOMED CT / RxNorm / LOINC as sent; UMLS CUIs optional, with your own licence).
4. **Order** events in time: visits with `PRECEDES`, repeated tests or prescriptions with `NEXT_IN_SERIES`.
5. **Extract** concepts from notes into `Mention` nodes: an open dictionary + negation extractor by default
   (so far tried only on medigraph's own injected synthetic notes), or an adapter for MedCAT v2 with your own
   licensed model pack (not run against a real pack).
6. **Export** as JSON, RDF (Turtle or N-Triples) or CSV files for PyTorch Geometric, or load into Neo4j 5
   and query with Cypher (optional extra).
7. **Link** (optional) drug and condition codes to [PrimeKG](https://doi.org/10.7910/DVN/IXA7BM) by exact
   names, adding its contraindications, in a separate output file ([docs/primekg.md](docs/primekg.md)).

## Try it

Needs Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/supermax01/medigraph && cd medigraph
uv sync
uv run medigraph build tests/fixtures/ -o out/graph.json        # a small synthetic patient
uv run medigraph query out/graph.json timeline                  # visits in order
uv run medigraph query out/graph.json series --code 'Concept/LOINC|2160-0'   # creatinine trend
uv run medigraph query out/graph.json explain --anchor MedicationRequest/00000000-0000-4000-8000-000000000031

uv run medigraph build data/cohort -o out/cohort.json                 # 25 synthetic Synthea patients
uv run medigraph query out/cohort.json timeline --patient 08b15ddb-727e-175d-f09a-32c746cd3879
uv run medigraph build data/cohort data/cohort/notes -o out/cohort_notes.json  # plus injected synthetic notes
uv run medigraph eval structural --cohort data/cohort --graph out/cohort.json \
  --notes data/cohort/notes --notes-graph out/cohort_notes.json      # gold vs graph, and the note metrics
uv run medigraph eval run --system oracle-python --graph out/cohort.json --out out/my-run   # suite v1
uv run medigraph eval run --system oracle-python --suite v2 --graph out/cohort_notes.json \
  --out out/my-run-v2                                                 # suite v2, the note questions
uv run medigraph eval explain v1-001                                  # one question, gold, evidence ids
uv run medigraph export rdf out/cohort.json -o out/cohort.ttl         # RDF (Turtle; .nt for N-Triples)
uv run medigraph export pyg out/cohort.json -o out/pyg                # CSV files for PyG HeteroData
```

Optionally, link the cohort graph to PrimeKG (a 982 MB download into `.cache/primekg/`, not committed;
[docs/primekg.md](docs/primekg.md)). The linked graph goes to its own file:

```bash
uv run python scripts/fetch_primekg.py                                # download once, check the md5
uv run medigraph link primekg out/cohort.json -o out/cohort-kg.json   # out/cohort.json is not changed
uv run medigraph query out/cohort-kg.json contraindicated             # synthetic data, not clinical advice
```

The cohort in [`data/cohort/`](data/cohort/README.md) is synthetic (generated by Synthea, not real people);
[docs/cohort-stats.md](docs/cohort-stats.md) describes it.

To ask a plain-English question, a local model writes the Cypher, a checker compares it with the graph's
schema, and Neo4j runs it read-only (one repair round if it fails). This needs the Neo4j load below and
a local [Ollama](https://ollama.com) server with the model pulled; set `OLLAMA_HOST` to it (the repo's
`mise.toml` points at a repo-local server). The frozen model and settings are in [docs/runs.md](docs/runs.md):

```bash
uv run medigraph ask out/cohort.json --patient 15b46f45-dc82-42a9-cff7-3ffe69b8d1cf \
  'Which care plans were started during "Follow-up encounter (procedure)" encounters?'
```

To query the graph with Cypher, load it into Neo4j Community 5.26 (details in [docs/neo4j.md](docs/neo4j.md)):

```bash
uv sync --extra neo4j                               # the optional Neo4j driver
[ -f .env ] || cp .env.example .env                 # then set your own MEDIGRAPH_NEO4J_PASSWORD in .env
docker compose up -d --wait                         # or, without Docker: scripts/neo4j_local.sh start
uv run medigraph neo4j load out/cohort.json --wipe  # replaces an earlier medigraph load (limits: docs/neo4j.md)
```

## Graph schema

See [docs/PLAN.md](docs/PLAN.md#graph-schema-v01) for the full node and edge list.

## Evaluation

The overnight report for M3 to M8 (milestones, Table 1 as measured, caveats, missed targets, what needs
you) is [docs/REPORT.md](docs/REPORT.md); its key facts are in
[results/final/summary.json](results/final/summary.json).

The metrics follow the proposal: structured completeness ≥ 0.95, code-binding accuracy ≥ 0.90,
multi-hop F1 ≥ 0.75 on 100 questions, and a Cypher hallucination rate ≤ 0.05. Gold answers are computed from the raw
FHIR by separate code (`src/medigraph/gold/`) that never reads the graph. The rules that code follows,
though, partly copy the converter's own choices (see the caveats below).

The structural part exists now. The rules both sides follow are in [docs/eval-spec.md](docs/eval-spec.md).
On the 25-patient synthetic cohort, structured completeness is 1.0 (142,411 of 142,411 gold facts) and
code binding is 1.0, exact and lenient ([results/structural/metrics.json](results/structural/metrics.json)).
Read these numbers with care:

- All data is synthetic (Synthea); nothing here is clinically validated.
- Values near 1.0 mostly confirm that the converter agrees with a second reading of the same
  well-formed Synthea FHIR. The first gold run on the cohort already scored 1.0 on both metrics; no
  converter fix was made in response to it. The one cohort bug (G0, a CarePlan coding) had been fixed
  before gold existed. A later, retroactive run of gold against the converter as committed before M3
  gave exact code binding 0.9957, which shows the metric would have caught G0. Six more converter bugs
  (G1 to G6) were found on crafted shapes the cohort does not contain, and three more (G7 to G9) by the
  Gemini audit, also absent from the cohort; their fixes leave the recorded graph hashes unchanged.
  Every run and disagreement is in [docs/eval-disagreements.md](docs/eval-disagreements.md).
- Gold is separate code by the same author, from the same spec, in the same session: independent at
  the code level only. The spec was written after reading the converter and, where PLAN.md was silent
  (code elements per type, start-time elements, the note's `date`), mostly follows the converter's
  choices. Agreement shows that two implementations agree, not that the rules are right.
- Gold checks 96% of the graph's asserted edges; the rest are out-of-scope types and `HAS_VALUE`.

**Note facts.** Synthea's notes restate the structured record, so medigraph writes its own synthetic notes:
75 notes for the 25 patients, holding 179 facts whose codes that patient's structured record lacks, about 30%
of them negated ([docs/notes.md](docs/notes.md); rules N1-N8 in [docs/eval-spec.md](docs/eval-spec.md)).
An open dictionary + NegEx-style extractor turns note text into `Mention` nodes. On the graph built with
these notes (`medigraph build data/cohort data/cohort/notes`), it found 85 of 126 present note-only facts
(0.675: all of those written with a display or synonym form, none written with a held-out form), found 35 of
53 negated facts (0.660), got the negation right for 35 of 35 found negated facts (1 by construction, see
below), and 120 of 120 mentions matched an injected fact (also 120 of 120 counting the negation flag)
([results/structural/metrics.json](results/structural/metrics.json), under `notes`). These numbers come
from templated synthetic text, are largely set by design, and say nothing about real notes:

- The notes use fixed sentence frames and fixed filler, and the extractor's lexicon was built partly from
  the injector's own vocabulary file, minus its held-out forms (lay terms, abbreviations, misspellings,
  brand names). Detection is therefore a design check: it roughly equals the share of forms that were not
  held out (0.675 here). Precision is near 1 by construction, because the filler is tested to give no hits.
  Negation accuracy is 1 by construction, because every fixed negated sentence frame is tested to read as
  negated with each display and synonym form.
- Note-only facts and their wording were generated by us; recall largely reflects the held-out share by
  design; numbers are an upper bound. On real notes all of these would be lower, by an amount these runs
  cannot tell.
- `medigraph build data/cohort` still reads only the cohort folder (not `data/cohort/notes/`), so the graph
  the suite v1 results above were run on is unchanged.

**Question suite v1** ([docs/questions.md](docs/questions.md)) has 58 structured questions about single
synthetic patients, each needing at least 3 graph steps, with gold answers computed from the raw
FHIR. All 58 are discriminative: no shortcut gives exactly the gold answer. The shortcuts v1 uses are
template-specific near misses, such as every lab at the diagnosis encounters instead of the labs in
their diagnostic reports (the full list is in docs/questions.md). None of the 58 questions has a "drop
the time filter" or "use the event's own time" shortcut, because the templates with those shortcuts
failed selection. Discriminative does not mean far from a shortcut: answering each question with its
closest shortcut scores a macro F1 of 0.549, and 0.923 on R3. v1 is also mostly non-temporal: only
the 10 T09 questions need a temporal join, and the other 48 need none. The plan aimed for 80 questions
from 8 templates; five planned templates (four of them temporal) failed the selection rules on Synthea
data and only three reserves passed, so v1 has 6 templates. The suite is frozen by
`data/eval/SUITE_v1.lock`.

**Question suite v2** ([docs/questions.md](docs/questions.md#suite-v2-the-note-questions)) asks about
the note-only facts above: 10 questions, all discriminative, such as which findings or medications
were explicitly denied in medigraph-injected notes at encounters for a given reason. The injected facts
include over-the-counter medications (RxNorm) as well as findings (SNOMED CT), and 2 of the 10 gold
answers hold a medication the patient denies taking, so the questions name both. Gold comes from the
note seeds plus the raw FHIR, never from the extractor or the graph. The plan aimed for 20 questions from two
templates (T05, present findings at encounters for a reason; T10, findings denied in notes written
after a first diagnosis). Both failed the same selection rules as v1: ignoring negation gives the gold
answer for most T05 candidates (most notes at those encounters hold no denied fact), and dropping the
time filter for most T10 candidates (most conditions are first diagnosed before all three of a
patient's notes). T05 was replaced by a note reserve (R7, denied findings at encounters for a reason),
written after they failed; that it would pass was predictable from how the notes were written (see
docs/questions.md). T10 was dropped, so v2 has one template and no temporal join. Over v1 and v2, 68 questions are
discriminative, above the plan's floor of 62. The suite is frozen by `data/eval/SUITE_v2.lock`.

The numbers below are generated by `medigraph eval report --readme README.md` from the committed
`results/` folders. Oracle scores are a **graph construction check, not question answering**. On v1
they show that the graph, queried in Python or with Cypher, gives the same answers as gold, which
separate code by the same author computes from the raw FHIR. On v2 they do not: gold comes from the
note seeds plus the raw FHIR, and the oracles also depend on the note extractor, so they miss the 2 of
12 gold items written in held-out forms, by design, which is why they score 0.867 there. The
plain-English → Cypher system and the two baselines have run on both suites, with the prompts frozen
for v1; two of those instructions do not fit note questions ([docs/runs.md](docs/runs.md)). Two
measures were added after these runs, and the block shows them last, under "Post-hoc (added after the
runs)", next to the frozen numbers and never in their place: a check of the joins in the committed
Cypher queries, and suite v2 answered by the two baselines with concept names and scored by name
([docs/runs.md](docs/runs.md#post-hoc-measures-added-after-the-test-split-runs)).

<!-- results:start -->
<!-- generated by `medigraph eval report --readme README.md`; do not edit by hand -->

All data is synthetic (Synthea, plus notes medigraph wrote itself for suite v2); nothing here is clinically validated.
Oracle rows are a graph construction check, not question answering. On suite v1 they show that the graph, queried in Python or with Cypher, gives the same answers as gold computed from the raw FHIR by separate code (same author, same spec, same session). On suite v2 gold comes from medigraph's injected-note seeds plus the raw FHIR (separate code by the same author, which never runs the note extractor), and the oracles can only return what the extractor found, which misses facts written in held-out forms by design (D17): they do not give gold's answer on every question (below F1 1.0: v2-003, v2-008; docs/eval-disagreements.md explains each miss).

| system | suite (split) | questions | discriminative | macro F1, discriminative (95% CI, cluster bootstrap by patient) | macro F1, all | micro F1 | exact match | empty / errors / unanswered | unreadable items (scored as false positives) |
|---|---|---|---|---|---|---|---|---|---|
| longctx (`results/longctx-v1`) | v1 (test) | 58 | 58 | 0.331 (0.203 to 0.465) | 0.331 | 0.240 | 0.172 | 14 / 0 / 0 | 0 |
| longctx (`results/longctx-v2`) | v2 (test) | 10 | 10 | 0.000 (0.000 to 0.000) | 0.000 | 0.000 | 0.000 | 4 / 0 / 0 | 0 |
| nl2cypher (`results/nl2cypher-v1`) | v1 (test) | 58 | 58 | 0.170 (0.069 to 0.264) | 0.170 | 0.133 | 0.155 | 47 / 0 / 0 | 0 |
| nl2cypher (`results/nl2cypher-v2`) | v2 (test) | 10 | 10 | 0.000 (0.000 to 0.000) | 0.000 | 0.000 | 0.000 | 5 / 0 / 0 | 0 |
| oracle-cypher (`results/oracle-cypher-v1`) | v1 (test) | 58 | 58 | 1.000 (1.000 to 1.000) | 1.000 | 1.000 | 1.000 | 0 / 0 / 0 | 0 |
| oracle-cypher (`results/oracle-cypher-v2`) | v2 (test) | 10 | 10 | 0.867 (0.625 to 1.000) | 0.867 | 0.909 | 0.800 | 1 / 0 / 0 | 0 |
| oracle-python (`results/oracle-python-v1`) | v1 (test) | 58 | 58 | 1.000 (1.000 to 1.000) | 1.000 | 1.000 | 1.000 | 0 / 0 / 0 | 0 |
| oracle-python (`results/oracle-python-v2`) | v2 (test) | 10 | 10 | 0.867 (0.625 to 1.000) | 0.867 | 0.909 | 0.800 | 1 / 0 / 0 | 0 |
| rag (`results/rag-v1`) | v1 (test) | 58 | 58 | 0.221 (0.153 to 0.301) | 0.221 | 0.228 | 0.086 | 6 / 0 / 0 | 0 |
| rag (`results/rag-v2`) | v2 (test) | 10 | 10 | 0.000 (0.000 to 0.000) | 0.000 | 0.000 | 0.000 | 0 / 0 / 0 | 0 |
| reference, not a system: each question's best shortcut | v1 (test) | 58 | 58 | 0.549 | 0.549 | | | | |
| reference, not a system: each question's best shortcut | v2 (test) | 10 | 10 | 0.693 | 0.693 | | | | |

Paired differences in macro F1 on discriminative questions (cluster bootstrap by patient, 10,000 resamples, seed 1603):

| a minus b | suite (split) | mean difference | 95% CI | questions (patients) |
|---|---|---|---|---|
| longctx minus nl2cypher | v1 (test) | 0.161 | -0.020 to 0.333 | 58 (16) |
| longctx minus oracle-cypher | v1 (test) | -0.669 | -0.797 to -0.535 | 58 (16) |
| longctx minus oracle-python | v1 (test) | -0.669 | -0.797 to -0.535 | 58 (16) |
| longctx minus rag | v1 (test) | 0.110 | -0.005 to 0.215 | 58 (16) |
| nl2cypher minus oracle-cypher | v1 (test) | -0.830 | -0.931 to -0.736 | 58 (16) |
| nl2cypher minus oracle-python | v1 (test) | -0.830 | -0.931 to -0.736 | 58 (16) |
| nl2cypher minus rag | v1 (test) | -0.052 | -0.178 to 0.064 | 58 (16) |
| oracle-cypher minus oracle-python | v1 (test) | 0.000 | 0.000 to 0.000 | 58 (16) |
| oracle-cypher minus rag | v1 (test) | 0.779 | 0.699 to 0.847 | 58 (16) |
| oracle-python minus rag | v1 (test) | 0.779 | 0.699 to 0.847 | 58 (16) |
| longctx minus nl2cypher | v2 (test) | 0.000 | 0.000 to 0.000 | 10 (7) |
| longctx minus oracle-cypher | v2 (test) | -0.867 | -1.000 to -0.625 | 10 (7) |
| longctx minus oracle-python | v2 (test) | -0.867 | -1.000 to -0.625 | 10 (7) |
| longctx minus rag | v2 (test) | 0.000 | 0.000 to 0.000 | 10 (7) |
| nl2cypher minus oracle-cypher | v2 (test) | -0.867 | -1.000 to -0.625 | 10 (7) |
| nl2cypher minus oracle-python | v2 (test) | -0.867 | -1.000 to -0.625 | 10 (7) |
| nl2cypher minus rag | v2 (test) | 0.000 | 0.000 to 0.000 | 10 (7) |
| oracle-cypher minus oracle-python | v2 (test) | 0.000 | 0.000 to 0.000 | 10 (7) |
| oracle-cypher minus rag | v2 (test) | 0.867 | 0.625 to 1.000 | 10 (7) |
| oracle-python minus rag | v2 (test) | 0.867 | 0.625 to 1.000 | 10 (7) |

Structured (v1) against notes (v2), test split: macro F1 on discriminative questions, with n. "Both" pools the discriminative questions of both suites for systems that ran both (95% CI, cluster bootstrap by patient). On v2 the oracles can only return what the note extractor found.

| system | v1, structured | v2, notes | both (95% CI) |
|---|---|---|---|
| longctx | 0.331 (58) | 0.000 (10) | 0.283 (0.168 to 0.402), n 68 |
| nl2cypher | 0.170 (58) | 0.000 (10) | 0.145 (0.055 to 0.228), n 68 |
| oracle-cypher | 1.000 (58) | 0.867 (10) | 0.980 (0.941 to 1.000), n 68 |
| oracle-python | 1.000 (58) | 0.867 (10) | 0.980 (0.941 to 1.000), n 68 |
| rag | 0.221 (58) | 0.000 (10) | 0.189 (0.124 to 0.260), n 68 |

Discriminative test questions over the suites: 58 (v1) + 10 (v2) = 68; the plan's floor for v1 and v2 together is at least 62: met.

NL→Cypher (targets from the proposal: macro F1 ≥ 0.75 on discriminative questions, Cypher hallucination rate ≤ 0.05; rates over all questions of the split, first attempt unless marked). Questions without a query cannot hallucinate, so the hallucination target is judged on the rate among the queries written, and not at all on a partial run unless it is already missed:

| run | macro F1, discriminative | F1 target | hallucination rate | among queries written | hallucination target | no query produced | after one repair: hallucination / no query | syntax / runtime error / empty result | EXPLAIN agreement |
|---|---|---|---|---|---|---|---|---|---|
| nl2cypher (`results/nl2cypher-v1`) | 0.170 | not met | 0.000 | 0.000 | met | 0.000 | 0.000 / 0.000 | 0.103 / 0.000 / 0.741 | 1.000 |
| nl2cypher (`results/nl2cypher-v2`) | 0.000 | not met | 0.000 | 0.000 | met | 0.000 | 0.000 / 0.000 | 0.400 / 0.000 / 0.200 | 1.000 |

Baselines (reported, no target):

| run | unreadable replies | long context: prompts truncated, macro F1 on the untruncated questions (all) |
|---|---|---|
| longctx (`results/longctx-v1`) | 6 | 34 of 58, 0.329 |
| longctx (`results/longctx-v2`) | 0 | 1 of 10, 0.000 |
| rag (`results/rag-v1`) | 3 | n/a |
| rag (`results/rag-v2`) | 0 | n/a |

A long-context prompt counts as truncated when its build dropped the record's oldest lines for the budget or the server's prompt token count reached num_ctx. A prompt that only tokenised more densely than the calibrated characters-per-token ratio is not: it fit. The code frozen before the runs also counted those (14 of 58 longctx-v1 prompts and 3 of 58 rag-v1 prompts, none of which reached num_ctx), which gave 42 of 58 truncated and 0.302 on 16 untruncated questions for longctx-v1; scoring was corrected on 2026-12-11 after an audit, from the committed predictions with no model call (docs/runs.md, Deviations). Headline F1 is unchanged.

LLM rows with `qwen3:30b-a3b-instruct-2507-q4_K_M` (digest `19e422b02313`): One run of one local model, `qwen3:30b-a3b-instruct-2507-q4_K_M` (4-bit quantised, as its tag says), through Ollama at temperature 0, seed 16; the proposal's targets did not assume a local model.

The reference row answers each question with the shortcut answer (D26) closest to gold; no system ran. Discriminative only means no shortcut gives exactly the gold answer, so a score near that row cannot tell multi-hop reasoning from the shortcut (per template: docs/questions.md).

**Post-hoc (added after the runs).** Two measures were added on 2026-12-11, after the frozen test-split runs, because the frozen ones missed something. They sit next to the numbers above and replace none of them (docs/runs.md, "Post-hoc measures").

Cypher join shape (no model calls: the committed queries re-read). The frozen hallucination rate checks only that each label, relationship type and property exists. This checks each relationship pattern whose two endpoint labels are known against the (source label, type, target label) triples of the graph's schema; a query with a pattern that exists only reversed (wrong direction) or not at all (wrong endpoints) is a join-shape error. A pattern the check cannot place is unchecked and lowers coverage, and an error in it is not counted: an endpoint with no label in its scope (each UNION branch is its own scope, and a WITH keeps only the variables it lists, so a name used again after it is a new, unlabelled node), no relationship type, a path longer than one hop, or a relationship next to a node pattern the check cannot read. Rates over all questions of the split:

| run | hallucination rate, first attempt (frozen) | join-shape error rate, first attempt | queries with a wrong direction / with wrong endpoints (a query can have both) | first-attempt queries that returned nothing, with a join-shape error | after one repair: join-shape error rate | patterns checked (coverage) |
|---|---|---|---|---|---|---|
| nl2cypher (`results/nl2cypher-v1`) | 0.000 (0 of 58) | 0.586 (34 of 58) | 11 / 33 | 32 of 43 | 0.586 (34 of 58) | 370 of 371 (0.997) |
| nl2cypher (`results/nl2cypher-v2`) | 0.000 (0 of 10) | 1.000 (10 of 10) | 10 / 10 | 2 of 2 | 1.000 (10 of 10) | 72 of 110 (0.655) |

Suite v2 on one basis: gold concepts. The frozen v2 runs score answers as codes, and the injected notes the baselines read hold no codes, so RAG and long context could score only by recalling exact codes. The post-hoc runs below are the same two baselines (same model, settings, render and retrieval) with an answer prompt that asks for concept names, frozen in `PROMPTS_posthoc.lock` before their model calls. A name counts as a gold concept when, ignoring case, spacing and punctuation, it equals the concept's display, one of its surface forms in the note vocabulary (held-out forms included) or a display its code has in the cohort FHIR; any other name is a false positive. NL→Cypher answers with codes; a code that is a gold concept's code counts as that concept, which is the same as its code score.

| system (run) | answers | macro F1, discriminative (95% CI, cluster bootstrap by patient) | macro F1, all | exact match | empty / errors / unanswered | false positives, summed over questions | frozen run, scored as codes |
|---|---|---|---|---|---|---|---|
| nl2cypher (`results/nl2cypher-v2`, codes on the concept basis; equal to its code score) | codes | 0.000 (0.000 to 0.000) | 0.000 | 0.000 | 5 / 0 / 0 | 460 | 0.000 |
| longctx-names (`results/longctx-v2-names`, post-hoc run) | names | 0.200 (0.000 to 0.455) | 0.200 | 0.100 | 2 / 0 / 0 | 18 (names matching no gold concept: 13) | 0.000 |
| rag-names (`results/rag-v2-names`, post-hoc run) | names | 0.427 (0.222 to 0.647) | 0.427 | 0.200 | 2 / 0 / 0 | 15 (names matching no gold concept: 11) | 0.000 |

Paired differences on the gold-concept basis (discriminative v2 questions; cluster bootstrap by patient, 10,000 resamples, seed 1603):

| a minus b | mean difference | 95% CI | questions (patients) |
|---|---|---|---|
| longctx-names minus rag-names | -0.227 | -0.425 to -0.050 | 10 (7) |
| nl2cypher minus longctx-names | -0.200 | -0.455 to 0.000 | 10 (7) |
| nl2cypher minus rag-names | -0.427 | -0.647 to -0.222 | 10 (7) |

Post-hoc baseline runs: longctx-names: 0 unreadable replies, 1 of 10 prompts truncated (macro F1 on the untruncated questions 0.222); rag-names: 0 unreadable replies, 0 retrieved chunks left out for the budget.

<!-- results:end -->

## Status

| Part | State |
|---|---|
| FHIR R4 bundle → typed graph with provenance | works on the test fixture and on a 25-patient synthetic Synthea cohort (no unresolved references) |
| Time ordering (`PRECEDES`, `NEXT_IN_SERIES`) | works on the test fixture; built for every cohort patient |
| Built-in queries (`timeline`, `events`, `series`, `after`, `explain`) | works on the test fixture. Cypher versions of `timeline`, `events`, `series` and `after` return the same answers as the Python ones in the cases the tests check: for each of the 25 synthetic cohort patients (timelines, label and time-window filters, a spread of codes and anchors), and on the fixture with two added negated events (the negation filter). That shows the two versions agree, not that either is right on the cohort |
| Synthea cohort | 25 synthetic patients committed, with a generator script, a manifest and a stats report |
| Neo4j export (`medigraph neo4j load`) | works on the test fixture and the 25-patient synthetic cohort with Neo4j Community 5.26.35: reading the graph back gives the same content hash, and loading it again creates nothing. Loading the cohort with `--wipe` took 5.2 to 5.6 s (3 runs, local tarball, [docs/neo4j.md](docs/neo4j.md)). A CI job runs these tests against the pinned `neo4j:5.26.35-community` container |
| RDF export (`medigraph export rdf`) | works: a hand-written Turtle and N-Triples writer (rdflib is used only in the tests). Each edge is a direct triple plus an `mg:Edge` resource carrying its provenance. On the 25-patient synthetic cohort graph it wrote 1,346,379 triples (85.7 MB of Turtle, 3.6 s), the number the formula gives, and rdflib parsed the file back to exactly that many triples ([docs/exports.md](docs/exports.md)) |
| PyG export (`medigraph export pyg`) | works: CSV files per node label and per (source label, edge type, target label), plus `meta.json`; on the cohort graph, 21 node files and 68 edge files. Index ranges and per-type counts are tested without torch. `load_heterodata()` builds a PyG `HeteroData` but needs torch and torch_geometric, which medigraph does not install. Its mapping (node counts per label, one `edge_index` of shape [2, E] per edge key) is tested with stand-in torch modules; its test with the real libraries is skipped (in CI and locally), so it has not been run against real torch/PyG |
| PrimeKG link (`medigraph link primekg`) | works on the 25-patient synthetic cohort graph with PrimeKG's `kg.csv` (Chandak, Huang and Zitnik, Sci Data 2023; downloaded locally, no rows committed): exact, case-insensitive names linked 54 of 94 RxNorm concepts (0.574) by at least one ingredient, 47 of them (0.500) by every ingredient, and 16 of 138 SNOMED CT condition concepts (0.116), and added 41 `CONTRAINDICATES` edges. Precision not measured; the links are unreviewed; not clinical advice. It writes a separate file, so the graph the suites run on is unchanged ([docs/primekg.md](docs/primekg.md)) |
| Note extraction | works on medigraph's own injected synthetic notes only (75 templated notes on the 25-patient synthetic cohort): an open dictionary + NegEx-style extractor writes `Mention` nodes with span provenance and a negation flag. Its scores there are largely set by design (see [Evaluation](#evaluation)); it has not been tried on real notes. A MedCAT v2 adapter exists and is tested with a fake object only ([docs/notes.md](docs/notes.md)) |
| Structural evaluation (gold facts from raw FHIR, completeness, code binding) | works on a 25-patient synthetic Synthea cohort: completeness 1.0 and code binding 1.0 on the first gold run, with no fix made in response to it (see [docs/eval-disagreements.md](docs/eval-disagreements.md)) |
| Multi-hop question suite, `medigraph eval run` | suite v1 frozen: 58 structured questions on the 25-patient synthetic cohort, all discriminative, only 10 of them with a temporal join (the plan's 80 questions from 8 templates was missed: 6 templates passed the selection rules). Each question's closest shortcut scores a mean F1 of 0.549. The Python and Cypher oracles agree with gold on every question: a graph construction check, not question answering. Suite v2 frozen: 10 questions about medigraph's own injected synthetic note facts, all discriminative, from one template (the plan's 20 from T05 and T10 was missed: both failed the selection rules), none with a temporal join; 68 discriminative questions over both suites (floor 62, met). On the graph built with the notes, the oracles agree with each other and miss only the 2 of 12 gold items written in held-out forms (F1 0.867), by design. `medigraph eval run --suite v2` and `scripts/run_llm_suite.sh --suite v2` run the note questions; the three LLM systems have run them (next row) |
| Plain-English → Cypher, RAG and long-context baselines | works on suite v1 (58 questions) and suite v2 (10 questions), one run of one local 4-bit model (`qwen3:30b-a3b-instruct-2507-q4_K_M`) through Ollama. NL→Cypher: macro F1 0.170 on discriminative questions (95% cluster-bootstrap CI 0.069–0.264), **target ≥ 0.75 not met**; first-attempt hallucination rate 0.000 (target ≤ 0.05 met) with no query missing. 43 of 58 first-attempt queries ran and returned nothing: the model used real labels and relationship types but in the wrong direction or on the wrong record, which an identifier-level hallucination check does not catch. Baselines (raw FHIR, not the graph): RAG 0.221, long context 0.331 (34 of 58 prompts had their oldest lines dropped; 0.329 on the 24 untruncated questions). All three are below the best-shortcut reference of 0.549. Prompts, model and settings were frozen in `PROMPTS.lock` before any test question was sent ([docs/runs.md](docs/runs.md)). On suite v2 (10 note questions) all three LLM systems score 0.000: NL→Cypher reversed the Mention→Note edge and joined to structured records; for RAG and long context v2 is **not a fair test**, because answers are scored as codes and the injected notes carry no codes, so those two can score only by recalling exact SNOMED/RxNorm codes (a design flaw found after the run, [docs/runs.md](docs/runs.md)). **Post-hoc, added 2026-12-11 after these runs (labelled, not frozen results):** a join-shape check of the committed queries, with no model call, finds that 34 of 58 v1 first-attempt queries (0.586) and all 10 v2 queries have at least one relationship pattern that the graph has only in the other direction or not at all (32 of the 43 empty v1 results are among them). The check could place 370 of the 371 relationship patterns in the v1 queries but only 72 of the 110 in the v2 queries: most v2 queries reuse a variable in a second `UNION` branch or after a `WITH` that dropped it, where it is a new node with no label, so errors in those patterns are not counted. And on v2, the same two baselines asked for concept names instead of codes (a new prompt in its own `PROMPTS_posthoc.lock`; one run each; names scored against the gold concepts' displays and the note vocabulary's surface forms) score RAG 0.427 (95% cluster-bootstrap CI 0.222–0.647) and long context 0.200 (0.000–0.455); NL→Cypher's code answers on the same concept basis score 0.000, the same as its code score. All three are below the suite-v2 best-shortcut reference of 0.693. 10 questions, 7 patients: indicative only |

The full plan is in [docs/PLAN.md](docs/PLAN.md).

## Background

This repo builds the system described in the proposal
[*Medigraph: A Patient-Centric Clinical Knowledge Graph for Multi-Hop Reasoning over FHIR*](https://chandravikram.com/papers/16-medigraph).
A source-checked list of corrections to that proposal, including related work it should cite, is in
[docs/paper-corrections.md](docs/paper-corrections.md).

## Licence

Apache-2.0. See [LICENSE](LICENSE).
