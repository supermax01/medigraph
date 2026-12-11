# RDF and PyG exports (M8)

Two open exports of a built graph. Both read the graph JSON that `medigraph build` writes and never
change it; neither needs anything outside the Python standard library to run.

```bash
uv run medigraph export rdf out/cohort.json -o out/cohort.ttl     # Turtle; a .nt name (or --format ntriples) gives N-Triples
uv run medigraph export pyg out/cohort.json -o out/pyg            # CSV files for PyTorch Geometric
```

## RDF (`src/medigraph/export/rdf.py`)

A hand-written Turtle and N-Triples writer. rdflib is used only in the tests (dev dependency group),
to check that the output parses.

- Terms live in `https://github.com/supermax01/medigraph/ns#` (prefix `mg:`).
- A node is `urn:medigraph:<id>` with the id percent-encoded: every character outside
  `A-Z a-z 0-9 - . _ ~` becomes `%XX`, so `Concept/SNOMED|38341003` is
  `urn:medigraph:Concept%2FSNOMED%7C38341003`. It gets `a mg:<Label>`, `mg:id "<id>"` and one triple per
  property, `mg:<key>`. Strings are plain literals, booleans `xsd:boolean`, integers `xsd:integer`,
  floats `xsd:double`; lists and dicts are one JSON text literal typed `rdf:JSON`.
- An edge is a direct triple `<src> mg:<TYPE> <dst>` plus an `mg:Edge` resource,
  `urn:medigraph:edge:<src>:<TYPE>:<dst>` (each part percent-encoded), with `mg:src`, `mg:type` (the
  predicate `mg:<TYPE>`), `mg:dst`, the four provenance fields `mg:provKind`, `mg:provSource`,
  `mg:provPath` and `mg:provRule` (an empty path or rule is written as `""`), and one triple per edge
  property (`mg:primary true`, for example).
- `urn:medigraph:meta:graph` is an `mg:Graph` with `mg:schemaVersion` and `mg:graphSha256`.
- A data key named like one of these terms (`id`, `src`, `type`, `dst`, `provKind`, …) is written as
  `mg:prop_<key>`; no key in medigraph's own graphs is affected.

So the triple count is a formula: 3 + Σ over nodes (2 + properties) + Σ over edges (9 + properties).
The tests check it with rdflib, on the test fixture and on a graph with awkward ids (`|`, `#`, `/`, `:`,
spaces) and every literal type, and check the provenance of sampled edges after parsing.

On the 25-patient synthetic cohort graph (`out/cohort.json`, graph_sha256 `728dc7dc3133…`), measured on
2026-12-11: 1,346,379 triples, as the formula gives; Turtle 85,679,345 bytes in 3.6 s, N-Triples
282,792,159 bytes in 3.4 s. rdflib 7.6.0 parsed the Turtle file back to 1,346,379 triples in 13.3 s
(a local check; CI parses the fixture's output only, and counts the cohort's triples without rdflib).
A test checks that the cohort triple count given here, in the README and in PLAN.md is the one the
writer produces.

## PyG (`src/medigraph/export/pyg.py`)

A folder that PyTorch Geometric's `HeteroData` can be built from:

- `nodes/<Label>.csv`: rows sorted by id; columns `index` (the row number, which is the node's index
  within its type), `id`, then every property key of that label, sorted. A property named `index` or
  `id`, or starting with `prop_`, gets the column `prop_<key>`, so no column name repeats (no key in
  medigraph's own graphs is affected);
- `edges/<Src>__<TYPE>__<Dst>.csv`: one file per (source label, edge type, target label); columns
  `src_index`, `dst_index`, `src`, `dst`, `prov_kind`, `prov_source`, `prov_path`, `prov_rule`, `props`;
- `meta.json`: graph_sha256, node counts per label, and each edge file with its names and row count.

`medigraph.export.pyg.load_heterodata(folder)` builds `HeteroData` with `num_nodes` per node type and an
`edge_index` per edge type, and no features. It imports torch and torch_geometric only when called.
**medigraph does not install either**, so its test with the real libraries is skipped in CI and was
skipped here too: the loader has not been run against real torch/PyG. Its mapping (`num_nodes` per
label, one `edge_index` of shape [2, E] and dtype long per (src, type, dst) key, in CSV order) is tested
in every job with stand-in `torch` and `torch_geometric.data` modules
(`test_audit_load_heterodata_with_stub_modules`). The tests check the folder without torch: every index is in range, points at the row
of the node the edge names, and the edge counts per type equal `g.stats()`, on the fixture and on the
cohort graph.

On the cohort graph: 21 node files, 68 edge files, 33,757,638 bytes, written in about 1.4 s. A test
checks that these file counts, here and in the README, are the ones the export writes.
