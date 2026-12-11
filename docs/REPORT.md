# Overnight report: M3 to M8

Branch `night/m3-m8`, 2026-12-11. Draft PR:
https://github.com/supermax01/medigraph/pull/1 (not merged; merging is yours).

**All data is synthetic** (Synthea, plus notes medigraph wrote itself). Nothing here is clinically
validated.

**How to read this report.** The first four parts tell the story in plain words: what we set out to
do, what we did, what we found, and what happens next. The numbered sections 1 to 10 below them are
the detailed record. They follow [IMPLEMENTATION.md](IMPLEMENTATION.md) section 7, items 1 to 10, in
order, and the story parts refer to them as "section N below".

Key facts are mirrored in [results/final/summary.json](../results/final/summary.json); its milestone
list stops at the post-hoc evaluations (`72ab8be`) and does not cover the report or the audit fixes. In
the numbered sections, each number names the committed file it comes from; each story part ends with a
Sources line instead. A few numbers cannot come from a committed file (CI results, test collection
counts, disk use, running processes, dollar prices). Those are marked **(not in a committed file)**
with how they were measured.

## What we set out to do

### The project

Medigraph is an open pipeline that turns one patient's health record into a typed knowledge graph.
The input is a FHIR R4 bundle. FHIR is the HL7 standard for exchanging health records: each fact (a
visit, a diagnosis, a lab result, a prescription) is a JSON "resource", and a bundle holds one
patient's resources. Each patient fact becomes an event node. Each code becomes a concept node shared
between patients: SNOMED CT for clinical findings, RxNorm for drugs, LOINC for lab tests, CVX for
vaccines. Practitioners and organizations become provider nodes. Every edge carries provenance: the
resource or note text that justifies it. The graph can be queried in Cypher, the query language of the
Neo4j graph database, or with plain-English questions that a language model turns into Cypher
("NL→Cypher"). An evaluation suite measures how complete and correct the graph is, and how well
multi-hop questions (questions that must follow several links) get answered.

The design comes from the proposal *Medigraph: A Patient-Centric Clinical Knowledge Graph for
Multi-Hop Reasoning over FHIR* (portfolio paper 16, linked from the README). A source check
([paper-corrections.md](paper-corrections.md)) found all 13 references real, six factual errors and
three claims that go too far in the text, and five design problems. The build fixes the design
problems: for example, it binds to source codes instead of licensed UMLS concept ids, and it tests
notes with injected facts that exist only in the notes.

### Where things stood, and the night's goal

M0 to M2 were done: the graph model, FHIR parser, reference resolution, concept nodes, provenance and
`medigraph build`, two time chains (`PRECEDES` from visit to visit, and `NEXT_IN_SERIES` between
repeats of the same coded event, such as one lab test or one drug) and `medigraph query`. There were
57 tests, on a small hand-made fixture (one patient bundle plus a practitioner bundle) and small inline
bundles. Nothing had run on a cohort; Neo4j, notes, evaluation and NL→Cypher were plans. The night's
goal was to turn this one-patient demo into a measured system on a synthetic cohort made with Synthea
(an open generator of realistic fake patient records), without overstating anything.

| milestone | planned work |
|---|---|
| M3, M3e | 25 Synthea patients from fixed seeds, committed; gold structural facts and scores |
| M4 | Neo4j loader; Cypher twins of the Python queries must agree; a CI job on live Neo4j |
| M5 | synthetic facts written only into notes; an open dictionary + negation extractor |
| M6 | question suites with gold answers, two oracles, `medigraph eval`; v1 (M6a), v2 (M6b) |
| M7 | NL→Cypher with a schema checker; RAG and long-context baselines; one local model |
| M8 | stretch: RDF and PyG exports; a PrimeKG link adding `CONTRAINDICATES` edges |

For M8: RDF is the W3C triple format that SPARQL tools read; PyG (PyTorch Geometric) is a library for
graph neural networks; PrimeKG is a public biomedical knowledge graph with drug-disease
contraindications.

**Order change.** M5 moved after suite v1 was frozen (locked by hash so it cannot change) and the
NL→Cypher code was done, so model runs could start without waiting for notes: M3 → M4 → M6a → M7
code → NL→Cypher run, then M5 → M6b and the baseline runs, with M8 while runs finished. **Minimum
morning deliverable:** M3, M3e and M4 green, plus a frozen suite v1; the rest was a bonus. Work was to
land as a draft pull request from branch `night/m3-m8`.

### Targets

The targets come from the proposal's Table 1, as adapted in [PLAN.md](PLAN.md) "Evaluation": code
binding is to source codes instead of UMLS CUIs, and completeness is split into structured and
note-only. Gold is the reference answer, computed from raw FHIR and the note seeds.

| metric | what it measures | target |
|---|---|---|
| structured completeness | share of gold structured facts found as nodes and edges | ≥ 0.95 |
| code-binding accuracy | share of event nodes linked to exactly the right system and code | ≥ 0.90 |
| note-only completeness | share of facts that exist only in notes and were recovered | reported |
| multi-hop F1 | set-F1 over 100 questions, each needing ≥ 3 graph steps | ≥ 0.75 |
| hallucination rate | first-try queries using a label, edge or property the graph lacks | ≤ 0.05 |
| baselines | the same questions answered by RAG and by long context | reported |

F1 is the harmonic mean of precision (the share of returned answers that are right) and recall (the
share of right answers returned), from 0 to 1. Macro F1 is the mean of per-question F1, reported with
a 95% confidence interval (CI) from a cluster bootstrap by patient: whole patients are resampled
10,000 times, because one patient's questions are related. Per-template F1 is marked indicative. RAG
(retrieval-augmented generation) gives the model the best-matching chunks of the patient's record;
long context gives it the whole record, with the oldest lines dropped if it does not fit
(truncation). Few-shot examples are worked question-answer pairs placed in every prompt.

The 100 questions were planned as suite v1 (80 structured, 10 from each of 8 templates) and suite v2
(20 note questions from templates T05 and T10). Each template declares 2 or 3 shortcuts: simpler wrong
readings, such as dropping the time filter. A question is discriminative when its gold answer differs
from every shortcut's answer; that only means no shortcut gives exactly the gold answer. Headline F1
uses only discriminative questions, with a floor of 50 of them in v1 and 62 over both suites. Two
oracles, hand-written answering programs per template (one in Python, one in Cypher), must agree with
each other and, on structured questions, with gold, unless a miss is a logged disagreement; on note
questions their score depends on the extractor and is only reported. An oracle score is a consistency
check of the graph, not question answering.

### Ground rules

- **Gold is separate code.** It reads raw FHIR and note seeds, never the graph, and imports only the
  standard library and itself (checked by tests). Disagreements are logged; gold is never hand-edited
  to match the graph.
- **Frozen before use.** Suites and prompts are hashed into lock files, committed before any test
  question goes to a model; `medigraph eval` refuses to score if a hash changes. Few-shot examples and
  smoke runs use dev questions only, from templates that share no relationship path with a test
  template, and all three systems get the same 4 examples.
- **Replayable, unchanged model calls.** Temperature 0, seed 16, each completion cached by a hash of
  model, settings and prompt; CI replays the cache. LLM runs are capped at 4 hours. After the first
  test call, model, context size and prompts stay fixed; any change is logged as a deviation.
- **Honest reporting.** Missed targets are reported as missed, with no rounding; a failed step is
  reported as "not measured", not filled in. Every results file carries `data_label: "synthetic"`,
  and status lines never say "validated". Each milestone is reviewed before it counts as done, and
  every confirmed finding gets a regression test.
- **Everything inside the repo.** mise pins Java and Python; Synthea, a Neo4j 5.26.35 tarball and a
  second, repo-local Ollama server keep their files in the repo. Nothing is installed globally.
- **Stop rules.** CI never stays red (3 fixes or 30 minutes, then revert). When a time gate passes
  with its step unfinished, the largest green subset lands and the gap is written down. The M8 parts
  are cut first, then the MedCAT adapter, the two baseline runs, and notes last; M3, M3e, M4, M6a, the
  M7 code and the NL→Cypher run are never cut.
- **No money, no merge.** All model calls are local. Anything needing money, a licence, a key or a
  permission change, and merging the pull request, is left to you under "Needs you".

Sources: [PLAN.md](PLAN.md), [paper-corrections.md](paper-corrections.md),
[IMPLEMENTATION.md](IMPLEMENTATION.md) sections 0 to 5, [questions.md](questions.md), `git log`.

## What we did

The night ran as a chain of milestones, each ending in one or two commits on branch `night/m3-m8`,
listed here in commit order. One change to the planned order: all three v1 model runs finished before
the notes work (M5) landed.

**Plan and toolchain** (`ef0e820`, done). The night's plan ([IMPLEMENTATION.md](IMPLEMENTATION.md)),
plus a `mise.toml` that pins Java 21 and Python 3.12 and keeps the uv, Ollama, Neo4j and PrimeKG
caches inside the repo (gitignored).

**M3 and M3e: cohort and structural gold** (`3a14e67`, done). 25 synthetic patients from a seeded,
single-threaded Synthea v4.0.0 run, slimmed (Claim, ExplanationOfBenefit and Provenance resources
removed) and committed as gzipped FHIR bundles; their graph has 26,477 nodes and 113,691 edges.
Structured completeness and code binding were 1.0 on the first gold run (finding 1 says what that
shows). CI failed on this commit only, because the test temp folder does not exist on a fresh
checkout; the next commit (`178f932`) creates it.

**M4: Neo4j** (`ee47106`, done). A loader puts the graph into Neo4j (5.2 to 5.6 s for the cohort).
Cypher twins of four Python queries agree with them in the cases tested. A separate CI job runs Neo4j
and fails, rather than skips, when it is missing.

**M6a: suite v1** (`519d25f`, partial). 58 discriminative questions over 16 patients, frozen before
any model saw a test question; both oracles score 1.0 on them. Target 80: **missed**.

**M7 code and v1 runs** (`b4dc817` and `62e9021`, done; target missed). NL→Cypher with one repair
round, a static checker that gives the hallucination rate, and two baselines that read raw FHIR, not
the graph: RAG, with the 8 best-matching 20-line chunks of the record, and long context. Prompts,
few-shot set, model and settings were frozen in `PROMPTS.lock`. Dev-only smoke runs projected about
0.75 h for the test split, under the 4 h cap, so neither fallback (a smaller model, a shorter context)
fired. The planned model, `qwen3:30b-a3b-instruct-2507-q4_K_M` (4-bit, 30B parameters in total, about
3B active), ran each system once in 47.4 min of model time. Macro F1: NL→Cypher 0.170 (target ≥ 0.75),
RAG 0.221, long context 0.331 (findings 2 and 3).

**M5: notes** (`53a743b`, done). 75 synthetic notes holding 179 facts found only in the notes (53 of
them negated), from 27 concepts and 87 surface forms; 28 forms (32%) are held out of the extractor's
dictionary on purpose. An open dictionary-plus-negation extractor reads them (finding 5). The default
graph is unchanged, so the v1 results still replay.

**M6b: suite v2, and its runs** (`7a4590c` partial, `3cef25a` done; target missed). 10 note questions
over 7 patients, frozen in their own lock. The oracles score 0.867; both misses are held-out wordings,
by design. Target 20: **missed**. v1 and v2 together have 68 discriminative questions, above the floor
of 62. In 10.2 min of model time all three systems scored 0.000 on v2; after the run this was found
not to be a fair test (finding 4), and the frozen scoring was kept.

**M8: extras** (`c9c32d2`, partial). An RDF export (1,346,379 triples, parsed back by rdflib) and PyG
CSV files; the PyG `HeteroData` loader has not run against real torch/PyG. An exact-name PrimeKG link
added 41 `CONTRAINDICATES` edges; its precision is not measured (finding 7).

**Post-hoc evaluations** (`72ab8be`, done). Two measures, decided on after the frozen results had been
seen, so they are labelled post-hoc and are not results of record; they replace no frozen number and
changed no frozen file. A **join-shape check** (no model calls) tests each relationship pattern in the
committed NL→Cypher queries against the graph's real (label, relationship, label) triples (finding
2). **Suite v2 scored by concept name** is one new run of each baseline, asked for names instead of
codes under its own prompt lock (finding 4). That lock was committed in the same commit as the runs,
so git cannot show the prompt came first (that rests on [runs.md](runs.md)), and the name table was
locked only after these runs.

### Main changes from the plan, and why

- **Suite v1 has 58 questions from 6 templates, not 80 from 8.** Five of the eight planned templates
  failed the selection rules (at least 3 steps, 20 candidates, half of them discriminative); finding 6
  explains why. Reserves are backup templates; the plan had three (R1 to R3). R1 and R3 replaced T01
  and T02; R4, written during the night after the planned templates failed and before its own counts
  were computed, replaced T03. T06 and T08 were dropped, with no passing reserve left. T04's 27
  candidates came from only 5 patients, so the per-patient caps (at most 2 per template and 6 in all)
  left room for only 8 T04 questions.
- **Suite v2 has 10 questions, not 20.** T05 failed (ignoring negation gives the gold answer for 35 of
  58 candidates) and was replaced by reserve R7, whose pass was predictable from how the notes were
  injected. T10 failed (dropping the time filter gives gold for 535 of 617) and was dropped when its
  reserve R8 also failed. R4 to R8 were written after the planned templates failed and before their
  own counts were computed. An early v1 selection pass with a broader shortcut set passed only 28
  questions and was reverted to the plan's rule as written.
- **`SUGGESTS` deferred:** the soft "event suggests event" edge is not built. **MedCAT** (a clinical
  concept extractor) is bring-your-own: the adapter needs your own `medcat>=2` and licensed model
  pack, is not a packaged extra, and is tested with a fake object only.
- **Smaller changes** (section 5 below): a cap of 4,000 resources per patient, set after measuring;
  one Synthea thread, because two default-pool runs differed in 1 of 27 files; no family-history note
  concepts, because neither the cohort nor Synthea's modules has such a code and codes may not be
  typed from memory (27 concepts remain; at least 20 were required); one plan caveat sentence proved
  false and was reworded. The Synthea jar is the v4.0.0 release (sha256 checked), but it writes
  `v3.4.0-18-ga07a65555` into its output.

### The report and the independent audit

The report was committed at `5649a22`; that commit also moved the tool download script out of a
gitignored folder, so a fresh clone can use it. Gemini, at xhigh effort, then audited the branch at
`5649a22` in a read-only clone with no remote (fixes in `f57eb55`, report update in `8d822d2`). Each of
its 24 findings went to a separate verifier told to refute it; all 24 held, most at a lower severity
than claimed. 19 were fixed, 1 in part, and 4 were disclosed instead; each fix has a regression test.
Its verdict: the headline F1 numbers and the missed targets stand; the long-context truncation figures
and the claim that the v2 few-shot examples share no patient with a test question did not.
- **Fixed:** converter edge cases absent from the cohort (G7 to G9), the Cypher checker's write gate,
  PyG export order, PrimeKG checks, replay tests and reproducibility scripts. **Disclosed, not changed**
  (a change would alter frozen files): one few-shot example shares a patient with v2-004 and v2-005,
  and the baselines' rendering of the record prints dates only.
- **One scoring correction**, from the committed predictions with no model call: prompts that only
  tokenised more densely than the calibrated characters-per-token ratio had been counted as truncated,
  though none reached the context limit. Long context v1 now has 34 of 58 prompts truncated (was 42);
  RAG v1 prompts flagged as possibly cut went from 3 to 0. No headline F1 changed, and no frozen
  prediction, cache, lock, prompt, gold file or graph hash changed.

### Time and CI

From an assumed 00:00 start, commits ran to the audit fixes (12:57) in 12 h 57 min (section 8 below);
report updates followed. On that start, every plan gate was met early (the M7 code,
due by T+11:30, landed at 05:06), and nothing was cut or blocked. CI passed on every commit through
the audit fixes (`f57eb55`) except M3's, which the next commit fixed (section 1 below). CI results
are from `gh run list --branch night/m3-m8` **(not in a committed file)**.

Sources: `git log` of `night/m3-m8`; `gh run list` for CI **(not in a committed file)**; sections 1 to
5 and 8 below; [runs.md](runs.md) (with its Deviations table); [questions.md](questions.md);
[notes.md](notes.md); [primekg.md](primekg.md); [exports.md](exports.md);
[data/cohort/README.md](../data/cohort/README.md); `results/*/metrics.json`.

## What we found

### Results against the targets

| metric | target | measured | result |
|---|---|---|---|
| structured completeness | ≥ 0.95 | 1.000 (142,411 of 142,411 gold facts) | met |
| code binding, exact | ≥ 0.90 | 1.000 (24,474 of 24,474 event nodes) | met |
| multi-hop F1, NL→Cypher, v1 (58 questions) | ≥ 0.75 | 0.170 (95% CI 0.069–0.264) | **not met** |
| multi-hop F1, NL→Cypher, v2 (10 note questions) | ≥ 0.75 | 0.000 | **not met** |
| Cypher hallucination rate | ≤ 0.05 | 0.000 (v1 0 of 58, v2 0 of 10) | met (finding 2) |
| multi-hop suite size | 100 questions | 68 (58 in v1, 10 in v2) | **not met** |
| discriminative questions, v1 and v2 | ≥ 62 (floor) | 68 | met |
| note-only completeness | reported | 0.675 (85 of 126 present facts) | no target |

With no target: RAG 0.221 and long context 0.331 on v1, both 0.000 on v2; oracles 1.000 and 0.867.
The best-shortcut reference (per question, the best of the near-miss answers written for its template,
scored against gold; not a system) scores 0.549 on v1 and 0.693 on v2.

### 1. The converter agrees with independent gold on Synthea, but that is weak evidence

**Finding.** The graph holds every structured fact gold expects and binds every event to the right
code. **Evidence.** The first gold run ever already scored 1.0 on both, and no converter fix was made
in response. A later run against the converter as it was before this work gave exact code binding
0.99571 (24,369 of 24,474; all 105 misses were CarePlans, bug G0, fixed before gold existed). A
crafted bundle of unusual shapes scored completeness 0.946 and exact binding 0.889. **Meaning.** Gold
was written by the same author, from the same spec, in the same session, so it is independent at the
code level only. The spec gold follows was written after reading the converter and, where the plan
was silent (code elements per type, start-time elements, the note's date), mostly follows the
converter's choices. Synthea's FHIR is regular and well formed, so near-1.0 scores mostly show that
two readings of clean data agree. The other converter bugs found (G1 to G9) came from crafted bundles,
reviews or the audit; none occurs in the cohort. The oracles' 1.000 on v1 (Python and Cypher agree on
all 58 test and 30 dev questions) is the same kind of evidence.

### 2. NL→Cypher fails mainly by joining real names the wrong way, not by inventing names

**Finding.** NL→Cypher scored 0.170 on v1, yet its queries used no made-up names: hallucination rate
0.000. **Evidence.** On v1, 6 of 58 first attempts had a syntax error and 52 ran; 43 returned nothing
(an empty-result rate of 0.741 over all 58) and 9 returned rows. The post-hoc join-shape check found
34 of 58 queries (0.586) joining two labels in a direction or pair the graph never has, for example
`(:Encounter)-[:PRESCRIBED]->(:MedicationRequest)` where the graph has
`(:Patient)-[:PRESCRIBED]->(:MedicationRequest)-[:DURING]->(:Encounter)`. 32 of the 43 empty queries
had such an error (the other 11 had none the check can see); the 9 that returned rows had none. The
one repair round, which runs only after a failure the frozen checks can see (the 6 syntax errors),
raised F1 from 0.155 to 0.170 but left the join-shape error rate at 0.586. By template, NL→Cypher
scored 0.900 on T07, 0.085 on T09 and 0.000 on R1, R3, R4 and T04. On v2, 4 of 10 first attempts had
a syntax error, and all 10 had a join-shape error, counted on the 72 of 110 patterns the check could
place. **Meaning.** The hallucination metric checks only that names exist, so it cannot see this
failure: met as defined, it says nothing about whether queries are right. The join-shape rate is
post-hoc.

### 3. On v1, no LLM approach clearly beat another, and none beat the shortcut reference

**Finding.** Long context scored highest on v1, but the three LLM systems are not clearly apart.
**Evidence.** Long context 0.331 (CI 0.203–0.465), RAG 0.221 (0.153–0.301), NL→Cypher 0.170
(0.069–0.264). Every paired difference among the three has a CI that includes 0: long context minus
RAG 0.110 (-0.005 to 0.215), long context minus NL→Cypher 0.161 (-0.020 to 0.333). Long context
dropped the oldest record lines in 34 of 58 prompts, yet its 24 untruncated questions scored 0.329,
about the same as all 58. On v1, RAG returned 3 unreadable replies and long context 6. The baselines'
render of the record prints dates only, so an exact tie in time is not visible; this caps a perfect
reader at about 0.75 on question v1-022, about 0.004 of v1 macro F1. The best-shortcut reference,
0.549, is above all three. **Meaning.** Truncation shows no clear effect, but the untruncated
questions come from patients with smaller records, so this is not a controlled comparison. Fairness
cuts both ways: the baselines retrieve only from the patient's own record, in a compact render, which
helps them; long context loses the oldest lines, which hurts it; all three systems get the same 4
few-shot examples. With this one local model, queries written by the model scored below the
raw-record baselines on v1, though no paired difference excludes 0.

### 4. The frozen note questions (v2) are not a fair test

**Finding.** All three LLM systems scored 0.000 on the 10 frozen v2 questions, which ask about facts
that exist only in notes. **Evidence.** v2 answers are scored as codes, and the injected notes hold no
codes. RAG and long context read only note text, so they could score only by recalling exact SNOMED CT
or RxNorm codes. NL→Cypher could reach the codes through the note mentions, but its frozen prompt tells
it to end on the record's coded concept; every v2 query reversed the Mention→Note link and hung notes
off encounters instead of patients. A post-hoc rerun that asked the baselines for concept names gave
RAG 0.427 (0.222–0.647) and long context 0.200 (0.000–0.455); NL→Cypher on the same basis stays 0.000.
On that basis NL→Cypher minus RAG is -0.427 (-0.647 to -0.222) and long context minus RAG is -0.227
(-0.425 to -0.050), and the v2 best-shortcut reference, 0.693, is above every name score. One few-shot
example shares a patient with v2-004 and v2-005. Without v2-004, every frozen run stays 0.000, RAG by
name drops to 0.363, long context by name rises to 0.222, and the oracles drop to 0.852 (section 2
below has the rest). **Meaning.** The frozen v2 scores say nothing about how well the baselines read
notes. The name-scored numbers are post-hoc, from 10 questions on 7 patients and one template, and
are not results of record.

### 5. The note extractor's numbers are set by design

**Finding.** The dictionary-and-negation extractor finds every fact written in a form it knows and
none written in a held-out form. **Evidence.** Present facts: display forms 40 of 40, synonyms 45 of
45, held-out forms 0 of 41, so 85 of 126 (0.675). Negated facts: 35 of 53 (0.660), held-out 0 of 18.
Negation accuracy (35 of 35) is 1.0 by construction, and mention precision (120 of 120) is near 1 by
construction. **Meaning.** Held-out forms (lay terms, abbreviations, misspellings, brand names) are
kept out of the dictionary on purpose, and we wrote the notes from fixed sentence frames, so the
overall rate roughly equals the share of non-held-out forms. It is a design check and an upper bound,
not a measure of reading real notes. The v2 oracles score 0.867 for the same reason: they miss exactly
the two facts written in held-out forms.

### 6. Synthea's data limits the question suite

**Finding.** Most planned temporal questions cannot tell a correct graph walk from a shortcut on this
data. **Evidence.** Synthea stamps a visit's labs and vaccines with the visit's start, so "the event's
own time" gives the gold answer (T02 53 of 65, T06 674 of 674). Most codes are recorded once, so
dropping the time filter gives it too (T03 1,300 of 1,320, T08 66 of 67). **Meaning.** Only the 10
T09 questions in v1 have a temporal join, and v2 has none. Discriminative is a weak bar: the closest
shortcut still averages F1 0.549 on v1, and in 20 of the 58 questions it scores 0.75 or more.

### 7. PrimeKG links cover part of the cohort, and their precision is unmeasured

**Finding.** Exact-name matching links about half the drugs and few conditions to PrimeKG.
**Evidence.** 54 of 94 RxNorm drug concepts (0.574) link at least one ingredient, 47 every
ingredient; 16 of 138 SNOMED CT condition concepts (0.116) link. This adds 41 contraindication edges,
from 21 drugs to 7 conditions. Most unmatched ingredient names (28 of 39) keep a salt or form word,
such as "metoprolol succinate"; most of the cohort's condition codes are social or history findings
with no disease counterpart. **Meaning.** No link was checked by a person, so precision is unknown.
These links are a demo, not a validated resource.

### 8. What this means for the proposal's claims, on this setup

- **Held, with caveats.** On the 25 Synthea bundles, the graph kept every structured fact gold checks
  and bound every event to the code gold expects. This mostly shows that two readings of clean data
  agree, not that the converter is right in general (finding 1). Hand-written per-template queries
  over the graph reproduce gold on every v1 question (oracles 1.000, Python and Cypher agreeing): a
  consistency check of the graph, not question answering. The hallucination target was met as
  defined.
- **Did not hold.** NL→Cypher reached 0.170 on v1 and 0.000 on v2, not 0.75. The suite has 68
  questions, not 100.
- **Not shown.** That the graph route beats RAG and long context. On v1 long context scored highest,
  and no paired difference among the three excludes 0; on the post-hoc v2 name basis, RAG scored
  above NL→Cypher. The proposal's claim that such questions are "unanswerable" with RAG or long context
  was already too strong; both answered some. Graph versus baselines on note facts was not tested
  fairly (finding 4).
- **Scope.** All data is synthetic, and nothing is clinically validated. Every LLM result comes from
  one local 4-bit model (qwen3 30B-A3B) at temperature 0, run once. PLAN.md's default provider, Claude,
  was not run (it needs a paid key), and the proposal's targets did not assume a local model.

Sources: sections 2 to 5 below; `results/*/metrics.json` and `posthoc.json`; the README results block
(paired differences, unreadable replies); [runs.md](runs.md); [questions.md](questions.md);
[notes.md](notes.md); [eval-disagreements.md](eval-disagreements.md); [eval-spec.md](eval-spec.md);
[primekg.md](primekg.md).

## What happens next

**Needs you** (section 9 below): review the draft PR and merge it if you accept it. Optional: an
Anthropic re-run (token counts and a cost estimate are in section 9, but `AnthropicBackend` must be
fixed first) and a MedCAT run with your own licensed pack. Review the 30-link PrimeKG sample, decide
on the portfolio page, and decide whether to delete the downloads (the 19 GB model, `kg.csv`).

**Next steps** (section 10 below), in order: review the PR; grow the suite toward 100 questions with
templates whose shortcuts differ from gold on Synthea data; fix the v2 scoring basis in a new lock
before any new frozen v2 run; tune NL→Cypher on dev questions only, under a new prompt lock, and report
it as a new, labelled run; optionally fix `AnthropicBackend` and re-run; measure PrimeKG link
precision; free disk.

## 1. Milestones

Commit SHAs and times are from `git log`. CI runs and results are from `gh run list --branch
night/m3-m8` **(not in a committed file)**. Every run from M4 on has 3 jobs: test (3.12), test (3.13)
and neo4j. Status and figures are from [PLAN.md](PLAN.md) "Milestones" and `results/*/metrics.json`.

| milestone | status | commit | CI run | CI | test files / functions added |
|---|---|---|---|---|---|
| plan and preflight | done | `ef0e820` | [48718829539](https://github.com/supermax01/medigraph/actions/runs/48718829539) | success | - |
| M3 Synthea cohort + M3e structural gold | done | `3a14e67` | [48727989605](https://github.com/supermax01/medigraph/actions/runs/48727989605) | **failure** | 8 / 95 |
| M3 CI fix | done | `178f932` | [48728352378](https://github.com/supermax01/medigraph/actions/runs/48728352378) | success | 0 / 0 |
| M4 Neo4j | done | `ee47106` | [48735828796](https://github.com/supermax01/medigraph/actions/runs/48735828796) | success | 3 / 66 |
| M6a suite v1 | **partial**: 58 of 80 questions | `519d25f` | [48749002667](https://github.com/supermax01/medigraph/actions/runs/48749002667) | success | 8 / 72 |
| M7 code | done | `b4dc817` | [48760444250](https://github.com/supermax01/medigraph/actions/runs/48760444250) | success | 7 / 86 |
| M7 v1 runs | done; F1 target **missed** | `62e9021` | [48768488085](https://github.com/supermax01/medigraph/actions/runs/48768488085) | success | 0 / 0 |
| M5 notes | done | `53a743b` | [48778058383](https://github.com/supermax01/medigraph/actions/runs/48778058383) | success | 6 / 86 |
| M6b suite v2 | **partial**: 10 of 20 questions | `7a4590c` | [48790340423](https://github.com/supermax01/medigraph/actions/runs/48790340423) | success | 5 / 50 |
| M7 v2 runs | done; F1 target **missed** | `3cef25a` | [48792660602](https://github.com/supermax01/medigraph/actions/runs/48792660602) | success | 0 / 0 |
| M8 extras | **partial**: HeteroData loader not run, PrimeKG precision not measured | `c9c32d2` | [48801780342](https://github.com/supermax01/medigraph/actions/runs/48801780342) | success | 3 / 45 |
| post-hoc evals (labelled) | done | `72ab8be` | [48817385681](https://github.com/supermax01/medigraph/actions/runs/48817385681) | success | 4 / 51 |
| this report | done | `5649a22` | [48825004921](https://github.com/supermax01/medigraph/actions/runs/48825004921) | success | 0 / 0 |
| Gemini audit fixes | done: 24 of 24 findings confirmed; 19 fixed, 4 disclosed, 1 fixed in part | `f57eb55` | [48842036640](https://github.com/supermax01/medigraph/actions/runs/48842036640) | success | 4 / 40 |

- **M3 CI failure.** Job test (3.12) failed and test (3.13) was cancelled. The `--basetemp` folder
  `.cache/pytest` does not exist on a fresh checkout. `178f932` creates it in `tests/conftest.py`.
- **Tests now** **(not in a committed file:** `pytest --collect-only` at `72ab8be`**)**: 1,127 tests,
  915 outside the `neo4j` marker and 212 in it. There are 49 test files with 608 test functions. At
  `ef0e820` there were 5 files and 57 functions, so the night added 44 files and 551 functions.
- **Tests after the audit** **(not in a committed file:** `pytest` at `f57eb55`**)**: 1,219 tests,
  1,006 outside the `neo4j` marker (1 skipped: real torch_geometric is not installed) and 213 in it.
- Nothing was cut or blocked.

### What each milestone delivered

- **M3:** 25 synthetic patients, a generator script, a manifest and a stats report
  ([data/cohort/README.md](../data/cohort/README.md)). The graph has 26,477 nodes and 113,691 edges.
- **M3e:** gold facts from raw FHIR by separate code. Structured completeness 1.0 (142,411 of 142,411)
  and code binding 1.0 (24,474 of 24,474) on the first gold run
  ([results/structural/metrics.json](../results/structural/metrics.json),
  [eval-disagreements.md](eval-disagreements.md)).
- **M4:** the cohort loads with `--wipe` in 5.2 to 5.6 s (3 runs). The Cypher twins of `timeline`,
  `events`, `series` and `started_after` equal `query.py` in the cases tested ([PLAN.md](PLAN.md)).
- **M5:** 75 notes with 179 note-only facts, 53 of them negated ([PLAN.md](PLAN.md),
  [notes.md](notes.md)). `medigraph build data/cohort` is unchanged.
- **M6a:** suite v1, 58 questions, all discriminative. The target was 80; it was **missed**.
- **M6b:** suite v2, 10 questions, all discriminative. The target was 20; it was **missed**.
- **M7:** NL→Cypher, a schema checker, RAG and long context, each run once on v1 and v2.
- **M8:** RDF export with 1,346,379 triples, parsed back by rdflib ([exports.md](exports.md)). PyG
  CSVs are written and tested. The `HeteroData` loader's mapping is tested with stand-in torch
  modules, but it has not been run against real torch/PyG (not installed; that test is skipped). PrimeKG link: 54 of 94 RxNorm concepts linked by at least one ingredient (47 by every
  ingredient), 16 of 138 SNOMED CT conditions, 41 `CONTRAINDICATES` edges. Precision not measured,
  links unreviewed ([primekg.md](primekg.md)).

### Review findings fixed, with their regression tests

Each finding is quoted in the docstring of the named test.

**M3 and M3e** (7 tests)

| finding | test |
|---|---|
| `cohort-stats --as-of` fails on 29 February | `test_cohort_stats_unit.py::test_cohort_stats_leap_day_as_of` |
| pytest writes temp files outside the repo | `test_repo_hygiene.py::test_pytest_tmp_path_stays_in_repo` |
| G5: duplicate tie broken on `versionId` as text | `test_synthea_shapes.py::test_duplicate_tie_keeps_later_copy` |
| G6: discarded duplicate's identifier still resolves | `test_synthea_shapes.py::test_discarded_duplicate_identifier_does_not_resolve` |
| feasibility crashes when a diagnosis encounter has no start | `test_structural.py::test_feasibility_undated_diagnosis_encounter` |
| docs said the converter was fixed until it hit the floor | `test_structural.py::test_docs_first_run_not_after_fixes` |
| README independence claim left out that the spec copies the converter | `test_structural.py::test_independence_caveat_in_readme_and_metrics` |

Gold-vs-graph disagreements G0 to G4 have their own tests in `test_synthea_shapes.py` (item 4).

**M4** (12 tests)

| finding | tests |
|---|---|
| `read_back` returns a partial graph after an interrupted wipe | `test_neo4j_fixture.py::test_read_back_refuses_an_interrupted_wipe`, `::test_read_back_refuses_a_graph_changed_after_load`, `test_neo4j_unit.py::test_wipe_marks_load_unfinished_first` |
| docs said the loader never deletes other data | `test_neo4j_fixture.py::test_wipe_refuses_data_added_on_top_of_a_load`, `test_neo4j_unit.py::test_count_surplus_flags_data_added_after_a_load` |
| negated-event filter in the Cypher twins never checked | `test_neo4j_fixture.py::test_negated_filter_matches_python` |
| `-m neo4j` runs share one database with no lock | `test_neo4j_fixture.py::test_session_holds_the_neo4j_test_lock`, `test_neo4j_unit.py::test_neo4j_test_lock_serialises_sessions` |
| `neo4j_local.sh` reads the password differently | `test_neo4j_unit.py::test_neo4j_local_env_value_matches_read_env_file` |
| README claimed more than agreement for the query twins | `test_neo4j_unit.py::test_readme_query_row_claims_only_agreement` |
| CI and compose image digests tied only by a comment | `test_repo_hygiene.py::test_neo4j_image_digest_same_in_compose_and_ci` |
| README `cp -n .env.example .env && …` stops after the first run | `test_repo_hygiene.py::test_env_copy_step_is_separate_and_safe_to_rerun` |

**M6a** (17 tests, all in `test_m6a_review.py` unless named)

| finding | tests |
|---|---|
| Q2: oracles match any coding, gold only the primary | `test_coded_as_marks_the_primary_coding`, `test_gold_fixture.py::test_primary_coding_variant_gold_equals_hand_written`, `::test_primary_coding_variant_python_oracle_equals_hand_written`, `test_suite_neo4j_fixture.py::test_primary_coding_variant_cypher_equals_hand_written` |
| Q3: lab category and numeric value read differently | `test_lab_is_any_category_coding_and_t09_reads_value_quantity_only` |
| secondary coding primary elsewhere was penalised | `test_secondary_coding_primary_elsewhere_is_not_penalised` |
| `--resume` mixes systems and graphs | `test_resume_refuses_a_crashed_run_of_another_system` |
| "discriminative" lets shortcuts score 0.9+ | `test_best_shortcut_f1_is_reported_per_template_and_overall` |
| unreadable answer items dropped | `test_unreadable_items_count_as_false_positives` |
| README named shortcut kinds v1 does not use | `test_docs_name_the_v1_shortcuts_and_the_temporal_share` |
| prediction and suite files had no `data_label` | `test_prediction_rows_carry_the_synthetic_label` |
| `SUITE_v1.lock` hashed gold source code | `test_noop_edit_to_gold_code_leaves_the_lock_unchanged` |
| `medigraph gold` wrote a null manifest hash outside the repo root; no CLI tests | `test_gold_cli_finds_the_manifest_next_to_the_cohort`, `test_eval_cli_run_score_report_and_explain` |
| README example `--out results/my-run` breaks tests | `test_readme_example_runs_write_outside_results` |
| hand-written tables and counts untested | `test_questions_doc_tables_match_templates_and_selection`, `test_readme_and_plan_counts_match_selection` |

Trap fixture Q1 (spec ambiguity): `test_synthea_shapes.py::test_condition_verification_status_entered_in_error_makes_no_node_or_fact`.

**M7 code** (17 tests; docstrings start "Regression:")

| finding | tests |
|---|---|
| Ollama down mid-run saved permanent errors | `test_llm_runner.py::test_llm_error_aborts_without_a_row`, `::test_resume_retries_llm_error_rows` |
| partial runs not labelled | `test_llm_runner.py::test_partial_run_is_labelled` |
| missing queries improved the hallucination verdict | `test_llm_runner.py::test_hallucination_met_not_improved_by_missing_queries`, `test_nl2cypher.py::test_hallucination_met_not_improved_by_missing_queries_in_the_metric` |
| model description hard-coded | `test_llm_runner.py::test_model_note_follows_the_run_config` |
| run script misstated the projection (47 min, not 45) | `test_llm_runner.py::test_run_script_projection_matches_the_smoke_runs` |
| long-context truncation depended on question length | `test_baselines.py::test_longctx_truncation_same_for_every_question_of_a_patient` |
| untruncated F1 left out errored and unanswered questions | `test_baselines.py::test_untruncated_f1_keeps_errors_and_unanswered`, `::test_untruncated_f1_keeps_errors_and_unanswered_through_the_runner` |
| no run-time check that the prompt fit `num_ctx` | `test_baselines.py::test_prompt_overflow_at_num_ctx_flagged_and_counted_as_truncated` |
| write-clause regex had no trailing word boundary | `test_cypher_check.py::test_write_regex_word_boundary`, `::test_write_regex_word_boundary_does_not_hide_hallucinations` |
| `extract_cypher` took prose words for a query | `test_nl2cypher.py::test_extract_cypher_ignores_prose_keywords` |
| CI replay depended on a 10 s timeout | `test_nl2cypher.py::test_replay_executor_keeps_committed_timeouts`, `::test_replay_executor_is_used_for_replay_runs` |
| replay tests skipped silently on a partial commit | `test_llm_replay.py::test_committed_llm_runs_are_whole` |

**M5** (18 tests, all in `test_m5_review.py`)

| finding | tests |
|---|---|
| T10 note placement and forced negation untested | `test_t10_note_contract`, `test_after_condition_note_strictly_after_onset`, `test_after_condition_note_has_forced_negation` |
| documented regeneration command dropped the notes | `test_structural_readme_commands_reproduce_metrics`, `test_docs_eval_structural_commands_include_notes` |
| CLI paths that regenerate note files untested | `test_cli_notes_inject_default_run_reproduces_committed_files`, `test_eval_structural_seeds_need_notes` |
| `notes inject --cohort <file>` crashed; default `--seeds` overwrote gold | `test_notes_inject_file_cohort_needs_out`, `test_notes_inject_never_overwrites_gold_seeds_by_default`, `test_main_reports_os_errors` |
| same-span hits merged with conflicting negation | `test_same_span_hits_share_one_mention`, `test_same_span_conflicting_negation_is_refused`, `test_note_metrics_read_negation_from_refers_to` |
| data/eval/README.md implied the lock covers the seeds | `test_eval_readme_lock_covers_rows_above_it` |
| negation accuracy 1.0 had no "by construction" label | `test_frames_read_with_their_assertion_for_every_detectable_form`, `test_negation_accuracy_label_says_by_construction` |
| detection and precision gameable with both polarities | `test_contradictory_mentions_do_not_count_as_found`, `test_readme_quotes_precision_with_assertion` |

**M6b** (7 tests)

| finding | test |
|---|---|
| per-patient cap test checked a different quantity | `test_m6b_review.py::test_max_per_patient_with_v1_counts_v2_patients_only` |
| v2 questions said "findings" but gold holds medications | `test_m6b_review.py::test_note_questions_name_the_medications_gold_holds` |
| oracle wording false for v2 | `test_m6b_review.py::test_oracle_text_is_true_for_each_suite` |
| notes.md said "rarely"; the data says about 43% | `test_m6b_review.py::test_notes_doc_gives_the_t05_denied_fact_count` |
| last v2 neo4j test wiped the database | `test_suite_v2_neo4j.py::test_refusal_test_leaves_the_notes_graph_loaded` |
| F1 sensitivity checks only for v1 | `test_eval_runner.py::test_gold_scores_one_and_empty_scores_zero`, `::test_each_shortcut_scores_its_precomputed_f1` |

Found while building, not by review: the `//` step-parser bug,
`test_suite_v2.py::test_step_parser_keeps_a_double_slash_inside_a_string`.

**M8** (12 tests; docstrings start "Finding:")

| finding | tests |
|---|---|
| PyG node CSV got duplicate `index`/`id` columns | `test_export_pyg.py::test_node_props_named_index_or_id_get_prop_columns` |
| export counts in docs not pinned | `test_export_pyg.py::test_cohort_file_counts_match_docs`, `test_export_rdf.py::test_cohort_triple_count_matches_docs` |
| `--links-out` could overwrite the input | `test_primekg.py::test_links_out_cannot_overwrite_inputs` |
| relinking reported edges added that were not | `test_primekg.py::test_relinking_is_refused_and_added_counts_new_edges` |
| drug coverage counted partly linked combinations | `test_primekg.py::test_drug_coverage_separates_fully_and_partly_linked`, `::test_primekg_docs_define_linked_drugs` |
| link outputs lacked `data_label` | `test_primekg.py::test_link_outputs_carry_data_label` |
| "86 prescriptions" was 86 rows over 74 prescriptions | `test_primekg.py::test_contraindicated_summary_counts_prescriptions_not_rows`, `::test_primekg_doc_counts_prescriptions_and_pairs` |
| guard could not see PrimeKG rows in `.gz` files | `test_primekg.py::test_primekg_header_found_in_gz` |
| primekg.md contradicted its own commit rule | `test_primekg.py::test_primekg_doc_states_the_commit_rule` |

**Post-hoc** (4 tests, all in `test_posthoc_review.py`)

| finding | test |
|---|---|
| join shape carried labels across `UNION` and `WITH`, faking full v2 coverage | `test_join_shape_scopes_labels` |
| relationships next to unreadable node patterns left out of the total | `test_unreadable_node_patterns_keep_their_relationships_counted` |
| name table not frozen before the runs, and docs said it was | `test_name_table_is_locked_and_recorded_by_runs` |
| new post-hoc CLI commands untested | `test_posthoc_cli_commands` |

**Gemini audit, summary.** After the night's work, Gemini (`gemini-4-neon-xhigh`, xhigh effort)
audited the branch at `5649a22` in a read-only clone with no remote. It raised 24 findings. Each
went to a separate verifier told to refute it, and all 24 held, most at a lower severity than
claimed. Its verdict on the results: the headline F1 numbers and the missed targets stand; the
long-context truncation diagnostics and the claim that v2 few-shot examples share no patient with a
test question did not. What changed:

- **One scoring correction.** A prompt denser than the calibrated characters-per-token ratio was
  counted as truncated, though none reached `num_ctx`. Recomputed from the recorded token counts:
  long context v1 truncated 34 of 58 (was 42), untruncated F1 0.329 on 24 (was 0.302 on 16); RAG v1
  overflow 0 (was 3). No headline F1 changed. Logged in [runs.md](runs.md) Deviations.
- **Disclosed, not changed** (changing them would alter frozen files): few-shot example `dev-D2-06`
  uses the patient of v2-004 and v2-005 (sensitivity without v2-004 in section 2); the raw-FHIR
  render prints dates only. Lock checks were tightened and the rest of what `PROMPTS.lock` leaves out
  is documented.
- **Code fixes with no effect on the cohort results:** converter edge cases (G7 to G9 below), the
  Cypher checker's write gate, PyG export order, PrimeKG checks, test replay strength, and
  reproducibility scripts. Both graph hashes and every committed prediction, cache, lock, prompt and
  gold file are unchanged.

Every fix has a `test_audit_*` regression test:

**Gemini audit, converter and graph** (2026-12-11; all in `test_audit_converter_graph.py`, docstrings
start "Gemini audit"). None of these shapes is in the cohort: both recorded graph hashes (`728dc7dc…`,
`922512214d81…`) and every result are unchanged.

| finding | test |
|---|---|
| 1.1 (G7): references to an entered-in-error resource made a node and an edge; an entered-in-error Medication gave its code; a newer entered-in-error copy left the old node when extending a graph | `test_audit_eie_reference_makes_no_node_or_edge`, `test_audit_eie_medication_reference_is_not_folded`, `test_audit_eie_update_when_extending_removes_the_node` |
| 1.2 (G8): identifier-only `MedicationAdministration.context` dropped; identifier-only `medicationReference` linked to a Medication node | `test_audit_identifier_only_context_and_medication_reference` |
| 1.3 (G9): extending a graph broke S4 order, cross-call `medicationReference` and contained cleanup | `test_audit_extend_with_an_older_copy_keeps_the_newer`, `test_audit_extend_resolves_medication_and_eie_from_an_earlier_call`, `test_audit_extend_relift_replaces_contained_resources` |
| 1.4: `events()` (Python and Cypher) returned the patient's `managingOrganization` as an event | `test_audit_events_leave_out_managing_organization`, `test_audit_events_cypher_leave_out_managing_organization` |
| 1.5: `NEXT_IN_SERIES` `codes` order followed node order; `content_sha256` docstring left out that `meta` is hashed | `test_audit_time_edge_codes_do_not_depend_on_node_order`, `test_audit_content_sha256_covers_meta_as_documented` |
| 1.9: `timeutil.parse` accepted `2022/03`, `+202`, `20220305` and other non-FHIR times | `test_audit_timeutil_parse_rejects_malformed_dates`, `test_audit_timeutil_parse_accepts_fhir_forms` |

**Gemini audit, Cypher checker and repo hygiene** (2026-12-11; docstrings start "Gemini audit"). None
of the 78 committed NL→Cypher queries uses a procedure call, an admin command, a backticked name or
an inline `WHERE` in a pattern: each gets exactly the check it was stored with, so the recorded
write-rejected and hallucination rates are unchanged. The checked queries only ever ran in a
read-only transaction on the local synthetic graph.

| finding | test |
|---|---|
| 6.1: the static checker's write gate missed backticked procedure names (``CALL `dbms`.components()``), `CALL db.*` and admin commands (`SHOW`, `GRANT`, `TERMINATE`, …); a pattern with an inline `WHERE` (`(:FakeLabel WHERE …)`, `-[:FAKE_REL WHERE …]->`) hid its made-up names, and `-[r:FAKE_REL WHERE …]->` was reported as a label | `test_cypher_check.py::test_audit_cypher_check_backticks_procedures_and_admin_are_rejected`, `::test_audit_cypher_check_subqueries_and_ticked_aliases_still_pass`, `::test_audit_cypher_check_inline_where_patterns_are_read`, `::test_audit_cypher_check_committed_nl2cypher_verdicts_unchanged` |
| 6.2: `docs/IMPLEMENTATION.md` named a local home-directory path; the local-path test read only the cohort manifest | `test_repo_hygiene.py::test_audit_tracked_text_has_no_local_paths` |

**Gemini audit, evaluation integrity and docs** (2026-12-11; docstrings start "Gemini audit"). No
prediction, cache, lock, question, gold file or graph hash changed. The scoring correction (2.2, 3.1,
4.2) re-scored the committed runs' `metrics.json` and `TABLE1.md` from their predictions; headline F1
is unchanged everywhere.

| finding | test |
|---|---|
| 2.2, 3.1, 4.2: a prompt denser than the calibrated 2.12 characters per token was flagged `prompt_overflow` and counted as truncated, though none reached `num_ctx`: longctx-v1 showed 42 of 58 truncated and 0.302 on 16 untruncated questions instead of 34 and 0.329 on 24; rag-v1 showed 3 overflows instead of 0; a test locked the rule in | `test_baselines.py::test_audit_dense_prompt_under_num_ctx_is_not_truncated`, `::test_audit_committed_truncation_counts_are_corrected`, `::test_prompt_overflow_at_num_ctx_flagged_and_counted_as_truncated` (reworked) |
| 3.3: the `calls.note` of the 8 LLM `metrics.json` files said a reused prompt prefix is not counted again; Ollama 0.40.17 counts it | `test_baselines.py::test_audit_prompt_tokens_note_is_accurate` |
| 2.1, 3.2, 4.1: few-shot `dev-D2-06` shares its patient with v2-004 and v2-005, and runs.md said the examples were for patients with no test question; tests checked pairs against v1 only (disclosed, not removable: item 3) | `test_prompts.py::test_audit_fewshot_patient_overlap_is_known`, `::test_audit_fewshot_pairs_disjoint_from_every_suite` |
| 2.3: `verify_lock` ignored the inputs a suite lock records outside `files` (`suite_v1_lock_sha256`, `notes_seeds_sha256`); runs.md did not say what `PROMPTS.lock` leaves out | `test_suite_v2.py::test_audit_verify_lock_checks_recorded_inputs` |
| 2.4: the raw-FHIR render prints dates only and leaves out some FHIR fields (disclosed, not changed: item 5) | `test_render_cohort_coverage.py::test_audit_render_gaps_absent_from_the_cohort` |

**Gemini audit, tests, CI and reproducibility** (2026-12-11; docstrings start "Gemini audit"). Test,
script and doc changes only. The stronger replay comparisons pass on every committed run as it is (all
rows, every recorded field), so no prediction, cache, lock, metric or graph hash changed.

| finding | test |
|---|---|
| 4.3: the v2 NL→Cypher replay compared only answers and the final choice; baseline replays only answers and prompt size, and skipped error rows; a deleted run folder, a deleted post-hoc folder or a renamed system-side module turned its checks into skips | `test_llm_replay.py::test_audit_replay_comparison_checks_more_than_the_answer`, `::test_audit_published_runs_are_committed`, `test_posthoc_names.py::test_audit_posthoc_runs_are_committed_and_whole`, `test_eval_runner.py::test_audit_every_system_side_pattern_names_a_module` |
| 4.4: `load_heterodata` had never run (no torch); its mapping now runs with stand-in modules, not against real torch/PyG. The Synthea-jar vocabulary check stays local only (201 MB jar) | `test_export_pyg.py::test_audit_load_heterodata_with_stub_modules` |
| 5.1: `make_cohort.py --check` exited 0 when both reruns agreed with each other but not with the committed cohort (the recorded check found no difference) | `test_make_cohort.py::test_audit_check_fails_when_reruns_differ_from_the_committed_cohort` |
| 5.2: `fetch_tools.sh` needed `shasum` (Perl); §7 did not show how to start the repo-local Ollama and pull the model. `run_llm_suite.sh` still never starts a server and accepts only the repo-local one | `test_fetch_tools.py::test_audit_fetch_tools_checks_with_sha256sum_or_shasum` |

## 2. Table 1, as measured

**Targets** come from the proposal ([README.md](../README.md) "Evaluation"): structured completeness
≥ 0.95, code binding ≥ 0.90, multi-hop F1 ≥ 0.75 on 100 questions, Cypher hallucination rate ≤ 0.05.
Rows without a target are reported only.

### Structural (results/structural/metrics.json, graph `728dc7dc…`)

| metric | pre-fix (first run A) | final | n | target | met |
|---|---|---|---|---|---|
| structured completeness, micro | 1.0 | 1.0 | 142,411 | ≥ 0.95 | met |
| code binding, exact | 1.0 | 1.0 | 24,474 | ≥ 0.90 | met |
| code binding, lenient | 1.0 | 1.0 | 24,474 | none | - |

Pre-fix values are from [eval-disagreements.md](eval-disagreements.md) "First-run values". Run A is
the first gold run ever. It gave the same values as the final run, so no per-type change exists. Two
more first runs are in that file:

- Run B, gold against the converter as committed at `ef0e820` (before M3): completeness 1.0, exact
  binding **0.99571** (24,369 of 24,474; all 105 CarePlans, G0), lenient 1.0.
- Run C, a crafted edge-shape bundle: completeness **0.946** (53 of 56), exact binding **0.889** (8 of
  9), lenient 1.0.

Final structured completeness per fact type (`structured_completeness.by_type`):

| fact type | matched / total | value |
|---|---|---|
| CODED_AS | 27,649 / 27,649 | 1.0 |
| DURING | 22,973 / 22,973 | 1.0 |
| EVENT | 24,669 / 24,669 | 1.0 |
| PATIENT_LINK | 24,474 / 24,474 | 1.0 |
| PERFORMED_BY | 7,689 / 7,689 | 1.0 |
| REASON | 1,988 / 1,988 | 1.0 |
| RESULT_OF | 8,495 / 8,495 | 1.0 |
| START_TIME | 24,474 / 24,474 | 1.0 |
| DIAGNOSIS | 0 / 0 | 0 in cohort |
| MEMBER_OF | 0 / 0 | 0 in cohort |

Gold checks 93,268 of the graph's 97,139 asserted edges (share 0.960). The rest are out-of-scope types
and `HAS_VALUE` (`graph_coverage`).

### Notes (results/structural/metrics.json `notes`, graph `922512214d81…`)

These are a **design check** on templated synthetic text. 179 seeds (126 present, 53 negated), 75
notes, extractor `dict-negex-v1`.

| metric | display | synonym | held out | overall | label |
|---|---|---|---|---|---|
| note-only detection, present seeds | 40 / 40 | 45 / 45 | 0 / 41 | 85 / 126 = 0.675 | design check |
| negated-seed detection | 12 / 12 | 23 / 23 | 0 / 18 | 35 / 53 = 0.660 | design check |
| negation accuracy | | | | 35 / 35 = 1.0 | 1 by construction |
| mention precision | | | | 120 / 120 = 1.0 | near 1 by construction |
| mention precision with assertion | | | | 120 / 120 = 1.0 | near 1 by construction |

### Multi-hop F1 (results/<run>/metrics.json)

Headline is macro F1 on discriminative questions. Every question is discriminative, so "overall" equals
the headline in every row. CIs are a patient cluster bootstrap (10,000 resamples, seed 1603), with the
iid CI next to it. The only multi-hop target is on NL→Cypher (`target` in metrics.json).

**Suite v1** (test split, 58 questions, 16 patients, graph `728dc7dc…`)

| system | macro F1 | cluster 95% CI | iid 95% CI | micro F1 | exact match | empty | truncation | target | met |
|---|---|---|---|---|---|---|---|---|---|
| oracle-python | 1.000 | 1.000–1.000 | 1.000–1.000 | 1.000 | 1.000 | 0 | n/a | none | - |
| oracle-cypher | 1.000 | 1.000–1.000 | 1.000–1.000 | 1.000 | 1.000 | 0 | n/a | none | - |
| NL→Cypher | 0.170 | 0.069–0.264 | 0.081–0.269 | 0.133 | 0.155 | 47 | n/a | ≥ 0.75 | **not met** |
| RAG | 0.221 | 0.153–0.301 | 0.138–0.311 | 0.228 | 0.086 | 6 | 0 chunks dropped; 3 replies cut | none | - |
| long context | 0.331 | 0.203–0.465 | 0.230–0.436 | 0.240 | 0.172 | 14 | 34 of 58 prompts truncated; F1 0.329 on the 24 untruncated | none | - |
| best shortcut (reference, no system) | 0.549 | | | | | | | | |

**Suite v2** (test split, 10 questions, 7 patients, template R7, graph `922512214d81…`)

| system | macro F1 | cluster 95% CI | iid 95% CI | micro F1 | exact match | empty | truncation | target | met |
|---|---|---|---|---|---|---|---|---|---|
| oracle-python | 0.867 | 0.625–1.000 | 0.667–1.000 | 0.909 | 0.8 | 1 | n/a | none | - |
| oracle-cypher | 0.867 | 0.625–1.000 | 0.667–1.000 | 0.909 | 0.8 | 1 | n/a | none | - |
| NL→Cypher | 0.000 | 0.000–0.000 | 0.000–0.000 | 0.000 | 0.000 | 5 | n/a | ≥ 0.75 | **not met** |
| RAG | 0.000 | 0.000–0.000 | 0.000–0.000 | 0.000 | 0.000 | 0 | 0 chunks dropped | none | - |
| long context | 0.000 | 0.000–0.000 | 0.000–0.000 | 0.000 | 0.000 | 4 | 1 of 10 truncated; F1 0.000 on the 9 untruncated | none | - |
| best shortcut (reference, no system) | 0.693 | | | | | | | | |

The v2 oracles miss v2-003 and v2-008: facts written in held-out forms, by design. **v2 is not a fair
test for RAG and long context**: answers are scored as codes, and the notes they read hold no codes
(item 3).

Few-shot overlap: the frozen few-shot example `dev-D2-06` (in every system's prompt) is for the patient
of v2-004 and v2-005, and its excerpt shows the 2022-04-12 "Acute viral pharyngitis" encounter whose
note holds v2-004's gold fact; it shows no note text and no gold or shortcut code ([runs.md](runs.md)
"Few-shot overlap with suite v2"). v2-005 scored 0 for every LLM system. Sensitivity, without v2-004
(the numbers above stay the headline): every frozen LLM run stays 0.000; the post-hoc rag-v2-names
goes from 0.427 to 0.363 and longctx-v2-names from 0.200 to 0.222; the oracles from 0.867 to 0.852.

v1 and v2 pooled, 68 questions ([README.md](../README.md) results block): NL→Cypher 0.145
(0.055–0.228), RAG 0.189 (0.124–0.260), long context 0.283 (0.168–0.402), both oracles 0.980
(0.941–1.000).

### NL→Cypher LLM metrics (results/nl2cypher-v{1,2}/metrics.json `llm.nl2cypher`)

| measure | v1 (n = 58) | v2 (n = 10) | target | met |
|---|---|---|---|---|
| hallucination, first attempt | 0.000 (0 of 58) | 0.000 (0 of 10) | ≤ 0.05 | met (both) |
| hallucination, after one repair | 0.000 (6 repairs) | 0.000 (4 repairs) | | |
| strict per-label hallucination (checker only) | 0.017 | 0.000 | | |
| no-query rate, first attempt / after repair | 0.000 / 0.000 | 0.000 / 0.000 | | |
| syntax error rate, first attempt | 0.103 | 0.400 | | |
| runtime error rate (timeouts) | 0.000 (0) | 0.000 (0) | | |
| empty-result rate, first attempt | 0.741 | 0.200 | | |
| write rejected | 0.000 | 0.000 | | |
| first-attempt queries that ran | 52 | 6 | | |
| checker coverage | 1.000 (448 property references, 0 skipped) | 1.000 (120) | | |
| `EXPLAIN` agreement | 1.000 (55 of 55 queries) | 1.000 (10 of 10) | | |

The hallucination target is judged on the rate among queries written. Read it next to the post-hoc
join-shape error rate below.

### Post-hoc measures (added after the frozen runs; not results of record)

The frozen numbers above are the headline. These two measures were decided on after those results were
seen ([runs.md](runs.md) "Deviations").

**Join shape** (results/nl2cypher-v{1,2}/posthoc.json; no model calls; no target)

| run | join-shape error rate, first attempt | wrong direction / wrong endpoints | empty results with an error | after repair | patterns checked |
|---|---|---|---|---|---|
| NL→Cypher v1 | 0.586 (34 of 58) | 11 / 33 | 32 of 43 | 0.586 | 370 of 371 (0.997) |
| NL→Cypher v2 | 1.000 (10 of 10) | 10 / 10 | 2 of 2 | 1.000 | 72 of 110 (0.655) |

**Suite v2 scored by concept name** (results/rag-v2-names, results/longctx-v2-names,
results/nl2cypher-v2/posthoc.json)

| system | macro F1 | cluster 95% CI | iid 95% CI | exact match | frozen code score |
|---|---|---|---|---|---|
| RAG, names | 0.427 | 0.222–0.647 | 0.18–0.67 | 0.2 | 0.000 |
| long context, names | 0.200 | 0.000–0.455 | 0.000–0.433 | 0.1 | 0.000 |
| NL→Cypher, codes on the concept basis | 0.000 | 0.000–0.000 | 0.000–0.000 | 0.000 | 0.000 (equal by construction) |
| best shortcut (reference) | 0.693 | | | | |

### Provenance of every LLM row (`llm.system_config` in each metrics.json)

Model `qwen3:30b-a3b-instruct-2507-q4_K_M`, digest
`19e422b0231392335cfc49cfd172de7034bb1aeabb08aa307cce745c60b272fe`, Ollama 0.40.17, temperature 0,
seed 16, `PROMPTS.lock` `e39d5932…dc6e7`.

| runs | `num_ctx` | `num_predict` | other | `graph_sha256` |
|---|---|---|---|---|
| nl2cypher-v1, nl2cypher-v2 | 16384 | 512 | query timeout 10 s, 1 repair round | v1 `728dc7dc31337acf…`, v2 `922512214d81cc99…` |
| rag-v1, rag-v2, rag-v2-names | 16384 | 256 | budget 30,772 chars, BM25 top 8, 20-line chunks | v1 `728dc7dc…`, v2 and names `922512214d81…` |
| longctx-v1, longctx-v2, longctx-v2-names | 65536 | 256 | budget 124,554 chars | v1 `728dc7dc…`, v2 and names `922512214d81…` |

The baselines read raw FHIR, not the graph. The names runs also record `PROMPTS_posthoc.lock`
`682b477d…90fc15`.

## 3. Caveats

- "All data is synthetic (Synthea plus injected note facts); nothing here is clinically validated."
- "Structured completeness and code binding near 1.0 mostly confirm the converter agrees with an
  independent reading of the same well-formed Synthea FHIR; the first gold run on the cohort already
  scored 1.0 on both and no converter fix was made in response; a retroactive run against the pre-M3
  converter gave exact code binding 0.9957 (completeness and lenient binding 1.0)." This replaces the
  plan's prescribed sentence, which turned out false (item 5). The one cohort bug (G0) was fixed before
  gold existed; the retroactive run used the converter as committed at `ef0e820`, so the metric would
  have caught G0. All first-run values are shown in item 2.
- "Gold is computed by separate code written by the same author from the same spec in the same
  session; independence is at the code level only."
- "Note-only facts and their wording were generated by us; recall largely reflects the held-out share
  by design; numbers are an upper bound."
- "Oracle F1 and Cypher-vs-Python agreement are consistency checks of the graph, not question
  answering."
- "LLM results are from one local 4-bit quantised model (30B total, 3B active) at temperature 0, one
  run; the proposal's targets did not assume a local model."
- Baseline fairness in both directions. In the baselines' favour: patient-restricted retrieval and the
  compact render. Against them: dropping the oldest lines in long context (34 of 58 v1 prompts). Same 4
  few-shot examples for all three systems.
- **v2 baseline design flaw, found after the run.** Suite v2 answers are scored as codes
  (`system|code`). The injected notes hold no codes. RAG and long context see only the note text, so
  they could score above 0 only by recalling exact SNOMED CT or RxNorm codes. Their frozen v2 score of
  0.000 says nothing about how well they read notes. The frozen NL→Cypher prompt also tells the model to
  end on `CODED_AS {primary: true}`, while note facts are reached through `Mention`–`REFERS_TO`.
  `PROMPTS.lock` was left unchanged ([runs.md](runs.md)).
- **Few-shot patient overlap with suite v2.** Suite v2 reuses the v1 few-shot set, which is kept apart
  from test questions by (patient, params) pair, not by patient. `dev-D2-06`'s patient is the subject
  of v2-004 and v2-005, and its excerpt shows the encounter v2-004 asks about, with no note text and no
  gold code. Disclosed, with the scores without v2-004, in item 2 and [runs.md](runs.md); a test pins the
  overlap so a later suite cannot add one.
- **The baselines' render prints dates only.** Same-day order is kept (lines are ordered by instant),
  but an exact tie is not visible. In v1-022, 30 numeric labs share the first Humulin prescription's
  instant, which gold's strict rule leaves out, so a perfect reader of the render would score about
  0.75 on that question (about 0.004 of v1 macro F1); the committed answers scored 0.154 (RAG) and 0
  (long context). The render's other omitted FHIR fields have 0 occurrences in the cohort (item 5).
- **Post-hoc measures** (join shape; v2 scored by name) were added after the frozen results were seen.
  They sit after the frozen numbers and replace none of them.
- **Every missed target:**
  - NL→Cypher macro F1 ≥ 0.75: **missed** on v1 (0.170) and v2 (0.000).
  - Multi-hop suite of 100 questions (proposal): **missed**, 68.
  - Suite v1 of 80 questions from 8 templates: **missed**, 58 from 6.
  - Suite v2 of 20 questions from 2 templates: **missed**, 10 from 1.
  - Met: completeness ≥ 0.95, code binding ≥ 0.90, hallucination ≤ 0.05, 68 discriminative questions
    against a floor of 62.

## 4. Evaluation integrity

### Commits that froze each lock (`git log --diff-filter=A`)

Each lock has exactly one commit in its history.

| lock | frozen in | time | sha256 now |
|---|---|---|---|
| `data/eval/SUITE_v1.lock` | `519d25f` (M6a) | 03:53 | `d4f091ca12a30b4b28b0a5c524b5ee581b3a8becbfbc20880bda7ab44fe71443` |
| `src/medigraph/prompts/PROMPTS.lock` | `b4dc817` (M7 code) | 05:06 | `e39d5932847dcaac553631d03457c8c4882e11f20529b26f022fad30052dc6e7` |
| `data/eval/SUITE_v2.lock` | `7a4590c` (M6b) | 08:16 | `ffbcbb617dac77ebe959dbe1a1192be727faa06d12918fcf7351baebe869143e` |
| `src/medigraph/prompts/posthoc/PROMPTS_posthoc.lock` | `72ab8be` (post-hoc) | 10:46 | `682b477de7a3cdd9cc1fa36feb811fb4a61c5674dad989a512028463f690fc15` |
| `data/eval/posthoc/NAMES_v2.lock` | `72ab8be` (post-hoc) | 10:46 | `f67b54ad18aa1515c9d6519fec581b929f6a8e1d2f956251b37d1c63b2a65f46` |

- `SUITE_v1.lock` and `PROMPTS.lock` were committed before the v1 runs (`62e9021`, 05:57).
  `SUITE_v2.lock` was committed before the v2 runs (`3cef25a`, 08:30).
- `PROMPTS.lock` freezes the prompt templates, the few-shot set and `run_config.json` only. The code that
  renders prompts (`baselines/render.py`, `nl2cypher.schema_block`, `QUESTION_ALLOWANCE`) is fingerprinted
  per run in `config.json` `system_config` (`records_sha256`, `schema_block_sha256`,
  `question_allowance_chars`), and a resume refuses if it changed. `verify_lock`, run by every
  `eval run` and `eval score`, also checks `SUITE_v2.lock`'s `suite_v1_lock_sha256` and
  `notes_seeds_sha256`; the cohort manifest and notes bundles are pinned by the tests that rebuild both
  graphs to their recorded sha256.
- `PROMPTS_posthoc.lock` and `NAMES_v2.lock` were committed in the same commit as the post-hoc runs, so
  git cannot show they came first. For the prompts, the claim rests on [runs.md](runs.md). The name
  table's file time is 09:40 and the first post-hoc call was at 09:41, but its sha256 was not recorded
  before the runs. `NAMES_v2.lock` was written after the runs.

### Step table per template ([questions.md](questions.md) "Templates")

| template | traversals | temporal joins | steps | in the suite |
|---|---|---|---|---|
| T01 | 2 | 0 | 2 | no |
| T02 | 3 | 3 | 6 | no |
| T03 | 2 | 1 | 3 | no |
| T04 | 4 | 0 | 4 | v1, 8 questions |
| T06 | 2 | 1 | 3 | no |
| T07 | 3 | 0 | 3 | v1, 10 |
| T08 | 5 | 1 | 6 | no |
| T09 | 2 | 4 | 6 | v1, 10 |
| R1 | 4 | 0 | 4 | v1, 10 (for T01) |
| R2 | 2 | 1 | 3 | no |
| R3 | 4 | 0 | 4 | v1, 10 (for T02) |
| R4 | 3 | 0 | 3 | v1, 10 (for T03) |
| R5 | 3 | 0 | 3 | no |
| R6 | 4 | 0 | 4 | no |
| T05 (v2) | 3 | 0 | 3 | no |
| T10 (v2) | 2 | 1 | 3 | no |
| R7 (v2) | 3 | 0 | 3 | v2, 10 (for T05) |
| R8 (v2) | 2 | 1 | 3 | no |

Only T09 has a temporal join among the kept templates: 10 of the 58 v1 questions. v2 has none.

### Discriminative counts and replacements (data/eval/selection_v1.json, selection_v2.json)

Rule: a template is replaced when it fails D25 (3 or more steps), has fewer than 20 candidates, or has
a discriminative rate under 0.5.

| template | candidates | discriminative | rate | decision |
|---|---|---|---|---|
| T01 | 84 | 30 | 0.357 | replaced by R1 (2 steps; rate) |
| T02 | 65 | 10 | 0.154 | replaced by R3 |
| T03 | 1,320 | 10 | 0.008 | replaced by R4 |
| T04 | 27 | 27 | 1.000 | kept; 8 questions fit the per-patient cap |
| T06 | 674 | 0 | 0.000 | dropped, no passing reserve |
| T07 | 30 | 15 | 0.500 | kept, at the threshold |
| T08 | 67 | 1 | 0.015 | dropped, no passing reserve |
| T09 | 84 | 81 | 0.964 | kept |
| R1 | 547 | 433 | 0.792 | used |
| R2 | 219 | 87 | 0.397 | not used |
| R3 | 142 | 90 | 0.634 | used |
| R4 | 303 | 255 | 0.842 | used |
| R5 | 18 | 8 | 0.444 | not used |
| R6 | 37 | 17 | 0.459 | not used |
| T05 (v2) | 58 | 23 | 0.397 | replaced by R7 |
| T10 (v2) | 617 | 82 | 0.133 | dropped (R8 failed) |
| R7 (v2) | 25 | 19 | 0.760 | used |
| R8 (v2) | 656 | 191 | 0.291 | not used |

Why the planned templates failed ([questions.md](questions.md)):

- T02 and T06: Synthea stamps labs and vaccines with the visit's start, so "the event's own time" gives
  the gold answer (T02 53 of 65; T06 674 of 674).
- T03 and T08: most codes are recorded once, so dropping the time filter gives the gold answer (1,300
  of 1,320; 66 of 67).
- T05: ignoring negation gives the gold answer for 35 of 58. T10: dropping the time filter gives it for
  535 of 617.
- R4 to R6 and R7, R8 were written after the planned templates failed, before their own counts were
  computed. R7's pass was predictable from how the notes were injected.

### Per-template F1 (indicative; results/<run>/metrics.json `per_template`)

| template | oracles | NL→Cypher | RAG | long context | best shortcut |
|---|---|---|---|---|---|
| R1 | 1.000 | 0.000 | 0.216 | 0.353 | 0.180 |
| R3 | 1.000 | 0.000 | 0.146 | 0.000 | 0.923 |
| R4 | 1.000 | 0.000 | 0.515 | 0.721 | 0.459 |
| T04 | 1.000 | 0.000 | 0.185 | 0.083 | 0.757 |
| T07 | 1.000 | 0.900 | 0.100 | 0.500 | 0.351 |
| T09 | 1.000 | 0.085 | 0.159 | 0.280 | 0.664 |
| R7 (v2) | 0.867 | 0.000 | 0.000 | 0.000 | 0.693 |

20 of the 58 v1 questions have a best shortcut at 0.75 or above.

### Oracle vs gold, before and after reconciliation ([eval-disagreements.md](eval-disagreements.md))

- **v1, first comparison** (graph `289ef138…`): oracle-python vs gold F1 1.0 on all 88 questions (58
  test, 30 dev). oracle-cypher equals oracle-python on all 88. Nothing to reconcile.
- **v1, after the M6a review fixes** (Q2, Q3; graph now `728dc7dc…`): F1 1.0 on all 58 test questions;
  Cypher equals Python on 58 test and 30 dev. No gold answer changed.
- **Trap fixture, before the Q1 fix:** gold matched 30 of 34 hand-written answers, oracle-python 28 of
  32. After the fix, gold and both oracles match all.
- **v2, first comparison** (graph `922512214d81…`): macro F1 0.867, 8 of 10 exact, 10 of 12 gold items
  found, none outside gold. Cypher equals Python on the 10 questions and on all 1,356 note-template
  candidates. Nothing was reconciled; the 2 misses are by design.

### Every entry in docs/eval-disagreements.md

| id | found by | what | class |
|---|---|---|---|
| G0 | run B | CarePlan bound the US Core assess-plan classifier as `CODED_AS` (105 CarePlans) | graph bug (S14); fixed before gold existed |
| G1 | run C | Period with only an `end` stopped the start-time fallback (0 in cohort) | graph bug (S16) |
| G2 | run C | `Immunization.recorded` not a start fallback (0 in cohort) | graph bug (S16) |
| G3 | run C | mixed CarePlan category kept the classifier coding (0 in cohort) | graph bug (S14) |
| G4 | run C | ambiguous conditional reference resolved arbitrarily (0 in cohort) | graph bug (S5) |
| G5 | M3e review | duplicate tie broken on `versionId` as text (0 in cohort) | graph bug (S4) |
| G6 | M3e review | discarded duplicate's identifier still resolved (0 in cohort) | graph bug (S4, S5) |
| G7 | Gemini audit 1.1 | references to entered-in-error resources made nodes and edges (0 in cohort) | graph bug (S6, S10) |
| G8 | Gemini audit 1.2 | identifier-only `context` and `medicationReference` not resolved (0 in cohort) | graph bug (S5, S12) |
| G9 | Gemini audit 1.3 | extending a graph broke S4 order and Medication folding (not used by any build) | graph bug (S4, S12) |
| Q1 | trap fixture | entered-in-error Condition (via `verificationStatus`) kept (0 in cohort) | spec ambiguity (S10 amended) |
| Q2 | M6a review | oracles matched any coding, not the primary (0 in cohort) | graph bug, system side |
| Q3 | M6a review | lab category and numeric value read differently (0 in cohort) | graph bug, system side |
| v2-003 | v2 first comparison | SNOMED 21522001 written "tummy ache" (held out, negated) | known miss, by design (D17) |
| v2-008 | v2 first comparison | SNOMED 56018004 written "whistling breath" (held out, negated) | known miss, by design (D17) |

Gold bugs: none in the gold facts. One feasibility crash was fixed; no cohort count changed. Four spec
decisions are listed for challenge; none changes a count.

### 10 randomly sampled test questions

Drawn with `random.Random(1611).sample(sorted(test qids), 10)` from the 68 test questions
(data/eval/questions_v1.jsonl, questions_v2.jsonl). Gold codes and evidence ids are from
`data/eval/gold/gold_answers_v1.jsonl`. Displays are from the evidence resources in `data/cohort/`.
The draw fell on R1 (4), T07 (3) and T04 (3). It has no R3, R4, T09 or v2 question. Draw again with
another seed to spot-check those.

**1. v1-037** (R1, `Patient/725e2fe7-c77f-e765-6302-bb4cdd1fd99c`)  
Which medications were prescribed by a practitioner who diagnosed "Streptococcal sore throat (disorder)"?

| gold code | display | evidence |
|---|---|---|
| `rxnorm\|1043400` | Acetaminophen 21.7 MG/ML / Dextromethorphan Hydrobromide 1 MG/ML / doxylamine succinate 0.417 MG/ML Oral Solution | `MedicationRequest/725e2fe7-c77f-e765-0579-68468ab02dd9` |
| `rxnorm\|834102` | Penicillin V Potassium 500 MG Oral Tablet | `MedicationRequest/725e2fe7-c77f-e765-0f90-fcbc9fac91ec` |

**2. v1-036** (R1, `Patient/706903d9-8756-c88f-2359-00759997ae0d`)  
Which medications were prescribed by a practitioner who diagnosed "Body mass index 30+ - obesity (finding)"?

| gold code | display | evidence |
|---|---|---|
| `rxnorm\|2563431` | aspirin 81 MG Oral Capsule [Vazalore] | 11 records: `MedicationRequest/706903d9-8756-c88f-073a-dfbfe0776654`, `MedicationRequest/706903d9-8756-c88f-1fb0-b24895cfed12`, `MedicationRequest/706903d9-8756-c88f-45b4-ca6e84c9d218`, `MedicationRequest/706903d9-8756-c88f-8568-14b611f73d6b`, `MedicationRequest/706903d9-8756-c88f-867f-563afe558f39`, `MedicationRequest/706903d9-8756-c88f-a41b-0f8d4cd77f2a`, `MedicationRequest/706903d9-8756-c88f-b533-15cbdf260057`, `MedicationRequest/706903d9-8756-c88f-cde4-6d3067c02e29`, `MedicationRequest/706903d9-8756-c88f-d0d2-6d1a7f261f46`, `MedicationRequest/706903d9-8756-c88f-d290-048094bede67`, `MedicationRequest/706903d9-8756-c88f-e482-239d61a26a78` |

**3. v1-035** (R1, `Patient/6e0e0f99-4fad-5e13-8e44-f104e950a8ed`)  
Which medications were prescribed by a practitioner who diagnosed "Received higher education (finding)"?

| gold code | display | evidence |
|---|---|---|
| `rxnorm\|860975` | 24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet | 4 records: `MedicationRequest/6e0e0f99-4fad-5e13-732a-2c0a8a3b0e99`, `MedicationRequest/6e0e0f99-4fad-5e13-af26-73bc7401d458`, `MedicationRequest/6e0e0f99-4fad-5e13-d213-2cd108527f03`, `MedicationRequest/6e0e0f99-4fad-5e13-d330-7c742577b5a8` |
| `rxnorm\|904419` | Alendronic acid 10 MG Oral Tablet | 6 records: `MedicationRequest/6e0e0f99-4fad-5e13-0a87-d7bbf61899a4`, `MedicationRequest/6e0e0f99-4fad-5e13-2b44-94f1e3e764ca`, `MedicationRequest/6e0e0f99-4fad-5e13-3724-4d8aa92aa5b2`, `MedicationRequest/6e0e0f99-4fad-5e13-5646-cfcddd88c50f`, `MedicationRequest/6e0e0f99-4fad-5e13-c763-fe7413c58b68`, `MedicationRequest/6e0e0f99-4fad-5e13-c8b6-cb0a92d64124` |

**4. v1-015** (T07, `Patient/51c60af3-b24e-2fea-3487-38e483343651`)  
Which care plans address conditions that "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet" was prescribed for?

| gold code | display | evidence |
|---|---|---|
| `sct\|735985000` | Diabetes self management plan (record artifact) | `CarePlan/51c60af3-b24e-2fea-a072-491f4cbc5e83` |

**5. v1-034** (R1, `Patient/66396f4e-ac42-f45f-9cb1-7cc091f4d6ec`)  
Which medications were prescribed by a practitioner who diagnosed "Limited social contact (finding)"?

| gold code | display | evidence |
|---|---|---|
| `rxnorm\|309362` | Clopidogrel 75 MG Oral Tablet | `MedicationRequest/66396f4e-ac42-f45f-1cfb-49c704a34c6f` |
| `rxnorm\|312961` | Simvastatin 20 MG Oral Tablet | `MedicationRequest/66396f4e-ac42-f45f-68b6-7ac7b7174448` |
| `rxnorm\|705129` | Nitroglycerin 0.4 MG/ACTUAT Mucosal Spray | `MedicationRequest/66396f4e-ac42-f45f-bd3c-a2bab2e8e088` |
| `rxnorm\|866412` | 24 HR metoprolol succinate 100 MG Extended Release Oral Tablet | `MedicationRequest/66396f4e-ac42-f45f-ff5f-d7d871e6737d` |
| `rxnorm\|904419` | Alendronic acid 10 MG Oral Tablet | 11 records: `MedicationRequest/66396f4e-ac42-f45f-1a57-be0288c84dd6`, `MedicationRequest/66396f4e-ac42-f45f-1e2f-a8233cc4252a`, `MedicationRequest/66396f4e-ac42-f45f-34cb-52745528b46b`, `MedicationRequest/66396f4e-ac42-f45f-4182-7f1f8373d357`, `MedicationRequest/66396f4e-ac42-f45f-4f08-da246409ae29`, `MedicationRequest/66396f4e-ac42-f45f-9684-a752986499ca`, `MedicationRequest/66396f4e-ac42-f45f-aeb5-f06b5be9764e`, `MedicationRequest/66396f4e-ac42-f45f-b609-63ec8e2382bd`, `MedicationRequest/66396f4e-ac42-f45f-b6c9-f76f97efa7a3`, `MedicationRequest/66396f4e-ac42-f45f-ba1c-89bc436f6ffc`, `MedicationRequest/66396f4e-ac42-f45f-bc54-a668158ffd28` |

**6. v1-006** (T04, `Patient/66396f4e-ac42-f45f-9cb1-7cc091f4d6ec`)  
Which results appear in diagnostic reports from encounters where "Galantamine 4 MG Oral Tablet" was prescribed?

| gold code | display | evidence |
|---|---|---|
| `loinc\|44261-6` | Patient Health Questionnaire 9 item (PHQ-9) total score [Reported] | `Observation/66396f4e-ac42-f45f-dacb-98b2bd079e1c` |
| `loinc\|55758-7` | Patient Health Questionnaire 2 item (PHQ-2) total score [Reported] | `Observation/66396f4e-ac42-f45f-e87e-46f89234693d` |
| `loinc\|59460-6` | Fall risk total [Morse Fall Scale] | `Observation/66396f4e-ac42-f45f-06b0-2f1e4eda890d` |
| `loinc\|59461-4` | Fall risk level [Morse Fall Scale] | `Observation/66396f4e-ac42-f45f-f017-ced28a62886d` |
| `loinc\|70274-6` | Generalized anxiety disorder 7 item (GAD-7) total score [Reported.PHQ] | `Observation/66396f4e-ac42-f45f-3dcb-dc19e9ad7999` |
| `loinc\|82667-7` | Total score [DAST-10] | `Observation/66396f4e-ac42-f45f-d6df-24520b172ba6` |

**7. v1-005** (T04, `Patient/51c60af3-b24e-2fea-3487-38e483343651`)  
Which results appear in diagnostic reports from encounters where "ciprofloxacin 500 MG Oral Tablet" was prescribed?

| gold code | display | evidence |
|---|---|---|
| `loinc\|13945-1` | Erythrocytes [#/area] in Urine sediment by Microscopy high power field | `Observation/51c60af3-b24e-2fea-6aaa-b958c5948f9b` |
| `loinc\|24124-0` | Casts [Presence] in Urine sediment by Light microscopy | `Observation/51c60af3-b24e-2fea-4a61-b7289b1564b7` |
| `loinc\|2514-8` | Ketones [Presence] in Urine by Test strip | `Observation/51c60af3-b24e-2fea-968e-af102c200533` |
| `loinc\|5769-5` | Bacteria [#/area] in Urine sediment by Microscopy high power field | `Observation/51c60af3-b24e-2fea-d08c-6a3db9110328` |
| `loinc\|5787-7` | Epithelial cells [#/area] in Urine sediment by Microscopy high power field | `Observation/51c60af3-b24e-2fea-1661-6a21e0bc385b` |
| `loinc\|5792-7` | Glucose [Mass/volume] in Urine by Test strip | `Observation/51c60af3-b24e-2fea-e9cb-327f68d6d19a` |
| `loinc\|5794-3` | Hemoglobin [Presence] in Urine by Test strip | `Observation/51c60af3-b24e-2fea-9016-af6e758993a6` |
| `loinc\|5799-2` | Leukocyte esterase [Presence] in Urine by Test strip | `Observation/51c60af3-b24e-2fea-ba95-92470a84d15b` |
| `loinc\|5802-4` | Nitrite [Presence] in Urine by Test strip | `Observation/51c60af3-b24e-2fea-2e8a-0d980e65b8d1` |
| `loinc\|5803-2` | pH of Urine by Test strip | `Observation/51c60af3-b24e-2fea-77e2-63f85ca38e25` |
| `loinc\|5804-0` | Protein [Mass/volume] in Urine by Test strip | `Observation/51c60af3-b24e-2fea-3dba-015303c18474` |
| `loinc\|5811-5` | Specific gravity of Urine by Test strip | `Observation/51c60af3-b24e-2fea-1a3d-2baf01dc7805` |
| `loinc\|5821-4` | Leukocytes [#/area] in Urine sediment by Microscopy high power field | `Observation/51c60af3-b24e-2fea-3025-e634cb873304` |
| `loinc\|8247-9` | Mucus [Presence] in Urine sediment by Light microscopy | `Observation/51c60af3-b24e-2fea-4dd4-6f8623f34070` |

**8. v1-003** (T04, `Patient/222961b5-c6d7-0a8b-e6a5-c960d64b0026`)  
Which results appear in diagnostic reports from encounters where "tropicamide 5 MG/ML Ophthalmic Solution" was prescribed?

| gold code | display | evidence |
|---|---|---|
| `loinc\|79818-1` | Study observation Right retina by OCT | 12 records: `Observation/222961b5-c6d7-0a8b-2851-e9bf4c4f5a14`, `Observation/222961b5-c6d7-0a8b-2a23-02bc9ede5a58`, `Observation/222961b5-c6d7-0a8b-3b95-d40dda57ded8`, `Observation/222961b5-c6d7-0a8b-3dc8-b92b3f9fd927`, `Observation/222961b5-c6d7-0a8b-770d-3cd632b77ef8`, `Observation/222961b5-c6d7-0a8b-77fc-84730e8de4f3`, `Observation/222961b5-c6d7-0a8b-7d6d-f2f0077efa2c`, `Observation/222961b5-c6d7-0a8b-9d1b-d4891145870c`, `Observation/222961b5-c6d7-0a8b-e0d9-2540ddc73a4e`, `Observation/222961b5-c6d7-0a8b-e22b-7da682f11fbc`, `Observation/222961b5-c6d7-0a8b-ebcb-e2882fa21917`, `Observation/222961b5-c6d7-0a8b-fb45-d99e6b029c71` |
| `loinc\|79819-9` | Study observation Left retina by OCT | 12 records: `Observation/222961b5-c6d7-0a8b-0b91-1b8db1de259a`, `Observation/222961b5-c6d7-0a8b-26df-d52f347b1dc0`, `Observation/222961b5-c6d7-0a8b-469f-053d12a040b2`, `Observation/222961b5-c6d7-0a8b-6e54-f001ca7ec921`, `Observation/222961b5-c6d7-0a8b-9bcc-c1133ae9e7e6`, `Observation/222961b5-c6d7-0a8b-aa08-93f79b03e33a`, `Observation/222961b5-c6d7-0a8b-b424-438d075279b6`, `Observation/222961b5-c6d7-0a8b-b6f9-dfd932dd150c`, `Observation/222961b5-c6d7-0a8b-d093-a7182a0e8ffa`, `Observation/222961b5-c6d7-0a8b-e57b-56e5fd36f003`, `Observation/222961b5-c6d7-0a8b-e5b9-7f71f036246b`, `Observation/222961b5-c6d7-0a8b-e664-9065c3446055` |

**9. v1-017** (T07, `Patient/53234cca-6334-6efc-8dda-16ae996c6702`)  
Which care plans address conditions that "lisinopril 10 MG Oral Tablet" was prescribed for?

| gold code | display | evidence |
|---|---|---|
| `sct\|443402002` | Lifestyle education regarding hypertension (procedure) | `CarePlan/53234cca-6334-6efc-0549-61d885f23471` |

**10. v1-013** (T07, `Patient/37d2ab64-9f4b-198e-a81e-11caddd33c9b`)  
Which care plans address conditions that "Hydrochlorothiazide 25 MG Oral Tablet" was prescribed for?

| gold code | display | evidence |
|---|---|---|
| `sct\|443402002` | Lifestyle education regarding hypertension (procedure) | `CarePlan/37d2ab64-9f4b-198e-895a-652347f8f4b0` |

Code systems: `rxnorm` = http://www.nlm.nih.gov/research/umls/rxnorm, `sct` = http://snomed.info/sct,
`loinc` = http://loinc.org.

### Deviations logged after a test-split call ([runs.md](runs.md) "Deviations")

No change was made to the model, a `num_ctx`, an option or a frozen prompt after the first test-split
call. Four deviations were logged, all on 2026-12-11; the first two are labelled post-hoc:

1. Cypher join-shape check: new code and `results/nl2cypher-v{1,2}/posthoc.json`; no model calls.
2. Suite v2 scored by concept name: a new prompt under `PROMPTS_posthoc.lock`, a gold-side name table
   (`NAMES_v2.lock`, written after the runs), and one new run of each baseline.
3. Scoring correction after Gemini audit: baseline truncation. The rule frozen before the runs also
   counted prompts denser than 2.12 characters per token as truncated, which cannot detect a server
   cut. Re-scored from the committed predictions with no model call: longctx-v1 truncated prompts
   42 → 34 of 58, macro F1 on the untruncated questions 0.302 (n = 16) → 0.329 (n = 24); prompts
   flagged as possibly cut 14 → 0 (longctx-v1) and 3 → 0 (rag-v1). No prompt reached `num_ctx`.
4. Scoring correction after Gemini audit: the `calls.note` text in the 8 LLM `metrics.json` files now
   says that `prompt_tokens` counts the whole prompt of every call.

## 5. Deviations from PLAN.md, and why

- **Template swaps.** v1: T01, T02, T03 replaced by R1, R3, R4; T06 and T08 dropped (item 4). v2: T05
  replaced by R7; T10 dropped. A first v1 selection pass with a broader shortcut set passed only 28
  questions and was reverted to D26 as written ([questions.md](questions.md) deviation 1). v2 added a
  second shortcut, `ignore_assertion`, before any v2 count. Dev template D3 was replaced by D4: the
  graph has no organization names.
- **Suite sizes.** v1 has 58 questions, not 80. v2 has 10, not 20.
- **Resource cap.** `max_resources = 4000` (scripts/cohort/cohort.toml), set after measuring: 36 living
  patients had 336 to 3,486 resources and 4 had 7,071 to 22,608 ([data/cohort/README.md](../data/cohort/README.md)).
- **`years_of_history`.** The "drop to 5" rule did not fire. Tracked `data/cohort` is 3,731,505 bytes
  against a 12 MB budget. The setting does not cut old records: 363 conditions and 339 encounters are
  dated before 2016-01-01.
- **Model and `num_ctx` fallbacks.** Neither fired. The projected total was about 0.75 h, under the 4 h
  rule ([runs.md](runs.md)).
- **Synthea version.** The jar is the v4.0.0 release asset (sha256 checked), but it writes
  `v3.4.0-18-ga07a65555` into its output (data/MANIFEST.cohort.json `version_string_in_output`).
- **One generator thread.** Not in the plan. Two default-pool runs differed in 1 of 27 files; two
  one-thread runs were identical (scripts/cohort/cohort.toml).
- **`SUGGESTS` deferred.** Not implemented. PLAN.md's schema table marks it "deferred, not built", and
  paper-corrections.md says the name is reserved and the edge is not built yet.
- **MedCAT not an extra (D19).** `pyproject.toml` declares only the `neo4j` extra. The adapter is
  tested with a fake object only. PLAN.md now says in all three places that it is not a packaged extra.
- **Suite split into v1 and v2**, as planned, with separate locks.
- **Family-history concepts.** None: neither the cohort nor Synthea's modules has such a code, and D18
  forbids codes from memory. "OTC supplements" became Synthea's OTC medications. That leaves 27
  concepts ([notes.md](notes.md)).
- **No Docker locally.** Neo4j ran from the tarball and Ollama as a second repo-local server on :11435.
- **v2 baseline design flaw and post-hoc measures.** See items 3 and 4.
- **Known issues kept as they are (frozen runs depend on them).** The few-shot set shares one patient
  with suite v2 (v2-004, v2-005), and the baselines' render prints dates only and leaves out a few FHIR
  fields the cohort does not use. Fixing either would change `PROMPTS.lock`, `SUITE_v2.lock` or the
  committed baseline prompts, so both are disclosed (item 3) and guarded by tests instead.
- **Baseline truncation re-scored.** See item 4, "Deviations logged after a test-split call".
- **Caveat wording changed.** Section 7 item 3 originally prescribed the second caveat as "the converter was fixed
  until a floor was met, and the pre-fix values are shown". That is false. The first gold run on the
  cohort scored 1.0, and no converter fix was made in response. G0 was fixed before gold existed. The
  0.9957 is a later, retroactive run. G1 to G6 were found on crafted bundles the cohort does not
  contain. Item 3 uses the true wording, which matches README and
  [eval-disagreements.md](eval-disagreements.md). IMPLEMENTATION.md now carries the corrected sentence,
  with a note that it was changed.

## 6. Downloads, disk and repo size

| download | source | size | licence | hash | path |
|---|---|---|---|---|---|
| `synthea-with-dependencies.jar` v4.0.0 | github.com/synthetichealth/synthea/releases/download/v4.0.0 | 201,164,144 B | Apache-2.0 | sha256 `ed43c20ad40ba5c3bc724503a5af032715fe3c491620b766148e7c2361e6ecc1` | `tools/synthea/` |
| Neo4j Community 5.26.35 tarball | dist.neo4j.org | 140 MB | GPLv3 | sha256 `974b2233…822b` | `tools/neo4j/` |
| `qwen3:30b-a3b-instruct-2507-q4_K_M` | Ollama registry | about 19 GB | Apache-2.0 | digest `19e422b0231392335cfc49cfd172de7034bb1aeabb08aa307cce745c60b272fe` | `.cache/ollama/models` |
| PrimeKG `kg.csv` | Harvard Dataverse doi:10.7910/DVN/IXA7BM, file 6180620 | 981,751,236 B | CC0 1.0 on Dataverse; upstream sources have their own terms | md5 in [primekg.md](primekg.md) | `.cache/primekg/` |
| `rdflib` (dev group) | PyPI | small | BSD-3 | `uv.lock` | uv cache |

Sources: jar from [data/cohort/README.md](../data/cohort/README.md); tarball and model size from
IMPLEMENTATION.md section 3; model digest from [runs.md](runs.md); PrimeKG from
[primekg.md](primekg.md). Exact byte counts measured tonight **(not in a committed file:**
`tools/logs/fetch.log` and Ollama `/api/tags`**)**: tarball 139,818,853 B, sha256
`974b2233bcfe9e7527dbe9aa2e4e5bb648f84156af55d8e986b946dcbb07822b`; model 18,556,699,186 B.

**Disk used** **(not in a committed file:** `du -sh`**)**: `.cache` 18G (Ollama 17G, PrimeKG 936M,
uv 43M); `tools` 2.8G (Neo4j 2.6G, of which transaction logs about 2.2G, a figure that changes while Neo4j
runs; Synthea 192M); `output` 565M; `out` 515M; `.venv` 39M; `.git` 6.5M.

**Repo size** **(not in a committed file:** `git count-objects -vH` and reachable-object counts**)**:

| | objects | on disk |
|---|---|---|
| before the night (`7026605`) | 48 | 0.06 MiB |
| head (`72ab8be`) | 562 | 4.87 MiB (8.13 MiB uncompressed) |
| `git count-objects -vH` now | 565 loose | 6.37 MiB |

**`data/`:** 74 tracked files, 4,055,868 B (budget 20 MB); `data/cohort` 3,731,505 B (budget 12 MB).
Tracked `results/` is 1,049,149 B. (Byte sums of tracked files at `72ab8be`.)

## 7. Reproducibility

**Synthea regeneration was identical after slimming.** On 2026-12-11 `make_cohort.py --check` found both
one-thread reruns identical to each other and to the committed files
([data/cohort/README.md](../data/cohort/README.md)). With the default thread pool, two runs differed in
one CarePlan, which is why the cohort uses one thread.

**Download script.** The jar and Neo4j tarball are fetched and sha256-checked by `scripts/fetch_tools.sh`
(committed; it uses `sha256sum` where there is one, else `shasum -a 256`, so it also runs on Linux
hosts without Perl). `make_cohort.py --check` exits 1 when the reruns differ from each other or from the
committed cohort. It used to live in the gitignored `tools/` folder, where a fresh clone could not see it; the
fact-check for this report caught that, and it was moved.

Commands, from `uv sync` to an LLM re-run (from README, [questions.md](questions.md),
[data/cohort/README.md](../data/cohort/README.md), results/structural/README.md and
[runs.md](runs.md)):

```bash
mise exec -- uv sync --locked --extra neo4j
scripts/fetch_tools.sh                                             # jar + Neo4j tarball, sha256-checked
mise exec -- uv run python scripts/cohort/make_cohort.py --check   # optional: two reruns, vs each other and the committed files
mise exec -- uv run medigraph build data/cohort -o out/cohort.json                          # graph 728dc7dc…
mise exec -- uv run medigraph build data/cohort data/cohort/notes -o out/cohort_notes.json  # graph 922512214d81…
mise exec -- uv run medigraph eval structural --cohort data/cohort --graph out/cohort.json \
  --notes data/cohort/notes --notes-graph out/cohort_notes.json -o results/structural/metrics.json
mise exec -- uv run medigraph notes inject --cohort data/cohort    # rewrites the committed notes and seeds
mise exec -- uv run medigraph gold --cohort data/cohort --out data/eval --suite v1
mise exec -- uv run medigraph gold --cohort data/cohort --out data/eval --suite v2
mise exec -- uv run medigraph eval run --system oracle-python --graph out/cohort.json --out out/oracle-python-v1
scripts/neo4j_local.sh start && mise exec -- uv run medigraph neo4j load out/cohort.json --wipe
mise exec -- uv run medigraph eval run --system oracle-cypher --out out/oracle-cypher-v1
# replay re-score, no model:
mise exec -- uv run medigraph eval score results/*-v1 results/*-v2 results/*-v2-names
mise exec -- uv run medigraph eval posthoc join-shape results/nl2cypher-v1 results/nl2cypher-v2
mise exec -- uv run medigraph eval report --readme README.md
mise exec -- uv run pytest -m "not neo4j"     # includes the RAG and long-context replays
mise exec -- uv run pytest -m neo4j           # NL→Cypher replay; Cypher oracle equals Python oracle
# LLM re-run: first a repo-local Ollama (no script starts one; run_llm_suite.sh refuses any other server)
brew install ollama                          # the server binary only; runs were made on Ollama 0.40.17
mise exec -- ollama serve &                  # mise.toml sets OLLAMA_HOST=127.0.0.1:11435, OLLAMA_MODELS=.cache/ollama/models
mise exec -- ollama pull qwen3:30b-a3b-instruct-2507-q4_K_M
curl -s http://127.0.0.1:11435/api/tags      # digest must be 19e422b0…b272fe (runs.md); a tag can move, another digest is not the frozen model
# LLM re-run on the repo-local Ollama, into a new folder:
mise exec -- uv run medigraph eval run --system nl2cypher --suite v1 --graph out/cohort.json \
  --cohort data/cohort --out out/rerun-nl2cypher-v1 --max-minutes 30
```

Then `rag` (45 minutes cap) and `longctx` (150). For v2, use `out/cohort_notes.json` and
`--cohort data/cohort data/cohort/notes`. `scripts/run_llm_suite.sh` resumes into the complete
`results/<system>-v1/`, so it would do nothing; use a new `--out`. Bitwise repeatability across Ollama
versions is not claimed.

## 8. Time used, and what is still running

**Per milestone** (commit times; the first row assumes a start at 00:00):

| milestone | commit | time | duration |
|---|---|---|---|
| plan and preflight | `ef0e820` | 00:11 | 11 min |
| M3 + M3e | `3a14e67` | 01:23 | 72 min |
| M3 CI fix | `178f932` | 01:26 | 3 min |
| M4 | `ee47106` | 02:22 | 56 min |
| M6a | `519d25f` | 03:53 | 91 min |
| M7 code | `b4dc817` | 05:06 | 73 min |
| M7 v1 runs | `62e9021` | 05:57 | 51 min (model time 47.4 min) |
| M5 | `53a743b` | 06:58 | 61 min |
| M6b | `7a4590c` | 08:16 | 78 min |
| M7 v2 runs | `3cef25a` | 08:30 | 14 min (model time 10.2 min) |
| M8 | `c9c32d2` | 09:23 | 53 min |
| post-hoc | `72ab8be` | 10:46 | 83 min |
| report | `5649a22` | 11:26 | 40 min |
| Gemini audit and fixes | `f57eb55` | 12:57 | 91 min |

Total: 12 h 57 min.

**Per LLM system** (totals, mean and median from `llm.calls` in each metrics.json; first-call and
per-patient splits from each run's predictions.jsonl):

| system | questions | total | per question | cold vs warm |
|---|---|---|---|---|
| NL→Cypher v1 | 58 (64 calls) | 160.8 s | mean 2.77 s, median 1.78 s | first call 4.97 s (load 1.52 s); warm mean 2.73 s |
| NL→Cypher v2 | 10 (14 calls) | 56.3 s | mean 5.63 s, median 5.20 s | first call 7.88 s (load 1.53 s) |
| RAG v1 | 58 | 586.6 s | mean 10.11 s, median 10.26 s | no reload (same `num_ctx` as NL→Cypher); first 8.68 s |
| RAG v2 | 10 | 51.7 s | mean 5.17 s, median 4.78 s | |
| RAG v2, names (post-hoc) | 10 | 46.4 s | mean 4.64 s, median 4.26 s | first 7.10 s (load 1.78 s) |
| long context v1 | 58 | 2,093.8 s | mean 36.1 s, median 3.21 s | first question per patient (16) mean 122.6 s; later (42, cached prefix) mean 3.17 s |
| long context v2 | 10 | 502.9 s | mean 50.3 s, median 41.6 s | first per patient (7) mean 71.6 s; later (3) 0.45 s |
| long context v2, names (post-hoc) | 10 | 519.0 s | mean 51.9 s, median 47.9 s | first per patient 73.7 s; later 1.13 s |

**Still running** **(not in a committed file:** `ps`, `lsof` after the audit**)**: nothing from this
work. The repo-local Ollama (127.0.0.1:11435), the local Neo4j (bolt://127.0.0.1:7687) and the night's
`caffeinate` were stopped after the audit; nothing listens on 11435 or 7687.

- To run live again: `scripts/neo4j_local.sh start` for Neo4j and `mise exec -- ollama serve` for the
  repo-local Ollama. Replays from the committed caches need neither.
- Do **not** run `pkill ollama`: pid 825 is your own Homebrew Ollama on :11434, which was never touched.
- colima/lima were running before the night and are not used by this work. Leave them.

## 9. Needs you

1. **Review the draft PR** https://github.com/supermax01/medigraph/pull/1, and merge it yourself if you
   accept it. The agent never merges.
2. **Optional Anthropic re-run.**
   - Logged tokens (`llm.calls` in each metrics.json): the 6 frozen runs made 214 calls with 4,321,122
     prompt and 23,427 completion tokens. Long context v1 alone is 3,012,836 prompt tokens. The two
     post-hoc names runs add 426,063 prompt and 409 completion tokens.
   - **Cost estimate (not in a committed file:** prices from the claude-api skill's table cached
     2026-11-03, not checked live**)**: about $18–28 on Claude Opus 5.5, $9–14 on Sonnet 5.5,
     $0.45–0.70 on Haiku 5.5. This assumes Claude's tokenizer gives 1.0–1.35× the Qwen counts, 0–1,000
     thinking tokens per call, and no prompt caching. Check current prices first.
   - **Blocker:** `AnthropicBackend` in src/medigraph/llm.py always sends `temperature` 0 and a pinned
     `anthropic-version`. Per the same skill table (not checked live), current models reject
     non-default sampling parameters, and thinking would eat into the frozen `max_tokens` of 512 or
     256. As written, the backend fits only an older model. Fix this before a run.
   - Command (needs `ANTHROPIC_API_KEY` exported; not run against the real API):

     ```bash
     mise exec -- uv run medigraph eval run --system <nl2cypher|rag|longctx> --suite v1 \
       --graph out/cohort.json --cohort data/cohort --llm anthropic:<model id> --backend anthropic \
       --out results/<system>-v1-anthropic --resume
     ```
3. **Optional MedCAT run** with your own licensed model pack. The adapter is tested with a fake object
   only.
4. **Review the PrimeKG link sample**: 30 links in [primekg.md](primekg.md), unreviewed.
5. **Portfolio page:** decide whether to update it from [paper-corrections.md](paper-corrections.md).
   If you do, it should read as current.
6. **Delete the downloads?**
   - The model: about 19 GB in `.cache/ollama`. The repo server is stopped, so delete `.cache/ollama`
     (or start the server and run `OLLAMA_HOST=127.0.0.1:11435 ollama rm
     qwen3:30b-a3b-instruct-2507-q4_K_M`). Without it, live LLM re-runs stop working; replays from the committed caches still
     work.
   - `kg.csv`: 981,751,236 B in `.cache/primekg/`. Deleting it disables only `medigraph link primekg`;
     `scripts/fetch_primekg.py` downloads it again.
   - Also: about 2.2G of Neo4j transaction logs (the size changes while Neo4j runs) in `tools/neo4j/current/data/transactions` **(not in a
     committed file:** `du`**)**.

## 10. Next steps, in order

1. Review the PR.
2. Grow the suite toward the proposal's 100 questions. Most temporal templates fail on Synthea, because
   of same-time stamps and single recordings. Templates whose shortcuts differ from gold on this data
   are needed, and each needs counts before it is chosen.
3. Before any new frozen v2 run, fix the scoring basis for the baselines (names or a lexicon), and
   freeze it in a new lock first.
4. If NL→Cypher is tuned, do it on the dev split only, and freeze a new prompt lock before any test
   call. The join-shape check is a candidate repair trigger. Report it as a new, labelled run next to
   the frozen one.
5. Optional: fix `AnthropicBackend` and make the Anthropic re-run.
6. Review the PrimeKG links and measure their precision.
7. Free disk: with Neo4j stopped (it is), clear the Neo4j transaction logs and, if you choose, the
   model and `kg.csv`.
