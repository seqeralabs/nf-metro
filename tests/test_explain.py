"""Tests for nf-metro explain: the causal layout decision reporter."""

import copy
import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from corpus_sweep import corpus_check
from PIL import Image
from test_lane_plan import _laid_out

import nf_metro.explain as explain_module
from nf_metro.cli import cli
from nf_metro.errors import NfMetroError
from nf_metro.explain import build_explain, format_explain_json, format_explain_text
from nf_metro.layout.lane_plan import ForcedCrossing
from nf_metro.layout.lane_rules import LaneRule, LaneWhy, Step
from nf_metro.parser import parse_metro_mermaid
from nf_metro.parser.model import MetroGraph

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES_DIR = ROOT / "examples"
RNASEQ_AUTO_MMD = EXAMPLES_DIR / "rnaseq_auto.mmd"
RNASEQ_SECTIONS_MMD = EXAMPLES_DIR / "rnaseq_sections.mmd"
DA_MMD = EXAMPLES_DIR / "differentialabundance.mmd"
SNAPSHOT_MMD = EXAMPLES_DIR / "topologies" / "bottom_entry_two_feeders_own_lanes.mmd"
SNAPSHOTS = ROOT / "tests" / "data" / "explain"
REFUSED_MMD = ROOT / "tests" / "data" / "gate_witnesses" / "f8403750.mmd"
ABORTED_MMD = (
    ROOT
    / "tests"
    / "fixtures"
    / "regressions"
    / "perp_entry_column_opposite_side_fan.mmd"
)
CORRIDOR_MMD = (
    ROOT / "tests" / "fixtures" / "regressions" / "cohort_line_split_branches.mmd"
)
RAIL_MMD = EXAMPLES_DIR / "rail_section.mmd"
CORRIDOR_ASPECTS = ("corridor_order", "corridor_crossing", "corridor_seat")
PLANNED_ASPECTS = ("lane", "perpendicular", "crossing", "port_order", *CORRIDOR_ASPECTS)


def _parsed(path: Path) -> MetroGraph:
    """*path* parsed as the CLI parses it, its logo resolving beside it."""
    graph = parse_metro_mermaid(path.read_text())
    graph.source_dir = str(path.parent)
    return graph


# ---------------------------------------------------------------------------
# build_explain contract
# ---------------------------------------------------------------------------


def test_explain_returns_required_keys():
    """build_explain returns a dict with the documented top-level keys."""
    graph = _parsed(RNASEQ_AUTO_MMD)
    data = build_explain(graph)
    assert {"title", "warnings", "decisions", "summary", "plans"} <= set(data)
    assert isinstance(data["decisions"], list)
    assert isinstance(data["summary"], dict)
    assert {"inferred", "synthetic", "planned"} <= set(data["summary"])


def test_explain_decision_schema():
    """Every decision has the required fields."""
    graph = _parsed(RNASEQ_AUTO_MMD)
    data = build_explain(graph)
    required = {
        "subject",
        "subject_type",
        "aspect",
        "decision",
        "source",
        "rule",
        "detail",
    }
    for d in data["decisions"]:
        assert required <= set(d), f"Decision missing keys: {d}"
        assert d["source"] in (
            "inferred",
            "inferred-then-pinned",
            "synthetic",
            "planned",
        )
        assert d["subject_type"] in ("section", "station", "layout", "corridor")
        assert (d["source"] == "planned") == (d["aspect"] in PLANNED_ASPECTS)


def test_explain_rnaseq_auto_directions():
    """rnaseq_auto.mmd infers all section directions; each appears with correct rule."""
    graph = _parsed(RNASEQ_AUTO_MMD)
    data = build_explain(graph)

    dir_decisions = {
        d["subject"]: d for d in data["decisions"] if d["aspect"] == "direction"
    }
    # preprocessing: source section -> LR
    assert "preprocessing" in dir_decisions
    assert dir_decisions["preprocessing"]["decision"] == "LR"
    assert dir_decisions["preprocessing"]["rule"] == "source-section"

    # postprocessing: fold bridge -> TB
    assert "postprocessing" in dir_decisions
    assert dir_decisions["postprocessing"]["decision"] == "TB"
    assert dir_decisions["postprocessing"]["rule"] == "fold-bridge"

    # qc_report: return-row terminal -> RL
    assert "qc_report" in dir_decisions
    assert dir_decisions["qc_report"]["decision"] == "RL"
    assert dir_decisions["qc_report"]["rule"] == "return-row-leaf"


def test_explain_fold_fires_for_auto_layout():
    """A fold explanation is emitted when auto-layout wraps into multiple rows."""
    graph = _parsed(RNASEQ_AUTO_MMD)
    data = build_explain(graph)

    fold_decisions = [d for d in data["decisions"] if d["aspect"] == "layout"]
    assert fold_decisions, "Expected a fold/layout explanation"
    assert fold_decisions[0]["rule"] == "fold-threshold"
    assert "rows" in fold_decisions[0]["decision"]


def test_explain_fold_silent_for_explicit_grid():
    """No fold explanation when all sections are author-placed with %%metro grid:."""
    graph = _parsed(DA_MMD)
    data = build_explain(graph)

    fold_decisions = [d for d in data["decisions"] if d["aspect"] == "layout"]
    assert not fold_decisions, (
        "Fold explanation must not fire when all grid positions are explicit"
    )


def test_explain_explicit_direction_not_reported():
    """Sections with explicit %%metro direction: do not appear in inferred decisions."""
    graph = _parsed(RNASEQ_SECTIONS_MMD)
    data = build_explain(graph)

    inferred_dir_subjects = {
        d["subject"] for d in data["decisions"] if d["aspect"] == "direction"
    }
    # rnaseq_sections.mmd has two explicit direction directives; check none of
    # those sections show up as inferred.
    for sid in graph.sections:
        if not graph.layout_provenance.author_owns_direction(sid):
            continue
        assert sid not in inferred_dir_subjects, (
            f"Section {sid!r} has an explicit direction but appeared as inferred"
        )


def test_explain_explicit_grid_default_has_truthful_inferred_provenance():
    """An author-owned grid does not falsely make its LR default authored."""
    graph = _parsed(DA_MMD)
    data = build_explain(graph)

    directions = {
        d["subject"]: d for d in data["decisions"] if d["aspect"] == "direction"
    }
    inferred_defaults = {
        sid
        for sid in graph.sections
        if graph.layout_provenance.author_owns_grid(sid)
        and not graph.layout_provenance.author_owns_direction(sid)
    }
    assert inferred_defaults
    for sid in inferred_defaults:
        assert directions[sid]["source"] == "inferred"
        assert directions[sid]["rule"] == "explicit-grid-default-direction"


def test_explain_fan_out_junction():
    """Fan-out junctions are reported with source and target section details."""
    graph = _parsed(RNASEQ_AUTO_MMD)
    data = build_explain(graph)

    junctions = [d for d in data["decisions"] if d["aspect"] == "junction"]
    assert junctions, "Expected at least one junction explanation"
    j = junctions[0]
    assert j["source"] == "synthetic"
    assert j["rule"] == "fan-out-junction"
    assert "preprocessing" in j["detail"]


def test_explain_bypass_station():
    """Bypass-V stations are reported with the bypassed station's label."""
    graph = _parsed(DA_MMD)
    data = build_explain(graph)

    bypasses = [d for d in data["decisions"] if d["aspect"] == "bypass"]
    assert bypasses, (
        "Expected at least one bypass explanation for differentialabundance"
    )
    b = bypasses[0]
    assert b["source"] == "synthetic"
    assert b["rule"] == "bypass-v"
    assert "Annotate results" in b["detail"]


def test_explain_port_sides_inferred():
    """Inferred entry/exit port sides appear for rnaseq_auto sections."""
    graph = _parsed(RNASEQ_AUTO_MMD)
    data = build_explain(graph)

    entry_sides = {
        d["subject"]: d["rule"]
        for d in data["decisions"]
        if d["aspect"] == "entry_side"
    }
    # qc_report gets TOP entry because postprocessing TB predecessor drops down
    assert entry_sides.get("qc_report") == "vertical-drop"
    # genome_align is LR -> flow-aligned LEFT entry
    assert entry_sides.get("genome_align") == "flow-aligned-entry"


def test_explain_keeps_inferred_connector_in_partially_hinted_section():
    graph = parse_metro_mermaid(
        """\
%%metro line: a | A | #ff0000
%%metro line: b | B | #0000ff
%%metro grid: source | 0,0
%%metro grid: target | 1,0
graph LR
    subgraph source [Source]
        s1[S1]
    end
    subgraph target [Target]
        %%metro entry: top | a
        t1[T1]
    end
    s1 -->|a,b| t1
"""
    )
    entries = [
        decision
        for decision in build_explain(graph)["decisions"]
        if decision["aspect"] == "entry_side"
    ]

    assert len(entries) == 1
    assert "Connector b" in entries[0]["detail"]
    assert entries[0]["provenance_reason"] == "shared-connector-entry-side"


def test_explain_sectionless_graph_reports_implicit_section_decision(tmp_path):
    """A flat graph carrying stations gains one implicit-section decision.

    A graph with no author-written subgraph is wrapped in an implicit section
    so its skip-lines can host bypass detours; that section's inferred flow
    direction is the single decision explain records. Centered line-spread is
    no exception -- it is sectioned like every other mode.
    """
    mmd = tmp_path / "simple.mmd"
    mmd.write_text(
        "%%metro title: Simple\n"
        "%%metro line_spread: centered\n"
        "%%metro line: a | A | #ff0000\n"
        "graph LR\n"
        "    x[X] -->|a| y[Y]\n"
    )
    graph = parse_metro_mermaid(mmd.read_text())
    assert graph.sections
    data = build_explain(graph)
    inferred = [d for d in data["decisions"] if d["source"] != "planned"]
    assert len(inferred) == 1
    assert inferred[0]["aspect"] == "direction"


def test_explain_empty_graph_has_no_section_decision(tmp_path):
    """A station-less graph has no section to infer, so decisions are empty."""
    mmd = tmp_path / "simple.mmd"
    mmd.write_text("%%metro title: Simple\n%%metro line: a | A | #ff0000\ngraph LR\n")
    graph = parse_metro_mermaid(mmd.read_text())
    assert not graph.sections
    data = build_explain(graph)
    assert data["decisions"] == []
    assert data["summary"] == {"inferred": 0, "synthetic": 0, "planned": 0}
    assert data["plans"] == {
        "lane_plan": "none",
        "corridor_record": "none",
        "error": None,
    }
    assert "Corridor record: none" in format_explain_text(data)


def test_explain_summary_counts():
    """The summary counts every decision once."""
    graph = _parsed(RNASEQ_AUTO_MMD)
    data = build_explain(graph)
    assert data["summary"]["planned"] > 0
    assert sum(data["summary"].values()) == len(data["decisions"])


# ---------------------------------------------------------------------------
# Section and station filters
# ---------------------------------------------------------------------------


def test_explain_section_filter_restricts_output():
    """section_filter uses the structural sections field, not string matching."""
    graph = _parsed(RNASEQ_AUTO_MMD)
    data = build_explain(graph, section_filter="preprocessing")
    for d in data["decisions"]:
        assert "preprocessing" in d["sections"], (
            f"Decision for {d['subject']!r} slipped through section filter: "
            f"sections={d['sections']}"
        )


def test_explain_station_filter():
    """station_filter returns only decisions for the named station id."""
    graph = _parsed(DA_MMD)
    # Find a junction id to filter on
    if not graph.junctions:
        pytest.skip("No junctions in graph")
    jid = graph.junctions[0]
    data = build_explain(graph, station_filter=jid)
    assert all(d["subject"] == jid for d in data["decisions"])


def test_explain_section_filter_unknown_section():
    """Filtering by a non-existent section returns an empty decisions list."""
    graph = _parsed(RNASEQ_AUTO_MMD)
    data = build_explain(graph, section_filter="does_not_exist")
    assert data["decisions"] == []


# ---------------------------------------------------------------------------
# Formatters
# ---------------------------------------------------------------------------


def test_format_explain_json_is_valid():
    """format_explain_json produces valid, parseable JSON."""
    graph = _parsed(RNASEQ_AUTO_MMD)
    data = build_explain(graph)
    text = format_explain_json(data)
    parsed = json.loads(text)
    assert parsed["title"] == data["title"]
    assert len(parsed["decisions"]) == len(data["decisions"])


def test_format_explain_text_structure():
    """format_explain_text produces headers for each aspect present."""
    graph = _parsed(RNASEQ_AUTO_MMD)
    data = build_explain(graph)
    text = format_explain_text(data)
    assert "Explain:" in text
    assert "Section directions" in text
    assert "Entry port sides" in text
    assert "Fan-out junctions" in text


def test_format_explain_text_empty_graph(tmp_path):
    """Empty decisions list renders as 'no decisions' message."""
    mmd = tmp_path / "s.mmd"
    mmd.write_text("%%metro title: Simple\n%%metro line: a | A | #ff0000\ngraph LR\n")
    graph = parse_metro_mermaid(mmd.read_text())
    data = build_explain(graph)
    text = format_explain_text(data)
    assert "No layout decisions" in text


# ---------------------------------------------------------------------------
# CLI integration
# ---------------------------------------------------------------------------


def test_explain_cli_runs():
    """explain CLI command exits 0 and prints the title."""
    runner = CliRunner()
    result = runner.invoke(cli, ["explain", str(RNASEQ_AUTO_MMD)])
    assert result.exit_code == 0, result.output
    assert "Explain:" in result.output


def test_explain_cli_json():
    """explain --json emits valid JSON with decisions and summary keys."""
    runner = CliRunner()
    result = runner.invoke(cli, ["explain", str(RNASEQ_AUTO_MMD), "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert {"title", "warnings", "decisions", "summary"} <= set(data)


def test_explain_cli_section_filter():
    """explain --section restricts output to the requested section."""
    runner = CliRunner()
    result = runner.invoke(
        cli, ["explain", str(RNASEQ_AUTO_MMD), "--section", "preprocessing"]
    )
    assert result.exit_code == 0, result.output
    assert "preprocessing" in result.output


def test_explain_cli_matches_formatter():
    """CLI default output matches format_explain_text byte-for-byte."""
    graph = _parsed(RNASEQ_AUTO_MMD)
    data = build_explain(graph, warnings=[])
    expected = format_explain_text(data)

    runner = CliRunner()
    result = runner.invoke(cli, ["explain", str(RNASEQ_AUTO_MMD)])
    assert result.exit_code == 0
    assert result.stdout == expected + "\n"


@corpus_check(
    sorted((EXAMPLES_DIR).glob("*.mmd"))
    + sorted((EXAMPLES_DIR / "topologies").glob("*.mmd"))
)
def test_explain_all_fixtures_no_crash(mmd_path):
    """explain never raises on any gallery or topology fixture, and reports
    the lane plan of the map's layout."""
    graph = _parsed(mmd_path)
    data = build_explain(graph, laid_out=_laid_out(mmd_path).graph)
    _ = format_explain_text(data)
    _ = format_explain_json(data)
    assert data["plans"]["lane_plan"] in ("sealed", "none", "refused", "aborted")
    assert data["plans"]["corridor_record"] in (
        "recorded",
        "no corridors",
        "none",
        "refused",
        "aborted",
    )


# ---------------------------------------------------------------------------
# The lane plan's decisions
# ---------------------------------------------------------------------------


def _snapshot(
    path: Path = SNAPSHOT_MMD, aspects: tuple[str, ...] | None = None
) -> tuple[str, str]:
    """*path*'s explanation as text and JSON, its decisions only those of
    *aspects* where given."""
    data = build_explain(_parsed(path))
    if aspects is not None:
        data["decisions"] = [d for d in data["decisions"] if d["aspect"] in aspects]
    return format_explain_text(data) + "\n", format_explain_json(data) + "\n"


def test_explain_names_the_rule_of_every_planned_decision():
    """The lane plan's lanes, offsets and port orders of a small map, each
    with the rule that decided it and what that rule read, as text and as
    JSON.  Regenerate with ``python tests/test_explain.py`` only when a
    change to them is intended."""
    text, as_json = _snapshot()
    assert text == (SNAPSHOTS / "bottom_entry_two_feeders_own_lanes.txt").read_text()
    assert (
        as_json == (SNAPSHOTS / "bottom_entry_two_feeders_own_lanes.json").read_text()
    )


def test_explain_follows_a_column_offset_to_the_ports_fill():
    """A perpendicular entry's offset reads its column station, and the
    entry's own lane is a separate row naming the rule that filled it."""
    data = build_explain(_parsed(SNAPSHOT_MMD))
    rows = {
        (d["aspect"], d["subject"], d["line"]): d
        for d in data["decisions"]
        if d["source"] == "planned" and "line" in d
    }
    offset = rows[("perpendicular", "classify__entry_bottom", "cluster")]
    assert offset["rule"] == LaneRule.PERPENDICULAR_COLUMN.value
    (column,) = offset["read"]
    lane = rows[("lane", "classify__entry_bottom", "cluster")]
    assert lane["rule"] != LaneRule.PERPENDICULAR_COLUMN.value
    assert ("lane", column, "cluster") in rows


def test_explain_cli_shows_the_lane_plan_and_port_orders():
    result = CliRunner().invoke(cli, ["explain", str(RNASEQ_SECTIONS_MMD)])
    assert result.exit_code == 0, result.output
    assert "Lane plan" in result.output
    assert "Port orders" in result.output


def test_explain_reports_a_refused_plan_and_keeps_the_parse_decisions():
    data = build_explain(_parsed(REFUSED_MMD))
    assert data["plans"]["lane_plan"] == "refused"
    error = data["plans"]["error"]
    assert error["class"] == "PlanError"
    assert (error["plan"], error["rule"]) == ("lane", "loops")
    assert error["subject"] == ["sec0", "__bypass_s0n3__s0n1", "s0n1", "s0n2"]
    assert not any(d["source"] == "planned" for d in data["decisions"])
    assert data["plans"]["corridor_record"] == "refused"
    assert "Lane plan: refused" in format_explain_text(data)
    assert "Corridor record: refused with the lane plan" in format_explain_text(data)


def test_explain_reports_an_aborted_layout_and_keeps_the_parse_decisions():
    data = build_explain(_parsed(ABORTED_MMD))
    assert data["plans"]["lane_plan"] == "aborted"
    assert data["plans"]["error"]["class"] == "ExitTurnInvariantError"
    assert not any(d["source"] == "planned" for d in data["decisions"])
    assert any(d["source"] != "planned" for d in data["decisions"])
    assert data["plans"]["corridor_record"] == "aborted"
    assert "Lane plan: aborted" in format_explain_text(data)
    assert "Corridor record: aborted with the lane plan" in format_explain_text(data)


def test_explain_reports_a_map_its_layout_rejects(tmp_path: Path):
    """A map that parses but whose layout rejects it, here a station cycle,
    reports the rejection in the plan's place."""
    mmd = tmp_path / "cycle.mmd"
    mmd.write_text(
        "%%metro line: a | A | #ff0000\n"
        "graph LR\n"
        "  x[X]\n"
        "  y[Y]\n"
        "  x -->|a| y\n"
        "  y -->|a| x\n"
    )
    data = build_explain(_parsed(mmd))
    assert data["plans"]["lane_plan"] == "aborted"
    assert data["plans"]["error"]["class"] == "CyclicGraphError"
    assert data["plans"]["corridor_record"] == "aborted"
    assert "Lane plan: aborted (CyclicGraphError" in format_explain_text(data)


@pytest.mark.parametrize("error", [RuntimeError, ValueError])
def test_explain_raises_what_is_not_a_layout_refusal(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
):
    """An error the layout raises that rejects no input, a plain
    ``ValueError`` included, is an engine fault and propagates."""

    def broken(*_args: object, **_kwargs: object) -> None:
        raise error("not a refusal")

    monkeypatch.setattr(explain_module, "prepare_graph", broken)
    with pytest.raises(error, match="not a refusal"):
        build_explain(_parsed(SNAPSHOT_MMD))


def _logo_map(tmp_path: Path, logo: str) -> Path:
    Image.new("RGB", (4, 2)).save(tmp_path / "beside_the_map.png")
    mmd = tmp_path / "logo.mmd"
    mmd.write_text(
        f"%%metro logo: {logo}\n"
        "%%metro line: a | A | #ff0000\n"
        "graph LR\n"
        "    subgraph s [S]\n"
        "        x[X] -->|a| y[Y]\n"
        "    end\n"
    )
    return mmd


def test_explain_reports_a_logo_it_cannot_find_as_an_aborted_layout(
    tmp_path: Path,
):
    """A logo path that resolves nowhere rejects the layout, as it does the
    render: explain reports it in the plan's place, through the library and
    the CLI alike, and a relative logo resolves only where the map's
    directory is known."""
    missing = _logo_map(tmp_path, "no_such_logo.png")
    result = CliRunner().invoke(cli, ["explain", str(missing)])
    assert result.exit_code == 0, result.output
    assert (
        "Lane plan: aborted (ValueError: %%metro logo: path 'no_such_logo.png' "
        "not found)" in result.output
    )

    relative = _logo_map(tmp_path, "beside_the_map.png")
    data = build_explain(parse_metro_mermaid(relative.read_text()))
    assert data["plans"]["lane_plan"] == "aborted"
    assert data["plans"]["error"]["class"] == "ValueError"
    assert data["plans"]["corridor_record"] == "aborted"
    assert any(d["source"] == "inferred" for d in data["decisions"])
    found = build_explain(_parsed(relative))["plans"]
    assert (found["lane_plan"], found["corridor_record"]) == ("sealed", "no corridors")
    result = CliRunner().invoke(cli, ["explain", str(relative)])
    assert result.exit_code == 0, result.output
    assert "Lane plan: sealed" in result.output


def test_explain_json_keeps_the_whole_error_and_text_its_first_line(
    monkeypatch: pytest.MonkeyPatch,
):
    def refusing(*_args: object, **_kwargs: object) -> None:
        raise NfMetroError("first line\nsecond line")

    monkeypatch.setattr(explain_module, "prepare_graph", refusing)
    data = build_explain(_parsed(SNAPSHOT_MMD))
    assert data["plans"]["error"]["message"] == "first line\nsecond line"
    assert "Lane plan: aborted (NfMetroError: first line)" in format_explain_text(data)
    assert "second line" not in format_explain_text(data)


def test_a_why_names_the_moves_of_the_decision_it_replaced():
    replaced = LaneWhy(
        LaneRule.RUN_FLOOR,
        ("ref",),
        2,
        (Step(LaneRule.BELOW_PIN, -1, ("main",)),),
    )
    why = LaneWhy(LaneRule.END_PIN, ("main",), -1, over=replaced)
    assert explain_module._why_detail(why, "ref") == (
        "reads `main`; replacing run-floor at 2, then below-pin to -1, reading `main`"
    )
    data = build_explain(
        _parsed(EXAMPLES_DIR / "topologies" / "source_sibling_vs_fork_peel_lane.mmd")
    )
    (row,) = [
        d
        for d in data["decisions"]
        if (d["aspect"], d["subject"], d.get("line")) == ("lane", "quant", "ref")
    ]
    assert row["replaced"] == {
        "rule": "run-floor",
        "lane": 2,
        "read": ["ref"],
        "steps": [{"rule": "below-pin", "lane": -1, "read": ["main"]}],
    }


def test_a_bundled_part_reading_its_own_line_names_its_slot():
    why = LaneWhy(LaneRule.BUNDLED_PART, ("hisat2",), 2)
    assert explain_module._why_detail(why, "hisat2") == (
        "its own section slot among the part's lines"
    )
    other = LaneWhy(LaneRule.BUNDLED_PART, ("star",), 2)
    assert explain_module._why_detail(other, "hisat2") == "reads `star`"


def test_a_section_level_crossing_is_a_section_row():
    crossing = ForcedCrossing(
        "sec", "run", ("a", "b"), None, rule=LaneRule.LATER_PART_BUNDLES
    )
    row = explain_module._crossing_row(crossing)
    assert (row["subject"], row["subject_type"]) == ("sec", "section")
    assert row["sections"] == ["sec"]


# ---------------------------------------------------------------------------
# The corridor record's decisions
# ---------------------------------------------------------------------------


def test_explain_names_the_rule_of_every_corridor_decision():
    """The corridor record's orders, low sides, crossings and seats of a map
    whose lines part and cross in corridors, each with the rule that decided
    it, what it read and what it rests on, as text and as JSON.  Regenerate
    with ``python tests/test_explain.py`` only when a change to them is
    intended."""
    text, as_json = _snapshot(CORRIDOR_MMD, CORRIDOR_ASPECTS)
    assert text == (SNAPSHOTS / "cohort_line_split_branches.txt").read_text()
    assert as_json == (SNAPSHOTS / "cohort_line_split_branches.json").read_text()
    rows = [
        d for d in json.loads(as_json)["decisions"] if d["aspect"] in CORRIDOR_ASPECTS
    ]
    assert {d["aspect"] for d in rows} == set(CORRIDOR_ASPECTS)
    assert all(d["rule"] == d["why"]["rule"] for d in rows)
    blocks = [d for d in rows if d["decision"].startswith("block ")]
    assert blocks
    assert all("(membership not recorded)" in d["decision"] for d in blocks)


@pytest.mark.parametrize(
    ("path", "rule"),
    [
        (CORRIDOR_MMD, "majority"),
        (EXAMPLES_DIR / "topologies" / "fan_over_top_reach_order.mmd", "line-order"),
        (
            EXAMPLES_DIR / "topologies" / "stacked_top_entry_flanked_riser.mmd",
            "root-tie",
        ),
    ],
    ids=["key-order", "line-order", "root-tie"],
)
def test_explain_names_why_a_lane_follows_the_lane_before_it(path: Path, rule: str):
    """A lane's place after the lane before it in its channel cites the key
    order that put the two side by side, reading the votes it counted; else
    line order, reading the earlier lane's line then its own; else the root
    tie, reading the one line both lanes carry."""
    rows = [
        d
        for d in build_explain(_parsed(path))["decisions"]
        if d["decision"].endswith("after the lane before it in its channel")
        and d["rule"] == rule
    ]
    assert rows
    for d in rows:
        line, read = d["decision"].split()[0], d["why"]["read"]
        if rule == "line-order":
            assert read[1] == line != read[0]
        elif rule == "root-tie":
            assert read == [line]
        else:
            assert d["why"]["votes"]


def test_explain_names_a_tie_of_equal_lowest_visits_as_no_ruling():
    """Two lanes of one line whose lowest visits are equal go by the order of
    a set of lane ids, not by visit order."""
    rows = [
        d
        for d in build_explain(_parsed(EXAMPLES_DIR / "genomeassembly.mmd"))[
            "decisions"
        ]
        if d["aspect"] in CORRIDOR_ASPECTS
        and d["why"]["read"] == ["assemblies visit 0"] * 2
    ]
    assert rows
    assert {d["rule"] for d in rows} == {"lane-set-tie"}


def test_explain_tells_a_record_with_no_corridors_from_none():
    """A map with a rail panel whose corridor record holds no corridors
    reports that apart from a layout with no record."""
    data = build_explain(_parsed(RAIL_MMD))
    assert data["plans"]["corridor_record"] == "no corridors"
    text = format_explain_text(data)
    assert "Corridor record: recorded, no corridors" in text
    assert not any(d["aspect"] in CORRIDOR_ASPECTS for d in data["decisions"])


def test_explain_reports_no_corridor_record_where_the_layout_holds_none():
    laid_out = copy.copy(_laid_out(SNAPSHOT_MMD).graph)
    laid_out._corridor_plan = None
    data = build_explain(_parsed(SNAPSHOT_MMD), laid_out=laid_out)
    assert data["plans"]["corridor_record"] == "none"
    assert "Corridor record: none" in format_explain_text(data)


if __name__ == "__main__":
    SNAPSHOTS.mkdir(parents=True, exist_ok=True)
    for path, aspects in ((SNAPSHOT_MMD, None), (CORRIDOR_MMD, CORRIDOR_ASPECTS)):
        text, as_json = _snapshot(path, aspects)
        (SNAPSHOTS / f"{path.stem}.txt").write_text(text)
        (SNAPSHOTS / f"{path.stem}.json").write_text(as_json)
