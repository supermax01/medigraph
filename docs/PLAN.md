# Medigraph build plan

Goal: an open pipeline that turns one patient's FHIR R4 bundle (plus optional notes) into a typed knowledge graph
with provenance on every edge, which you can query with Cypher or plain-English questions. It comes with an
evaluation suite that measures how complete and correct the graph is and how well multi-hop questions get answered.
The plan follows the [proposal](https://chandravikram.com/papers/16-medigraph), with the fixes listed in
[paper-corrections.md](paper-corrections.md).

## Decisions

| Topic | Choice | Why |
|---|---|---|
| Language | Python 3.12, uv, hatchling, ruff, pytest | Matches the other repos; FHIR, NLP and graph libraries are all available in Python |
| Input | FHIR R4 `Bundle` JSON (transaction or collection) | What Synthea, HAPI and `$everything` produce |
| Synthetic data | [Synthea](https://github.com/synthetichealth/synthea) (Apache-2.0), fixed seed, small cohort committed to the repo | Real-shaped FHIR with SNOMED CT / RxNorm / LOINC codes, safe to publish |
| In-memory graph | Our own typed model (`medigraph.graph`), exportable | Easy to test, no server needed, the single source of truth |
| Graph database | Neo4j Community 5.x (GPLv3) in Docker, optional | Named in the proposal, standard Cypher. Kùzu was archived in Oct 2025, and the LadybugDB wheel fails to load on macOS without Homebrew OpenSSL |
| Other exports | RDF (Turtle, N-Triples) from a hand-written writer, rdflib in tests only; CSV files for PyG `HeteroData` | For SPARQL and GNN users, as the proposal says; no new runtime dependency |
| Terminology | Bind to source codes (SNOMED CT, RxNorm, LOINC, CVX). UMLS CUI mapping is an optional plug-in for licensed users | UMLS licences are personal, so the repo can't ship UMLS |
| Note extraction | Plug-in interface. The default is an open dictionary + NegEx-style extractor. A MedCAT v2 adapter (`medigraph build --extractor medcat`) works with your own installed `medcat>=2` and model pack; it is not a packaged extra and has not been run against a real pack. An LLM extractor is optional | CI has to run without licensed models |
| NL → Cypher | LLM translation (Claude by default, any provider through one interface), then a check against the schema before running | The proposal's hallucination metric needs that check |
| Licence | Apache-2.0 | Same as Synthea and MedCAT; allows reuse |

## Graph schema (v0.1)

**Event nodes** (one per patient fact): `Patient`, `Encounter`, `Condition`, `Observation`, `MedicationRequest`,
`Procedure`, `Immunization`, `AllergyIntolerance`, `DiagnosticReport`, `Note`, `Mention` (a span found in a note).
**Concept nodes** (shared, one per code): `Concept {system, code, display}`. **Provider nodes**: `Practitioner`, `Organization`.

Node ids are the FHIR reference (`Observation/abc`, `DocumentReference/xyz`), so they stay traceable. Labels are the
resource type, except that `DocumentReference` becomes `Note`. Unresolved references become stub nodes with
`unresolved: true` and are counted in the build report. Contained resources become nodes named `Owner/id#cid`.
When the same resource appears twice, the copy with the newer `meta.lastUpdated` is kept and the duplicate is counted.

| Edge | From → To | Source | Kind |
|---|---|---|---|
| `HAS_ENCOUNTER`, `HAS_CONDITION`, `HAS_FINDING` (Observation), `PRESCRIBED`, `UNDERWENT` (Procedure), `RECEIVED` (Immunization), `HAS_ALLERGY`, `HAS_REPORT`, `HAS_NOTE`, `ADMINISTERED` (MedicationAdministration), `HAS_CAREPLAN`, … | Patient → event | `subject` / `patient` | asserted |
| `NOT_PRESCRIBED`, `NOT_UNDERWENT`, … | Patient → event that did not happen | `doNotPerform`, status `not-done` / `not-taken` / `declined` (node gets `negated: true`; left out of queries and time chains by default; `entered-in-error` records are skipped and counted) | asserted |
| `DURING` / `IN_EPISODE` | event → Encounter / EpisodeOfCare | `encounter`, `context` (MedicationAdministration etc.), `context.encounter` (DocumentReference) | asserted |
| `CODED_AS` | event → Concept (the edge to the primary coding has `primary: true`) | `code`, `vaccineCode`, `medicationCodeableConcept`, `medicationReference→Medication.code` | asserted |
| `HAS_VALUE` | Observation → Concept | `valueCodeableConcept` | asserted |
| `MODALITY`, `BODY_SITE` | ImagingStudy → Concept | `series.modality`, `series.bodySite` | asserted |
| `REASON` | event → Condition or Concept | `reasonReference`, `reasonCode`, `addresses` | asserted |
| `DIAGNOSIS` | Encounter → Condition | `Encounter.diagnosis.condition` | asserted |
| `RESULT_OF` | Observation → DiagnosticReport | `DiagnosticReport.result` | asserted |
| `MEMBER_OF` | Observation → Observation (panel) | `hasMember` | asserted |
| `PERFORMED_BY` | event → Practitioner/Organization | `participant.individual/member/actor/onBehalfOf`, `performer`, `serviceProvider`, `requester`, `recorder`, `asserter`, `author`, `managingOrganization` | asserted |
| `PRECEDES` | Encounter → next Encounter (same patient) | start times | derived |
| `NEXT_IN_SERIES` | event → next event with the same label and code (same patient) | start times | derived |
| `MENTIONED_IN`, `REFERS_TO` | Mention → Note, Mention → Concept | note extraction (M5) | extracted |
| `CONTRAINDICATES` | Concept → Concept (RxNorm drug → SNOMED CT condition) | PrimeKG contraindication rows, exact-name link (M8) | knowledge |
| `SUGGESTS` | event → event | rule, e.g. a drug start followed by a rising lab; **deferred, not built** | inferred, soft |
| `CROSS_REF` | Concept → `PrimeKG` node | optional exact-name linking (M8), in a separate output file | knowledge |

The two time chains give the full order by following them (transitive closure) without storing every pair of
events. Events with the same timestamp are left unordered.

Every edge carries `provenance = {kind, source, resource_ref | note_span, rule?}`. Nodes carry `effective_start`,
`effective_end` and `status` where FHIR has them. Negated note mentions are kept as `Mention {negated: true}`
and never turned into positive facts.

## Evaluation (matches Table 1 of the proposal)

Gold answers are computed from the raw FHIR bundle and note seeds by **separate code** that never reads the graph.
Independence is at the code level only: the structural spec ([eval-spec.md](eval-spec.md)) was written after
reading the converter and, where this plan was silent, mostly follows the converter's choices.

| Metric | Definition | Target |
|---|---|---|
| Completeness, structured | gold structured facts found as nodes and edges | ≥ 0.95 |
| Completeness, note-only | injected facts that appear only in notes and were recovered | reported (target set once a baseline exists) |
| Code-binding accuracy | event nodes linked to the correct system and code | ≥ 0.90 |
| Multi-hop F1 | set-F1 over 100 questions that each need ≥ 3 graph hops | ≥ 0.75 |
| Cypher hallucination rate | NL→Cypher queries that use node labels, relationships or properties that don't exist | ≤ 0.05 |
| Baselines | the same 100 questions with chunked RAG and with the full record in context | reported |

## Milestones

- **M0, scaffold:** repo, licence, README, CI (ruff + pytest), plan and corrections docs. *(done)*
- **M1, FHIR → graph:** typed model, bundle parser, reference resolution, concept nodes, provenance, JSON export, CLI `medigraph build`. Tests on a hand-written fixture bundle. *(done)*
- **M2, time:** `PRECEDES` and `NEXT_IN_SERIES` edges, and a CLI `medigraph query` for common traversals in pure Python. *(done)*
- **M3, Synthea cohort:** pinned generator script, a committed 25-patient seeded cohort, a stats report.
  Includes M3e, structural gold: gold facts computed from the raw FHIR by separate code, the rulebook in
  [eval-spec.md](eval-spec.md), and `medigraph eval structural`. *(works on a 25-patient synthetic Synthea
  cohort. The first gold run on the cohort scored structured completeness 1.0 and code binding 1.0,
  with no fix made in response to it; the one cohort bug (G0) had been fixed before gold existed. A
  later, retroactive run against the converter as it stood before M3 gave exact binding 0.9957, so the
  metric would have caught G0. Six more converter bugs were found on crafted shapes that the cohort
  does not contain; see [eval-disagreements.md](eval-disagreements.md).)*
- **M4, Neo4j:** Cypher loader (batched `UNWIND`), docker-compose, an integration test against a live Neo4j in CI.
  *(works on the test fixture and the 25-patient synthetic cohort with Neo4j Community 5.26.35: `medigraph neo4j
  load` reads back to the same content hash, a second load creates nothing, and Cypher versions of `timeline`,
  `events`, `series` and `started_after` return the same answers as `query.py` in the cases tested for each of the
  25 patients. Loading the
  cohort with `--wipe` took 5.2 to 5.6 s over 3 runs on the repo-local tarball. The CI `neo4j` job runs the same
  tests against the digest-pinned container; see [neo4j.md](neo4j.md).)*
- **M5, notes:** generator for injected note-only facts, an open dictionary + negation extractor, a MedCAT v2 adapter (bring your own `medcat>=2` and model pack; not a packaged extra).
  *(works on medigraph's own injected synthetic notes: 75 templated notes for the 25 synthetic cohort
  patients, 179 note-only facts (codes the patient's structured record lacks), 53 of them (about 30%) negated, from 27
  concepts whose codes come from Synthea's module JSON; the family-history group has no concepts, because
  neither the cohort nor Synthea's modules has such a code, and "OTC supplements" became Synthea's OTC
  medications. The dictionary + NegEx-style extractor found 85 of 126 present facts (0.675, exactly the
  facts not written in a held-out form), 35 of 53 negated facts with the negation right for all 35 (1 by
  construction: the fixed negated frames are tested to read as negated), and had mention precision 1.0
  (near 1 by construction). These come from templated synthetic text and a lexicon built partly from the
  injector's own vocabulary, so they are largely set by design and say nothing about real notes. The
  MedCAT adapter is not a declared extra (D19) and is tested with a fake object only. `medigraph build
  data/cohort` is unchanged; the notes are passed explicitly. See [notes.md](notes.md).)*
- **M6, gold + eval:** separate gold builder, the 100-question multi-hop suite (template-based, ≥ 3 hops), the metrics above, `medigraph eval`.
  *(M6a, the structured part: suite v1 is frozen with 58 questions on the 25-patient synthetic cohort, all
  discriminative, gold from raw FHIR; only the 10 T09 questions have a temporal join, and each question's
  closest shortcut would still score a mean F1 of 0.549. The target was 80 structured questions from 8
  templates, and it was missed because five planned templates failed the selection rules and only three
  reserves passed (see [questions.md](questions.md)). `medigraph eval run|score|report|explain` work; the Python oracle and the
  canonical Cypher agree with gold on every question, which is a graph construction check, not question
  answering. The trap fixture found one spec gap (entered-in-error via `verificationStatus`), now covered
  by S10 on both sides. A review then found two oracle-side gaps that the cohort does not exercise
  (matching parameters on any coding instead of the primary coding; reading only the first category
  coding and any value type); both are fixed, with trap cases for each (see
  [eval-disagreements.md](eval-disagreements.md)). M6b, the note questions: suite v2 is frozen with 10
  questions, all discriminative, about medigraph's own injected synthetic note facts, gold from the note
  seeds plus raw FHIR. The target was 20 questions from T05 and T10, and it was missed: both failed the
  50% discriminative rule (ignoring negation gives the gold answer for most T05 candidates, dropping the
  time filter for most T10 candidates), so T05 was replaced by a note reserve written after they failed (R7, denied
  findings at encounters for a reason) and T10 was dropped; v2 has no temporal join. Over v1 and v2, 68
  questions are discriminative, above the floor of 62. On the graph built with the notes, the Python and
  Cypher oracles agree with each other on every v2 question and every note-template candidate, and
  score F1 0.867 against gold: they miss exactly the 2 of 12 gold items written in held-out forms, by
  design (a graph construction check, not question answering). See [questions.md](questions.md).)*
- **M7, NL → Cypher:** LLM translator, schema checker, hallucination metric, the RAG and long-context baselines.
  *(done for suite v1, one run of one local 4-bit model (`qwen3:30b-a3b-instruct-2507-q4_K_M`) with frozen
  prompts: NL→Cypher macro F1 0.170, target ≥ 0.75 not met; hallucination rate 0.000, target met, but most
  queries used real names in the wrong direction and returned nothing. Baselines on raw FHIR: RAG 0.221,
  long context 0.331; all below the best-shortcut reference 0.549. Suite v2 (10 note questions): all three
  score 0.000; for the two baselines v2 is not a fair test, because answers are codes and the notes hold none. See [runs.md](runs.md). The baselines
  read the raw FHIR, not the graph. Post-hoc, added 2026-12-11 after these runs and labelled so, never
  replacing the numbers above: a join-shape check of the committed queries (no model call) finds a
  relationship pattern the graph has only reversed or not at all in 34 of 58 v1 first-attempt queries
  (0.586) and in all 10 v2 queries (it could place only 72 of the 110 v2 relationship patterns); and on
  v2 the two baselines, asked for concept names under a separate `PROMPTS_posthoc.lock` and scored by
  name, score RAG 0.427 and long context 0.200, against NL→Cypher's 0.000 on the same concept basis
  (equal to its code score), all three below the v2 best-shortcut reference 0.693; 10 questions,
  indicative only.)*
- **M8, extras:** PrimeKG cross-links, `CONTRAINDICATES`, RDF export, a GNN-ready export (PyG `HeteroData`).
  *(RDF export works: on the 25-patient synthetic cohort graph it wrote 1,346,379 Turtle triples, the
  number the formula gives, and rdflib parsed them back. The PyG export writes per-label node CSVs and
  per-(label, type, label) edge CSVs whose index ranges and counts are tested; the `HeteroData` loader
  needs torch_geometric, which is not installed, so it has not been run and its test is skipped. The
  PrimeKG link ran on the cohort graph with the real `kg.csv` (no rows committed): exact names linked
  54 of 94 RxNorm concepts by at least one ingredient (47 by every ingredient) and 16 of 138 SNOMED CT
  condition concepts and added 41 `CONTRAINDICATES` edges, into a separate file; precision not
  measured, links unreviewed, not clinical advice. See
  [exports.md](exports.md) and [primekg.md](primekg.md).)*

## Not in v0.1

Real patient data, clinical use, writing to FHIR servers, and training a GNN (we only export data a GNN can use).
