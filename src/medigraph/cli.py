"""medigraph command line."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from . import __version__
from .fhir import DEFAULT_EXCLUDE, build_graph, load_bundles
from .graph import Graph, GraphError
from .query import events, explain, patients, series, started_after, timeline
from .temporal import add_time_edges


def _print(obj: object) -> None:
    print(json.dumps(obj, indent=2, default=str))


def cmd_build(args: argparse.Namespace) -> int:
    paths: list[Path] = []
    for p in args.inputs:
        path = Path(p)
        paths.extend(sorted(path.glob("*.json")) if path.is_dir() else [path])
    exclude = frozenset() if args.include_billing else DEFAULT_EXCLUDE
    g, report = build_graph(load_bundles(paths), exclude=exclude)
    if not args.no_time:
        g.meta["time_edges"] = add_time_edges(g)
    g.write_json(args.output)
    summary = {"output": str(args.output), **g.stats(), "build": report.to_dict()}
    _print(summary)
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    _print(Graph.read_json(args.graph).stats())
    return 0


def _patient(g: Graph, given: str | None) -> str:
    ids = patients(g)
    if given:
        pid = given if "/" in given else f"Patient/{given}"
        node = g.get(pid)
        if node is None or node.label != "Patient":
            raise SystemExit(f"no patient {pid}; graph has {len(ids)} patient(s)")
        return pid
    if len(ids) != 1:
        raise SystemExit(f"graph has {len(ids)} patients; pass --patient")
    return ids[0]


def cmd_query(args: argparse.Namespace) -> int:
    g = Graph.read_json(args.graph)
    if args.what == "explain":  # needs no patient
        if not args.anchor:
            raise SystemExit("explain needs --anchor <node id>")
        _print(explain(g, args.anchor))
        return 0
    pid = _patient(g, args.patient)
    if args.what == "timeline":
        rows = timeline(g, pid)
    elif args.what == "events":
        rows = events(g, pid, label=args.label, code=args.code, after=args.after, before=args.before)
    elif args.what == "series":
        if not args.code:
            raise SystemExit("series needs --code, e.g. --code 'Concept/LOINC|2160-0'")
        rows = series(g, pid, args.code)
    elif args.what == "after":
        if not args.anchor:
            raise SystemExit("after needs --anchor <node id>")
        rows = started_after(g, pid, args.anchor, label=args.label or "MedicationRequest")
    else:  # pragma: no cover - argparse restricts choices
        raise SystemExit(f"unknown query {args.what}")
    _print([r.to_dict() for r in rows])
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="medigraph", description=__doc__)
    p.add_argument("--version", action="version", version=f"medigraph {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    b = sub.add_parser("build", help="build a graph from FHIR R4 bundle files or folders")
    b.add_argument("inputs", nargs="+", help="bundle .json files, or folders of them")
    b.add_argument("-o", "--output", type=Path, default=Path("out/graph.json"))
    b.add_argument("--no-time", action="store_true", help="skip PRECEDES / NEXT_IN_SERIES edges")
    b.add_argument("--include-billing", action="store_true", help="keep Claim / ExplanationOfBenefit")
    b.set_defaults(func=cmd_build)

    s = sub.add_parser("stats", help="node and edge counts for a built graph")
    s.add_argument("graph", type=Path)
    s.set_defaults(func=cmd_stats)

    q = sub.add_parser("query", help="run a built-in traversal")
    q.add_argument("graph", type=Path)
    q.add_argument("what", choices=["timeline", "events", "series", "after", "explain"])
    q.add_argument("--patient")
    q.add_argument("--label")
    q.add_argument("--code", help="concept id, e.g. 'Concept/LOINC|2160-0'")
    q.add_argument("--after")
    q.add_argument("--before")
    q.add_argument("--anchor", help="node id, e.g. Condition/abc")
    q.set_defaults(func=cmd_query)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except (GraphError, ValueError, FileNotFoundError) as exc:
        print(f"medigraph: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
