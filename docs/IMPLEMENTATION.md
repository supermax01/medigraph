# Medigraph M3–M8: overnight plan (revised after critique)

Repo: `supermax01/medigraph` (public, Python 3.12, uv, no runtime dependencies). The plan builds on what exists and keeps it: `Graph`, `Provenance`, `Kind`, `fhir.build_graph`, `temporal.add_time_edges`, `query.py`, the CLI and the 57 tests.

## 0. Environment: everything stays inside the repo

This section overrides anything below that says otherwise.

- **Toolchain:** `mise.toml` at the repo root pins Java `temurin-21` and Python 3.12, both already installed by mise. Run commands as `mise exec -- …` from the repo root.
- **Python:** uv's `.venv`, with `UV_CACHE_DIR=.cache/uv`.
- **Synthea:** `tools/synthea/synthea-with-dependencies.jar` (v4.0.0, sha256 checked by `scripts/fetch_tools.sh`). Its output goes to `output/` in the repo.
- **Neo4j (local):** the Community 5.26.35 tarball (sha256 checked), unpacked in `tools/neo4j/current` and run with mise's Java. Data and logs stay in that folder. No Docker image locally. CI uses the matching `neo4j:5.26.35-community` service container. `docker-compose.yml` is still offered for other users.
- **Ollama:** a second `ollama serve` (Homebrew binary) on `127.0.0.1:11435`, with `OLLAMA_MODELS=.cache/ollama/models`. The user's own Ollama on :11434 is not touched.
- **PrimeKG:** `.cache/primekg/`.
- `.cache/`, `tools/` and `output/` are gitignored. Nothing is installed globally, and nothing is written to `~/.cache`, `~/.ollama` or the colima VM.

---

## 1. Summary

The night has one goal: turn Medigraph from a one-patient demo into a measured system on a synthetic cohort, without overstating anything. The steps:

- a committed 25-patient Synthea cohort (M3);
- independent gold facts and structural scores (M3e);
- a Neo4j loader with a CI job (M4);
- a frozen question suite and `medigraph eval` (M6);
- local-LLM NL→Cypher and two baselines (M7);
- injected synthetic notes with an open extractor (M5);
- RDF, PyG and PrimeKG extras if time allows (M8).

**Order change.** M5 (notes) now runs after the structured suite is frozen and the NL→Cypher code is done. This lets the LLM runs start without waiting for notes. The suite is split in two: suite v1 has 80 structured questions; suite v2 adds 20 note questions with its own lock.

**Minimum morning deliverable:** M3, M3e and M4 green, plus a frozen structured suite v1. Everything else is a bonus. Work continues after the user wakes up, until it is done or a stop rule fires.

**Facts I checked on 2026-12-10 (repo and external):**

- Synthea `v4.0.0` is a fixed release: jar of 201,164,144 bytes, published 2026-03-05, GitHub asset sha256 `ed43c20ad40ba5c3bc724503a5af032715fe3c491620b766148e7c2361e6ecc1`. `master-branch-latest` keeps changing (last rebuilt 2026-11-25).
- Synthea v4.0.0 has `-r` (reference date) and `-e` (end date). Without `-e` the simulation runs to "now". With no base directory set, output goes to `./output/`.
- Synthea v4.0.0 FHIR shapes that matter:
  - every encounter gets a note twice: a DiagnosticReport `presentedForm` and a DocumentReference;
  - `Condition.code` and `Encounter.reasonCode` carry SNOMED plus an ICD10-CM translation;
  - CarePlan has a us-core `assess-plan` category coding;
  - there is no `Observation.hasMember`, and `Encounter.diagnosis` is only filled on Claim;
  - MedicationRequest `reasonReference` points to the first Condition in the bundle with that code;
  - Patient has synthetic SSN, driver's licence and passport identifiers.
- PrimeKG `kg.csv` is Dataverse file 6180620: 981,751,236 bytes, md5 `aac8191d4fbc5bf09cdf8c3c78b4e75f`. The Dataverse licence is **CC0 1.0**, not CC BY 4.0. Upstream sources have their own terms. Edges are stored in both directions.
- The `neo4j:5.26-community` tag exists. `uv.lock` already pins driver `neo4j 6.4.1` under the `neo4j` extra.
- Ollama 0.40.17 is already running from Homebrew on :11434. No models are pulled. Tags `qwen3:30b-a3b-instruct-2507-q4_K_M`, `qwen3:30b-a3b`, `qwen3:14b` and `qwen3:8b` exist.
- Repo facts, checked in code:
  - `cli.py` globs only `*.json`, non-recursively, so a `MANIFEST.json` in the cohort folder would crash `build`, because `load_bundles` raises on non-Bundles;
  - `_core_props` keeps neither `meta.tag` nor `description`;
  - `effective_start` keeps the FHIR offset string, so string order is not time order;
  - Observation has no `category` prop, and providers have no name;
  - `write_json` uses `indent=1`, and `remove_edge` uses `list.remove`, which is O(n);
  - `.gitignore` covers only `tools/synthea/*.jar`, not `tools/` or `output/`;
  - CI runs on `push` to `main` and on every `pull_request`, and has no `concurrency` group;
  - `PRECEDES` ties link every node at time tᵢ to every node at tᵢ₊₁.

**What you will see in the morning:**

- a draft PR on branch `night/m3-m8`, with green commits per milestone and a status block in the PR description;
- the committed cohort and stats;
- the frozen suite or suites;
- `medigraph eval` and a Table 1 with clustered confidence intervals and met / not met;
- the final report (section 7).

---

## 2. Decisions

| # | Topic | Choice | Why |
|---|---|---|---|
| D1 | Synthea version | Tagged **v4.0.0**, sha256 from GitHub written into `cohort.toml` before the download | Fixed artefact, checked against a known hash |
| D2 | Seeds and dates | Synthea `-s 16 -cs 16 -r 20260101 -e 20260101`. Notes 1601, questions 1602, bootstrap 1603, LLM 16. All recorded in `data/MANIFEST.cohort.json` | No "now" anywhere; reruns give the same window |
| D3 | Cohort selection | Generate `-p 40`, ages 45–85, Massachusetts. Keep the first 25 **alive** patients by `Patient.id` with ≥ 5 encounters, ≥ 1 Condition, ≥ 1 MedicationRequest, and ≤ 4,000 resources after slimming. The cap is set after measuring and recorded | Multi-hop material, and a bounded size for repo and CI. The cap is a stated selection rule |
| D4 | Cohort storage | One gzip per patient, `<Patient.id>.json.gz` (`mtime=0`, compact JSON). Stripped: Claim, ExplanationOfBenefit, Provenance, `presentedForm` on note DiagnosticReports, and Patient identifiers of type SS, DL and PPN. Provider bundles pruned to referenced entries. Manifest lives **outside** the bundle folder, at `data/MANIFEST.cohort.json` | Small checkout. Nothing in the folder that `build` can't parse. No PII-looking fields |
| D5 | When the cohort is committed | Generate, slim, build, measure feasibility and size **locally**. Commit only when every M3 decision is final | Each regeneration would stay in git history forever |
| D6 | Size budget | `data/cohort` ≤ 12 MB, no file > 4 MB, all of `data/` ≤ 20 MB. A test enforces it | Room for notes and the suite |
| D7 | History length | `years_of_history=10`. Drop to 5 only if the size budget fails. **Not** chosen to suit the long-context baseline; truncation is reported instead | Picking data for one baseline's convenience is a bias |
| D8 | Hashes | MANIFEST stores the sha256 of the **decompressed canonical JSON**. Tests never compare gz bytes | gzip output can differ between zlib builds (macOS vs CI) |
| D9 | Answer format | A set of concepts, written `system_uri\|code`, using the **primary coding only** (the first coding, so SNOMED for conditions). Code-binding still compares the full coding set | ICD10 translations would otherwise double answer items |
| D10 | Question wording | Quotes the exact display (for example "Essential hypertension (disorder)"). No codes, no answers. Ambiguous displays are skipped | Exact match is possible without giving away codes |
| D11 | Gold timing | Structured gold facts and the structural metrics come in M3 (M3e). Template feasibility counts are also computed in `medigraph.gold` from raw FHIR, not from the graph | Real-data bugs show up early. Template choice never depends on the converter |
| D12 | Gold independence | `src/medigraph/gold/` imports only stdlib and `medigraph.gold.*`. Checked by an AST scan plus a subprocess `sys.modules` check. It has its own date parser and reference resolver. It raises on an unexpected shape **inside an in-scope element**. Out-of-scope types and elements (CareTeam, Goal, ImagingStudy, Device, SupplyDelivery, Location, custodian, careTeam) are counted in an allow-list in `docs/eval-spec.md` | Mechanical guarantee without stopping on harmless resources |
| D13 | Oracles | A Python oracle over `Graph` (default CI job) and canonical Cypher per template (Neo4j job). They must agree per question. Described as a consistency check between two implementations by one author, not validation | Cheap end-to-end check, honestly labelled |
| D14 | Neo4j times | The loader adds `start_ms` / `end_ms` (UTC epoch ms) | String comparison across offsets is wrong |
| D15 | Neo4j CI job | Separate `neo4j` job with a service container. `MEDIGRAPH_REQUIRE_NEO4J=1` makes any skip fail, through a conftest hook | The job can't pass by skipping |
| D16 | Note facts | Assertion is `present` or `negated` only. Family history is its own SNOMED concept. No hypotheticals | Covers negation, which PLAN.md requires, without gold-plating |
| D17 | Held-out forms | About 30% of surface forms are held out of the lexicon. Recall is reported by bucket. Held-out recall near 0 is expected by design and is called a design check | Shows the dictionary's limit honestly |
| D18 | Note vocabulary codes | Only codes and displays already in the cohort FHIR or in Synthea's module JSON. **No code typed from memory.** Group sizes float, with a minimum of 20 concepts in total. Counts are recorded. Each fact goes only to a patient whose structured record lacks that code | Real codes, truly note-only |
| D19 | MedCAT | Duck-typed adapter, imported lazily, tested with a fake CAT object. Not declared as an extra | Keeps `uv sync --locked` safe |
| D20 | Few-shot examples | 4 hand-written examples, from 3 dev templates only. Dev templates must not share a relationship path with any test template (checked by a test). **The same 4 dev questions and answers go to all three systems** (NL→Cypher as Cypher, the baselines as answer lists) | No leakage, and fair across systems |
| D21 | Locks | `data/eval/SUITE_v1.lock` (80 structured questions and gold), `SUITE_v2.lock` (20 note questions and gold), `PROMPTS.lock` (prompt files, frozen before the first test-split LLM call). Smoke runs use dev questions only | Prompts are written after the suite. Each freeze has its own commit SHA |
| D22 | LLM context | One `num_ctx` = 16384 for NL→Cypher and RAG, so the model is not reloaded between them. 65536 for long context, run as its own phase. Prompts are budgeted by characters, with a ratio calibrated on a cold call and 10% headroom. The truncation flag comes from our own budget | Ollama truncates silently, and a changed `num_ctx` reloads the model |
| D23 | LLM time budget | Smoke runs, then background runs with a hard **4 h** total cap (long context ≤ 2.5 h). Resumable cache. Unanswered questions score 0 and are counted | Bounded |
| D24 | Bootstrap | **Cluster bootstrap by patient**, 10,000 resamples, seed 1603. The iid CI is shown next to it. Per-template F1 (n = 10) is marked indicative | Questions are clustered by patient |
| D25 | Hop definition | A step is a traversal between event nodes, or from an event to a concept, **excluding** the Patient scoping edge and the final answer projection. Temporal joins are counted separately. A template needs ≥ 3 steps, at least 2 of them traversals. A per-template table is published | The old count was easy to game |
| D26 | Multi-hop headline | Each template declares 2–3 shortcuts: drop the time filter; use the event's own time instead of the encounter time; and one template-specific one. A question is "discriminative" only if gold differs from **every** shortcut. Headline multi-hop F1 is on that subset; overall F1 is shown too | Questions a shortcut can answer don't measure multi-hop |
| D27 | PrimeKG data | No PrimeKG rows committed. CI uses a hand-made 40-row fixture in PrimeKG's format | Upstream terms are mixed |
| D28 | Module layout | Flat modules (`neo4j_io.py`, `nl2cypher.py`, `llm.py`, `cypher_check.py`) plus **four** packages: `gold/`, `eval/`, `notes/`, `synth/` | Packages only where an import-boundary test needs them |
| D29 | README numbers | Generated between `<!-- results:start -->` and `<!-- results:end -->` by `medigraph eval report --readme`. A test checks that they match | Numbers can't drift |
| D30 | Graph JSON | `write_json` writes compact JSON. Tests never write graph JSON | Hundreds of MB otherwise |

**Dropped as gold-plating:** the `SUGGESTS` edge (deferred, noted in PLAN.md); provider name props; hypothetical and experiencer NegEx; MONDO mapping; a committed PrimeKG subset; a SPARQL timeline test; a separate abstention set; stopping Neo4j during long context.

---

## 3. Downloads and costs

**Money: $0.** No API key exists, so every LLM call goes to local Ollama. The Anthropic backend is built and tested against a fake server only.

| Download | Source | Size | Licence | Stored at (never committed) | Used in |
|---|---|---|---|---|---|
| `synthea-with-dependencies.jar` v4.0.0 | github.com/synthetichealth/synthea/releases/tag/v4.0.0 | 201 MB | Apache-2.0 | `tools/synthea/` | M3 |
| Neo4j Community 5.26.35 tarball (sha256 `974b2233…822b`) | dist.neo4j.org | 140 MB | GPLv3 | `tools/neo4j/` | M4 |
| `qwen3:30b-a3b-instruct-2507-q4_K_M` | Ollama registry | ~19 GB | Apache-2.0 | `.cache/ollama/models` | M7 |
| PrimeKG `kg.csv` | Harvard Dataverse doi:10.7910/DVN/IXA7BM, file 6180620 | 982 MB | CC0 1.0 on Dataverse; upstream terms vary | `.cache/primekg/` | M8 (optional) |
| `rdflib` (dev group only) | PyPI | small | BSD-3 | uv cache | M8 tests |

Total disk: about 21 GB. Free now: 364 GB.

**Fallbacks, used only if a download fails:**

- Synthea: `master-branch-latest`, then `v3.4.0`. The reason is recorded.
- Model: `qwen3:30b-a3b`, then `qwen3:14b`, then `qwen3:8b`.
- Neo4j image: `neo4j:5-community`, also pinned by index digest.

**Not downloaded:** UMLS, MedCAT model packs, torch, torch_geometric, any embedding model.

**Before you sleep (needs you, about 10 minutes):**

1. Say yes to the downloads above, the branch, and the draft PR.
2. **Permissions.** With no allowlist set, the first permission prompt would stall the night. While you are awake, the agent dry-runs one command from each class: `curl -I` on the jar URL, `docker info`, `docker compose version`, `ollama list`, `mise exec java@temurin-21 -- java -version`, `uv sync`, `git push --dry-run`, `gh pr list`. You choose the permission mode or allow rules yourself. The agent never changes them.
3. Keep the Mac on AC power with the lid open. The agent calls `request_keep_awake` and wraps long jobs in `caffeinate -dimsu`.

**Where work lands:** branch `night/m3-m8`. After the first push, the agent opens a **draft PR** right away. CI runs on PR creation and on every later push. The agent never merges. Earlier commits went straight to `main`; switching back is a one-line change if you prefer it.

---

## 4. Milestones

### 4.0 Rules for every milestone

**Done means:**

1. `uv run ruff check . && uv run ruff format --check . && uv run pytest -m "not neo4j"` passes locally. Where relevant, `-m neo4j` passes too.
2. An **Opus 5.5 reviewer subagent** reviews the work, time-boxed to 20 min. It checks correctness, honesty of claims, determinism and repo size. Each confirmed finding gets a regression test. No Fable for Medigraph. One coding subagent at a time, Opus 5.5 at xhigh.
3. The README Status table and the PLAN.md milestone line are updated in plain words ("works on a 25-patient synthetic Synthea cohort", never "validated").
4. A Conventional Commit ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`, then a push.
5. CI is green. The agent polls `gh run list --branch night/m3-m8 --commit $(git rev-parse HEAD) --json databaseId,status` until a run shows up. Then it runs `gh run watch <id> --exit-status` in the background.
6. The PR description's status block is updated.

**Long jobs** (Synthea, pulls, downloads, CI watches, LLM runs) run with `run_in_background`. Each writes its log and exit code to a file and is waited on with Monitor until-loops. The Bash foreground limit is 10 minutes.

**Progress file:** untracked `tools/NIGHT_STATE.md` holds the current milestone, the last green SHA, decisions taken (which rules fired, model fallback) and the next step. It is re-read after every context compaction.

**Labels:** every data folder has a README saying "synthetic, generated by Synthea; not real people". Injected notes carry a `meta.tag`. Every results file carries `data_label: "synthetic"`.

**Determinism:**

| Thing | How it is pinned |
|---|---|
| Synthea | Jar sha256 checked before every run. Flags, `java -version` and config keys are recorded in MANIFEST. Java runs from an empty temp directory with `--exporter.baseDirectory=<tmp>/` |
| Regeneration | `make_cohort.py --check` runs Synthea twice and compares the decompressed canonical JSON after slimming, between the runs and with the committed files; any difference makes it exit 1. If it still differs, the report says so, and **the committed cohort is the artefact of record** |
| Python randomness | Only `random.Random(seed)`. Sorted iteration. `sort_keys=True`. Injected ids are `uuid5(NAMESPACE, seed_id)` |
| Generated artefacts | Freshness tests regenerate and compare content: stats, notes, seeds, questions, gold, metrics |
| Graph build | Sorted bundle order. A build-twice equality test. `graph_sha256` in every results file |
| LLM | Temperature 0, seed 16, explicit `num_ctx` and `num_predict`. Model digest from `/api/tags` and the Ollama version are recorded. Completions are cached under `sha256(backend, model, digest, params, prompt)`. **CI replays the cache.** Bitwise repeatability across Ollama versions is not claimed |
| Suite and prompts | `SUITE_v1.lock`, `SUITE_v2.lock`, `PROMPTS.lock`. `medigraph eval` refuses to score if a hash differs |
| Docker | Neo4j pinned by multi-arch index digest (`docker buildx imagetools inspect`), in compose and in CI |
| Python | `uv.lock` and `uv sync --locked` |

---

### 4.1 M3: Synthea cohort, with M3e structural gold

**Goal:** a committed, seeded, labelled-synthetic 25-patient cohort. It builds with zero unexplained losses, has a stats report, and has independently computed structured completeness and code binding.

**Tasks and files**

- **First commit:** add `tools/`, `output/`, `results/**/raw/` and `*.gguf` to `.gitignore`.
- **`scripts/cohort/cohort.toml`:** seeds, reference and end date, population, ages, state, `years_of_history`, the resource cap, jar URL and sha256.
- **`scripts/cohort/make_cohort.py`** (stdlib only). Subcommands:
  - `fetch`: download, check the sha256, stop on a mismatch.
  - `run`: `mise exec java@temurin-21 -- java -Xmx6g -jar … -s 16 -cs 16 -r 20260101 -e 20260101 -p 40 -a 45-85 --exporter.baseDirectory=<tmp>/ --exporter.fhir.export=true --exporter.practitioner.fhir.export=true --exporter.hospital.fhir.export=true --exporter.years_of_history=N Massachusetts`. Before that, do a `-p 1` smoke run. Check CLI switches against `-h`, and `--exporter.*` keys against `unzip -p … synthea.properties`.
  - `slim`: apply D3 and D4, then write the gz files and `data/MANIFEST.cohort.json`. The manifest holds `synthetic: true`, the version, jar sha256, the full command, every seed, the selection rule and cap, what was stripped, and per file the canonical sha256, bytes and resource counts.
  - `--check`: the determinism rerun.
- **`data/cohort/README.md`:** synthetic notice, Synthea attribution (Apache-2.0), regeneration steps.
- **`src/medigraph/fhir.py`:**
  - `load_bundles` reads `.json.gz`;
  - add an Observation and Condition `category` prop (first coding code);
  - add Note props `tags` (list of `system|code`) and `description`;
  - fix whatever real Synthea shapes break. Likely: conditional `Location?identifier=…` references, `contentType` with a charset, `Medication` via `medicationReference`, ImagingStudy, Device, SupplyDelivery;
  - each fix gets a minimal regression bundle in `tests/test_synthea_shapes.py`. No resource type is excluded silently.
- **`src/medigraph/graph.py`:** compact `write_json`. Index-based edge removal, after profiling, with no new dependencies.
- **`src/medigraph/cli.py`:** `build` accepts `*.json` and `*.json.gz`. A non-Bundle file in a directory is skipped with a counted warning. Note folders are passed explicitly (`build data/cohort data/cohort/notes`).
- **`src/medigraph/cohort_stats.py`** and `medigraph cohort-stats data/cohort -o docs/cohort-stats.md`. The report covers:
  - patients by age band and gender;
  - resources by type;
  - nodes and edges by label, type and kind;
  - events per patient;
  - top 15 conditions, drugs and labs;
  - unresolved references by shape;
  - duplicates, entered-in-error and negated records;
  - Synthea notes counted;
  - which reference fields Synthea fills;
  - record token estimates with the compact render;
  - candidate note-vocabulary codes available (for D18).
- **M3e, `src/medigraph/gold/`** (`raw.py`, `facts.py`, `feasibility.py`). It reads raw bundles only. It emits `EVENT`, `PATIENT_LINK` (with negated flag), `DURING`, `CODED_AS`, `REASON`, `RESULT_OF`, `MEMBER_OF`, `PERFORMED_BY`, `DIAGNOSIS` and `START_TIME`. It applies the spec's inclusion rules. `feasibility.py` gives candidate counts per template from raw FHIR.
- **`src/medigraph/eval/spec.py`:** a hand-copied fact-type-to-edge mapping from the PLAN.md schema table. It must not import `medigraph.fhir`.
- **`src/medigraph/eval/metrics.py`:**
  - **structured completeness** = matched gold facts / all gold facts, micro-averaged, also per fact type. `START_TIME` matches on equal UTC instants. Fact types with 0 gold facts (expected: `MEMBER_OF`, `DIAGNOSIS`) are reported as "0 in cohort", never as 1.0;
  - **code binding** = the share of event nodes whose `CODED_AS` set equals the gold set. The denominator is event nodes whose resource has a code element in gold, excluding Patient, Mention and stubs. A lenient variant (primary coding present) is also reported.
- **`docs/eval-spec.md`:** the rulebook both sides implement:
  - exclusions, negation, the out-of-scope allow-list;
  - times compared in UTC; partial dates take their earliest instant; "after" means strictly later;
  - "first diagnosis" is the earliest onset, falling back to `recordedDate`;
  - "next encounter" is every encounter at the next distinct start;
  - "prescribed for X" is matched at code level, because Synthea's `reasonReference` is code-based;
  - display ambiguity.
- **`docs/eval-disagreements.md`:** each gold-vs-graph disagreement is classed as a graph bug (fix the converter, add a test), a gold bug (fix gold, cite the spec line) or a spec ambiguity (its own commit with before/after counts). The **first-run values before any fix** are recorded here. Hand-editing gold to match the graph is forbidden.
- **CLI:** `medigraph eval structural --cohort data/cohort --graph out/cohort.json --notes data/cohort/notes --notes-graph out/cohort_notes.json -o results/structural/metrics.json` (committed). The `--notes` part (the note metrics, M5) came later; the full regeneration steps are in `results/structural/README.md`.

**Tests**

- `tests/test_cohort.py`, with one session-scoped build:
  - 25 resolved patients;
  - `entries_without_resource == 0`;
  - unresolved references = 0, or an allow-list with a reason for each entry;
  - every edge has provenance;
  - each patient has ≥ 1 `PRECEDES` and ≥ 1 `NEXT_IN_SERIES` edge;
  - a second build gives an equal `to_dict()`;
  - `start_ms`-ready times exist for every node with `effective_start`, partial dates included.
- `test_cli_build_dir`: a temp directory with a manifest, `.json.gz` files and a nested notes folder builds correctly.
- `test_manifest_hashes`: decompressed canonical sha256 matches.
- `test_cohort_stats_fresh`.
- `test_repo_hygiene.py`: the size budget; no `.jar`, `kg.csv`, `.gguf` or `.safetensors` tracked; data READMEs contain "synthetic"; no Patient identifier of type SS, DL or PPN.
- `slim` unit tests on a tiny fake Synthea output folder (no Java needed).
- `test_gold_independent`: AST scan, plus a subprocess `sys.modules` check.
- Gold facts on the existing fixture equal a hand-written list.
- `test_structural_fresh_and_floor`: metrics are fresh; completeness ≥ 0.95 and binding ≥ 0.90 as a **regression floor after fixes**. The pre-fix values stay in the report.
- `test_metric_sensitivity`: drop k of N `DURING` edges and completeness falls by exactly k/N; change one code and binding falls by 1/N.
- `test_note_tags_prop`: injected-note tags reach the Note node.

**Acceptance checks**

- `uv run medigraph build data/cohort -o out/cohort.json` exits 0. Its time is measured and recorded.
- The default CI job takes under 5 min. If not, lower the resource cap and record it.
- CI green on 3.12 and 3.13.

**Risks**

| Risk | Mitigation |
|---|---|
| Records too large | Resource cap, then `years_of_history=5`. Each step recorded |
| v4.0.0 shapes differ | Inspect one bundle first. Fall back to v3.4.0 and say why |
| Slow pure-Python build | Profile, then add indexes. No new dependencies |
| Near-1.0 scores mislead | The README says they mostly confirm the converter agrees with an independent reading of clean Synthea FHIR. Pre-fix values are shown |
| Synthea notes flood the graph | `presentedForm` stripped. Synthea DocumentReferences are kept but not extracted by default |

---

### 4.2 M4: Neo4j loader, docker-compose, CI job

**Goal:** load any medigraph graph into Neo4j CE 5.26 losslessly and idempotently. Prove in CI that Cypher gives the same answers as `query.py`.

**Tasks and files**

- **`src/medigraph/neo4j_io.py`** (driver imported lazily):
  - pure `node_batches(g)` / `edge_batches(g)` giving `(cypher, rows)`, 5,000 rows per batch;
  - labels are checked against `^[A-Z][A-Za-z]*$` and types against `^[A-Z][A-Z_]*$` before they go into query text (the only interpolation);
  - every node gets `:Entity`, with a uniqueness constraint on `id`;
  - nodes: `MERGE (n:Entity {id:r.id}) SET n:<Label>, n += r.props`. Edges: `MATCH` both ends, then `MERGE … SET e += r.props`;
  - flattening: primitives and homogeneous lists pass through. Nested values become `<key>_json`. Provenance becomes `prov_kind`, `prov_source`, `prov_path` and `prov_rule`. `start_ms` and `end_ms` are added;
  - a `:MedigraphMeta {schema_version, graph_sha256}` node;
  - `--wipe` refuses unless the database is empty or holds `MedigraphMeta`;
  - `read_back(driver) -> Graph`;
  - `run_read(cypher, params, timeout_s=10)` in a read transaction;
  - `explain(cypher)` returns notifications from `summary.gql_status_objects`, with the driver at `notifications_min_severity="INFORMATION"`;
  - `schema()` from the live database, and a pure **`schema_from_graph(g)`** using the same flattening, so the static checker works without Neo4j;
  - `wait_for_neo4j(timeout=180)`.
- **`src/medigraph/cypher_queries.py`:** Cypher twins of `timeline`, `events`, `series` and `started_after`, ordered on `start_ms`.
- **CLI:** `medigraph neo4j load GRAPH.json [--uri] [--user] [--password-env MEDIGRAPH_NEO4J_PASSWORD] [--wipe]`, with a clear error if the extra is missing.
- **`docker-compose.yml`:** digest-pinned image; ports on 127.0.0.1 only; heap 1G and page cache 512M; a named volume; a `cypher-shell 'RETURN 1'` healthcheck; `NEO4J_AUTH` from `.env`. `.env.example` holds a local-only test password, with a comment saying so.
- **`.github/workflows/ci.yml`:**
  - add `concurrency: {group: ci-${{ github.ref }}, cancel-in-progress: true}`;
  - the default job runs `pytest -m "not neo4j"`;
  - a new `neo4j` job on ubuntu with Python 3.12. `services.neo4j` uses the same digest and the CI-only password `medigraph-ci-pass`, with health retries of 30 × 10 s. Steps: `uv sync --locked --extra neo4j`, a wait step, then `pytest -m neo4j`. Env: `MEDIGRAPH_NEO4J_URI`, `MEDIGRAPH_NEO4J_PASSWORD`, `MEDIGRAPH_REQUIRE_NEO4J=1`.
- **`pyproject.toml`:** register the markers `neo4j` and `cohort`.
- **`tests/conftest.py`:** `pytest_collection_modifyitems` plus `pytest_runtest_makereport`, which turn skips into failures when `MEDIGRAPH_REQUIRE_NEO4J=1`.

**Tests**

- **Unit:**
  - all emitted values are storable in Neo4j;
  - injection strings are rejected;
  - batch totals equal `g.stats()`;
  - `_json` round-trips;
  - `start_ms` orders `+02:00` vs `Z` correctly;
  - a skip under the require flag fails (pytester).
- **`-m neo4j`:**
  - fixture `read_back` equals the original after normalisation;
  - cohort counts by label and type equal `g.stats()`;
  - a second load changes nothing;
  - 100% of relationships carry `prov_kind` and `prov_source`;
  - the four Cypher twins equal `query.py` for all 25 patients;
  - a write through `run_read` is rejected;
  - `explain` on an unknown label gives the expected warning;
  - `--wipe` refuses on foreign data;
  - `schema_from_graph(g)` equals the live `schema()`.

  Tests clear the database per module and run serially. `docker info` is checked before each local `-m neo4j` run.

**Acceptance checks**

- The `neo4j` CI job is green.
- The local `docker compose up -d && medigraph neo4j load out/cohort.json --wipe` time is measured and recorded. There is no fixed target.

**Risks**

| Risk | Mitigation |
|---|---|
| Stale volume keeps an old password | `docker compose down -v` (this project's volume only) |
| Slow service start in CI | Health retries plus the wait loop |
| Driver 6 API differences | Only `GraphDatabase.driver`, `execute_read`, `execute_write`, `verify_connectivity` |
| CI on amd64 can't pull an arm64 digest | Pin the multi-arch index digest |
| Docker socket drops after a Mac sleep | `docker info` before every docker step; `colima restart` if it fails |

---

### 4.3 M5: notes (injected note-only facts, open extractor)

Runs after suite v1 is frozen and the M7 code is green (see section 5).

**Goal:** clearly labelled synthetic facts that exist only in note text, with gold seeds, and an open extractor that turns notes into `Mention` nodes with provenance and negation.

**Tasks and files**

- **Injector, `src/medigraph/synth/notes.py` plus `synth/note_vocab.tsv`.** Freeze the format first.
  - Vocabulary per D18: symptoms and findings, family history, and OTC supplements, with group sizes as available and at least 20 concepts. Each concept has 3–5 surface forms tagged `display`, `synonym` or `held_out` (about 30% held out: lay terms, abbreviations, misspellings). The file records where each code came from.
  - Per patient, 3 notes: 2 at encounters with a reason (for T05) and 1 at an encounter after a Condition onset (for T10). Each has 2–3 facts, about 30% negated, in fixed frames ("Denies X.", "No X.", "X was ruled out.", "X, but no Y."). Filler sentences come from a fixed list tested to give zero lexicon hits.
  - Output: `data/cohort/notes/<Patient.id>.json`, a collection Bundle of `DocumentReference`s. Each has:
    - a `type` LOINC note code checked to be unused in the cohort;
    - `meta.tag = {system: "https://github.com/supermax01/medigraph/synthetic", code: "injected-note-fact"}`;
    - `description: "SYNTHETIC injected note-only fact (medigraph)"`;
    - `subject` and `context.encounter` references;
    - `date` equal to the encounter start;
    - base64 `text/plain` content, with no codes in it.
  - **Seeds live with gold, not with system inputs:** `data/eval/gold/notes_seeds.jsonl`, with fields `{seed_id, patient, note, encounter, date, concept, surface, bucket, assertion, span, frame}`.
  - CLI: `medigraph notes inject --cohort data/cohort` (deterministic). Only this exact run writes the committed seeds file; any other run needs `--seeds` (and `--out` when `--cohort` is not one folder).
- **Extractor, `src/medigraph/notes/`:**
  - `extract.py`:
    - an `Extractor` protocol;
    - `DictNegExExtractor`: longest case-insensitive whole-word match over `notes/lexicon.tsv`. The lexicon is built from cohort displays plus the `display` and `synonym` forms. The lexicon builder reads the injector's vocab file, and the report says so plainly;
    - NegEx-style rules written from Chapman et al. 2001 with our own short lists: pre-triggers within 5 tokens, post-triggers within 3, pseudo-triggers, terminators.
  - `graph_notes.py`, `add_mentions(g, extractor)`:
    - `Mention/<note id>#<s>-<e>` nodes with `{text, start, end, negated, extractor: "dict-negex-v1"}`;
    - `MENTIONED_IN` and `REFERS_TO` edges, `Kind.EXTRACTED`, with span provenance;
    - negated mentions never become positive facts;
    - **by default only notes tagged `injected-note-fact` are extracted.** Synthea notes are counted only. `--extract-synthea-notes` turns them on.
  - `medcat_adapter.py`: D19. The docstring says "not run against a real model pack; needs your own licence".
  - CLI: `medigraph build … --extractor {dict,medcat,none}` (default `dict`), with counts in `g.meta["notes"]`.
- **Gold and metrics** (in `gold/` and `eval/`, never reading the graph):
  - **note-only detection** = present seeds with a non-negated Mention in that note, referring to the seed code, with an overlapping span. Reported by bucket. Labelled: "design check: on templated text the overall value roughly equals the share of non-held-out forms";
  - **negation**, reported in two parts: detection of negated seeds (a mention found), and negation accuracy (`negated = true` among the detected ones). A missed concept is not counted as correct;
  - **mention precision** on injected notes, labelled "near 1 by construction, because filler is tested to give no hits". Optionally also measured on Synthea notes against structured codes, if time allows.

**Tests**

- Injector:
  - byte-identical regeneration;
  - `text[s:e] == surface` for every seed;
  - each seed code is absent from that patient's structured codes (checked against raw FHIR);
  - no code-like digit strings in the text;
  - every note is tagged.
- Extractor:
  - about 15 negation cases (pre, post, pseudo, "but" ends the scope, two findings in one sentence);
  - the longest match wins;
  - span offsets are exact;
  - a negated mention creates no positive edge;
  - `--extractor none` creates no Mentions;
  - Synthea notes give no Mentions by default;
  - the fake-CAT adapter.
- Leakage:
  - AST check that `medigraph.notes` doesn't import `medigraph.synth`;
  - the recomputed lexicon contains zero `held_out` rows;
  - filler gives zero hits;
  - path-literal scan: no system-side module (fhir, notes, nl2cypher, llm, baselines, neo4j_io) has a string literal or glob reaching `data/eval/gold` or `gold_answers`.
- Cohort:
  - 0 unresolved references from note bundles;
  - every `EXTRACTED` span slices to the mention text;
  - Cypher can filter Notes on the injected tag.

No test asserts a particular recall value.

**Acceptance checks**

- Note metrics are in `results/structural/metrics.json` and fresh in CI.
- The README says they come from templated synthetic text, are largely set by design, and say nothing about real notes.

**Risks**

| Risk | Mitigation |
|---|---|
| Lexicon tuned to the generator | Held-out forms, the recomputed-lexicon test, plain wording in the README |
| Too few real codes for some groups | Floating group sizes, minimum 20, counts reported |
| Note id clash with Synthea | `uuid5` ids |
| SNOMED wording licence | Only displays Synthea already distributes, plus hand-written lay forms |

---

### 4.4 M6: question suite, oracles, `medigraph eval`

Split in two. **M6a** covers 8 structured templates and suite v1 (n = 80), frozen before M7. **M6b** covers T05 and T10 and suite v2 (n = 20), after M5.

**Goal:** deterministic single-patient questions, each with ≥ 3 steps (D25). Gold comes from raw FHIR plus seeds only. Scoring is set-F1. The suite is checked against both oracles and frozen before any test-split LLM call.

**Tasks and files**

- `src/medigraph/gold/templates.py`: per template, the wording, a candidate enumerator, an answer function, 2–3 **shortcut functions** (D26) and **evidence** (the resource ids behind each answer item).
- `src/medigraph/gold/suite.py`: seeded sampling and file writing.
- `src/medigraph/cypher/templates.py`: canonical Cypher per template (system side).
- `src/medigraph/eval/oracle.py`: the Python oracle over `Graph`.
- `src/medigraph/eval/{normalize,multihop,stats,runner,report}.py`. The runner passes systems **only `{text, patient}`**.
- `docs/questions.md`: per-template semantics, plus the step table (traversals and temporal joins). T08's "{encounter type}" means `Encounter.type` display (SNOMED), not `Encounter.class`.
- `tests/fixtures/make_eval_fixture.py`: a trap fixture with:
  - two encounters at the same start;
  - a timezone pair where string order ≠ UTC order;
  - a partial date;
  - an entered-in-error Condition;
  - a `doNotPerform` MedicationRequest;
  - a `medicationReference`;
  - an older duplicate;
  - SNOMED plus ICD10 codings;
  - a CarePlan with an `assess-plan` category;
  - equal lab values on both sides of a drug start;
  - two note sentences, "denies dizziness" and "dizziness, but no chest pain".

**Templates (10 questions each when feasible)**

| ID | Question (the patient is given separately) | Main shortcuts |
|---|---|---|
| T01 | Medications prescribed at encounters whose stated reason was {condition} | the drug's own `REASON`. Likely equal to gold in Synthea, so likely replaced by a reserve |
| T02 | Lab tests at the first encounter after the one where {condition} was first diagnosed | labs at the diagnosis encounter; drop the "first after" |
| T03 | Medications prescribed for {A} after {B} was first diagnosed | drop the time filter |
| T04 | Results in diagnostic reports from encounters where {drug} was prescribed | all observations at those encounters |
| T05 *(notes, v2)* | Findings documented as present in medigraph-injected notes at encounters for {reason} | all affirmed note findings |
| T06 | Vaccines given at encounters after {condition} was first diagnosed | the event's own time (equals the encounter time in Synthea); all vaccines. Likely replaced |
| T07 | Care plans addressing conditions {drug} was prescribed for. Answer uses SNOMED codings only; us-core categories dropped on both sides | all care plans |
| T08 | Procedures for conditions first diagnosed during a {Encounter.type} encounter | procedures during those encounters |
| T09 | Lab tests with a higher value at the first measurement after {drug} was first prescribed than at the last before | all labs measured after the start |
| T10 *(notes, v2)* | Findings explicitly denied in medigraph-injected notes written after {condition} was first diagnosed | all denied findings, ignoring time |

- **Reserves** (used when raw-FHIR feasibility is under 20, or a template's discriminative rate is under 50%):
  - R1: medications prescribed by the practitioner who diagnosed {condition};
  - R2: reasons for procedures done after the first {drug} prescription;
  - R3: lab tests in reports from the encounter where {condition} was diagnosed.
- **Dev templates** (the only source of few-shot examples; 10 questions each). Each must share no relationship path with any test template (checked):
  - D1: medications at the last encounter before a date;
  - D2: conditions recorded during encounters of a given `Encounter.type`;
  - D3: immunizations at a patient's encounters with a given organization.

  If a dev template overlaps a test template after the check, a replacement is chosen and recorded.
- **Sampling** with `Random(1602)`:
  - enumerate candidates with gold size 1–15;
  - drop ambiguous displays;
  - prefer discriminative candidates;
  - at most 2 per (template, patient) and at most 6 per patient;
  - few-shot examples share no (patient, params) pair with test questions.
- Gold for T05 and T10 comes from seeds plus raw encounters, conditions and DocumentReferences. It never runs the extractor.

**Formats**

- `data/eval/questions_v1.jsonl` and `questions_v2.jsonl`: `{qid, template, split, patient, text, params, hops, needs_notes}`. No answers.
- `data/eval/gold/gold_answers_v1.jsonl` and `_v2`: `{qid, gold, evidence, shortcuts:{name:[…]}, discriminative}`.
- `data/eval/dev_*.jsonl`.
- `SUITE_v1.lock`, `SUITE_v2.lock`.
- `results/<run_id>/`: `config.json`, `predictions.jsonl`, `llm_cache.jsonl`, `metrics.json`, `TABLE1.md`.

**Metrics**

- Per-question set-F1. An empty answer, error, timeout or unparseable answer scores 0.
- Headline: macro F1 on discriminative questions, with a cluster-bootstrap 95% CI (D24).
- Also reported:
  - overall F1;
  - micro F1 and exact-match rate;
  - per-template F1 (indicative);
  - structured (v1) vs notes (v2) F1;
  - paired cluster-bootstrap differences between systems.
- `eval/normalize.py` maps `Concept/RXNORM|123`, `RXNORM|123` and node dicts to the primary `system_uri|code`, using its own table. Unknown items are dropped and counted.

**CLI**

- `medigraph gold --cohort data/cohort --out data/eval [--suite v1|v2]`.
- `medigraph eval run --system oracle-python|oracle-cypher|nl2cypher|rag|longctx [--suite] [--backend] [--resume] [--max-minutes] --out results/<run_id>`.
- `medigraph eval score|report|explain <qid>`. `report --readme` rewrites the README block.

**Tests**

- `test_gold_fixture.py`: hand-written expected answers for every template on the trap fixture, with reasoning in comments.
- Step-count parser: canonical Cypher meets D25, and the count equals the declared table.
- Suite shape:
  - v1 has 80 questions (10 per structured template; reserves fill gaps);
  - **≥ 50 discriminative in v1, scaled to ≥ 62 when combined with v2** (a floor; the exact count is reported);
  - the per-patient caps hold;
  - no `|` code strings in question text;
  - template ids match on the gold and Cypher sides.
- Freshness: questions, gold and locks regenerate identically.
- Leakage:
  - `eval/spec.py` doesn't import `medigraph.fhir`;
  - `nl2cypher`, `llm` and `baselines` don't import `medigraph.gold`, `medigraph.cypher.templates` or `medigraph.eval.oracle`, and have no path literals reaching gold;
  - a recording fake system shows the runner passes only `text` and `patient`.
- `test_oracle_vs_gold`: Python oracle F1 on structured questions is 1.0, or its misses equal the list in `docs/eval-disagreements.md`. The agreement **before** reconciliation is recorded. Note questions are reported only, because they depend on extractor recall.
- `-m neo4j`: Cypher oracle answers equal Python oracle answers for every question. Each canonical query finishes within 10 s on the full cohort.
- F1 sensitivity: gold scores 1.0; empty scores 0; each shortcut gives its precomputed F1; primary-coding normalisation works with ICD10 translations present.
- The README block equals the report output.

**Acceptance checks**

- Green in both CI jobs.
- Suite v1 committed and frozen before any test-split LLM call, with the SHA recorded. Same for v2 before its LLM calls.

**Risks**

| Risk | Mitigation |
|---|---|
| One author misreads FHIR on both sides | Spec written first, the hand-labelled trap fixture, mutation tests, and 10 sampled questions with evidence ids in the report. The report says independence is at the code level only: same author, same spec, same session |
| Templates not feasible, or shortcut-equal, on Synthea | Raw-FHIR feasibility counts, reserves, the 50% discriminative rule |
| Reconciliation moves gold toward the graph | Pre-reconciliation agreement recorded; one commit per spec amendment |
| Oracle ≈ 1.0 read as question answering | Labelled "graph construction check" |
| M6 takes longer than its slot | Land v1 with fewer templates if needed (n stated). The never-cut rule protects v1 |

---

### 4.5 M7: NL→Cypher, schema checker, RAG and long-context baselines

**Goal:** the frozen questions answered three ways by one local model. Measure set-F1 and the first-attempt Cypher hallucination rate. Everything can be replayed in CI.

**Tasks and files**

- **`src/medigraph/llm.py`** (stdlib `urllib`):
  - `complete(system, user, *, max_tokens, temperature=0, seed=16, num_ctx) -> Completion(text, model, digest, prompt_tokens, completion_tokens, latency_s, truncated)`.
  - Backends:
    - `ollama`: `/api/chat`, a long `keep_alive`, `num_ctx` and `num_predict` always set (512 for Cypher, 256 for answer lists). `think` is sent only if `/api/show` lists the thinking capability, and any `<think>` block is stripped. `prompt_eval_count` is compared only on cold calls. The agent checks `curl localhost:11434/api/version` first and **never starts a second `ollama serve`**;
    - `anthropic`: only with `--backend anthropic` **and** `ANTHROPIC_API_KEY`. The model id is picked by loading the `claude-api` skill, never guessed;
    - `replay` for CI and `fake` for unit tests.
  - Selection: `MEDIGRAPH_LLM=ollama:<tag>|anthropic:<id>|replay:<dir>|fake`.
- **`src/medigraph/cypher_check.py`:**
  - strips literals and comments;
  - extracts labels, types and properties **only on pattern-bound variables**. Map literals in RETURN/WITH and UNWIND or collect aliases are "unknown-skip", and checker coverage is reported;
  - verdicts: `hallucinated` (identifier absent from `schema_from_graph`), `write_rejected` (CREATE, INSERT, MERGE, SET, DELETE, REMOVE, DROP, LOAD CSV; admin commands such as SHOW, GRANT, REVOKE, DENY, ALTER, TERMINATE; any procedure `CALL`, backticked or not, but not a `CALL { … }` subquery), `ok`.
- **Metrics:**
  - **hallucination rate** = first-attempt queries with ≥ 1 unknown identifier / 100. "No query produced" is a separate rate, always shown next to it;
  - also: the strict per-label rate (checker only), syntax-error rate (`EXPLAIN` fails), runtime-error and empty-result rates, the rate after one repair round;
  - `EXPLAIN` agreement, defined only for labels, types and global property keys.
- **`src/medigraph/nl2cypher.py`** with `prompts/nl2cypher.txt`. The prompt holds:
  - the schema block;
  - the answer contract `RETURN DISTINCT c.system_uri + '|' + c.code AS answer`, with the primary coding;
  - the `start_ms`, `negated` and injected-note tag rules;
  - the patient id;
  - 4 dev examples;
  - the question.

  The output is checked, run read-only with a 10 s timeout, and normalised. One repair retry. `medigraph ask GRAPH "question" --patient …` shows the Cypher, the check result and the answers.
- **`src/medigraph/baselines/`:**
  - `render.py` reads **raw FHIR plus injected note text, not the graph**. One line per resource in time order, with per-patient short ids (`e17`), YYYY-MM-DD dates and the primary code. Injected notes appear as paragraphs with their tag. Synthea template notes are left out;
  - `rag.py`: pure-Python BM25 (k1 1.2, b 0.75, ties by chunk id); 20-line chunks, each note its own chunk; retrieval limited to the question's patient; top 8; `num_ctx` 16384; JSON-list answers through Ollama's `format` schema;
  - `longctx.py`: system prompt and record first, question last; `num_ctx` 65536; oldest lines dropped to fit; `truncated` flag. F1 overall and on the untruncated subset;
  - both baselines use the same answer prompt, parser and 4 dev examples (D20).

**Run protocol (local)**

1. Smoke runs on **dev questions only**: 5 per system. For long context, 2 dev questions for one patient, to measure cold and warm latency and calibrate the chars-per-token ratio.
2. If the projected total is over 4 h, switch to the fallback model or a 32k long context **before** any test-split call, and record why. After the first test-split call, no change to model, `num_ctx` or prompts. Any such change is logged as a deviation.
3. Background runs, grouped strictly by patient with fixed options, so the prompt prefix is reused. Order: NL→Cypher (with Neo4j up), then RAG, then long context. Checkpoint per question; `--resume` and `--max-minutes` are enforced. Neo4j stays up the whole time.
4. Score, run `report --readme`, and commit `results/<run_id>/` (under 2 MB; long prompts are stored as hashes only).
5. Never run two models at once.

Rough expectations, not measured (the smoke run replaces them): NL→Cypher 10–20 min, RAG under 1 h, long context 1–1.5 h if prefix caching works, otherwise a partial run with n < 100.

**Tests (CI)**

- Checker:
  - all canonical Cypher is `ok`;
  - 25 crafted bad queries are flagged;
  - literals are not flagged;
  - map literals and aliases are not misread.
- `nl2cypher` with `fake`: code-block extraction, the repair loop, first-attempt vs after-repair accounting.
- Ollama and Anthropic request bodies against a stdlib `http.server` fake:
  - `num_ctx` and `num_predict` are sent;
  - `think` is sent only when the capability is listed;
  - `<think>` is stripped;
  - Anthropic raises without both the flag and the key.
- Render: deterministic; no import of `medigraph.graph`.
- BM25 against hand-computed scores.
- Truncation keeps the newest lines.
- **The RAG and long-context prompt budget fits `num_ctx`.**
- JSON parsing handles code fences and trailing prose.
- Orchestrator: resume after a simulated crash; the budget cut-off marks the rest unanswered.
- Prompt leakage: no test question text or canonical Cypher in any prompt; few-shot (patient, params) pairs are disjoint from test questions.
- **Replay:**
  - default job: RAG and long-context predictions re-score to the committed metrics;
  - `neo4j` job: committed NL→Cypher queries re-execute to the committed answers and flags;
  - `neo4j` job: checker vs `EXPLAIN` agreement on the good and bad sets.

**Acceptance checks**

- Code green in both jobs.
- `results/<run_id>/` has a row per question per system, or a labelled partial run. Each row carries `model_digest`, `graph_sha256` and lock hashes matching the locks.
- Table 1 prints met / not met for F1 ≥ 0.75 (NL→Cypher, discriminative subset) and hallucination ≤ 0.05.
- **A missed target does not block the milestone.** It is reported as missed, with no rounding in the system's favour.

**Risks**

| Risk | Mitigation |
|---|---|
| Ollama truncates silently | Our own character budget, the budget test, the truncation flag |
| Model reloads waste time | Fixed options within each phase |
| Long context too slow | Prefix reuse, the cap, a labelled partial run |
| Graph changes between v1 and v2 runs | If M5 is green by the run deadline, build the graph with notes first and run everything on it. Otherwise v1 runs on the graph without notes and v2 later on the graph with notes. `graph_sha256` and the schema-block hash are recorded per run |
| Neo4j down | Static checker via `schema_from_graph` still runs. NL→Cypher F1 is reported as **not measured**. RAG and long context still run |

---

### 4.6 M8: RDF, PyG, PrimeKG, `CONTRAINDICATES` (stretch)

**Goal:** open exports of the graph and an optional, clearly separate knowledge link. The graph M7 is evaluated on never changes.

**Tasks and files**

- **`src/medigraph/export/rdf.py`:** a hand-written Turtle and N-Triples writer.
  - Nodes are `urn:medigraph:<pct-encoded id>`; terms live in `https://github.com/supermax01/medigraph/ns#`.
  - Each edge is a direct triple plus an `mg:Edge` resource with `mg:src`, `mg:type`, `mg:dst` and the four provenance fields.
  - CLI: `medigraph export rdf GRAPH -o out/graph.ttl`.
- **`src/medigraph/export/pyg.py`:** writes `nodes/<Label>.csv`, `edges/<Src>__<TYPE>__<Dst>.csv` and `meta.json`. `load_heterodata()` imports torch_geometric lazily.
- **`src/medigraph/primekg.py` and `scripts/fetch_primekg.py`:**
  - download by Dataverse file id and check the md5;
  - stream with `csv`; keep drug and disease nodes and `contraindication` rows, **deduplicating the reverse-direction copies**;
  - drug link: RxNorm display → ingredient (text before the first strength token, with dose-form and release prefixes like "24 HR" stripped) → exact case-insensitive match on the PrimeKG name;
  - disease link: SNOMED display minus its semantic tag → exact case-insensitive match;
  - new edges: `CROSS_REF` and `CONTRAINDICATES`, `Kind.KNOWLEDGE`, source `PrimeKG kg.csv`, rule `exact-name-v1`;
  - CLI: `medigraph link primekg GRAPH --kg PATH -o out/cohort-kg.json`, a separate output file;
  - demo query `contraindicated_prescriptions`, labelled "synthetic data, not clinical advice".
- **`docs/primekg.md`:** link coverage and contraindication count from the local run; attribution (Chandak et al., Sci Data 2023); the D27 licence note; precision "not measured"; a 30-link sample marked **unreviewed**.

**Tests**

- RDF:
  - `rdflib` (dev group) parses the output;
  - the triple count equals the formula;
  - provenance survives on sampled edges;
  - ids with `|`, `#` and `/` are escaped.
- PyG: index ranges are valid and per-type counts equal `g.stats()`. The loader test with the real libraries uses `importorskip`, so it is skipped in CI, and the README says so; the loader's mapping runs in every job with stand-in torch modules (`test_audit_load_heterodata_with_stub_modules`).
- PrimeKG, on `tests/fixtures/primekg_mini.csv` (hand-made, labelled synthetic):
  - the ingredient parser;
  - contraindications appear only with a contraindication row;
  - reverse duplicates are collapsed;
  - every new edge is `KNOWLEDGE` with provenance;
  - the input graph file is unchanged.

**Acceptance checks**

- Each landed export is green in CI.
- PrimeKG numbers come from a real local run, or the report says "not run".

**Risks**

| Risk | Mitigation |
|---|---|
| Very low link coverage (salt forms, DrugBank naming) and about 0 contraindications on 25 patients | Said up front. Coverage reported as measured. No fuzzy matching tonight |
| Mixed upstream terms | No rows committed; attribution and licence note |
| Time runs out | Cut in order: PyG, then PrimeKG, then RDF |

---

## 5. Overnight order and stop rules

```
Preflight + background downloads
  -> M3 + M3e -> M4 -> M6a (suite v1 frozen) -> M7 code -> NL->Cypher run (background)
                                                        -> M5 notes -> M6b (suite v2 frozen)
                                                        -> RAG run -> long-context run
                                                        -> M8 while runs finish
  -> results, README block, report
```

Times are offsets from the start (T). Gates are by wall clock, not per milestone.

| Gate | Step | Must or stretch |
|---|---|---|
| T+0:00–0:30 | Preflight; start all downloads in the background | must |
| by T+4:30 | M3 + M3e green | must |
| by T+6:00 | M4 green | must |
| by T+9:30 | M6a: suite v1 frozen (fewer templates if needed, n stated) | must |
| by T+11:30 | M7 code green; `PROMPTS.lock` frozen; **LLM runs start no matter what** | must |
| T+11:30 onward | M5, then M6b, while NL→Cypher runs; then RAG and long context | M5 high priority; runs capped |
| until T+17:00 | M8 | stretch |
| T+17:00 | Stop new feature work. Commit results, regenerate the README block, write the report | must |

Each step that finishes early pulls the next one forward.

**Preflight:**

- `gh auth status` and `git push --dry-run`;
- `mise exec java@temurin-21 -- java -version`;
- `tools/neo4j/current/bin/neo4j version` under `mise exec`;
- `curl 127.0.0.1:11435/api/version` and `ollama list` against the repo-local server;
- free disk > 50 GB;
- create `tools/NIGHT_STATE.md`.

**Downloads:** `curl -L --retry 5 -C -` or the native pull. Each one is checked against its known size and hash. All run in the background with logs.

**Stop rules:**

1. **Never leave red.** Fix forward: up to 3 attempts or 30 min. Otherwise `git revert` (never force-push), record the blocker, and continue with work that doesn't depend on it.
2. When a gate passes with its step unfinished, land the largest green subset, write down what is missing, and move on.
3. **Cut order** (first to last): PyG → PrimeKG → RDF → MedCAT adapter → long-context run → RAG run → M5 notes. M3, M3e, M4, M6a, the M7 code and the NL→Cypher run are never cut.
4. Hard stop on anything that would need you: money, a licence, a key, a permission change, or a merge. Record it under "Needs you" and continue.

**If something fails:**

| Failure | What happens |
|---|---|
| M3 (no jar, or Java breaks) | Later milestones build on the existing fixture plus a 3-patient hand-made fixture. The report says "no Synthea cohort" |
| M4 (colima or Neo4j) | M5 and M6 continue. In M7 the static checker runs via `schema_from_graph`, and NL→Cypher F1 is "not measured" |
| M5 | Only suite v1 (n = 80). Note metrics "not measured" |
| Model pull | M7 code lands, tested with fake and replay backends. The report says no LLM numbers exist |
| Mac sleeps or docker drops | `colima restart`, re-check `docker info`, resume from `NIGHT_STATE.md` and the run checkpoints |

---

## 6. CI vs local

| Check | `test` job (3.12, 3.13) | `neo4j` job (ubuntu, 3.12, service) | Local only |
|---|---|---|---|
| ruff, format, unit tests | yes | | |
| Cohort build, manifest (decompressed hashes), size, stats freshness | yes | | |
| CLI directory build with a manifest and nested notes | yes | | |
| Gold independence; structural metrics fresh, above the floor | yes | | |
| Notes, seeds, questions, gold, lock freshness | yes | | |
| Leakage scans (imports, path literals, runner arguments, prompts) | yes | | |
| Python oracle vs gold | yes | | |
| RAG and long-context replay re-score; prompt-budget test | yes | | |
| Require flag turns a skip into a failure | yes (pytester) | enforced | |
| Neo4j load, idempotency, Cypher twins = Python, `schema_from_graph` = live | | yes | also local |
| Cypher oracle = Python oracle; canonical queries under 10 s | | yes | |
| NL→Cypher replay; checker vs `EXPLAIN` | | yes | |
| Synthea generation and determinism check | | | yes |
| Live Ollama runs (Anthropic only if you add a key) | | | yes |
| Real PrimeKG link; PyG `HeteroData`; MedCAT with a real pack | | | optional |

**CI settings:** a `concurrency` group with cancel-in-progress; the default job runs `-m "not neo4j"`; markers registered; the default job stays under 5 min (measured in M3).

**Flake rules:**

- no network in pytest;
- no `now()` in assertions;
- sets sorted before output or comparison;
- one cohort build per session;
- no graph JSON written in tests;
- Neo4j tests serial, with a clean database per module.

---

## 7. Final report contents

My last message, mirrored in `results/<run_id>/summary.json` and the README.

1. **Milestones:** M3–M8, each done / partial / cut / blocked. Commit SHA, CI run URL and status, tests added, review findings fixed (with test names). The draft PR link.
2. **Table 1, as measured:** metric, value, cluster-bootstrap 95% CI (iid CI next to it), n, target, met / not met. Rows:
   - structured completeness: **pre-fix and final**, per fact type, with "0 in cohort" types marked;
   - code binding, exact and lenient;
   - note detection by bucket (labelled a design check), negated-seed detection, negation accuracy, mention precision (labelled near 1 by construction);
   - multi-hop F1 for oracle-python, oracle-cypher, NL→Cypher, RAG and long context: discriminative subset (headline), overall, v1 vs v2, truncation count;
   - hallucination (first attempt, after repair, strict), the no-query rate, syntax, runtime and empty rates, checker coverage, `EXPLAIN` agreement.

   Every LLM row names the model tag, digest, `num_ctx`, Ollama version and `graph_sha256`.
3. **Caveats, worded exactly like this:**
   - "All data is synthetic (Synthea plus injected note facts); nothing here is clinically validated."
   - "Structured completeness and code binding near 1.0 mostly confirm the converter agrees with an independent reading of the same well-formed Synthea FHIR; the first gold run on the cohort already scored 1.0 on both and no converter fix was made in response; a retroactive run against the pre-M3 converter gave exact code binding 0.9957 (completeness and lenient binding 1.0)."  *(Wording corrected after the run: the plan's original sentence said the converter was fixed until a floor was met, which turned out false.)*
   - "Gold is computed by separate code written by the same author from the same spec in the same session; independence is at the code level only."
   - "Note-only facts and their wording were generated by us; recall largely reflects the held-out share by design; numbers are an upper bound."
   - "Oracle F1 and Cypher-vs-Python agreement are consistency checks of the graph, not question answering."
   - "LLM results are from one local 4-bit quantised model (30B total, 3B active) at temperature 0, one run; the proposal's targets did not assume a local model."
   - Baseline fairness in both directions. In the baselines' favour: patient-restricted retrieval and the compact render. Against them: dropping the oldest lines in long context. Same 4 few-shot examples for all three systems.
   - Every missed target, stated as missed.
4. **Evaluation integrity:**
   - the SHAs that froze `SUITE_v1.lock`, `SUITE_v2.lock` and `PROMPTS.lock`;
   - the per-template step table (traversals and temporal joins);
   - discriminative counts per template, and which templates were replaced and why;
   - per-template F1 (indicative);
   - oracle-vs-gold agreement before and after reconciliation;
   - every entry in `docs/eval-disagreements.md` with its class;
   - **10 randomly sampled questions with gold answers and evidence ids** for you to spot-check;
   - any deviation logged after a test-split call.
5. **Deviations from PLAN.md** and why: template swaps, the resource cap and `years_of_history` rule that fired, model or `num_ctx` fallbacks, the Synthea version, `SUGGESTS` deferred, MedCAT not an extra, the suite split into v1 and v2.
6. **Downloads made:** name, source, size, licence, sha256, path. Disk used. Repo size before and after (`git count-objects -vH`) and the size of `data/`.
7. **Reproducibility:** whether Synthea regeneration was identical after slimming, and the exact commands from `uv sync` through build, gold, eval, replay re-score and an LLM re-run.
8. **Time used** per milestone and per LLM system (seconds per question, cold vs warm). What is still running (Ollama, colima, Neo4j), with commands to stop it.
9. **Needs you:**
   - review and merge the PR;
   - an optional Anthropic re-run (exact command, cost estimate from logged token counts);
   - an optional MedCAT run with your own licensed pack;
   - review the PrimeKG link sample;
   - whether to update the portfolio page from `docs/paper-corrections.md`;
   - whether to delete the 19 GB model and the 982 MB `kg.csv`.
10. **Next steps,** in order.

**Out of scope tonight:** real patient data, UMLS mapping, running MedCAT models, training a GNN, embedding-based RAG, paid API runs, editing the paper or portfolio page, changing permission settings, and merging the PR.

---

## Critique points not taken

- C5 ("make sure the draft PR exists before the first push"): a PR can't exist before its branch is pushed. Instead the PR is opened right after the first push, and its creation triggers CI.
- B9 heading ("the cohort can't be built at the time M6 needs it"): it misstates the problem. The real issue is that template choice used graph-derived counts, and that fix (feasibility from raw FHIR) is taken.
- B5 suggested replacing D3 with "lab tests in reports at encounters of type X": not taken, because it shares a path with T04 and R3. A different dev template was chosen, under a mechanical no-shared-path rule.
- G1 suggested RAG `num_ctx` 32768: not taken. 20-line chunks with short ids fit in 16384, and one shared `num_ctx` for NL→Cypher and RAG avoids a model reload (the critique's own point in G2).
- B7's per-patient token figures (120–250k) and section G's throughput numbers are unmeasured estimates. They are used only as reasons to plan for truncation and partial runs; the smoke runs and M3 stats replace them.
