"""Committed maps under the layout options a user may set.

A render that breaks a curve or corridor invariant raises, so building the plan
is itself the check that the map draws; each test adds the measure its option
strains.
"""

from __future__ import annotations

from itertools import combinations
from pathlib import Path

import pytest
from layout_validator import _segments_cross

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout.constants import EDGE_TO_BUNDLE_CLEARANCE, SAME_COORD_TOLERANCE
from nf_metro.layout.corridor_plan import corridor_record_of
from nf_metro.layout.pass_metrics import graph_radius_context, inter_row_edge_clearance
from nf_metro.layout.route_reservations import _record_regions
from nf_metro.layout.routing.common import section_header_top
from nf_metro.layout.routing.invariants import _clearance_node_sections
from nf_metro.parser.model import MetroGraph
from nf_metro.render.svg import ROUTING_ABORTS, build_render_plan

ROOT = Path(__file__).resolve().parent.parent
_Points = list[tuple[float, float]]


def _drawn(
    path: str, **options: object
) -> tuple[MetroGraph, dict[tuple[str, str, str], _Points]]:
    """The laid-out graph and every drawn polyline by connection and line."""
    file = ROOT / path
    graph = prepare_graph(
        file.read_text(), source_dir=str(file.parent), layout_options=options
    )
    plan = build_render_plan(graph, resolve_theme(graph))
    return graph, {
        (r.edge.source, r.edge.target, r.line_id): [(x, y) for x, y in points]
        for r, points in zip(plan.routes, plan.route_polylines, strict=True)
    }


@pytest.mark.parametrize("y_spacing", [55.0, 60.0])
def test_lines_joining_one_port_through_two_merges_share_a_jogs_length(
    y_spacing: float,
) -> None:
    """Two lines reach one port through a merge junction each; the jog both
    take holds the inner corner of one end and the outer corner of the other."""
    _graph, drawn = _drawn(
        "tests/fixtures/regressions/cohort_pinned_member_past_fixed_lane.mmd",
        y_spacing=y_spacing,
    )
    for line in ("m1", "m2"):
        jog = drawn[
            ("__junction_z1__exit_right", f"__merge_z3__entry_left__{line}", line)
        ]
        assert abs(jog[-2][1] - jog[-3][1]) >= 24.0


def test_a_feeder_rides_its_trunk_past_the_widest_arc_of_its_bundle() -> None:
    """The feeders of one trunk nest where they join it, at a wide lane pitch
    as at the usual one."""
    _drawn(
        "tests/fixtures/regressions/departure_order_perpendicular_seam.mmd",
        track_gap=3.0,
    )


@pytest.mark.parametrize("y_spacing", [55.0, 60.0])
def test_a_line_joining_a_jog_widens_the_corner_it_nests_in(y_spacing: float) -> None:
    """``l2`` joins the jog of ``l0`` and ``l1`` on its way to their port, so
    their far corner nests three lines and the near one two."""
    _graph, drawn = _drawn(
        "tests/data/trunk_corner_groups/f8402303.mmd", y_spacing=y_spacing
    )
    jog = drawn[("sec4__exit_left", "sec5__entry_bottom", "l0")]
    assert abs(jog[2][1] - jog[1][1]) >= 28.0


@pytest.mark.parametrize("stroke_scale", [0.6, 1.6])
def test_a_run_of_exactly_two_corners_is_long_enough(stroke_scale: float) -> None:
    """A jog the seats give two corner radii draws, whatever the last binary
    digit of its length."""
    _drawn("tests/data/canvas_placement/f8401369.mmd", stroke_scale=stroke_scale)


@pytest.mark.parametrize("stroke_scale", [1.5, 3.0])
def test_a_lines_return_leg_clears_the_turn_it_came_out_of(
    stroke_scale: float,
) -> None:
    """``assemblies`` climbs to one section beside its own descent to the
    next, and the two stand a corner radius apart."""
    _graph, drawn = _drawn("examples/genomeassembly.mmd", stroke_scale=stroke_scale)
    climb = drawn[
        (
            "__junction_raw_asm__exit_right",
            "__merge_scaffolding__entry_left__assemblies",
            "assemblies",
        )
    ][-2][0]
    descents = [
        points[1][0]
        for (source, target, line), points in drawn.items()
        if source == "__junction_polishing__exit_right"
        and target.startswith("__merge_genome_statistics")
        and line == "assemblies"
    ]
    assert descents
    assert all(abs(climb - x) >= 10.0 * stroke_scale for x in descents)


@pytest.mark.parametrize("stroke_scale", [1.0, 2.0, 3.0])
def test_a_drop_beside_a_wall_leaves_room_for_the_corner_into_it(
    stroke_scale: float,
) -> None:
    """The branch turns out of its section's side into its drop on a full
    corner, so the drop stands at least that corner's radius off the side."""
    graph, drawn = _drawn(
        "examples/topologies/straight_drop_below.mmd", stroke_scale=stroke_scale
    )
    wall = graph.sections["top"].bbox_x + graph.sections["top"].bbox_w
    drop = drawn[("__junction_top__exit_right", "bottom__entry_top", "branch")]
    assert drop[1][0] - wall >= max(16.0, 10.0 * stroke_scale)


@pytest.mark.parametrize(
    "options",
    [
        {"center_ports": False},
        {"line_order": "span", "center_ports": False},
        {"x_spacing": 40.0},
        {"x_spacing": 45.0},
        {"x_spacing": 50.0},
        {"x_spacing": 55.0},
    ],
)
def test_a_left_entry_near_below_its_feed_is_reached_by_the_wrap(
    options: dict[str, object],
) -> None:
    """``te``'s left port stands within two corners of the junction above it
    while the map is laid out, so the branch into it runs back through the row
    gap and comes in from the port's left."""
    _graph, drawn = _drawn("examples/riboseq_metro.mmd", **options)
    points = drawn[("__junction_alignment__exit_right", "te__entry_left", "rnaseq")]
    _out, down, back, drop, land = zip(points, points[1:])
    assert down[0][0] > points[0][0]
    assert back[0][1] == back[1][1] and back[1][0] < back[0][0]
    assert drop[0][0] < points[-1][0]
    assert land[1][0] > land[0][0]


def test_a_left_entry_just_ahead_of_its_feed_is_reached_by_the_wrap() -> None:
    """At twice the stroke weight ``te``'s left port stands just right of the
    junction in the row above, nearer than the two corners of one descent, so
    ``rnaseq`` runs back through the row gap with the bundle bound for
    ``psite`` and comes in from the port's left."""
    _graph, drawn = _drawn(
        "tests/fixtures/topologies/shared_entry_bundle_order_repro.mmd",
        stroke_scale=2.0,
    )
    points = drawn[("__junction_alignment__exit_right", "te__entry_left", "rnaseq")]
    assert points[0][0] < points[-1][0]
    _out, down, back, drop, land = zip(points, points[1:])
    assert down[0][0] > points[0][0]
    assert back[0][1] == back[1][1] and back[1][0] < back[0][0]
    assert drop[0][0] < points[-1][0]
    assert land[1][0] > land[0][0]


def test_a_left_entry_in_the_next_column_keeps_its_one_descent() -> None:
    """The gap between the two columns opens for the descent, so a port that
    starts nearer than two corners is reached by one all the same."""
    _graph, drawn = _drawn(
        "tests/fixtures/regressions/fanout_repeat_reach_sorted_depth_span.mmd",
        section_x_gap=20.0,
    )
    for target in ("t0", "t1"):
        points = drawn[("__junction_src__exit_right", f"{target}__entry_left", "rep")]
        assert len(points) == 4


def test_a_wrap_out_of_a_packed_cell_passes_below_its_row() -> None:
    """The wrap runs right of its source, below the row, and up left of its
    target."""
    graph, drawn = _drawn(
        "examples/topologies/packed_cell_left_entry_blocked_top_corridor.mmd",
        stroke_scale=3.0,
    )
    source, target = graph.sections["source"], graph.sections["target"]
    points = drawn[("source__exit_right", "target__entry_left", "flow")]
    assert source.bbox_x + source.bbox_w < points[1][0]
    assert points[-2][0] < target.bbox_x
    assert max(y for _x, y in points) > max(
        s.bbox_y + s.bbox_h for s in graph.sections.values()
    )


@pytest.mark.parametrize("name", ["variantbenchmarking", "variantbenchmarking_auto"])
def test_a_right_entry_a_row_below_is_reached_round_its_right_side(name: str) -> None:
    """The run into a right entry comes in from beyond the section's right
    side."""
    graph, drawn = _drawn(f"examples/{name}.mmd", font_scale=2.0)
    target = graph.sections["benchmarking"]
    points = drawn[
        ("__junction_filtering__exit_right", "benchmarking__entry_right", "test")
    ]
    assert points[-2][0] > target.bbox_x + target.bbox_w


@pytest.mark.parametrize(
    "options",
    [
        {"stroke_scale": 0.3},
        {"stroke_scale": 0.4},
        {"stroke_scale": 0.5},
        {"stroke_scale": 0.6},
        {"stroke_scale": 0.7},
        {
            "x_spacing": 60.0,
            "stroke_scale": 0.6,
            "track_gap": 3.0,
            "compact_offsets": False,
        },
    ],
)
def test_one_lines_two_strokes_in_a_gap_read_as_two_corridors(
    options: dict[str, object],
) -> None:
    """``a`` reaches Target's left entry from Source and from Tall Section,
    both down the margin left of Target; however thin the strokes, the two
    uprights stand further apart than the clearance a split is read within."""
    _graph, drawn = _drawn(
        "examples/topologies/corridor_narrow_gap_fallback.mmd", **options
    )
    routes = [
        drawn[(source, "target__entry_left", "a")]
        for source in ("source__exit_right", "tall__exit_right")
    ]
    uprights = [points[-2][0] for points in routes]
    assert all(x < points[-1][0] for x, points in zip(uprights, routes))
    assert abs(uprights[0] - uprights[1]) > EDGE_TO_BUNDLE_CLEARANCE


@pytest.mark.parametrize(
    ("path", "options", "routes"),
    [
        (
            "examples/topologies/born_line_steps_off_level_bundle_declared_last.mmd",
            {"stroke_scale": 3.0},
            [
                ("mid__exit_right", "dst__entry_left", line)
                for line in ("l0", "l1", "l2")
            ],
        ),
        (
            "examples/topologies/bottom_exit_stacked_right_entry_multiline_branch.mmd",
            {"font_scale": 1.5},
            [
                (
                    "__junction_source__exit_bottom",
                    "upper_target__entry_right",
                    "upper_a",
                ),
                (
                    "__junction_source__exit_bottom",
                    "upper_target__entry_right",
                    "upper_b",
                ),
                (
                    "__junction_source__exit_bottom",
                    "lower_target__entry_right",
                    "lower",
                ),
            ],
        ),
    ],
)
def test_a_bundle_short_of_room_until_its_gap_widens_stays_one_bundle(
    path: str, options: dict[str, object], routes: list[tuple[str, str, str]]
) -> None:
    """The bundle's gap opens for it once its lanes are seated, so the lanes
    turn through that gap at one pitch, each keeping its place across the
    corner: no lane crosses a mate."""
    _graph, drawn = _drawn(path, **options)
    polylines = [drawn[route] for route in routes]
    for k in range(3):
        lateral = sorted(
            p[k][1] if p[k][1] == p[k + 1][1] else p[k][0] for p in polylines
        )
        steps = {round(b - a, 6) for a, b in zip(lateral, lateral[1:])}
        assert len(steps) == 1 and steps.pop() > 0
    for a, b in combinations(polylines, 2):
        assert not any(
            _segments_cross(p, q, r, s)
            for p, q in zip(a, a[1:])
            for r, s in zip(b, b[1:])
        )


@pytest.mark.parametrize("section_x_gap", [0.0, 10.0])
def test_a_lane_on_two_strips_that_lie_apart_keeps_out_of_the_hole_between(
    section_x_gap: float,
) -> None:
    """Red and green leave Index_Align_Summarise as a pair: red climbs over
    the top to Bin 2 and green drops to Polish.  Green's descent stands both
    in the gap past Index and left of Polish, and those two stretches lie
    apart, so the hole between them says nothing about where green lies
    against red: green drops first and red climbs centred between Index and
    Bin 2."""
    file = ROOT / "tests/data/canvas_placement/f8500517.mmd"
    graph = prepare_graph(
        file.read_text(),
        source_dir=str(file.parent),
        layout_options={"section_x_gap": section_x_gap},
    )
    plan = build_render_plan(graph, resolve_theme(graph))
    drawn = {
        (r.edge.source, r.edge.target, r.line_id): points
        for r, points in zip(plan.routes, plan.route_polylines, strict=True)
    }
    index, bin_2 = plan.graph.sections["sec1"], plan.graph.sections["sec2"]
    climb = drawn[("__junction_sec1__exit_right", "sec2__entry_right", "l0")][1][0]
    drop = drawn[("__junction_sec1__exit_right", "__merge_sec3__entry_left__l1", "l1")][
        1
    ][0]
    assert drop < climb
    beside_index = climb - (index.bbox_x + index.bbox_w)
    assert abs(beside_index - (bin_2.bbox_x - climb)) <= SAME_COORD_TOLERANCE


@pytest.mark.parametrize(
    ("path", "font_scale", "section"),
    [
        (
            "examples/topologies/bottom_exit_stacked_right_entry_fan.mmd",
            2.0,
            "upper_target",
        ),
        (
            "examples/topologies/bottom_exit_stacked_right_entry_multiline_branch.mmd",
            2.0,
            "upper_target",
        ),
        ("tests/fixtures/regressions/approach_order_tied_risers.mmd", 1.5, "sec4"),
        ("tests/fixtures/regressions/approach_order_tied_risers.mmd", 2.0, "sec4"),
        (
            "tests/fixtures/topologies/shared_entry_bundle_order_repro.mmd",
            2.0,
            "orf_calling",
        ),
    ],
)
def test_a_gap_widened_for_its_runs_holds_the_title_that_wraps_into_it(
    path: str, font_scale: float, section: str
) -> None:
    """The title over the lower box wraps once the gap opens, and the runs in
    the gap stand clear of it."""
    graph, drawn = _drawn(path, font_scale=font_scale)
    lower = graph.sections[section]
    with graph_radius_context(graph):
        title_top = section_header_top(graph, lower)
    above = [
        a[1]
        for points in drawn.values()
        for a, b in zip(points, points[1:])
        if a[1] == b[1]
        and lower.bbox_y - 100.0 < a[1] < lower.bbox_y
        and min(a[0], b[0]) < lower.bbox_x + lower.bbox_w
        and max(a[0], b[0]) > lower.bbox_x
    ]
    boxes_above = max(
        s.bbox_y + s.bbox_h
        for s in graph.sections.values()
        if s.bbox_y + s.bbox_h < lower.bbox_y
        and s.bbox_x < lower.bbox_x + lower.bbox_w
        and lower.bbox_x < s.bbox_x + s.bbox_w
    )
    in_gap = [y for y in above if y > boxes_above]
    assert in_gap
    assert max(in_gap) <= title_top


@pytest.mark.parametrize(
    ("path", "options"),
    [
        (
            "examples/topologies/packed_cell_cellmate_bypass_no_handoff.mmd",
            {"font_scale": 2.0},
        ),
        (
            "examples/topologies/packed_cell_cellmate_bypass_entry_y.mmd",
            {"font_scale": 2.0},
        ),
        ("tests/fixtures/topologies/novel_transcripts_repro.mmd", {"font_scale": 2.0}),
        (
            "tests/fixtures/regressions/riboseq_row_trunk_subrun.mmd",
            {"x_spacing": 50.0},
        ),
    ],
)
def test_a_run_in_a_gap_too_short_for_both_margins_keeps_off_the_box_it_passes(
    path: str, options: dict[str, object]
) -> None:
    """A bundle turns into its target's port through a gap narrower than a
    margin off each side: it stands nearer the box it enters, and every run
    keeps the full margin off each box holding neither end of its route."""
    file = ROOT / path
    prepared = prepare_graph(
        file.read_text(), source_dir=str(file.parent), layout_options=options
    )
    plan = build_render_plan(prepared, resolve_theme(prepared))
    graph = plan.graph
    record = corridor_record_of(graph)
    assert record is not None
    owners = _clearance_node_sections(graph)
    boxes = {
        sid: (s.bbox_x, s.bbox_y, s.bbox_x + s.bbox_w, s.bbox_y + s.bbox_h)
        for sid, s in graph.sections.items()
        if s.bbox_w > 0 and s.bbox_h > 0
    }
    with graph_radius_context(graph):
        row_limit = inter_row_edge_clearance()
    short = []
    for route, points in zip(plan.routes, plan.route_polylines, strict=True):
        source, target, line = route.edge.source, route.edge.target, route.line_id
        if len(record.runs.get((source, target, line), ())) < 2:
            continue
        own = owners.get(source, frozenset()) | owners.get(target, frozenset())
        for (x0, y0), (x1, y1) in zip(points, points[1:]):
            along_x = y0 == y1 and x0 != x1
            if not along_x and not (x0 == x1 and y0 != y1):
                continue
            at, lo, hi = (y0, *sorted((x0, x1))) if along_x else (x0, *sorted((y0, y1)))
            limit = row_limit if along_x else EDGE_TO_BUNDLE_CLEARANCE
            for sid, (bx0, by0, bx1, by1) in boxes.items():
                a0, a1, n0, n1 = (
                    (bx0, bx1, by0, by1) if along_x else (by0, by1, bx0, bx1)
                )
                if sid in own or hi <= a0 or lo >= a1 or n0 <= at <= n1:
                    continue
                distance = n0 - at if at < n0 else at - n1
                if distance < limit - SAME_COORD_TOLERANCE:
                    short.append((line, source, target, sid, round(distance, 2)))
    assert not short


def test_a_route_off_its_records_runs_is_a_routing_abort() -> None:
    """A route that does not draw its record's runs aborts the render as every
    other routing defect does."""
    graph, _points = _drawn(
        "examples/topologies/bottom_exit_stacked_right_entry_fan.mmd"
    )
    route = next(
        r
        for r in build_render_plan(graph, resolve_theme(graph)).routes
        if r.edge.target == "upper_target__entry_right"
    )
    with pytest.raises(ROUTING_ABORTS, match="for record runs"):
        _record_regions(graph, route, [])


def test_mates_of_unequal_run_counts_refuse_as_a_routing_abort() -> None:
    """Bundle mates whose records state different runs refuse the bundle as a
    routing defect: the shortest-run measure counts only the mates taking a
    run's two turns with it, so it reads no run a mate does not have."""
    with pytest.raises(ROUTING_ABORTS, match="l4 runs xyx, l3 runs xyxyx"):
        _drawn("tests/data/gate_witnesses/f8401189.mmd", stroke_scale=3.0)
