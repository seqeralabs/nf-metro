"""Tier C oracle: a bypass is one whole-lane detour around the stations it skips.

A leg that passes a station is drawn either straight past the station's lane or
as one detour, displaced a whole lane pitch to the far side and centred over the
stations it skips. :func:`check_bypass_is_one_whole_lane_detour` states that on
the drawn geometry, so a bypass defect of any family shows up as a named clause
rather than as a prose description of a render.

The oracle is report-only: the corpus carries real violations, so
``KNOWN_BYPASS_WITNESSES`` lists each ``(fixture, clause)`` pair that fires and
the issue behind it.  A fixture that violates an unlisted clause fails, and so
does a listed pair the fixture does not exhibit, so closing a defect means
deleting its entry.
"""

from __future__ import annotations

import warnings
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple

import pytest
from conftest import ROUTE_EMISSION_ABORT_FIXTURES, route_graph
from corpus_sweep import corpus_check, corpus_routed, per_map_cache

from nf_metro.convert.nextflow import convert_nextflow_dag
from nf_metro.convert.snakemake import convert_snakemake_dag
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.routing.invariants import (
    CHECK_REGISTRY,
    BypassClause,
    BypassDetourViolation,
    check_bypass_is_one_whole_lane_detour,
)
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import MetroGraph, Station, is_bypass_v
from nf_metro.parser.route_topology import ResolvedAuthoredEdge, ResolvedEdge

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = REPO_ROOT / "examples"
FIXTURES = REPO_ROOT / "tests" / "fixtures"

_ONE_LINE_TWO_PATHS = (
    "#2171 group 7: one line, two paths in one grid row - the line splits at a "
    "station and one branch ends at a station on the row the other runs along, "
    "or the station is fed by an independent feeder; the through branch runs "
    "through its marker"
)
_SKIP_SEEN_ONLY_ON_THE_ROW_GRID = (
    "#2219: the skipped station lands on the leg's row only on the Stage 1.2 row "
    "grid, after the Stage 1.1 track test found no station to detour round"
)

_PARSER_LOOPS_FIRE_IT = (
    "#2140: the parser makes these request loops, and the clause fires on the same map"
)

# (fixture path relative to the repo root, clause) -> "#issue: why it fires".
KNOWN_BYPASS_WITNESSES: dict[tuple[str, str], str] = {
    **{
        (path, "marker_strike"): _ONE_LINE_TWO_PATHS
        for path in (
            "examples/differentialabundance.mmd",
            "examples/differentialabundance_default.mmd",
            "examples/genomeassembly.mmd",
            "examples/genomic_pipeline.mmd",
            "examples/guide/05f_banner_labels.mmd",
            "examples/longread_variant_calling.mmd",
            "examples/riboseq_metro.mmd",
            "examples/topologies/bt_entry_bypass_on_spread_diagonal.mmd",
            "examples/topologies/bt_entry_same_line_bypass_on_chain.mmd",
            "examples/topologies/convergent_offrow_exit_climb.mmd",
            "examples/topologies/fan_top_entry_over_tall_section.mmd",
            "examples/topologies/junction_entry_lane_step.mmd",
            "examples/topologies/multicarrier_offrow_exit_climb.mmd",
            "examples/topologies/packed_cell_left_entry_under_neighbour.mmd",
            "examples/topologies/render_labelwrap_row_gap.mmd",
            "examples/variantbenchmarking.mmd",
            "examples/variantbenchmarking_auto.mmd",
            "tests/fixtures/bt_entry_bypass_wide_diagonal_run.mmd",
            "tests/fixtures/curve_invariant_repros/riboseq_inter_row_corridor.mmd",
            "tests/fixtures/curve_invariant_repros/rl_return_row_convergence.mmd",
            "tests/fixtures/da_pipeline.mmd",
            "tests/fixtures/genomeassembly_organellar.mmd",
            "tests/fixtures/regressions/cross_column_perp_entry_overflow.mmd",
            "tests/fixtures/regressions/entry_trunk_row_bow.mmd",
            "tests/fixtures/regressions/perp_exit_single_feeder_landing.mmd",
            "tests/fixtures/regressions/stacked_collector_fanin.mmd",
            "tests/fixtures/target_entry_runway_bypass.mmd",
            "tests/fixtures/tb_exit_terminal_on_carrier.mmd",
        )
    },
    (
        "examples/topologies/symmetric_join_exit_port_centre.mmd",
        "marker_strike",
    ): _SKIP_SEEN_ONLY_ON_THE_ROW_GRID,
    (
        "tests/fixtures/regressions/perp_entry_column_feeder_conflict.mmd",
        "marker_strike",
    ): (
        "#2140 S3, #2130: l2 rides l3's lane through s2n2 because its helper sits "
        "a layer early"
    ),
    (
        "tests/fixtures/regressions/perp_entry_column_opposite_side_fan.mmd",
        "marker_strike",
    ): (
        f"{_ONE_LINE_TWO_PATHS} (l1 past s2n1); #2140: l2 runs from its entry port "
        "through s1n1, which it does not stop at, with no bypass helper"
    ),
    **{
        (path, "loop_off_centre"): (
            "#2114: the bypassed stations sit off the centre of their bypass loop"
        )
        for path in (
            "examples/topologies/sectionless_skip_over_two_markers.mmd",
            "tests/fixtures/regressions/perp_entry_column_feeder_conflict.mmd",
        )
    },
    **{
        ("tests/fixtures/regressions/perp_entry_column_feeder_conflict.mmd", clause): (
            "#2140 S3: Qc's and Trim's parser-made loops round s0n1-s0n4 are "
            "foreign helpers; who owns a foreign helper beside a request loop, "
            "and so whether the two share one loop, belongs to S3"
        )
        for clause in ("chain_changes_lane", "unshared_loop")
    },
    **{
        ("tests/fixtures/regressions/approach_order_draft_off_lane.mmd", clause): (
            f"#2140: the parser makes these loops and the layout draws them: {why}"
        )
        for clause, why in (
            ("loop_off_centre", "l3's loop sits 1.2 px off the centre of s1n2"),
            ("marker_strike", "l2 runs through s2n0"),
            ("unshared_loop", "l2's chain helper and request helper pass s1n3 apart"),
        )
    },
    (
        "tests/fixtures/regressions/departure_order_perpendicular_seam.mmd",
        "marker_strike",
    ): (
        "#2094: m4's leg runs through q0x3, which it skips: the exit port "
        "takes its track after Stage 1.1, where the resolver judged the leg on the "
        "port's earlier track and seated no loop; #2140: m1 runs through q3x0, which "
        "the parser's loops leave unseated"
    ),
    **{
        pair: _PARSER_LOOPS_FIRE_IT
        for pair in (
            (
                "examples/topologies/entry_cohort_interleaved_fixed_lane.mmd",
                "loop_off_centre",
            ),
            (
                "examples/topologies/member_channel_runway_candidate_outside_band.mmd",
                "marker_strike",
            ),
            (
                "tests/fixtures/co_column_feeders_shared_diagonal_bt.mmd",
                "chain_changes_lane",
            ),
            (
                "tests/fixtures/curve_invariant_repros/trunk_lane_taken_by_turning_line.mmd",
                "marker_strike",
            ),
            (
                "tests/fixtures/regressions/approach_order_carry_crossing.mmd",
                "marker_strike",
            ),
            (
                "tests/fixtures/regressions/approach_order_carry_sandwich.mmd",
                "loop_off_centre",
            ),
            (
                "tests/fixtures/regressions/approach_order_carry_sandwich.mmd",
                "marker_strike",
            ),
            (
                "tests/fixtures/regressions/approach_order_feeders_not_interleaved.mmd",
                "loop_off_centre",
            ),
            (
                "tests/fixtures/regressions/approach_order_interleaved_feeders.mmd",
                "marker_strike",
            ),
            (
                "tests/fixtures/regressions/approach_order_overridden_later.mmd",
                "loop_off_centre",
            ),
            (
                "tests/fixtures/regressions/approach_order_shared_line_feeders.mmd",
                "marker_strike",
            ),
            (
                "tests/fixtures/regressions/cohort_corner_turn_order.mmd",
                "marker_strike",
            ),
            (
                "tests/fixtures/regressions/cohort_junction_fed_gap_boundary.mmd",
                "marker_strike",
            ),
            (
                "tests/fixtures/regressions/cohort_top_exit_landing_order.mmd",
                "marker_strike",
            ),
            (
                "tests/fixtures/regressions/departure_order_carry_replay.mmd",
                "loop_off_centre",
            ),
            (
                "tests/fixtures/regressions/departure_order_carry_replay.mmd",
                "marker_strike",
            ),
            (
                "tests/fixtures/regressions/departure_order_fork_port_stop.mmd",
                "marker_strike",
            ),
            (
                "tests/fixtures/regressions/departure_order_fork_port_stop_tb.mmd",
                "loop_off_centre",
            ),
            (
                "tests/fixtures/regressions/departure_order_fork_port_stop_tb.mmd",
                "marker_strike",
            ),
            (
                "tests/fixtures/regressions/departure_order_fork_port_stop_tb.mmd",
                "part_lane_detour",
            ),
            (
                "tests/fixtures/regressions/departure_order_fork_port_stop_tb.mmd",
                "unshared_loop",
            ),
            (
                "tests/fixtures/regressions/departure_order_fork_two_feeders.mmd",
                "loop_off_centre",
            ),
            (
                "tests/fixtures/regressions/departure_order_fork_two_feeders.mmd",
                "part_lane_detour",
            ),
            (
                "tests/fixtures/regressions/departure_order_level_exit_feeder.mmd",
                "loop_off_centre",
            ),
            (
                "tests/fixtures/regressions/departure_order_level_exit_feeder.mmd",
                "marker_strike",
            ),
            (
                "tests/fixtures/regressions/departure_order_shared_run_no_record.mmd",
                "marker_strike",
            ),
        )
    },
    (
        "tests/fixtures/regressions/departure_order_fork_port_stop.mmd",
        "loop_off_centre",
    ): (
        "#2094: l2's loop round s0n3 rides its source's lane and "
        "sits 6.6 px off the centre of the stations it skips"
    ),
    (
        "tests/fixtures/regressions/departure_order_fork_two_feeders.mmd",
        "marker_strike",
    ): ("#2094: l2 runs through s1n1's marker on its vertical leg"),
}


# ---------------------------------------------------------------------------
# Drawing a map and running the oracle
# ---------------------------------------------------------------------------


def _routed(graph: MetroGraph) -> tuple[list, dict]:
    compute_layout(graph)
    return route_graph(graph)


def _violations(text: str) -> list[BypassDetourViolation]:
    graph = parse_metro_mermaid(text)
    routes, offsets = _routed(graph)
    return check_bypass_is_one_whole_lane_detour(graph, routes, offsets)


def _clauses(violations: list[BypassDetourViolation]) -> set[str]:
    return {v.clause for v in violations}


def _fixture_graph(path: Path) -> MetroGraph:
    text = path.read_text()
    if "nextflow" in path.relative_to(REPO_ROOT).parts:
        text = convert_nextflow_dag(text)
    elif path.name.endswith(".rulegraph.dot"):
        text = convert_snakemake_dag(text)
    graph = parse_metro_mermaid(text)
    graph.source_dir = str(path.parent)
    return graph


# Maps whose routing aborts before there is a drawing to judge; each abort is
# pinned where named.
_ROUTING_ABORTS = ROUTE_EMISSION_ABORT_FIXTURES | {
    # test_hash_seed_determinism.py
    "tests/fixtures/hash_seed_determinism/seed_41.mmd",
    # test_known_curve_aborts.py
    "tests/fixtures/regressions/perp_entry_column_straight_drop.mmd",
}


def _corpus() -> list[str]:
    """Repo-relative paths of every map the oracle sweeps.

    ``examples/`` and ``tests/fixtures/`` in full, bar the ``invalid/`` inputs
    that are meant to be rejected: Nextflow DAG fixtures and Snakemake rule
    graphs are converted to maps first.
    """
    found: list[str] = []
    for root in (EXAMPLES, FIXTURES):
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(REPO_ROOT)
            if "invalid" in relative.parts or relative.as_posix() in _ROUTING_ABORTS:
                continue
            if path.suffix == ".mmd" or path.name.endswith(".rulegraph.dot"):
                found.append(relative.as_posix())
    return found


CORPUS = _corpus()
WITNESS_FIXTURES = sorted({path for path, _clause in KNOWN_BYPASS_WITNESSES})


@per_map_cache
def _fixture_clauses(relative: str) -> frozenset[str]:
    path = REPO_ROOT / relative
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        if path.suffix == ".mmd" and "nextflow" not in Path(relative).parts:
            # The same layout and centred routing as ``_routed``, read from the
            # sweep's shared per-map cache.
            graph, routes, offsets = corpus_routed(path, centred=True)
        else:
            graph = _fixture_graph(path)
            routes, offsets = _routed(graph)
        return frozenset(
            _clauses(check_bypass_is_one_whole_lane_detour(graph, routes, offsets))
        )


def _witness_clauses(relative: str) -> set[str]:
    """The clauses the witness list states for a fixture."""
    return {clause for path, clause in KNOWN_BYPASS_WITNESSES if path == relative}


# ---------------------------------------------------------------------------
# Unit: reproductions fire the clauses their defect names
# ---------------------------------------------------------------------------

# Two edges of one line skip the same station; C also stops at pca_report.
STACKED_HELPERS = """
%%metro line: a | A | #e6194b
%%metro line: b | B | #3cb44b
%%metro line: c | C | #4363d8
%%metro line: d | D | #f58231

graph LR
    subgraph one [One]
        p[P]
        q[Q]
        r[vcf_fastqc]
        s[pca_report]
        p -->|a,b,c,d| q
        q -->|a,b,d| r
        r -->|a,b,d| s
        q -->|c| s
    end
    subgraph two [Two]
        t[T]
        u[U]
        t -->|b,c,d| u
    end
    q -->|c| t
"""

# One authored edge skips stations in two columns.
CHAINED_SKIP = """
%%metro line: m1 | L1 | #3cb44b
%%metro line: m2 | L2 | #4363d8
graph LR
    subgraph z0 [Zone 0]
        q0x1[Q0X1]
    end
    subgraph z1 [Zone 1]
        %%metro direction: LR
        q1x0[Q1X0]
        q1x1[Q1X1]
        q1x2[Q1X2]
        q1x3[Q1X3]
        q1x0 -->|m1| q1x1
        q1x1 -->|m2| q1x2
        q1x2 -->|m2| q1x3
    end
    subgraph z2 [Zone 2]
        q2x0[Q2X0]
    end
    q0x1 -->|m1| q1x1
    q1x1 -->|m1| q2x0
    q1x3 -->|m2| q2x0
"""


def test_a_shared_loop_runs_on_past_the_station_a_line_stops_at() -> None:
    """C's loop round vcf_fastqc is shared and centred, and runs on past pca_report.

    C stops at pca_report and does not run on from it to the exit, so the exit
    leg, already on the loop, stays on it past pca_report instead of rejoining
    C's slot through its marker.
    """
    assert _violations(STACKED_HELPERS) == []


def test_chained_skip_is_one_whole_lane_detour() -> None:
    assert _violations(CHAINED_SKIP) == []


def test_violation_message_names_clause_line_and_station() -> None:
    tight = _tight_bypass()
    graph = tight.graph
    skipped_id = graph.stations[tight.helper].bypasses_station_id
    assert skipped_id is not None
    graph.stations[skipped_id].y += 3 * graph._resolved_y_spacing
    (violation,) = check_bypass_is_one_whole_lane_detour(
        graph, tight.routes, tight.offsets
    )
    message = violation.message()
    assert violation.clause in message
    assert f"'{violation.line_id}'" in message
    assert f"'{skipped_id}'" in message


# ---------------------------------------------------------------------------
# Negatives: a whole-lane detour is clean
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["bypass_v_tight", "bypass_label_rake"])
def test_whole_lane_detour_fixtures_are_clean(name: str) -> None:
    text = (EXAMPLES / "topologies" / f"{name}.mmd").read_text()
    assert _violations(text) == []


# ---------------------------------------------------------------------------
# Meaningfulness: perturb a clean bypass after routing
# ---------------------------------------------------------------------------


class _TightBypass(NamedTuple):
    """``bypass_v_tight`` routed, with the id of its one bypass helper."""

    graph: MetroGraph
    routes: list
    offsets: dict
    helper: str

    def clauses(self) -> set[str]:
        return _clauses(
            check_bypass_is_one_whole_lane_detour(self.graph, self.routes, self.offsets)
        )


def _tight_bypass() -> _TightBypass:
    text = (EXAMPLES / "topologies" / "bypass_v_tight.mmd").read_text()
    graph = parse_metro_mermaid(text)
    routes, offsets = _routed(graph)
    (helper,) = [sid for sid in graph.stations if is_bypass_v(sid)]
    tight = _TightBypass(graph, routes, offsets, helper)
    assert tight.clauses() == set()
    return tight


def test_part_lane_detour_fires_alone() -> None:
    tight = _tight_bypass()
    graph = tight.graph
    anchor = graph.stations["m1"]
    graph.stations[tight.helper].y = anchor.y + graph._resolved_y_spacing / 2
    assert tight.clauses() == {BypassClause.PART_LANE_DETOUR}


def test_needless_detour_fires_alone() -> None:
    tight = _tight_bypass()
    graph = tight.graph
    skipped = graph.stations[graph.stations[tight.helper].bypasses_station_id]
    skipped.y += 3 * graph._resolved_y_spacing
    assert tight.clauses() == {BypassClause.NEEDLESS_DETOUR}


def test_stray_helper_fires_alone() -> None:
    tight = _tight_bypass()
    tight.graph.stations[tight.helper].bypasses_station_id = "s1"
    assert tight.clauses() == {BypassClause.STRAY_HELPER}


def _add_column_peer(tight: _TightBypass, lane: float) -> None:
    """Seat an unlined station in the skipped station's column at *lane*."""
    graph = tight.graph
    skipped = graph.stations[graph.stations[tight.helper].bypasses_station_id]
    peer = Station(id="peer", label="peer", section_id=skipped.section_id)
    peer.x, peer.y = skipped.x, lane
    graph.stations[peer.id] = peer
    graph.sections[skipped.section_id].station_ids.append(peer.id)


@pytest.mark.parametrize("pitch_fraction", [0.653, 0.5])
def test_part_lane_detour_is_measured_in_the_column_slot(
    pitch_fraction: float,
) -> None:
    """A helper one column slot off its neighbour is a whole-slot detour.

    The column packs its stations ``pitch_fraction`` of a row pitch apart, so a
    helper that far beyond the skipped station sits one whole slot of that
    column away from it, the way a fan's sibling does.
    """
    tight = _tight_bypass()
    graph = tight.graph
    skipped = graph.stations[graph.stations[tight.helper].bypasses_station_id]
    slot = pitch_fraction * graph._resolved_y_spacing
    _add_column_peer(tight, skipped.y - slot)
    graph.stations[tight.helper].y = skipped.y + slot
    assert tight.clauses() == set()


def test_part_lane_detour_fires_inside_the_column_slot() -> None:
    tight = _tight_bypass()
    graph = tight.graph
    skipped = graph.stations[graph.stations[tight.helper].bypasses_station_id]
    slot = 0.653 * graph._resolved_y_spacing
    _add_column_peer(tight, skipped.y - slot)
    graph.stations[tight.helper].y = skipped.y + slot / 2
    assert tight.clauses() == {BypassClause.PART_LANE_DETOUR}


def test_unshared_loop_counts_helpers_on_either_side() -> None:
    """Two helpers of one line round one station are two loops, whatever side."""
    tight = _tight_bypass()
    graph = tight.graph
    first = graph.stations[tight.helper]
    skipped = graph.stations[first.bypasses_station_id]
    twin = Station(
        id="__bypass_twin",
        label="",
        section_id=first.section_id,
        is_hidden=True,
        bypasses_station_id=skipped.id,
    )
    twin.x, twin.y = first.x, 2 * skipped.y - first.y
    graph.stations[twin.id] = twin
    graph.sections[twin.section_id].station_ids.append(twin.id)
    (record,) = [
        r
        for r in graph.route_resolution.authored_edges
        if any(e.target == tight.helper for path in r.edge_paths for e in path)
    ]
    (path,) = record.edge_paths
    source, target, line = path[0].source, path[-1].target, path[0].line_id
    twin_path = (
        ResolvedEdge(source, twin.id, line),
        ResolvedEdge(twin.id, target, line),
    )
    graph.route_resolution = replace(
        graph.route_resolution,
        authored_edges=(
            *graph.route_resolution.authored_edges,
            ResolvedAuthoredEdge(record.authored_edge_id, (twin_path,)),
        ),
    )
    assert BypassClause.UNSHARED_LOOP in tight.clauses()


def _displaced_chain() -> tuple[MetroGraph, list, dict, tuple[str, str]]:
    """``CHAINED_SKIP`` routed, its two-helper chain moved one lane off its leg.

    The skipped stations sit on the leg's lane, so the detour is needed.
    """
    graph = parse_metro_mermaid(CHAINED_SKIP)
    routes, offsets = _routed(graph)
    (record,) = [
        r
        for r in graph.route_resolution.authored_edges
        if any(is_bypass_v(e.target) for path in r.edge_paths for e in path)
    ]
    (path,) = record.edge_paths
    first, second = (e.target for e in path if is_bypass_v(e.target))
    lane = graph.stations[path[0].source].y
    for helper in (first, second):
        graph.stations[helper].y = lane - graph._resolved_y_spacing
        graph.stations[graph.stations[helper].bypasses_station_id].y = lane
    return graph, routes, offsets, (first, second)


def test_a_chain_is_needless_only_when_every_column_is_clear() -> None:
    """One chained detour is needed while any column it passes is on its lane."""
    graph, routes, offsets, (_first, second) = _displaced_chain()
    pitch = graph._resolved_y_spacing
    graph.stations[graph.stations[second].bypasses_station_id].y += 3 * pitch
    found = check_bypass_is_one_whole_lane_detour(graph, routes, offsets)
    assert BypassClause.NEEDLESS_DETOUR not in _clauses(found)


def test_a_chain_round_clear_columns_is_one_needless_detour() -> None:
    graph, routes, offsets, helpers = _displaced_chain()
    pitch = graph._resolved_y_spacing
    for helper in helpers:
        graph.stations[graph.stations[helper].bypasses_station_id].y += 3 * pitch
    found = check_bypass_is_one_whole_lane_detour(graph, routes, offsets)
    needless = [v for v in found if v.clause == BypassClause.NEEDLESS_DETOUR]
    assert len(needless) == 1


def test_marker_box_in_a_tb_section_sits_on_the_drawn_side() -> None:
    """Every line of the bundle strikes mosdepth, the box tracking the -X lanes."""
    path = FIXTURES / "regressions" / "cross_column_perp_entry_overflow.mmd"
    graph = _fixture_graph(path)
    routes, offsets = _routed(graph)
    struck = {
        v.line_id
        for v in check_bypass_is_one_whole_lane_detour(graph, routes, offsets)
        if v.station_id == "mosdepth"
    }
    assert struck == {"germline", "tumor_only", "somatic"}


# ---------------------------------------------------------------------------
# Registration and the witness list's own integrity
# ---------------------------------------------------------------------------


def test_oracle_is_registered_as_a_tier_c_check() -> None:
    (spec,) = [
        s for s in CHECK_REGISTRY if s.fn is check_bypass_is_one_whole_lane_detour
    ]
    assert spec.tier == "C"
    assert {"#2140", "#2219"} <= set(spec.issue_pin)


def test_witness_clauses_name_real_clauses() -> None:
    known = {clause.value for clause in BypassClause}
    unknown = sorted(k for k in KNOWN_BYPASS_WITNESSES if k[1] not in known)
    assert not unknown, (
        f"unknown clause in KNOWN_BYPASS_WITNESSES: {unknown}. "
        f"Known clauses: {sorted(known)}"
    )


def test_witness_fixtures_are_in_the_corpus() -> None:
    missing = sorted(set(WITNESS_FIXTURES) - set(CORPUS))
    assert not missing, f"witness list names fixtures the sweep does not run: {missing}"


def test_witness_reasons_name_an_issue() -> None:
    unpinned = sorted(
        k for k, why in KNOWN_BYPASS_WITNESSES.items() if not why.startswith("#")
    )
    assert not unpinned, f"witness entries without an issue pin: {unpinned}"


# ---------------------------------------------------------------------------
# Corpus: the witness list is exact in both directions
# ---------------------------------------------------------------------------


@corpus_check(CORPUS, path_of=lambda relative: REPO_ROOT / relative)
def test_bypass_violations_match_witness_list(relative: str) -> None:
    listed, found = _witness_clauses(relative), _fixture_clauses(relative)
    unlisted, stale = sorted(found - listed), sorted(listed - found)
    assert not unlisted, (
        f"{relative} violates {unlisted}: a bypass is one whole-lane detour around "
        "the stations it skips. Fix the defect, or list the pair in "
        "KNOWN_BYPASS_WITNESSES with the issue behind it."
    )
    assert not stale, (
        f"{relative} does not violate {stale}. Remove the entries from "
        "KNOWN_BYPASS_WITNESSES so the clause is enforced there."
    )
