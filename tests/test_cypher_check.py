"""medigraph.cypher_check against the schema of the committed synthetic cohort: every canonical query is
ok, 25 crafted bad queries are flagged, literals are not read as names, and map literals and aliases
are skipped and counted rather than misread. The note templates (suite v2) are checked against the
schema of the graph built with the injected notes, the graph they run on. No Neo4j needed."""

from __future__ import annotations

import pytest

from medigraph.cypher.templates import TEMPLATES
from medigraph.cypher_check import Schema, check, describe, strip_literals
from medigraph.gold.templates import TEMPLATES as GOLD_TEMPLATES
from medigraph.neo4j_io import schema_from_graph

NOTE_TIDS = frozenset(t for t, x in GOLD_TEMPLATES.items() if x.needs_notes)  # run on the notes graph

P = "MATCH (p:Patient {id: $patient})"
ANSWER = (
    "MATCH (x)-[:CODED_AS {primary: true}]->(c:Concept) RETURN DISTINCT c.system_uri + '|' + c.code AS answer"
)

# (query, verdict, unknown names) : the "bad set". Each is wrong in one way the checker must see.
BAD: list[tuple[str, str, set[str]]] = [
    (f"{P}-[:HAS_DIAGNOSIS]->(x:Condition) {ANSWER}", "hallucinated", {"type HAS_DIAGNOSIS"}),
    (f"{P}-[:TREATED_WITH]->(x:MedicationRequest) {ANSWER}", "hallucinated", {"type TREATED_WITH"}),
    (f"{P}-[:PRESCRIBED]->(x:Medication) {ANSWER}", "hallucinated", {"label Medication"}),
    (f"{P}-[:HAS_CONDITION]->(x:Diagnosis) {ANSWER}", "hallucinated", {"label Diagnosis"}),
    (f"{P}-[:HAS_FINDING]->(x:LabResult) {ANSWER}", "hallucinated", {"label LabResult"}),
    (f"{P}-[:HAS_ENCOUNTER]->(e:Visit)<-[:DURING]-(x:Condition) {ANSWER}", "hallucinated", {"label Visit"}),
    (
        f"{P}-[:HAS_CONDITION]->(x:Condition) WHERE x.onset_date > 0 {ANSWER}",
        "hallucinated",
        {"property onset_date"},
    ),
    (
        f"{P}-[:PRESCRIBED]->(x:MedicationRequest) WHERE x.dosage IS NOT NULL {ANSWER}",
        "hallucinated",
        {"property dosage"},
    ),
    (f"{P}-[:HAS_FINDING]->(x:Observation {{loinc: '2339-0'}}) {ANSWER}", "hallucinated", {"property loinc"}),
    (
        f"MATCH (p:Patient {{patient_id: $patient}})-[:HAS_CONDITION]->(x) {ANSWER}",
        "hallucinated",
        {"property patient_id"},
    ),
    (
        f"{P}-[:HAS_CONDITION]->(x:Condition)-[:CODED_AS]->(k:Concept {{name: 'Asthma'}}) {ANSWER}",
        "hallucinated",
        {"property name"},
    ),
    (
        f"{P}-[:HAS_ENCOUNTER]->(e:Encounter) WHERE e.start_date < date('2020-01-01') {ANSWER}",
        "hallucinated",
        {"property start_date"},
    ),
    (f"{P}-[r:PRESCRIBED {{dose: 1}}]->(x:MedicationRequest) {ANSWER}", "hallucinated", {"property dose"}),
    (f"{P}-[:HAS_CONDITION]->(x:Condition) WHERE x:Chronic {ANSWER}", "hallucinated", {"label Chronic"}),
    (f"{P}-[:HAS_ENCOUNTER|HAS_VISIT]->(x) {ANSWER}", "hallucinated", {"type HAS_VISIT"}),
    (
        f"{P}-[:HAS_CONDITION]->(x:Condition) WHERE x.negated = false {ANSWER}",
        "hallucinated",
        {"property negated"},
    ),
    (
        f"{P}-[:HAS_FINDING]->(x:Observation) WHERE x.result_value > 5 {ANSWER}",
        "hallucinated",
        {"property result_value"},
    ),
    (f"{P}-[:HAS_NOTE]->(n:Note) WHERE 'x' IN n.tags {ANSWER}", "hallucinated", {"property tags"}),
    (f"{P} CREATE (p)-[:HAS_CONDITION]->(:Condition) {ANSWER}", "write_rejected", set()),
    (f"{P} MERGE (p)-[:HAS_ENCOUNTER]->(e:Encounter {{id: 'x'}}) RETURN 1", "write_rejected", set()),
    (f"{P} SET p.gender = 'x' RETURN p.id", "write_rejected", set()),
    (f"{P}-[:HAS_CONDITION]->(x) DETACH DELETE x", "write_rejected", set()),
    (f"{P} REMOVE p.gender RETURN p.id", "write_rejected", set()),
    ("LOAD CSV FROM 'file:///x.csv' AS row RETURN row", "write_rejected", set()),
    ("CALL dbms.components() YIELD name RETURN name", "write_rejected", set()),
]


@pytest.fixture(scope="module")
def schema(cohort) -> Schema:
    return Schema.from_dict(schema_from_graph(cohort.graph))


def test_bad_set_has_25_queries() -> None:
    assert len(BAD) == 25


@pytest.fixture(scope="module")
def notes_schema(cohort_notes) -> Schema:
    return Schema.from_dict(schema_from_graph(cohort_notes.graph))


@pytest.mark.parametrize("tid", sorted(TEMPLATES))
def test_every_canonical_query_is_ok(request, schema, tid) -> None:
    s = request.getfixturevalue("notes_schema") if tid in NOTE_TIDS else schema
    r = check(TEMPLATES[tid].cypher, s)
    assert r.verdict == "ok", (tid, r.unknown)
    assert not r.strict_unknown, (tid, r.strict_unknown)


def test_note_templates_need_the_notes_graph(schema) -> None:
    """On the plain cohort graph (no injected notes) Mention, MENTIONED_IN and REFERS_TO do not exist."""
    assert sorted(NOTE_TIDS) == ["R7", "R8", "T05", "T10"]
    for tid in sorted(NOTE_TIDS):
        r = check(TEMPLATES[tid].cypher, schema)
        assert r.verdict == "hallucinated" and {"label Mention", "type REFERS_TO"} <= {
            f"{u['kind']} {u['name']}" for u in r.unknown
        }, (tid, r.unknown)


@pytest.mark.parametrize(("q", "verdict", "names"), BAD, ids=[f"bad{i:02d}" for i in range(len(BAD))])
def test_crafted_bad_queries_are_flagged(schema, q, verdict, names) -> None:
    r = check(q, schema)
    assert r.verdict == verdict, (q, r.to_dict())
    assert {f"{u['kind']} {u['name']}" for u in r.unknown} == names
    assert describe(r)


def test_apoc_and_drop_are_writes(schema) -> None:
    assert check("CALL apoc.periodic.iterate('a', 'b', {}) YIELD batches RETURN batches", schema).verdict == (
        "write_rejected"
    )
    assert check("DROP CONSTRAINT medigraph_entity_id", schema).writes == ["DROP"]


@pytest.mark.parametrize(
    "q",
    [
        f"{P}-[:HAS_CONDITION]->(c:Condition) RETURN c.id AS created",
        f"{P}-[:HAS_CONDITION]->(c:Condition) WITH c AS settled RETURN settled.id",
        f"{P}-[:HAS_CONDITION]->(c:Condition) WITH count(c) AS deleted_count RETURN deleted_count",
        f"{P}-[:HAS_CONDITION]->(c:Condition) RETURN c.id AS dropped, c.code AS removed, c.id AS merged",
        f"{P}-[:HAS_CONDITION]->(c:Condition) WITH c AS setting, c AS created_at RETURN setting.id",
        f"{P}-[:HAS_CONDITION]->(c:Condition) RETURN collect(c.id) AS  set",
    ],
    ids=["created", "settled", "deleted_count", "dropped-removed-merged", "setting", "as-set"],
)
def test_write_regex_word_boundary(schema, q) -> None:
    """Regression: "Write-clause regex has no trailing word boundary, so names like `created`,
    `settled` or `deleted_count` count as writes and hide hallucinations"."""
    r = check(q, schema)
    assert r.verdict == "ok" and r.writes == [], r.to_dict()


def test_write_regex_word_boundary_does_not_hide_hallucinations(schema) -> None:
    """Regression: "Write-clause regex has no trailing word boundary, so names like `created`,
    `settled` or `deleted_count` count as writes and hide hallucinations": an unknown property read
    under such an alias is reported as hallucinated, and real writes are still rejected."""
    r = check(f"{P}-[:HAS_CONDITION]->(c:Condition) RETURN c.bogus AS created", schema)
    assert r.verdict == "hallucinated" and r.writes == [] and describe(r).startswith("it uses names")
    assert check(f"{P} WITH p AS created SET p.x = 1 RETURN created.id", schema).writes == ["SET"]
    assert check(f"{P} DETACH\n  DELETE p", schema).writes == ["DELETE"]


def test_literals_and_comments_are_not_read_as_names(schema) -> None:
    q = (
        f"{P}-[:HAS_CONDITION]->(x:Condition)-[:CODED_AS {{primary: true}}]->(k:Concept)\n"
        "WHERE k.display = 'Body mass index (BMI) [Ratio]: x.dosage (Fake:Label) -[:NOPE]->'"
        " // x.bogus :Nope\n"
        '  AND k.code <> "CREATE (n:Foo {bar: 1}) SET n.x = 1" /* MERGE (m:Bad) */\n'
        f"{ANSWER}"
    )
    r = check(q, schema)
    assert r.verdict == "ok", r.to_dict()
    assert "Fake" not in r.labels and "NOPE" not in r.types
    assert strip_literals("RETURN 'it''s' AS a, \"x\\\"y\" AS b // c") == "RETURN '''' AS a, '' AS b "


def test_map_literals_and_aliases_are_skipped_not_misread(schema) -> None:
    q = (
        f"{P}-[:HAS_FINDING]->(o:Observation)\n"
        "WITH p, collect(o) AS obs\n"
        "UNWIND obs AS row\n"
        "WITH row, [v IN obs WHERE v.made_up_key > 1 | v.value] AS vals\n"
        "RETURN {code: row.another_made_up_key, unit: row.unit} AS m, row.whatever AS w, vals"
    )
    r = check(q, schema)
    assert r.verdict == "ok", r.to_dict()  # aliases (row, v) and the map literal are unknown-skip
    assert r.skipped == 5 and r.checked == 1  # only {id: $patient} in the pattern is checked
    assert 0.0 <= r.coverage < 1.0


def test_namespaced_functions_and_parameters_are_not_properties(schema) -> None:
    q = (
        f"{P}-[:HAS_ENCOUNTER]->(e:Encounter)\n"
        "WHERE e.start_ms > datetime('2020-01-01').epochMillis AND date.truncate('day', date()) IS NOT NULL\n"
        "  AND $patient IS NOT NULL\n"
        "RETURN e.id"
    )
    r = check(q, schema)
    assert r.verdict == "ok" and set(r.properties) == {"id", "start_ms"}, r.to_dict()


def test_strict_reading_checks_the_bound_label(schema) -> None:
    # unit exists on Observation, not on Condition: globally known, unknown on the bound label
    q = f"{P}-[:HAS_CONDITION]->(x:Condition) WHERE x.unit = 'mg' {ANSWER}"
    r = check(q, schema)
    assert r.verdict == "ok" and r.strict_hallucinated
    assert {u["name"] for u in r.strict_unknown} == {"Condition.unit"}
    # primary is a relationship key, not a node key
    r2 = check(f"{P}-[:HAS_CONDITION]->(x:Condition {{primary: true}}) RETURN x.id", schema)
    assert r2.verdict == "ok" and {u["name"] for u in r2.strict_unknown} == {"Condition.primary"}


def test_loader_labels_are_known(schema) -> None:
    assert check("MATCH (m:MedigraphMeta) RETURN m.graph_sha256", schema).verdict == "ok"
    assert check("MATCH (n:Entity {id: 'x'}) RETURN n.display", schema).verdict == "ok"


def test_variable_length_relationships_and_label_tests(schema) -> None:
    q = (
        f"{P}-[:PRESCRIBED]->(m)-[:REASON]->(t)-[:CODED_AS*0..1 {{primary: true}}]->(k:Concept)\n"
        "WHERE m:MedicationRequest AND NOT t:Patient\n"
        "RETURN DISTINCT k.system_uri + '|' + k.code AS answer"
    )
    r = check(q, schema)
    assert r.verdict == "ok", r.to_dict()
    assert {"MedicationRequest", "Patient", "Concept"} <= set(r.labels)
    assert set(r.types) == {"PRESCRIBED", "REASON", "CODED_AS"}
