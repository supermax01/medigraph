# PrimeKG link (M8)

`medigraph link primekg` links a copy of a medigraph graph to the drugs, diseases and contraindications
of PrimeKG, the Precision Medicine Knowledge Graph. It is optional, it writes a **separate** output file,
and it never changes the input graph: it refuses to run when any two of GRAPH, `--kg`, `-o` and
`--links-out` are the same file, and it refuses a graph that is already linked (one with `PrimeKG` nodes
or `meta.primekg`). The graph the question suite is run on (`medigraph build data/cohort`) is not
touched by it.

All patient data here is synthetic (Synthea). The links have not been reviewed, their precision has not
been measured, and nothing in this document or in the linked graph is clinical advice.

## Source and attribution

PrimeKG: Payal Chandak, Kexin Huang and Marinka Zitnik, "Building a knowledge graph to enable precision
medicine", *Scientific Data* 10, 67 (2023). Data: Harvard Dataverse, doi:10.7910/DVN/IXA7BM.

medigraph reads one file of that dataset, `kg.csv` (Dataverse file 6180620, 981,751,236 bytes, md5
`aac8191d4fbc5bf09cdf8c3c78b4e75f`). `scripts/fetch_primekg.py` downloads it into the repo's gitignored
`.cache/primekg/` only when it is missing, and checks its size and md5 either way.

## Licence note (D27)

On 2026-12-11 the Dataverse API record of doi:10.7910/DVN/IXA7BM (dataset version 2.1, released
2022-05-02) gave the licence as **CC0 1.0** (SPDX `CC0-1.0`), with no separate terms of use or terms of
access, and listed `kg.csv` with the size and md5 above. That matches what the plan recorded before the
download (CC0 1.0, not CC BY 4.0).

D27 still holds: **no PrimeKG row is committed** to this repo. PrimeKG is built from 20 other resources,
and those keep their own terms; in `kg.csv` itself, the drug nodes are DrugBank entries and the disease
nodes come from MONDO. Tests use `tests/fixtures/primekg_mini.csv`, 40 hand-written synthetic rows in
PrimeKG's column layout with invented names ([its README](../tests/fixtures/primekg_mini.md)), and a test
checks that no other tracked `.csv`, `.tsv`, `.txt` or `.gz` file (a `.gz` file is read decompressed)
has PrimeKG's header.

## What the link does

Reading `kg.csv` (streamed with Python's `csv` module): keep the `drug` and `disease` nodes of every row,
and the `contraindication` rows. PrimeKG stores every edge in both directions, so each (disease, drug)
row is collapsed into the (drug, disease) pair it repeats.

Matching, rule `exact-name-v1` (exact, ignoring case only; no fuzzy matching, no salt or synonym handling):

- **Drugs.** For each RxNorm Concept, the ingredients are read from its display: a trailing `[Brand]` is
  dropped, the display is split into components on `" / "` (a combination product names each ingredient
  with its own strength), quantity, release and pack prefixes such as `0.4 ML`, `24 HR`, `120 ACTUAT` and
  `{21 (` are stripped, and the ingredient is the text before the first strength token (`325 MG`,
  `100 UNT/ML`). Each ingredient is matched to a PrimeKG drug name. Splitting combination products into
  components goes one step beyond the plan's wording ("the text before the first strength token"),
  which would have kept only the first ingredient of a combination. A Concept counts as **linked** when
  at least one of its ingredients matched, and as **fully linked** when every ingredient parsed from its
  display matched. A partly linked combination gets no `CROSS_REF` and no `CONTRAINDICATES` edge for
  its unmatched ingredients.
- **Diseases.** For each SNOMED CT Concept that codes at least one Condition, the display minus its
  semantic tag (`Essential hypertension (disorder)` gives `Essential hypertension`) is matched to a PrimeKG
  disease name. Only a known SNOMED CT tag is removed.

What it adds, all with `Kind.KNOWLEDGE`, provenance source `PrimeKG kg.csv` and rule `exact-name-v1`:

- `PrimeKG` nodes (`PrimeKG/<source>:<id>`, for example `PrimeKG/DrugBank:DB00316`) for the matched
  PrimeKG drugs and diseases only;
- `CROSS_REF` edges from a Concept to the PrimeKG node it matched, with the matched text;
- `CONTRAINDICATES` edges from an RxNorm Concept to a SNOMED CT Concept when PrimeKG has a
  contraindication row for the drug and disease they matched. The direction follows PrimeKG's
  (drug, disease) rows: the drug is listed as contraindicated for the disease. Each edge lists the
  PrimeKG pair(s) behind it in `via`.

The demo query `medigraph query GRAPH contraindicated` lists prescriptions (a patient's `PRESCRIBED`
MedicationRequests) whose drug has a `CONTRAINDICATES` edge to the code of one of that patient's
Conditions that had started, and not ended, when the prescription started (`--any-time` drops the time
condition). It gives one row per (prescription, condition) match, so a prescription that matches two
of the patient's Conditions gives two rows; the summary counts prescriptions, prescription-condition
pairs and patients separately.

**Labels.** The summary, the `--links-out` file and every demo-query row carry a `data_label`: the
input graph's own `meta.data_label` if it has one, otherwise `synthetic`, with `data_label_basis`
saying that this is an assumption (graphs written by `medigraph build` carry no label, and this project
builds them from synthetic Synthea cohorts only). The note says "not clinical advice", and adds
"synthetic data" only when the label is `synthetic`.

## The local run

Run on 2026-12-11 against the real `kg.csv` and the default cohort graph:

```bash
uv run medigraph build data/cohort -o out/cohort.json      # graph_sha256 728dc7dc3133…
uv run python scripts/fetch_primekg.py                     # present; size and md5 match
uv run medigraph link primekg out/cohort.json --kg .cache/primekg/kg.csv -o out/cohort-kg.json \
  --links-out out/cohort-kg-links.json
uv run medigraph query out/cohort-kg.json contraindicated
```

The link took 9.4 s (9.2 s on a second run, which wrote a byte-identical file; output graph_sha256
`e53a549c20aa…`). `out/cohort.json` was byte-identical before and after.

**kg.csv as read:** 8,100,498 rows; 7,957 drug nodes and 17,080 disease nodes; 61,350 contraindication
rows, 30,675 (drug, disease) and 30,675 (disease, drug), which collapse to 30,675 pairs, every one stored
exactly once in each direction.

**Link coverage, as measured:**

| | linked | of | share |
|---|---|---|---|
| RxNorm Concepts (every drug code in the graph), at least one ingredient linked | 54 | 94 | 0.574 |
| … every ingredient linked (fully linked) | 47 | 94 | 0.500 |
| … some but not all ingredients linked (partly linked) | 7 | 94 | 0.074 |
| distinct ingredient names parsed from them | 41 | 80 | 0.513 |
| SNOMED CT Concepts that code a Condition | 16 | 138 | 0.116 |
| … of them tagged `(disorder)` | 12 | 72 | 0.167 |
| … with no semantic tag in the display | 4 | 17 | 0.235 |
| … tagged `(finding)`, `(situation)` or `(morphologic abnormality)` | 0 | 49 | 0 |

The misses are what exact names predict. Of the 39 ingredient names that did not match, 28 keep a salt
or form word (`metoprolol succinate`, `losartan potassium`, `Metformin hydrochloride`) where PrimeKG's
DrugBank name has none (`Metoprolol`, `Losartan`, `Metformin`); the other 11 are named differently
(`aspirin` vs `Acetylsalicylic acid`, `albuterol` vs `Salbutamol`, `ethinyl estradiol` vs
`Ethinylestradiol`, `Vitamin B12` vs `Cyanocobalamin`), or are not a drug name at all (`inert
ingredients` in a contraceptive pack). Seven combination products are only partly linked, so their
unmatched ingredients get no `CROSS_REF` or `CONTRAINDICATES` edge: three acetaminophen combinations
with oxycodone or hydrocodone (only acetaminophen matched), the acetaminophen / dextromethorphan /
doxylamine solution (only acetaminophen), amoxicillin / clavulanate (only amoxicillin), and the Levora
and Trinessa packs (only levonorgestrel, and only norgestimate). On the disease side, most of the
cohort's condition codes are social or history findings with no disease counterpart (`Full-time
employment (finding)`, `History of appendectomy (situation)`), and word order differs for others
(`Diabetes mellitus type 2` vs PrimeKG's `type 2 diabetes mellitus`, `Alzheimer's disease` vs
`Alzheimer disease`). No disease name matched more than one PrimeKG disease. Ingredient parsing gave at
least one name for all 94 RxNorm displays.

**What was added:** 57 `PrimeKG` nodes, 71 `CROSS_REF` edges (55 to drugs, 16 to diseases) and **41
`CONTRAINDICATES` edges**, from 21 RxNorm Concepts to 7 SNOMED CT Concepts (myocardial infarction 11,
hyperglycemia 8, gout 7, osteoporosis 6, hyperlipidemia 5, aortic valve stenosis 3, metabolic syndrome
X 1).

**Demo query:** 71 prescriptions for 7 of the 25 synthetic patients had a linked contraindicated
condition active when they were written, each with one such condition (71 prescription-condition
pairs). Fluticasone with hyperglycemia (34) and simvastatin with hyperglycemia (26) or gout (9) make up
most of them. Counting conditions at any time: 74 prescriptions for 8 patients, making 86
prescription-condition pairs, because 12 simvastatin prescriptions match both hyperglycemia and
myocardial infarction.

**Precision: not measured.** No link and no contraindication pair was checked by a person, against
PrimeKG's upstream sources or against a drug reference. Whether each exact-name match picked the
intended concept, and whether each PrimeKG pair applies to the synthetic patient's situation, is not
known.

## A sample of 30 links: UNREVIEWED

Drawn with `random.Random(1604).sample` from the 71 `CROSS_REF` links (sorted by concept and PrimeKG
id), then sorted for reading. **UNREVIEWED**: nobody has checked these; they are listed so that someone
can.

| Concept | display | matched text | PrimeKG node | PrimeKG name |
|---|---|---|---|---|
| `Concept/SNOMED\|60573004` | Aortic valve stenosis (disorder) | Aortic valve stenosis | `PrimeKG/MONDO:42981` | aortic valve stenosis |
| `Concept/SNOMED\|80394007` | Hyperglycemia (disorder) | Hyperglycemia | `PrimeKG/MONDO:2909` | hyperglycemia |
| `Concept/SNOMED\|55822004` | Hyperlipidemia (disorder) | Hyperlipidemia | `PrimeKG/MONDO_grouped:21187_11237_11470` | hyperlipidemia |
| `Concept/SNOMED\|237602007` | Metabolic syndrome X (disorder) | Metabolic syndrome X | `PrimeKG/MONDO:11565` | metabolic syndrome X |
| `Concept/SNOMED\|78275009` | Obstructive sleep apnea syndrome (disorder) | Obstructive sleep apnea syndrome | `PrimeKG/MONDO:7147` | obstructive sleep apnea syndrome |
| `Concept/SNOMED\|2556008` | Periodontal disease | Periodontal disease | `PrimeKG/MONDO:2635` | periodontal disease |
| `Concept/SNOMED\|233604007` | Pneumonia (disorder) | Pneumonia | `PrimeKG/MONDO:5249` | pneumonia |
| `Concept/SNOMED\|68496003` | Polyp of colon (disorder) | Polyp of colon | `PrimeKG/MONDO:21400` | polyp of colon |
| `Concept/SNOMED\|36971009` | Sinusitis (disorder) | Sinusitis | `PrimeKG/MONDO:5961` | sinusitis |
| `Concept/SNOMED\|43878008` | Streptococcal sore throat (disorder) | Streptococcal sore throat | `PrimeKG/MONDO:21783` | streptococcal sore throat |
| `Concept/RXNORM\|1808217` | 100 ML Propofol 10 MG/ML Injection | Propofol | `PrimeKG/DrugBank:DB00818` | Propofol |
| `Concept/RXNORM\|896001` | 120 ACTUAT fluticasone propionate 0.11 MG/ACTUAT Metered Dose Inhaler [Flovent] | fluticasone propionate | `PrimeKG/DrugBank:DB00588` | Fluticasone propionate |
| `Concept/RXNORM\|1049625` | Acetaminophen 325 MG / Oxycodone Hydrochloride 10 MG Oral Tablet [Percocet] | Acetaminophen | `PrimeKG/DrugBank:DB00316` | Acetaminophen |
| `Concept/RXNORM\|1049221` | Acetaminophen 325 MG / oxyCODONE Hydrochloride 5 MG Oral Tablet | Acetaminophen | `PrimeKG/DrugBank:DB00316` | Acetaminophen |
| `Concept/RXNORM\|197319` | Allopurinol 100 MG Oral Tablet | Allopurinol | `PrimeKG/DrugBank:DB00437` | Allopurinol |
| `Concept/RXNORM\|308182` | Amoxicillin 250 MG Oral Capsule | Amoxicillin | `PrimeKG/DrugBank:DB01060` | Amoxicillin |
| `Concept/RXNORM\|389221` | Etonogestrel 68 MG Drug Implant | Etonogestrel | `PrimeKG/DrugBank:DB00294` | Etonogestrel |
| `Concept/RXNORM\|311700` | Midazolam 1 MG/ML Injectable Solution | Midazolam | `PrimeKG/DrugBank:DB00683` | Midazolam |
| `Concept/RXNORM\|198014` | Naproxen 500 MG Oral Tablet | Naproxen | `PrimeKG/DrugBank:DB00788` | Naproxen |
| `Concept/RXNORM\|583214` | Paclitaxel 100 MG Injection | Paclitaxel | `PrimeKG/DrugBank:DB01229` | Paclitaxel |
| `Concept/RXNORM\|314231` | Simvastatin 10 MG Oral Tablet | Simvastatin | `PrimeKG/DrugBank:DB00641` | Simvastatin |
| `Concept/RXNORM\|308136` | amLODIPine 2.5 MG Oral Tablet | amLODIPine | `PrimeKG/DrugBank:DB00381` | Amlodipine |
| `Concept/RXNORM\|199224` | anastrozole 1 MG Oral Tablet | anastrozole | `PrimeKG/DrugBank:DB01217` | Anastrozole |
| `Concept/RXNORM\|197380` | atenolol 25 MG Oral Tablet | atenolol | `PrimeKG/DrugBank:DB00335` | Atenolol |
| `Concept/RXNORM\|596926` | duloxetine 20 MG Delayed Release Oral Capsule | duloxetine | `PrimeKG/DrugBank:DB00476` | Duloxetine |
| `Concept/RXNORM\|636045` | hydrochlorothiazide 25 MG / valsartan 320 MG Oral Tablet | hydrochlorothiazide | `PrimeKG/DrugBank:DB00999` | Hydrochlorothiazide |
| `Concept/RXNORM\|1605257` | levonorgestrel 0.000813 MG/HR Intrauterine System [Liletta] | levonorgestrel | `PrimeKG/DrugBank:DB00367` | Levonorgestrel |
| `Concept/RXNORM\|198039` | nitroglycerin 0.4 MG Sublingual Tablet | nitroglycerin | `PrimeKG/DrugBank:DB00727` | Nitroglycerin |
| `Concept/RXNORM\|483438` | pregabalin 100 MG Oral Capsule | pregabalin | `PrimeKG/DrugBank:DB00230` | Pregabalin |
| `Concept/RXNORM\|313521` | tropicamide 5 MG/ML Ophthalmic Solution | tropicamide | `PrimeKG/DrugBank:DB00809` | Tropicamide |

The full list of links and contraindication edges is what `--links-out` writes; it stays local, like
the linked graph. The rule for what is committed: no `kg.csv` row and no bulk extract of PrimeKG goes
into the repo. This sample of 30 links, with their PrimeKG names and ids, and the few example names
above are committed so that someone can review them.

## Tests

`tests/test_primekg.py`, on the synthetic fixture: the ingredient parser on real RxNorm display shapes;
semantic-tag removal; contraindications only where a contraindication row exists (an indication-only
pair gets none); reverse-direction copies and a repeated row collapsed to one pair; every new edge
`KNOWLEDGE` with source, path and rule; every input node and edge kept unchanged; the input graph object
and the input file unchanged, and any two of GRAPH, `--kg`, `-o` and `--links-out` naming the same
file refused; an already-linked graph refused; fully and partly linked drug counts; the `data_label` on
the summary, the links file and the demo-query rows; the demo query with and without the time
condition, counted as prescriptions, pairs and patients; the fetch script downloading only when the
file is missing and never keeping a file whose md5 is wrong; and the guard that no tracked file, plain
or gzipped, has PrimeKG's header.
