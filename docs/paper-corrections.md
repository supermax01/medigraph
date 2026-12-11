# Corrections to the Medigraph proposal (portfolio paper 16)

Checked on 2026-12-10 against the primary sources, read through Exa search and fetch. Each citation was
checked by one agent and then re-checked by a second agent asked to prove the first one wrong.
Source page: <https://chandravikram.com/papers/16-medigraph>

## Summary

All 13 references exist, and their authors, venues and years are right. Most numbers are right.
Six fixes are needed: two wrong numbers, one wrong page number, one example that isn't in the cited paper,
one statement about MedCAT that turns its result upside down, and two claims that go too far.

## Factual errors (fix these)

| # | Where | The paper says | It should say | Source |
|---|---|---|---|---|
| 1 | §2.5, ref [13] | 157 diseases / 491 symptoms | **156** diseases / 491 symptoms. The 273,174 records are emergency-department visits, not unique patients. | [Sci Rep 7:5994](https://www.nature.com/articles/s41598-017-05778-z) |
| 2 | §2.3, ref [7] | MedCAT, trained on ~8.8B words from ~17M records at three London hospitals, gets UMLS F1 0.448–0.738 "depending on concept type" | Two separate experiments are mixed together. **0.448–0.738** is base MedCAT, self-supervised on MIMIC-III only, linking to UMLS on three **public datasets** (MedMentions 0.448, MedMentions-Disorders 0.495, ShARe/CLEF 0.738). The range is across datasets, not concept types; earlier tools scored 0.429–0.650. The 8.8B-word corpus is one NHS Trust (King's College Hospital). The "3 London hospitals" are KCH, UCLH and SLaM, where SNOMED CT extraction after fine-tuning reached mean **F1 0.926–0.947**. | [arXiv 2010.01165](https://arxiv.org/abs/2010.01165), Tables 2 and 5 |
| 3 | §6 Limitations | "MedCAT's reported F1 range of 0.448–0.738 is the practical ceiling for note-derived concept extraction" | That range is a **floor**: no supervision, strict exact-span matching, and partly PubMed abstracts rather than notes. Suggested wording: *"Off-the-shelf MedCAT trained only self-supervised reaches F1 0.448–0.738 for UMLS linking on public benchmarks; site-specific fine-tuning raised SNOMED CT F1 to ~0.93–0.95 in the original study, but that needs locally annotated data."* | same |
| 4 | ref [12] | "IJCAI 2024 … proceedings/2024/637" read as a page | 637 is the paper number. Cite as *Proc. IJCAI-24, pp. 5763–5771, doi:10.24963/ijcai.2024/637*. (The 65.68% precision@10 is right: next-visit diagnosis prediction, MIMIC-IV.) | [IJCAI BibTeX](https://ijcai.org/proceedings/2024/bibtex/637) |
| 5 | §2.2, ref [5] | Example "Naproxen 250 MG Oral Tablet", cited to the RxNorm paper | The naming pattern is right, but naproxen isn't in Nelson et al. 2011. Use its own example, "Celecoxib 200 MG Oral Capsule", or mark naproxen as your own illustration. | [PMC3128404](https://pmc.ncbi.nlm.nih.gov/articles/PMC3128404/) |
| 6 | §2.5, ref [13] | "learned … using noisy-OR Bayesian networks" | They compared three models (logistic regression, naive Bayes, noisy-OR); noisy-OR was **the best of the three** (p < 0.01). | same as #1 |

## Claims that go too far (soften these)

**"What does not exist is a reusable patient-centric KG construction pipeline…" (abstract).**
No single open system does all four steps together (FHIR bundle ingestion, terminology grounding,
entities taken from notes, multi-hop querying), so a gap remains. But every piece has prior art, and the
paper cites none of it:

- FHIR-to-graph converters: [CyFHIR](https://github.com/Optum/CyFHIR) (Optum, 2020),
  [fhir2neo4j](https://github.com/fznkw/fhir2neo4j), MeDaX (MIE 2024, [doi](https://doi.org/10.3233/shti240423)),
  and the official [FHIR RDF/Turtle](https://www.hl7.org/fhir/R4/rdf.html) form.
- Graph-based question answering over patient records: MediGRAF (Front. Digit. Health 2026, [doi](https://doi.org/10.3389/fdgth.2026.1780700)),
  CONDOR (MIT 2025, [hdl](https://hdl.handle.net/1721.1/164664)), FHIRViz (ACM BCB 2024, [doi](https://doi.org/10.1145/3698587.3701392)).
- **Closest designs:** Anagnou et al., *Knowledge Graphs vs. SQL over Structured EHR Data* (Future Internet 2026,
  [doi](https://doi.org/10.3390/fi18070365)). It uses Synthea patient KGs with shared SNOMED/RxNorm/LOINC concept nodes and 334
  multi-hop and temporal questions, with public code. Kim et al., Nature Medicine 2026
  ([link](https://www.nature.com/articles/s41591-026-04695-x)) builds a patient KG from structured data plus note entities
  extracted by an LLM. It is proprietary and not FHIR.

Suggested wording: *"FHIR-to-graph converters (CyFHIR, MeDaX) and graph-RAG systems over EHRs (MediGRAF, CONDOR)
exist, and large proprietary patient KGs that merge structured data with note extractions have been reported.
To our knowledge none is an open, reusable pipeline that combines FHIR R4 bundle ingestion, terminology-grounded
concept nodes, note-derived entities with provenance and negation, and an evaluation on multi-hop patient questions."*

**"…unanswerable with either vanilla RAG or long-context LLMs" (§1).** The evidence shows these methods *struggle*,
not that they *can't* answer. FHIR-AgentBench ([arXiv 2509.19319](https://arxiv.org/abs/2509.19319)): putting the full
FHIR record in context failed under a 32k-token cap, and the best agent got 50% right. Myers et al. (JAMIA 2026) found
small-budget RAG matched 120k-token long context on timeline tasks. Suggested wording: *"is poorly served by chunk-based
RAG, which loses temporal and reference structure, and is costly and error-prone with full-record long-context prompting."*

**"PrimeKG … the strongest published domain-wide medical KG" (§2.1).** This is your opinion, not the PrimeKG paper's.
What the paper supports: *disease coverage one to two orders of magnitude larger than earlier KGs*.

## Problems in the design (fixed in the build, worth fixing in the paper)

1. **Node typing.** "Nodes are typed by UMLS CUI category (Disease, …, Encounter, Patient, Note, Provider)":
   Encounter, Patient, Note and Provider are not UMLS concepts. The build separates **event nodes** (one per FHIR
   resource or note mention) from **concept nodes** (one per code, shared across patients).
2. **Edge list.** `follows` is just `precedes` reversed, so it is redundant. The schema has no edge from a patient to
   their encounters. Figure 1 says `suggests` while §3.2 says `causes`. The build uses `PRECEDES` only, adds structural
   edges, and reserves the name `SUGGESTS` for a soft causal edge, always marked as inferred with provenance. That edge is deferred and not built yet.
3. **Ontology binding measured as "UMLS-CUI exact match".** UMLS and the MedCAT model packs need a personal NLM
   licence, so an open repo can't ship them and CI can't use them. The build binds to the source codes
   (SNOMED CT / RxNorm / LOINC, which Synthea already emits). Mapping to UMLS CUIs is an optional step for users
   with their own licence.
4. **Notes add little on Synthea.** Synthea fills its notes from templates using the same structured data
   ([FhirR4.java](https://github.com/synthetichealth/synthea/blob/master/src/main/java/org/mitre/synthea/export/FhirR4.java)),
   so note extraction would only rediscover what is already there. The build adds clearly labelled synthetic facts
   that appear only in notes (with their gold answers), so the note step is actually tested.
5. **"100-question" (Table 1) vs "100-task" (§5)**. Pick one term. **Completeness ≥ 0.95** is easy for structured
   Synthea data, so the build reports it separately for structured facts and for note-only facts.

## Verified as correct

PrimeKG (20 resources, 17,080 diseases, 4,050,249 relationships, ten scales, Sci Data 10:67) · Hetionet v1.0
(47,031 / 11 types, 2,250,197 / 24 types, eLife 6:e26726) · UMLS (>2M names, ~900k concepts, >60 vocabulary families,
12M relations; "families" is the paper's exact word) · LOINC (Clin Chem 49(4):624–633) · RxNorm (JAMIA 18(4):441–448) ·
cTAKES (F 0.715 exact / 0.824 overlapping, JAMIA 17(5):507–513) · GraphSAGE (NeurIPS 2017) · GAT (ICLR 2018) ·
GraphCare (ICLR 2024; LLM and/or UMLS-KG concept KGs; the exact model name is "Bi-attention AugmenTed (BAT)" GNN) ·
Murali et al. (JBI 143:104403) · TRANS 65.68% precision@10.
