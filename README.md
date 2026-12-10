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
5. **Extract** concepts from notes (planned: an open extractor by default, MedCAT optional).
6. **Export** as JSON now; Neo4j and RDF are planned.

## Try it

Needs Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/supermax01/medigraph && cd medigraph
uv sync
uv run medigraph build tests/fixtures/ -o out/graph.json        # a small synthetic patient
uv run medigraph query out/graph.json timeline                  # visits in order
uv run medigraph query out/graph.json series --code 'Concept/LOINC|2160-0'   # creatinine trend
uv run medigraph query out/graph.json explain --anchor MedicationRequest/00000000-0000-4000-8000-000000000031
```

## Graph schema

See [docs/PLAN.md](docs/PLAN.md#graph-schema-v01) for the full node and edge list.

## Evaluation

The planned metrics follow the proposal: structured completeness ≥ 0.95, code-binding accuracy ≥ 0.90,
multi-hop F1 ≥ 0.75 on 100 questions, and a Cypher hallucination rate ≤ 0.05. Gold answers are computed from the raw
FHIR by separate code, so the graph is never graded against itself.

## Status

| Part | State |
|---|---|
| FHIR R4 bundle → typed graph with provenance | works on the test fixture; not yet run on a Synthea cohort |
| Time ordering (`PRECEDES`, `NEXT_IN_SERIES`) | works on the test fixture |
| Built-in queries (`timeline`, `events`, `series`, `after`, `explain`) | works on the test fixture |
| Synthea cohort | planned |
| Neo4j export | planned |
| Note extraction | planned |
| Evaluation suite | planned |
| Plain-English → Cypher | planned |

The full plan is in [docs/PLAN.md](docs/PLAN.md).

## Background

This repo builds the system described in the proposal
[*Medigraph: A Patient-Centric Clinical Knowledge Graph for Multi-Hop Reasoning over FHIR*](https://chandravikram.com/papers/16-medigraph).
A source-checked list of corrections to that proposal, including related work it should cite, is in
[docs/paper-corrections.md](docs/paper-corrections.md).

## Licence

Apache-2.0. See [LICENSE](LICENSE).
