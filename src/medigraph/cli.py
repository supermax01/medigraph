"""medigraph command line."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from . import __version__
from .cohort_stats import DEFAULT_AS_OF, build_cohort, cohort_stats_markdown
from .fhir import DEFAULT_EXCLUDE, build_graph, is_bundle, load_bundles, read_json_file
from .graph import Graph, GraphError
from .neo4j_io import PASSWORD_ENV, Neo4jIOError
from .query import events, explain, patients, series, started_after, timeline
from .temporal import add_time_edges


def _print(obj: object) -> None:
    print(json.dumps(obj, indent=2, default=str))


BUNDLE_SUFFIXES = (".json", ".json.gz")


def collect_bundles(inputs: Sequence[str | Path]) -> tuple[list[dict], list[str]]:
    """Bundles from files and folders, in the order given (folder contents sorted by name).

    A folder is read non-recursively: ``*.json`` and ``*.json.gz``. A file in a folder that parses
    but is not a FHIR Bundle (a manifest, say) is skipped and returned in the second list; a file
    named explicitly must be a Bundle.
    """
    bundles: list[dict] = []
    skipped: list[str] = []
    for p in inputs:
        path = Path(p)
        if not path.is_dir():
            bundles.extend(load_bundles([path]))
            continue
        for f in sorted(x for x in path.iterdir() if x.is_file() and x.name.endswith(BUNDLE_SUFFIXES)):
            data = read_json_file(f)
            if is_bundle(data):
                bundles.append(data)
            else:
                skipped.append(str(f))
    return bundles, skipped


def cmd_build(args: argparse.Namespace) -> int:
    bundles, skipped = collect_bundles(args.inputs)
    for f in skipped:
        print(f"medigraph: warning: skipped {f}: not a FHIR Bundle", file=sys.stderr)
    exclude = frozenset() if args.include_billing else DEFAULT_EXCLUDE
    g, report = build_graph(bundles, exclude=exclude)
    if not args.no_time:
        g.meta["time_edges"] = add_time_edges(g)
    g.write_json(args.output)
    summary = {
        "output": str(args.output),
        "bundles": len(bundles),
        "skipped_non_bundle_files": len(skipped),
        **g.stats(),
        "build": report.to_dict(),
    }
    _print(summary)
    return 0


def cmd_cohort_stats(args: argparse.Namespace) -> int:
    bundles, skipped = collect_bundles(args.inputs)
    for f in skipped:
        print(f"medigraph: warning: skipped {f}: not a FHIR Bundle", file=sys.stderr)
    text = cohort_stats_markdown(build_cohort(bundles), source=" ".join(args.inputs), as_of=args.as_of)
    if args.output is None:
        print(text, end="")
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
        print(f"wrote {args.output}", file=sys.stderr)
    return 0


def _write_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")


def structural_results(cohort: Sequence[str | Path], graph: Graph | None = None) -> dict:
    """What ``medigraph eval structural`` writes: gold from the raw bundles vs the graph.

    Without ``graph``, the graph is built from the same inputs with ``medigraph build`` defaults.
    """
    from .eval.metrics import structural_metrics
    from .gold.facts import gold_facts
    from .gold.raw import read_inputs

    raw, skipped = read_inputs(cohort)
    if graph is None:
        bundles, _ = collect_bundles(cohort)
        graph, _ = build_graph(bundles)
        graph.meta["time_edges"] = add_time_edges(graph)
    inputs = {
        "cohort": [Path(p).as_posix() for p in cohort],
        "bundles": len(raw),
        "skipped_non_bundle_files": len(skipped),
    }
    return structural_metrics(gold_facts(raw), graph, inputs=inputs)


def cmd_eval_structural(args: argparse.Namespace) -> int:
    graph = Graph.read_json(args.graph) if args.graph else None
    m = structural_results(args.cohort, graph)
    _write_json(args.output, m)
    sc, cb = m["structured_completeness"], m["code_binding"]
    _print(
        {
            "output": str(args.output),
            "data_label": m["data_label"],
            "graph_sha256": m["graph_sha256"],
            "structured_completeness": {"micro": sc["micro"], "matched": sc["matched"], "total": sc["total"]},
            "code_binding": {"exact": cb["exact"]["value"], "lenient": cb["lenient"]["value"]},
        }
    )
    return 0


def cmd_eval_feasibility(args: argparse.Namespace) -> int:
    from .gold.feasibility import feasibility
    from .gold.raw import read_inputs

    raw, skipped = read_inputs(args.cohort)
    out = feasibility(raw)
    out["inputs"] = {
        "cohort": [Path(p).as_posix() for p in args.cohort],
        "bundles": len(raw),
        "skipped_non_bundle_files": len(skipped),
    }
    _write_json(args.output, out)
    _print({k: v.get("candidates") for k, v in out["templates"].items()})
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


def _neo4j_settings(args: argparse.Namespace):
    """Settings from flags, then the environment, then the --env-file (default .env), then defaults."""
    from . import neo4j_io

    neo4j_io.import_driver()  # fail first, and clearly, if the extra is missing
    env = {**neo4j_io.read_env_file(args.env_file), **os.environ}
    return neo4j_io, neo4j_io.resolve_settings(args.uri, args.user, password_env=args.password_env, env=env)


def cmd_neo4j_load(args: argparse.Namespace) -> int:
    neo4j_io, settings = _neo4j_settings(args)
    errors = neo4j_io.driver_exceptions()
    t0 = time.perf_counter()
    try:
        with neo4j_io.connect(settings) as driver:  # checks the password; connects on first use
            g = Graph.read_json(args.graph)
            summary = neo4j_io.load(driver, g, wipe_first=args.wipe)
    except errors as exc:
        raise Neo4jIOError(f"Neo4j at {settings.uri}: {exc}") from exc
    _print(
        {
            "graph": str(args.graph),
            "uri": settings.uri,
            **summary,
            "seconds": round(time.perf_counter() - t0, 2),
        }
    )
    return 0


def cmd_neo4j_wait(args: argparse.Namespace) -> int:
    neo4j_io, settings = _neo4j_settings(args)
    errors = neo4j_io.driver_exceptions()
    try:
        waited = neo4j_io.wait_for_neo4j(settings, timeout=args.timeout)
    except errors as exc:
        raise Neo4jIOError(f"Neo4j at {settings.uri}: {exc}") from exc
    _print({"uri": settings.uri, "ready_after_seconds": round(waited, 1)})
    return 0


def _neo4j_connection_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--uri", help="bolt URI (default: $MEDIGRAPH_NEO4J_URI, else bolt://127.0.0.1:7687)")
    p.add_argument("--user", help="user name (default: $MEDIGRAPH_NEO4J_USER, else neo4j)")
    p.add_argument(
        "--password-env",
        default=PASSWORD_ENV,
        metavar="NAME",
        help=f"environment variable that holds the password (default: {PASSWORD_ENV})",
    )
    p.add_argument(
        "--env-file",
        type=Path,
        default=Path(".env"),
        help="KEY=VALUE file read for variables not set in the environment (default: .env, if present)",
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="medigraph", description=__doc__)
    p.add_argument("--version", action="version", version=f"medigraph {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    b = sub.add_parser("build", help="build a graph from FHIR R4 bundle files or folders")
    b.add_argument(
        "inputs", nargs="+", help="bundle .json / .json.gz files, or folders of them (not recursive)"
    )
    b.add_argument("-o", "--output", type=Path, default=Path("out/graph.json"))
    b.add_argument("--no-time", action="store_true", help="skip PRECEDES / NEXT_IN_SERIES edges")
    b.add_argument("--include-billing", action="store_true", help="keep Claim / ExplanationOfBenefit")
    b.set_defaults(func=cmd_build)

    cs = sub.add_parser("cohort-stats", help="Markdown statistics report for a folder of bundles")
    cs.add_argument("inputs", nargs="+", help="bundle files or folders, as for build")
    cs.add_argument("-o", "--output", type=Path, help="write the report here (default: stdout)")
    cs.add_argument("--as-of", default=DEFAULT_AS_OF, help="date ages are taken on (YYYY-MM-DD)")
    cs.set_defaults(func=cmd_cohort_stats)

    ev = sub.add_parser("eval", help="evaluation against gold computed from raw FHIR (synthetic data)")
    evs = ev.add_subparsers(dest="eval_command", required=True)
    st = evs.add_parser("structural", help="structured completeness and code binding (docs/eval-spec.md)")
    st.add_argument("--cohort", nargs="+", required=True, help="bundle files or folders, as for build")
    st.add_argument("--graph", type=Path, help="a built graph JSON (default: build it from --cohort)")
    st.add_argument("-o", "--output", type=Path, default=Path("results/structural/metrics.json"))
    st.set_defaults(func=cmd_eval_structural)
    fe = evs.add_parser("feasibility", help="question-template candidate counts from raw FHIR")
    fe.add_argument("--cohort", nargs="+", required=True, help="bundle files or folders, as for build")
    fe.add_argument("-o", "--output", type=Path, default=Path("results/structural/feasibility.json"))
    fe.set_defaults(func=cmd_eval_feasibility)

    neo = sub.add_parser("neo4j", help="load a built graph into Neo4j 5 (needs the neo4j extra)")
    neos = neo.add_subparsers(dest="neo4j_command", required=True)
    ld = neos.add_parser(
        "load",
        help="load GRAPH.json with batched MERGE; loading the same graph again changes nothing",
        description="Load a medigraph graph into Neo4j. Refuses a database with nodes, labels or "
        "relationships that medigraph did not load, and one that holds a different medigraph graph unless "
        "--wipe is given. Property edits on loaded nodes are not detected (see docs/neo4j.md).",
    )
    ld.add_argument("graph", type=Path, help="a graph JSON written by medigraph build")
    _neo4j_connection_args(ld)
    ld.add_argument(
        "--wipe",
        action="store_true",
        help="first delete the medigraph graph already in the database (refused if it has nodes, labels "
        "or relationships medigraph did not load; property edits on loaded nodes are deleted with it)",
    )
    ld.set_defaults(func=cmd_neo4j_load)
    wt = neos.add_parser("wait", help="wait until Neo4j answers RETURN 1 (for CI and scripts)")
    _neo4j_connection_args(wt)
    wt.add_argument("--timeout", type=float, default=180.0, help="seconds to wait (default: 180)")
    wt.set_defaults(func=cmd_neo4j_wait)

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
    except (GraphError, ValueError, FileNotFoundError, Neo4jIOError, TimeoutError) as exc:
        print(f"medigraph: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
