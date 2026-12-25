"""Non-convergence member geometry is planned once and emitted exactly."""

import json
import warnings
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import pytest
from route_plan_records import realised_reservation

import nf_metro.layout.routing.member_geometry as member_geometry
from nf_metro.api import RenderConfig, prepare_graph, render_graph, resolve_theme
from nf_metro.layout.constants import (
    CURVE_RADIUS,
    DIAGONAL_RUN,
    OFFSET_STEP,
)
from nf_metro.layout.route_plan import (
    BindingKind,
    ConvergenceEndpointRole,
    EmissionMemberId,
    RouteMemberGapChannel,
    RouteMemberGeometryPlan,
    RouteMemberGeometryPlanId,
    RouteSystemId,
    build_route_plan_query,
    build_route_semantic_scaffold,
    serialize_route_plan,
)
from nf_metro.layout.route_reservations import (
    ColumnGapRegion,
    CorridorOrientation,
    RowGapRegion,
    drawn_corridor_containment,
)
from nf_metro.layout.routing.common import Direction, OffsetRegime, RoutedPath
from nf_metro.layout.routing.context import _build_routing_context
from nf_metro.layout.routing.core import (
    _route_edges,
    observe_route_edges,
)
from nf_metro.layout.routing.corners import (
    _corner_travel_units,
    concentric_corner_radius_at,
)
from nf_metro.layout.routing.corridor_cohort_integration import (
    CorridorCohortCompilationError,
    CorridorCohortFailure,
    CorridorCohortLedger,
    CorridorCohortLedgerClaim,
    CorridorCohortObstacleProvenance,
    CorridorCohortTarget,
    CorridorScalarOwnerKind,
    CorridorScalarVariable,
    _atomic_components,
    _BoundClaim,
    _FootprintOrder,
    _FootprintTerm,
    _MemberFootprintModel,
    _physical_components,
)
from nf_metro.layout.routing.corridor_cohorts import (
    CorridorAllocationFailureReason,
    CorridorClearanceShortfall,
)
from nf_metro.layout.routing.families import RouteFamilyId
from nf_metro.layout.routing.normalize import _size_concentric_cohorts
from nf_metro.layout.routing.offsets import compute_station_offsets
from nf_metro.layout.routing.reserved_bands import (
    build_reserved_corridors,
)
from nf_metro.layout.settlement_demand import (
    BoundaryClearanceRequirement,
    BoundaryClearanceRequirementKind,
    SettlementAxis,
)
from nf_metro.parser.model import Edge, MetroGraph, Section, Station
from nf_metro.parser.route_topology import ConnectorId, ResolvedEdge
from nf_metro.render.svg import build_observed_render_plan

ROOT = Path(__file__).parents[1]

OWNED_CORNER_RENDER_FIXTURES = (
    "examples/topologies/convergent_offrow_exit_climb.mmd",
    "examples/topologies/same_line_fan_distinct_descent.mmd",
    "examples/genomic_pipeline.mmd",
    "examples/topologies/packed_cell_right_exit_left_entry_wrap.mmd",
    "examples/topologies/plan_owned_distinct_lane_separation.mmd",
)


def _observe(path: Path):
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    observation = observe_route_edges(
        graph, station_offsets=compute_station_offsets(graph)
    )
    return graph, observation


def _route_for_plan(observation, plan):
    return next(
        route
        for route in observation.routes
        if ResolvedEdge(route.edge.source, route.edge.target, route.line_id)
        == plan.edge
    )


def _assert_channels_equal_emission(observation, plan) -> None:
    route = _route_for_plan(observation, plan)
    assert route.route_system_disposition == "planned"
    assert str(plan.id) in route.route_plan_ids
    assert route.route_system_owned_segment_ranks == tuple(
        dict.fromkeys(channel.segment_rank for channel in plan.gap_channels)
    )
    assert tuple(route.gap_slots) == plan.gap_slots
    for channel in plan.gap_channels:
        assert tuple(route.points[channel.segment_rank : channel.segment_rank + 2]) == (
            channel.start,
            channel.end,
        )


def test_member_planning_has_no_compatibility_context() -> None:
    path = ROOT / "examples" / "topologies" / "aligner_row_pinned_continuation.mmd"
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    ctx = _build_routing_context(
        graph,
        DIAGONAL_RUN,
        CURVE_RADIUS,
        compute_station_offsets(graph),
    )
    assert not hasattr(ctx, "compatibility_edges")
    assert not hasattr(member_geometry, "_append_compatibility_context")


def test_exit_turn_channel_is_a_published_member_geometry_decision() -> None:
    _graph, observation = _observe(
        ROOT / "examples" / "topologies" / "exit_run_three_drop_columns.mmd"
    )
    plan = next(
        item
        for item in observation.plan.member_geometry_plans
        if item.edge
        == ResolvedEdge("__junction_c__exit_right", "e__entry_left", "main")
    )

    assert len(plan.gap_channels) == 1
    assert plan.exit_turn_axis_id is not None
    system = next(
        item for item in observation.plan.systems if item.id == plan.system_id
    )
    assert plan.id in system.member_geometry_plan_ids
    _assert_channels_equal_emission(observation, plan)


def test_multi_gap_wrap_channels_are_planned_on_their_exit_turn_axes() -> None:
    """Each wrap member turns down on its own exit-turn axis, outside any fan."""
    _graph, observation = _observe(
        ROOT / "examples" / "topologies" / "funcprofiler_upstream.mmd"
    )
    plans = tuple(
        item
        for item in observation.plan.member_geometry_plans
        if item.edge.source == "__junction_profiling__exit_right"
        and item.edge.target == "Output__entry_left"
    )
    axes = {
        axis.id: axis.coordinate
        for exit_turn_plan in observation.plan.exit_turn_plans
        if exit_turn_plan.source_id == "__junction_profiling__exit_right"
        for axis in exit_turn_plan.axes
    }

    assert len(plans) == 7
    assert all(len(plan.gap_channels) == 2 for plan in plans)
    assert all(
        axes[plan.exit_turn_axis_id] == plan.gap_channels[0].start[0] for plan in plans
    )
    assert all(plan.fan_plan_id is None for plan in plans)
    for channel_rank in range(2):
        coordinates = [plan.gap_channels[channel_rank].start[0] for plan in plans]
        deltas = [
            following - preceding
            for preceding, following in zip(coordinates, coordinates[1:])
        ]
        assert len({delta > 0.0 for delta in deltas}) == 1
        assert all(abs(delta) == OFFSET_STEP for delta in deltas)
    for plan in plans:
        _assert_channels_equal_emission(observation, plan)


def test_same_line_fanout_opening_is_coincident_before_member_freeze() -> None:
    _graph, observation = _observe(
        ROOT / "examples" / "topologies" / "divergent_fanout_split.mmd"
    )
    plans = tuple(
        item
        for item in observation.plan.member_geometry_plans
        if item.edge.source == "__junction_src__exit_right"
    )

    assert len(plans) == 2
    assert len({plan.gap_channels[0].start[0] for plan in plans}) == 1
    for plan in plans:
        _assert_channels_equal_emission(observation, plan)


def _arc_centre(
    points: list[tuple[float, float]], corner: int, radius: float
) -> tuple[float, float]:
    """The centre of the arc rounding ``points[corner]`` at *radius*."""
    turn_in, turn_out = _corner_travel_units(*points[corner - 1 : corner + 2])
    return (
        points[corner][0] + radius * (turn_out[0] - turn_in[0]),
        points[corner][1] + radius * (turn_out[1] - turn_in[1]),
    )


@pytest.mark.parametrize("radius_index", (0, 1), ids=("incoming", "outgoing"))
def test_member_geometry_validator_rejects_changed_flanking_radius(
    radius_index: int,
) -> None:
    points = ((0.0, 0.0), (50.0, 0.0), (50.0, 100.0), (150.0, 100.0))
    offsets = (OFFSET_STEP, OFFSET_STEP)
    bases = (CURVE_RADIUS, CURVE_RADIUS + 2.0)
    radii = tuple(
        concentric_corner_radius_at(
            *points[index : index + 3], offsets[index], bases[index]
        )
        for index in range(2)
    )
    channel = RouteMemberGapChannel(1, points[1], points[2], 0, 0, Direction.D)
    plan = RouteMemberGeometryPlan(
        RouteMemberGeometryPlanId("plan"),
        RouteSystemId("system"),
        EmissionMemberId("member"),
        ResolvedEdge("source", "target", "line"),
        ("connector",),
        RouteFamilyId.BYPASS_FAMILY,
        points,
        radii,
        OffsetRegime.BAKED,
        False,
        (),
        None,
        (channel,),
        ((1, offsets),),
        ((1, bases),),
    )
    route = member_geometry.fresh_member_route(plan, Edge("source", "target", "line"))
    route.route_system_disposition = "planned"
    execution = member_geometry.MemberGeometryExecution(
        (plan,), MappingProxyType({}), MappingProxyType({plan.edge: plan})
    )
    assert route.curve_radii is not None
    route.curve_radii[radius_index] += 1.0

    with pytest.raises(RuntimeError, match="differs from its concentric radius"):
        member_geometry.validate_member_geometry_emission([route], execution)


def test_member_geometry_validator_accepts_boundary_channel_radius() -> None:
    points = ((0.0, 0.0), (0.0, 100.0), (50.0, 100.0))
    radius = concentric_corner_radius_at(*points, OFFSET_STEP, base_radius=CURVE_RADIUS)
    channel = RouteMemberGapChannel(0, points[0], points[1], 0, 0, Direction.D)
    plan = RouteMemberGeometryPlan(
        RouteMemberGeometryPlanId("plan"),
        RouteSystemId("system"),
        EmissionMemberId("member"),
        ResolvedEdge("source", "target", "line"),
        ("connector",),
        RouteFamilyId.BYPASS_FAMILY,
        points,
        (radius,),
        OffsetRegime.BAKED,
        False,
        (),
        None,
        (channel,),
        ((0, (None, OFFSET_STEP)),),
        ((0, (None, CURVE_RADIUS)),),
    )
    route = member_geometry.fresh_member_route(plan, Edge("source", "target", "line"))
    execution = member_geometry.MemberGeometryExecution(
        (plan,), MappingProxyType({}), MappingProxyType({plan.edge: plan})
    )

    member_geometry.validate_member_geometry_emission([route], execution)


@pytest.mark.parametrize(
    "missing",
    ("offsets", "bases", "offset", "base"),
)
def test_member_geometry_validator_rejects_missing_corner_inputs(
    missing: str,
) -> None:
    points = ((0.0, 0.0), (50.0, 0.0), (50.0, 100.0), (150.0, 100.0))
    channel = RouteMemberGapChannel(1, points[1], points[2], 0, 0, Direction.D)
    plan = RouteMemberGeometryPlan(
        RouteMemberGeometryPlanId("plan"),
        RouteSystemId("system"),
        EmissionMemberId("member"),
        ResolvedEdge("source", "target", "line"),
        ("connector",),
        RouteFamilyId.BYPASS_FAMILY,
        points,
        (CURVE_RADIUS, CURVE_RADIUS),
        OffsetRegime.BAKED,
        False,
        (),
        None,
        (channel,),
        (
            ()
            if missing == "offsets"
            else ((1, (None if missing == "offset" else 0.0, 0.0)),)
        ),
        (
            ()
            if missing == "bases"
            else ((1, (None if missing == "base" else CURVE_RADIUS, CURVE_RADIUS)),)
        ),
    )
    route = member_geometry.fresh_member_route(plan, Edge("source", "target", "line"))
    execution = member_geometry.MemberGeometryExecution(
        (plan,), MappingProxyType({}), MappingProxyType({plan.edge: plan})
    )

    with pytest.raises(RuntimeError, match="has no concentric inputs"):
        member_geometry.validate_member_geometry_emission([route], execution)


def test_member_geometry_validator_attributes_missing_corner_points() -> None:
    points = (
        (0.0, 0.0),
        (50.0, 0.0),
        (50.0, 100.0),
        (150.0, 100.0),
    )
    channel = RouteMemberGapChannel(1, points[1], points[2], 0, 0, Direction.D)
    plan = RouteMemberGeometryPlan(
        RouteMemberGeometryPlanId("plan"),
        RouteSystemId("system"),
        EmissionMemberId("member"),
        ResolvedEdge("source", "target", "line"),
        ("connector",),
        RouteFamilyId.BYPASS_FAMILY,
        points,
        (CURVE_RADIUS, CURVE_RADIUS),
        OffsetRegime.BAKED,
        False,
        (),
        None,
        (channel,),
        ((1, (0.0, 0.0)), (2, (0.0, None))),
        ((1, (CURVE_RADIUS, CURVE_RADIUS)), (2, (CURVE_RADIUS, None))),
    )
    route = member_geometry.fresh_member_route(plan, Edge("source", "target", "line"))
    route.points = route.points[:3]
    execution = member_geometry.MemberGeometryExecution(
        (plan,), MappingProxyType({}), MappingProxyType({plan.edge: plan})
    )

    with pytest.raises(RuntimeError, match="has no complete corner points"):
        member_geometry.validate_member_geometry_emission([route], execution)


def test_member_geometry_validator_attributes_missing_flanking_radius() -> None:
    points = ((0.0, 0.0), (50.0, 0.0), (50.0, 100.0), (150.0, 100.0))
    channel = RouteMemberGapChannel(1, points[1], points[2], 0, 0, Direction.D)
    plan = RouteMemberGeometryPlan(
        RouteMemberGeometryPlanId("plan"),
        RouteSystemId("system"),
        EmissionMemberId("member"),
        ResolvedEdge("source", "target", "line"),
        ("connector",),
        RouteFamilyId.BYPASS_FAMILY,
        points,
        (CURVE_RADIUS, CURVE_RADIUS),
        OffsetRegime.BAKED,
        False,
        (),
        None,
        (channel,),
        ((1, (0.0, 0.0)), (2, (0.0, None))),
        ((1, (CURVE_RADIUS, CURVE_RADIUS)), (2, (CURVE_RADIUS, None))),
    )
    route = member_geometry.fresh_member_route(plan, Edge("source", "target", "line"))
    route.curve_radii = [CURVE_RADIUS]
    execution = member_geometry.MemberGeometryExecution(
        (plan,), MappingProxyType({}), MappingProxyType({plan.edge: plan})
    )

    with pytest.raises(RuntimeError, match="lost corner radius at index 1"):
        member_geometry.validate_member_geometry_emission([route], execution)


def test_member_plans_persist_exact_connector_ownership() -> None:
    graph, observation = _observe(
        ROOT / "examples" / "topologies" / "funcprofiler_upstream.mmd"
    )
    scaffold = build_route_semantic_scaffold(graph)

    assert observation.plan.member_geometry_plans
    for plan in observation.plan.member_geometry_plans:
        assert plan.connector_ids == scaffold.connector_ids_for_edge(plan.edge)

    payload = json.loads(serialize_route_plan(observation.plan))
    encoded = {
        item["id"]: tuple(item["connector_ids"])
        for item in payload["member_geometry_plans"]
    }
    assert encoded == {
        plan.id: plan.connector_ids for plan in observation.plan.member_geometry_plans
    }


def test_reportho_owned_lead_is_frozen_at_its_concentric_radius() -> None:
    path = ROOT / "tests" / "fixtures" / "route_reservations" / "reportho.metro"
    graph, observation = _observe(path)
    plan = next(
        item
        for item in observation.plan.member_geometry_plans
        if item.edge.source == "__junction_fetch_ortho__exit_right"
        and item.edge.line_id == "main"
    )
    route = _route_for_plan(observation, plan)
    fresh = member_geometry.fresh_member_route(
        plan,
        Edge(plan.edge.source, plan.edge.target, plan.edge.line_id),
    )

    assert route.curve_radii is not None
    assert (
        tuple(route.curve_radii) == plan.curve_radii == tuple(fresh.curve_radii or ())
    )
    assert route.curve_radii[0] == pytest.approx(CURVE_RADIUS)
    assert route.concentric_corner_offsets_by_segment == dict(
        plan.concentric_corner_offsets_by_segment
    )
    assert route.concentric_corner_bases_by_segment == dict(
        plan.concentric_corner_bases_by_segment
    )
    before = (
        tuple(route.curve_radii),
        dict(route.concentric_corner_offsets_by_segment),
        dict(route.concentric_corner_bases_by_segment),
    )
    _size_concentric_cohorts(
        observation.routes,
        CURVE_RADIUS,
        compute_station_offsets(graph),
        OFFSET_STEP,
    )
    assert (
        tuple(route.curve_radii),
        route.concentric_corner_offsets_by_segment,
        route.concentric_corner_bases_by_segment,
    ) == before


def test_owned_coincident_terminal_corners_match_their_frozen_plans() -> None:
    _graph, observation = _observe(ROOT / "examples" / "genomic_pipeline.mmd")
    plans = [
        plan
        for plan in observation.plan.member_geometry_plans
        if plan.edge.source == "annotation__exit_right"
        and plan.edge.target == "reporting__entry_left"
    ]

    assert {plan.edge.line_id for plan in plans} == {
        "germline",
        "somatic",
        "tumor_only",
    }
    for plan in plans:
        route = _route_for_plan(observation, plan)
        assert tuple(route.curve_radii or ()) == plan.curve_radii
        assert route.concentric_corner_offsets_by_segment == dict(
            plan.concentric_corner_offsets_by_segment
        )
        assert route.concentric_corner_bases_by_segment == dict(
            plan.concentric_corner_bases_by_segment
        )


@pytest.mark.parametrize("relative_path", OWNED_CORNER_RENDER_FIXTURES)
def test_owned_corner_preview_regressions_match_plans_and_render(
    relative_path: str,
) -> None:
    path = ROOT / relative_path
    graph, observation = _observe(path)

    assert observation.plan.member_geometry_plans
    for plan in observation.plan.member_geometry_plans:
        route = _route_for_plan(observation, plan)
        assert (
            None if route.curve_radii is None else tuple(route.curve_radii)
        ) == plan.curve_radii
        assert route.concentric_corner_offsets_by_segment == dict(
            plan.concentric_corner_offsets_by_segment
        )
        assert route.concentric_corner_bases_by_segment == dict(
            plan.concentric_corner_bases_by_segment
        )

    assert (
        render_graph(
            graph,
            resolve_theme(graph),
            RenderConfig(chrome_css=False),
        ).find("<svg ")
        > 0
    )


def test_blocked_riser_members_publish_their_frozen_corner_templates() -> None:
    _graph, observation = _observe(
        ROOT / "examples" / "topologies" / "same_destination_vertical_convergence.mmd"
    )

    assert observation.plan.member_geometry_plans
    for plan in observation.plan.member_geometry_plans:
        route = _route_for_plan(observation, plan)
        assert (
            None if route.curve_radii is None else tuple(route.curve_radii)
        ) == plan.curve_radii
        assert route.concentric_corner_offsets_by_segment == dict(
            plan.concentric_corner_offsets_by_segment
        )
        assert route.concentric_corner_bases_by_segment == dict(
            plan.concentric_corner_bases_by_segment
        )

    blocker = next(
        plan
        for plan in observation.plan.member_geometry_plans
        if plan.edge.source == "__junction_s0__exit_right"
        and plan.edge.target == "s7__entry_right"
        and plan.edge.line_id == "lower"
    )
    assert blocker.family_id is member_geometry.RouteFamilyId.RIGHT_ENTRY_WRAP
    assert blocker.owns_complete_path
    route = _route_for_plan(observation, blocker)
    assert tuple(route.points) == blocker.points
    assert route.route_system_owned_segment_ranks == tuple(
        range(len(blocker.points) - 1)
    )
    assert blocker.gap_channels
    for channel in blocker.gap_channels:
        assert tuple(route.points[channel.segment_rank : channel.segment_rank + 2]) == (
            channel.start,
            channel.end,
        )


@pytest.mark.parametrize("corruption", ("radius", "map"))
def test_member_geometry_validator_rejects_owned_corner_plan_drift(
    corruption: str,
) -> None:
    path = ROOT / "tests" / "fixtures" / "route_reservations" / "reportho.metro"
    _graph, observation = _observe(path)
    plan = next(
        item
        for item in observation.plan.member_geometry_plans
        if item.edge.source == "__junction_fetch_ortho__exit_right"
        and item.edge.line_id == "main"
    )
    route = member_geometry.fresh_member_route(
        plan,
        Edge(plan.edge.source, plan.edge.target, plan.edge.line_id),
    )
    execution = member_geometry.MemberGeometryExecution(
        (plan,), MappingProxyType({}), MappingProxyType({plan.edge: plan})
    )
    if corruption == "radius":
        assert route.curve_radii is not None
        route.curve_radii[0] += 1.0
        bases = list(route.concentric_corner_bases_by_segment[1])
        assert bases[0] is not None
        bases[0] += 1.0
        route.concentric_corner_bases_by_segment[1] = tuple(bases)
        match = "owned corner radius changed"
    else:
        offsets = list(route.concentric_corner_offsets_by_segment[2])
        assert offsets[0] is not None
        offsets[0] += 1.0
        route.concentric_corner_offsets_by_segment[2] = tuple(offsets)
        match = "owned corner inputs changed"

    with pytest.raises(RuntimeError, match=match):
        member_geometry.validate_member_geometry_emission([route], execution)


def test_trunk_slot_settles_before_adjacent_gap_channels_freeze() -> None:
    _graph, observation = _observe(
        ROOT / "examples" / "topologies" / "fan_in_merge.mmd"
    )
    plan = next(
        item
        for item in observation.plan.member_geometry_plans
        if item.edge
        == ResolvedEdge("__junction_source__exit_right", "sink__entry_left", "aux")
    )
    route = _route_for_plan(observation, plan)
    main = next(
        item
        for item in observation.routes
        if (item.edge.source, item.edge.target, item.line_id)
        == ("__junction_source__exit_right", "__merge_sink__entry_left__main", "main")
    )

    # aux runs one lane outside main through both corners of the trunk.
    (descent, trunk_y), (rise, _) = plan.points[2:4]
    assert plan.owned_segment_ranks == (1, 3)
    assert descent == main.points[2][0] - OFFSET_STEP
    assert trunk_y == main.points[2][1] + OFFSET_STEP
    assert rise == main.points[3][0] + OFFSET_STEP
    assert tuple(route.points[2:4]) == plan.points[2:4]
    _assert_channels_equal_emission(observation, plan)


def test_distinct_line_fan_traverses_bundle_before_member_freeze() -> None:
    """A fan's traverses nest in one corridor, and each slot names that gap.

    Freezing a descent hides the route from the passes keyed off an unowned
    opening descent, so a traverse nested after the freeze could never reach its
    bundle-mate's corridor.
    """
    _graph, observation = _observe(
        ROOT / "examples" / "topologies" / "same_line_fan_distinct_descent.mmd"
    )
    plans = {
        item.edge.target: item
        for item in observation.plan.member_geometry_plans
        if item.edge.source == "__junction_src__exit_right"
        and item.edge.target != "cont__entry_left"
    }

    green = plans["far__entry_top"]
    reds = (plans["near__entry_left"], plans["mid__entry_left"])
    for red in reds:
        # red leaves the fork above green and descends inside it, so the two
        # cross once on the fork's runway and nest from the traverse on.
        assert red.points[1][0] == green.points[1][0] - OFFSET_STEP
        assert red.points[2][1] == green.points[2][1] - OFFSET_STEP
        assert red.points[2][1] == red.points[3][1]
        assert red.points[2][0] > red.points[3][0]
        assert _crossings(red.points, green.points) == [
            (red.points[1][0], green.points[0][1])
        ]
        assert red.trunk_slot == green.trunk_slot
        _assert_channels_equal_emission(observation, red)


def _crossings(first, second) -> list[tuple[float, float]]:
    """Where a horizontal run of one axis-aligned polyline crosses a vertical
    run of the other strictly inside both."""
    found = []
    for a, b in ((first, second), (second, first)):
        for (x0, y0), (x1, y1) in zip(a, a[1:]):
            if y0 != y1:
                continue
            for (u0, v0), (u1, v1) in zip(b, b[1:]):
                if u0 != u1:
                    continue
                if min(x0, x1) < u0 < max(x0, x1) and min(v0, v1) < y0 < max(v0, v1):
                    found.append((u0, y0))
    return sorted(found)


def test_one_segment_can_own_distinct_gap_row_claims() -> None:
    channels = (
        RouteMemberGapChannel(1, (20.0, 10.0), (20.0, 90.0), 0, 0, Direction.D),
        RouteMemberGapChannel(1, (20.0, 10.0), (20.0, 90.0), 0, 1, Direction.D),
    )
    plan = RouteMemberGeometryPlan(
        RouteMemberGeometryPlanId("plan"),
        RouteSystemId("system"),
        EmissionMemberId("member"),
        ResolvedEdge("source", "target", "line"),
        ("connector",),
        RouteFamilyId.BYPASS_FAMILY,
        ((0.0, 10.0), (20.0, 10.0), (20.0, 90.0)),
        None,
        OffsetRegime.BAKED,
        False,
        (),
        None,
        channels,
    )

    assert plan.gap_channels == channels
    with pytest.raises(ValueError, match="connector ownership is incomplete"):
        replace(plan, connector_ids=())
    with pytest.raises(ValueError, match="connector ownership is incomplete"):
        replace(plan, connector_ids=("connector", "connector"))
    route = member_geometry.fresh_member_route(plan, Edge("source", "target", "line"))
    assert plan.owned_segment_ranks == (1,)
    assert route.route_system_owned_segment_ranks == (1,)

    route.route_system_disposition = "planned"
    execution = member_geometry.MemberGeometryExecution(
        (plan,),
        MappingProxyType({}),
        MappingProxyType({plan.edge: plan}),
    )
    route.points[0] = (-10.0, 10.0)
    member_geometry.validate_member_geometry_emission([route], execution)
    route.points[2] = (20.0, 95.0)
    with pytest.raises(RuntimeError, match="channel geometry changed"):
        member_geometry.validate_member_geometry_emission([route], execution)

    with pytest.raises(ValueError, match="repeats a symbolic gap claim"):
        RouteMemberGeometryPlan(
            RouteMemberGeometryPlanId("duplicate"),
            RouteSystemId("system"),
            EmissionMemberId("member"),
            ResolvedEdge("source", "target", "line"),
            ("connector",),
            RouteFamilyId.BYPASS_FAMILY,
            ((0.0, 10.0), (20.0, 10.0), (20.0, 90.0)),
            None,
            OffsetRegime.BAKED,
            False,
            (),
            None,
            (channels[0], channels[0]),
        )
    with pytest.raises(ValueError, match="channel disagrees with its segment"):
        replace(
            plan,
            gap_channels=(
                replace(channels[0], start=(20.0, 12.0)),
                channels[1],
            ),
        )


def test_reservation_reroute_keeps_identity_and_reuses_settled_template() -> None:
    graph, first = _observe(ROOT / "examples" / "genomeassembly.mmd")
    routes, second_plan = _route_edges(
        graph,
        CURVE_RADIUS,
        compute_station_offsets(graph),
        observe_plan=True,
        reservations=first.plan,
    )
    assert second_plan is not None
    exit_axes = {
        str(axis.id): axis
        for exit_plan in second_plan.exit_turn_plans
        for axis in exit_plan.axes
    }
    for route in routes:
        if route.exit_turn_axis_id is None:
            continue
        assert route.exit_turn_segment_rank is not None
        axis = exit_axes[route.exit_turn_axis_id]
        start, end = route.points[
            route.exit_turn_segment_rank : route.exit_turn_segment_rank + 2
        ]
        assert start[axis.axis.point_index] == axis.coordinate
        assert end[axis.axis.point_index] == axis.coordinate

    first_by_id = {item.id: item for item in first.plan.member_geometry_plans}
    second_by_id = {item.id: item for item in second_plan.member_geometry_plans}
    shared = first_by_id.keys() & second_by_id.keys()

    assert shared
    corridors = build_reserved_corridors(graph, first.plan)
    for plan_id in shared:
        plan = second_by_id[plan_id]
        assert plan.consumed_reservation_ids == tuple(
            str(reservation.id)
            for reservation in first.plan.reservations
            if plan.member_id in reservation.claimant_member_ids
        )
        route = next(
            item
            for item in routes
            if ResolvedEdge(item.edge.source, item.edge.target, item.line_id)
            == plan.edge
        )
        for channel in plan.gap_channels:
            band = corridors.for_segment(
                plan.edge.source,
                plan.edge.target,
                plan.edge.line_id,
                channel.segment_rank,
            )
            if band is not None:
                assert band.lo <= channel.start[0] <= band.hi
            assert tuple(
                route.points[channel.segment_rank : channel.segment_rank + 2]
            ) == (channel.start, channel.end)


def _vertical_carrier(
    member_id: str, region: ColumnGapRegion
) -> tuple[_BoundClaim, CorridorScalarVariable]:
    edge_key = (f"{member_id}:source", f"{member_id}:target", member_id)
    ledger = CorridorCohortLedgerClaim(
        claim_id=member_id,
        reservation_id=f"reservation:{member_id}",
        reservation_rank=0,
        claim_rank=0,
        region=region,
        orientation=CorridorOrientation.VERTICAL,
        direction=Direction.D,
        lane_rank=0,
        member_id=member_id,
        member_geometry_plan_id=f"plan:{member_id}",
        edge_key=edge_key,
        family_id=RouteFamilyId.SAME_Y_STRAIGHT,
        connector_ids=(ConnectorId(f"connector:{member_id}"),),
        segment_rank=1,
        path_rank=0,
        endpoint_cohort_id=None,
        endpoint_network_rank=None,
        destination_boundary_axis_sign=None,
        network_id=None,
        reservation_complete=True,
    )
    target = CorridorCohortTarget(
        member_id,
        f"plan:{member_id}",
        edge_key,
        RouteFamilyId.SAME_Y_STRAIGHT,
        ledger.connector_ids,
        RoutedPath(Edge(edge_key[0], edge_key[1], member_id), member_id, []),
        True,
    )
    variable = CorridorScalarVariable(
        f"member-carrier|{member_id}",
        CorridorScalarOwnerKind.MEMBER_CARRIER,
        f"plan:{member_id}",
        member_id,
        edge_key,
        ledger.connector_ids,
        1,
        0,
        100.0,
    )
    return _BoundClaim(ledger, target, 0.0, 200.0, 100.0, None), variable


def test_carriers_in_different_gaps_compile_as_atomic_single_lane_components() -> None:
    """Two carriers drawn down different column gaps, side by side along their
    runs, share no region, so nothing binds one to the other: each is its own
    component on its own lane.  A relation joining them would make one
    component span two lanes, which the compile refuses rather than leave a
    solver with no single axis to read."""
    near, near_variable = _vertical_carrier("near", ColumnGapRegion(9, 10))
    far, far_variable = _vertical_carrier("far", ColumnGapRegion(10, 11))
    claims = (near, far)
    physical = _physical_components(claims)

    def model(orders: tuple[_FootprintOrder, ...]) -> _MemberFootprintModel:
        return _MemberFootprintModel(
            (near_variable, far_variable),
            (),
            {
                near_variable.variable_id: (near.claim_id,),
                far_variable.variable_id: (far.claim_id,),
            },
            orders,
            (),
        )

    components = _atomic_components(claims, physical, model(()))
    assert sorted(
        tuple(
            claims[rank].claim_id
            for group in item.physical_ranks
            for rank in physical[group]
        )
        for item in components
    ) == [("far",), ("near",)]

    joining = _FootprintOrder(
        "relation:across-gaps",
        _FootprintTerm(near_variable.variable_id, None, "witness:near"),
        _FootprintTerm(far_variable.variable_id, None, "witness:far"),
        OFFSET_STEP,
        (near_variable.variable_id, far_variable.variable_id),
        ("witness:far", "witness:near"),
        (ColumnGapRegion(9, 10), ColumnGapRegion(10, 11)),
    )
    with pytest.raises(CorridorCohortCompilationError, match="more than one"):
        _atomic_components(claims, physical, model((joining,)))


def test_reservation_reroute_reseats_port_peeloff_after_reconciliation() -> None:
    path = ROOT / "examples" / "topologies" / "convergence_stacked_sink.mmd"
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        observed = build_observed_render_plan(graph, resolve_theme(graph))
    assert observed.route_plan is not None
    plan = next(
        item
        for item in observed.route_plan.member_geometry_plans
        if item.edge
        == ResolvedEdge("dedup__exit_right", "merge_pt__entry_right", "main")
    )
    reservation, claim = next(
        (reservation, claim)
        for reservation in observed.route_plan.reservations
        for claim in reservation.claims
        if claim.member_id == plan.member_id and claim.segment_rank == 2
    )
    realised = realised_reservation(observed.route_plan, reservation.id)

    assert realised is not None
    drawn = drawn_corridor_containment(
        reservation, realised, observed.plan.route_polylines, (claim,)
    )
    assert drawn.negative_side_slack >= 0.0
    assert drawn.positive_side_slack >= 0.0


def test_failed_system_cannot_fall_back_from_member_geometry(
    monkeypatch,
) -> None:
    path = ROOT / "examples" / "topologies" / "funcprofiler_upstream.mmd"
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    original = member_geometry._route_template
    failed = False

    def fail_first(edge, family_id, ctx):
        nonlocal failed
        if not failed:
            failed = True
            raise member_geometry.MemberGeometryDeclinedError("fixture decline")
        return original(edge, family_id, ctx)

    monkeypatch.setattr(member_geometry, "_route_template", fail_first)
    with pytest.raises(
        RuntimeError, match="route-system planning declined canonical geometry"
    ):
        observe_route_edges(graph, station_offsets=compute_station_offsets(graph))

    assert failed


def _replace_member_geometry_record(route_plan, original, replacement):
    return replace(
        route_plan,
        member_geometry_plans=tuple(
            replacement if item.id == original.id else item
            for item in route_plan.member_geometry_plans
        ),
    )


def test_route_plan_query_rejects_member_geometry_connector_mismatch() -> None:
    _graph, observation = _observe(
        ROOT / "examples" / "topologies" / "funcprofiler_upstream.mmd"
    )
    original = observation.plan.member_geometry_plans[0]
    malformed = _replace_member_geometry_record(
        observation.plan,
        original,
        replace(original, connector_ids=(ConnectorId("wrong-connector"),)),
    )

    with pytest.raises(ValueError, match="identity disagrees with its member"):
        build_route_plan_query(malformed)


def test_route_plan_query_rejects_member_geometry_member_mismatch() -> None:
    _graph, observation = _observe(
        ROOT / "examples" / "topologies" / "funcprofiler_upstream.mmd"
    )
    original = observation.plan.member_geometry_plans[0]
    geometry_member_ids = {
        item.member_id for item in observation.plan.member_geometry_plans
    }
    replacement_member = next(
        member
        for member in observation.plan.members
        if member.system_id == original.system_id
        and member.id not in geometry_member_ids
    )
    malformed = _replace_member_geometry_record(
        observation.plan,
        original,
        replace(original, member_id=replacement_member.id),
    )

    with pytest.raises(ValueError, match="identity disagrees with its member"):
        build_route_plan_query(malformed)


def test_route_plan_query_rejects_duplicate_member_geometry_plan_ids() -> None:
    _graph, observation = _observe(
        ROOT / "examples" / "topologies" / "funcprofiler_upstream.mmd"
    )
    first, second = observation.plan.member_geometry_plans[:2]
    malformed = _replace_member_geometry_record(
        observation.plan,
        second,
        replace(second, id=first.id),
    )

    with pytest.raises(ValueError, match="duplicate member geometry plan ids"):
        build_route_plan_query(malformed)


def test_route_plan_query_rejects_member_geometry_system_index_mismatch() -> None:
    _graph, observation = _observe(
        ROOT / "examples" / "topologies" / "funcprofiler_upstream.mmd"
    )
    original = observation.plan.member_geometry_plans[0]
    systems = tuple(
        replace(
            system,
            member_geometry_plan_ids=tuple(
                item for item in system.member_geometry_plan_ids if item != original.id
            ),
        )
        if system.id == original.system_id
        else system
        for system in observation.plan.systems
    )

    with pytest.raises(ValueError, match="member-geometry index is inconsistent"):
        build_route_plan_query(replace(observation.plan, systems=systems))


def test_route_plan_query_rejects_duplicate_member_geometry_owner() -> None:
    _graph, observation = _observe(
        ROOT / "examples" / "topologies" / "funcprofiler_upstream.mmd"
    )
    original = observation.plan.member_geometry_plans[0]
    duplicate = replace(
        original,
        id=RouteMemberGeometryPlanId("duplicate-member-owner"),
    )
    systems = tuple(
        replace(
            system,
            member_geometry_plan_ids=(
                *system.member_geometry_plan_ids,
                duplicate.id,
            ),
        )
        if system.id == original.system_id
        else system
        for system in observation.plan.systems
    )
    malformed = replace(
        observation.plan,
        systems=systems,
        member_geometry_plans=(
            *observation.plan.member_geometry_plans,
            duplicate,
        ),
    )

    with pytest.raises(ValueError, match="more than one member geometry plan"):
        build_route_plan_query(malformed)


def test_route_plan_query_rejects_ownerless_planned_emitted_member() -> None:
    _graph, observation = _observe(
        ROOT / "examples" / "topologies" / "funcprofiler_upstream.mmd"
    )
    removed = observation.plan.member_geometry_plans[0]
    systems = tuple(
        replace(
            system,
            member_geometry_plan_ids=tuple(
                item for item in system.member_geometry_plan_ids if item != removed.id
            ),
        )
        if system.id == removed.system_id
        else system
        for system in observation.plan.systems
    )
    malformed = replace(
        observation.plan,
        systems=systems,
        member_geometry_plans=tuple(
            item
            for item in observation.plan.member_geometry_plans
            if item.id != removed.id
        ),
    )

    with pytest.raises(ValueError, match="geometry ownership is incomplete"):
        build_route_plan_query(malformed)


def test_covered_convergence_member_needs_no_emitted_geometry_owner() -> None:
    _graph, observation = _observe(
        ROOT / "examples" / "topologies" / "merge_feeders_three_columns.mmd"
    )
    covered = {
        ownership.member_id
        for plan in observation.plan.convergence_plans
        for ownership in plan.endpoint_ownership
        if ownership.role is ConvergenceEndpointRole.COVERED_CONTINUATION
    }
    bindings = {item.member_id: item for item in observation.plan.bindings}

    assert covered
    assert all(bindings[item].kind is not BindingKind.EMITTED for item in covered)
    build_route_plan_query(observation.plan)


# --- Corridor cohort aperture-requirement producer (unwired) ---


def _aperture_scenario(
    *,
    claim_edge_key: tuple[str, str, str],
    obstacle_edge_key: tuple[str, str, str],
    axis: SettlementAxis = SettlementAxis.COLUMN,
) -> tuple[
    MetroGraph,
    member_geometry.CorridorCohortLedger,
    tuple[member_geometry.CorridorCohortTarget, ...],
    member_geometry.CorridorCohortCompilationError,
]:
    """A negative/positive section pair with one claim 20px short of clearing.

    ``left-anchor`` lives in the negative-side section and ``right-anchor`` in
    the positive-side one; ``junction-a``/``junction-b`` carry no section. The
    caller names them across *claim_edge_key*/*obstacle_edge_key* to control
    which end of each hop is the station a section resolves from, without
    touching any ``Direction``. On the COLUMN axis the pair straddles the
    column-1/2 boundary (``s_left``/``s_right``, 20px apart horizontally); on
    the ROW axis it straddles the row-0/1 boundary (``s_top``/``s_bottom``,
    20px apart vertically).
    """
    if axis is SettlementAxis.COLUMN:
        negative_id, positive_id = "s_left", "s_right"
        negative_section = Section(
            negative_id,
            "Left",
            grid_col=0,
            grid_col_span=1,
            grid_row=0,
            grid_row_span=1,
            bbox_x=0.0,
            bbox_w=100.0,
            bbox_y=0.0,
            bbox_h=50.0,
        )
        positive_section = Section(
            positive_id,
            "Right",
            grid_col=1,
            grid_col_span=1,
            grid_row=0,
            grid_row_span=1,
            bbox_x=120.0,
            bbox_w=100.0,
            bbox_y=0.0,
            bbox_h=50.0,
        )
        region: ColumnGapRegion | RowGapRegion = ColumnGapRegion(0, 1)
        orientation = CorridorOrientation.VERTICAL
        direction = Direction.R
        shortfall_axis = 0
    else:
        negative_id, positive_id = "s_top", "s_bottom"
        negative_section = Section(
            negative_id,
            "Top",
            grid_col=0,
            grid_col_span=1,
            grid_row=0,
            grid_row_span=1,
            bbox_x=0.0,
            bbox_w=100.0,
            bbox_y=0.0,
            bbox_h=50.0,
        )
        positive_section = Section(
            positive_id,
            "Bottom",
            grid_col=0,
            grid_col_span=1,
            grid_row=1,
            grid_row_span=1,
            bbox_x=0.0,
            bbox_w=100.0,
            bbox_y=120.0,
            bbox_h=50.0,
        )
        region = RowGapRegion(0, 1)
        orientation = CorridorOrientation.HORIZONTAL
        direction = Direction.D
        shortfall_axis = 1
    graph = MetroGraph(
        stations={
            "left-anchor": Station(
                "left-anchor", "Negative Anchor", section_id=negative_id
            ),
            "right-anchor": Station(
                "right-anchor", "Positive Anchor", section_id=positive_id
            ),
            "junction-a": Station("junction-a", "Junction A"),
            "junction-b": Station("junction-b", "Junction B"),
        },
        sections={
            negative_id: negative_section,
            positive_id: positive_section,
        },
    )
    claim = CorridorCohortLedgerClaim(
        claim_id="claim-a",
        reservation_id="reservation-a",
        reservation_rank=0,
        claim_rank=0,
        region=region,
        orientation=orientation,
        direction=direction,
        lane_rank=0,
        member_id="member-a",
        member_geometry_plan_id="plan:member-a",
        edge_key=claim_edge_key,
        family_id=RouteFamilyId.SAME_Y_STRAIGHT,
        connector_ids=("connector-a",),
        segment_rank=0,
        path_rank=0,
        endpoint_cohort_id=None,
        endpoint_network_rank=None,
        destination_boundary_axis_sign=None,
        network_id=None,
        reservation_complete=True,
    )
    ledger = CorridorCohortLedger(
        claims=(claim,),
        endpoint_members=(),
        eligible_member_ids=frozenset({"member-a", "blocker"}),
        ambiguous_endpoint_cohort_ids=frozenset(),
        offset_step=10.0,
    )
    route = RoutedPath(
        Edge(*obstacle_edge_key), obstacle_edge_key[2], [(0.0, 0.0), (10.0, 0.0)]
    )
    target = CorridorCohortTarget(
        "blocker",
        "plan:blocker",
        obstacle_edge_key,
        RouteFamilyId.SAME_Y_STRAIGHT,
        ("connector-blocker",),
        route,
        True,
    )
    shortfall = CorridorClearanceShortfall(
        claim_ids=("claim-a",),
        blocking_obstacle_ids=("obstacle-a",),
        deficit=20.0,
        axis=shortfall_axis,
        required_shift_sign=1,
    )
    failure = CorridorCohortFailure(
        component_id="corridor-component|0",
        result_rank=0,
        reason=CorridorAllocationFailureReason.INFEASIBLE,
        blocking_member_ids=(),
        blocking_obstacle_ids=("obstacle-a",),
        blocking_equality_owner_ids=(),
        blocking_endpoint_owner_ids=(),
        clearance_shortfall=shortfall,
        blocking_obstacles=(
            CorridorCohortObstacleProvenance(
                "obstacle-a",
                "blocker",
                obstacle_edge_key,
                0,
                ("connector-blocker",),
            ),
        ),
    )
    error = CorridorCohortCompilationError("synthetic failure", (failure,))
    return graph, ledger, (target,), error


def test_corridor_cohort_aperture_requirements_builds_one_typed_requirement() -> None:
    graph, ledger, targets, error = _aperture_scenario(
        claim_edge_key=("junction-a", "left-anchor", "line"),
        obstacle_edge_key=("right-anchor", "junction-b", "line"),
    )

    (requirement,) = member_geometry._corridor_cohort_aperture_requirements(
        graph, ledger, targets, (), error
    )

    assert requirement.axis is SettlementAxis.COLUMN
    assert requirement.boundary == 1
    assert requirement.required == pytest.approx(40.0)
    assert requirement.negative_section_ids == ("s_left",)
    assert requirement.positive_section_ids == ("s_right",)
    assert requirement.kind is BoundaryClearanceRequirementKind.CORRIDOR_COHORT_APERTURE


def test_corridor_cohort_aperture_requirements_builds_row_axis_requirement() -> None:
    """A row-gap corridor produces a ROW-axis requirement off vertical edges.

    ``s_top`` (row 0) and ``s_bottom`` (row 1) sit 70px apart vertically. The
    requirement's aperture is measured from the top section's bottom edge to
    the bottom section's top edge plus the shortfall, exercising the row-axis
    edge computation that the column-axis fixtures never reach.
    """
    graph, ledger, targets, error = _aperture_scenario(
        claim_edge_key=("junction-a", "left-anchor", "line"),
        obstacle_edge_key=("right-anchor", "junction-b", "line"),
        axis=SettlementAxis.ROW,
    )

    (requirement,) = member_geometry._corridor_cohort_aperture_requirements(
        graph, ledger, targets, (), error
    )

    assert requirement.axis is SettlementAxis.ROW
    assert requirement.boundary == 1
    assert requirement.required == pytest.approx(90.0)
    assert requirement.negative_section_ids == ("s_top",)
    assert requirement.positive_section_ids == ("s_bottom",)
    assert requirement.kind is BoundaryClearanceRequirementKind.CORRIDOR_COHORT_APERTURE


def test_corridor_cohort_aperture_derives_positive_side_from_grid() -> None:
    """When only the negative side is touched locally, the positive side is
    recovered by grid position from the graph, not left unmapped.

    The claim's hop touches ``s_left`` (the negative side); the obstacle's hop
    touches only section-less junctions, so ``s_right`` is present in neither
    pool. The graph-wide search must find it by column index and cross-axis
    overlap, exercising the ``negative and not positive`` derivation that the
    corpus fixtures reach only in its mirror direction.
    """
    graph, ledger, targets, error = _aperture_scenario(
        claim_edge_key=("junction-a", "left-anchor", "line"),
        obstacle_edge_key=("junction-b", "junction-a", "line"),
    )

    (requirement,) = member_geometry._corridor_cohort_aperture_requirements(
        graph, ledger, targets, (), error
    )

    assert requirement.axis is SettlementAxis.COLUMN
    assert requirement.negative_section_ids == ("s_left",)
    assert requirement.positive_section_ids == ("s_right",)
    assert requirement.required == pytest.approx(40.0)


def test_corridor_cohort_aperture_boundary_ignores_source_or_target_role() -> None:
    """Boundary side comes from grid position alone, never from which pool a
    section arrived through or which end of a hop happens to carry it.

    The *crossed* scenario is the discriminating one: the claim's hop touches
    the positive-side section (``s_right``) and the obstacle's hop touches the
    negative-side one (``s_left``), and both real stations sit at the *source*
    end of their hop. A reader that classifies by pool role (claim -> negative,
    obstacle -> positive) buckets both sections onto the wrong side and finds
    no facing pair; a reader that consults only the target end of each hop
    sees two section-less junctions and finds nothing at all. Only a reader
    that classifies both hops' stations by grid position recovers the same
    ``s_left``/``s_right`` split the role-neutral *forward* scenario produces.
    """
    forward_graph, forward_ledger, forward_targets, forward_error = _aperture_scenario(
        claim_edge_key=("junction-a", "left-anchor", "line"),
        obstacle_edge_key=("right-anchor", "junction-b", "line"),
    )
    crossed_graph, crossed_ledger, crossed_targets, crossed_error = _aperture_scenario(
        claim_edge_key=("right-anchor", "junction-a", "line"),
        obstacle_edge_key=("left-anchor", "junction-b", "line"),
    )

    (forward,) = member_geometry._corridor_cohort_aperture_requirements(
        forward_graph, forward_ledger, forward_targets, (), forward_error
    )
    (crossed,) = member_geometry._corridor_cohort_aperture_requirements(
        crossed_graph, crossed_ledger, crossed_targets, (), crossed_error
    )

    assert crossed.negative_section_ids == forward.negative_section_ids == ("s_left",)
    assert crossed.positive_section_ids == forward.positive_section_ids == ("s_right",)
    assert crossed.required == forward.required == pytest.approx(40.0)


def test_corridor_cohort_aperture_requirements_refuses_undirected_shortfall() -> None:
    """A shortfall with no directed boundary side fails closed here too.

    ``compile_corridor_cohort_plan`` already guards this before a failure
    ever reaches the aperture producer, so this drives the producer's own
    copy of the guard directly to prove it holds independently of that
    earlier check.
    """
    graph, ledger, targets, error = _aperture_scenario(
        claim_edge_key=("junction-a", "left-anchor", "line"),
        obstacle_edge_key=("right-anchor", "junction-b", "line"),
    )
    (failure,) = error.failures
    undirected_shortfall = replace(failure.clearance_shortfall, required_shift_sign=0)
    undirected_error = CorridorCohortCompilationError(
        "synthetic failure",
        (replace(failure, clearance_shortfall=undirected_shortfall),),
    )

    with pytest.raises(CorridorCohortCompilationError, match="directed boundary side"):
        member_geometry._corridor_cohort_aperture_requirements(
            graph, ledger, targets, (), undirected_error
        )


def test_corridor_cohort_aperture_fails_closed_on_integrity_violation() -> None:
    """A corrupt failure raises even when a healthy sibling resolves.

    A batch of two failures -- one well-formed and resolvable, one whose
    blocking obstacle names connectors that disagree with its live route
    target -- must fail closed on the corrupt one rather than silently
    returning the healthy sibling's single requirement. Skipping an
    integrity-violating failure the moment any sibling resolves would hide a
    real defect behind a clean-looking result.
    """
    graph, ledger, targets, error = _aperture_scenario(
        claim_edge_key=("junction-a", "left-anchor", "line"),
        obstacle_edge_key=("right-anchor", "junction-b", "line"),
    )
    (healthy,) = error.failures
    corrupt_obstacle = replace(
        healthy.blocking_obstacles[0], connector_ids=("connector-bogus",)
    )
    corrupt = replace(
        healthy,
        component_id="corridor-component|corrupt",
        blocking_obstacles=(corrupt_obstacle,),
    )
    mixed = CorridorCohortCompilationError("synthetic mixed batch", (healthy, corrupt))

    with pytest.raises(CorridorCohortCompilationError, match="current route target"):
        member_geometry._corridor_cohort_aperture_requirements(
            graph, ledger, targets, (), mixed
        )


def test_record_boundary_clearance_requirement_keeps_kinds_distinct() -> None:
    """A ``GENERAL`` and an ``APERTURE`` requirement on the same section pair
    and boundary number coalesce independently, each keeping its own kind;
    likewise for two ``GENERAL`` requirements that agree on everything except
    axis.

    Before the merge-key fix, both collided on ``(boundary, owner_id,
    negative_section_ids, positive_section_ids)`` alone, so recording the
    second silently discarded the first's ``kind``/``axis`` identity.
    """
    general = BoundaryClearanceRequirement(
        SettlementAxis.COLUMN,
        3,
        "owner",
        50.0,
        ("s16",),
        ("s17",),
        "general demand",
    )
    aperture = BoundaryClearanceRequirement(
        SettlementAxis.COLUMN,
        3,
        "owner",
        80.0,
        ("s16",),
        ("s17",),
        "aperture demand",
        BoundaryClearanceRequirementKind.CORRIDOR_COHORT_APERTURE,
    )
    row_axis_general = BoundaryClearanceRequirement(
        SettlementAxis.ROW,
        3,
        "owner",
        65.0,
        ("s16",),
        ("s17",),
        "general demand on the row axis",
    )
    requirements: dict[
        member_geometry._BoundaryRequirementKey, BoundaryClearanceRequirement
    ] = {}

    record = member_geometry._record_boundary_clearance_requirement
    record(requirements, general)
    record(requirements, aperture)
    record(requirements, row_axis_general)

    assert len(requirements) == 3
    by_key = {(item.axis, item.kind): item for item in requirements.values()}
    kind = BoundaryClearanceRequirementKind
    assert by_key[(SettlementAxis.COLUMN, kind.GENERAL)].required == pytest.approx(50.0)
    assert by_key[
        (SettlementAxis.COLUMN, kind.CORRIDOR_COHORT_APERTURE)
    ].required == pytest.approx(80.0)
    assert by_key[(SettlementAxis.ROW, kind.GENERAL)].required == pytest.approx(65.0)
