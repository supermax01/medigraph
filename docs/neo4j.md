# Neo4j

`medigraph neo4j load` copies a built graph into Neo4j Community 5.26 so you can query it with Cypher.
The in-memory graph stays the source of truth; Neo4j is an optional copy. All data in this repo is
synthetic (Synthea); nothing here is clinically validated.

The driver is an optional extra: `uv sync --extra neo4j` (or `pip install 'medigraph[neo4j]'`).
Without it, `medigraph neo4j load` stops with a message that says how to install it.

## Run Neo4j

**Repo-local tarball (what the author uses, no Docker).** `scripts/fetch_tools.sh` downloads and checks the
Neo4j Community 5.26.35 tarball into `tools/neo4j/`. Then:

```bash
scripts/neo4j_local.sh start     # configure, set a random password once, start, wait for bolt
scripts/neo4j_local.sh status
scripts/neo4j_local.sh stop
```

It runs with the Java that `mise.toml` pins (temurin-21), listens on 127.0.0.1 only (bolt 7687,
http 7474), uses a 1 GB heap and a 512 MB page cache, and keeps data, logs and temp files in
`tools/neo4j/current` (gitignored). The first start writes a random password to the gitignored `.env`
as `MEDIGRAPH_NEO4J_PASSWORD`, next to `MEDIGRAPH_NEO4J_URI`.

**Docker.** `docker-compose.yml` runs `neo4j:5.26.35-community`, pinned by its multi-arch index
digest (the same image the CI job uses), with the same ports, memory settings and a named volume:

```bash
[ -f .env ] || cp .env.example .env   # then set your own password in .env, before the first start
docker compose up -d --wait
docker compose down -v                # also deletes this project's volume
```

The compose file has not been run on the author's machine (no Docker there); the CI `neo4j` job runs
the same image, by the same digest, as a service container.

## Load

```bash
uv run medigraph build data/cohort -o out/cohort.json
uv run medigraph neo4j load out/cohort.json --wipe
```

Connection settings come from `--uri` / `--user` / `--password-env NAME`, then the environment
(`MEDIGRAPH_NEO4J_URI`, `MEDIGRAPH_NEO4J_USER`, `MEDIGRAPH_NEO4J_PASSWORD`), then `.env`, then the
defaults `bolt://127.0.0.1:7687` and `neo4j`. `medigraph neo4j wait` blocks until Neo4j answers.
`.env` is read the same way by the CLI, the tests and `scripts/neo4j_local.sh`: `#` comments, an
optional `export ` prefix, and one pair of matching quotes around the value are allowed.

Before it writes or deletes anything, the loader checks what the database holds:

- it refuses, with or without `--wipe`, a non-empty database that has a node that is neither
  `:Entity` nor `:MedigraphMeta`, does not have exactly one `:MedigraphMeta` node, or has more
  `:Entity` nodes or relationships (in total, per label or per relationship type) than the last
  medigraph load recorded on its `:MedigraphMeta` node. So a relationship, a node or a label that someone added on top of a
  load stops `--wipe` instead of being deleted with it;
- it refuses a database holding a different medigraph graph (another `graph_sha256`) unless `--wipe`;
- loading the same graph again creates nothing (every write is a `MERGE`).

These checks cannot see everything. A property someone set or changed on a loaded node or
relationship, or a node or relationship swapped for another of the same label or type, passes them,
and `--wipe` deletes it with the rest of the graph. Use a database that holds nothing but medigraph
loads.

Loads take no lock. Do not run two loads or wipes, or a load and the `-m neo4j` tests, against one
database at the same time: they can leave a mixed or partial graph. `wipe` marks the load unfinished
before it deletes anything, and `read_back` (below) refuses a graph that no longer matches the
recorded load, so such a state raises an error instead of reading back as part of a graph.

**Measured load time** for the 25-patient synthetic cohort (26,477 nodes, 113,691 relationships),
`medigraph neo4j load out/cohort.json --wipe` with the database already holding the cohort, so each
run deletes and reloads everything: 5.15 s, 5.61 s and 5.20 s wall time over 3 runs (whole command,
including Python start-up and reading the 45 MB graph JSON). Measured on 2026-12-11 against the
repo-local Neo4j 5.26.35 (1 GB heap, 512 MB page cache) on an Apple M5 Pro laptop. There is no
target; this is a reference point, not a benchmark.

## How the graph is stored

| medigraph | Neo4j |
|---|---|
| node | `:Entity:<Label>` with `id` = the medigraph node id; a uniqueness constraint `medigraph_entity_id` on `:Entity(id)` |
| string, integer (64-bit), float, boolean, or a list of one of these | the same property |
| any other value (maps, nested or mixed lists, integers beyond 64 bits) | `<key>_json`, a JSON string |
| `effective_start` / `effective_end` | kept as the FHIR string, plus `start_ms` / `end_ms`: UTC epoch milliseconds, partial dates at their earliest instant, no timezone read as UTC |
| edge | a relationship of the same type, with its props |
| edge provenance | `prov_kind`, `prov_source`, `prov_path`, `prov_rule` (empty string when absent) |
| the load itself | one `:MedigraphMeta` node: `schema_version`, `graph_sha256`, `meta_json` (the graph's `meta`), `counts_json` (nodes and relationships, in total and per label and type), `load_complete`, `medigraph_version` |

Only labels and relationship types are written into query text, after a check against
`^[A-Z][A-Za-z]*$` and `^[A-Z][A-Z_]*$`; everything else is sent as parameters, 5,000 rows per batch.
Compare times with `start_ms`, never with the FHIR strings: `2024-01-01T10:00:00+02:00` sorts after
`2024-01-01T09:00:00Z` as a string but is an hour earlier.

`read_back(driver)` rebuilds the `Graph` from Neo4j. It raises an error unless the last load
finished (`load_complete`) and the rebuilt graph has the `graph_sha256` that load recorded, so a
database changed after the load (a wipe that stopped half way, another process writing to it, edits)
is refused rather than returned. On the fixture and on the cohort, the rebuilt graph has the same
`content_sha256()` as the original, so the load is lossless for these graphs.

## Query from Python

`medigraph.neo4j_io`:

- `run_read(driver, cypher, params, timeout_s=10)` runs a query in a read transaction. Neo4j rejects
  writes there (`Neo.ClientError.Statement.AccessMode`) and stops it after the timeout. `quiet=True`
  turns off the server notifications that the driver would otherwise log as warnings.
- `explain(driver, cypher)` runs `EXPLAIN` (nothing executes) and returns the server's notifications
  from `summary.gql_status_objects`, for example `01N50` (unknown label), `01N51` (unknown relationship
  type) and `01N52` (unknown property key), with positions in the query as passed.
- `schema(driver)` reads the labels, relationship types, their property keys and the
  `(label)-[type]->(label)` patterns from the database. `schema_from_graph(g)` computes the same thing
  from a `Graph` without Neo4j; the tests check that both agree on the fixture and on the cohort.

`medigraph.cypher_queries` has Cypher versions of `timeline`, `events`, `series` and `started_after`
from `medigraph.query`, ordered on `start_ms`. The `-m neo4j` tests compare them with the Python
versions for each of the 25 cohort patients, on the cases the tests pick (timelines, label and
time-window filters, a spread of series codes and started-after anchors), not on every possible
parameter. The cohort has no negated events, so the negation filter is compared on the fixture with
two added ones (`doNotPerform`, status `not-done`), with `include_negated` false and true. These
comparisons show that the two versions agree, not that either is right. One known difference: Cypher compares whole milliseconds and Python microseconds, so FHIR
times with sub-millisecond digits could order differently. Synthea writes whole seconds.

## Tests

`pytest -m neo4j` needs a running Neo4j and `MEDIGRAPH_NEO4J_PASSWORD` (from the environment or `.env`).
The tests clear the database per module with the loader's own `wipe`, with the checks and limits
described under "Load": it refuses a database with nodes, labels or relationships added on top of a
load, but deletes property changes on loaded nodes. Point the tests only at a database that holds nothing but medigraph
loads. They replace any medigraph graph already loaded; reload yours afterwards. Without a reachable
Neo4j they are skipped; with `MEDIGRAPH_REQUIRE_NEO4J=1` (set in CI) a skip counts as a failure.

Only one `-m neo4j` session can use a database at a time, because each test module wipes and reloads
it. A session holds an exclusive lock on `.cache/neo4j-tests.lock` while it runs, so a second session
started from the same checkout waits (up to `MEDIGRAPH_NEO4J_LOCK_TIMEOUT` seconds, default 300) and
then fails with a message naming the holder. The lock does not cover another checkout, another
machine, or a `medigraph neo4j load` run against the same database at the same time.

The CI `neo4j` job runs these tests against a `neo4j:5.26.35-community` service container pinned by
the same digest as `docker-compose.yml` (a test in the default job checks that the two `image:` lines
match). The default CI job runs `pytest -m "not neo4j"`.
