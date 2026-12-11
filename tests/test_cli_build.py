"""`medigraph build` on folders: .json.gz, a manifest that is not a Bundle, and a nested notes folder."""

from __future__ import annotations

import base64
import gzip
import json

from medigraph import cli
from medigraph.graph import Graph, Kind, Provenance
from tests.conftest import FIX, PAT

NOTE_TAG = "https://medigraph.dev/fhir/tag|injected-note"


def _cohort_dir(tmp_path):
    d = tmp_path / "cohort"
    d.mkdir()
    (d / "MANIFEST.json").write_text(json.dumps({"synthetic": True, "files": {}}))
    for name in ("patient_small", "practitioners_small"):
        (d / f"{name}.json.gz").write_bytes(gzip.compress((FIX / f"{name}.json").read_bytes(), mtime=0))
    (d / "README.md").write_text("synthetic\n")  # neither .json nor .json.gz: never read
    notes = d / "notes"
    notes.mkdir()
    system, code = NOTE_TAG.split("|")
    note = {
        "resourceType": "DocumentReference",
        "id": "injected-1",
        "meta": {"tag": [{"system": system, "code": code}]},
        "description": "injected synthetic note",
        "status": "current",
        "subject": {"reference": PAT},
        "content": [
            {"attachment": {"contentType": "text/plain", "data": base64.b64encode(b"no fever").decode()}}
        ],
    }
    (notes / "notes.json").write_text(
        json.dumps({"resourceType": "Bundle", "type": "collection", "entry": [{"resource": note}]})
    )
    return d, notes


def test_cli_build_dir(tmp_path, capsys) -> None:
    d, notes = _cohort_dir(tmp_path)
    out = tmp_path / "with-notes.json"
    assert cli.main(["build", str(d), str(notes), "-o", str(out)]) == 0
    captured = capsys.readouterr()
    summary = json.loads(captured.out)
    assert summary["bundles"] == 3
    assert summary["skipped_non_bundle_files"] == 1
    assert "MANIFEST.json" in captured.err and "not a FHIR Bundle" in captured.err
    # the fixture's one deliberate dangling urn:uuid reference, and nothing else
    assert summary["build"]["unresolved_references"] == {"Unknown": 1}
    g = Graph.read_json(out)
    note = g.node("DocumentReference/injected-1")
    assert note.props["tags"] == [NOTE_TAG]
    assert note.props["description"] == "injected synthetic note"
    assert g.has_edge(PAT, "HAS_NOTE", note.id)
    # Practitioner references in the gzipped patient bundle resolve to the gzipped provider bundle.
    assert g.has_edge("Encounter/00000000-0000-4000-8000-000000000010", "PERFORMED_BY",
                      "Practitioner/00000000-0000-4000-8000-000000000900")  # fmt: skip


def test_cli_build_dir_is_not_recursive(tmp_path, capsys) -> None:
    d, _ = _cohort_dir(tmp_path)
    out = tmp_path / "no-notes.json"
    assert cli.main(["build", str(d), "-o", str(out)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["bundles"] == 2
    assert "DocumentReference/injected-1" not in Graph.read_json(out)


def test_cli_build_named_non_bundle_file_is_an_error(tmp_path, capsys) -> None:
    d, _ = _cohort_dir(tmp_path)
    assert cli.main(["build", str(d / "MANIFEST.json"), "-o", str(tmp_path / "x.json")]) == 2
    assert "expected a FHIR Bundle" in capsys.readouterr().err


def test_write_json_is_compact(tmp_path) -> None:
    g = Graph()
    g.add_node("a", "X", name="é")
    g.add_node("b", "X")
    g.add_edge("a", "R", "b", Provenance(Kind.ASSERTED, "a", "X.r"))
    p = tmp_path / "g.json"
    g.write_json(p)
    text = p.read_text()
    assert "\n" not in text.rstrip("\n") and ": " not in text and ", " not in text
    assert Graph.read_json(p).to_dict() == g.to_dict()


def test_remove_edges_at_a_node_only_scans_its_edges() -> None:
    g = Graph()
    for n in ("a", "b", "c"):
        g.add_node(n, "X")
    prov = Provenance(Kind.ASSERTED, "a", "p")
    g.add_edge("a", "R", "b", prov)
    g.add_edge("c", "R", "a", prov)
    g.add_edge("a", "R", "a", prov)  # a self-loop is seen once
    g.add_edge("b", "R", "c", prov)
    seen = []

    def pred(e):
        seen.append(e.key)
        return True

    assert g.remove_edges(pred, at="a") == 3
    assert sorted(seen) == [("a", "R", "a"), ("a", "R", "b"), ("c", "R", "a")]
    assert [e.key for e in g.edges] == [("b", "R", "c")]
    assert g.out_edges("a") == [] and g.in_edges("a") == []
    assert [e.key for e in g.out_edges("b")] == [("b", "R", "c")]


def test_adjacency_keeps_insertion_order_after_removal() -> None:
    g = Graph()
    for n in "pxyz":
        g.add_node(n, "X")
    prov = Provenance(Kind.ASSERTED, "p", "p")
    for n in "xyz":
        g.add_edge("p", "R", n, prov)
    g.remove_edge("p", "R", "y")
    g.add_edge("p", "R", "y", prov)
    assert [e.dst for e in g.out_edges("p")] == ["x", "z", "y"]
