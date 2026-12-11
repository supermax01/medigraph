"""M8 PrimeKG link, on the hand-made synthetic fixture tests/fixtures/primekg_mini.csv (D27: no PrimeKG
rows are committed). Checks the ingredient parser, contraindications only where a contraindication row
exists, reverse-direction copies collapsed, KNOWLEDGE provenance on every new edge, and that the input
graph (object and file) is never changed."""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import zlib
from pathlib import Path

import pytest

from medigraph import cli, neo4j_io, primekg
from medigraph.graph import Graph, Kind, Provenance
from tests.conftest import FIX, ROOT

MINI = FIX / "primekg_mini.csv"
PRIMEKG_MD = ROOT / "docs" / "primekg.md"


def _doc_text(path: Path) -> str:
    """The file's text with every run of whitespace (line breaks included) collapsed to one space."""
    return " ".join(path.read_text(encoding="utf-8").split())


def _doc_section(path: Path, heading: str) -> str:
    """The lines of a markdown file from ``heading`` to the next heading of the same or a higher level."""
    lines = path.read_text(encoding="utf-8").splitlines()
    start = lines.index(heading)
    level = len(heading) - len(heading.lstrip("#"))
    out = []
    for line in lines[start + 1 :]:
        if line.startswith("#") and len(line) - len(line.lstrip("#")) <= level:
            break
        out.append(line)
    return "\n".join(out)


P = "Patient/p1"
RX_URI, SCT_URI = primekg.RXNORM, primekg.SNOMED


def rx(code: str) -> str:
    return f"Concept/RXNORM|{code}"


def sct(code: str) -> str:
    return f"Concept/SNOMED|{code}"


DRUGS = {  # RxNorm-shaped displays around the fixture's invented drug names
    "1001": "Testamycin 10 MG Oral Tablet",
    "1002": "24 HR Fictorol 25 MG Extended Release Oral Tablet [Fakebrand]",
    "1003": "Fictorol succinate 50 MG Oral Tablet",  # salt form: no exact match, by design
    "1004": "Mockazole 5 MG / Placebex 10 MG Oral Tablet",
    "1005": "Shamprofen",
    "1006": "Dummydine 1 MG/ML Injectable Solution",
}
CONDITIONS = {  # SNOMED-shaped displays, each coding a Condition
    "2001": "Fictional fever (disorder)",
    "2002": "Imaginary itch (finding)",
    "2003": "Pretend palsy (disorder)",
    "2004": "Made-up malaise (disorder)",
    "2005": "synthetic syndrome x (disorder)",  # PrimeKG writes "Synthetic Syndrome X"
    "2006": "Doubled disease (disorder)",  # two PrimeKG diseases share this name
    "2007": "Not in the fixture (disorder)",
}


def hand_graph() -> Graph:
    """A one-patient graph built directly (no FHIR): drug and condition concepts, Conditions with
    onset/end times, and prescriptions, one of them a "do not prescribe" record."""
    g = Graph()
    g.add_node(P, "Patient", gender="female")

    def prov(src: str, path: str) -> Provenance:
        return Provenance(Kind.ASSERTED, src, path)

    for code, display in DRUGS.items():
        g.add_node(rx(code), "Concept", system="RXNORM", system_uri=RX_URI, code=code, display=display)
    for code, display in CONDITIONS.items():
        g.add_node(sct(code), "Concept", system="SNOMED", system_uri=SCT_URI, code=code, display=display)
    # PrimeKG has "fictional fever, severe", but this concept codes a Procedure, not a Condition
    g.add_node(sct("2999"), "Concept", system="SNOMED", system_uri=SCT_URI, code="2999",
               display="Fictional fever, severe (disorder)")  # fmt: skip
    g.add_node("Procedure/x", "Procedure", effective_start="2020-01-01")
    g.add_edge(P, "UNDERWENT", "Procedure/x", prov("Procedure/x", "Procedure.subject"))
    g.add_edge("Procedure/x", "CODED_AS", sct("2999"), prov("Procedure/x", "Procedure.code"))
    times = {  # condition: (onset, end)
        "2001": ("2020-01-01T00:00:00Z", None),
        "2002": ("2020-01-01T00:00:00Z", "2020-06-01T00:00:00Z"),  # ended before the prescriptions
        "2003": ("2020-01-01T00:00:00+02:00", None),
        "2004": ("2020-02-01", None),
        "2005": ("2020-01-01T00:00:00Z", None),
        "2006": ("2022-01-01T00:00:00Z", None),  # starts after the prescriptions
        "2007": ("2020-01-01T00:00:00Z", None),
    }
    for code, (onset, end) in times.items():
        cid = f"Condition/c{code}"
        g.add_node(cid, "Condition", effective_start=onset, effective_end=end)
        g.add_edge(P, "HAS_CONDITION", cid, prov(cid, "Condition.subject"))
        g.add_edge(cid, "CODED_AS", sct(code), prov(cid, "Condition.code"), primary=True)
    meds = {  # request: (drug code, start, negated)
        "m1": ("1001", "2021-01-01T00:00:00Z", False),
        "m2": ("1002", "2021-01-01T00:00:00Z", False),
        "m3": ("1001", "2021-03-01T00:00:00Z", True),  # a "do not prescribe" record
        "m4": ("1004", "2021-01-01T00:00:00Z", False),
        "m5": ("1003", "2021-01-01T00:00:00Z", False),
    }
    for mid, (code, start, negated) in meds.items():
        nid = f"MedicationRequest/{mid}"
        g.add_node(nid, "MedicationRequest", effective_start=start, negated=negated or None)
        g.add_edge(
            P, "NOT_PRESCRIBED" if negated else "PRESCRIBED", nid, prov(nid, "MedicationRequest.subject")
        )
        g.add_edge(nid, "CODED_AS", rx(code), prov(nid, "MedicationRequest.medicationCodeableConcept"))
    return g


@pytest.fixture(scope="module")
def kg() -> primekg.KGSubset:
    return primekg.read_kg(MINI)


@pytest.fixture(scope="module")
def linked(kg) -> primekg.LinkResult:
    return primekg.link(hand_graph(), kg)


# ---- the ingredient parser and disease names ---------------------------------------------------------
COUGH_SYRUP = (
    "Acetaminophen 21.7 MG/ML / Dextromethorphan Hydrobromide 1 MG/ML / doxylamine succinate 0.417 MG/ML "
    "Oral Solution"
)
INSULIN_MIX = (
    "insulin isophane, human 70 UNT/ML / insulin, regular, human 30 UNT/ML Injectable Suspension [Humulin]"
)
LEVORA = (
    "{21 (ethinyl estradiol 0.03 MG / levonorgestrel 0.15 MG Oral Tablet) / "
    "7 (inert ingredients 1 MG Oral Tablet) } Pack [Levora 0.15/30 28 Day]"
)
TRINESSA = (
    "{7 (ethinyl estradiol 0.035 MG / norgestimate 0.18 MG Oral Tablet) / "
    "7 (ethinyl estradiol 0.035 MG / norgestimate 0.215 MG Oral Tablet) } Pack [Trinessa 28 Day]"
)


@pytest.mark.parametrize(
    "display,expected",
    [
        ("lisinopril 10 MG Oral Tablet", ("lisinopril",)),
        ("24 HR metoprolol succinate 50 MG Extended Release Oral Tablet [Toprol]", ("metoprolol succinate",)),
        ("0.4 ML Enoxaparin sodium 100 MG/ML Prefilled Syringe", ("Enoxaparin sodium",)),
        ("120 ACTUAT fluticasone propionate 0.11 MG/ACTUAT Metered Dose Inhaler [Flovent]",
         ("fluticasone propionate",)),
        ("NDA020503 200 ACTUAT Albuterol 0.09 MG/ACTUAT Metered Dose Inhaler", ("Albuterol",)),
        ("levonorgestrel 0.000813 MG/HR Intrauterine System [Liletta]", ("levonorgestrel",)),
        ("doxycycline hyclate 100 MG", ("doxycycline hyclate",)),
        ("Aspirin", ("Aspirin",)),
        ("aspirin 81 MG Oral Capsule [Vazalore]", ("aspirin",)),
        ("25 ML protamine sulfate (USP) 10 MG/ML Injection", ("protamine sulfate (USP)",)),
        ("Acetaminophen 325 MG / Oxycodone Hydrochloride 10 MG Oral Tablet [Percocet]",
         ("Acetaminophen", "Oxycodone Hydrochloride")),
        (COUGH_SYRUP, ("Acetaminophen", "Dextromethorphan Hydrobromide", "doxylamine succinate")),
        (INSULIN_MIX, ("insulin isophane, human", "insulin, regular, human")),
        (LEVORA, ("ethinyl estradiol", "levonorgestrel", "inert ingredients")),
        (TRINESSA, ("ethinyl estradiol", "norgestimate")),  # a repeated ingredient is listed once
        ("Hydrocortisone 10 MG/ML Topical Cream", ("Hydrocortisone",)),
        ("", ()),
        (None, ()),
    ],
)  # fmt: skip
def test_ingredient_parser(display, expected) -> None:
    assert primekg.ingredients(display) == expected


@pytest.mark.parametrize(
    "display,expected",
    [
        ("Essential hypertension (disorder)", "Essential hypertension"),
        ("Severe anxiety (panic) (finding)", "Severe anxiety (panic)"),
        ("Severe anxiety (panic)", "Severe anxiety (panic)"),  # "(panic)" is not a semantic tag
        ("Sprain (morphologic abnormality)", "Sprain"),
        ("Gout", "Gout"),
        (None, ""),
    ],
)
def test_disease_name_drops_only_a_semantic_tag(display, expected) -> None:
    assert primekg.disease_name(display) == expected


# ---- reading kg.csv ----------------------------------------------------------------------------------
def test_fixture_is_labelled_synthetic() -> None:
    rows = MINI.read_text(encoding="utf-8").splitlines()
    assert rows[0] == ",".join(primekg.HEADER) and len(rows) == 41  # header + 40 rows (D27)
    kg = primekg.read_kg(MINI)
    for n in [*kg.drugs.values(), *kg.diseases.values()]:
        assert n.source == "SYNTHETIC" and n.id.startswith("SYN-")
    assert "synthetic" in (FIX / "primekg_mini.md").read_text(encoding="utf-8").lower()


def test_read_kg_keeps_drugs_diseases_and_contraindication_pairs(kg) -> None:
    assert {n.name for n in kg.drugs.values()} == {
        "Testamycin", "Fictorol", "Mockazole", "Placebex", "Shamprofen", "Dummydine", "Unusedine",
        "Lonelyzine",  # only in a drug_drug row: drug nodes come from every relation
    }  # fmt: skip
    assert len(kg.diseases) == 9
    assert all(n.type == "drug" for n in kg.drugs.values())
    assert all(n.type == "disease" for n in kg.diseases.values())
    assert kg.contraindications == {
        ("100", "200"), ("101", "201"), ("101", "202"), ("101", "207"), ("102", "203"), ("103", "204"),
        ("104", "205"), ("105", "206"), ("106", "200"),
    }  # fmt: skip
    assert ("103", "200") not in kg.contraindications  # Placebex / fictional fever: indication only


def test_reverse_direction_copies_are_collapsed(kg) -> None:
    c = kg.counts
    assert c["contraindication_rows"] == 16 and c["contraindication_pairs"] == 9
    assert (c["forward_rows"], c["reverse_rows"]) == (9, 7)
    assert c["duplicate_rows_collapsed"] == 7  # 6 reverse copies + 1 repeated forward row
    assert c["same_direction_repeats"] == 1
    assert (c["pairs_both_directions"], c["pairs_forward_only"], c["pairs_reverse_only"]) == (6, 2, 1)
    assert c["other_type_rows"] == 0 and c["rows"] == 40


def _write(tmp_path, *rows: str):
    p = tmp_path / "kg.csv"
    p.write_text("\n".join([",".join(primekg.HEADER), *rows]) + "\n", encoding="utf-8")
    return p


def test_read_kg_rejects_bad_files(tmp_path) -> None:
    bad = tmp_path / "bad.csv"
    bad.write_text("a,b,c\n1,2,3\n", encoding="utf-8")
    with pytest.raises(primekg.PrimeKGError, match="header"):
        primekg.read_kg(bad)
    with pytest.raises(primekg.PrimeKGError, match="fields"):
        primekg.read_kg(_write(tmp_path, "contraindication,contraindication,1,D1,drug,A,S"))
    with pytest.raises(primekg.PrimeKGError, match="differs"):
        first = "indication,indication,1,D1,drug,A,S,2,X1,disease,b,S"
        primekg.read_kg(_write(tmp_path, first, first.replace(",A,", ",Other,")))


def test_contraindication_between_other_types_is_counted_not_kept(tmp_path) -> None:
    kg = primekg.read_kg(
        _write(tmp_path, "contraindication,contraindication,2,X1,disease,b,S,3,X2,disease,c,S")
    )
    assert kg.contraindications == set() and kg.counts["other_type_rows"] == 1


# ---- linking -----------------------------------------------------------------------------------------
def test_contraindicates_only_where_a_contraindication_row_exists(linked) -> None:
    got = {(e.src, e.dst) for e in linked.graph.edges if e.type == "CONTRAINDICATES"}
    assert got == {
        (rx("1001"), sct("2001")),  # Testamycin / fictional fever (both directions + a repeat)
        (rx("1002"), sct("2002")),  # Fictorol (24 HR prefix, brand) / imaginary itch
        (rx("1002"), sct("2006")),  # Fictorol / doubled disease (row with one of the two "doubled")
        (rx("1004"), sct("2003")),  # combination: Mockazole / pretend palsy (forward row only)
        (rx("1004"), sct("2004")),  # combination: Placebex / made-up malaise (reverse row only)
        (rx("1005"), sct("2005")),  # Shamprofen / Synthetic Syndrome X (case differs)
    }
    # Placebex / fictional fever has only an indication row; the salt form and the Procedure-only
    # concept never link; Dummydine's disease and Unusedine are not in the graph
    assert (rx("1004"), sct("2001")) not in got
    assert not any(src == rx("1003") or dst == sct("2999") for src, dst in got)
    # one PrimeKG pair per edge, even where PrimeKG stored the pair three times
    edge = next(e for e in linked.graph.out_edges(rx("1001"), "CONTRAINDICATES"))
    assert edge.props["via"] == ["PrimeKG/SYNTHETIC:SYN-D1|PrimeKG/SYNTHETIC:SYN-X1"]


def test_cross_refs_and_summary(linked) -> None:
    g = linked.graph
    refs = {(e.src, g.node(e.dst).props["name"]) for e in g.edges if e.type == "CROSS_REF"}
    assert refs == {
        (rx("1001"), "Testamycin"), (rx("1002"), "Fictorol"), (rx("1004"), "Mockazole"),
        (rx("1004"), "Placebex"), (rx("1005"), "Shamprofen"), (rx("1006"), "Dummydine"),
        (sct("2001"), "fictional fever"), (sct("2002"), "imaginary itch"), (sct("2003"), "pretend palsy"),
        (sct("2004"), "made-up malaise"), (sct("2005"), "Synthetic Syndrome X"),
        (sct("2006"), "doubled disease"),
    }  # fmt: skip
    assert len(g.out_edges(sct("2006"), "CROSS_REF")) == 2  # both PrimeKG nodes named "doubled disease"
    s = linked.summary
    assert (s["drugs"]["rxnorm_concepts"], s["drugs"]["linked"]) == (6, 5)
    assert (s["diseases"]["snomed_condition_concepts"], s["diseases"]["linked"]) == (7, 6)
    assert s["diseases"]["matched_more_than_one_primekg_disease"] == 1
    assert s["added"] == {"primekg_nodes": 13, "cross_ref_edges": 13, "contraindicates_edges": 6}
    assert s["note"] == "synthetic data, not clinical advice"
    assert g.meta["primekg"] == s and s["rule"] == "exact-name-v1" and s["source"] == "PrimeKG kg.csv"


def test_every_new_edge_is_knowledge_with_provenance(linked) -> None:
    before, after = hand_graph(), linked.graph
    old = {e.key: e.to_dict() for e in before.edges}
    new = [e for e in after.edges if e.key not in old]
    assert new and {e.type for e in new} == {"CROSS_REF", "CONTRAINDICATES"}
    for e in new:
        p = e.provenance
        assert p.kind is Kind.KNOWLEDGE and p.source == "PrimeKG kg.csv" and p.rule == "exact-name-v1"
        assert p.path
    kept = {e.key: e.to_dict() for e in after.edges if e.key in old}
    assert kept == old  # every input edge is still there, unchanged
    new_nodes = [n for n in after.nodes if n.id not in before]
    assert new_nodes and {n.label for n in new_nodes} == {"PrimeKG"}
    assert all(after.node(n.id).to_dict() == n.to_dict() for n in before.nodes)


def test_link_does_not_change_the_graph_object(kg) -> None:
    g = hand_graph()
    before = json.dumps(g.to_dict(), sort_keys=True)
    sha = g.content_sha256()
    result = primekg.link(g, kg)
    assert json.dumps(g.to_dict(), sort_keys=True) == before and g.content_sha256() == sha
    assert result.graph.content_sha256() != sha


def test_cli_link_writes_a_separate_file_and_leaves_the_input_unchanged(tmp_path, capsys) -> None:
    src = tmp_path / "in.json"
    hand_graph().write_json(src)
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    out, links = tmp_path / "linked.json", tmp_path / "links.json"
    argv = ["link", "primekg", str(src), "--kg", str(MINI), "-o", str(out), "--links-out", str(links)]
    assert cli.main(argv) == 0
    summary = json.loads(capsys.readouterr().out)
    assert hashlib.sha256(src.read_bytes()).hexdigest() == digest  # the input file is unchanged
    assert summary["input_graph_sha256"] == Graph.read_json(src).content_sha256()
    assert summary["output_graph_sha256"] == Graph.read_json(out).content_sha256()
    assert summary["kg"]["matches_dataverse_md5"] is False  # the fixture is not PrimeKG's file
    assert summary["added"]["contraindicates_edges"] == 6
    dumped = json.loads(links.read_text(encoding="utf-8"))
    assert dumped["reviewed"] is False and len(dumped["cross_refs"]) == 13
    # writing over the input is refused, and the file stays as it was
    assert cli.main(["link", "primekg", str(src), "--kg", str(MINI), "-o", str(src)]) == 2
    assert "separate file" in capsys.readouterr().err
    assert hashlib.sha256(src.read_bytes()).hexdigest() == digest
    assert cli.main(["link", "primekg", str(src), "--kg", str(tmp_path / "none.csv"), "-o", str(out)]) == 2


def test_links_out_cannot_overwrite_inputs(tmp_path, capsys) -> None:
    """Finding: "`--links-out` can overwrite the input graph (or the `-o` output, or kg.csv), even though
    the docs say GRAPH is never written". Any two of GRAPH, --kg, -o and --links-out naming the same
    file (directly, by another spelling or through a symlink) are refused before anything is written."""
    src = tmp_path / "in.json"
    hand_graph().write_json(src)
    kg = tmp_path / "kg.csv"
    shutil.copyfile(MINI, kg)
    digests = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in (src, kg)}
    out, links = tmp_path / "out.json", tmp_path / "links.json"
    alias = tmp_path / "alias.json"
    alias.symlink_to(src)
    (tmp_path / "sub").mkdir()

    def run(graph, kg_path, output, links_out=None) -> int:
        argv = ["link", "primekg", str(graph), "--kg", str(kg_path), "-o", str(output)]
        return cli.main([*argv, "--links-out", str(links_out)] if links_out else argv)

    cases = [
        (src, kg, out, src),  # --links-out == GRAPH: the reproduced overwrite
        (src, kg, out, alias),  # the same, through a symlink
        (src, kg, out, tmp_path / "sub" / ".." / "in.json"),  # the same, spelled differently
        (src, kg, out, out),  # --links-out == -o
        (src, kg, kg),  # -o == --kg
        (src, kg, out, kg),  # --links-out == --kg
        (src, src, out),  # --kg == GRAPH
    ]
    for case in cases:
        assert run(*case) == 2, case
        assert "are the same file" in capsys.readouterr().err
        assert {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in (src, kg)} == digests
        assert not out.exists() and not links.exists()  # refused before anything was written
    assert run(src, kg, out, links) == 0  # four different files: fine
    assert {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in (src, kg)} == digests
    assert out.is_file() and links.is_file()


def test_relinking_is_refused_and_added_counts_new_edges(linked, kg, tmp_path, capsys) -> None:
    """Finding: "Linking an already-linked graph reports CROSS_REF and CONTRAINDICATES edges 'added' that
    were not added". An already-linked graph (PrimeKG nodes or meta.primekg) is refused, and the summary's
    added counts are edge-count differences between the output and the input graph."""
    with pytest.raises(primekg.PrimeKGError, match="already linked"):
        primekg.link(linked.graph, kg)
    only_meta = hand_graph()
    only_meta.meta["primekg"] = {"note": "from an earlier link"}
    with pytest.raises(primekg.PrimeKGError, match="already linked"):
        primekg.link(only_meta, kg)
    only_node = hand_graph()
    only_node.add_node("PrimeKG/SYNTHETIC:SYN-D1", "PrimeKG", name="Testamycin")
    with pytest.raises(primekg.PrimeKGError, match="already linked"):
        primekg.link(only_node, kg)
    # the CLI refuses too, and writes nothing
    once = tmp_path / "once.json"
    linked.graph.write_json(once)
    twice = tmp_path / "twice.json"
    assert cli.main(["link", "primekg", str(once), "--kg", str(MINI), "-o", str(twice)]) == 2
    assert "already linked" in capsys.readouterr().err and not twice.exists()
    # on a first link, every count is a real difference between output and input
    before, after = hand_graph().stats(), linked.graph.stats()
    added = linked.summary["added"]
    assert added["primekg_nodes"] == after["nodes"] - before["nodes"]
    for etype, k in (("CROSS_REF", "cross_ref_edges"), ("CONTRAINDICATES", "contraindicates_edges")):
        assert added[k] == after["edges_by_type"][etype] - before["edges_by_type"].get(etype, 0)
    assert added["cross_ref_edges"] + added["contraindicates_edges"] == after["edges"] - before["edges"]


def test_drug_coverage_separates_fully_and_partly_linked(kg) -> None:
    """Finding: "Drug link coverage (54 of 94, 0.574) counts a combination product as linked when only
    one of its ingredients matched". The summary defines "linked" (at least one ingredient) and reports
    fully linked (every ingredient) and partly linked concepts separately."""
    s = primekg.link(hand_graph(), kg).summary["drugs"]
    assert (s["linked"], s["fully_linked"], s["partly_linked"]) == (5, 5, 0)  # 1004: both ingredients
    assert "at least one ingredient" in s["linked_means"]
    g = hand_graph()
    g.add_node(rx("1007"), "Concept", system="RXNORM", system_uri=RX_URI, code="1007",
               display="Testamycin 10 MG / Nomatchol 5 MG Oral Tablet")  # fmt: skip
    result = primekg.link(g, kg)
    s = result.summary["drugs"]
    assert (s["rxnorm_concepts"], s["linked"], s["fully_linked"], s["partly_linked"]) == (7, 6, 5, 1)
    assert (s["coverage"], s["full_coverage"]) == (round(6 / 7, 4), round(5 / 7, 4))
    # the unmatched ingredient gets no CROSS_REF: only Testamycin is linked for 1007
    refs = [result.graph.node(e.dst).props["name"] for e in result.graph.out_edges(rx("1007"), "CROSS_REF")]
    assert refs == ["Testamycin"]


def test_primekg_docs_define_linked_drugs() -> None:
    """Finding: "Drug link coverage (54 of 94, 0.574) counts a combination product as linked when only
    one of its ingredients matched". docs/primekg.md's coverage table gives fully and partly linked rows
    that add up to the linked row, and README and PLAN.md say what "linked" means where they give 54."""
    table = _doc_section(PRIMEKG_MD, "## The local run")

    def row(prefix: str) -> tuple[int, int]:
        (line,) = [ln for ln in table.splitlines() if ln.startswith(prefix)]
        cells = [c.strip() for c in line.strip("|").split("|")]
        return int(cells[1]), int(cells[2])

    linked = row("| RxNorm Concepts")
    fully, partly = row("| … every ingredient linked"), row("| … some but not all ingredients")
    assert linked[0] == fully[0] + partly[0] and linked[1] == fully[1] == partly[1]
    assert "at least one ingredient linked" in table
    for path in (ROOT / "README.md", ROOT / "docs" / "PLAN.md"):
        text = _doc_text(path)
        assert f"{linked[0]} of {linked[1]} RxNorm concepts" in text, path
        assert "at least one ingredient" in text and f"{fully[0]}" in text, path


def test_link_outputs_carry_data_label(linked, kg, tmp_path, capsys) -> None:
    """Finding: "PrimeKG link outputs lack data_label: \"synthetic\", and the 'synthetic data' note is
    stamped on any input graph". The summary, the --links-out file and the demo-query rows carry a
    data_label from the input graph (or "synthetic", stated as an assumption), and the note only says
    "synthetic data" when the label is synthetic."""
    s = linked.summary
    assert s["data_label"] == "synthetic" and s["data_label_basis"].startswith("assumed:")
    assert s["note"] == "synthetic data, not clinical advice"
    rows = primekg.contraindicated_prescriptions(linked.graph)
    assert rows and all(r["data_label"] == "synthetic" for r in rows)
    src, out, links = tmp_path / "in.json", tmp_path / "out.json", tmp_path / "links.json"
    hand_graph().write_json(src)
    argv = ["link", "primekg", str(src), "--kg", str(MINI), "-o", str(out), "--links-out", str(links)]
    assert cli.main(argv) == 0
    printed = json.loads(capsys.readouterr().out)
    dumped = json.loads(links.read_text(encoding="utf-8"))
    assert printed["data_label"] == dumped["data_label"] == "synthetic"
    assert dumped["data_label_basis"] == s["data_label_basis"] and dumped["note"] == s["note"]
    # a graph with its own label keeps it, and gets no "synthetic data" claim
    g = hand_graph()
    g.meta["data_label"] = "unknown"
    other = primekg.link(g, kg)
    assert other.summary["data_label"] == "unknown"
    assert other.summary["data_label_basis"] == "input graph meta.data_label"
    assert other.summary["note"] == "not clinical advice"
    rows = primekg.contraindicated_prescriptions(other.graph)
    assert rows and all(r["data_label"] == "unknown" and r["note"] == "not clinical advice" for r in rows)
    # a linked graph without meta.data_label reads the label the link recorded
    del other.graph.meta["data_label"]
    assert primekg.data_label(other.graph) == ("unknown", "meta.primekg.data_label")


# ---- the demo query ----------------------------------------------------------------------------------
def test_contraindicated_prescriptions(linked) -> None:
    rows = primekg.contraindicated_prescriptions(linked.graph)
    assert [(r["medication_request"], r["condition"]) for r in rows] == [
        ("MedicationRequest/m1", "Condition/c2001"),
        ("MedicationRequest/m4", "Condition/c2003"),
        ("MedicationRequest/m4", "Condition/c2004"),
    ]
    assert all(r["note"] == "synthetic data, not clinical advice" for r in rows)
    assert all(r["condition_active_at_prescription"] for r in rows)
    anytime = primekg.contraindicated_prescriptions(linked.graph, P, at_prescription_time=False)
    assert {(r["medication_request"], r["condition"]) for r in anytime} == {
        ("MedicationRequest/m1", "Condition/c2001"),
        ("MedicationRequest/m2", "Condition/c2002"),  # the condition had ended
        ("MedicationRequest/m2", "Condition/c2006"),  # the condition started later
        ("MedicationRequest/m4", "Condition/c2003"),
        ("MedicationRequest/m4", "Condition/c2004"),
    }
    assert not any(r["medication_request"] == "MedicationRequest/m3" for r in anytime)  # do-not-prescribe
    s = linked.summary["contraindicated_prescriptions"]
    assert s == {  # m4 matches two conditions: 3 pairs from 2 prescriptions, 5 from 3 at any time
        "condition_active_at_prescription": {
            "prescriptions": 2, "prescription_condition_pairs": 3, "rows": 3, "patients": 1
        },
        "condition_at_any_time": {
            "prescriptions": 3, "prescription_condition_pairs": 5, "rows": 5, "patients": 1
        },
    }  # fmt: skip


def test_cli_query_contraindicated(linked, tmp_path, capsys) -> None:
    path = tmp_path / "linked.json"
    linked.graph.write_json(path)
    assert cli.main(["query", str(path), "contraindicated"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 3
    assert cli.main(["query", str(path), "contraindicated", "--patient", "p1", "--any-time"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 5


def test_contraindicated_summary_counts_prescriptions_not_rows(linked) -> None:
    """Finding: "Demo-query count reports 86 'prescriptions' but that number counts prescription-condition
    rows; the real figure is 74 prescriptions". The summary counts distinct prescriptions, distinct
    (prescription, Condition) pairs, rows and patients separately; on the fixture m4 matches two
    Conditions, so 3 pairs come from 2 prescriptions."""
    s = linked.summary["contraindicated_prescriptions"]["condition_active_at_prescription"]
    assert (s["prescriptions"], s["prescription_condition_pairs"], s["patients"]) == (2, 3, 1)
    s = linked.summary["contraindicated_prescriptions"]["condition_at_any_time"]
    assert (s["prescriptions"], s["prescription_condition_pairs"], s["patients"]) == (3, 5, 1)
    # two rows for one (prescription, Condition), e.g. via two drug codes: one pair, two rows
    row = {"patient": P, "medication_request": "MedicationRequest/m", "condition": "Condition/c"}
    assert primekg.prescription_counts([row, dict(row)]) == {
        "prescriptions": 1, "prescription_condition_pairs": 1, "rows": 2, "patients": 1
    }  # fmt: skip


def test_primekg_doc_counts_prescriptions_and_pairs() -> None:
    """Finding: "docs/primekg.md says '86 prescriptions'; that is 86 rows over 74 distinct prescriptions".
    The demo-query paragraph gives each prescription count next to its prescription-condition pair count,
    never more prescriptions than pairs, and no longer calls the 86 pairs prescriptions."""
    text = " ".join(_doc_section(PRIMEKG_MD, "## The local run").split())
    (para,) = re.findall(r"\*\*Demo query:\*\*.*?(?=\*\*Precision)", text)
    claims = [int(n) for n in re.findall(r"(\d+) prescriptions for \d+", para)]
    pairs = [int(n) for n in re.findall(r"(\d+) prescription-condition pairs", para)]
    assert len(claims) == len(pairs) == 2, para
    assert all(n <= p for n, p in zip(claims, pairs, strict=True)), para
    assert "86 prescriptions" not in para and "86 prescription-condition pairs" in para


def test_linked_graph_is_loadable_into_neo4j_batches(linked) -> None:
    """The new label and edge types pass the loader's name checks, and every value is storable."""
    nodes = sum(len(rows) for _, rows in neo4j_io.node_batches(linked.graph))
    edges = sum(len(rows) for _, rows in neo4j_io.edge_batches(linked.graph))
    assert (nodes, edges) == (linked.graph.stats()["nodes"], linked.graph.stats()["edges"])


# ---- the fetch script and the committed-data guard ---------------------------------------------------
def _fetch_module():
    spec = importlib.util.spec_from_file_location("fetch_primekg", ROOT / "scripts" / "fetch_primekg.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_fetch_downloads_only_when_missing_and_checks_md5(tmp_path, monkeypatch) -> None:
    fetch = _fetch_module()
    body = MINI.read_bytes()
    md5, size = hashlib.md5(body).hexdigest(), len(body)
    calls = []

    def fake_download(url, dest, **_):
        calls.append(url)
        dest.write_bytes(body)

    monkeypatch.setattr(fetch, "download", fake_download)
    with pytest.raises(fetch.FetchError, match="no "):
        fetch.fetch(tmp_path, check_only=True, size=size, md5=md5)
    assert calls == []
    got = fetch.fetch(tmp_path, url="https://example.invalid/kg", size=size, md5=md5)
    assert got["downloaded"] is True and (tmp_path / "kg.csv").read_bytes() == body and len(calls) == 1
    got = fetch.fetch(tmp_path, url="https://example.invalid/kg", size=size, md5=md5)
    assert got["downloaded"] is False and len(calls) == 1  # present: verified, not downloaded again
    with pytest.raises(fetch.FetchError, match="md5"):  # a wrong file is reported, never replaced
        fetch.fetch(tmp_path, size=size, md5="0" * 32)
    assert (tmp_path / "kg.csv").read_bytes() == body
    other = tmp_path / "other"
    with pytest.raises(fetch.FetchError, match="md5"):  # a bad download never becomes kg.csv
        fetch.fetch(other, url="https://example.invalid/kg", size=size, md5="0" * 32)
    assert not (other / "kg.csv").exists() and (other / "kg.csv.part").exists()
    assert fetch.KG_URL.endswith("/api/access/datafile/6180620") and fetch.KG_MD5 == primekg.KG_MD5


GUARDED_SUFFIXES = (".csv", ".tsv", ".txt", ".gz")


def has_primekg_header(path: Path) -> bool:
    """Whether the first 4096 bytes of the file hold PrimeKG's header; a ``.gz`` file is read
    decompressed (a truncated stream still gives what it has; a ``.gz`` that is not gzip is read raw)."""
    with open(path, "rb") as f:
        raw = f.read(1 << 16)
    head = raw[:4096]
    if path.suffix == ".gz":
        with contextlib.suppress(zlib.error):
            head = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw, 4096)
    return ",".join(primekg.HEADER).encode() in head


def test_primekg_header_found_in_gz(tmp_path) -> None:
    """Finding: "D27 guard test cannot see PrimeKG rows inside committed .gz files". The per-file check
    reads a .gz file decompressed, so a gzipped PrimeKG extract is flagged like a plain one."""
    body = MINI.read_bytes()
    plain = tmp_path / "kg_subset.csv"
    plain.write_bytes(body)
    gz = tmp_path / "kg_subset.csv.gz"
    gz.write_bytes(gzip.compress(body, mtime=0))
    truncated = tmp_path / "cut.csv.gz"
    truncated.write_bytes(gzip.compress(body * 50, mtime=0)[:200])  # a stream cut short
    not_gzip = tmp_path / "named.gz"
    not_gzip.write_bytes(body)  # a .gz name over plain text: read raw
    other = tmp_path / "bundle.json.gz"
    other.write_bytes(gzip.compress(b'{"resourceType": "Bundle"}', mtime=0))
    assert ",".join(primekg.HEADER).encode() not in gz.read_bytes()  # what the old raw check saw
    assert gz.suffix in GUARDED_SUFFIXES
    for path in (plain, gz, truncated, not_gzip, MINI):
        assert has_primekg_header(path), path
    assert not has_primekg_header(other)


def test_no_primekg_rows_are_committed() -> None:
    """D27: the only tracked file in PrimeKG's layout is the synthetic fixture (``.gz`` files are read
    decompressed)."""
    git = shutil.which("git")
    if git is None or not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    proc = subprocess.run([git, "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True)
    hits = []
    for rel in filter(None, proc.stdout.decode().split("\0")):
        path = ROOT / rel
        if path.suffix in GUARDED_SUFFIXES and path.is_file() and has_primekg_header(path):
            hits.append(rel)
    assert hits in ([], ["tests/fixtures/primekg_mini.csv"]), hits


def test_primekg_doc_states_the_commit_rule() -> None:
    """Finding: "docs/primekg.md says the links file is not committed 'because it holds PrimeKG names and
    ids', yet the same doc commits 30 such links". The doc states the real rule (no kg.csv rows or bulk
    extracts; the 30-link sample is committed for review) and its sample has exactly 30 links."""
    text = _doc_text(PRIMEKG_MD)
    assert "because it holds PrimeKG names and ids" not in text
    assert "no `kg.csv` row and no bulk extract of PrimeKG" in text
    assert "This sample of 30 links, with their PrimeKG names and ids" in text
    sample = _doc_section(PRIMEKG_MD, "## A sample of 30 links: UNREVIEWED")
    assert len([ln for ln in sample.splitlines() if ln.startswith("| `Concept/")]) == 30
