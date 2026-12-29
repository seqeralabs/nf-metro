"""Where the corridor runs of a map are drawn, and the maps and layout
options whose render holds every routing invariant."""

from __future__ import annotations

import warnings
from collections.abc import Mapping
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout import route_reservations
from nf_metro.layout.routing import member_geometry, planning
from nf_metro.layout.routing.offsets import compute_station_offsets
from nf_metro.parser.model import MetroGraph
from nf_metro.render import svg

ROOT = Path(__file__).parents[1]


def _laid(
    relative_path: str, layout_options: Mapping[str, object] | None = None
) -> tuple[MetroGraph, svg.ObservedRenderPlan]:
    path = ROOT / relative_path
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(
            path.read_text(),
            source_dir=str(path.parent),
            layout_options=layout_options,
        )
        observed = svg.build_observed_render_plan(graph, resolve_theme(graph))
    return graph, observed


def _drawn(relative_path: str) -> dict[tuple[str, str, str], list]:
    _graph, observed = _laid(relative_path)
    return {
        (route.edge.source, route.edge.target, route.line_id): route.points
        for route in observed.plan.routes
    }


@pytest.mark.parametrize(
    ("relative_path", "layout_options"),
    (
        ("examples/variant_calling.mmd", {"track_gap": 0.0}),
        ("examples/guide/03_fan_out.mmd", {"stroke_scale": 0.5}),
        ("examples/topologies/exit_run_three_drop_columns.mmd", {"track_gap": 0.0}),
        ("examples/variantbenchmarking.mmd", {"stroke_scale": 0.9}),
        ("examples/variantbenchmarking_auto.mmd", {"stroke_scale": 0.9}),
        ("examples/genomeassembly.mmd", {"stroke_scale": 0.3}),
        ("examples/genomeassembly.mmd", {"stroke_scale": 0.5}),
        ("examples/genomeassembly.mmd", {"stroke_scale": 0.7}),
        ("examples/genomeassembly.mmd", {"label_angle": 30.0}),
        (
            "examples/topologies/corridor_fed_trunk_output_spur.mmd",
            {"section_x_gap": 0.0},
        ),
        (
            "examples/rnaseq_sections.mmd",
            {
                "directional": True,
                "font_scale": 0.8,
                "section_x_gap": 0.0,
                "stroke_scale": 0.9,
            },
        ),
        (
            "examples/topologies/same_destination_vertical_convergence.mmd",
            {"compact_offsets": True},
        ),
        ("examples/topologies/bypass_fan_in_outer_slot.mmd", {"font_scale": 2.0}),
        ("examples/topologies/bypass_fan_in_outer_slot.mmd", {"stroke_scale": 0.5}),
        (
            "examples/topologies/symmetric_diamond_odd_slot_entry.mmd",
            {"font_scale": 2.0},
        ),
        ("tests/fixtures/tb_exit_terminal_on_carrier.mmd", {"fold_threshold": 8}),
        ("tests/fixtures/curve_invariant_repros/riboseq_inter_row_corridor.mmd", None),
        (
            "tests/fixtures/curve_invariant_repros/riboseq_inter_row_corridor.mmd",
            {"label_angle": 10.0},
        ),
    ),
)
def test_map_renders_under_layout_options(
    relative_path: str, layout_options: dict[str, object] | None
) -> None:
    """Each option set pitches lanes or places columns off the defaults, and the
    render holds every routing invariant there."""
    _laid(relative_path, layout_options)


def test_same_line_edges_into_one_port_share_one_lane() -> None:
    """Two authored ``riboseq`` networks enter ``orf_calling`` through one port,
    which draws one lane per line."""
    drawn = _drawn("examples/topologies/junction_entry_lane_step.mmd")
    landings = {
        source: points[-2:]
        for (source, target, line), points in drawn.items()
        if (target, line) == ("orf_calling__entry_left", "riboseq")
    }

    assert set(landings) == {
        "preprocessing__exit_right",
        "__junction_alignment__exit_right",
    }
    first, second = landings.values()
    assert first == second


def test_flow_start_entry_orders_feeders_by_descent_corridor() -> None:
    """``s7``'s RIGHT entry is fed from above by ``lower`` and ``upper`` and from
    below by ``feeder``, which drops furthest out: the climbing feeder takes the
    bottom lane so its turn-in nests under the two descents instead of crossing
    ``upper`` at the port."""
    graph, _observed = _laid(
        "examples/topologies/same_destination_vertical_convergence.mmd"
    )
    offsets = compute_station_offsets(graph)
    lanes = sorted(
        graph.station_lines("s7__entry_right"),
        key=lambda line_id: offsets[("s7__entry_right", line_id)],
    )
    assert lanes == ["lower", "upper", "feeder"]


RIBOSEQ_TOP_CORRIDOR_EDGES = (
    ("__junction_alignment__exit_right", "te__entry_left", "rnaseq"),
    ("__junction_alignment__exit_right", "psite_id__entry_left", "riboseq"),
    ("novel_transcripts__exit_right", "orf_calling__entry_left", "annotation"),
)

RIBOSEQ_MAPS = (
    "examples/riboseq_metro.mmd",
    "tests/fixtures/curve_invariant_repros/riboseq_inter_row_corridor.mmd",
)


@pytest.mark.parametrize("relative_path", RIBOSEQ_MAPS)
def test_unowned_lane_pair_seats_on_the_side_its_end_turns_take(
    relative_path: str,
) -> None:
    """Three lines drop from the right into one row corridor, run left, and drop
    again.  ``rnaseq`` turns down at an end inside ``riboseq``'s run and
    ``riboseq`` turns up at an end inside ``rnaseq``'s, so ``rnaseq`` seats
    below ``riboseq`` whatever their connector ranks say.  ``rnaseq`` joins and
    leaves inside ``annotation``'s run, from above and downward, so the two
    cross once whichever is lower; ``rnaseq`` seats below ``annotation``, on
    the side it leaves by, and ``riboseq`` and ``annotation`` run on to the
    left margin one pitch apart."""
    drawn = _drawn(relative_path)

    for edge_key, coordinate in zip(
        RIBOSEQ_TOP_CORRIDOR_EDGES, (337.8, 329.8, 333.8), strict=True
    ):
        (_run_x, run_y), (_end_x, end_y) = drawn[edge_key][2:4]
        assert run_y == pytest.approx(coordinate) == end_y


@pytest.mark.parametrize("relative_path", RIBOSEQ_MAPS)
def test_merge_fed_confluence_descent_is_drawn_inboard(relative_path: str) -> None:
    """``annotation`` enters section 4 directly while ``riboseq`` arrives
    through a merge junction whose convergence owns its west descent, so
    ``annotation``'s free descent is drawn one pitch inboard of ``riboseq``'s,
    the side its corridor lane takes."""
    drawn = _drawn(relative_path)[RIBOSEQ_TOP_CORRIDOR_EDGES[2]]

    assert drawn[3][0] == pytest.approx(34.0) == drawn[4][0]


@pytest.mark.parametrize(
    ("relative_path", "layout_options"),
    (
        ("examples/riboseq_metro.mmd", None),
        ("tests/fixtures/curve_invariant_repros/riboseq_inter_row_corridor.mmd", None),
        (
            "tests/fixtures/curve_invariant_repros/riboseq_inter_row_corridor.mmd",
            {"label_angle": 10.0},
        ),
    ),
)
def test_member_geometry_leaves_convergence_context_in_place(
    relative_path: str,
    layout_options: dict[str, object] | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A convergence leg rides member geometry only as gap-population context;
    its convergence plan emits it, so no member-geometry pass moves its
    copy."""
    context_routes: list = []
    real_context_route = member_geometry._convergence_context_route
    real_execution = planning.build_member_geometry_execution
    executions = 0

    def record_context(ctx, key, family_id):
        route = real_context_route(ctx, key, family_id)
        if route is not None:
            context_routes.append((route, list(route.points)))
        return route

    def check_execution(*args, **kwargs):
        nonlocal executions
        context_routes.clear()
        execution = real_execution(*args, **kwargs)
        executions += 1
        for route, points in context_routes:
            assert route.points == points, route.edge
        return execution

    monkeypatch.setattr(member_geometry, "_convergence_context_route", record_context)
    monkeypatch.setattr(planning, "build_member_geometry_execution", check_execution)
    _laid(relative_path, layout_options)
    assert executions
    assert any(
        (route.edge.source, route.edge.target, route.line_id)
        == (
            "__junction_preprocessing__exit_right",
            "__merge_orf_calling__entry_left__riboseq",
            "riboseq",
        )
        for route, _points in context_routes
    )


def test_endpoint_section_lead_is_not_filed_in_a_neighbouring_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``germline`` leg into ``annotation``'s left entry runs inside the
    ``annotation`` band, so no gap region files it."""
    real_region = route_reservations._corridor_region
    filed: list[object] = []

    def spy(graph, segment, segments, span, connector_ids, member, extents):
        corridor = real_region(
            graph, segment, segments, span, connector_ids, member, extents
        )
        if segment.after is None and (
            member.source.station_id,
            member.target.station_id,
            member.line_id,
        ) == ("__junction_post_vc__exit_right", "annotation__entry_left", "germline"):
            filed.append(corridor)
        return corridor

    monkeypatch.setattr(route_reservations, "_corridor_region", spy)
    _laid("tests/fixtures/regressions/cross_column_perp_entry_overflow.mmd")
    assert filed
    assert set(filed) == {None}


@pytest.mark.parametrize(
    "relative_path",
    ("examples/topologies/merge_right_entry.mmd", "examples/riboseq_metro.mmd"),
)
def test_an_exit_turn_gap_allocation_is_settled_by_the_next_execution(
    relative_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The member-geometry execution that allocates pending exit-turn gaps is
    followed by one that plans against the settled allocation."""
    executions: list[tuple[bool, bool]] = []
    real_execution = planning.build_member_geometry_execution

    def record(*args, **kwargs):
        executions.append(
            (
                bool(kwargs["pending_exit_turn_plan_ids"]),
                bool(kwargs["settled_exit_turn_plan_ids"]),
            )
        )
        return real_execution(*args, **kwargs)

    monkeypatch.setattr(planning, "build_member_geometry_execution", record)
    _laid(relative_path)

    assert any(
        allocation[0] and settled[1]
        for allocation, settled in zip(executions, executions[1:], strict=False)
    )


def test_cross_column_overflow_at_narrow_spacing_renders_without_a_curve_abort() -> (
    None
):
    _laid(
        "tests/fixtures/regressions/cross_column_perp_entry_overflow.mmd",
        {"section_x_gap": 30.0, "y_spacing": 90.0},
    )
