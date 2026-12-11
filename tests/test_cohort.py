"""The committed 25-patient Synthea cohort builds cleanly. All of it is synthetic; not real people."""

from __future__ import annotations

import gzip
import hashlib
import json
import tomllib
from collections import Counter
from datetime import UTC, datetime

from medigraph.cli import collect_bundles
from medigraph.cohort_stats import build_cohort, render
from medigraph.fhir import US_CORE_CAREPLAN_CATEGORY
from medigraph.graph import Kind
from medigraph.query import patients
from medigraph.temporal import patient_of
from medigraph.timeutil import parse
from tests.conftest import COHORT_DIR, COHORT_TOML, MANIFEST, STATS_MD, load_make_cohort

# Unresolved references the cohort is allowed to have: reference shape -> reason. Empty on purpose.
UNRESOLVED_ALLOWED: dict[str, str] = {}


def _resources(bundles):
    for b in bundles:
        for e in b.get("entry", []):
            yield e["resource"]


def test_25_resolved_patients(cohort) -> None:
    assert len(patients(cohort.graph)) == 25
    assert cohort.report.resources_seen["Patient"] == 25


def test_no_entries_without_resource(cohort) -> None:
    assert cohort.report.entries_without_resource == 0


def test_no_unresolved_references(cohort) -> None:
    stubs = Counter(n.props.get("reference", "?") for n in cohort.graph.nodes if n.props.get("unresolved"))
    assert set(stubs) <= set(UNRESOLVED_ALLOWED), stubs
    assert dict(cohort.report.unresolved_references) == {}
    assert dict(cohort.report.references_to_excluded) == {}


def test_every_raw_reference_reaches_an_entry(cohort_stats) -> None:
    """Checks the pruned provider bundles too, including fields the converter does not link."""
    assert sum(cohort_stats["ref_fields"].values()) > 50_000
    assert dict(cohort_stats["dangling"]) == {}


def test_every_edge_has_provenance(cohort) -> None:
    g = cohort.graph
    for e in g.edges:
        assert isinstance(e.provenance.kind, Kind), e
        assert e.provenance.source, e
        if e.provenance.kind is Kind.ASSERTED:
            assert e.provenance.source in g, e
            assert e.provenance.path, e
        if e.provenance.kind is Kind.DERIVED:
            assert e.provenance.rule, e


def test_each_patient_has_both_time_chains(cohort) -> None:
    g = cohort.graph
    chains: dict[str, Counter[str | None]] = {"PRECEDES": Counter(), "NEXT_IN_SERIES": Counter()}
    for e in g.edges:
        if e.type in chains:
            chains[e.type][patient_of(g, g.node(e.src))] += 1
    for pid in patients(g):
        assert chains["PRECEDES"][pid] >= 1, pid
        assert chains["NEXT_IN_SERIES"][pid] >= 1, pid
    assert None not in chains["PRECEDES"] and None not in chains["NEXT_IN_SERIES"]


def test_second_build_is_equal(cohort) -> None:
    bundles, _ = collect_bundles([COHORT_DIR])  # read from disk again
    assert build_cohort(bundles).graph.to_dict() == cohort.graph.to_dict()


def test_times_are_start_ms_ready(cohort) -> None:
    """Every node time parses to a UTC instant, so the Neo4j loader can add start_ms / end_ms."""
    dated = 0
    for n in cohort.graph.nodes:
        for key in ("effective_start", "effective_end"):
            if n.props.get(key):
                t = parse(n.props[key])
                assert t is not None and t.tzinfo is not None, (n.id, key, n.props[key])
                assert abs(int(t.timestamp() * 1000)) < 2**53  # fits a Neo4j / JSON integer exactly
                dated += 1
    assert dated > 20_000
    # partial dates take their earliest instant; a missing offset is read as UTC
    assert parse("2020") == datetime(2020, 1, 1, tzinfo=UTC)
    assert parse("2020-03") == datetime(2020, 3, 1, tzinfo=UTC)
    assert parse("2020-03-04") == datetime(2020, 3, 4, tzinfo=UTC)
    assert parse("2020-03-04T10:00:00-04:00") == datetime(2020, 3, 4, 14, tzinfo=UTC)


def test_no_resource_type_dropped_silently(cohort) -> None:
    r = cohort.report
    lifted = {n.props["resource_type"] for n in cohort.graph.nodes if n.props.get("resource_type")}
    assert set(r.resources_seen) == lifted | set(r.resources_skipped) | {"Medication"}
    in_bundles = {res["resourceType"] for res in _resources(cohort.bundles)}
    assert in_bundles == set(r.resources_seen)


def test_synthea_notes_are_decoded_once(cohort) -> None:
    n_docs = cohort.report.resources_seen["DocumentReference"]
    assert n_docs > 0
    assert cohort.report.notes_decoded == n_docs
    assert cohort.report.notes_undecodable == 0
    assert all(n.props.get("text") for n in cohort.graph.nodes_by_label("Note"))


def test_bundles_are_slimmed(cohort) -> None:
    types = Counter(r["resourceType"] for r in _resources(cohort.bundles))
    assert not {"Claim", "ExplanationOfBenefit", "Provenance"} & set(types)
    assert not any(
        r.get("presentedForm") for r in _resources(cohort.bundles) if r["resourceType"] == "DiagnosticReport"
    )


def test_careplans_bind_their_plan_code_not_the_us_core_category(cohort) -> None:
    g = cohort.graph
    plans = list(g.nodes_by_label("CarePlan"))
    assert plans
    for n in plans:
        assert n.props.get("display"), n.id
        assert n.props.get("category") == "assess-plan", n.id
        systems = {g.node(e.dst).props["system_uri"] for e in g.out_edges(n.id, "CODED_AS")}
        assert systems and US_CORE_CAREPLAN_CATEGORY not in systems, n.id


def test_observation_and_condition_categories(cohort) -> None:
    g = cohort.graph
    assert all(n.props.get("category") for n in g.nodes_by_label("Condition"))
    assert all(n.props.get("category") for n in g.nodes_by_label("Observation"))
    cats = Counter(n.props["category"] for n in g.nodes_by_label("Observation"))
    assert cats["laboratory"] > 0 and cats["vital-signs"] > 0


# ---- manifest -------------------------------------------------------------------------------------
def test_manifest_hashes() -> None:
    """D8: the manifest holds sha256 of the decompressed canonical JSON; gz bytes are never compared."""
    mc = load_make_cohort()
    m = json.loads(MANIFEST.read_text())
    assert sorted(p.name for p in COHORT_DIR.glob("*.json.gz")) == sorted(m["files"])
    for name, info in m["files"].items():
        raw = gzip.decompress((COHORT_DIR / name).read_bytes())
        assert hashlib.sha256(raw).hexdigest() == info["sha256"], name
        assert len(raw) == info["bytes_canonical"], name
        bundle = json.loads(raw)
        assert mc.canonical_bytes(bundle) == raw, f"{name} is not canonical JSON"
        counts = Counter(e["resource"]["resourceType"] for e in bundle["entry"])
        assert dict(sorted(counts.items())) == info["resources"], name


def test_manifest_matches_cohort_toml() -> None:
    m = json.loads(MANIFEST.read_text())
    with open(COHORT_TOML, "rb") as f:
        cfg = tomllib.load(f)
    g, sel, syn = cfg["generate"], cfg["select"], cfg["synthea"]
    assert m["synthetic"] is True and m["data_label"] == "synthetic"
    assert m["generator"]["jar_sha256"] == syn["jar_sha256"]
    assert m["generator"]["version"] == syn["version"]
    assert m["seeds"] == {
        "synthea": g["seed"],
        "synthea_clinician": g["clinician_seed"],
        **cfg["seeds"],
    }
    assert m["dates"] == {"reference": g["reference_date"], "end": g["end_date"]}
    for k, v in sel.items():
        assert m["selection"][k] == v, k
    for flag in ("-s", "-cs", "-r", "-e", "-p", "-a"):
        assert flag in m["command"]
    assert m["command"][-1] == g["state"]
    kept = [r["patient_id"] for r in m["selection"]["candidates"] if r["kept"]]
    patient_files = [n for n, f in m["files"].items() if f["kind"] == "patient"]
    assert len(kept) == sel["patients"] == len(patient_files)
    assert sorted(f"{p}.json.gz" for p in kept) == sorted(patient_files)
    assert kept == sorted(kept)
    candidates = sorted(m["selection"]["candidates"], key=lambda r: r["patient_id"])
    first_ok = [
        r["patient_id"]
        for r in candidates
        if r["alive"]
        and r["encounters"] >= sel["min_encounters"]
        and r["conditions"] >= sel["min_conditions"]
        and r["medication_requests"] >= sel["min_medication_requests"]
        and r["resources"] <= sel["max_resources"]
    ][: sel["patients"]]
    assert first_ok == kept, "D3: the first passing patients in Patient.id order"


# ---- stats report ---------------------------------------------------------------------------------
def test_cohort_stats_fresh(cohort_stats) -> None:
    text = render(cohort_stats, source="data/cohort")
    assert STATS_MD.read_text(encoding="utf-8") == text, (
        "docs/cohort-stats.md is stale; regenerate it with "
        "`uv run medigraph cohort-stats data/cohort -o docs/cohort-stats.md`"
    )
