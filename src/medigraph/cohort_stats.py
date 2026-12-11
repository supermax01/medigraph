"""Descriptive statistics for a folder of FHIR bundles (the Synthea cohort), as a Markdown report.

``medigraph cohort-stats data/cohort -o docs/cohort-stats.md`` writes it. The report is
deterministic (no clock, everything sorted), so a test regenerates it and compares. Ages are taken
on a fixed date (the Synthea reference date), never "today".

Counts about records and codes come from the raw FHIR; counts about nodes and edges come from the
graph medigraph builds from the same bundles.
"""

from __future__ import annotations

import math
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from .fhir import SYSTEMS, BuildReport, _code_value, _times, build_graph
from .graph import Graph, Kind
from .temporal import add_time_edges
from .timeutil import parse

DEFAULT_AS_OF = "2026-01-01"
AGE_BANDS = ((45, 54), (55, 64), (65, 74), (75, 85))
TOP_N = 15
# Estimate only: a common rule of thumb for English text and codes. M7 calibrates a real ratio.
CHARS_PER_TOKEN = 4
TOKEN_THRESHOLDS = (16_384, 32_768, 65_536)
HISTORY_YEARS = 10  # Synthea's exporter.years_of_history for this cohort (cohort.toml)
# Resources that are not part of a patient's record of care (and so not rendered).
NOT_RECORD = frozenset(
    {"Patient", "Medication", "Organization", "Practitioner", "PractitionerRole", "Location"}
)


@dataclass
class Cohort:
    bundles: list[dict[str, Any]]
    graph: Graph
    report: BuildReport


def build_cohort(bundles: list[dict[str, Any]]) -> Cohort:
    g, report = build_graph(bundles)
    g.meta["time_edges"] = add_time_edges(g)
    return Cohort(bundles, g, report)


# ---- raw FHIR helpers ----------------------------------------------------------------------------
def _as_list(x: Any) -> list[Any]:
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def _resources(bundle: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for e in bundle.get("entry", []) or []:
        r = e.get("resource") if isinstance(e, dict) else None
        if isinstance(r, dict) and r.get("resourceType"):
            yield r


def _patient_of_bundle(bundle: dict[str, Any]) -> dict[str, Any] | None:
    pats = [r for r in _resources(bundle) if r["resourceType"] == "Patient"]
    return pats[0] if len(pats) == 1 else None


def _codings(res: dict[str, Any]) -> list[dict[str, Any]]:
    """Codings of the resource's code element, in order, as the converter reads it."""
    return [
        c
        for cc in _as_list(_code_value(res))
        if isinstance(cc, dict)
        for c in _as_list(cc.get("coding"))
        if isinstance(c, dict) and c.get("system") and c.get("code")
    ]


def _primary(res: dict[str, Any]) -> tuple[str, str, str] | None:
    """(system, code, display) of the first coding of the resource's code element (D9)."""
    for cc in _as_list(_code_value(res)):
        if not isinstance(cc, dict):
            continue
        for c in _as_list(cc.get("coding")):
            if isinstance(c, dict) and c.get("system") and c.get("code"):
                return c["system"], str(c["code"]), str(c.get("display") or cc.get("text") or "")
    return None


def _medication_primary(res: dict[str, Any], meds: dict[str, dict[str, Any]]) -> tuple[str, str, str] | None:
    hit = _primary(res)
    if hit:
        return hit
    ref = (res.get("medicationReference") or {}).get("reference")
    med = meds.get(ref) if ref else None
    return _primary(med) if med else None


def _short(system: str) -> str:
    return SYSTEMS.get(system, system)


def _age(birth: str | None, as_of: date) -> int | None:
    if not birth or len(birth) < 10:
        return None
    y, m, d = int(birth[:4]), int(birth[5:7]), int(birth[8:10])
    return as_of.year - y - ((as_of.month, as_of.day) < (m, d))


def years_before(d: date, years: int) -> date:
    """The same day ``years`` earlier; 29 February falls back to 28 February in a non-leap year."""
    try:
        return d.replace(year=d.year - years)
    except ValueError:  # only 29 February can fail
        return d.replace(year=d.year - years, day=28)


def _band(age: int | None) -> str:
    if age is None:
        return "unknown"
    for lo, hi in AGE_BANDS:
        if lo <= age <= hi:
            return f"{lo}-{hi}"
    return "other"


def _ref_shape(ref: str) -> str:
    if "?identifier=" in ref:
        return "conditional (Type?identifier=)"
    if ref.startswith("urn:uuid:"):
        return "urn:uuid"
    if ref.startswith("#"):
        return "contained (#id)"
    return "literal (Type/id or URL)"


def _references(res: dict[str, Any]) -> Iterator[tuple[str, str, set[tuple[str, ...]]]]:
    """(element path, shape, lookup keys) for every Reference inside a resource."""
    stack: list[tuple[Any, str]] = [(res, res["resourceType"])]
    while stack:
        x, path = stack.pop()
        if isinstance(x, dict):
            ref = x.get("reference")
            ident = x.get("identifier")
            if isinstance(ref, str):
                yield path, _ref_shape(ref), _ref_keys(ref)
            elif isinstance(ident, dict) and set(x) <= {"identifier", "display", "type"}:
                yield (
                    path,
                    "identifier only",
                    {("ident", x.get("type") or "*", ident.get("system"), ident.get("value"))},
                )
            for k, v in x.items():
                if k != "contained":
                    stack.append((v, f"{path}.{k}"))
        elif isinstance(x, list):
            stack.extend((v, path) for v in x)


def _ref_keys(ref: str) -> set[tuple[str, ...]]:
    if "?identifier=" in ref:
        rtype, _, query = ref.partition("?identifier=")
        system, _, value = query.partition("|")
        return {("ident", rtype.rsplit("/", 1)[-1], system, value)}
    if ref.startswith("urn:"):
        return {("url", ref)}
    if ref.startswith("#"):
        return {("contained", ref[1:])}
    parts = [p for p in ref.split("/") if p]
    if "_history" in parts:
        parts = parts[: parts.index("_history")]
    return {("id", "/".join(parts[-2:]))} if len(parts) >= 2 else set()


def _entry_index(bundles: Iterable[dict[str, Any]]) -> set[tuple[str, ...]]:
    """Every key a reference could use to reach an entry anywhere in the cohort."""
    keys: set[tuple[str, ...]] = set()
    for b in bundles:
        for e in b.get("entry", []) or []:
            r = e.get("resource") if isinstance(e, dict) else None
            if not isinstance(r, dict) or not r.get("resourceType"):
                continue
            rtype = r["resourceType"]
            keys.add(("id", f"{rtype}/{r.get('id')}"))
            if e.get("fullUrl"):
                keys.add(("url", e["fullUrl"]))
            for i in _as_list(r.get("identifier")):
                if isinstance(i, dict) and i.get("system") and i.get("value"):
                    keys.add(("ident", rtype, i["system"], i["value"]))
                    keys.add(("ident", "*", i["system"], i["value"]))
    return keys


# ---- compact render (estimate only) ---------------------------------------------------------------
def compact_lines(bundle: dict[str, Any]) -> list[str]:
    """A provisional compact render of one patient's record, for size estimates only.

    One line per resource of care in time order (undated last), with a short per-patient id, the
    date (YYYY-MM-DD), the type, the primary code, its display and any value. Synthea's template
    notes and provider resources are left out. The M7 baselines have their own renderer.
    """
    meds = {}
    for e in bundle.get("entry", []) or []:
        r = (e or {}).get("resource") or {}
        if r.get("resourceType") == "Medication":
            meds[e.get("fullUrl", "")] = r
            meds[f"Medication/{r.get('id')}"] = r
    rows = []
    for r in _resources(bundle):
        rtype = r["resourceType"]
        if rtype in NOT_RECORD or rtype == "DocumentReference":
            continue
        start = _times(r)[0]
        t = parse(start)
        prim = _medication_primary(r, meds) if "medication" in rtype.lower() else _primary(r)
        text = f"{rtype} {_short(prim[0])}|{prim[1]} {prim[2]}" if prim else rtype
        value = ""
        vq = r.get("valueQuantity")
        if isinstance(vq, dict) and "value" in vq:
            value = f" = {vq['value']} {vq.get('unit') or ''}".rstrip()
        elif isinstance(r.get("valueCodeableConcept"), dict):
            cc = r["valueCodeableConcept"]
            value = f" = {cc.get('text') or next(iter(_as_list(cc.get('coding'))), {}).get('display', '')}"
        elif isinstance(r.get("valueString"), str):
            value = f" = {r['valueString']}"
        day = start[:10] if start else "????-??-??"
        rows.append((t is None, t.timestamp() if t else 0.0, r.get("id") or "", day, text + value))
    rows.sort(key=lambda x: (x[0], x[1], x[2]))
    return [f"e{i} {d} {text}" for i, (_, _, _, d, text) in enumerate(rows, 1)]


# ---- collection ----------------------------------------------------------------------------------
def _dist(values: Sequence[float]) -> tuple[float, float, float]:
    if not values:
        return (0, 0, 0)
    return (min(values), statistics.median(values), max(values))


def collect(cohort: Cohort, *, as_of: str = DEFAULT_AS_OF) -> dict[str, Any]:
    as_of_d = date.fromisoformat(as_of)
    g, report = cohort.graph, cohort.report
    patient_bundles = [b for b in cohort.bundles if _patient_of_bundle(b) is not None]
    resources_by_type: Counter[str] = Counter()
    per_patient_type: dict[str, Counter[str]] = {}
    patients: list[dict[str, Any]] = []
    cond_pat: dict[tuple[str, str], set[str]] = defaultdict(set)
    cond_rec: Counter[tuple[str, str]] = Counter()
    drug_pat: dict[tuple[str, str], set[str]] = defaultdict(set)
    drug_rec: Counter[tuple[str, str]] = Counter()
    lab_pat: dict[tuple[str, str], set[str]] = defaultdict(set)
    lab_rec: Counter[tuple[str, str]] = Counter()
    displays: dict[tuple[str, str], str] = {}
    vocab: dict[str, dict[tuple[str, str], set[str]]] = defaultdict(lambda: defaultdict(set))
    ref_fields: Counter[tuple[str, str]] = Counter()
    ref_shapes: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    statuses: dict[str, Counter[str]] = defaultdict(Counter)
    note_types: Counter[tuple[str, str]] = Counter()
    presented_forms = 0
    index = _entry_index(cohort.bundles)
    dangling: Counter[tuple[str, str]] = Counter()
    primary_systems: dict[str, Counter[str]] = defaultdict(Counter)
    multi_coding: Counter[str] = Counter()
    cutoff = years_before(as_of_d, HISTORY_YEARS).isoformat()
    dated_by_type: Counter[str] = Counter()
    before_cutoff: Counter[str] = Counter()
    old_conditions_open = 0  # dated before the cutoff and not abated by it

    for b in cohort.bundles:
        pat = _patient_of_bundle(b)
        pid = f"Patient/{pat['id']}" if pat else None
        meds = {}
        for e in b.get("entry", []) or []:
            r = (e or {}).get("resource") or {}
            if r.get("resourceType") == "Medication":
                meds[e.get("fullUrl", "")] = r
                meds[f"Medication/{r.get('id')}"] = r
        counts: Counter[str] = Counter()
        for r in _resources(b):
            rtype = r["resourceType"]
            resources_by_type[rtype] += 1
            counts[rtype] += 1
            contained = {c.get("id") for c in _as_list(r.get("contained")) if isinstance(c, dict)}
            for path, shape, keys in _references(r):
                ref_fields[(rtype, path)] += 1
                ref_shapes[(rtype, path)][shape] += 1
                if not (keys & index) and not any(k[0] == "contained" and k[1] in contained for k in keys):
                    dangling[(path, shape)] += 1
            if rtype not in NOT_RECORD:
                start = _times(r)[0]
                t = parse(start)
                if t is not None:
                    dated_by_type[rtype] += 1
                    old = t.date().isoformat() < cutoff
                    before_cutoff[rtype] += old
                    if old and rtype == "Condition":
                        end = parse(_times(r)[1])
                        old_conditions_open += end is None or end.date().isoformat() >= cutoff
            if isinstance(r.get("status"), str):
                statuses[rtype][r["status"]] += 1
            if rtype == "DiagnosticReport" and r.get("presentedForm"):
                presented_forms += 1
            if rtype == "DocumentReference" and (p := _primary(r)):
                note_types[(_short(p[0]), p[1])] += 1
                displays.setdefault((_short(p[0]), p[1]), p[2])
            if pid is None:
                continue
            codings = _codings(r)
            ref = (r.get("medicationReference") or {}).get("reference")
            if not codings and ref in meds:  # bound through the referenced Medication, as the converter does
                codings = _codings(meds[ref])
            if codings and rtype != "Patient":
                primary_systems[rtype][_short(codings[0]["system"])] += 1
                multi_coding[rtype] += len(codings) > 1
            prim = _medication_primary(r, meds) if rtype == "MedicationRequest" else _primary(r)
            if prim is None:
                continue
            key = (_short(prim[0]), prim[1])
            displays.setdefault(key, prim[2])
            if rtype == "Condition":
                cond_pat[key].add(pid)
                cond_rec[key] += 1
                vocab["Condition (SNOMED)" if key[0] == "SNOMED" else f"Condition ({key[0]})"][key].add(pid)
            elif rtype == "MedicationRequest":
                drug_pat[key].add(pid)
                drug_rec[key] += 1
                vocab[f"MedicationRequest ({key[0]})"][key].add(pid)
            elif rtype == "Observation":
                cats = {
                    c.get("code")
                    for cc in _as_list(r.get("category"))
                    if isinstance(cc, dict)
                    for c in _as_list(cc.get("coding"))
                    if isinstance(c, dict)
                }
                if "laboratory" in cats:
                    lab_pat[key].add(pid)
                    lab_rec[key] += 1
            elif rtype in ("AllergyIntolerance", "Procedure"):
                vocab[f"{rtype} ({key[0]})"][key].add(pid)
        if pat is not None:
            per_patient_type[pid] = counts
            lines = compact_lines(b)
            chars = sum(len(ln) + 1 for ln in lines)
            patients.append(
                {
                    "id": pid,
                    "age": _age(pat.get("birthDate"), as_of_d),
                    "gender": pat.get("gender") or "unknown",
                    "deceased": bool(pat.get("deceasedDateTime")) or pat.get("deceasedBoolean") is True,
                    "render_lines": len(lines),
                    "render_chars": chars,
                    "render_tokens_est": math.ceil(chars / CHARS_PER_TOKEN),
                }
            )

    # graph side: events per patient, record span, time-chain edges
    events: dict[str, Counter[str]] = {}
    spans: dict[str, tuple[str | None, str | None]] = {}
    for p in patients:
        pid = p["id"]
        c: Counter[str] = Counter()
        seen: set[str] = set()
        starts = []
        for e in g.out_edges(pid):
            if e.provenance.kind is not Kind.ASSERTED or e.dst in seen:
                continue
            seen.add(e.dst)
            n = g.node(e.dst)
            c[n.label] += 1
            t = parse(n.props.get("effective_start"))
            if t is not None:
                starts.append(t)
        events[pid] = c
        spans[pid] = (
            (min(starts).date().isoformat(), max(starts).date().isoformat()) if starts else (None, None)
        )
    performed_by_targets = Counter(g.node(e.dst).label for e in g.edges if e.type == "PERFORMED_BY")
    edges_by_path: Counter[str] = Counter(
        e.provenance.path for e in g.edges if e.provenance.kind is Kind.ASSERTED
    )
    edge_types_by_path: dict[str, set[str]] = defaultdict(set)
    for e in g.edges:
        if e.provenance.kind is Kind.ASSERTED:
            edge_types_by_path[e.provenance.path].add(e.type)
    kinds_by_type: dict[str, set[str]] = defaultdict(set)
    for e in g.edges:
        kinds_by_type[e.type].add(e.provenance.kind.value)
    stubs = Counter(
        _ref_shape(str(n.props.get("reference", ""))) for n in g.nodes if n.props.get("unresolved")
    )
    record_nodes = [n for n in g.nodes if n.props.get("resource_type") and n.label not in NOT_RECORD]
    undated = sorted(n.label for n in record_nodes if not n.props.get("effective_start"))
    bad_times = sum(
        1 for n in g.nodes if n.props.get("effective_start") and parse(n.props["effective_start"]) is None
    )
    note_nodes = [n for n in g.nodes_by_label("Note")]
    return {
        "as_of": as_of,
        "bundles": len(cohort.bundles),
        "patient_bundles": len(patient_bundles),
        "resources_by_type": resources_by_type,
        "per_patient_type": per_patient_type,
        "patients": sorted(patients, key=lambda p: p["id"]),
        "events": events,
        "spans": spans,
        "graph": g.stats(),
        "kinds_by_type": kinds_by_type,
        "time_edges": g.meta.get("time_edges", {}),
        "report": report.to_dict(),
        "top": {
            "conditions": (cond_pat, cond_rec),
            "drugs": (drug_pat, drug_rec),
            "labs": (lab_pat, lab_rec),
        },
        "displays": displays,
        "vocab": vocab,
        "ref_fields": ref_fields,
        "ref_shapes": ref_shapes,
        "edges_by_path": edges_by_path,
        "edge_types_by_path": edge_types_by_path,
        "performed_by_targets": performed_by_targets,
        "stubs": stubs,
        "statuses": statuses,
        "note_types": note_types,
        "presented_forms": presented_forms,
        "note_nodes": len(note_nodes),
        "note_text_chars": [len(n.props.get("text", "")) for n in note_nodes],
        "undated": Counter(undated),
        "dangling": dangling,
        "primary_systems": primary_systems,
        "multi_coding": multi_coding,
        "history_cutoff": cutoff,
        "dated_by_type": dated_by_type,
        "before_cutoff": before_cutoff,
        "old_conditions_open": old_conditions_open,
        "dated": sum(1 for n in g.nodes if n.props.get("effective_start")),
        "bad_times": bad_times,
    }


# ---- rendering -----------------------------------------------------------------------------------
def _n(x: float) -> str:
    if isinstance(x, float) and not x.is_integer():
        return f"{x:,.1f}"
    return f"{int(x):,}"


def _table(head: Sequence[str], rows: Iterable[Sequence[Any]], align: str = "") -> list[str]:
    align = align or "l" + "r" * (len(head) - 1)
    sep = ["---:" if a == "r" else "---" for a in align]
    out = ["| " + " | ".join(head) + " |", "| " + " | ".join(sep) + " |"]
    for r in rows:
        out.append("| " + " | ".join(_n(c) if isinstance(c, int | float) else str(c) for c in r) + " |")
    return out


def _md(text: str) -> str:
    return text.replace("|", "\\|")


def _top_rows(pat: dict[tuple[str, str], set[str]], rec: Counter[tuple[str, str]], displays: dict) -> list:
    keys = sorted(pat, key=lambda k: (-len(pat[k]), -rec[k], k))[:TOP_N]
    return [
        (i, _md(displays.get(k, "")), f"`{k[0]}|{k[1]}`", len(pat[k]), rec[k]) for i, k in enumerate(keys, 1)
    ]


def render(stats: dict[str, Any], *, source: str) -> str:
    s = stats
    pats = s["patients"]
    n_pat = len(pats)
    total_res = sum(s["resources_by_type"].values())
    out: list[str] = [
        "# Cohort statistics",
        "",
        f"Generated by `medigraph cohort-stats {source}`. Do not edit by hand:",
        "a test regenerates this file and compares it.",
        "",
        "**All data here is synthetic, generated by [Synthea](https://github.com/synthetichealth/synthea).",
        "These are not real people.** Nothing here is clinically validated.",
        "",
        f"- Bundles: {s['bundles']} ({s['patient_bundles']} patient bundles, "
        f"{s['bundles'] - s['patient_bundles']} provider bundles); {total_res:,} resources.",
        f"- Graph: {s['graph']['nodes']:,} nodes and {s['graph']['edges']:,} edges.",
        f"- Ages are on {s['as_of']}, the Synthea reference date.",
        "",
        "## Patients by age band and gender",
        "",
    ]
    genders = sorted({p["gender"] for p in pats})
    bands = [f"{lo}-{hi}" for lo, hi in AGE_BANDS] + ["other", "unknown"]
    rows = []
    for band in bands:
        in_band = [p for p in pats if _band(p["age"]) == band]
        if not in_band and band in ("other", "unknown"):
            continue
        rows.append([band, *[sum(p["gender"] == gd for p in in_band) for gd in genders], len(in_band)])
    rows.append(["all", *[sum(p["gender"] == gd for p in pats) for gd in genders], n_pat])
    out += _table(["age band", *genders, "patients"], rows)
    ages = [p["age"] for p in pats if p["age"] is not None]
    out += [
        "",
        f"Age range {min(ages)}-{max(ages)}, median {_n(statistics.median(ages))}. "
        f"Deceased: {sum(p['deceased'] for p in pats)}.",
        "",
        "## Resources by type",
        "",
        "Per-patient figures are over the patient bundles only.",
        "",
    ]
    rows = []
    for rtype, count in sorted(s["resources_by_type"].items(), key=lambda kv: (-kv[1], kv[0])):
        per = [s["per_patient_type"][p["id"]].get(rtype, 0) for p in pats]
        if any(per):
            lo, med, hi = _dist(per)
            rows.append([rtype, count, sum(1 for v in per if v), lo, med, hi])
        else:
            rows.append([rtype, count, "n/a", "n/a", "n/a", "n/a"])
    out += _table(["resource type", "resources", "patients with any", "min", "median", "max"], rows)

    g = s["graph"]
    out += [
        "",
        "## Graph",
        "",
        "Built with `medigraph build` defaults (billing resources skipped, time edges on).",
        "",
    ]
    out += ["### Nodes by label", ""]
    out += _table(["label", "nodes"], sorted(g["nodes_by_label"].items(), key=lambda kv: (-kv[1], kv[0])))
    out += ["", "### Edges by type", ""]
    out += _table(
        ["edge type", "edges", "kind"],
        [
            (t, c, ", ".join(sorted(s["kinds_by_type"][t])))
            for t, c in sorted(g["edges_by_type"].items(), key=lambda kv: (-kv[1], kv[0]))
        ],
    )
    out += ["", "### Edges by kind", ""]
    out += _table(["kind", "edges"], sorted(g["edges_by_kind"].items()))
    te = s["time_edges"]
    pbt = ", ".join(f"{lab} {c:,}" for lab, c in sorted(s["performed_by_targets"].items()))
    out += [
        "",
        f"Time edges: {te.get('PRECEDES', 0):,} `PRECEDES`, "
        f"{te.get('NEXT_IN_SERIES', 0):,} `NEXT_IN_SERIES`; "
        f"{te.get('undated_skipped', 0)} undated and {te.get('negated_skipped', 0)} negated events skipped.",
        "",
        f"`PERFORMED_BY` targets by label: {pbt}. The `Patient` targets are CareTeam participants: Synthea",
        "lists the patient as a member of their own care team.",
    ]

    out += [
        "",
        "## Events per patient",
        "",
        "Event nodes linked from each patient by an asserted patient edge. Render lines and estimated tokens",
        f"use the provisional compact render (one line per resource of care, notes left out) at about "
        f"{CHARS_PER_TOKEN} characters per token: an estimate, not a measurement.",
        "",
    ]
    cols = ["Encounter", "Condition", "Observation", "MedicationRequest", "Procedure", "Note"]
    rows = []
    for p in pats:
        ev = s["events"][p["id"]]
        first, last = s["spans"][p["id"]]
        rows.append(
            [
                f"`{p['id'].split('/', 1)[1][:8]}`",
                p["age"] if p["age"] is not None else "?",
                p["gender"],
                *[ev.get(c, 0) for c in cols],
                sum(ev.values()),
                f"{first[:4] if first else '?'}-{last[:4] if last else '?'}",
                p["render_lines"],
                p["render_tokens_est"],
            ]
        )
    out += _table(
        ["patient", "age", "gender", "encounters", "conditions", "observations", "med. requests",
         "procedures", "notes", "all events", "span", "render lines", "est. tokens"],
        rows,
        align="lllrrrrrrrlrr",
    )  # fmt: skip
    totals = [sum(s["events"][p["id"]].values()) for p in pats]
    toks = [p["render_tokens_est"] for p in pats]
    lo, med, hi = _dist(totals)
    tlo, tmed, thi = _dist(toks)
    over = ", ".join(f"{sum(t > th for t in toks)} over {th:,}" for th in TOKEN_THRESHOLDS)
    out += [
        "",
        f"All events per patient: min {_n(lo)}, median {_n(med)}, max {_n(hi)}. "
        f"Estimated tokens per record: min {_n(tlo)}, median {_n(tmed)}, max {_n(thi)} ({over}).",
    ]

    names = {
        "conditions": "Condition",
        "drugs": "MedicationRequest",
        "labs": "Observation, category laboratory",
    }
    for key, title in (("conditions", "conditions"), ("drugs", "drugs"), ("labs", "labs")):
        pat, rec = s["top"][key]
        out += [
            "",
            f"## Top {TOP_N} {title}",
            "",
            f"{names[key]}, by primary coding (the first coding), ranked by patients, then records.",
            "",
        ]
        out += _table(
            ["#", "display", "code", "patients", "records"], _top_rows(pat, rec, s["displays"]), "rllrr"
        )

    r = s["report"]
    total_refs = sum(s["ref_fields"].values())
    out += ["", "## Unresolved references", ""]
    if s["stubs"]:
        out += _table(["reference shape", "unresolved"], sorted(s["stubs"].items()))
    else:
        out += [
            f"None. All {total_refs:,} references in the bundles were either resolved or not used for edges."
        ]
    dang = s["dangling"]
    out += [
        "",
        "Raw check, independent of the converter: every Reference in the bundles was looked up against",
        "every entry in the cohort (fullUrl, `Type/id`, conditional and identifier references), whether or",
        f"not the converter uses that field. References that reach no entry: {sum(dang.values())}.",
    ]
    if dang:
        rows = [(f"`{p}`", sh, c) for (p, sh), c in sorted(dang.items())]
        out += ["", *_table(["field", "shape", "references"], rows)]
    excl = r.get("references_to_excluded") or {}
    out += [
        "",
        f"References to excluded resource types: {sum(excl.values())}. "
        f"Entries without a resource: {r.get('entries_without_resource', 0)}.",
        "",
        "## Duplicates, entered-in-error and negated records",
        "",
    ]
    rows = [
        ("duplicate resources (same type and id)", sum(r["resources_duplicated"].values())),
        ("entered-in-error (skipped)", sum(r["resources_entered_in_error"].values())),
        ("negated (`not-done`, `doNotPerform`, ...)", sum(r["resources_negated"].values())),
        ("resources given a synthetic id", sum(r["resources_synthetic_id"].values())),
        ("resources skipped by type", ", ".join(f"{k} {v}" for k, v in r["resources_skipped"].items()) or 0),
    ]
    out += _table(["what", "count"], rows)
    out += ["", "Status values by resource type:", ""]
    out += _table(
        ["resource type", "status values"],
        [
            (rt, ", ".join(f"`{k}` {v:,}" for k, v in sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))))
            for rt, c in sorted(s["statuses"].items())
        ],
        "ll",
    )

    chars = s["note_text_chars"]
    clo, cmed, chi = _dist(chars)
    per_note = [s["per_patient_type"][p["id"]].get("DocumentReference", 0) for p in pats]
    nlo, nmed, nhi = _dist(per_note)
    out += [
        "",
        "## Synthea notes",
        "",
        f"- DocumentReference notes: {s['resources_by_type'].get('DocumentReference', 0):,} "
        f"({_n(nlo)}-{_n(nhi)} per patient, median {_n(nmed)}); Note nodes: {s['note_nodes']:,}.",
        f"- Note text decoded: {r['notes_decoded']:,}; undecodable: {r['notes_undecodable']}; "
        f"attachment URL unresolved: {r['notes_url_unresolved']}.",
        f"- Note length in characters: min {_n(clo)}, median {_n(cmed)}, max {_n(chi)}.",
        f"- DiagnosticReport `presentedForm` copies left in the bundles: {s['presented_forms']} "
        "(the slimming step removes them where a DocumentReference carries the same text).",
        "- Note types: "
        + ", ".join(
            f"`{k[0]}|{k[1]}` {_md(s['displays'].get(k, ''))} ({v:,})"
            for k, v in sorted(s["note_types"].items())
        )
        + ".",
        "- Synthea's notes are template text built from the same structured record, so they add no facts",
        "  of their own. medigraph keeps them as Note nodes and does not extract from them by default.",
    ]

    out += [
        "",
        "## Reference fields Synthea fills",
        "",
        "Every element in the bundles that holds a Reference, and the graph edges whose provenance path is",
        'that element. "none" means no edge carries that path: either the converter does not use the field,',
        "or the same edge (source, type, target) was already made from another field and kept its first",
        "provenance. `CareTeam.managingOrganization` is the second case: the organization is also a",
        "`CareTeam.participant.member`.",
        "",
    ]
    rows = []
    for key in sorted(s["ref_fields"]):
        rtype, path = key
        shapes = ", ".join(f"{sh} {c:,}" for sh, c in sorted(s["ref_shapes"][key].items()))
        made = {p: c for p, c in s["edges_by_path"].items() if p == path or p.startswith(path + "→")}
        etypes = sorted({t for p in made for t in s["edge_types_by_path"][p]})
        rows.append(
            [
                f"`{path}`",
                s["ref_fields"][key],
                shapes,
                ", ".join(etypes) or "none",
                sum(made.values()) or "none",
            ]
        )
    out += _table(["field", "references", "shapes", "edge types", "edges"], rows, "lrllr")

    out += [
        "",
        "## Candidate note-vocabulary codes (for D18)",
        "",
        "Distinct primary codes already in the cohort FHIR, by where they occur. A code can carry an",
        "injected note-only fact only for a patient whose structured record lacks it, so the last columns",
        f"count codes that at least 1 and at least 5 of the {n_pat} patients lack. Codes from Synthea's",
        "module JSON are not counted here.",
        "",
    ]
    rows = []
    for group in sorted(s["vocab"]):
        codes = s["vocab"][group]
        lacking = [n_pat - len(v) for v in codes.values()]
        rows.append([group, len(codes), sum(x >= 1 for x in lacking), sum(x >= 5 for x in lacking)])
    out += _table(["group", "distinct codes", "lacked by >= 1 patient", "lacked by >= 5 patients"], rows)
    tags: Counter[str] = Counter()
    for k in s["vocab"].get("Condition (SNOMED)", {}):
        disp = s["displays"].get(k, "")
        tags[disp.rsplit("(", 1)[-1].rstrip(")") if disp.endswith(")") and "(" in disp else "no tag"] += 1
    out += [
        "",
        "SNOMED Condition codes by semantic tag: "
        + ", ".join(f"{t} {c}" for t, c in sorted(tags.items(), key=lambda kv: (-kv[1], kv[0])))
        + ".",
    ]
    out += [
        "",
        "## Code systems",
        "",
        "System of the primary coding (the first coding of the element the converter binds), and how many",
        "records carry more than one coding there (each coding becomes its own `CODED_AS` edge).",
        "",
    ]
    out += _table(
        ["resource type", "primary coding system", "records with more than one coding"],
        [
            (
                rt,
                ", ".join(f"{k} {v:,}" for k, v in sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))),
                s["multi_coding"][rt],
            )
            for rt, c in sorted(s["primary_systems"].items())
        ],
        "llr",
    )
    out += [
        "",
        "## History window",
        "",
        f"Synthea ran with `exporter.years_of_history={HISTORY_YEARS}`, yet records of care dated before",
        f"{s['history_cutoff']} remain. Of the {s['before_cutoff']['Condition']:,} conditions among them, "
        f"{s['old_conditions_open']:,} had not abated by {s['history_cutoff']}.",
        "",
    ]
    out += _table(
        ["resource type", "dated records", f"before {s['history_cutoff']}"],
        [(rt, n, s["before_cutoff"][rt]) for rt, n in sorted(s["dated_by_type"].items())],
    )
    und = s["undated"]
    out += [
        "",
        "## Times",
        "",
        f"{s['dated']:,} nodes keep a FHIR time string in `effective_start`; {s['bad_times']} of them",
        "fail to parse to a UTC instant (partial dates take their earliest instant). Record nodes with no",
        "start time: " + (", ".join(f"{k} {v}" for k, v in sorted(und.items())) or "none") + ".",
        "",
    ]
    return "\n".join(out)


def cohort_stats_markdown(cohort: Cohort, *, source: str, as_of: str = DEFAULT_AS_OF) -> str:
    return render(collect(cohort, as_of=as_of), source=source)
