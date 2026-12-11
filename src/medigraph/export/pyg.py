"""A GNN-ready export: CSV files PyTorch Geometric's ``HeteroData`` can be built from (stdlib only).

Layout of the output folder:

- ``nodes/<Label>.csv``: one row per node of that label, sorted by id. Columns ``index`` (the row
  number, 0-based, which is the node's index within its type), ``id``, then every property key the
  label has, sorted (lists and dicts as JSON text, booleans as ``true`` / ``false``, missing as empty).
  A property named ``index`` or ``id``, or starting with ``prop_``, gets the column ``prop_<key>``
  (:func:`prop_column`), so no column name repeats.
- ``edges/<Src>__<TYPE>__<Dst>.csv``: one file per (source label, edge type, target label), rows
  sorted by (src, dst). Columns ``src_index`` and ``dst_index`` (indexes into the two node files),
  ``src``, ``dst``, the provenance ``prov_kind``, ``prov_source``, ``prov_path``, ``prov_rule``, and
  ``props`` (the edge properties as JSON, empty when there are none).
- ``meta.json``: the graph's ``graph_sha256`` and schema version, node counts per label, and each edge
  file with its triple of names and row count.

:func:`load_heterodata` builds ``torch_geometric.data.HeteroData`` from the folder (``num_nodes`` per
node type, ``edge_index`` per edge type, no features). It imports torch and torch_geometric only when
called; neither is a dependency of medigraph, and the test of it is skipped where they are missing.
"""

from __future__ import annotations

import csv
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from ..graph import Edge, Graph

FORMAT = "medigraph-pyg-csv/1"
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*\Z")
NODE_COLUMNS = ("index", "id")
EDGE_COLUMNS = (
    "src_index", "dst_index", "src", "dst", "prov_kind", "prov_source", "prov_path", "prov_rule", "props"
)  # fmt: skip


class PyGExportError(ValueError):
    pass


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, str)):
        return str(value) if not isinstance(value, float) else repr(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def prop_column(key: str) -> str:
    """The node-file column a property is written under: ``prop_<key>`` for ``index``, ``id`` and any
    key starting with ``prop_`` (so the mapping stays one-to-one), the key itself otherwise."""
    return f"prop_{key}" if key in NODE_COLUMNS or key.startswith("prop_") else key


def _check_name(kind: str, name: str) -> None:
    if not _NAME.match(name) or "__" in name:
        raise PyGExportError(f"{kind} {name!r} cannot be a file name part (letters, digits, single _)")


def edge_file_name(src_label: str, etype: str, dst_label: str) -> str:
    return f"{src_label}__{etype}__{dst_label}.csv"


def _earlier_export(out: Path) -> bool:
    """Whether ``out`` holds only an earlier export of this format (meta.json, nodes/*.csv, edges/*.csv)."""
    try:
        meta = json.loads((out / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(meta, dict) or meta.get("format") != FORMAT:
        return False
    for entry in out.iterdir():
        if entry.name == "meta.json" and entry.is_file():
            continue
        if entry.name not in ("nodes", "edges") or not entry.is_dir() or entry.is_symlink():
            return False
        if any(not (f.is_file() and f.suffix == ".csv") or f.is_symlink() for f in entry.iterdir()):
            return False
    return True


def export(g: Graph, out_dir: str | Path) -> dict[str, Any]:
    """Write the folder; returns what ``meta.json`` holds.

    The folder must be new, empty, or hold only an earlier export of this format (which is replaced);
    a folder with anything else in it is refused.
    """
    out = Path(out_dir)
    replace = out.exists() and any(out.iterdir())
    if replace and not _earlier_export(out):
        raise PyGExportError(f"{out} is not empty and is not an earlier PyG export; give another folder")
    # Check every label, edge type and edge endpoint before an earlier export is deleted, so a graph
    # that cannot be exported leaves the earlier export as it was.
    by_label: dict[str, list[str]] = defaultdict(list)
    for n in g.nodes:
        by_label[n.label].append(n.id)
    index: dict[str, int] = {}
    for label, ids in by_label.items():
        _check_name("label", label)
        ids.sort()
        for i, nid in enumerate(ids):
            index[nid] = i
    groups: dict[tuple[str, str, str], list[Edge]] = defaultdict(list)
    for e in g.edges:
        _check_name("edge type", e.type)
        groups[(g.node(e.src).label, e.type, g.node(e.dst).label)].append(e)

    if replace:
        for sub in ("nodes", "edges"):
            for f in (out / sub).glob("*.csv") if (out / sub).is_dir() else ():
                f.unlink()
        (out / "meta.json").unlink()
    (out / "nodes").mkdir(parents=True, exist_ok=True)
    (out / "edges").mkdir(parents=True, exist_ok=True)
    for label in sorted(by_label):
        nodes = [g.node(nid) for nid in by_label[label]]
        keys = sorted({k for n in nodes for k, v in n.props.items() if v is not None})
        with open(out / "nodes" / f"{label}.csv", "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow([*NODE_COLUMNS, *(prop_column(k) for k in keys)])
            for i, n in enumerate(nodes):
                w.writerow([i, n.id, *(_cell(n.props.get(k)) for k in keys)])
    edge_files = []
    for (src_label, etype, dst_label), edges in sorted(groups.items()):
        name = edge_file_name(src_label, etype, dst_label)
        edges.sort(key=lambda e: (e.src, e.dst))
        with open(out / "edges" / name, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow(EDGE_COLUMNS)
            for e in edges:
                p = e.provenance
                w.writerow([index[e.src], index[e.dst], e.src, e.dst, p.kind.value, p.source, p.path,
                            p.rule, _cell(e.props) if e.props else ""])  # fmt: skip
        edge_files.append(
            {"file": f"edges/{name}", "src": src_label, "type": etype, "dst": dst_label, "rows": len(edges)}
        )
    meta = {
        "format": FORMAT,
        "graph_sha256": g.content_sha256(),
        "schema_version": g.meta.get("schema_version"),
        "nodes": {label: len(by_label[label]) for label in sorted(by_label)},
        "edges": edge_files,
        "index": "a node's index is its row in nodes/<Label>.csv; rows are sorted by id",
    }
    (out / "meta.json").write_text(json.dumps(meta, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return meta


def read_export(out_dir: str | Path) -> dict[str, Any]:
    """Read the folder back without torch: ``{"meta", "num_nodes": {label: n},
    "edge_index": {(src, type, dst): ([src indexes], [dst indexes])}}``."""
    out = Path(out_dir)
    meta = json.loads((out / "meta.json").read_text(encoding="utf-8"))
    num_nodes: dict[str, int] = {}
    for label in meta["nodes"]:
        with open(out / "nodes" / f"{label}.csv", encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        if [int(r["index"]) for r in rows] != list(range(len(rows))):
            raise PyGExportError(f"nodes/{label}.csv: index is not 0..{len(rows) - 1} in order")
        num_nodes[label] = len(rows)
    edge_index: dict[tuple[str, str, str], tuple[list[int], list[int]]] = {}
    for ef in meta["edges"]:
        with open(out / ef["file"], encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        edge_index[(ef["src"], ef["type"], ef["dst"])] = (
            [int(r["src_index"]) for r in rows],
            [int(r["dst_index"]) for r in rows],
        )
    return {"meta": meta, "num_nodes": num_nodes, "edge_index": edge_index}


def edge_counts_by_type(export: dict[str, Any]) -> dict[str, int]:
    """Edges per type, summed over (src, dst) label pairs, from :func:`read_export`'s result."""
    counts: Counter[str] = Counter()
    for (_, etype, _), (src, _) in export["edge_index"].items():
        counts[etype] += len(src)
    return dict(sorted(counts.items()))


def load_heterodata(out_dir: str | Path):  # pragma: no cover - needs torch_geometric, not a dependency
    """``torch_geometric.data.HeteroData`` from the folder: ``num_nodes`` per node type and a
    ``edge_index`` (``torch.long``, shape [2, E]) per edge type. No node or edge features."""
    try:
        import torch
        from torch_geometric.data import HeteroData
    except ImportError as exc:
        raise ImportError(
            "load_heterodata needs torch and torch_geometric, which medigraph does not install; "
            "install them yourself (see https://pytorch-geometric.readthedocs.io)"
        ) from exc
    exp = read_export(out_dir)
    data = HeteroData()
    for label, n in exp["num_nodes"].items():
        data[label].num_nodes = n
    for key, (src, dst) in exp["edge_index"].items():
        data[key].edge_index = torch.tensor([src, dst], dtype=torch.long)
    return data
