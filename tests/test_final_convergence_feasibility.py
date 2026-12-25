"""Final convergence settlement cannot publish infeasible planned geometry."""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import nf_metro.layout.routing.convergences as convergences
from nf_metro.api import prepare_graph
from nf_metro.layout.constants import COORD_TOLERANCE, CURVE_RADIUS, OFFSET_STEP
from nf_metro.layout.geometry import cotravelling_lane_clearance, spans_share_corridor
from nf_metro.layout.route_plan import (
    ROUTE_SYSTEM_COMPATIBILITY_REASONS,
    ConvergenceConflictKind,
    RouteSystemId,
)
from nf_metro.layout.routing.core import observe_route_edges
from nf_metro.layout.routing.offsets import compute_station_offsets
from nf_metro.parser.route_topology import ResolvedEdge

ROOT = Path(__file__).parents[1]


def test_same_source_channels_from_distinct_systems_never_share_a_carrier() -> None:
    first = convergences._PlanGapChannel(
        100.0,
        0.0,
        100.0,
        True,
        (0, 0),
        frozenset({"line"}),
        frozenset({"first-member"}),
        frozenset({"source"}),
        frozenset({"connector"}),
        RouteSystemId("first-system"),
        frozenset({"source"}),
        False,
    )
    second = replace(
        first,
        claimant_member_ids=frozenset({"second-member"}),
        system_id=RouteSystemId("second-system"),
    )

    assert not convergences._channels_share_source_carrier(first, second)


def test_disjoint_same_system_exit_channels_do_not_share_a_carrier() -> None:
    first = convergences._PlanGapChannel(
        100.0,
        0.0,
        100.0,
        True,
        (0, 0),
        frozenset({"line"}),
        frozenset({"first-member"}),
        frozenset({"first-exit"}),
        frozenset({"first-connector"}),
        RouteSystemId("system"),
        frozenset({"first-exit"}),
        False,
    )
    second = replace(
        first,
        claimant_member_ids=frozenset({"second-member"}),
        source_junction_ids=frozenset({"second-exit"}),
        connector_ids=frozenset({"second-connector"}),
        continuation_endpoint_ids=frozenset({"second-target"}),
    )

    assert not convergences._channels_share_source_carrier(first, second)


@pytest.mark.parametrize("pitch", (OFFSET_STEP, 3.0))
def test_same_direction_distinct_lines_require_the_maps_lane_pitch(
    pitch: float,
) -> None:
    first = convergences._PlanGapChannel(
        100.0,
        0.0,
        100.0,
        False,
        (0, 0),
        frozenset({"first"}),
        frozenset({"first-member"}),
        frozenset({"source"}),
        frozenset({"first-connector"}),
        RouteSystemId("system"),
        frozenset({"target"}),
        False,
    )
    fused = replace(
        first,
        coordinate=first.coordinate + pitch - COORD_TOLERANCE,
        line_ids=frozenset({"second"}),
        claimant_member_ids=frozenset({"second-member"}),
        connector_ids=frozenset({"second-connector"}),
    )

    assert convergences._gap_channels_crowd(first, fused, pitch)
    assert not convergences._gap_channels_crowd(
        first, replace(fused, coordinate=first.coordinate + pitch), pitch
    )


_NEAR, _FAR = 834.8499444855588, 844.8499444855587


@pytest.mark.parametrize(
    ("first", "second"),
    (
        (((_NEAR, 114.0), (_NEAR, 308.0)), ((_FAR, 247.0), (_FAR, 114.0))),
        (((114.0, _NEAR), (308.0, _NEAR)), ((247.0, _FAR), (114.0, _FAR))),
    ),
    ids=("vertical", "horizontal"),
)
def test_parallel_runs_one_radius_apart_do_not_crowd_at_float_residue(
    first: tuple[tuple[float, float], tuple[float, float]],
    second: tuple[tuple[float, float], tuple[float, float]],
) -> None:
    """Two coordinates carrying fractional canvas offsets one radius apart
    subtract to a residue below it; the separation is read at the engine's
    resolution."""
    assert _FAR - _NEAR < CURVE_RADIUS

    assert convergences._parallel_run_separation(first, second) == CURVE_RADIUS
    assert not convergences._parallel_segments_conflict(first, second, CURVE_RADIUS)


@pytest.mark.parametrize(
    "field",
    ("claimant_member_ids", "source_junction_ids", "connector_ids"),
)
def test_plan_gap_channel_rejects_missing_carrier_provenance(field: str) -> None:
    values = {
        "claimant_member_ids": frozenset({"member"}),
        "source_junction_ids": frozenset({"source"}),
        "connector_ids": frozenset({"connector"}),
    }
    values[field] = frozenset()

    with pytest.raises(ValueError, match="complete carrier provenance"):
        convergences._PlanGapChannel(
            100.0,
            0.0,
            100.0,
            True,
            (0, 0),
            frozenset({"line"}),
            values["claimant_member_ids"],
            values["source_junction_ids"],
            values["connector_ids"],
            RouteSystemId("system"),
            frozenset({"source"}),
            False,
        )


@pytest.mark.parametrize(
    "path",
    (
        ROOT / "tests" / "fixtures" / "ambiguous_exit_continuation.mmd",
        ROOT / "examples" / "topologies" / "merge_bottom_row_bypass.mmd",
        ROOT / "examples" / "topologies" / "merge_feeder_shared_channel_gap.mmd",
    ),
)
def test_distinct_source_convergences_keep_opposing_same_line_channels(path) -> None:
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    observation = observe_route_edges(
        graph, station_offsets=compute_station_offsets(graph)
    )
    lookup = convergences.gap_lookup_geometry(graph)
    channels = tuple(
        (plan_rank, channel)
        for plan_rank, plan in enumerate(observation.plan.convergence_plans)
        for channel in convergences._plan_gap_channels(plan, graph, lookup)
    )
    opposing = tuple(
        (first, second)
        for rank, (first_plan_rank, first) in enumerate(channels)
        for second_plan_rank, second in channels[rank + 1 :]
        if first_plan_rank != second_plan_rank
        if first.line_ids & second.line_ids
        and first.source_junction_ids.isdisjoint(second.source_junction_ids)
        and first.down is not second.down
        and first.gap == second.gap
        and spans_share_corridor(first.y_lo, first.y_hi, second.y_lo, second.y_hi)
    )
    clearance = cotravelling_lane_clearance(
        same_line=True, counter_running=True, curve_radius=CURVE_RADIUS
    )

    assert opposing
    assert all(
        abs(first.coordinate - second.coordinate) >= clearance - COORD_TOLERANCE
        for first, second in opposing
    )


def test_shared_source_convergences_fuse_one_opening_carrier() -> None:
    path = ROOT / "examples" / "topologies" / "merge_around_below_leftmost.mmd"
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    observation = observe_route_edges(
        graph, station_offsets=compute_station_offsets(graph)
    )
    lookup = convergences.gap_lookup_geometry(graph)
    channels = tuple(
        (rank, channel)
        for rank, plan in enumerate(observation.plan.convergence_plans)
        for channel in convergences._plan_gap_channels(plan, graph, lookup)
        if channel.gap == (1, 0)
        and channel.source_junction_ids == frozenset({"__junction_src1__exit_right"})
    )

    assert {rank for rank, _channel in channels} == {0, 1}
    assert len({channel.coordinate for _rank, channel in channels}) == 1


def test_chained_source_exemption_does_not_hide_target_flank_collision(
    monkeypatch,
) -> None:
    system_id = RouteSystemId("system")
    landing = SimpleNamespace(
        edge=ResolvedEdge("source", "target", "line"),
        source_junction_id="source-junction",
    )
    landing_plan = SimpleNamespace(
        id="landing-plan",
        system_id=system_id,
        trunk_axis=None,
        landings=(landing,),
    )
    trunk_axis = convergences.ConvergenceTrunkAxis(
        convergences.DemandAxis.X,
        0.0,
        0.0,
        100.0,
        convergences.Direction.R,
        -10.0,
        10.0,
    )
    trunk_plan = SimpleNamespace(
        id="trunk-plan",
        system_id=system_id,
        trunk_axis=trunk_axis,
        line_ids=("line",),
        landings=(SimpleNamespace(source_junction_id="source-junction"),),
        primary_trunk_member_id=None,
        endpoint_ownership=(),
    )
    target_flank = convergences._trunk_segments(trunk_axis)[3]
    monkeypatch.setattr(
        convergences,
        "_landing_cross_segment",
        lambda candidate, graph: (
            (target_flank[1], target_flank[0]) if candidate is landing else None
        ),
    )

    conflict = convergences._landing_trunk_flank_conflict(
        (landing_plan, trunk_plan), SimpleNamespace(), curve_radius=8.0
    )

    assert conflict is not None


def test_fan_in_coupled_convergence_flanks_move_as_one_allocation() -> None:
    path = ROOT / "examples" / "topologies" / "fan_in_merge.mmd"
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    observation = observe_route_edges(
        graph, station_offsets=compute_station_offsets(graph)
    )
    member = next(
        plan
        for plan in observation.plan.member_geometry_plans
        if plan.edge
        == ResolvedEdge("__junction_source__exit_right", "sink__entry_left", "aux")
    )
    member_channel = next(
        channel
        for channel in member.gap_channels
        if (channel.gap_lo_col, channel.row) == (0, 0)
    )
    lookup = convergences.gap_lookup_geometry(graph)
    convergence_columns = {
        channel.coordinate
        for plan in observation.plan.convergence_plans
        for channel in convergences._plan_gap_channels(plan, graph, lookup)
        if channel.gap == (0, 0) and channel.line_ids == frozenset({"main"})
    }

    clearance = cotravelling_lane_clearance(
        same_line=False, counter_running=False, curve_radius=CURVE_RADIUS
    )

    # Nothing pins the two-lane block, so it centres in the gap between the
    # source and step_a boxes.
    gap_lo = graph.sections["source"].bbox_x + graph.sections["source"].bbox_w
    gap_hi = graph.sections["step_a"].bbox_x
    centred = (gap_lo + gap_hi - OFFSET_STEP) / 2
    assert member_channel.start[0] == member_channel.end[0] == centred
    assert convergence_columns == {member_channel.start[0] + clearance}
    assert all(plan.owns_geometry for plan in observation.plan.convergence_plans)


def test_genomic_pipeline_mirrored_bundles_keep_exact_line_channels() -> None:
    path = ROOT / "examples" / "genomic_pipeline.mmd"
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    observation = observe_route_edges(
        graph, station_offsets=compute_station_offsets(graph)
    )
    lookup = convergences.gap_lookup_geometry(graph)
    convergence_channels = tuple(
        (plan, channel)
        for plan in observation.plan.convergence_plans
        for channel in convergences._plan_gap_channels(plan, graph, lookup)
        if channel.gap == (0, 1)
    )
    gap_lo = (
        graph.sections["variant_calling"].bbox_x
        + graph.sections["variant_calling"].bbox_w
    )
    gap_hi = graph.sections["post_vc"].bbox_x
    drawn_legs = tuple(
        (route.line_id, start[0])
        for route in observation.routes
        for start, end in zip(route.points, route.points[1:])
        if start[0] == end[0] and gap_lo < start[0] < gap_hi
    )

    assert convergence_channels
    assert all(plan.owns_geometry for plan, _channel in convergence_channels)
    for line_id in ("germline", "tumor_only", "somatic"):
        convergence_columns = {
            channel.coordinate
            for _plan, channel in convergence_channels
            if channel.line_ids == frozenset({line_id})
        }
        drawn_columns = {x for line, x in drawn_legs if line == line_id}
        assert convergence_columns == drawn_columns


def test_organellar_joint_allocation_freezes_member_before_emission() -> None:
    path = ROOT / "tests" / "fixtures" / "genomeassembly_organellar.mmd"
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    observation = observe_route_edges(
        graph, station_offsets=compute_station_offsets(graph)
    )
    member = next(
        plan
        for plan in observation.plan.member_geometry_plans
        if plan.edge
        == ResolvedEdge(
            "__junction_raw_asm__exit_right", "scaffolding__entry_left", "hic_reads"
        )
    )
    (member_channel,) = tuple(
        channel for channel in member.gap_channels if channel.gap_lo_col == 0
    )
    route = next(
        route
        for route in observation.routes
        if ResolvedEdge(route.edge.source, route.edge.target, route.line_id)
        == member.edge
    )
    lookup = convergences.gap_lookup_geometry(graph)
    convergence_columns = {
        channel.coordinate
        for plan in observation.plan.convergence_plans
        for channel in convergences._plan_gap_channels(plan, graph, lookup)
        if channel.gap == (0, 0)
        and channel.line_ids == frozenset({"assemblies"})
        and convergences.spans_share_corridor(
            channel.y_lo,
            channel.y_hi,
            min(member_channel.start[1], member_channel.end[1]),
            max(member_channel.start[1], member_channel.end[1]),
        )
    }

    clearance = cotravelling_lane_clearance(
        same_line=False, counter_running=False, curve_radius=CURVE_RADIUS
    )

    # The inner lane of the block turns one full curve radius past the fork,
    # which holds the block above the gap's centre.
    fork = graph.stations["__junction_raw_asm__exit_right"].x
    gap_lo = graph.sections["raw_asm"].bbox_x + graph.sections["raw_asm"].bbox_w
    gap_hi = graph.sections["organellar_assembly"].bbox_x
    assert fork + CURVE_RADIUS > (gap_lo + gap_hi - OFFSET_STEP) / 2
    assert member_channel.start[0] == member_channel.end[0] == fork + CURVE_RADIUS
    assert convergence_columns == {member_channel.start[0] + clearance}
    assert tuple(route.points) == member.points
    assert tuple(
        route.points[member_channel.segment_rank : member_channel.segment_rank + 2]
    ) == (member_channel.start, member_channel.end)


def test_a_pair_settlement_cannot_seat_is_refused_rather_than_re_emitted() -> None:
    """No settlement conflict names a family the compatibility path could own.

    Every one of these conditions is two runs of one line with no seat between
    them that keeps both their corner radii.  The established templates draw
    those runs in the same gap, so emitting the system through them states
    nothing the plan did not, and loses the attribution the plan carried.  The
    conditions are therefore refused once every movable decision is frozen,
    rather than being registered as reasons to change emitter.
    """
    registered = frozenset(ROUTE_SYSTEM_COMPATIBILITY_REASONS["convergence-plan"])

    assert not registered & {kind.value for kind in ConvergenceConflictKind}
