"""medigraph command line."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from . import __version__
from .cohort_stats import DEFAULT_AS_OF, build_cohort, cohort_stats_markdown
from .fhir import DEFAULT_EXCLUDE, BuildReport, build_graph, is_bundle, load_bundles, read_json_file
from .graph import Graph, GraphError
from .llm import LLMError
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


EXTRACTORS = ("dict", "medcat", "none")


def make_extractor(kind: str, *, lexicon: Path | None = None, medcat_model: Path | None = None):
    """The note extractor ``--extractor`` names: ``dict`` (default), ``medcat`` (your own model pack) or
    ``none`` (returns None: notes are counted, nothing is extracted)."""
    if kind == "none":
        return None
    if kind == "dict":
        from .notes.extract import DictNegExExtractor, Lexicon

        return DictNegExExtractor(Lexicon.load(lexicon) if lexicon else Lexicon.load())
    if kind == "medcat":
        if medcat_model is None:
            raise ValueError(
                "--extractor medcat needs --medcat-model PATH (your own licensed MedCAT v2 pack)"
            )
        from .notes.medcat_adapter import MedCATExtractor

        return MedCATExtractor.load(medcat_model)
    raise ValueError(f"unknown extractor {kind!r}; choose one of {', '.join(EXTRACTORS)}")


@dataclass
class Built:
    graph: Graph
    report: BuildReport
    bundles: int
    skipped: list[str]
    notes: dict  # note counts; also stored in graph.meta["notes"] when extraction ran


def build(
    inputs: Sequence[str | Path],
    *,
    extractor: str = "dict",
    extract_synthea_notes: bool = False,
    time_edges: bool = True,
    include_billing: bool = False,
    lexicon: Path | None = None,
    medcat_model: Path | None = None,
) -> Built:
    """What ``medigraph build`` does, without writing: bundles -> graph -> time edges -> note mentions.

    Mentions are extracted only when the input holds notes tagged ``injected-note-fact`` (or with
    ``extract_synthea_notes``), and only then are the counts stored in ``graph.meta["notes"]``. A build
    without injected notes, such as ``medigraph build data/cohort`` (the folder is read non-recursively,
    so ``data/cohort/notes/`` is not included), is therefore identical to a build without the extractor.
    """
    from .notes.graph_notes import add_mentions, count_notes

    if extractor not in EXTRACTORS:
        raise ValueError(f"unknown extractor {extractor!r}; choose one of {', '.join(EXTRACTORS)}")
    if extractor == "medcat" and medcat_model is None:
        raise ValueError("--extractor medcat needs --medcat-model PATH (your own licensed MedCAT v2 pack)")
    bundles, skipped = collect_bundles(inputs)
    g, report = build_graph(bundles, exclude=frozenset() if include_billing else DEFAULT_EXCLUDE)
    if time_edges:
        g.meta["time_edges"] = add_time_edges(g)
    notes: dict = count_notes(g)
    if notes["injected_notes"] or extract_synthea_notes:
        ex = make_extractor(extractor, lexicon=lexicon, medcat_model=medcat_model)
        notes = add_mentions(g, ex, synthea_notes=extract_synthea_notes)
        g.meta["notes"] = notes
    return Built(g, report, len(bundles), skipped, notes)


def cmd_build(args: argparse.Namespace) -> int:
    built = build(
        args.inputs,
        extractor=args.extractor,
        extract_synthea_notes=args.extract_synthea_notes,
        time_edges=not args.no_time,
        include_billing=args.include_billing,
        lexicon=args.lexicon,
        medcat_model=args.medcat_model,
    )
    for f in built.skipped:
        print(f"medigraph: warning: skipped {f}: not a FHIR Bundle", file=sys.stderr)
    g = built.graph
    g.write_json(args.output)
    summary = {
        "output": str(args.output),
        "bundles": built.bundles,
        "skipped_non_bundle_files": len(built.skipped),
        **g.stats(),
        "build": built.report.to_dict(),
        "notes": built.notes,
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


DEFAULT_SEEDS = Path("data/eval/gold/notes_seeds.jsonl")


def structural_results(
    cohort: Sequence[str | Path],
    graph: Graph | None = None,
    *,
    notes: Sequence[str | Path] | None = None,
    seeds: str | Path | None = None,
    notes_graph: Graph | None = None,
) -> dict:
    """What ``medigraph eval structural`` writes: gold from the raw bundles vs the graph.

    Without ``graph``, the graph is built from the same inputs with ``medigraph build`` defaults. With
    ``notes`` (folders or files of injected-note bundles), a ``notes`` section is added: the note metrics,
    computed on a second graph built from ``cohort`` plus ``notes`` (``notes_graph``, or built here with
    the default extractor), which records its own ``graph_sha256``. The structural numbers above it always
    come from the graph of ``cohort`` alone.
    """
    from .eval.metrics import structural_metrics
    from .gold.facts import gold_facts
    from .gold.raw import read_inputs

    raw, skipped = read_inputs(cohort)
    if graph is None:
        graph = build(cohort).graph
    inputs = {
        "cohort": [Path(p).as_posix() for p in cohort],
        "bundles": len(raw),
        "skipped_non_bundle_files": len(skipped),
    }
    m = structural_metrics(gold_facts(raw), graph, inputs=inputs)
    if notes:
        m["notes"] = note_results(cohort, notes, seeds or DEFAULT_SEEDS, notes_graph)
    return m


def note_results(
    cohort: Sequence[str | Path],
    notes: Sequence[str | Path],
    seeds: str | Path,
    graph: Graph | None = None,
) -> dict:
    """Note metrics (docs/eval-spec.md N1-N8): seeds checked against the raw note bundles by
    ``medigraph.gold.notes`` (never the graph), then compared with the Mentions of the notes graph."""
    from .eval.note_metrics import note_metrics
    from .gold.notes import note_gold, read_seeds
    from .gold.raw import read_inputs

    inputs_all = [*cohort, *notes]
    raw, _ = read_inputs(inputs_all)
    gold = note_gold(raw, read_seeds(seeds))
    if graph is None:
        graph = build(inputs_all).graph
    missing = [nid for nid in gold.notes if (n := graph.get(nid)) is None or n.label != "Note"]
    if missing:
        raise ValueError(
            f"the notes graph lacks {len(missing)} injected notes (e.g. {missing[0]}); build it from the "
            "cohort and the notes folder together: medigraph build data/cohort data/cohort/notes"
        )
    inputs = {
        "cohort": [Path(p).as_posix() for p in cohort],
        "notes": [Path(p).as_posix() for p in notes],
        "seeds": Path(seeds).as_posix(),
    }
    return note_metrics(gold, graph, inputs=inputs)


def cmd_eval_structural(args: argparse.Namespace) -> int:
    if (args.seeds or args.notes_graph) and not args.notes:
        raise ValueError("--seeds and --notes-graph need --notes")
    graph = Graph.read_json(args.graph) if args.graph else None
    notes_graph = Graph.read_json(args.notes_graph) if args.notes_graph else None
    m = structural_results(args.cohort, graph, notes=args.notes, seeds=args.seeds, notes_graph=notes_graph)
    _write_json(args.output, m)
    sc, cb = m["structured_completeness"], m["code_binding"]
    out = {
        "output": str(args.output),
        "data_label": m["data_label"],
        "graph_sha256": m["graph_sha256"],
        "structured_completeness": {"micro": sc["micro"], "matched": sc["matched"], "total": sc["total"]},
        "code_binding": {"exact": cb["exact"]["value"], "lenient": cb["lenient"]["value"]},
    }
    if "notes" in m:
        n = m["notes"]
        out["notes"] = {
            "graph_sha256": n["graph_sha256"],
            "note_only_detection": n["note_only_detection"]["overall"]["value"],
            "negated_seed_detection": n["negation"]["detection"]["overall"]["value"],
            "negation_accuracy": n["negation"]["accuracy"]["value"],
            "mention_precision": n["mention_precision"]["value"],
            "mention_precision_with_assertion": n["mention_precision"]["with_assertion"]["value"],
        }
    _print(out)
    return 0


DEFAULT_COHORT = Path("data/cohort")


def inject_paths(cohort: Sequence[str | Path], out: Path | None, seeds: Path | None) -> tuple[Path, Path]:
    """Where ``medigraph notes inject`` writes: (notes folder, seeds file).

    The notes go to ``--out``, or to ``<folder>/notes`` when ``--cohort`` is one folder; any other
    ``--cohort`` (a file, or several inputs) needs ``--out``. The seeds go to ``--seeds``. Its default,
    the committed gold file ``data/eval/gold/notes_seeds.jsonl``, is used only by the documented
    regeneration, ``--cohort data/cohort`` without ``--out``, so a trial run (a scratch ``--out``, part of
    the cohort, another cohort) cannot overwrite gold with seeds that no longer match
    ``data/cohort/notes``.
    """
    for p in cohort:
        if not Path(p).exists():
            raise FileNotFoundError(f"no such file or folder: {p}")
    one_folder = len(cohort) == 1 and Path(cohort[0]).is_dir()
    if out is None:
        if not one_folder:
            raise ValueError(
                "notes inject: --cohort is not one folder, so give --out (the notes go to <folder>/notes "
                "only when --cohort is a single folder)"
            )
        out = Path(cohort[0]) / "notes"
        default_run = Path(cohort[0]).resolve() == DEFAULT_COHORT.resolve()
    else:
        default_run = False
    if seeds is None:
        if not default_run:
            raise ValueError(
                f"notes inject: give --seeds; the default, {DEFAULT_SEEDS} (committed gold), is written "
                f"only by `medigraph notes inject --cohort {DEFAULT_COHORT}` without --out"
            )
        seeds = DEFAULT_SEEDS
    return out, seeds


def cmd_notes_inject(args: argparse.Namespace) -> int:
    from .synth import notes as synth_notes

    notes_dir, seeds = inject_paths(args.cohort, args.out, args.seeds)
    injection = synth_notes.inject_cohort(args.cohort, args.vocab or synth_notes.VOCAB_PATH)
    written = synth_notes.write(injection, notes_dir, seeds)
    stale = synth_notes.stale_files(injection, notes_dir)
    for name in stale:
        print(f"medigraph: warning: {notes_dir / name} was not written by this injection", file=sys.stderr)
    _print({"notes_dir": str(notes_dir), "seeds": str(seeds), "files": len(written),
            "stale_files": stale, **injection.summary})  # fmt: skip
    return 0


def cmd_notes_lexicon(args: argparse.Namespace) -> int:
    from .notes.extract import LEXICON_PATH
    from .notes.lexicon import VOCAB_PATH, build_lexicon, lexicon_text

    bundles, _ = collect_bundles(args.cohort)
    rows, counts = build_lexicon(bundles, args.vocab or VOCAB_PATH)
    output = args.output or LEXICON_PATH
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(lexicon_text(rows, counts), encoding="utf-8")
    _print({"output": str(output), "terms": len(rows), **counts})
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


MANIFEST_NAME = "MANIFEST.cohort.json"  # lives next to the cohort folder: data/MANIFEST.cohort.json


def cohort_manifest(cohort: Sequence[str], manifest: Path | None, no_manifest: bool) -> Path | None:
    """The cohort manifest whose sha256 goes into the suite lock.

    ``--manifest`` if given (it must exist), else ``MANIFEST.cohort.json`` in the folder that holds
    the first ``--cohort`` folder, wherever the command runs from. A missing manifest is an error;
    only ``--no-manifest`` writes ``cohort_manifest_sha256: null``, and then on purpose.
    """
    if no_manifest:
        if manifest is not None:
            raise ValueError("--manifest and --no-manifest exclude each other")
        return None
    if manifest is not None:
        if not manifest.is_file():
            raise FileNotFoundError(f"no cohort manifest at {manifest}")
        return manifest
    first = Path(cohort[0])
    folder = first if first.is_dir() else first.parent
    found = folder.parent / MANIFEST_NAME
    if not found.is_file():
        raise FileNotFoundError(
            f"no cohort manifest at {found} (next to {folder}); pass --manifest PATH, or --no-manifest "
            "to write cohort_manifest_sha256: null"
        )
    return found


def v2_inputs(
    cohort: Sequence[str], notes: Sequence[str] | None, seeds: Path | None
) -> tuple[list[Path], Path]:
    """The injected-note inputs and the seeds file of suite v2.

    Defaults: the ``notes`` folder inside the first ``--cohort`` folder (``data/cohort/notes``) and
    ``eval/gold/notes_seeds.jsonl`` next to it (``data/eval/gold/notes_seeds.jsonl``), wherever the
    command runs from. Both must exist.
    """
    first = Path(cohort[0])
    folder = first if first.is_dir() else first.parent
    note_inputs = [Path(n) for n in notes] if notes else [folder / "notes"]
    seeds_path = seeds if seeds is not None else folder.parent / "eval" / "gold" / "notes_seeds.jsonl"
    for path in note_inputs:
        if not path.exists():
            raise FileNotFoundError(f"no injected notes at {path}; pass --notes PATH")
    if not seeds_path.is_file():
        raise FileNotFoundError(f"no note seeds at {seeds_path}; pass --seeds PATH")
    return note_inputs, seeds_path


def cmd_gold(args: argparse.Namespace) -> int:
    """Write the question suite: questions, gold answers, dev questions, coding map, selection, lock.

    ``--suite v1`` writes the structured suite from ``--cohort``. ``--suite v2`` writes the note suite
    from ``--cohort`` plus the injected notes (``--notes``) and their seeds (``--seeds``); it rebuilds
    suite v1 in memory (v2 shares its per-patient cap) and never writes a v1 file or the seeds.
    """
    import hashlib

    from .gold import suite as gold_suite
    from .gold.raw import read_inputs

    if args.suite not in (gold_suite.SUITE, gold_suite.SUITE_V2):
        raise ValueError(f"unknown suite {args.suite}")
    if args.suite == gold_suite.SUITE and (args.notes or args.seeds):
        raise ValueError("--notes and --seeds are for --suite v2 only")
    manifest = cohort_manifest(args.cohort, args.manifest, args.no_manifest)
    raw, skipped = read_inputs(args.cohort)
    manifest_sha = hashlib.sha256(manifest.read_bytes()).hexdigest() if manifest else None
    extra: dict = {}
    if args.suite == gold_suite.SUITE_V2:
        note_inputs, seeds_path = v2_inputs(args.cohort, args.notes, args.seeds)
        notes, notes_skipped = read_inputs(note_inputs)
        texts = gold_suite.suite_texts_v2(raw, notes, seeds_path.read_text(encoding="utf-8"), manifest_sha)
        selection = json.loads(texts[gold_suite.SELECTION_V2])
        extra = {
            "notes": [str(p) for p in note_inputs],
            "note_bundles": len(notes),
            "skipped_non_bundle_note_files": len(notes_skipped),
            "seeds": str(seeds_path),
            "combined_with_v1": selection["combined_with_v1"],
        }
    else:
        texts = gold_suite.suite_texts(raw, manifest_sha)
        selection = json.loads(texts[gold_suite.SELECTION])
    written = gold_suite.write_suite(args.out, texts)
    _print(
        {
            "out": str(args.out),
            "suite": args.suite,
            "files": [str(p) for p in written],
            "cohort_manifest": str(manifest) if manifest else None,
            "bundles": len(raw),
            "skipped_non_bundle_files": len(skipped),
            **extra,
            "questions": selection["questions"],
            "discriminative": selection["discriminative"],
            "test_templates": selection["final_test_templates"],
            "dev_templates": selection.get("final_dev_templates", []),
            "replaced": {
                t: v.get("replaced_by")
                for t, v in selection["templates"].items()
                if v.get("status") == "replaced"
            },
        }
    )
    return 0


SUITE_INPUTS = {  # what `medigraph eval run --suite` builds or renders from when --cohort is not given
    "v1": ["data/cohort"],
    "v2": ["data/cohort", "data/cohort/notes"],  # the note questions need the injected notes
}


def _run_context(args: argparse.Namespace):
    from .eval.systems import RunContext

    options = {k: v for k, v in (("llm", args.llm), ("backend", args.backend)) if v}
    cohort = list(args.cohort) if args.cohort else list(SUITE_INPUTS.get(args.suite, SUITE_INPUTS["v1"]))
    return RunContext(
        graph_path=args.graph,
        cohort=cohort,
        env_file=args.env_file,
        neo4j_uri=args.uri,
        neo4j_user=args.user,
        neo4j_password_env=args.password_env,
        options=options,
    )


def cmd_eval_run(args: argparse.Namespace) -> int:
    from .eval import runner

    m = runner.run(
        args.system,
        args.out,
        eval_dir=args.eval_dir,
        suite=args.suite,
        split=args.split,
        ctx=_run_context(args),
        resume=args.resume,
        max_minutes=args.max_minutes,
    )
    _print(_metrics_summary(args.out, m))
    return 0


def _metrics_summary(run_dir: Path, m: dict) -> dict:
    h = m["headline_macro_f1_discriminative"]
    return {
        "run": str(run_dir),
        "system": m["system"],
        "data_label": m["data_label"],
        "note": m["note"],
        "n": m["n"],
        "macro_f1_discriminative": h and {k: h[k] for k in ("value", "ci95_cluster", "ci95_iid", "n")},
        "macro_f1_all": m["macro_f1_all"]["value"],
        "micro_f1_all": m["micro_f1_all"],
        "exact_match_rate": m["exact_match_rate"],
    }


def cmd_eval_score(args: argparse.Namespace) -> int:
    from .eval import runner

    _print([_metrics_summary(r, runner.score(r, eval_dir=args.eval_dir)) for r in args.runs])
    return 0


def cmd_eval_report(args: argparse.Namespace) -> int:
    from .eval import report

    runs = list(args.runs) or report.find_runs(args.results)
    if args.readme:
        changed = report.rewrite_readme(args.readme, runs)
        print(f"{'rewrote' if changed else 'unchanged'}: {args.readme}", file=sys.stderr)
    else:
        print(report.block(runs))
    return 0


def cmd_eval_posthoc_join_shape(args: argparse.Namespace) -> int:
    """Write ``posthoc.json`` for committed NL->Cypher runs from their predictions (no model calls)."""
    from .eval import posthoc, runner
    from .neo4j_io import schema_from_graph

    out = []
    graphs: dict[tuple[str, ...], Graph] = {}
    for run in args.runs:
        config = json.loads((run / "config.json").read_text(encoding="utf-8"))
        suite = config["suite"]
        if args.graph is not None:
            key: tuple[str, ...] = ("graph", str(args.graph))
            g = graphs.get(key) or Graph.read_json(args.graph)
        else:
            inputs = list(args.cohort) if args.cohort else list(SUITE_INPUTS.get(suite, SUITE_INPUTS["v1"]))
            key = tuple(inputs)
            g = graphs.get(key) or build(inputs).graph
        graphs[key] = g
        if g.content_sha256() != config.get("graph_sha256"):
            raise ValueError(
                f"{run} was run on graph {config.get('graph_sha256')}, not {g.content_sha256()}; pass the "
                "run's graph with --graph or its inputs with --cohort"
            )
        table = None
        if suite == "v2":
            path = runner.names_table_path(args.eval_dir)
            posthoc.verify_names_lock(path)
            table = posthoc.load_names_table(path)
        data = posthoc.nl2cypher_posthoc(run, schema_from_graph(g), eval_dir=args.eval_dir, names_table=table)
        path = posthoc.write_posthoc(run, data)
        fa = data["join_shape"]["first_attempt"]
        out.append({"wrote": str(path), "join_shape_error_rate_first_attempt": fa["error_rate"],
                    "coverage": fa["patterns"]["coverage"]})  # fmt: skip
    _print(out)
    return 0


def cmd_eval_posthoc_names_table(args: argparse.Namespace) -> int:
    from .eval import posthoc
    from .gold import names

    table = names.table_from_files(args.eval_dir, args.cohort)
    path = args.output or args.eval_dir / "posthoc" / "names_v2.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(names.table_text(table), encoding="utf-8")
    out: dict[str, object] = {
        "wrote": str(path),
        "concepts": len(table["concepts"]),
        "names": len(table["index"]),
    }
    if args.lock:
        out["locked"] = str(posthoc.write_names_lock(path))
    _print(out)
    return 0


def cmd_eval_explain(args: argparse.Namespace) -> int:
    from .eval import report, runner

    split = "dev" if args.qid.startswith("dev-") else "test"
    questions = {q["qid"]: q for q in runner.load_questions(args.eval_dir, args.suite, split)}
    if args.qid not in questions:
        raise ValueError(f"no question {args.qid} in suite {args.suite} ({split} split)")
    gold = runner.load_answers(args.eval_dir, args.suite, split)[args.qid]
    coding = runner.load_coding_map(args.eval_dir, args.suite)
    predictions = []
    for run in report.find_runs(args.results):
        config = json.loads((run / "config.json").read_text(encoding="utf-8"))
        if config.get("suite") != args.suite:
            continue
        for row in runner.read_jsonl(run / "predictions.jsonl"):
            if row["qid"] == args.qid:
                if runner.names_run(config):  # a post-hoc run that answered with names: scored by name
                    from .eval import posthoc

                    table = runner.names_table_for(run, config, args.eval_dir)[0]
                    match, score = posthoc.score_names(row.get("answer"), gold, table)
                    answer, unreadable = sorted(match.concepts), sorted(match.unmatched)
                else:
                    norm, score = runner.score_answer(row.get("answer"), gold, coding)
                    answer, unreadable = sorted(norm.items), sorted(set(norm.dropped))
                entry = {
                    "run": run.as_posix(),
                    "system": row["system"],
                    "answer": answer,
                    "unreadable": unreadable,
                    "error": row.get("error"),
                    "f1": round(score.f1, 6),
                }
                if config.get("posthoc"):
                    entry["posthoc"] = config["posthoc"]["label"]
                predictions.append(entry)
    _print({"data_label": "synthetic", "question": questions[args.qid], **gold, "predictions": predictions})
    return 0


def cmd_ask(args: argparse.Namespace) -> int:
    """Translate one question to Cypher, check it, run it read-only, print everything."""
    from . import llm, neo4j_io, prompting
    from .nl2cypher import Neo4jExecutor, NL2Cypher

    g = Graph.read_json(args.graph)
    pid = _patient(g, args.patient)
    model = llm.from_env(args.llm, default=prompting.run_config()["llm"], backend_flag=args.backend)
    driver = None
    executor = None
    neo4j_error = None
    if not args.no_run:
        try:
            io, settings = _neo4j_settings(args)
            driver = io.connect(settings)
            rows = io.run_read(driver, "MATCH (m:MedigraphMeta) RETURN m.graph_sha256 AS sha", quiet=True)
            loaded = rows[0]["sha"] if len(rows) == 1 else None
            if loaded != g.content_sha256():
                raise Neo4jIOError(f"Neo4j holds graph {loaded}, not {args.graph}; load it first")
            executor = Neo4jExecutor(driver)
        except Exception as exc:  # show the query and its check even without a database
            neo4j_error = f"{type(exc).__name__}: {exc}"
            if driver is not None:
                driver.close()
                driver = None
    try:
        system = NL2Cypher(neo4j_io.schema_from_graph(g), executor, model, graph_sha256=g.content_sha256())
        out = system.ask(pid, args.question)
    finally:
        if driver is not None:
            driver.close()
    last = out["repair"] or out["first"]
    _print(
        {
            "data_label": "synthetic",
            "patient": pid,
            "question": args.question,
            "cypher": last["cypher"],
            "check": last["check"],
            "answers": out["answers"] if executor is not None else None,
            "final": out["final"],
            "first_attempt": out["first"],
            "repair": out["repair"],
            "neo4j": neo4j_error or ("not run (--no-run)" if args.no_run else "ok"),
        }
    )
    return 0


def cmd_prompts(args: argparse.Namespace) -> int:
    from . import prompting

    if getattr(args, "posthoc", False):
        if args.prompts_command == "lock":
            path = prompting.write_posthoc_lock()
            _print({"wrote": str(path), "files": prompting.posthoc_file_hashes()})
        else:
            lock = prompting.verify_posthoc_lock()
            _print({"ok": True, "lock_sha256": prompting.posthoc_lock_sha256(), "files": lock["files"],
                    "base_lock": lock["base_lock"]})  # fmt: skip
        return 0
    if args.prompts_command == "lock":
        path = prompting.write_lock()
        _print({"wrote": str(path), "files": prompting.file_hashes()})
    else:
        lock = prompting.verify_lock()
        _print({"ok": True, "lock_sha256": prompting.lock_sha256(), "files": lock["files"]})
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    _print(Graph.read_json(args.graph).stats())
    return 0


def cmd_export_rdf(args: argparse.Namespace) -> int:
    from .export import rdf

    t0 = time.perf_counter()
    summary = rdf.write(Graph.read_json(args.graph), args.output, args.format)
    _print({"graph": str(args.graph), **summary, "seconds": round(time.perf_counter() - t0, 2)})
    return 0


def cmd_export_pyg(args: argparse.Namespace) -> int:
    from .export import pyg

    meta = pyg.export(Graph.read_json(args.graph), args.output)
    _print(
        {
            "graph": str(args.graph),
            "output": str(args.output),
            "graph_sha256": meta["graph_sha256"],
            "node_files": len(meta["nodes"]),
            "edge_files": len(meta["edges"]),
            "nodes": sum(meta["nodes"].values()),
            "edges": sum(ef["rows"] for ef in meta["edges"]),
        }
    )
    return 0


def _same_file(a: Path, b: Path) -> bool:
    return a.resolve() == b.resolve() or (a.exists() and b.exists() and a.samefile(b))


def cmd_link_primekg(args: argparse.Namespace) -> int:
    """Link a copy of GRAPH to PrimeKG and write it to -o; GRAPH and --kg are never written.

    Refuses before reading anything when any two of GRAPH, --kg, -o and --links-out are the same file.
    """
    from . import primekg

    paths = [("GRAPH", args.graph), ("--kg", args.kg), ("-o", args.output)]
    if args.links_out:
        paths.append(("--links-out", args.links_out))
    for i, (name_a, a) in enumerate(paths):
        for name_b, b in paths[i + 1 :]:
            if _same_file(a, b):
                raise ValueError(
                    f"{name_a} and {name_b} are the same file ({a}); the link reads GRAPH and --kg and "
                    "writes -o and --links-out, each to a separate file"
                )
    if not args.kg.is_file():
        raise FileNotFoundError(
            f"no PrimeKG file at {args.kg}; run `uv run python scripts/fetch_primekg.py` or pass --kg PATH"
        )
    t0 = time.perf_counter()
    g = Graph.read_json(args.graph)
    primekg.ensure_unlinked(g)  # before the md5 and the read of the large kg file
    info = primekg.kg_file_info(args.kg, md5=not args.no_md5)
    if info.get("matches_dataverse_md5") is False:
        print(
            f"medigraph: warning: {args.kg} md5 {info['md5']} is not the Dataverse file's {primekg.KG_MD5}",
            file=sys.stderr,
        )
    result = primekg.link(g, primekg.read_kg(args.kg), kg_info=info)
    result.graph.write_json(args.output)
    if args.links_out:
        s = result.summary
        _write_json(
            args.links_out,
            {"data_label": s["data_label"], "data_label_basis": s["data_label_basis"], "note": s["note"],
             "reviewed": False, "cross_refs": result.links, "contraindicates": result.contraindications},
        )  # fmt: skip
    _print(
        {
            "graph": str(args.graph),
            "output": str(args.output),
            "input_graph_sha256": g.content_sha256(),
            "output_graph_sha256": result.graph.content_sha256(),
            **result.summary,
            "seconds": round(time.perf_counter() - t0, 1),
        }
    )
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
    if args.what == "contraindicated":  # every patient unless --patient
        from .primekg import contraindicated_prescriptions

        pid = _patient(g, args.patient) if args.patient else None
        _print(contraindicated_prescriptions(g, pid, at_prescription_time=not args.any_time))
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


def _llm_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--llm",
        metavar="SPEC",
        help="ollama:<tag> | anthropic:<model id> | replay:<results dir> | fake (default: $MEDIGRAPH_LLM, "
        "else the frozen model in src/medigraph/prompts/run_config.json)",
    )
    p.add_argument(
        "--backend",
        choices=["ollama", "anthropic", "replay", "fake"],
        help="must match --llm; the paid anthropic backend runs only when this says anthropic",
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
    b.add_argument(
        "--extractor",
        choices=EXTRACTORS,
        default="dict",
        help="note extractor for notes tagged injected-note-fact: dict (default; dictionary + NegEx-style "
        "rules), medcat (needs --medcat-model) or none",
    )
    b.add_argument(
        "--extract-synthea-notes",
        action="store_true",
        help="also extract from untagged notes (Synthea's template notes); by default they are only counted",
    )
    b.add_argument(
        "--lexicon", type=Path, help="lexicon TSV for --extractor dict (default: the packaged one)"
    )
    b.add_argument(
        "--medcat-model", type=Path, help="MedCAT v2 model pack for --extractor medcat (your own licence)"
    )
    b.set_defaults(func=cmd_build)

    nt = sub.add_parser("notes", help="injected synthetic note facts (M5) and the extractor's lexicon")
    nts = nt.add_subparsers(dest="notes_command", required=True)
    inj = nts.add_parser(
        "inject", help="write synthetic notes with note-only facts, and their seeds (deterministic)"
    )
    inj.add_argument("--cohort", nargs="+", required=True, help="bundle files or folders, as for build")
    inj.add_argument(
        "--out",
        type=Path,
        help="notes folder (default: <folder>/notes when --cohort is one folder; needed otherwise)",
    )
    inj.add_argument(
        "--seeds",
        type=Path,
        help=f"seeds file; needed unless the run is `--cohort {DEFAULT_COHORT}` without --out, which "
        f"writes the committed gold file {DEFAULT_SEEDS}",
    )
    inj.add_argument("--vocab", type=Path, default=None, help="vocabulary TSV (default: the packaged one)")
    inj.set_defaults(func=cmd_notes_inject)
    lx = nts.add_parser(
        "lexicon", help="rebuild the dict extractor's lexicon from cohort displays + vocabulary"
    )
    lx.add_argument("--cohort", nargs="+", required=True, help="bundle files or folders, as for build")
    lx.add_argument("--vocab", type=Path, default=None, help="vocabulary TSV (default: the packaged one)")
    lx.add_argument("-o", "--output", type=Path, default=None, help="default: the packaged lexicon.tsv")
    lx.set_defaults(func=cmd_notes_lexicon)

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
    st.add_argument(
        "--notes",
        nargs="+",
        help="injected-note bundles or folders (e.g. data/cohort/notes): adds the note metrics, computed on "
        "a second graph built from --cohort plus these",
    )
    st.add_argument("--seeds", type=Path, help=f"note seeds for --notes (default: {DEFAULT_SEEDS})")
    st.add_argument("--notes-graph", type=Path, help="that second graph, already built (default: build it)")
    st.set_defaults(func=cmd_eval_structural)
    fe = evs.add_parser("feasibility", help="question-template candidate counts from raw FHIR")
    fe.add_argument("--cohort", nargs="+", required=True, help="bundle files or folders, as for build")
    fe.add_argument("-o", "--output", type=Path, default=Path("results/structural/feasibility.json"))
    fe.set_defaults(func=cmd_eval_feasibility)

    run = evs.add_parser(
        "run",
        help="answer a frozen question suite with one system (passes it only the text and the patient)",
    )
    run.add_argument(
        "--system",
        required=True,
        help="oracle-python, oracle-cypher, nl2cypher, rag or longctx; post-hoc (suite v2 only, added after "
        "the frozen runs): rag-names, longctx-names",
    )
    run.add_argument("--suite", default="v1")
    run.add_argument("--split", choices=["test", "dev"], default="test")
    run.add_argument("--eval-dir", type=Path, default=Path("data/eval"))
    run.add_argument(
        "--graph", type=Path, help="graph JSON for systems that read a graph (default: build --cohort)"
    )
    run.add_argument(
        "--cohort",
        nargs="+",
        help="bundles or folders the graph is built from and the baselines render (default: data/cohort; "
        "for --suite v2, data/cohort data/cohort/notes)",
    )
    run.add_argument("--resume", action="store_true", help="continue an interrupted run in --out")
    run.add_argument("--max-minutes", type=float, help="stop starting new questions after this many minutes")
    run.add_argument("--out", type=Path, required=True, help="results folder, e.g. results/oracle-python-v1")
    _llm_args(run)
    _neo4j_connection_args(run)
    run.set_defaults(func=cmd_eval_run)
    sc = evs.add_parser("score", help="recompute metrics.json and TABLE1.md of results folders")
    sc.add_argument("runs", nargs="+", type=Path)
    sc.add_argument("--eval-dir", type=Path, default=Path("data/eval"))
    sc.set_defaults(func=cmd_eval_score)
    rp = evs.add_parser("report", help="one table over results folders; --readme rewrites the README block")
    rp.add_argument("runs", nargs="*", type=Path, help="results folders (default: every question-suite run)")
    rp.add_argument("--results", type=Path, default=Path("results"))
    rp.add_argument("--readme", type=Path, help="rewrite the <!-- results:start/end --> block of this file")
    rp.set_defaults(func=cmd_eval_report)
    ph = evs.add_parser(
        "posthoc", help="post-hoc measures added after the frozen test-split runs (docs/runs.md)"
    )
    phs = ph.add_subparsers(dest="posthoc_command", required=True)
    js = phs.add_parser(
        "join-shape",
        help="re-read a committed NL->Cypher run's queries for join shape; writes <run>/posthoc.json",
    )
    js.add_argument("runs", nargs="+", type=Path, help="NL->Cypher results folders")
    js.add_argument("--graph", type=Path, help="the run's graph JSON (default: build it from --cohort)")
    js.add_argument(
        "--cohort", nargs="+", help="bundles or folders (default: the run's suite inputs, as for eval run)"
    )
    js.add_argument("--eval-dir", type=Path, default=Path("data/eval"))
    js.set_defaults(func=cmd_eval_posthoc_join_shape)
    nt = phs.add_parser(
        "names-table", help="write the suite-v2 name table the post-hoc name scoring uses (gold side)"
    )
    nt.add_argument("--cohort", nargs="+", default=["data/cohort"], help="the raw cohort bundles")
    nt.add_argument("--eval-dir", type=Path, default=Path("data/eval"))
    nt.add_argument("-o", "--output", type=Path, help="default: <eval-dir>/posthoc/names_v2.json")
    nt.add_argument(
        "--lock",
        action="store_true",
        help="also write NAMES_v2.lock next to it (names runs record the table's sha256 and scoring refuses "
        "a names run whose table differs; a changed table is a new post-hoc deviation)",
    )
    nt.set_defaults(func=cmd_eval_posthoc_names_table)
    ex = evs.add_parser(
        "explain", help="a question with its gold answer, evidence ids, shortcuts and predictions"
    )
    ex.add_argument("qid")
    ex.add_argument("--suite", default="v1")
    ex.add_argument("--eval-dir", type=Path, default=Path("data/eval"))
    ex.add_argument("--results", type=Path, default=Path("results"))
    ex.set_defaults(func=cmd_eval_explain)

    gd = sub.add_parser(
        "gold", help="write the question suite (questions, gold answers, dev, lock) from raw FHIR"
    )
    gd.add_argument("--cohort", nargs="+", required=True, help="bundle files or folders, as for build")
    gd.add_argument("--out", type=Path, default=Path("data/eval"))
    gd.add_argument("--suite", default="v1", choices=["v1", "v2"])
    gd.add_argument(
        "--notes",
        nargs="+",
        help="v2 only: injected-note bundles or folders (default: notes/ inside the --cohort folder)",
    )
    gd.add_argument(
        "--seeds",
        type=Path,
        help="v2 only: the note seeds, which are gold "
        "(default: eval/gold/notes_seeds.jsonl next to the --cohort folder)",
    )
    mf = gd.add_mutually_exclusive_group()
    mf.add_argument(
        "--manifest",
        type=Path,
        help=f"cohort manifest hashed into the lock (default: {MANIFEST_NAME} next to the --cohort folder)",
    )
    mf.add_argument(
        "--no-manifest", action="store_true", help="write cohort_manifest_sha256: null into the lock"
    )
    gd.set_defaults(func=cmd_gold)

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

    ak = sub.add_parser(
        "ask",
        help="answer one plain-English question with NL->Cypher: shows the Cypher, its check and the answers",
    )
    ak.add_argument("graph", type=Path, help="the graph JSON loaded into Neo4j (gives the schema)")
    ak.add_argument("question")
    ak.add_argument("--patient", help="patient id (needed when the graph has more than one patient)")
    ak.add_argument("--no-run", action="store_true", help="only write and check the query; no Neo4j")
    _llm_args(ak)
    _neo4j_connection_args(ak)
    ak.set_defaults(func=cmd_ask)

    pr = sub.add_parser("prompts", help="freeze or check PROMPTS.lock (the M7 prompt files)")
    prs = pr.add_subparsers(dest="prompts_command", required=True)
    for name, text in (
        ("lock", "write PROMPTS.lock from the current prompt files"),
        ("check", "check the prompt files against PROMPTS.lock"),
    ):
        pp = prs.add_parser(name, help=text)
        pp.add_argument(
            "--posthoc",
            action="store_true",
            help="the post-hoc name-answer prompts and PROMPTS_posthoc.lock instead (added after the runs)",
        )
    pr.set_defaults(func=cmd_prompts)

    s = sub.add_parser("stats", help="node and edge counts for a built graph")
    s.add_argument("graph", type=Path)
    s.set_defaults(func=cmd_stats)

    xp = sub.add_parser("export", help="export a built graph as RDF or as PyG-ready CSV files")
    exs = xp.add_subparsers(dest="export_command", required=True)
    er = exs.add_parser(
        "rdf", help="Turtle or N-Triples: node and edge triples, provenance on an mg:Edge resource per edge"
    )
    er.add_argument("graph", type=Path, help="a graph JSON written by medigraph build")
    er.add_argument("-o", "--output", type=Path, default=Path("out/graph.ttl"))
    er.add_argument(
        "--format", choices=["turtle", "ntriples"], help="default: ntriples for a .nt output, else turtle"
    )
    er.set_defaults(func=cmd_export_rdf)
    ep = exs.add_parser(
        "pyg", help="nodes/<Label>.csv, edges/<Src>__<TYPE>__<Dst>.csv and meta.json (torch not needed)"
    )
    ep.add_argument("graph", type=Path, help="a graph JSON written by medigraph build")
    ep.add_argument(
        "-o", "--output", type=Path, default=Path("out/pyg"),
        help="a new or empty folder, or an earlier PyG export (replaced)",
    )  # fmt: skip
    ep.set_defaults(func=cmd_export_pyg)

    lk = sub.add_parser("link", help="link a copy of a graph to an external knowledge source")
    lks = lk.add_subparsers(dest="link_command", required=True)
    pk = lks.add_parser(
        "primekg",
        help="CROSS_REF and CONTRAINDICATES edges from PrimeKG kg.csv by exact names (writes a new file)",
        description="Link RxNorm and SNOMED CT concepts of GRAPH to PrimeKG drugs and diseases by exact, "
        "case-insensitive names, and add PrimeKG's contraindications between linked concepts. The result "
        "goes to -o; GRAPH is never changed, and GRAPH, --kg, -o and --links-out must be different files. "
        "A graph that is already linked is refused. Precision has not been measured. Not clinical advice.",
    )
    pk.add_argument("graph", type=Path, help="a graph JSON written by medigraph build")
    pk.add_argument("--kg", type=Path, default=Path(".cache/primekg/kg.csv"), help="PrimeKG kg.csv")
    pk.add_argument("-o", "--output", type=Path, required=True, help="the linked graph (a separate file)")
    pk.add_argument("--links-out", type=Path, help="also write every link and contraindication as JSON")
    pk.add_argument("--no-md5", action="store_true", help="skip the md5 check of the kg file")
    pk.set_defaults(func=cmd_link_primekg)

    q = sub.add_parser("query", help="run a built-in traversal")
    q.add_argument("graph", type=Path)
    q.add_argument("what", choices=["timeline", "events", "series", "after", "explain", "contraindicated"])
    q.add_argument("--patient")
    q.add_argument("--label")
    q.add_argument("--code", help="concept id, e.g. 'Concept/LOINC|2160-0'")
    q.add_argument("--after")
    q.add_argument("--before")
    q.add_argument("--anchor", help="node id, e.g. Condition/abc")
    q.add_argument(
        "--any-time",
        action="store_true",
        help="contraindicated: count a Condition at any time, not only one active when prescribed",
    )
    q.set_defaults(func=cmd_query)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    # OSError covers FileNotFoundError, NotADirectoryError, PermissionError, TimeoutError and the like
    except (
        GraphError, ValueError, OSError, Neo4jIOError, KeyError, LLMError, ImportError
    ) as exc:  # fmt: skip
        print(f"medigraph: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
