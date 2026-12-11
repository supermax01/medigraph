"""M8 PyG export: index ranges are valid and per-type counts equal ``g.stats()``.

The ``HeteroData`` loader needs torch_geometric, which medigraph does not install, so its real test is
skipped unless you installed it yourself (the README says so). Its mapping (node counts per label, one
``edge_index`` of shape [2, E] per (src, type, dst) key) is tested in every job with stand-in ``torch``
and ``torch_geometric.data`` modules; that is not a run against the real libraries.
"""

from __future__ import annotations

import csv
import json
import re
import sys
import types

import pytest

from medigraph import cli
from medigraph.export import pyg
from medigraph.graph import Graph, Kind, Provenance
from tests.conftest import ROOT


def _node_ids(folder, label: str) -> list[str]:
    with open(folder / "nodes" / f"{label}.csv", encoding="utf-8", newline="") as f:
        return [r["id"] for r in csv.DictReader(f)]


def check_export(g: Graph, folder) -> None:
    meta = pyg.export(g, folder)
    exp = pyg.read_export(folder)
    stats = g.stats()
    assert exp["num_nodes"] == stats["nodes_by_label"] == meta["nodes"]
    assert pyg.edge_counts_by_type(exp) == stats["edges_by_type"]
    assert sum(len(src) for src, _ in exp["edge_index"].values()) == stats["edges"]
    assert meta["graph_sha256"] == g.content_sha256()
    ids = {label: _node_ids(folder, label) for label in exp["num_nodes"]}
    for label, node_ids in ids.items():
        assert node_ids == sorted(node_ids)
        assert all(g.node(i).label == label for i in node_ids)
    for ef in meta["edges"]:
        src_label, etype, dst_label = ef["src"], ef["type"], ef["dst"]
        src_idx, dst_idx = exp["edge_index"][(src_label, etype, dst_label)]
        assert len(src_idx) == len(dst_idx) == ef["rows"] > 0
        assert all(0 <= i < exp["num_nodes"][src_label] for i in src_idx)
        assert all(0 <= j < exp["num_nodes"][dst_label] for j in dst_idx)
        with open(folder / ef["file"], encoding="utf-8", newline="") as f:
            for r, i, j in zip(csv.DictReader(f), src_idx, dst_idx, strict=True):
                # the index points at the row of the node the edge names, and the edge exists
                assert ids[src_label][i] == r["src"] and ids[dst_label][j] == r["dst"]
                edge = next(e for e in g.out_edges(r["src"], etype) if e.dst == r["dst"])
                assert r["prov_kind"] == edge.provenance.kind.value
                assert r["prov_source"] == edge.provenance.source


def test_fixture_export_index_ranges_and_counts(graph: Graph, tmp_path) -> None:
    check_export(graph, tmp_path / "pyg")


def test_cohort_export_index_ranges_and_counts(cohort, tmp_path) -> None:
    """The 25-patient synthetic cohort graph: every label and edge type is a valid file name part."""
    check_export(cohort.graph, tmp_path / "pyg")


def test_node_csv_columns_and_cells(tmp_path) -> None:
    g = Graph()
    g.add_node("A/2", "Thing", flag=True, n=2, x=0.5, tags=["a", "b"])
    g.add_node("A/1", "Thing", name="first")
    g.add_edge("A/1", "LINKS", "A/2", Provenance(Kind.DERIVED, "A/1", "", "rule-1"), codes=["c"])
    pyg.export(g, tmp_path / "p")
    with open(tmp_path / "p" / "nodes" / "Thing.csv", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    assert list(rows[0]) == ["index", "id", "flag", "n", "name", "tags", "x"]
    assert rows[0]["id"] == "A/1" and rows[0]["name"] == "first" and rows[0]["flag"] == ""
    assert rows[1] == {"index": "1", "id": "A/2", "flag": "true", "n": "2", "name": "", "tags": '["a","b"]',
                       "x": "0.5"}  # fmt: skip
    with open(tmp_path / "p" / "edges" / "Thing__LINKS__Thing.csv", encoding="utf-8", newline="") as f:
        (edge,) = csv.DictReader(f)
    assert edge["prov_rule"] == "rule-1" and json.loads(edge["props"]) == {"codes": ["c"]}


def test_node_props_named_index_or_id_get_prop_columns(tmp_path) -> None:
    """Finding: "PyG node CSV gets duplicate `index`/`id` columns when a node has a property with that
    name, and read_export then breaks". Such properties (and any starting with ``prop_``) are written as
    ``prop_<key>``, so every column name is unique and the export reads back."""
    g = Graph()
    g.add_node("a", "Drug", name="x")
    g.add_node("b", "Drug", index=7)  # the reproduced case
    c = g.add_node("c", "Drug")
    c.props["id"] = "other"  # add_node's own argument is called id, so set it directly
    g.add_node("d", "Drug", prop_index="p")  # would clash with the renamed "index" otherwise
    g.add_edge("a", "LINKS", "b", Provenance(Kind.ASSERTED, "a"))
    folder = tmp_path / "p"
    pyg.export(g, folder)
    with open(folder / "nodes" / "Drug.csv", encoding="utf-8", newline="") as f:
        header = next(csv.reader(f))
    assert header == ["index", "id", "prop_id", "prop_index", "name", "prop_prop_index"]
    assert len(set(header)) == len(header)
    with open(folder / "nodes" / "Drug.csv", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    assert [(r["index"], r["id"]) for r in rows] == [("0", "a"), ("1", "b"), ("2", "c"), ("3", "d")]
    assert (rows[1]["prop_index"], rows[2]["prop_id"], rows[3]["prop_prop_index"]) == ("7", "other", "p")
    assert pyg.read_export(folder)["num_nodes"] == {"Drug": 4}
    check_export(g, tmp_path / "checked")
    assert [pyg.prop_column(k) for k in ("index", "id", "prop_x", "name")] == [
        "prop_index", "prop_id", "prop_prop_x", "name"
    ]  # fmt: skip


def test_cohort_file_counts_match_docs(cohort, tmp_path) -> None:
    """Finding: "Cohort export numbers in README/PLAN/exports.md are not pinned by any test". The node
    and edge file counts the docs give for the cohort graph are the ones the export writes."""
    meta = pyg.export(cohort.graph, tmp_path / "pyg")
    counts = (len(meta["nodes"]), len(meta["edges"]))
    for path in (ROOT / "README.md", ROOT / "docs" / "exports.md"):
        text = " ".join(path.read_text(encoding="utf-8").split())
        pattern = r"(\d+) node files(?:,| and) (\d+) edge files"
        found = {(int(n), int(e)) for n, e in re.findall(pattern, text)}
        assert found == {counts}, (path, found, counts)


def test_refuses_a_folder_with_other_files(graph: Graph, tmp_path) -> None:
    (tmp_path / "old.txt").write_text("x")
    with pytest.raises(pyg.PyGExportError, match="not empty"):
        pyg.export(graph, tmp_path)
    assert (tmp_path / "old.txt").read_text() == "x"


def test_replaces_an_earlier_export_only(graph: Graph, tmp_path) -> None:
    folder = tmp_path / "pyg"
    pyg.export(graph, folder)
    (folder / "nodes" / "Stale.csv").write_text("index,id\n")  # from a graph with another label
    pyg.export(graph, folder)  # rerunning over an earlier export replaces it
    assert not (folder / "nodes" / "Stale.csv").exists()
    check = pyg.read_export(folder)
    assert check["num_nodes"] == graph.stats()["nodes_by_label"]
    (folder / "notes.md").write_text("mine")  # anything else in the folder: refused, nothing deleted
    with pytest.raises(pyg.PyGExportError, match="not empty"):
        pyg.export(graph, folder)
    assert (folder / "notes.md").read_text() == "mine" and (folder / "meta.json").is_file()


@pytest.mark.parametrize("label,etype", [("Bad Label", "T"), ("Good", "BAD__TYPE"), ("../x", "T")])
def test_refuses_names_that_cannot_be_file_names(tmp_path, label: str, etype: str) -> None:
    g = Graph()
    g.add_node("a", label)
    g.add_edge("a", etype, "a", Provenance(Kind.ASSERTED, "a"))
    with pytest.raises(pyg.PyGExportError):
        pyg.export(g, tmp_path / "p")


def test_cli_export_pyg(graph: Graph, tmp_path, capsys) -> None:
    src = tmp_path / "g.json"
    graph.write_json(src)
    assert cli.main(["export", "pyg", str(src), "-o", str(tmp_path / "pyg")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["nodes"] == graph.stats()["nodes"] and out["edges"] == graph.stats()["edges"]
    assert cli.main(["export", "pyg", str(src), "-o", str(tmp_path / "pyg")]) == 0  # replaces its own export
    assert cli.main(["export", "pyg", str(src), "-o", str(tmp_path)]) == 2  # g.json is not an export file


def test_load_heterodata(graph: Graph, tmp_path) -> None:
    """Skipped unless torch_geometric is installed (medigraph does not install torch)."""
    pytest.importorskip("torch_geometric", reason="torch_geometric is not installed (not a dependency)")
    pyg.export(graph, tmp_path / "pyg")
    data = pyg.load_heterodata(tmp_path / "pyg")
    stats = graph.stats()
    for label, n in stats["nodes_by_label"].items():
        assert data[label].num_nodes == n
    assert sum(data[k].edge_index.shape[1] for k in data.edge_types) == stats["edges"]


class _Tensor(list):
    """Stand-in for ``torch.Tensor``: the nested list, its dtype and shape."""

    def __init__(self, data, dtype) -> None:
        super().__init__(data)
        self.dtype = dtype
        self.shape = (len(data), len(data[0]) if data else 0)


class _HeteroData:
    """Stand-in for ``torch_geometric.data.HeteroData``: one attribute store per node label or edge key."""

    def __init__(self) -> None:
        self._stores: dict = {}

    def __getitem__(self, key):
        return self._stores.setdefault(key, types.SimpleNamespace())

    @property
    def node_types(self) -> list[str]:
        return [k for k in self._stores if isinstance(k, str)]

    @property
    def edge_types(self) -> list[tuple[str, str, str]]:
        return [k for k in self._stores if isinstance(k, tuple)]


def _stub_torch(monkeypatch) -> None:
    torch = types.ModuleType("torch")
    torch.long = "torch.long"
    torch.tensor = lambda data, dtype=None: _Tensor(data, dtype)
    tg = types.ModuleType("torch_geometric")
    tg_data = types.ModuleType("torch_geometric.data")
    tg_data.HeteroData = _HeteroData
    tg.data = tg_data
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setitem(sys.modules, "torch_geometric", tg)
    monkeypatch.setitem(sys.modules, "torch_geometric.data", tg_data)


def test_audit_load_heterodata_with_stub_modules(graph: Graph, tmp_path, monkeypatch) -> None:
    """Gemini audit 4.4: Unexecuted optional paths in CI (`load_heterodata` and Synthea jar vocab check).

    ``load_heterodata`` had never run (its test needs torch_geometric, not a dependency). With stand-in
    ``torch`` and ``torch_geometric.data`` modules its mapping runs in every job: a node count per label,
    one ``edge_index`` of shape [2, E] and dtype long per (src, type, dst) key, the CSV's indexes in
    order; and without torch it raises ImportError with the install hint."""
    out = tmp_path / "pyg"
    pyg.export(graph, out)
    exp = pyg.read_export(out)
    stats = graph.stats()
    _stub_torch(monkeypatch)
    data = pyg.load_heterodata(out)
    assert {label: data[label].num_nodes for label in data.node_types} == stats["nodes_by_label"]
    assert set(data.edge_types) == set(exp["edge_index"])
    assert sum(data[k].edge_index.shape[1] for k in data.edge_types) == stats["edges"]
    for key, (src, dst) in exp["edge_index"].items():
        ei = data[key].edge_index
        assert ei.dtype == "torch.long" and ei.shape == (2, len(src)) and list(ei) == [src, dst], key
    meta = json.loads((out / "meta.json").read_text(encoding="utf-8"))
    ef = meta["edges"][0]
    with open(out / ef["file"], encoding="utf-8", newline="") as f:
        first = next(csv.DictReader(f))
    ei = data[(ef["src"], ef["type"], ef["dst"])].edge_index
    assert (ei[0][0], ei[1][0]) == (int(first["src_index"]), int(first["dst_index"]))

    monkeypatch.setitem(sys.modules, "torch", None)  # import torch now raises ImportError
    with pytest.raises(ImportError, match="install them yourself"):
        pyg.load_heterodata(out)
