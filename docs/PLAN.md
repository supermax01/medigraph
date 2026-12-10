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
| Other export | RDF/Turtle (rdflib), later | For SPARQL users, as the proposal says |
| Terminology | Bind to source codes (SNOMED CT, RxNorm, LOINC, CVX). UMLS CUI mapping is an optional plug-in for licensed users | UMLS licences are personal, so the repo can't ship UMLS |
| Note extraction | Plug-in interface. The default is an open dictionary + NegEx-style extractor. MedCAT v2 (`medcat>=2`) is an optional extra that uses your own model pack. An LLM extractor is optional | CI has to run without licensed models |
| NL → Cypher | LLM translation (Claude by default, any provider through one interface), then a check against the schema before running | The proposal's hallucination metric needs that check |
| Licence | Apache-2.0 | Same as Synthea and MedCAT; allows reuse |

## Graph schema (v0.1)

**Event nodes** (one per patient fact): `Patient`, `Encounter`, `Condition`, `Observation`, `MedicationRequest`,
`Procedure`, `Immunization`, `AllergyIntolerance`, `DiagnosticReport`, `Note`, `Mention` (a span found in a note).
**Concept nodes** (shared, one per code): `Concept {system, code, display}`. **Provider nodes**: `Practitioner`, `Organization`.

| Edge | From → To | Source | Kind |
|---|---|---|---|
| `HAS_ENCOUNTER` | Patient → Encounter | `Encounter.subject` | asserted |
| `HAS_FINDING` / `HAS_CONDITION` / `PRESCRIBED` / … | Patient → event | `subject` reference | asserted |
| `DURING` | event → Encounter | `encounter` reference | asserted |
| `CODED_AS` | event → Concept | `code` / `medicationCodeableConcept` | asserted |
| `REASON` | MedicationRequest/Procedure/Encounter → Condition | `reasonReference` | asserted |
| `RESULT_OF` | Observation → DiagnosticReport | `DiagnosticReport.result` | asserted |
| `PERFORMED_BY` | Encounter → Practitioner/Organization | `participant`, `serviceProvider` | asserted |
| `MENTIONED_IN` | Mention → Note | note extraction | extracted |
| `REFERS_TO` | Mention → Concept | note extraction | extracted |
| `PRECEDES` | event → event (same patient, by time) | timestamps | derived |
| `CONTRAINDICATES` | Concept → Concept | knowledge source (PrimeKG, curated list) | knowledge |
| `SUGGESTS` | event → event | rule (for example, a drug started before a lab trend) | inferred, soft |
| `CROSS_REF` | Concept → PrimeKG node | optional linking | knowledge |

Every edge carries `provenance = {kind, source, resource_ref | note_span, rule?}`. Nodes carry `effective_start`,
`effective_end` and `status` where FHIR has them. Negated note mentions are kept as `Mention {negated: true}`
and never turned into positive facts.

## Evaluation (matches Table 1 of the proposal)

Gold answers are computed from the raw FHIR bundle and note seeds by **separate code** that never reads the graph,
so the graph is never graded against itself.

| Metric | Definition | Target |
|---|---|---|
| Completeness, structured | gold structured facts found as nodes and edges | ≥ 0.95 |
| Completeness, note-only | injected facts that appear only in notes and were recovered | reported (target set once a baseline exists) |
| Code-binding accuracy | event nodes linked to the correct system and code | ≥ 0.90 |
| Multi-hop F1 | set-F1 over 100 questions that each need ≥ 3 graph hops | ≥ 0.75 |
| Cypher hallucination rate | NL→Cypher queries that use node labels, relationships or properties that don't exist | ≤ 0.05 |
| Baselines | the same 100 questions with chunked RAG and with the full record in context | reported |

## Milestones

- **M0, scaffold:** repo, licence, README, CI (ruff + pytest), plan and corrections docs. *(today)*
- **M1, FHIR → graph:** typed model, bundle parser, reference resolution, concept nodes, provenance, JSON export, CLI `medigraph build`. Tests on a hand-written fixture bundle. *(today)*
- **M2, time:** `PRECEDES` edges, active intervals, and a CLI `medigraph query` for common traversals in pure Python. *(today)*
- **M3, Synthea cohort:** pinned generator script, a committed 25-patient seeded cohort, a stats report.
- **M4, Neo4j:** Cypher loader (batched `UNWIND`), docker-compose, an integration test against a live Neo4j in CI.
- **M5, notes:** generator for injected note-only facts, an open dictionary + negation extractor, a MedCAT v2 adapter (optional extra).
- **M6, gold + eval:** separate gold builder, the 100-question multi-hop suite (template-based, ≥ 3 hops), the metrics above, `medigraph eval`.
- **M7, NL → Cypher:** LLM translator, schema checker, hallucination metric, the RAG and long-context baselines.
- **M8, extras:** PrimeKG cross-links, `CONTRAINDICATES`, RDF export, a GNN-ready export (PyG `HeteroData`).

## Not in v0.1

Real patient data, clinical use, writing to FHIR servers, and training a GNN (we only export data a GNN can use).
