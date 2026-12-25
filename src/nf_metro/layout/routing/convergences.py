"""Pre-emission convergence planning and template consumption."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import TypeAlias

from nf_metro.layout.constants import (
    BUNDLE_TO_BUNDLE_CLEARANCE,
    COORD_TOLERANCE,
    COORD_TOLERANCE_FINE,
    EDGE_TO_BUNDLE_CLEARANCE,
    SAME_COORD_TOLERANCE,
    graph_offset_step,
)
from nf_metro.layout.geometry import (
    cotravelling_lane_clearance,
    measured_distance,
    point_to_polyline_distance,
    spans_share_corridor,
)
from nf_metro.layout.pass_metrics import active_curve_radius
from nf_metro.layout.route_plan import (
    ConvergenceConflict,
    ConvergenceConflictKind,
    ConvergenceContinuation,
    ConvergenceDisposition,
    ConvergenceEndpointOwnership,
    ConvergenceEndpointRole,
    ConvergenceLanding,
    ConvergencePlan,
    ConvergencePlanId,
    ConvergenceTrunkAxis,
    ConvergenceTrunkReason,
    CoordinateRegime,
    DemandAxis,
    DemandKind,
    EmissionMemberId,
    ExitTurnPlan,
    ExitTurnPlanId,
    FanPlan,
    FanPlanId,
    GridSpan,
    KeepOutClass,
    RoutePlanDiagnostic,
    RouteSemanticScaffold,
    RouteSystemId,
    SharedReference,
    SharedReferenceKind,
    SymbolicDemand,
    TurnHandedness,
    _plan_provenance,
    convergence_resource_ids,
    grid_span_for_sections,
    ordered_unique,
    reservation_decision_refs,
    turn_handedness,
)
from nf_metro.layout.route_reservations import ColumnGapRegion, RowGapRegion
from nf_metro.layout.routing.centrelines import gather_member_edges
from nf_metro.layout.routing.common import (
    Direction,
    GapLookupGeometry,
    HTrunkSeg,
    OffsetRegime,
    RoutedPath,
    _points_coincide,
    _vert_horiz_cross,
    apply_route_offsets,
    column_gap_edges,
    gap_lo_for_x,
    gap_lookup_geometry,
    inter_row_gap_upper_row,
    iter_horizontal_trunks,
    merge_fanout_pivot_reference,
)
from nf_metro.layout.routing.context import (
    _EdgeKey,
    _resolve_section_colrow,
    _RoutingCtx,
)
from nf_metro.layout.routing.corridor_cohort_integration import (
    CorridorCohortTarget,
    CorridorScalarControlledPoint,
    CorridorScalarControlRecipe,
    CorridorScalarDirectedRunway,
    CorridorScalarFixedPoint,
    CorridorScalarGrant,
    CorridorScalarOwnerKind,
    CorridorScalarRequest,
    CorridorScalarVariable,
)
from nf_metro.layout.routing.corridor_cohorts import CorridorCoordinateDomain
from nf_metro.layout.routing.families import RouteFamilyId
from nf_metro.layout.routing.member_geometry import (
    MemberGeometryExecution,
    empty_member_geometry_execution,
)
from nf_metro.layout.routing.orientation import direction_axis, lateral_axis
from nf_metro.layout.routing.reserved_bands import ReservedBand, corridor_clearance_band
from nf_metro.layout.settlement_demand import (
    BoundaryClearanceRequirement,
    SettlementAxis,
)
from nf_metro.parser.model import Edge, MetroGraph, Station
from nf_metro.parser.route_topology import (
    ConnectorId,
    ResolvedConvergenceView,
    ResolvedEdge,
    resolved_edge_of,
    route_resolved_edge,
    semantic_route_id,
)


class ConvergenceInvariantError(RuntimeError):
    """A planned convergence template violated its immutable contract."""


class FinalConvergenceFeasibilityError(ConvergenceInvariantError):
    """Final planned convergence geometry is not jointly feasible."""


class UnsupportedConvergenceError(ValueError):
    """Canonical templates cannot represent a complete convergence system."""


class ConvergenceOwnershipConflict(UnsupportedConvergenceError):
    """A complete convergence plan conflicts with an upstream geometry owner."""


class _NoSharedTerminalAxis(ValueError):
    """Trial routes require the outgoing continuation to own the trunk axis."""


class ConvergencePlanningError(RuntimeError):
    """Semantic convergence membership is internally inconsistent."""


_PlanMembership: TypeAlias = tuple[
    tuple[tuple[ResolvedEdge, ...], ...],
    tuple[ResolvedEdge, ...],
    tuple[EmissionMemberId, ...],
]


@dataclass(frozen=True, slots=True)
class ConvergenceRouteMembership:
    plan: ConvergencePlan
    member_id: EmissionMemberId
    landing: ConvergenceLanding | None
    continuation: ConvergenceContinuation | None
    ownership: ConvergenceEndpointOwnership
    covering_edge: ResolvedEdge | None


@dataclass(frozen=True, slots=True)
class PlannedConvergenceVerticalChannel:
    """One exact vertical run claimed by an earlier planned convergence."""

    system_id: RouteSystemId
    owner_edge: ResolvedEdge
    owner_source: str
    line_id: str
    canonical_edge_rank: int
    segment_rank: int
    x: float
    y_lo: float
    y_hi: float


@dataclass(frozen=True, slots=True)
class ConvergencePlanExecutionQuery:
    plans: tuple[ConvergencePlan, ...]
    _by_edge: Mapping[ResolvedEdge, ConvergenceRouteMembership]
    _edge_order: tuple[ResolvedEdge, ...]
    _vertical_channels: tuple[PlannedConvergenceVerticalChannel, ...]
    clearance_requirement_system_ids: frozenset[RouteSystemId] = frozenset()
    _edge_rank: Mapping[ResolvedEdge, int] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "_edge_rank",
            MappingProxyType(
                {edge: rank for rank, edge in enumerate(self._edge_order)}
            ),
        )

    def membership_for_edge(
        self, edge: Edge | ResolvedEdge
    ) -> ConvergenceRouteMembership | None:
        key = resolved_edge_of(edge)
        return self._by_edge.get(key)

    def covering_edge_for_edge(self, edge: Edge | ResolvedEdge) -> ResolvedEdge | None:
        membership = self.membership_for_edge(edge)
        return membership.covering_edge if membership is not None else None

    def prior_channel_claims_for_edge(
        self, edge: Edge | ResolvedEdge
    ) -> tuple[PlannedConvergenceVerticalChannel, ...]:
        """Exact planned channels whose owners precede *edge* canonically."""
        resolved = resolved_edge_of(edge)
        edge_rank = self._edge_rank.get(resolved)
        if edge_rank is None:
            return ()
        return tuple(
            claim
            for claim in self._vertical_channels
            if claim.canonical_edge_rank < edge_rank
        )

    def restrict_to_systems(
        self, system_ids: frozenset[RouteSystemId]
    ) -> ConvergencePlanExecutionQuery:
        """Return only convergence ownership consumed by planned systems."""
        plans = tuple(plan for plan in self.plans if plan.system_id in system_ids)
        by_edge = {
            edge: membership
            for edge, membership in self._by_edge.items()
            if membership.plan.system_id in system_ids
        }
        vertical_channels = tuple(
            claim for claim in self._vertical_channels if claim.system_id in system_ids
        )
        return ConvergencePlanExecutionQuery(
            plans,
            MappingProxyType(by_edge),
            self._edge_order,
            vertical_channels,
            self.clearance_requirement_system_ids & system_ids,
        )


@dataclass(frozen=True, slots=True)
class ConvergencePlanExecution:
    plans: tuple[ConvergencePlan, ...]
    references: tuple[SharedReference, ...]
    demands: tuple[SymbolicDemand, ...]
    diagnostics: tuple[RoutePlanDiagnostic, ...]
    query: ConvergencePlanExecutionQuery
    clearance_requirements: tuple[BoundaryClearanceRequirement, ...] = ()


def empty_convergence_plan_execution() -> ConvergencePlanExecution:
    query = ConvergencePlanExecutionQuery((), MappingProxyType({}), (), ())
    return ConvergencePlanExecution((), (), (), (), query)


def _entry_lane_order(
    graph: MetroGraph,
    scaffold: RouteSemanticScaffold,
    view: ResolvedConvergenceView,
) -> tuple[str, ...]:
    entry_group = scaffold.query.endpoint_group_for_port(
        scaffold.query.entry_port(view.group.entry_group_id)
    )
    system_id = scaffold.system_for(view.group.connector_ids)
    lines = {
        scaffold.query.connector(connector_id).line_id
        for connector_id in entry_group.connector_ids
        if scaffold.system_for((connector_id,)) == system_id
    }
    return tuple(line_id for line_id in graph.lines if line_id in lines)


def _direction(a: tuple[float, float], b: tuple[float, float]) -> Direction:
    dx, dy = b[0] - a[0], b[1] - a[1]
    if abs(dx) > abs(dy):
        return Direction.R if dx > 0 else Direction.L
    return Direction.D if dy > 0 else Direction.U


def _owned_paths(
    scaffold: RouteSemanticScaffold,
    view: ResolvedConvergenceView,
) -> tuple[tuple[ResolvedEdge, ...], ...]:
    junction_id = view.junction_id
    paths: list[tuple[ResolvedEdge, ...]] = []
    for connector_id in view.group.connector_ids:
        for path in scaffold.query.resolved_paths(connector_id):
            owned = tuple(
                edge
                for edge in path
                if edge.target == junction_id or edge.source == junction_id
            )
            if owned:
                paths.append(owned)
    return tuple(paths)


def _trunk_route(
    edge: Edge,
    ctx: _RoutingCtx,
) -> RoutedPath:
    from nf_metro.layout.routing.inter_section_handlers import (
        _build_inter_facts,
        _route_merge_trunk_feeder,
    )

    src, tgt = ctx.graph.edge_endpoints(edge)
    route = _route_merge_trunk_feeder(_build_inter_facts(edge, src, tgt, ctx))
    if route is None:
        raise UnsupportedConvergenceError("primary trunk template declined its member")
    _consume_exit_turn(route, ctx)
    return route


def _trial_route(edge: Edge, ctx: _RoutingCtx) -> RoutedPath:
    from nf_metro.layout.routing.inter_section_handlers import (
        _build_inter_facts,
        _inter_section_rule_for_family,
        _route_tapered_l_shape_or_fan,
        classify_inter_section_family,
    )

    source, target = ctx.graph.edge_endpoints(edge)
    facts = _build_inter_facts(edge, source, target, ctx)
    family = classify_inter_section_family(edge, source, target, ctx)
    rule = None if family is None else _inter_section_rule_for_family(family)
    route = (
        rule.route(facts)
        if rule is not None
        else _route_tapered_l_shape_or_fan(edge, source, target, facts.n, ctx)
    )
    if route is None:
        raise UnsupportedConvergenceError("convergence template declined its member")
    _consume_exit_turn(route, ctx)
    return route


def _consume_exit_turn(route: RoutedPath, ctx: _RoutingCtx) -> None:
    from nf_metro.layout.routing.exit_turns import consume_exit_turn_route
    from nf_metro.layout.routing.inter_section_handlers import (
        classify_inter_section_family,
    )

    source, target = ctx.graph.edge_endpoints(route.edge)
    family = classify_inter_section_family(route.edge, source, target, ctx)
    if family is None:
        raise UnsupportedConvergenceError(
            "planned convergence member has no routing family"
        )
    consume_exit_turn_route(route, family, ctx)


def _trunk_run(route: RoutedPath, expected_coordinate: float) -> HTrunkSeg:
    runs = tuple(segment for _rank, segment in iter_horizontal_trunks(route))
    if not runs:
        raise UnsupportedConvergenceError(
            "primary trunk template emitted no shared run"
        )
    return min(runs, key=lambda segment: abs(segment.y - expected_coordinate))


def _axis_from_run(
    run: HTrunkSeg, route: RoutedPath, ctx: _RoutingCtx
) -> ConvergenceTrunkAxis:
    lead_ends = _record_lead_ends(ctx, route, run.y)
    return ConvergenceTrunkAxis(
        axis=DemandAxis.X,
        coordinate=run.y,
        extent_start=run.x_lo,
        extent_end=run.x_hi,
        direction=Direction.R if run.xb > run.xa else Direction.L,
        source_flank_coordinate=run.before_y,
        target_flank_coordinate=run.after_y,
        source_endpoint_coordinate=(
            route.points[0][0] if lead_ends is None else lead_ends[0]
        ),
        target_endpoint_coordinate=(
            route.points[-1][0] if lead_ends is None else lead_ends[1]
        ),
    )


def _record_lead_ends(
    ctx: _RoutingCtx, route: RoutedPath, lateral: float | None = None
) -> tuple[float, float] | None:
    """For a route drawn on its corridor record, where the run leading onto
    its trunk's source flank starts and the run leading away from its target
    flank ends, along the trunk: the record's runs two before and two after
    the trunk run, else the route's own ends.  The trunk run is the one at
    *lateral* across the trunk, or the route's last.  ``None`` for a route not
    drawn on its record, whose trunk axis spans the whole route."""
    from nf_metro.layout.geometry import axis_split
    from nf_metro.layout.routing.centrelines import drawn_on_record, seated_route

    edge = route.edge
    if not drawn_on_record(ctx, (edge.source, edge.target, edge.line_id)):
        return None
    seated = seated_route(
        ctx, edge, ctx.graph.stations[edge.source], ctx.graph.stations[edge.target]
    )
    n = len(seated.axes)
    trunk = next(
        (
            i
            for i in range(n)
            if lateral is None
            or (
                seated.axes[i] == "y"
                and abs(seated.laterals[i] - lateral) <= COORD_TOLERANCE
            )
        ),
        None,
    )
    if lateral is None:
        trunk = n - 1
    if trunk is None:
        raise ConvergenceInvariantError(
            f"{edge.source}->{edge.target} [{edge.line_id}] draws its trunk on "
            "no run of its record"
        )
    along = seated.axes[trunk]
    start = (
        seated.laterals[trunk - 3] if trunk >= 3 else axis_split(along, seated.start)[1]
    )
    end = (
        seated.laterals[trunk + 3]
        if trunk + 3 < n
        else axis_split(along, seated.end)[1]
    )
    return start, end


def _run_from_axis(axis: ConvergenceTrunkAxis) -> HTrunkSeg:
    if axis.axis is not DemandAxis.X:
        raise ConvergenceInvariantError("planned bypass trunk is not horizontal")
    xa, xb = (
        (axis.extent_start, axis.extent_end)
        if axis.direction is Direction.R
        else (axis.extent_end, axis.extent_start)
    )
    return HTrunkSeg(
        y=axis.coordinate,
        xa=xa,
        xb=xb,
        before_y=axis.source_flank_coordinate,
        after_y=axis.target_flank_coordinate,
    )


def _exit_turn_geometry(route: RoutedPath) -> tuple[tuple[float, float], ...] | None:
    if route.exit_lane_transition_plan_id is not None:
        return tuple(route.points)
    if route.exit_turn_segment_rank is None:
        return None
    rank = route.exit_turn_segment_rank
    return tuple(route.points[max(0, rank - 1) : rank + 1])


def _closest_point_on_polyline(
    point: tuple[float, float], points: list[tuple[float, float]]
) -> tuple[float, float]:
    px, py = point
    candidates: list[tuple[float, tuple[float, float]]] = []
    for start, end in zip(points, points[1:]):
        ax, ay = start
        bx, by = end
        dx, dy = bx - ax, by - ay
        length_squared = dx * dx + dy * dy
        proportion = (
            0.0
            if length_squared == 0.0
            else max(
                0.0,
                min(1.0, ((px - ax) * dx + (py - ay) * dy) / length_squared),
            )
        )
        candidate = (ax + proportion * dx, ay + proportion * dy)
        candidates.append(
            (
                (px - candidate[0]) ** 2 + (py - candidate[1]) ** 2,
                candidate,
            )
        )
    if not candidates:
        raise UnsupportedConvergenceError("planned trunk has no drawable segment")
    return min(candidates, key=lambda item: item[0])[1]


def _connect_route_endpoint(route: RoutedPath, target: tuple[float, float]) -> None:
    endpoint = route.points[-1]
    if all(
        abs(actual - expected) <= COORD_TOLERANCE
        for actual, expected in zip(endpoint, target, strict=True)
    ):
        route.points[-1] = target
        return
    prior = route.points[-2]
    horizontal = abs(prior[1] - endpoint[1]) <= COORD_TOLERANCE
    vertical = abs(prior[0] - endpoint[0]) <= COORD_TOLERANCE
    if horizontal and abs(endpoint[1] - target[1]) <= COORD_TOLERANCE:
        route.points[-1] = target
        return
    if vertical and abs(endpoint[0] - target[0]) <= COORD_TOLERANCE:
        route.points[-1] = target
        return
    elbow = (target[0], endpoint[1]) if horizontal else (endpoint[0], target[1])
    if elbow != endpoint and elbow != target:
        route.points.append(elbow)
    route.points.append(target)


def _bake_route(route: RoutedPath, ctx: _RoutingCtx) -> None:
    if route.offset_regime is OffsetRegime.DEFERRED:
        route.points = apply_route_offsets(route, ctx.station_offsets or {})
        route.offset_regime = OffsetRegime.BAKED


def _landing_approach(
    route: RoutedPath, join_point: tuple[float, float]
) -> tuple[Direction, TurnHandedness | None, float, float | None] | None:
    """The approach onto *join_point*: its direction, corner, runway, cross run.

    The fourth element is the perpendicular coordinate at which the approach's
    cross run begins - the feeder's own turn toward the trunk.  It is ``None``
    exactly when there is no orthogonal cross run and so no corner handedness.
    """
    for rank, (start, end) in enumerate(zip(route.points, route.points[1:])):
        runway = abs(start[0] - join_point[0]) + abs(start[1] - join_point[1])
        if (
            runway <= COORD_TOLERANCE
            or point_to_polyline_distance(join_point, (start, end)) > COORD_TOLERANCE
        ):
            continue
        approach = _direction(start, join_point)
        handedness = None
        cross_run_start: float | None = None
        if rank > 0:
            prior = route.points[rank - 1]
            if abs(prior[0] - start[0]) + abs(prior[1] - start[1]) > COORD_TOLERANCE:
                incoming = _direction(prior, start)
                if direction_axis(incoming) is not direction_axis(approach):
                    handedness = turn_handedness(incoming, approach)
                    cross_run_start = prior[1 - direction_axis(approach).point_index]
        return approach, handedness, runway, cross_run_start
    return None


def _bundled_sibling_owns_opening_column(ctx: _RoutingCtx, edge: Edge) -> bool:
    """Whether a bundle outside this convergence seats *edge*'s opening column.

    :func:`normalize._divergent_source_groups` fuses every same-line descent
    leaving one source onto a single column, and draws the reference from the
    members whose own edge carries a co-travelling bundle: a bundled descent
    holds the slot its bundle-mates nest around, and a lone descent of the same
    line snaps onto it rather than dragging it into a bundle-mate's lane.  A
    convergence owns its members' geometry, not that bundle's, so where such a
    sibling leaves the same source the landing states no opening turn and the
    fusion keeps the column.  Stating one would seat this line's descent a lane
    off the column its own colour already occupies there, drawing it twice and
    over a neighbouring line.
    """
    bundled = len(gather_member_edges(ctx.graph, edge)[1]) > 1
    return not bundled and any(
        sibling.line_id == edge.line_id
        and sibling.target != edge.target
        and len(gather_member_edges(ctx.graph, sibling)[1]) > 1
        for sibling in ctx.graph.edges_from(edge.source)
    )


def _trunk_landing_point(
    feeder: list[tuple[float, float]],
    trunk: list[tuple[float, float]],
    radius: float,
) -> tuple[float, float]:
    """Where a converging *feeder* joins the *trunk* polyline: the trunk
    point nearest its end, except at a trunk corner the feeder meets along
    the leg the trunk turns onto, travelling that leg's way.  There it joins
    two radii along that leg (never past its end), on the straight the
    trunk's rounded corner leaves, so the two draw as one stroke rather than
    meeting at a vertex the curve does not reach."""
    nearest = _closest_point_on_polyline(feeder[-1], trunk)
    if len(trunk) < 3 or len(feeder) < 2:
        return nearest
    (px, py), (qx, qy) = feeder[-2], feeder[-1]
    fx, fy = qx - px, qy - py
    for k in range(1, len(trunk) - 1):
        vx, vy = trunk[k]
        if (
            abs(nearest[0] - vx) > COORD_TOLERANCE
            or abs(nearest[1] - vy) > COORD_TOLERANCE
        ):
            continue
        bx, by = trunk[k + 1]
        length = math.hypot(bx - vx, by - vy)
        ux, uy = (bx - vx) / length, (by - vy) / length
        along_leg = (
            math.hypot(fx, fy) > COORD_TOLERANCE
            and abs(fx * uy - fy * ux) <= COORD_TOLERANCE
            and fx * ux + fy * uy > 0
            and abs((qx - vx) * uy - (qy - vy) * ux) <= COORD_TOLERANCE
        )
        if not along_leg:
            return nearest
        reach = min(length, 2 * radius)
        return (vx + ux * reach, vy + uy * reach)
    return nearest


def _landing_from_trial(
    *,
    plan_member_id: EmissionMemberId,
    edge: Edge,
    route: RoutedPath,
    source: Station,
    target: Station,
    run: HTrunkSeg | None,
    trunk_points: list[tuple[float, float]],
    is_trunk: bool,
    ctx: _RoutingCtx,
    lane_rank: int,
) -> ConvergenceLanding:
    if is_trunk:
        assert run is not None
        join_point = (run.xa, run.y)
    else:
        key = (edge.source, edge.target, edge.line_id)
        if run is not None and key in ctx.merge.branch_edges:
            from nf_metro.layout.routing.normalize import _land_feeder_on_run

            exit_turn_geometry = _exit_turn_geometry(route)
            _land_feeder_on_run(route, run, ctx)
            if exit_turn_geometry != _exit_turn_geometry(route):
                raise ConvergenceOwnershipConflict(
                    "convergence landing conflicts with an upstream exit turn"
                )
        _bake_route(route, ctx)
        join_point = _trunk_landing_point(route.points, trunk_points, ctx.curve_radius)
        _connect_route_endpoint(route, join_point)
    approach = _landing_approach(route, join_point)
    if approach is None:
        raise UnsupportedConvergenceError("convergence landing has no approach")
    approach_direction, handedness, runway, cross_run_start = approach
    source_column, source_row = _resolve_section_colrow(ctx.graph, source)
    target_column, target_row = _resolve_section_colrow(ctx.graph, target)
    from nf_metro.layout.routing.normalize import _opening_fanout_descent

    opening_turn = (
        None
        if _bundled_sibling_owns_opening_column(ctx, edge)
        else _opening_fanout_descent(route)
    )
    opening_turn_segment = (
        (route.points[opening_turn.idx], route.points[opening_turn.idx + 1])
        if opening_turn is not None
        else None
    )
    column_span = (
        abs(target_column - source_column)
        if source_column is not None and target_column is not None
        else 0
    )
    return ConvergenceLanding(
        member_id=plan_member_id,
        edge=resolved_edge_of(edge),
        source_junction_id=edge.source,
        approach_axis=direction_axis(approach_direction),
        approach_direction=approach_direction,
        source_column=source_column,
        source_row=source_row,
        lane_rank=lane_rank,
        order=0,
        join_point=join_point,
        corner_handedness=handedness,
        cross_run_start_coordinate=cross_run_start,
        minimum_runway=runway,
        opening_turn_coordinate=(opening_turn.x if opening_turn is not None else None),
        opening_turn_segment=opening_turn_segment,
        bypass=is_trunk
        or (edge.source, edge.target, edge.line_id) in ctx.merge.branch_edges,
        long_haul=column_span > 1,
        multiple_row=(
            source_row is not None
            and target_row is not None
            and source_row != target_row
        ),
    )


def _seat_port_approaches_on_trunk_flank(
    trunk: RoutedPath | None, routes: list[RoutedPath], ctx: _RoutingCtx
) -> None:
    """Fuse feeders' final port approaches onto the trunk's target flank.

    A feeder that climbs or drops into the entry port beside the trunk's own
    final approach is one line arriving twice.
    :func:`normalize._convergent_port_groups` fuses such same-line approaches
    after emission, but it cannot move a column a plan owns, and the landing
    states the feeder's opening column from this trial geometry.  Seating the
    feeder here, with the same grouping and reference, makes the plan state the
    fused column.  Only the feeders move: the trunk axis has already been read
    off its route, so a group holding the trunk fuses onto its flank.  With
    no trunk (a shared-terminal convergence, whose carrier is read off the
    approaches afterwards) every group fuses onto the reference the
    post-emission pass would pick.
    """
    from nf_metro.layout.routing.normalize import (
        _convergent_port_groups,
        _planner_owns_channel,
        _reconcile_moved_gap_slot,
        _set_vchannel_x,
    )

    for group in _convergent_port_groups(routes, ctx):
        reference = next(
            (item.x for item in group.channels if item.route is trunk), group.ref_x
        )
        for channel in group.channels:
            movable = channel.route is not trunk and not _planner_owns_channel(channel)
            if movable and abs(channel.x - reference) > COORD_TOLERANCE:
                _reconcile_moved_gap_slot(channel, reference, ctx.graph)
                _set_vchannel_x(channel, reference)


def _direct_axis_points(
    merge: tuple[float, float], entry: tuple[float, float]
) -> ConvergenceTrunkAxis:
    direction = _direction(merge, entry)
    if direction in {Direction.R, Direction.L}:
        start, end = sorted((merge[0], entry[0]))
        coordinate = merge[1]
    else:
        start, end = sorted((merge[1], entry[1]))
        coordinate = merge[0]
    return ConvergenceTrunkAxis(
        direction_axis(direction),
        coordinate,
        start,
        end,
        direction,
        coordinate,
        coordinate,
        merge[0] if direction in {Direction.R, Direction.L} else merge[1],
        entry[0] if direction in {Direction.R, Direction.L} else entry[1],
    )


def _shared_terminal_axis(
    routes: tuple[RoutedPath, ...],
    target_point: tuple[float, float],
    ctx: _RoutingCtx,
) -> tuple[ConvergenceTrunkAxis, int]:
    segments: list[tuple[DemandAxis, float, float, float, Direction, int]] = []
    for rank, route in enumerate(routes):
        if len(route.points) < 2:
            continue
        start, end = route.points[-2:]
        if any(
            abs(actual - expected) > COORD_TOLERANCE
            for actual, expected in zip(end, target_point, strict=True)
        ):
            continue
        direction = _direction(start, end)
        axis = direction_axis(direction)
        if axis is DemandAxis.X:
            if abs(start[1] - end[1]) > COORD_TOLERANCE:
                continue
            coordinate = end[1]
            extent_start, extent_end = sorted((start[0], end[0]))
        else:
            if abs(start[0] - end[0]) > COORD_TOLERANCE:
                continue
            coordinate = end[0]
            extent_start, extent_end = sorted((start[1], end[1]))
        if extent_end - extent_start > COORD_TOLERANCE:
            segments.append(
                (
                    axis,
                    coordinate,
                    extent_start,
                    extent_end,
                    direction,
                    rank,
                )
            )
    if not segments:
        raise _NoSharedTerminalAxis
    axis, coordinate, extent_start, extent_end, direction, rank = max(
        segments, key=lambda item: item[3] - item[2]
    )
    source_longitudinal, target_longitudinal = (
        (extent_start, extent_end)
        if direction in {Direction.R, Direction.D}
        else (extent_end, extent_start)
    )
    carrier = routes[rank]
    predecessor = carrier.points[-3] if len(carrier.points) >= 3 else None
    across, along = (1, 0) if axis is DemandAxis.X else (0, 1)
    lead_ends = _record_lead_ends(ctx, carrier)
    source_endpoint = carrier.points[0][along] if lead_ends is None else lead_ends[0]
    # A flank other members travel too is a column the fan-out coincidence pass
    # settles for the whole line, out of geometry that is complete only once
    # every route is placed.  Stating it from the carrier's trial approach pins
    # the carrier to the trial column while its co-travellers settle on the
    # pass's, and the line draws as two parallel tracks.  What the members do
    # share outright is the run they converge on, so the axis states that alone.
    flank = (
        predecessor[across]
        if predecessor is not None
        and abs(predecessor[along] - source_longitudinal) <= COORD_TOLERANCE
        and not _flank_is_shared(
            _flank_run(axis, predecessor[across], source_longitudinal, source_endpoint),
            tuple(route for index, route in enumerate(routes) if index != rank),
        )
        else None
    )
    source_flank_coordinate = coordinate if flank is None else flank
    source_endpoint_coordinate = (
        source_longitudinal if flank is None else source_endpoint
    )
    target_endpoint_coordinate = carrier.points[-1][along]
    return (
        ConvergenceTrunkAxis(
            axis,
            coordinate,
            extent_start,
            extent_end,
            direction,
            source_flank_coordinate,
            coordinate,
            source_endpoint_coordinate,
            target_endpoint_coordinate,
        ),
        rank,
    )


def _shared_terminal_landing_drops_exit_turn(
    primary_reason: ConvergenceTrunkReason,
    trunk_axis: ConvergenceTrunkAxis,
    primary_landing: ConvergenceLanding | None,
) -> bool:
    """Whether seating the shared-terminal carrier would strand its exit turn.

    :func:`_settle_shared_source_openings` fuses the carrier's opening descent
    onto the trunk source flank before emission.  When the carrier's source
    endpoint lies between that flank and the opening column, the fusion flips
    the lead-in into the descent, stranding the carrier's exit turn, so emission
    draws it the wrong way off its section and the primary trunk member no
    longer covers its planned axis.  The convergence declines ownership in that
    case rather than emit that route.  Only the ``X`` axis is checked because
    that settlement pass acts on ``X`` trunks alone.

    The between-test reads the planned axis rather than the carrier's exit-turn
    annotation so it holds on a re-routed, settled graph, where the emitted
    dogleg survives but its exit-turn metadata does not.  ``primary_landing`` is
    ``None`` when the trunk is an outgoing continuation rather than a landed
    feeder, which only happens for reasons other than ``SHARED_TERMINAL_APPROACH``.
    """
    if primary_reason is not ConvergenceTrunkReason.SHARED_TERMINAL_APPROACH:
        return False
    if primary_landing is None or trunk_axis.axis is not DemandAxis.X:
        return False
    opening = primary_landing.opening_turn_coordinate
    source_endpoint = trunk_axis.source_endpoint_coordinate
    if opening is None or source_endpoint is None:
        return False
    source_flank_longitudinal = _trunk_segments(trunk_axis)[1][0][0]
    low, high = sorted((source_flank_longitudinal, opening))
    return low + COORD_TOLERANCE < source_endpoint < high - COORD_TOLERANCE


def _required_shared_terminal_axis(
    routes: tuple[RoutedPath, ...],
    target_point: tuple[float, float],
    reason: str,
    ctx: _RoutingCtx,
) -> tuple[ConvergenceTrunkAxis, int]:
    try:
        return _shared_terminal_axis(routes, target_point, ctx)
    except _NoSharedTerminalAxis:
        raise UnsupportedConvergenceError(reason) from None


def _flank_run(
    axis: DemandAxis,
    flank_coordinate: float,
    longitudinal: float,
    endpoint: float,
) -> tuple[tuple[float, float], tuple[float, float]]:
    """The run from *endpoint* along *flank_coordinate* to the trunk's own run."""
    if axis is DemandAxis.X:
        return ((longitudinal, flank_coordinate), (endpoint, flank_coordinate))
    return ((flank_coordinate, longitudinal), (flank_coordinate, endpoint))


def _flank_is_shared(
    run: tuple[tuple[float, float], tuple[float, float]],
    others: tuple[RoutedPath, ...],
) -> bool:
    """Whether any of *others* travels *run* as well as the carrier does."""
    return any(
        _segments_overlap(segment, run)
        for route in others
        for segment in zip(route.points, route.points[1:])
    )


def _axis_target_point(axis: ConvergenceTrunkAxis) -> tuple[float, float]:
    longitudinal = (
        axis.extent_end
        if axis.direction in {Direction.R, Direction.D}
        else axis.extent_start
    )
    return (
        (longitudinal, axis.coordinate)
        if axis.axis is DemandAxis.X
        else (axis.coordinate, longitudinal)
    )


def _axis_source_point(axis: ConvergenceTrunkAxis) -> tuple[float, float]:
    longitudinal = (
        axis.extent_start
        if axis.direction in {Direction.R, Direction.D}
        else axis.extent_end
    )
    return (
        (longitudinal, axis.coordinate)
        if axis.axis is DemandAxis.X
        else (axis.coordinate, longitudinal)
    )


def _system_on_record(
    ctx: _RoutingCtx,
    memberships: Iterable[tuple[object, Sequence[ResolvedEdge], object]],
) -> bool:
    """Whether the corridor record draws a convergence system: some member
    is drawn on its record, so its columns are the record's seats."""
    from nf_metro.layout.routing.centrelines import drawn_on_record

    return any(
        drawn_on_record(ctx, (edge.source, edge.target, edge.line_id))
        for _paths, edges, _members in memberships
        for edge in edges
    )


def _plan_membership(
    scaffold: RouteSemanticScaffold,
    view: ResolvedConvergenceView,
) -> _PlanMembership:
    paths = _owned_paths(scaffold, view)
    edges = ordered_unique(edge for path in paths for edge in path)
    edge_order = set(scaffold.edge_order)
    if any(edge not in edge_order for edge in edges):
        raise ConvergencePlanningError(
            "convergence membership is absent from emission order"
        )
    try:
        member_ids = tuple(scaffold.member_id_by_edge[edge] for edge in edges)
    except KeyError as error:
        raise ConvergencePlanningError(
            f"resolved convergence member {error.args[0]!r} is not routable"
        ) from error
    return paths, edges, member_ids


def _build_planned_convergence(
    graph: MetroGraph,
    ctx: _RoutingCtx,
    scaffold: RouteSemanticScaffold,
    view: ResolvedConvergenceView,
    membership: _PlanMembership,
    exit_turn_plan_ids: tuple[ExitTurnPlanId, ...],
    fan_plan_ids: tuple[FanPlanId, ...],
) -> ConvergencePlan:
    group = view.group
    system_id = scaffold.system_for(group.connector_ids)
    paths, edges, member_ids = membership
    member_by_edge = dict(zip(edges, member_ids, strict=True))
    connector_ids_by_edge = {
        edge: ordered_unique(
            reference.connector_id for reference in scaffold.refs_by_edge[edge]
        )
        for edge in edges
    }
    entry_port_id = scaffold.query.entry_port(group.entry_group_id)
    entry = graph.stations[entry_port_id]
    outgoing_edges = tuple(edge for edge in edges if edge.source == view.junction_id)
    incoming_edges = tuple(edge for edge in edges if edge.target == view.junction_id)
    if not incoming_edges or not outgoing_edges:
        raise ConvergencePlanningError(
            "convergence has incomplete feeder or continuation membership"
        )

    line_order = _entry_lane_order(graph, scaffold, view)
    if group.line_id not in line_order:
        raise ConvergencePlanningError(
            "convergence line is outside its target entry lane order"
        )
    lane_rank_by_line = {line_id: rank for rank, line_id in enumerate(line_order)}
    trunk_source_id = ctx.merge.trunk_source.get(view.junction_id)
    trial_routes: dict[ResolvedEdge, RoutedPath] = {}
    trunk_run = None
    if trunk_source_id is not None:
        trunk_edge_key = next(
            (
                edge
                for edge in incoming_edges
                if edge.source == trunk_source_id and edge.line_id == group.line_id
            ),
            None,
        )
        if trunk_edge_key is None:
            raise ConvergencePlanningError(
                "classified primary trunk is outside convergence membership"
            )
        edge = ctx.edge_by_key[
            (trunk_edge_key.source, trunk_edge_key.target, trunk_edge_key.line_id)
        ]
        trial_routes[trunk_edge_key] = _trunk_route(edge, ctx)
        trunk_run = _trunk_run(
            trial_routes[trunk_edge_key], ctx.merge.trunk_by[view.junction_id]
        )
        trunk_axis = _axis_from_run(trunk_run, trial_routes[trunk_edge_key], ctx)
        primary_member_id = member_by_edge[trunk_edge_key]
        primary_reason = ConvergenceTrunkReason.LONGEST_BYPASS
    else:
        trunk_edge_key = outgoing_edges[0]
        edge = ctx.edge_by_key[
            (trunk_edge_key.source, trunk_edge_key.target, trunk_edge_key.line_id)
        ]
        trial_routes[trunk_edge_key] = _trial_route(edge, ctx)
        direct_route = trial_routes[trunk_edge_key]
        trunk_axis = _direct_axis_points(
            direct_route.points[0], direct_route.points[-1]
        )
        primary_member_id = member_by_edge[trunk_edge_key]
        primary_reason = ConvergenceTrunkReason.OUTGOING_CONTINUATION

    for edge_key in incoming_edges:
        edge = ctx.edge_by_key[(edge_key.source, edge_key.target, edge_key.line_id)]
        route = trial_routes.get(edge_key)
        if route is None:
            if (
                trunk_run is not None
                and (
                    edge.source,
                    edge.target,
                    edge.line_id,
                )
                in ctx.merge.branch_edges
            ):
                from nf_metro.layout.routing.inter_section_handlers import (
                    _build_inter_facts,
                    _route_merge_branch_feeder,
                )

                src, tgt = graph.edge_endpoints(edge)
                route = _route_merge_branch_feeder(
                    _build_inter_facts(edge, src, tgt, ctx)
                )
                if route is not None:
                    _consume_exit_turn(route, ctx)
            else:
                route = _trial_route(edge, ctx)
        if route is None:
            raise UnsupportedConvergenceError("feeder template declined its member")
        trial_routes[edge_key] = route

    if trunk_run is not None:
        exit_turn_geometry = {
            edge_key: _exit_turn_geometry(route)
            for edge_key, route in trial_routes.items()
        }
        trial_route_list = list(trial_routes.values())
        _seat_port_approaches_on_trunk_flank(
            trial_routes[trunk_edge_key], trial_route_list, ctx
        )
    else:
        for edge_key in incoming_edges:
            _bake_route(trial_routes[edge_key], ctx)
        exit_turn_geometry = {
            edge_key: _exit_turn_geometry(trial_routes[edge_key])
            for edge_key in incoming_edges
        }
        _seat_port_approaches_on_trunk_flank(
            None, [trial_routes[edge_key] for edge_key in incoming_edges], ctx
        )
        try:
            trunk_axis, carrier_rank = _shared_terminal_axis(
                tuple(trial_routes[edge_key] for edge_key in incoming_edges),
                trial_routes[outgoing_edges[0]].points[-1],
                ctx,
            )
        except _NoSharedTerminalAxis:
            outgoing_edge_key = outgoing_edges[0]
            direct_route = trial_routes[outgoing_edge_key]
            if (
                outgoing_edge_key.source,
                outgoing_edge_key.target,
                outgoing_edge_key.line_id,
            ) in ctx.skip_edges:
                for edge_key in incoming_edges:
                    _connect_route_endpoint(
                        trial_routes[edge_key], direct_route.points[-1]
                    )
                trunk_axis, carrier_rank = _required_shared_terminal_axis(
                    tuple(trial_routes[edge_key] for edge_key in incoming_edges),
                    direct_route.points[-1],
                    "direct convergence has no emitted terminal approach",
                    ctx,
                )
                trunk_edge_key = incoming_edges[carrier_rank]
                primary_member_id = member_by_edge[trunk_edge_key]
                primary_reason = ConvergenceTrunkReason.SHARED_TERMINAL_APPROACH
            else:
                trunk_edge_key = outgoing_edge_key
                _bake_route(direct_route, ctx)
                trunk_axis = _direct_axis_points(
                    direct_route.points[0], direct_route.points[-1]
                )
                primary_member_id = member_by_edge[trunk_edge_key]
                primary_reason = ConvergenceTrunkReason.OUTGOING_CONTINUATION
        else:
            trunk_edge_key = incoming_edges[carrier_rank]
            primary_member_id = member_by_edge[trunk_edge_key]
            primary_reason = ConvergenceTrunkReason.SHARED_TERMINAL_APPROACH
    if any(
        before != _exit_turn_geometry(trial_routes[edge_key])
        for edge_key, before in exit_turn_geometry.items()
    ):
        raise ConvergenceOwnershipConflict(
            "convergence alignment conflicts with an upstream exit turn"
        )

    landings: list[ConvergenceLanding] = []
    trunk_points = trial_routes[trunk_edge_key].points
    for edge_key in incoming_edges:
        edge = ctx.edge_by_key[(edge_key.source, edge_key.target, edge_key.line_id)]
        route = trial_routes[edge_key]
        is_trunk = edge_key == trunk_edge_key and trunk_run is not None
        landing = _landing_from_trial(
            plan_member_id=member_by_edge[edge_key],
            edge=edge,
            route=route,
            source=graph.stations[edge.source],
            target=entry,
            run=trunk_run,
            trunk_points=trunk_points,
            is_trunk=is_trunk,
            ctx=ctx,
            lane_rank=lane_rank_by_line[edge.line_id],
        )
        landings.append(landing)
    landings.sort(
        key=lambda item: (
            item.join_point[0]
            if trunk_axis.direction is Direction.R
            else -item.join_point[0],
            item.join_point[1]
            if trunk_axis.direction is Direction.D
            else -item.join_point[1],
            str(item.member_id),
        )
    )
    landings = [replace(item, order=rank) for rank, item in enumerate(landings)]

    landing_by_member = {item.member_id: item for item in landings}
    if _shared_terminal_landing_drops_exit_turn(
        primary_reason,
        trunk_axis,
        landing_by_member.get(primary_member_id),
    ):
        raise ConvergenceOwnershipConflict(
            "convergence landing conflicts with an upstream exit turn"
        )

    continuations: list[ConvergenceContinuation] = []
    ownership: list[ConvergenceEndpointOwnership] = []
    for edge_key, member_id in zip(edges, member_ids, strict=True):
        if edge_key.target == view.junction_id:
            landing = landing_by_member[member_id]
            role = (
                ConvergenceEndpointRole.TRUNK
                if member_id == primary_member_id
                and primary_reason
                in {
                    ConvergenceTrunkReason.LONGEST_BYPASS,
                    ConvergenceTrunkReason.SHARED_TERMINAL_APPROACH,
                }
                else ConvergenceEndpointRole.FEEDER
            )
            endpoint = (
                trial_routes[trunk_edge_key].points[-1]
                if role is ConvergenceEndpointRole.TRUNK
                else landing.join_point
            )
            ownership.append(
                ConvergenceEndpointOwnership(
                    member_id=member_id,
                    edge=edge_key,
                    connector_ids=connector_ids_by_edge[edge_key],
                    role=role,
                    endpoint=endpoint,
                )
            )
            continue
        continuation_route = trial_routes.get(edge_key)
        if continuation_route is None:
            edge = ctx.edge_by_key[(edge_key.source, edge_key.target, edge_key.line_id)]
            continuation_route = _trial_route(edge, ctx)
            trial_routes[edge_key] = continuation_route
        axis_start_point = (
            _axis_source_point(trunk_axis)
            if primary_reason
            in {
                ConvergenceTrunkReason.OUTGOING_CONTINUATION,
                ConvergenceTrunkReason.SHARED_TERMINAL_APPROACH,
            }
            else _axis_target_point(trunk_axis)
        )
        end_point = continuation_route.points[-1]
        hop_start_point = continuation_route.points[0]
        feeder_at_start = any(
            all(
                abs(actual - expected) <= COORD_TOLERANCE
                for actual, expected in zip(
                    trial_routes[item].points[-1], hop_start_point, strict=True
                )
            )
            for item in incoming_edges
        )
        endpoint_carriers = tuple(
            item
            for item in incoming_edges
            if all(
                abs(actual - expected) <= COORD_TOLERANCE
                for actual, expected in zip(
                    trial_routes[item].points[-1], end_point, strict=True
                )
            )
        )
        carrier_edge = next(
            (
                item
                for item in endpoint_carriers
                if point_to_polyline_distance(
                    axis_start_point, trial_routes[item].points
                )
                <= COORD_TOLERANCE
            ),
            (
                endpoint_carriers[0]
                if endpoint_carriers
                and primary_reason is ConvergenceTrunkReason.OUTGOING_CONTINUATION
                and member_id == primary_member_id
                else None
            ),
        )
        covered_by = (
            member_by_edge[carrier_edge]
            if carrier_edge is not None
            and (
                not feeder_at_start
                or (edge_key.source, edge_key.target, edge_key.line_id)
                in ctx.skip_edges
            )
            else None
        )
        if (
            carrier_edge is not None
            and covered_by is not None
            and point_to_polyline_distance(
                axis_start_point, trial_routes[carrier_edge].points
            )
            > COORD_TOLERANCE
            and not (
                primary_reason is ConvergenceTrunkReason.OUTGOING_CONTINUATION
                and member_id == primary_member_id
            )
        ):
            raise UnsupportedConvergenceError(
                "covered continuation is absent from its carrier"
            )
        start_point = axis_start_point if covered_by is not None else hop_start_point
        continuations.append(
            ConvergenceContinuation(
                member_id,
                edge_key,
                entry_port_id,
                lane_rank_by_line[edge_key.line_id],
                start_point,
                end_point,
                covered_by,
            )
        )
        ownership.append(
            ConvergenceEndpointOwnership(
                member_id=member_id,
                edge=edge_key,
                connector_ids=connector_ids_by_edge[edge_key],
                role=(
                    ConvergenceEndpointRole.COVERED_CONTINUATION
                    if covered_by is not None
                    else ConvergenceEndpointRole.CONTINUATION
                ),
                endpoint=end_point,
                covered_by_member_id=covered_by,
            )
        )

    if primary_reason is ConvergenceTrunkReason.OUTGOING_CONTINUATION:
        (continuation,) = continuations
        if continuation.covered_by_member_id is not None:
            primary_member_id = continuation.covered_by_member_id
            carrier_ownership = next(
                item for item in ownership if item.member_id == primary_member_id
            )
            carrier_route = trial_routes[carrier_ownership.edge]
            trunk_axis, _rank = _required_shared_terminal_axis(
                (carrier_route,),
                continuation.end_point,
                "covered continuation is absent from its carrier",
                ctx,
            )
            primary_reason = ConvergenceTrunkReason.SHARED_TERMINAL_APPROACH
            continuations = [
                replace(
                    continuation,
                    start_point=_axis_source_point(trunk_axis),
                )
            ]
            ownership = [
                replace(item, role=ConvergenceEndpointRole.TRUNK)
                if item.member_id == primary_member_id
                else item
                for item in ownership
            ]

    plan_id = ConvergencePlanId(
        semantic_route_id("convergence-plan", system_id, group.id)
    )
    reference_ids, demand_ids = convergence_resource_ids(plan_id)
    return ConvergencePlan(
        id=plan_id,
        system_id=system_id,
        convergence_ids=(group.id,),
        entry_group_ids=(group.entry_group_id,),
        merge_junction_ids=(view.junction_id,),
        target_entry_port_ids=(entry_port_id,),
        connector_ids=group.connector_ids,
        member_ids=member_ids,
        resolved_member_paths=paths,
        resolved_member_edges=edges,
        line_ids=(group.line_id,),
        upstream_exit_turn_plan_ids=exit_turn_plan_ids,
        upstream_fan_plan_ids=fan_plan_ids,
        primary_trunk_member_id=primary_member_id,
        primary_trunk_reason=primary_reason,
        trunk_axis=(
            None
            if trunk_axis is None
            else replace(
                trunk_axis,
                claimant_member_ids=ordered_unique(item.member_id for item in landings),
            )
        ),
        landings=tuple(landings),
        outgoing_continuations=tuple(continuations),
        lane_order=line_order,
        endpoint_ownership=tuple(ownership),
        shared_reference_ids=reference_ids,
        demand_ids=demand_ids,
        foreign_reference_ids=(),
        disposition=ConvergenceDisposition.PLANNED,
        legacy_reason=None,
    )


def _legacy_plan(
    scaffold: RouteSemanticScaffold,
    view: ResolvedConvergenceView,
    membership: _PlanMembership,
    reason: str,
) -> ConvergencePlan:
    group = view.group
    paths, edges, member_ids = membership
    system_id = scaffold.system_for(group.connector_ids)
    return ConvergencePlan(
        id=ConvergencePlanId(
            semantic_route_id("convergence-plan", system_id, group.id)
        ),
        system_id=system_id,
        convergence_ids=(group.id,),
        entry_group_ids=(group.entry_group_id,),
        merge_junction_ids=(view.junction_id,),
        target_entry_port_ids=(scaffold.query.entry_port(group.entry_group_id),),
        connector_ids=group.connector_ids,
        member_ids=member_ids,
        resolved_member_paths=paths,
        resolved_member_edges=edges,
        line_ids=(group.line_id,),
        upstream_exit_turn_plan_ids=(),
        upstream_fan_plan_ids=(),
        primary_trunk_member_id=None,
        primary_trunk_reason=None,
        trunk_axis=None,
        landings=(),
        outgoing_continuations=(),
        lane_order=(),
        endpoint_ownership=(),
        shared_reference_ids=(),
        demand_ids=(),
        foreign_reference_ids=(),
        disposition=ConvergenceDisposition.LEGACY,
        legacy_reason=reason,
    )


def _plan_span(graph: MetroGraph, plan: ConvergencePlan) -> GridSpan:
    topology = graph.route_topology
    if topology is None:
        raise ValueError("convergence planning requires resolved route topology")
    connector_by_id = {item.id: item for item in topology.connectors}
    section_ids = ordered_unique(
        section_id
        for connector_id in plan.connector_ids
        for section_id in (
            connector_by_id[connector_id].source_section,
            connector_by_id[connector_id].target_section,
        )
    )
    return grid_span_for_sections(graph, section_ids)


def _parallel_run_separation(
    first: tuple[tuple[float, float], tuple[float, float]],
    second: tuple[tuple[float, float], tuple[float, float]],
) -> float | None:
    """How far apart two runs that share a stretch of one channel stand.

    ``None`` where the two are not parallel on one axis, or where their extents
    do not overlap: neither pair occupies a common channel, so the distance
    between their coordinates says nothing about whether they crowd.
    """
    (first_start, first_end), (second_start, second_end) = first, second
    first_horizontal = abs(first_start[1] - first_end[1]) <= COORD_TOLERANCE
    second_horizontal = abs(second_start[1] - second_end[1]) <= COORD_TOLERANCE
    first_vertical = abs(first_start[0] - first_end[0]) <= COORD_TOLERANCE
    second_vertical = abs(second_start[0] - second_end[0]) <= COORD_TOLERANCE
    if not (
        first_horizontal and second_horizontal or first_vertical and second_vertical
    ):
        return None
    if first_horizontal:
        separation = abs(measured_distance(second_start[1], first_start[1]))
        first_extent = sorted((first_start[0], first_end[0]))
        second_extent = sorted((second_start[0], second_end[0]))
    else:
        separation = abs(measured_distance(second_start[0], first_start[0]))
        first_extent = sorted((first_start[1], first_end[1]))
        second_extent = sorted((second_start[1], second_end[1]))
    overlap = min(first_extent[1], second_extent[1]) - max(
        first_extent[0], second_extent[0]
    )
    return separation if overlap > COORD_TOLERANCE else None


def _parallel_segments_conflict(
    first: tuple[tuple[float, float], tuple[float, float]],
    second: tuple[tuple[float, float], tuple[float, float]],
    clearance: float,
) -> bool:
    separation = _parallel_run_separation(first, second)
    return separation is not None and separation < clearance


def _orthogonal_segments_cross(
    first: tuple[tuple[float, float], tuple[float, float]],
    second: tuple[tuple[float, float], tuple[float, float]],
) -> bool:
    """True when two axis-aligned runs meet strictly inside both.

    Shared endpoints and T-junctions are the corners a bundle is made of, so
    only an interior intersection counts as one run passing through the other.
    """
    for across, along in ((first, second), (second, first)):
        if (
            abs(across[0][0] - across[1][0]) > COORD_TOLERANCE
            or abs(along[0][1] - along[1][1]) > COORD_TOLERANCE
        ):
            continue
        if _vert_horiz_cross(
            across[0][0],
            across[0][1],
            across[1][1],
            along[0][1],
            along[0][0],
            along[1][0],
        ):
            return True
    return False


def _turn_crosses_shared_run(
    turn: tuple[tuple[float, float], tuple[float, float]],
    plan: ConvergencePlan,
) -> bool:
    """True when one channel's turn passes through another's shared run."""
    if plan.trunk_axis is None:
        return False
    return _orthogonal_segments_cross(turn, _trunk_segments(plan.trunk_axis)[0])


def _landing_cross_segment(
    landing: ConvergenceLanding,
    graph: MetroGraph,
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    if landing.corner_handedness is None:
        return None
    cross_run_start = landing.cross_run_start_coordinate
    assert cross_run_start is not None
    if landing.approach_axis is DemandAxis.X:
        runway_sign = 1.0 if landing.approach_direction is Direction.R else -1.0
        turn_coordinate = (
            landing.opening_turn_coordinate
            if landing.opening_turn_coordinate is not None
            else landing.join_point[0] - runway_sign * landing.minimum_runway
        )
        segment = (
            (turn_coordinate, cross_run_start),
            (turn_coordinate, landing.join_point[1]),
        )
    else:
        runway_sign = 1.0 if landing.approach_direction is Direction.D else -1.0
        turn_coordinate = landing.join_point[1] - (runway_sign * landing.minimum_runway)
        segment = (
            (cross_run_start, turn_coordinate),
            (landing.join_point[0], turn_coordinate),
        )
    if _points_coincide(*segment):
        return None
    return segment


def _opposing_landing_approaches(
    plans: tuple[ConvergencePlan, ...], graph: MetroGraph
) -> ConvergenceConflict | None:
    """Two feeders of one line approaching one column from opposite directions.

    Their approach runs stand on one coordinate travelling against each other,
    which is a single channel two plans each claim for their own direction.
    """
    landing_crosses = tuple(
        (plan, landing, segment, _direction(*segment))
        for plan in plans
        for landing in plan.landings
        if (segment := _landing_cross_segment(landing, graph)) is not None
    )
    for rank, (first_plan, first, first_segment, first_direction) in enumerate(
        landing_crosses
    ):
        for second_plan, second, second_segment, second_direction in landing_crosses[
            rank + 1 :
        ]:
            if (
                first_plan.id != second_plan.id
                and first.edge.line_id == second.edge.line_id
                and first_direction is not second_direction
                and _parallel_segments_conflict(
                    first_segment, second_segment, COORD_TOLERANCE
                )
            ):
                return _conflict(
                    ConvergenceConflictKind.SHARED_APPROACH_CHANNEL,
                    first_segment,
                    second_segment,
                    (first.edge.line_id,),
                )
    return None


def _reconcile_landing_handedness(
    plans: tuple[ConvergencePlan, ...],
) -> tuple[ConvergencePlan, ...]:
    """Derive each planned corner from its recorded cross run and settled join.

    The cross run begins at the feeder's own turn toward the trunk, which
    settlement leaves in place while it moves the join, so the corner is read
    from that recorded start against wherever the join settled.
    """
    reconciled: list[ConvergencePlan] = []
    for plan in plans:
        landings: list[ConvergenceLanding] = []
        for landing in plan.landings:
            handedness = landing.corner_handedness
            if handedness is not None:
                cross_run_start = landing.cross_run_start_coordinate
                assert cross_run_start is not None
                perp = 1 - landing.approach_axis.point_index
                start = (
                    (cross_run_start, landing.join_point[1])
                    if perp == 0
                    else (landing.join_point[0], cross_run_start)
                )
                end = landing.join_point
                if (
                    abs(start[0] - end[0]) > COORD_TOLERANCE
                    or abs(start[1] - end[1]) > COORD_TOLERANCE
                ):
                    incoming = _direction(start, end)
                    if direction_axis(incoming) is not landing.approach_axis:
                        handedness = turn_handedness(
                            incoming, landing.approach_direction
                        )
            landings.append(replace(landing, corner_handedness=handedness))
        reconciled.append(replace(plan, landings=tuple(landings)))
    return tuple(reconciled)


def _reconcile_continuation_ownership(
    plans: tuple[ConvergencePlan, ...],
) -> tuple[ConvergencePlan, ...]:
    """Keep endpoint ownership aligned with settled continuation coverage."""
    reconciled: list[ConvergencePlan] = []
    for plan in plans:
        continuations = {
            continuation.member_id: continuation
            for continuation in plan.outgoing_continuations
        }
        ownership = tuple(
            replace(
                item,
                role=(
                    ConvergenceEndpointRole.COVERED_CONTINUATION
                    if continuation.covered_by_member_id is not None
                    else ConvergenceEndpointRole.CONTINUATION
                ),
                covered_by_member_id=continuation.covered_by_member_id,
            )
            if (continuation := continuations.get(item.member_id)) is not None
            else item
            for item in plan.endpoint_ownership
        )
        reconciled.append(replace(plan, endpoint_ownership=ownership))
    return tuple(reconciled)


def _reseated_runway(
    landing: ConvergenceLanding, join_point: tuple[float, float]
) -> float:
    """The runway *landing* keeps once its join moves to *join_point*.

    The approach run starts where the feeder last turned toward the trunk, and
    moving trunk geometry does not move that turn, so the run is re-measured
    from it along the approach axis alone: a move perpendicular to that axis
    carries the whole run sideways without lengthening it.
    """
    index = landing.approach_axis.point_index
    approach_start = (
        landing.join_point[index]
        - landing.minimum_runway * landing.approach_direction.sign
    )
    return abs(join_point[index] - approach_start)


def _move_trunk_flank(
    plan: ConvergencePlan,
    flank_rank: int,
    coordinate: float,
) -> ConvergencePlan:
    axis = plan.trunk_axis
    assert axis is not None
    source_flank = flank_rank == 1
    moves_start = source_flank == (axis.direction in {Direction.R, Direction.D})
    old_coordinate = axis.extent_start if moves_start else axis.extent_end
    new_axis = (
        replace(axis, extent_start=coordinate)
        if moves_start
        else replace(axis, extent_end=coordinate)
    )
    old_segment = _trunk_segments(axis)[flank_rank]

    landings: list[ConvergenceLanding] = []
    moved_join_by_member: dict[EmissionMemberId, tuple[float, float]] = {}
    for landing in plan.landings:
        opening_follows_flank = (
            axis.axis is DemandAxis.X
            and landing.approach_axis is DemandAxis.X
            and landing.opening_turn_coordinate is not None
            and abs(landing.opening_turn_coordinate - old_coordinate) <= COORD_TOLERANCE
        )
        if (
            point_to_polyline_distance(landing.join_point, old_segment)
            > COORD_TOLERANCE
        ):
            if opening_follows_flank:
                assert landing.opening_turn_segment is not None
                landings.append(
                    replace(
                        landing,
                        minimum_runway=abs(landing.join_point[0] - coordinate),
                        opening_turn_coordinate=coordinate,
                        opening_turn_segment=(
                            (coordinate, landing.opening_turn_segment[0][1]),
                            (coordinate, landing.opening_turn_segment[1][1]),
                        ),
                    )
                )
                continue
            landings.append(landing)
            continue
        join_point = (
            (coordinate, landing.join_point[1])
            if axis.axis is DemandAxis.X
            else (landing.join_point[0], coordinate)
        )
        runway = _reseated_runway(landing, join_point)
        opening = landing.opening_turn_coordinate
        opening_segment = landing.opening_turn_segment
        if opening_follows_flank:
            opening = coordinate
            assert opening_segment is not None
            opening_segment = (
                (coordinate, opening_segment[0][1]),
                (coordinate, opening_segment[1][1]),
            )
        elif axis.axis is DemandAxis.X and landing.approach_axis is DemandAxis.Y:
            if opening is not None and abs(opening - old_coordinate) <= COORD_TOLERANCE:
                opening = coordinate
                assert opening_segment is not None
                opening_segment = (
                    (coordinate, opening_segment[0][1]),
                    (coordinate, opening_segment[1][1]),
                )
        moved = replace(
            landing,
            join_point=join_point,
            minimum_runway=runway,
            opening_turn_coordinate=opening,
            opening_turn_segment=opening_segment,
        )
        landings.append(moved)
        moved_join_by_member[landing.member_id] = join_point

    old_axis_point = (
        _axis_source_point(axis) if source_flank else _axis_target_point(axis)
    )
    new_axis_point = (
        _axis_source_point(new_axis) if source_flank else _axis_target_point(new_axis)
    )
    continuations = tuple(
        replace(item, start_point=new_axis_point)
        if all(
            abs(actual - expected) <= COORD_TOLERANCE
            for actual, expected in zip(item.start_point, old_axis_point, strict=True)
        )
        else item
        for item in plan.outgoing_continuations
    )
    ownership = tuple(
        replace(item, endpoint=moved_join_by_member[item.member_id])
        if item.member_id in moved_join_by_member
        and item.role is ConvergenceEndpointRole.FEEDER
        else item
        for item in plan.endpoint_ownership
    )
    return replace(
        plan,
        trunk_axis=new_axis,
        landings=tuple(landings),
        outgoing_continuations=continuations,
        endpoint_ownership=ownership,
    )


def _reseat_landing_opening(
    landing: ConvergenceLanding,
    coordinate: float,
    curve_radius: float,
) -> ConvergenceLanding | None:
    """Re-seat a vertical landing opening when its runway remains feasible."""
    if landing.opening_turn_segment is None:
        return None
    runway = landing.minimum_runway
    if landing.approach_axis is DemandAxis.X:
        runway = abs(landing.join_point[0] - coordinate)
        if runway < curve_radius - COORD_TOLERANCE:
            return None
    return replace(
        landing,
        minimum_runway=runway,
        opening_turn_coordinate=coordinate,
        opening_turn_segment=(
            (coordinate, landing.opening_turn_segment[0][1]),
            (coordinate, landing.opening_turn_segment[1][1]),
        ),
    )


def _reseat_landing_cross(
    landing: ConvergenceLanding,
    coordinate: float,
    curve_radius: float,
) -> ConvergenceLanding | None:
    """Seat the run *landing* crosses its channel on onto *coordinate*.

    A landing that states an opening turn is moved by moving that turn.  Every
    other landing's cross run is the far end of its approach runway, so seating
    it is stating how long that runway is, which is the same coordinate read the
    other way round.  ``None`` where the seat costs the corner its radius.

    The opening turn names a column, so it describes the crossing only where the
    approach travels the X axis: `_landing_cross_segment` reads a perpendicular
    approach's crossing row off the runway whatever opening turn the landing
    carries, and seating one has to move the coordinate that is read.
    """
    if (
        landing.approach_axis is DemandAxis.X
        and landing.opening_turn_segment is not None
    ):
        return _reseat_landing_opening(landing, coordinate, curve_radius)
    along = landing.approach_axis.point_index
    runway = landing.approach_direction.sign * (landing.join_point[along] - coordinate)
    if runway < curve_radius - COORD_TOLERANCE:
        return None
    return replace(landing, minimum_runway=runway)


def _move_landing_opening(
    plan: ConvergencePlan,
    member_ids: frozenset[EmissionMemberId],
    coordinate: float,
    curve_radius: float,
) -> ConvergencePlan | None:
    """Re-seat one independently owned vertical landing opening."""
    landings = list(plan.landings)
    moved = False
    for rank, landing in enumerate(landings):
        if landing.member_id not in member_ids:
            continue
        reseated = _reseat_landing_opening(landing, coordinate, curve_radius)
        if reseated is None:
            return None
        landings[rank] = reseated
        moved = True
    return replace(plan, landings=tuple(landings)) if moved else None


def _move_trunk_axis(plan: ConvergencePlan, coordinate: float) -> ConvergencePlan:
    """Re-seat *plan*'s shared trunk on *coordinate* across its channel.

    The lateral coordinate is the one position every member standing on the
    central run shares, so it carries the joins made on that run, the opening
    turns that reach down to them, the continuation that leaves from it, and the
    endpoints those members own.  The flanks keep their own coordinates: they are
    the turns into the channel rather than part of it, and ``_trunk_segments``
    re-derives their length from the moved run.
    """
    axis = plan.trunk_axis
    assert axis is not None
    lateral = 1 if axis.axis is DemandAxis.X else 0
    old_coordinate = axis.coordinate
    central = _trunk_segments(axis)[0]

    def lifted(point: tuple[float, float]) -> tuple[float, float]:
        return (point[0], coordinate) if lateral == 1 else (coordinate, point[1])

    def on_central(point: tuple[float, float]) -> bool:
        return point_to_polyline_distance(point, central) <= COORD_TOLERANCE

    landings: list[ConvergenceLanding] = []
    moved_join_by_member: dict[EmissionMemberId, tuple[float, float]] = {}
    for landing in plan.landings:
        if not on_central(landing.join_point):
            landings.append(landing)
            continue
        join_point = lifted(landing.join_point)
        opening_segment = landing.opening_turn_segment
        if opening_segment is not None:
            opening_segment = (
                lifted(opening_segment[0])
                if abs(opening_segment[0][lateral] - old_coordinate) <= COORD_TOLERANCE
                else opening_segment[0],
                lifted(opening_segment[1])
                if abs(opening_segment[1][lateral] - old_coordinate) <= COORD_TOLERANCE
                else opening_segment[1],
            )
        landings.append(
            replace(
                landing,
                join_point=join_point,
                minimum_runway=_reseated_runway(landing, join_point),
                opening_turn_segment=opening_segment,
            )
        )
        moved_join_by_member[landing.member_id] = join_point

    continuations = tuple(
        replace(item, start_point=lifted(item.start_point))
        if on_central(item.start_point)
        else item
        for item in plan.outgoing_continuations
    )
    ownership = tuple(
        replace(item, endpoint=moved_join_by_member[item.member_id])
        if item.member_id in moved_join_by_member
        and item.role is ConvergenceEndpointRole.FEEDER
        else item
        for item in plan.endpoint_ownership
    )
    return replace(
        plan,
        trunk_axis=replace(axis, coordinate=coordinate),
        landings=tuple(landings),
        outgoing_continuations=continuations,
        endpoint_ownership=ownership,
    )


def _clear_lane_candidates(
    obstacles: tuple[float, ...],
    clearance: float,
    feasible: Callable[[float], bool] | None = None,
) -> tuple[float, ...]:
    """Candidate lanes one *clearance* clear of every obstacle and feasible."""
    return tuple(
        candidate
        for candidate in {
            obstacle + side * clearance
            for obstacle in obstacles
            for side in (-1.0, 1.0)
        }
        if all(abs(candidate - obstacle) >= clearance for obstacle in obstacles)
        and (feasible is None or feasible(candidate))
    )


def _nearest_lane(
    coordinate: float,
    obstacles: tuple[float, ...],
    clearance: float,
    toward: float,
    feasible: Callable[[float], bool] | None = None,
) -> float | None:
    """The nearest lane one *clearance* clear of every obstacle that is *feasible*.

    Candidates sit one clearance either side of each obstacle, so the answer is
    the least the mover has to give up.  Ties break toward the *toward* sign,
    which is the side the mover's own geometry already commits it to.

    Omit *feasible* where every clear lane is one the mover can reach.
    """
    candidates = sorted(
        _clear_lane_candidates(obstacles, clearance, feasible),
        key=lambda candidate: (abs(candidate - coordinate), -toward * candidate),
    )
    return next(iter(candidates), None)


# ``_trunk_segments`` lists a trunk's source-side runs from the central run
# outward, which is the reverse of the way a member travels them: it arrives at
# its endpoint, turns onto the flank, and only then joins the central run.
_TRUNK_RUN_LISTED_AGAINST_TRAVEL = (False, True, True, False, False)


def _trunk_run_in_travel_order(
    axis: ConvergenceTrunkAxis, rank: int
) -> tuple[tuple[float, float], tuple[float, float]]:
    """*axis*'s run at *rank*, oriented the way a member travels it."""
    segment = _trunk_segments(axis)[rank]
    if _TRUNK_RUN_LISTED_AGAINST_TRAVEL[rank]:
        return (segment[1], segment[0])
    return segment


def _trunk_run_travel_direction(axis: ConvergenceTrunkAxis, rank: int) -> Direction:
    """The direction a member travels *axis*'s run at *rank*."""
    return _direction(*_trunk_run_in_travel_order(axis, rank))


def _settle_shared_trunk_channels(
    plans: tuple[ConvergencePlan, ...], curve_radius: float
) -> tuple[ConvergencePlan, ...]:
    """Lane the runs of one system's trunks that would share a single channel.

    Each plan derives its trunk geometry from its own trial route, and a trial
    route is produced with no knowledge of its siblings, so two plans of one
    system whose trunks take the same channel derive the same coordinate and each
    believes it has the channel to itself.  Which lane of a shared channel a run
    occupies is a decision for the system, not for either plan: the plans are
    laned here in their system's order, each taking the nearest lane that clears
    every run already seated by ``cotravelling_lane_clearance``.

    A trunk shares two kinds of channel and both are laned by that one rule: the
    channel its central run travels along, and the channel its flanks turn out
    into.  Only a line's own return leg is laned.  Two runs of one line going the
    same way along one coordinate are a deliberately fused stroke, and separating
    them would draw one route twice.
    """
    if len(plans) < 2:
        return plans
    clearance = cotravelling_lane_clearance(
        same_line=True, counter_running=True, curve_radius=curve_radius
    )
    settled = _lane_trunk_runs(list(plans), clearance)
    return tuple(_lane_trunk_flanks(settled, clearance, curve_radius))


@dataclass(frozen=True, slots=True)
class _CotravellingRun:
    """One axis-aligned run a route system lays along a shared corridor.

    ``corridor`` names the inter-row gap the run travels, and is ``None`` for a
    run outside every gap.  Naming the corridor is what lets two runs of one
    system count as neighbours however far apart their trial coordinates landed:
    without it the only evidence available is proximity, which cannot tell a
    split bundle from two corridors that happen to be near each other.

    ``carrier_ids`` are the junctions the run leaves and the endpoints it heads
    to, so locality is decided on where a run starts and stops rather than on
    the line or system it belongs to over its whole length.

    ``segments`` retain the local route geometry that can cross another run
    when coincident lanes are separated.
    """

    system_id: RouteSystemId
    coordinate: float
    lo: float
    hi: float
    direction: Direction
    line_ids: frozenset[str]
    carrier_ids: frozenset[str]
    corridor: int | None
    segments: tuple[tuple[tuple[float, float], tuple[float, float]], ...]


def _bundled_corridor_runs(first: _CotravellingRun, second: _CotravellingRun) -> bool:
    """Whether two runs are lanes of one bundle rather than two bundles.

    Every clause is local evidence and all of them are required: one route
    system, one travel direction, a corridor the two genuinely share, an
    overlapping span, and a carrier one starts or ends on that the other does
    too.  Counter-running runs are never a bundle, and neither is a pair that
    only meets a line, a destination or a system somewhere off this span.

    Runs in one named corridor are neighbours at any separation, because that is
    the corridor's whole width.  Where no gap names the corridor, a separation
    under ``BUNDLE_TO_BUNDLE_CLEARANCE`` is the evidence instead: that clearance
    is by definition what distinct bundles keep, so anything inside it is one
    bundle drawn too wide.
    """
    return (
        first.system_id == second.system_id
        and first.direction is second.direction
        and bool(first.carrier_ids & second.carrier_ids)
        and spans_share_corridor(first.lo, first.hi, second.lo, second.hi)
        and (
            first.corridor == second.corridor
            if first.corridor is not None and second.corridor is not None
            else abs(first.coordinate - second.coordinate) < BUNDLE_TO_BUNDLE_CLEARANCE
        )
    )


def _bundle_pitch(
    first: _CotravellingRun, second: _CotravellingRun, offset_step: float
) -> float:
    """The separation two lanes of one bundle hold through their shared span."""
    return cotravelling_lane_clearance(
        same_line=first.line_ids == second.line_ids,
        counter_running=False,
        curve_radius=active_curve_radius(),
        offset_step=offset_step,
    )


def _packed_lane(
    run: _CotravellingRun, seated: list[_CotravellingRun], offset_step: float
) -> float | None:
    """Where *run* sits once packed onto the bundle *seated* already describes.

    The nearest lane is the reference, and the side *run* already lies on is the
    side it keeps, so packing narrows a bundle without transposing its order.  A
    move is declined unless it leaves every other lane of the bundle at its own
    pitch, since closing one gap at the cost of another would draw one of the
    lines inside its neighbour.
    """
    neighbours = [item for item in seated if _bundled_corridor_runs(run, item)]
    reference = min(
        neighbours,
        key=lambda item: (abs(item.coordinate - run.coordinate), item.coordinate),
        default=None,
    )
    if reference is None:
        return None
    pitch = _bundle_pitch(run, reference, offset_step)
    side = 1.0 if run.coordinate >= reference.coordinate else -1.0
    candidate = reference.coordinate + side * pitch
    if abs(candidate - run.coordinate) <= COORD_TOLERANCE:
        return None
    if any(
        abs(candidate - item.coordinate)
        < _bundle_pitch(run, item, offset_step) - COORD_TOLERANCE
        for item in neighbours
        if item is not reference
    ):
        return None
    return candidate


def _plan_segments(
    plan: ConvergencePlan, coordinate: float | None = None
) -> tuple[tuple[tuple[float, float], tuple[float, float]], ...]:
    """Segments at a candidate trunk coordinate, without rebuilding the plan."""
    axis = plan.trunk_axis
    assert axis is not None
    candidate = axis.coordinate if coordinate is None else coordinate
    lateral = 1 if axis.axis is DemandAxis.X else 0
    central = _trunk_segments(axis)[0]

    def lifted(point: tuple[float, float]) -> tuple[float, float]:
        return (point[0], candidate) if lateral == 1 else (candidate, point[1])

    def on_central(point: tuple[float, float]) -> bool:
        return point_to_polyline_distance(point, central) <= COORD_TOLERANCE

    opening_segments = []
    for landing in plan.landings:
        segment = landing.opening_turn_segment
        if segment is None:
            continue
        if on_central(landing.join_point):
            start, end = segment
            segment = (
                lifted(start)
                if abs(start[lateral] - axis.coordinate) <= COORD_TOLERANCE
                else start,
                lifted(end)
                if abs(end[lateral] - axis.coordinate) <= COORD_TOLERANCE
                else end,
            )
        opening_segments.append(segment)

    return (
        *_trunk_segments(axis, coordinate=candidate),
        *opening_segments,
        *(
            (
                lifted(continuation.start_point)
                if on_central(continuation.start_point)
                else continuation.start_point,
                continuation.end_point,
            )
            for continuation in plan.outgoing_continuations
        ),
    )


def _trunk_carrier_ids(plan: ConvergencePlan) -> frozenset[str]:
    """The junctions *plan*'s trunk leaves and the entry ports it heads to."""
    return frozenset(
        (
            *(landing.source_junction_id for landing in plan.landings),
            *plan.target_entry_port_ids,
        )
    )


def _trunk_corridor_run(
    plan: ConvergencePlan, graph: MetroGraph
) -> _CotravellingRun | None:
    """The corridor run *plan*'s central trunk lays, when it lays one."""
    axis = plan.trunk_axis
    if axis is None or axis.axis is not DemandAxis.X:
        return None
    segments = _plan_segments(plan)
    (start_x, coordinate), (end_x, _end_y) = segments[0]
    return _CotravellingRun(
        plan.system_id,
        coordinate,
        min(start_x, end_x),
        max(start_x, end_x),
        axis.direction,
        frozenset(plan.line_ids),
        _trunk_carrier_ids(plan),
        inter_row_gap_upper_row(graph, coordinate),
        segments,
    )


def _member_corridor_runs(
    plans: tuple[ConvergencePlan, ...],
    member_geometry: MemberGeometryExecution,
    graph: MetroGraph,
) -> tuple[_CotravellingRun, ...]:
    """Every horizontal corridor run a system's unowned members already hold.

    The vertical counterpart is :func:`_planned_member_gap_channels`.  Only an
    interior run between two turns is exposed: a first or last leg is the
    member's own approach to a station, which no bundle it passes through owns.
    """
    owned_edges = frozenset(
        edge for plan in plans for edge in plan.resolved_member_edges
    )
    runs: list[_CotravellingRun] = []
    for plan in member_geometry.plans:
        if plan.edge in owned_edges:
            continue
        points = plan.points
        for rank in range(1, len(points) - 2):
            start, end = points[rank], points[rank + 1]
            before, after = points[rank - 1], points[rank + 2]
            if (
                abs(start[1] - end[1]) > COORD_TOLERANCE
                or abs(start[0] - end[0]) <= COORD_TOLERANCE
                or abs(before[0] - start[0]) > COORD_TOLERANCE
                or abs(after[0] - end[0]) > COORD_TOLERANCE
            ):
                continue
            runs.append(
                _CotravellingRun(
                    plan.system_id,
                    start[1],
                    min(start[0], end[0]),
                    max(start[0], end[0]),
                    _direction(start, end),
                    frozenset({plan.edge.line_id}),
                    frozenset({plan.edge.source, plan.edge.target}),
                    inter_row_gap_upper_row(graph, start[1]),
                    ((before, start), (start, end), (end, after)),
                )
            )
    return tuple(runs)


def _pack_cotravelling_corridor_runs(
    plans: tuple[ConvergencePlan, ...],
    graph: MetroGraph,
    member_runs: tuple[_CotravellingRun, ...],
) -> tuple[ConvergencePlan, ...]:
    """Hold co-travelling trunk runs of one system at bundle pitch.

    A trial route is derived with no knowledge of the siblings and frozen members
    it will share a corridor with, so two runs that head for the same local
    destination on the same carrier can arrive at coordinates a whole bundle
    apart.  Packing is the mirror of the laning
    :func:`_settle_shared_trunk_channels` performs: laning states the separation
    two lanes need at least, this states the separation one bundle holds at most,
    and both read it from ``cotravelling_lane_clearance``.

    Frozen member runs seat first because their geometry is settled before the
    plans reach here, so the bundle they already describe is the reference the
    plans pack onto rather than something to be moved.  On a compiled round a
    granted trunk's bundle relation already seats it here, so this is a no-op
    for it; a move this makes on a granted trunk anyway fails the settlement
    guard.  Packing onto an already-seated trunk has no typed counterpart.
    """
    step = graph_offset_step(graph)
    settled = list(plans)
    seated = list(member_runs)
    for plan_rank, plan in enumerate(settled):
        run = _trunk_corridor_run(plan, graph)
        if run is None:
            continue
        coordinate = _packed_lane(run, seated, step)
        if coordinate is not None:
            settled[plan_rank] = _move_trunk_axis(plan, coordinate)
            moved = _trunk_corridor_run(settled[plan_rank], graph)
            assert moved is not None
            run = moved
        seated.append(run)
    return tuple(settled)


def _crossing_minimal_lane(
    plan: ConvergencePlan,
    run: _CotravellingRun,
    neighbours: tuple[_CotravellingRun, ...],
    clearance: float,
) -> float | None:
    """Nearest lane with the fewest crossings against adjacent fixed runs."""
    axis = plan.trunk_axis
    assert axis is not None
    toward = (
        axis.source_flank_coordinate + axis.target_flank_coordinate
    ) / 2.0 - run.coordinate
    candidates = _clear_lane_candidates(
        tuple(neighbour.coordinate for neighbour in neighbours), clearance
    )

    def crossing_count(candidate: float) -> int:
        return sum(
            _orthogonal_segments_cross(moving, fixed)
            for moving in _plan_segments(plan, candidate)
            for neighbour in neighbours
            for fixed in neighbour.segments
        )

    return min(
        candidates,
        key=lambda candidate: (
            crossing_count(candidate),
            abs(candidate - run.coordinate),
            -toward * candidate,
            candidate,
        ),
        default=None,
    )


def _separate_distinct_cotravelling_trunks(
    plans: tuple[ConvergencePlan, ...],
    graph: MetroGraph,
    member_runs: tuple[_CotravellingRun, ...],
) -> tuple[ConvergencePlan, ...]:
    """Greedily seat distinct-line trunks by local proper-crossing count.

    On a compiled round a granted trunk's forbidden intervals already clear
    every co-travelling distinct-line member run and turn-off leg, so this is a
    no-op for it; a move this makes on a granted trunk anyway fails the
    settlement guard.  Separation from an already-seated trunk has no typed
    counterpart.
    """
    step = graph_offset_step(graph)
    settled = list(plans)
    seated = list(member_runs)
    for plan_rank, plan in enumerate(settled):
        run = _trunk_corridor_run(plan, graph)
        if run is None:
            continue
        neighbours = tuple(
            item
            for item in seated
            if item.direction is run.direction
            and item.line_ids != run.line_ids
            and spans_share_corridor(run.lo, run.hi, item.lo, item.hi)
        )
        obstacles = tuple(
            item
            for item in neighbours
            if abs(item.coordinate - run.coordinate) < step - COORD_TOLERANCE
        )
        if obstacles:
            coordinate = _crossing_minimal_lane(plan, run, neighbours, step)
            assert coordinate is not None
            settled[plan_rank] = _move_trunk_axis(plan, coordinate)
            moved = _trunk_corridor_run(settled[plan_rank], graph)
            assert moved is not None
            run = moved
        seated.append(run)
    return tuple(settled)


def _settle_shared_opening_pivots(
    plans: tuple[ConvergencePlan, ...], graph: MetroGraph
) -> tuple[ConvergencePlan, ...]:
    groups: defaultdict[tuple[str, tuple[str, ...], Direction], list[int]] = (
        defaultdict(list)
    )
    for rank, plan in enumerate(plans):
        axis = plan.trunk_axis
        if axis is None:
            continue
        source = next(
            (
                landing.source_junction_id
                for landing in plan.landings
                if landing.member_id == plan.primary_trunk_member_id
            ),
            None,
        )
        if source is None:
            continue
        groups[(source, plan.line_ids, _trunk_run_travel_direction(axis, 1))].append(
            rank
        )

    settled = list(plans)
    for (source_id, _lines, _direction), ranks in groups.items():
        if len(ranks) < 2:
            continue
        columns: list[float] = []
        for rank in ranks:
            axis = settled[rank].trunk_axis
            assert axis is not None
            columns.append(_trunk_segments(axis)[1][0][0])
        reference = merge_fanout_pivot_reference(
            columns, graph.stations[source_id].x, COORD_TOLERANCE
        )
        if reference is None:
            continue
        for rank in ranks:
            settled[rank] = _move_trunk_flank(settled[rank], 1, reference)
    return tuple(settled)


def _settle_shared_source_openings(
    plans: tuple[ConvergencePlan, ...], curve_radius: float
) -> tuple[ConvergencePlan, ...]:
    """Fuse same-line opening descents that leave one source junction."""
    primary_flanks: defaultdict[tuple[str, str], list[float]] = defaultdict(list)
    for plan in plans:
        axis = plan.trunk_axis
        if axis is None or axis.axis is not DemandAxis.X:
            continue
        primary = next(
            (
                ownership
                for ownership in plan.endpoint_ownership
                if ownership.member_id == plan.primary_trunk_member_id
            ),
            None,
        )
        if primary is None:
            continue
        primary_flanks[(primary.edge.source, primary.edge.line_id)].append(
            _trunk_segments(axis)[1][0][0]
        )

    settled: list[ConvergencePlan] = []
    for plan in plans:
        landings = list(plan.landings)
        for rank, landing in enumerate(landings):
            if (
                landing.approach_axis is not DemandAxis.X
                or landing.opening_turn_coordinate is None
                or landing.opening_turn_segment is None
            ):
                continue
            references = set(
                primary_flanks.get(
                    (landing.source_junction_id, landing.edge.line_id), ()
                )
            )
            references.discard(landing.opening_turn_coordinate)
            if len(references) != 1:
                continue
            coordinate = next(iter(references))
            reseated = _reseat_landing_opening(landing, coordinate, curve_radius)
            if reseated is not None:
                landings[rank] = reseated
        settled.append(replace(plan, landings=tuple(landings)))
    return tuple(settled)


def _settle_opposing_landing_channels(
    plans: tuple[ConvergencePlan, ...],
    graph: MetroGraph,
    exit_turn_plans: tuple[ExitTurnPlan, ...],
    curve_radius: float,
) -> tuple[ConvergencePlan, ...]:
    """Lane counter-running landing approaches before either route is emitted.

    Every run a landing crosses its channel on is laned, on whichever axis
    carries it, including a perpendicular approach whose runway states the
    crossing row in place of an opening turn.
    """
    fixed_members = {
        assignment.member_id
        for exit_plan in exit_turn_plans
        for assignment in exit_plan.assignments
        if assignment.axis_id is not None
    }
    clearance = cotravelling_lane_clearance(
        same_line=True, counter_running=True, curve_radius=curve_radius
    )
    ordered = sorted(
        (
            (plan_rank, landing_rank, landing)
            for plan_rank, plan in enumerate(plans)
            for landing_rank, landing in enumerate(plan.landings)
            if _landing_cross_segment(landing, graph) is not None
        ),
        key=lambda item: (item[2].member_id not in fixed_members, item[0], item[1]),
    )
    settled = list(plans)
    resident: list[tuple[int, int]] = []
    for plan_rank, landing_rank, _seed in ordered:
        landing = settled[plan_rank].landings[landing_rank]
        if landing.member_id not in fixed_members:
            for obstacle_plan_rank, obstacle_landing_rank in resident:
                # Residents are named by where they sit rather than carried as
                # snapshots: laning one landing re-seats every landing of its
                # plan standing on the flank it moved, so a channel is only
                # whichever one that landing holds when it is read.
                obstacle = settled[obstacle_plan_rank].landings[obstacle_landing_rank]
                obstacle_segment = _landing_cross_segment(obstacle, graph)
                landing = settled[plan_rank].landings[landing_rank]
                landing_segment = _landing_cross_segment(landing, graph)
                if (
                    obstacle_segment is None
                    or landing_segment is None
                    or obstacle.edge.line_id != landing.edge.line_id
                    or _direction(*obstacle_segment) is _direction(*landing_segment)
                ):
                    continue
                if not _parallel_segments_conflict(
                    landing_segment, obstacle_segment, clearance
                ):
                    continue
                along = landing.approach_axis.point_index
                candidate = (
                    obstacle_segment[0][along]
                    + landing.approach_direction.sign * clearance
                )
                reseated = _reseat_landing_cross(landing, candidate, curve_radius)
                if reseated is None:
                    continue
                plan = settled[plan_rank]
                # The trunk's own flank turns onto the lane the landing just
                # took, so it follows only where it is measured on that axis.
                if (
                    landing.member_id == plan.primary_trunk_member_id
                    and plan.trunk_axis is not None
                    and plan.trunk_axis.axis is landing.approach_axis
                ):
                    original_continuations = plan.outgoing_continuations
                    plan = _move_trunk_flank(plan, 1, candidate)
                    plan = replace(
                        plan,
                        outgoing_continuations=tuple(
                            replace(
                                moved,
                                covered_by_member_id=plan.primary_trunk_member_id,
                            )
                            if moved.start_point != original.start_point
                            else moved
                            for original, moved in zip(
                                original_continuations,
                                plan.outgoing_continuations,
                                strict=True,
                            )
                        ),
                    )
                    landing = plan.landings[landing_rank]
                landing = replace(
                    landing,
                    minimum_runway=reseated.minimum_runway,
                    opening_turn_coordinate=reseated.opening_turn_coordinate,
                    opening_turn_segment=reseated.opening_turn_segment,
                )
                landings = list(plan.landings)
                landings[landing_rank] = landing
                settled[plan_rank] = replace(plan, landings=tuple(landings))
        if (
            _landing_cross_segment(settled[plan_rank].landings[landing_rank], graph)
            is not None
        ):
            resident.append((plan_rank, landing_rank))
    return tuple(settled)


def _lane_trunk_runs(
    settled: list[ConvergencePlan], clearance: float
) -> list[ConvergencePlan]:
    """Give each central run its own lane across the channel it travels."""
    seated: list[tuple[tuple[str, ...], ConvergenceTrunkAxis]] = []
    for plan_rank, plan in enumerate(settled):
        axis = plan.trunk_axis
        if axis is None:
            continue
        obstacles = tuple(
            other
            for other_lines, other in seated
            if other_lines == plan.line_ids
            and other.axis is axis.axis
            and other.direction is not axis.direction
            and _parallel_segments_conflict(
                _trunk_segments(other)[0], _trunk_segments(axis)[0], clearance
            )
        )
        if obstacles:
            # The flanks are the turns this trunk already commits to, so the side
            # they lead is the side a lane can widen into.
            toward = (
                axis.source_flank_coordinate + axis.target_flank_coordinate
            ) / 2.0 - axis.coordinate
            coordinate = _nearest_lane(
                axis.coordinate,
                tuple(item.coordinate for item in obstacles),
                clearance,
                1.0 if toward >= 0.0 else -1.0,
            )
            if coordinate is not None:
                settled[plan_rank] = _move_trunk_axis(settled[plan_rank], coordinate)
                moved = settled[plan_rank].trunk_axis
                assert moved is not None
                axis = moved
        seated.append((plan.line_ids, axis))
    return settled


@dataclass(frozen=True, slots=True)
class _SeatedFlank:
    """One flank already laned, and the plan that re-seats it if it gives way."""

    line_ids: tuple[str, ...]
    segment: _Segment
    direction: Direction
    plan_rank: int
    flank_rank: int


def _flank_endpoint(axis: ConvergenceTrunkAxis, flank_rank: int) -> float | None:
    """The coordinate *axis*'s flank at *flank_rank* turns onto."""
    return (
        axis.source_endpoint_coordinate
        if flank_rank == 1
        else axis.target_endpoint_coordinate
    )


def _counter_running_flank_lane(
    axis: ConvergenceTrunkAxis,
    flank_rank: int,
    obstacle_columns: tuple[float, ...],
    clearance: float,
    curve_radius: float,
) -> float | None:
    """The nearest lane clear of *obstacle_columns* one flank can turn onto.

    A flank turns off its endpoint, so a lane it cannot leave a full turn radius
    to that endpoint from is a lane it cannot draw.
    """
    endpoint = _flank_endpoint(axis, flank_rank)
    if endpoint is None:
        return None
    lateral = axis.axis.point_index
    column = _trunk_segments(axis)[flank_rank][0][lateral]
    toward = 1.0 if endpoint > column else -1.0
    return _nearest_lane(
        column,
        obstacle_columns,
        clearance,
        toward,
        lambda candidate: (endpoint - candidate) * toward >= curve_radius,
    )


def _lane_trunk_flanks(
    settled: list[ConvergencePlan], clearance: float, curve_radius: float
) -> list[ConvergencePlan]:
    """Give each flank its own lane across the channel it turns out into."""
    seated: list[_SeatedFlank] = []
    for plan_rank, plan in enumerate(settled):
        # A bound rather than a snapshot: a resident this plan's own give-way
        # moves has to be compared at the column it now holds.
        resident_count = len(seated)
        if plan.trunk_axis is None:
            continue
        for flank_rank in (1, 3):
            # A flank move re-seats the whole plan, so each is read off the plan
            # as it stands after the last one.
            axis = settled[plan_rank].trunk_axis
            assert axis is not None
            flank = _trunk_segments(axis)[flank_rank]
            direction = _trunk_run_travel_direction(axis, flank_rank)
            lateral = axis.axis.point_index
            obstacles = tuple(
                (seat, other)
                for seat, other in enumerate(seated[:resident_count])
                if other.line_ids == plan.line_ids
                and other.direction is not direction
                and _parallel_segments_conflict(other.segment, flank, clearance)
            )
            if not obstacles:
                continue
            coordinate = _counter_running_flank_lane(
                axis,
                flank_rank,
                tuple(other.segment[0][lateral] for _seat, other in obstacles),
                clearance,
                curve_radius,
            )
            if coordinate is not None:
                settled[plan_rank] = _move_trunk_flank(
                    settled[plan_rank], flank_rank, coordinate
                )
                continue
            # The channel is the pair's to settle, not the arrival's.
            _give_way_to(
                settled, seated, obstacles, flank[0][lateral], clearance, curve_radius
            )
        axis = settled[plan_rank].trunk_axis
        assert axis is not None
        seated.extend(
            _SeatedFlank(
                plan.line_ids,
                _trunk_segments(axis)[flank_rank],
                _trunk_run_travel_direction(axis, flank_rank),
                plan_rank,
                flank_rank,
            )
            for flank_rank in (1, 3)
        )
    return settled


def _crowding_flank_columns(
    seated: list[_SeatedFlank], seat: int, mover: _SeatedFlank, lateral: int
) -> tuple[float, ...]:
    """The columns every other seated flank *mover* would crowd on its channel.

    A flank stepping aside keeps its extent and changes only its column, so the
    flanks it has to stay clear of are those sharing its channel whichever lane
    it ends on: the same lines, running against it, over a stretch of the same
    run.  Columns are read live from *seated*, which is a bound rather than a
    snapshot, so each resident is avoided at the column it currently holds.
    """
    return tuple(
        other.segment[0][lateral]
        for index, other in enumerate(seated)
        if index != seat
        and other.line_ids == mover.line_ids
        and other.direction is not mover.direction
        and _parallel_run_separation(other.segment, mover.segment) is not None
    )


def _give_way_to(
    settled: list[ConvergencePlan],
    seated: list[_SeatedFlank],
    obstacles: tuple[tuple[int, _SeatedFlank], ...],
    column: float,
    clearance: float,
    curve_radius: float,
) -> None:
    """Move each resident in *obstacles* one clearance clear of *column*.

    Each obstacle arrives with the seat it occupies, so a resident re-seated
    here is written back where it actually stands, and the lane it gives way to
    clears the flanks already standing on its channel as well as the arrival it
    is making room for.
    """
    for seat, obstacle in obstacles:
        axis = settled[obstacle.plan_rank].trunk_axis
        if axis is None:
            continue
        lane = _counter_running_flank_lane(
            axis,
            obstacle.flank_rank,
            (
                column,
                *_crowding_flank_columns(seated, seat, obstacle, axis.axis.point_index),
            ),
            clearance,
            curve_radius,
        )
        if lane is None:
            continue
        settled[obstacle.plan_rank] = _move_trunk_flank(
            settled[obstacle.plan_rank], obstacle.flank_rank, lane
        )
        moved = settled[obstacle.plan_rank].trunk_axis
        assert moved is not None
        seated[seat] = replace(
            obstacle, segment=_trunk_segments(moved)[obstacle.flank_rank]
        )


def _forked_flank(
    landing: ConvergenceLanding, trunk_plan: ConvergencePlan, flank_rank: int
) -> bool:
    """Whether a landing leg and a trunk flank are two arms off one fork.

    A trunk's source flank stands on the column its primary member descends, so a
    landing leaving that same junction is a sibling arm of the same fan-out: the
    two draw one stroke down to the depth where they part.
    """
    if flank_rank != 1:
        return False
    fork = next(
        (
            item.source_junction_id
            for item in trunk_plan.landings
            if item.member_id == trunk_plan.primary_trunk_member_id
            and item.opening_turn_coordinate is not None
        ),
        None,
    )
    if fork is None:
        fork = next(
            (
                ownership.edge.source
                for ownership in trunk_plan.endpoint_ownership
                if ownership.member_id == trunk_plan.primary_trunk_member_id
            ),
            None,
        )
    return fork is not None and landing.source_junction_id == fork


def _shared_source_bundle_stroke(
    landing_plan: ConvergencePlan,
    landing: ConvergenceLanding,
    trunk_plan: ConvergencePlan,
    flank_rank: int,
    landing_segment: _Segment,
    flank: _Segment,
) -> bool:
    """Whether two convergences deliberately share one complete source stroke."""
    landing_sources = frozenset(
        item.source_junction_id for item in landing_plan.landings
    )
    trunk_sources = frozenset(item.source_junction_id for item in trunk_plan.landings)
    return (
        flank_rank == 1
        and len(landing_sources) > 1
        and landing_sources == trunk_sources
        and landing.source_junction_id in trunk_sources
        and _segments_coincide(landing_segment, flank)
    )


def _shared_chained_source_stroke(
    landing_plan: ConvergencePlan,
    landing: ConvergenceLanding,
    trunk_plan: ConvergencePlan,
    flank_rank: int,
    landing_segment: _Segment,
    flank: _Segment,
) -> bool:
    """Whether chained convergences describe one source carrier twice.

    A source junction can feed more than one downstream convergence in the
    same route system.  Once same-line settlement seats their exact collinear
    legs together, those legs are one physical carrier even when the two
    convergence groups have different complete source sets.
    """
    return (
        flank_rank == 1
        and landing_plan.system_id == trunk_plan.system_id
        and landing.source_junction_id
        in {item.source_junction_id for item in trunk_plan.landings}
        and _segments_coincide(landing_segment, flank)
    )


def _flank_settled_column(
    *,
    forked: bool,
    flank_coordinate: float,
    landing_coordinate: float,
    endpoint: float,
    clearance: float,
    curve_radius: float,
) -> float | None:
    """The column a trunk flank settles on against one crowding landing leg.

    A flank descending from the fork the landing leaves is one stroke with it, so
    it fuses onto the landing's column: separating two arms of one line off one
    fork would draw the fork twice.  Any other crowding pair is two bundles, so
    the flank steps one clearance clear of the landing on the side its endpoint
    lies.  Either way the flank keeps its endpoint on that side with a full radius
    of runway, which is exactly the corner it turns on to reach it.
    """
    toward_endpoint = 1.0 if endpoint > flank_coordinate else -1.0
    if forked:
        if abs(flank_coordinate - landing_coordinate) <= COORD_TOLERANCE:
            return None
        coordinate = landing_coordinate
    else:
        if abs(endpoint - flank_coordinate) <= clearance:
            return None
        coordinate = landing_coordinate + toward_endpoint * clearance
    reach = (endpoint - coordinate) * toward_endpoint
    return None if reach < curve_radius else coordinate


def _landing_gives_way_to_flank(
    landing: ConvergenceLanding,
    *,
    forked: bool,
    flank_coordinate: float,
    endpoint: float,
    clearance: float,
    curve_radius: float,
) -> ConvergenceLanding | None:
    """Re-seat *landing* against a flank that cannot step clear of it.

    A flank descending from the fork the landing leaves draws one stroke with
    it, so the landing joins the flank's column.  Any other pair is two bundles
    and the landing steps one clearance off, preferring the side away from the
    flank's endpoint so the flank keeps the runway it could not otherwise find.
    ``None`` where no seat leaves the landing's own corner its radius.
    """
    if forked:
        return _reseat_landing_cross(landing, flank_coordinate, curve_radius)
    toward_endpoint = 1.0 if endpoint > flank_coordinate else -1.0
    return next(
        (
            reseated
            for side in (-toward_endpoint, toward_endpoint)
            if (
                reseated := _reseat_landing_cross(
                    landing, flank_coordinate + side * clearance, curve_radius
                )
            )
            is not None
        ),
        None,
    )


def _with_landing(
    plan: ConvergencePlan, landing_rank: int, landing: ConvergenceLanding
) -> ConvergencePlan:
    """*plan* with the landing at *landing_rank* replaced."""
    landings = list(plan.landings)
    landings[landing_rank] = landing
    return replace(plan, landings=tuple(landings))


def _settle_landing_against_flank(
    settled: list[ConvergencePlan],
    landing_plan: ConvergencePlan,
    landing_plan_rank: int,
    landing_rank: int,
    plan_rank: int,
    flank_rank: int,
    graph: MetroGraph,
    clearance: float,
    curve_radius: float,
) -> bool:
    """Lane one landing clear of one trunk flank, writing back into *settled*.

    Both runs of the pair are read back from *settled*, so a flank or landing an
    earlier call re-seats is compared where it stands rather than where it was
    found.  ``False`` reports that the landing draws no cross run, or the trunk
    carries no axis, so no flank of that trunk can conflict with this landing.
    """
    trunk_plan = settled[plan_rank]
    axis = trunk_plan.trunk_axis
    landing = settled[landing_plan_rank].landings[landing_rank]
    landing_segment = _landing_cross_segment(landing, graph)
    if landing_segment is None or axis is None:
        return False
    landing_direction = _direction(*landing_segment)
    landing_horizontal = (
        abs(landing_segment[0][1] - landing_segment[1][1]) <= COORD_TOLERANCE
    )
    landing_coordinate = (
        landing_segment[0][1] if landing_horizontal else landing_segment[0][0]
    )
    flank = _trunk_segments(axis)[flank_rank]
    if (
        landing.edge.line_id not in trunk_plan.line_ids
        or landing_direction is _trunk_run_travel_direction(axis, flank_rank)
        or not _parallel_segments_conflict(landing_segment, flank, curve_radius)
        or _shared_source_bundle_stroke(
            landing_plan,
            landing,
            trunk_plan,
            flank_rank,
            landing_segment,
            flank,
        )
    ):
        return True
    flank_coordinate = flank[0][1] if landing_horizontal else flank[0][0]
    endpoint = _flank_endpoint(axis, flank_rank)
    if endpoint is None:
        return True
    forked = _forked_flank(landing, trunk_plan, flank_rank)
    coordinate = _flank_settled_column(
        forked=forked,
        flank_coordinate=flank_coordinate,
        landing_coordinate=landing_coordinate,
        endpoint=endpoint,
        clearance=clearance,
        curve_radius=curve_radius,
    )
    if coordinate is None:
        reseated = (
            None
            if landing.member_id == landing_plan.primary_trunk_member_id
            else _landing_gives_way_to_flank(
                landing,
                forked=forked,
                flank_coordinate=flank_coordinate,
                endpoint=endpoint,
                clearance=clearance,
                curve_radius=curve_radius,
            )
        )
        if reseated is not None:
            settled[landing_plan_rank] = _with_landing(
                settled[landing_plan_rank], landing_rank, reseated
            )
        return True
    settled[plan_rank] = _move_trunk_flank(trunk_plan, flank_rank, coordinate)
    return True


def _settle_landing_trunk_flanks(
    plans: tuple[ConvergencePlan, ...], graph: MetroGraph, curve_radius: float
) -> tuple[ConvergencePlan, ...]:
    settled = list(plans)
    plan_rank_by_id = {plan.id: rank for rank, plan in enumerate(plans)}
    clearance = cotravelling_lane_clearance(
        same_line=True, counter_running=True, curve_radius=curve_radius
    )
    for landing_plan in plans:
        landing_plan_rank = plan_rank_by_id[landing_plan.id]
        for landing_rank in range(len(landing_plan.landings)):
            for plan_rank in range(len(settled)):
                if settled[plan_rank].id == landing_plan.id:
                    continue
                for flank_rank in (1, 3):
                    if not _settle_landing_against_flank(
                        settled,
                        landing_plan,
                        landing_plan_rank,
                        landing_rank,
                        plan_rank,
                        flank_rank,
                        graph,
                        clearance,
                        curve_radius,
                    ):
                        break
    return tuple(settled)


@dataclass(frozen=True)
class _PlanGapChannel:
    """One vertical leg a convergence plan pins inside an inter-column gap.

    ``flank_rank`` names the trunk flank whose column carries the leg, so a
    settling move knows which :func:`_move_trunk_flank` call re-seats the whole
    stack standing on it; ``None`` marks a leg on a column no flank owns, which
    only ever acts as an obstacle. ``line_ids`` and ``claimant_member_ids``
    describe this physical leg, not the wider convergence plan.
    """

    flank_rank: int | None
    coordinate: float
    y_lo: float
    y_hi: float
    down: bool
    gap: tuple[int, int | None]
    line_ids: frozenset[str]
    claimant_member_ids: frozenset[EmissionMemberId]
    source_junction_ids: frozenset[str]
    connector_ids: frozenset[str]
    system_id: RouteSystemId
    continuation_endpoint_ids: frozenset[str]
    member_geometry_owned: bool

    def __post_init__(self) -> None:
        if not (
            self.claimant_member_ids and self.source_junction_ids and self.connector_ids
        ):
            raise ValueError("planned gap channel requires complete carrier provenance")


def _plan_gap_channels(
    plan: ConvergencePlan,
    graph: MetroGraph,
    lookup: GapLookupGeometry,
) -> tuple[_PlanGapChannel, ...]:
    """Every vertical leg *plan* seats inside an inter-column gap.

    A plan pins two families of vertical geometry: the flanks its trunk turns
    onto at each end, and the opening turn each landing descends (or climbs)
    before it meets the trunk.  Both are frozen before the post-routing gap
    passes run, so they are the plan's whole footprint in a gap.
    """
    axis = plan.trunk_axis
    if axis is None or axis.axis is not DemandAxis.X:
        return ()
    trunk = _trunk_segments(axis)
    ownership_by_member = {
        ownership.member_id: ownership.edge for ownership in plan.endpoint_ownership
    }
    connector_ids_by_member = {
        ownership.member_id: frozenset(ownership.connector_ids)
        for ownership in plan.endpoint_ownership
    }
    connector_ids_by_line = {
        line_id: frozenset(
            connector_id
            for ownership in plan.endpoint_ownership
            if ownership.edge.line_id == line_id
            for connector_id in ownership.connector_ids
        )
        for line_id in plan.line_ids
    }
    continuation_endpoints = frozenset(
        (
            *(landing.source_junction_id for landing in plan.landings),
            *(continuation.edge.target for continuation in plan.outgoing_continuations),
        )
    )
    primary_edge = (
        ownership_by_member.get(plan.primary_trunk_member_id)
        if plan.primary_trunk_member_id is not None
        else None
    )
    spans: list[
        tuple[
            int | None,
            float,
            float,
            float,
            frozenset[str],
            frozenset[EmissionMemberId],
            frozenset[str],
            frozenset[str],
        ]
    ] = []
    flank_columns: dict[int, tuple[float, frozenset[str], _Segment]] = {}
    for flank_rank in (1, 3):
        (start_x, start_y), (end_x, end_y) = _trunk_run_in_travel_order(
            axis, flank_rank
        )
        if (
            abs(end_x - start_x) > COORD_TOLERANCE
            or abs(end_y - start_y) <= COORD_TOLERANCE
        ):
            continue
        flank_sources = (
            frozenset({primary_edge.source})
            if primary_edge is not None
            else frozenset()
        )
        flank_columns[flank_rank] = (start_x, flank_sources, trunk[flank_rank])
        if primary_edge is not None and plan.primary_trunk_member_id is not None:
            spans.append(
                (
                    flank_rank,
                    start_x,
                    start_y,
                    end_y,
                    frozenset({primary_edge.line_id}),
                    frozenset({plan.primary_trunk_member_id}),
                    frozenset({primary_edge.source}),
                    connector_ids_by_line[primary_edge.line_id],
                )
            )
    for landing in plan.landings:
        segment = landing.opening_turn_segment
        if segment is None:
            continue
        (start_x, start_y), (_end_x, end_y) = segment
        carrier = next(
            (
                rank
                for rank, (column, sources, segment) in flank_columns.items()
                if abs(column - start_x) <= COORD_TOLERANCE
                and (
                    point_to_polyline_distance(landing.join_point, segment)
                    <= COORD_TOLERANCE
                    or not sources
                    or landing.source_junction_id in sources
                )
            ),
            None,
        )
        spans.append(
            (
                carrier,
                start_x,
                start_y,
                end_y,
                frozenset({landing.edge.line_id}),
                frozenset({landing.member_id}),
                frozenset({landing.source_junction_id}),
                connector_ids_by_member[landing.member_id],
            )
        )
    channels: list[_PlanGapChannel] = []
    for (
        carrier_rank,
        x,
        start_y,
        end_y,
        line_ids,
        claimant_member_ids,
        source_junction_ids,
        connector_ids,
    ) in spans:
        y_lo, y_hi = sorted((start_y, end_y))
        gap = gap_lo_for_x(graph, x, y_lo, y_hi, lookup=lookup)
        if gap is None:
            continue
        channels.append(
            _PlanGapChannel(
                carrier_rank,
                x,
                y_lo,
                y_hi,
                end_y > start_y,
                gap,
                line_ids,
                claimant_member_ids,
                source_junction_ids,
                connector_ids,
                plan.system_id,
                continuation_endpoints,
                False,
            )
        )
    return tuple(channels)


def _gap_channels_crowd(
    first: _PlanGapChannel, second: _PlanGapChannel, pitch: float
) -> bool:
    """Whether two distinct-line legs are too close in one corridor.

    ``same_line=False`` is sound because the caller filters an obstacle sharing
    any of the leg's lines before asking (:func:`_settle_opposing_gap_flanks`),
    so every pair reaching here carries distinct lines.  Same-direction legs
    crowd only below *pitch*, the lane pitch the lane plan deals the map at.
    """
    if first.line_ids & second.line_ids:
        return False
    clearance = (
        cotravelling_lane_clearance(
            same_line=False, counter_running=True, curve_radius=active_curve_radius()
        )
        if first.down is not second.down
        else pitch
    )
    return (
        first.gap == second.gap
        and spans_share_corridor(first.y_lo, first.y_hi, second.y_lo, second.y_hi)
        and abs(first.coordinate - second.coordinate) < clearance - COORD_TOLERANCE_FINE
    )


def _clearance_candidates(
    base_coordinate: float,
    base_down: bool,
    obstacles: Iterable[_PlanGapChannel],
) -> tuple[float, ...]:
    """Columns a leg standing at *base_coordinate* could step to, nearest first.

    Every obstacle offers the two columns one lane clearance either side of it,
    so the first admissible candidate is the smallest move that clears the
    crowding.  ``same_line=False`` matches :func:`_gap_channels_crowd`: a caller
    filters obstacles sharing any of the leg's lines before asking.
    """
    return tuple(
        sorted(
            {
                obstacle.coordinate
                + sign
                * cotravelling_lane_clearance(
                    same_line=False,
                    counter_running=obstacle.down is not base_down,
                    curve_radius=active_curve_radius(),
                )
                for obstacle in obstacles
                for sign in (-1.0, 1.0)
            },
            key=lambda candidate: (abs(candidate - base_coordinate), candidate),
        )
    )


def _inside_usable_gap(gap_edges: tuple[float, float], coordinate: float) -> bool:
    """Whether *coordinate* clears both edges of the gap spanning *gap_edges*."""
    gap_left, gap_right = gap_edges
    return (
        gap_left + EDGE_TO_BUNDLE_CLEARANCE - COORD_TOLERANCE
        <= coordinate
        <= gap_right - EDGE_TO_BUNDLE_CLEARANCE + COORD_TOLERANCE
    )


def _channel_inside_gap(graph: MetroGraph, channel: _PlanGapChannel) -> bool:
    """Whether *channel* sits inside the usable band of the gap it claims."""
    return _inside_usable_gap(
        column_gap_edges(graph, channel.gap[0], channel.gap[0] + 1, row=channel.gap[1]),
        channel.coordinate,
    )


def _member_represented_convergence_lane(
    convergence_channel: _PlanGapChannel,
    member_channel: _PlanGapChannel,
    member_channels: tuple[_PlanGapChannel, ...],
    pitch: float,
) -> bool:
    """Whether frozen member geometry already owns the convergence stroke."""
    return any(
        not _gap_channels_crowd(candidate, member_channel, pitch)
        and min(
            convergence_channel.y_hi,
            member_channel.y_hi,
            candidate.y_hi,
        )
        - max(
            convergence_channel.y_lo,
            member_channel.y_lo,
            candidate.y_lo,
        )
        > COORD_TOLERANCE
        for candidate in member_channels
        if candidate.gap == convergence_channel.gap
        and candidate.line_ids & convergence_channel.line_ids
        and abs(candidate.coordinate - convergence_channel.coordinate)
        <= COORD_TOLERANCE
        and spans_share_corridor(
            candidate.y_lo,
            candidate.y_hi,
            convergence_channel.y_lo,
            convergence_channel.y_hi,
        )
    )


def _flank_lane_coordinate(
    plan: ConvergencePlan,
    flank_rank: int,
    column: float,
    obstacles: tuple[_PlanGapChannel, ...],
    graph: MetroGraph,
    lookup: GapLookupGeometry,
    curve_radius: float,
    pitch: float,
    *,
    carries_coupled_primary: bool = False,
    jointly_feasible: Callable[[float], bool] | None = None,
) -> float | None:
    """Nearest column for *flank_rank* that clears every counter-running obstacle.

    Candidates sit a bundle clearance either side of each obstacle; the chosen
    one keeps the whole stack standing on the flank inside its gap's usable band,
    leaves the flank a full corner runway to its endpoint, and re-seats every leg
    that column carried so nothing is orphaned at the old column.
    """
    axis = plan.trunk_axis
    assert axis is not None
    # Seating the primary trunk member's opening turn carries its whole tail
    # along, so a flank sharing that column would drag the member off the
    # endpoint the plan pins it to. That flank is out of this pass's reach.
    if not carries_coupled_primary and any(
        landing.member_id == plan.primary_trunk_member_id
        and landing.opening_turn_coordinate is not None
        and abs(landing.opening_turn_coordinate - column) <= COORD_TOLERANCE
        for landing in plan.landings
    ):
        return None
    endpoint = (
        axis.source_endpoint_coordinate
        if flank_rank == 1
        else axis.target_endpoint_coordinate
    )
    if endpoint is None or abs(endpoint - column) <= curve_radius:
        return None
    toward_endpoint = 1.0 if endpoint > column else -1.0
    # The trunk keeps every join it already carries, so the flank may not slide
    # back over one: a landing needs its corner's runway along the trunk too.
    trunk_side = [
        point[0]
        for rank, segment in enumerate(_trunk_segments(axis))
        if rank != flank_rank
        for point in segment
    ]
    trunk_side += [
        landing.join_point[0]
        for landing in plan.landings
        if abs(landing.join_point[1] - axis.coordinate) <= COORD_TOLERANCE
    ]

    def feasible(candidate: float) -> bool:
        if (endpoint - candidate) * toward_endpoint <= curve_radius:
            return False
        if any(
            (candidate - other) * toward_endpoint <= curve_radius
            for other in trunk_side
            if (column - other) * toward_endpoint > curve_radius
        ):
            return False
        moved = _move_trunk_flank(plan, flank_rank, candidate)
        seated = _plan_gap_channels(moved, graph, lookup)
        if any(
            abs(channel.coordinate - column) <= COORD_TOLERANCE for channel in seated
        ):
            return False
        for channel in seated:
            if channel.flank_rank != flank_rank:
                continue
            gap_edges = column_gap_edges(
                graph, channel.gap[0], channel.gap[0] + 1, row=channel.gap[1]
            )
            if gap_edges[1] <= gap_edges[0] or not _inside_usable_gap(
                gap_edges, channel.coordinate
            ):
                return False
            if any(
                _gap_channels_crowd(channel, obstacle, pitch) for obstacle in obstacles
            ):
                return False
        return jointly_feasible is None or jointly_feasible(candidate)

    flank_down = next(
        channel.down
        for channel in _plan_gap_channels(plan, graph, lookup)
        if channel.flank_rank == flank_rank
        and abs(channel.coordinate - column) <= COORD_TOLERANCE
    )
    candidates = _clearance_candidates(column, flank_down, obstacles)
    return next((candidate for candidate in candidates if feasible(candidate)), None)


def _exit_owned_flanks(
    plans: tuple[ConvergencePlan, ...],
    exit_turn_plans: tuple[ExitTurnPlan, ...],
) -> frozenset[tuple[ConvergencePlanId, int]]:
    axes_by_member: dict[EmissionMemberId, float] = {}
    for exit_plan in exit_turn_plans:
        axes = {axis.id: axis for axis in exit_plan.axes}
        axes_by_member.update(
            {
                assignment.member_id: axes[assignment.axis_id].coordinate
                for assignment in exit_plan.assignments
                if assignment.axis_id is not None
            }
        )
    owned: set[tuple[ConvergencePlanId, int]] = set()
    for plan in plans:
        axis = plan.trunk_axis
        if axis is None:
            continue
        segments = _trunk_segments(axis)
        for landing in plan.landings:
            coordinate = axes_by_member.get(landing.member_id)
            if coordinate is None:
                continue
            for flank_rank in (1, 3):
                flank = segments[flank_rank]
                lateral = axis.axis.point_index
                if abs(flank[0][lateral] - coordinate) <= COORD_TOLERANCE:
                    owned.add((plan.id, flank_rank))
    return frozenset(owned)


def _fixed_exit_axis_channels(
    exit_turn_plans: tuple[ExitTurnPlan, ...],
) -> frozenset[tuple[EmissionMemberId, float]]:
    """Member coordinates fixed to structural exit-turn anchors."""
    return frozenset(
        (assignment.member_id, axis.coordinate)
        for exit_plan in exit_turn_plans
        for axis in exit_plan.axes
        for assignment in exit_plan.assignments
        if axis.fixed_anchor_id is not None and assignment.axis_id == axis.id
    )


def _settle_reserved_gap_flanks(
    plans: tuple[ConvergencePlan, ...],
    ctx: _RoutingCtx,
) -> tuple[ConvergencePlan, ...]:
    """Seat planned trunk flanks in column bands allocated by the prior ledger.

    The first render pass publishes segment claims and envelope settlement turns
    those claims into concrete bands.  A convergence re-planned for the settled
    render must consume that allocation while its trunk geometry is constructed:
    the generic corridor normalizer deliberately cannot move a segment the plan
    owns after emission.
    """

    settled: list[ConvergencePlan] = []
    for original in plans:
        plan = original
        axis = plan.trunk_axis
        primary = next(
            (
                landing
                for landing in plan.landings
                if landing.member_id == plan.primary_trunk_member_id
            ),
            None,
        )
        if axis is None or axis.axis is not DemandAxis.X or primary is None:
            settled.append(plan)
            continue
        bands = ctx.reserved_bands.claimed_column_bands(
            primary.edge.source, primary.edge.target, primary.edge.line_id
        )
        if not bands:
            settled.append(plan)
            continue
        for flank_rank in (1, 3):
            flank = _trunk_segments(axis)[flank_rank]
            if abs(flank[0][1] - flank[1][1]) <= COORD_TOLERANCE:
                continue
            coordinate = flank[0][0]

            def distance(band: ReservedBand) -> tuple[float, float]:
                if coordinate < band.lo:
                    return band.lo - coordinate, band.lo
                if coordinate > band.hi:
                    return coordinate - band.hi, band.lo
                return 0.0, band.lo

            band = min(bands, key=distance)
            if distance(band)[0] > EDGE_TO_BUNDLE_CLEARANCE + COORD_TOLERANCE:
                continue
            held = band.hold(coordinate)
            if abs(held - coordinate) <= COORD_TOLERANCE:
                continue
            plan = _move_trunk_flank(plan, flank_rank, held)
        settled.append(plan)
    return tuple(settled)


def _settle_opposing_gap_flanks(
    plans: tuple[ConvergencePlan, ...],
    graph: MetroGraph,
    curve_radius: float,
    pitch: float,
    exit_owned_flanks: frozenset[tuple[ConvergencePlanId, int]] = frozenset(),
    fixed_channels: tuple[_PlanGapChannel, ...] = (),
    fixed_exit_channels: frozenset[tuple[EmissionMemberId, float]] = frozenset(),
) -> tuple[ConvergencePlan, ...]:
    """Lane counter-running flank columns that share one inter-column gap.

    Each convergence plan reads its flank column from its own trial route, so two
    systems whose trunks turn into the same gap toward different entry ports both
    land near the middle of it and run opposite ways along one column.  The
    post-routing gap passes cannot lane them apart: a planned flank owns its
    geometry, so those passes treat it as immovable.  The flank column is a plan
    decision, so lane it here -- plans settle in order, and a later plan's flank
    steps to the nearest column giving every earlier leg the bundle clearance.
    """
    if len(plans) < 2 and not fixed_channels:
        return plans
    rank_by_id = {plan.id: rank for rank, plan in enumerate(plans)}
    ordered = tuple(
        sorted(
            plans,
            key=lambda plan: (
                not any((plan.id, rank) in exit_owned_flanks for rank in (1, 3)),
                rank_by_id[plan.id],
            ),
        )
    )
    settled = list(ordered)
    lookup = gap_lookup_geometry(graph)
    # A plan is frozen and every move replaces it with a new one, so its legs
    # are a function of its identity; holding the plan alongside its legs keeps
    # it alive, which is what makes the identity key unique for this pass.
    seats: dict[int, tuple[ConvergencePlan, tuple[_PlanGapChannel, ...]]] = {}

    def channels_of(plan: ConvergencePlan) -> tuple[_PlanGapChannel, ...]:
        seat = seats.get(id(plan))
        if seat is None:
            seat = (plan, _plan_gap_channels(plan, graph, lookup))
            seats[id(plan)] = seat
        return seat[1]

    def resident_channels(current_rank: int) -> list[_PlanGapChannel]:
        """Every leg already fixed, or seated by a plan settling earlier."""
        return [
            *fixed_channels,
            *(
                channel
                for prior_plan in settled[:current_rank]
                for channel in channels_of(prior_plan)
            ),
        ]

    for current_rank, _plan in enumerate(ordered):
        resident = resident_channels(current_rank)
        plan = settled[current_rank]
        if plan.trunk_axis is None or plan.trunk_axis.axis is not DemandAxis.X:
            continue
        channels = channels_of(plan)
        for flank_rank in (1, 3):
            if (plan.id, flank_rank) in exit_owned_flanks:
                continue
            seated = [
                channel for channel in channels if channel.flank_rank == flank_rank
            ]
            obstacles = tuple(
                obstacle
                for obstacle in resident
                if any(not channel.line_ids & obstacle.line_ids for channel in seated)
            )
            if not seated or not any(
                _gap_channels_crowd(channel, obstacle, pitch)
                for channel in seated
                for obstacle in obstacles
            ):
                continue
            coupled_flanks = tuple(
                (candidate_rank, candidate_flank_rank)
                for candidate_rank, candidate_plan in enumerate(settled)
                for candidate_flank_rank in (1, 3)
                if (candidate_plan.id, candidate_flank_rank) not in exit_owned_flanks
                if any(
                    candidate_channel.flank_rank == candidate_flank_rank
                    and candidate_channel.gap == channel.gap
                    and candidate_channel.line_ids & channel.line_ids
                    and abs(candidate_channel.coordinate - channel.coordinate)
                    <= COORD_TOLERANCE
                    and spans_share_corridor(
                        candidate_channel.y_lo,
                        candidate_channel.y_hi,
                        channel.y_lo,
                        channel.y_hi,
                    )
                    for candidate_channel in channels_of(candidate_plan)
                    for channel in seated
                )
            )

            def moved_coupled_flanks(
                candidate_coordinate: float,
            ) -> dict[int, ConvergencePlan]:
                moved_by_rank: dict[int, ConvergencePlan] = {}
                for candidate_rank, candidate_flank_rank in coupled_flanks:
                    candidate_plan = moved_by_rank.get(
                        candidate_rank, settled[candidate_rank]
                    )
                    moved_by_rank[candidate_rank] = _move_trunk_flank(
                        candidate_plan,
                        candidate_flank_rank,
                        candidate_coordinate,
                    )
                return moved_by_rank

            def landing_feasible(candidate_coordinate: float) -> bool:
                moved_by_rank = moved_coupled_flanks(candidate_coordinate)
                candidate = tuple(
                    moved_by_rank.get(rank, item) for rank, item in enumerate(settled)
                )
                return (
                    _landing_trunk_flank_conflict(candidate, graph, curve_radius)
                    is None
                )

            coordinate = _flank_lane_coordinate(
                settled[current_rank],
                flank_rank,
                seated[0].coordinate,
                obstacles,
                graph,
                lookup,
                curve_radius,
                pitch,
                carries_coupled_primary=len(coupled_flanks) > 1,
                jointly_feasible=landing_feasible,
            )
            if coordinate is None and len(coupled_flanks) == 1:
                direct_candidates = _clearance_candidates(
                    seated[0].coordinate, seated[0].down, obstacles
                )
                for candidate_coordinate in direct_candidates:
                    try:
                        moved_by_rank = moved_coupled_flanks(candidate_coordinate)
                    except ValueError:
                        continue
                    coupled_plan = moved_by_rank[current_rank]
                    moved_channels = tuple(
                        channel
                        for channel in channels_of(coupled_plan)
                        if channel.flank_rank == flank_rank
                    )
                    if not moved_channels or any(
                        _gap_channels_crowd(channel, obstacle, pitch)
                        for channel in moved_channels
                        for obstacle in resident
                    ):
                        continue
                    if any(
                        not _channel_inside_gap(graph, channel)
                        for channel in moved_channels
                    ):
                        continue
                    if not landing_feasible(candidate_coordinate):
                        continue
                    coordinate = candidate_coordinate
                    break
            if coordinate is None:
                continue
            moved_by_rank = moved_coupled_flanks(coordinate)
            candidate = tuple(
                moved_by_rank.get(rank, item) for rank, item in enumerate(settled)
            )
            if (
                _landing_trunk_flank_conflict(candidate, graph, curve_radius)
                is not None
            ):
                continue
            for candidate_rank, moved in moved_by_rank.items():
                settled[candidate_rank] = moved
            resident = resident_channels(current_rank)
            channels = channels_of(settled[current_rank])

        for channel in tuple(item for item in channels if item.flank_rank is None):
            if any(
                member_id in channel.claimant_member_ids
                and abs(channel.coordinate - coordinate) <= COORD_TOLERANCE
                for member_id, coordinate in fixed_exit_channels
            ):
                continue
            obstacles = tuple(
                obstacle
                for obstacle in resident
                if not channel.line_ids & obstacle.line_ids
                and _gap_channels_crowd(channel, obstacle, pitch)
            )
            if not obstacles:
                continue
            gap_edges = column_gap_edges(
                graph, channel.gap[0], channel.gap[0] + 1, row=channel.gap[1]
            )
            candidates = _clearance_candidates(
                channel.coordinate, channel.down, obstacles
            )
            for coordinate in candidates:
                if not _inside_usable_gap(gap_edges, coordinate):
                    continue
                moved_plan = _move_landing_opening(
                    settled[current_rank],
                    channel.claimant_member_ids,
                    coordinate,
                    curve_radius,
                )
                if moved_plan is None:
                    continue
                moved_channel = next(
                    (
                        item
                        for item in channels_of(moved_plan)
                        if item.claimant_member_ids == channel.claimant_member_ids
                        and item.gap == channel.gap
                    ),
                    None,
                )
                if moved_channel is None or any(
                    _gap_channels_crowd(moved_channel, obstacle, pitch)
                    for obstacle in resident
                ):
                    continue
                candidate = tuple(
                    moved_plan if rank == current_rank else item
                    for rank, item in enumerate(settled)
                )
                if (
                    _landing_trunk_flank_conflict(candidate, graph, curve_radius)
                    is not None
                ):
                    continue
                settled[current_rank] = moved_plan
                channels = channels_of(moved_plan)
                break
    by_id = {plan.id: plan for plan in settled}
    return tuple(by_id[plan.id] for plan in plans)


def _channels_share_source_carrier(
    first: _PlanGapChannel,
    second: _PlanGapChannel,
) -> bool:
    """Whether same-line channels are arms of one semantic source stroke."""
    if first.system_id != second.system_id:
        return False
    if first.claimant_member_ids & second.claimant_member_ids:
        return True
    if (
        first.source_junction_ids & second.source_junction_ids
        or first.connector_ids == second.connector_ids
    ):
        return True
    if first.member_geometry_owned == second.member_geometry_owned:
        return False
    member, convergence = (
        (first, second) if first.member_geometry_owned else (second, first)
    )
    return bool(
        (member.source_junction_ids | member.continuation_endpoint_ids)
        & convergence.continuation_endpoint_ids
    )


def _planned_member_gap_channels(
    plans: tuple[ConvergencePlan, ...],
    member_geometry: MemberGeometryExecution,
) -> tuple[_PlanGapChannel, ...]:
    owned_edges = frozenset(
        edge for plan in plans for edge in plan.resolved_member_edges
    )
    return tuple(
        _PlanGapChannel(
            None,
            channel.start[0],
            min(channel.start[1], channel.end[1]),
            max(channel.start[1], channel.end[1]),
            channel.direction is Direction.D,
            (channel.gap_lo_col, channel.row),
            frozenset({plan.edge.line_id}),
            frozenset({plan.member_id}),
            frozenset({plan.edge.source}),
            frozenset(plan.connector_ids),
            plan.system_id,
            frozenset({plan.edge.target}),
            True,
        )
        for plan in member_geometry.plans
        if plan.edge not in owned_edges
        for channel in plan.gap_channels
    )


_Segment: TypeAlias = tuple[tuple[float, float], tuple[float, float]]


def _conflict(
    kind: ConvergenceConflictKind,
    first: _Segment,
    second: _Segment,
    line_ids: Iterable[str],
) -> ConvergenceConflict:
    """Record where two runs the planner could not reconcile actually sit."""
    axis = lateral_axis(_direction(*first))
    index = axis.point_index
    return ConvergenceConflict(
        kind,
        axis,
        (first, second),
        abs(first[0][index] - second[0][index]),
        ordered_unique(line_ids),
    )


def _landing_trunk_flank_conflict(
    plans: tuple[ConvergencePlan, ...], graph: MetroGraph, curve_radius: float
) -> ConvergenceConflict | None:
    """A landing leg and a trunk flank of one system crowding a single column.

    Two sibling arms off one fork on one column are a single stroke, which is what
    the planner settles a forked flank onto. Complete convergences over the same
    source set can likewise share an exact source stroke. Chained convergence
    groups in one route system may also describe the same source carrier.
    Other coincident legs are two runs in one place, which is a collision.
    """
    return next(
        (
            _conflict(
                ConvergenceConflictKind.NO_APPROACH_SETTLEMENT_ROOM,
                landing_segment,
                flank,
                (landing.edge.line_id, *trunk_plan.line_ids),
            )
            for (
                landing_plan,
                landing,
                landing_segment,
                trunk_plan,
                rank,
                flank,
            ) in _landing_trunk_flank_candidates(plans, graph, curve_radius)
            if not (
                (
                    _forked_flank(landing, trunk_plan, rank)
                    and _segments_coincide(landing_segment, flank)
                )
                or _shared_source_bundle_stroke(
                    landing_plan,
                    landing,
                    trunk_plan,
                    rank,
                    landing_segment,
                    flank,
                )
                or _shared_chained_source_stroke(
                    landing_plan,
                    landing,
                    trunk_plan,
                    rank,
                    landing_segment,
                    flank,
                )
            )
        ),
        None,
    )


def _landing_trunk_flank_candidates(
    plans: tuple[ConvergencePlan, ...], graph: MetroGraph, curve_radius: float
) -> Iterator[
    tuple[
        ConvergencePlan,
        ConvergenceLanding,
        _Segment,
        ConvergencePlan,
        int,
        _Segment,
    ]
]:
    """Landing/flank pairs close enough to need one ownership decision."""
    for landing_plan in plans:
        for landing in landing_plan.landings:
            landing_segment = _landing_cross_segment(landing, graph)
            if landing_segment is None:
                continue
            for trunk_plan in plans:
                axis = trunk_plan.trunk_axis
                if axis is None or landing_plan.id == trunk_plan.id:
                    continue
                for rank in (1, 3):
                    flank = _trunk_segments(axis)[rank]
                    if (
                        landing.edge.line_id in trunk_plan.line_ids
                        and _direction(*landing_segment)
                        is not _trunk_run_travel_direction(axis, rank)
                        and _parallel_segments_conflict(
                            landing_segment, flank, curve_radius
                        )
                    ):
                        yield (
                            landing_plan,
                            landing,
                            landing_segment,
                            trunk_plan,
                            rank,
                            flank,
                        )


def _landing_trunk_flank_clearance_requirements(
    plans: tuple[ConvergencePlan, ...], graph: MetroGraph, curve_radius: float
) -> tuple[BoundaryClearanceRequirement, ...]:
    """Column widths that would make an unseated landing/flank pair feasible."""
    clearance = cotravelling_lane_clearance(
        same_line=True, counter_running=True, curve_radius=curve_radius
    )
    lookup = gap_lookup_geometry(graph)
    widest: dict[int, BoundaryClearanceRequirement] = {}
    for (
        landing_plan,
        landing,
        landing_segment,
        trunk_plan,
        rank,
        flank,
    ) in _landing_trunk_flank_candidates(plans, graph, curve_radius):
        if _direction(*landing_segment) not in (Direction.U, Direction.D):
            continue
        axis = trunk_plan.trunk_axis
        assert axis is not None
        endpoint = _flank_endpoint(axis, rank)
        if endpoint is None or _shared_source_bundle_stroke(
            landing_plan,
            landing,
            trunk_plan,
            rank,
            landing_segment,
            flank,
        ):
            continue
        landing_coordinate = landing_segment[0][0]
        shortfall = (
            clearance + curve_radius - measured_distance(landing_coordinate, endpoint)
        )
        if shortfall <= SAME_COORD_TOLERANCE:
            continue
        y_lo, y_hi = sorted(
            (
                min(point[1] for point in landing_segment),
                max(point[1] for point in flank),
            )
        )
        gap = gap_lo_for_x(
            graph,
            landing_coordinate,
            y_lo,
            y_hi,
            lookup=lookup,
        )
        if gap is None:
            continue
        lower_col, row = gap
        boundary = lower_col + 1
        negative = [
            section
            for section in graph.sections.values()
            if section.grid_col + section.grid_col_span - 1 == lower_col
            and (
                row is None
                or section.grid_row <= row < section.grid_row + section.grid_row_span
            )
        ]
        positive = [
            section
            for section in graph.sections.values()
            if section.grid_col == boundary
            and (
                row is None
                or section.grid_row <= row < section.grid_row + section.grid_row_span
            )
        ]
        if not negative or not positive:
            continue
        negative_edge = max(section.bbox_x + section.bbox_w for section in negative)
        positive_edge = min(section.bbox_x for section in positive)
        requirement = BoundaryClearanceRequirement(
            SettlementAxis.COLUMN,
            boundary,
            str(landing_plan.system_id),
            measured_distance(negative_edge, positive_edge) + shortfall,
            tuple(
                sorted(
                    section.id
                    for section in negative
                    if measured_distance(section.bbox_x + section.bbox_w, negative_edge)
                    <= COORD_TOLERANCE
                )
            ),
            tuple(
                sorted(
                    section.id
                    for section in positive
                    if measured_distance(section.bbox_x, positive_edge)
                    <= COORD_TOLERANCE
                )
            ),
            f"convergence system {landing_plan.system_id} runway",
        )
        current = widest.get(boundary)
        if current is None or requirement.required > current.required:
            widest[boundary] = requirement
    return tuple(widest[key] for key in sorted(widest))


def _segments_coincide(first: _Segment, second: _Segment) -> bool:
    """Whether two parallel runs stand on one coordinate, hence draw one stroke."""
    index = lateral_axis(_direction(*first)).point_index
    return abs(first[0][index] - second[0][index]) <= COORD_TOLERANCE


def _system_conflict(
    plans: tuple[ConvergencePlan, ...],
    ctx: _RoutingCtx,
) -> ConvergenceConflict | None:
    """Geometry this system's own plans cannot reconcile between themselves.

    Only convergence-owned geometry is in question.  Every other edge of a
    planned route system carries a :class:`RouteMemberGeometryPlan`, which
    ``build_route_system_emission_execution`` requires under
    ``require_member_geometry``: a member with neither owner rejects the whole
    system.  So an edge outside :attr:`ConvergencePlan.resolved_member_edges`
    is member-owned rather than unowned, and its corridor is settled against
    the plans through the fixed member channels rather than contested here.
    """
    complete_pairwise_system = len(plans) == 2
    opening_arms = tuple(
        (plan, landing, ctx.graph.stations[landing.source_junction_id])
        for plan in plans
        if plan.trunk_axis is not None
        for landing in plan.landings
        if landing.opening_turn_coordinate is not None
    )
    for rank, (first_plan, first, first_source) in enumerate(opening_arms):
        assert first_plan.trunk_axis is not None
        assert first.opening_turn_coordinate is not None
        for second_plan, second, second_source in opening_arms[rank + 1 :]:
            assert second_plan.trunk_axis is not None
            assert second.opening_turn_coordinate is not None
            if (
                first_plan.id == second_plan.id
                or first.edge.line_id != second.edge.line_id
                or first.source_junction_id != second.source_junction_id
                or first_plan.trunk_axis.axis is not second_plan.trunk_axis.axis
                or abs(first.opening_turn_coordinate - second.opening_turn_coordinate)
                > COORD_TOLERANCE
            ):
                continue
            if first_plan.trunk_axis.axis is DemandAxis.X:
                first_delta = first_plan.trunk_axis.coordinate - first_source.y
                second_delta = second_plan.trunk_axis.coordinate - second_source.y
            else:
                first_delta = first_plan.trunk_axis.coordinate - first_source.x
                second_delta = second_plan.trunk_axis.coordinate - second_source.x
            lines = (first.edge.line_id, second.edge.line_id)
            if first_delta * second_delta < 0:
                # The arms turn on one coordinate and then open opposite ways,
                # so the shared turn is the geometry that cannot be resolved.
                assert first.opening_turn_segment is not None
                assert second.opening_turn_segment is not None
                return _conflict(
                    ConvergenceConflictKind.OPPOSING_OPENING_CHANNEL,
                    first.opening_turn_segment,
                    second.opening_turn_segment,
                    lines,
                )
            # Arms sharing one opening column and opening the same way are one
            # stroke branching to several destinations.  However far apart their
            # trunks then run, the distance between the destinations is not a
            # disagreement about where the stroke opens.

    opposing_approaches = _opposing_landing_approaches(plans, ctx.graph)
    if opposing_approaches is not None:
        return opposing_approaches

    # Read every run in the frame a member travels it, which is the frame
    # `_lane_trunk_flanks` lanes them in.
    trunks = tuple(
        (
            plan,
            segment,
            rank == 0,
            _trunk_run_travel_direction(plan.trunk_axis, rank),
        )
        for plan in plans
        if plan.trunk_axis is not None
        for rank, segment in enumerate(_trunk_segments(plan.trunk_axis))
        if rank in {0, 1, 3}
    )
    primary_source = {
        plan.id: next(
            ownership.edge.source
            for ownership in plan.endpoint_ownership
            if ownership.member_id == plan.primary_trunk_member_id
        )
        for plan in plans
        if plan.owns_geometry
    }
    for rank, (first_plan, first_segment, first_central, first_direction) in enumerate(
        trunks
    ):
        for second_plan, second_segment, second_central, second_direction in trunks[
            rank + 1 :
        ]:
            if first_plan.id == second_plan.id:
                continue
            if not _parallel_segments_conflict(
                first_segment, second_segment, ctx.curve_radius
            ):
                continue
            shared_channel = _conflict(
                ConvergenceConflictKind.SHARED_TRUNK_CHANNEL,
                first_segment,
                second_segment,
                (*first_plan.line_ids, *second_plan.line_ids),
            )
            same_line = first_plan.line_ids == second_plan.line_ids
            if same_line and first_direction is not second_direction:
                # One line's outward and return legs crowding one channel, which
                # `_settle_shared_trunk_channels` lanes.  Reaching here is a pair
                # that pass could seat no lane for: both runs boxed in by the
                # obstacles either side of them.
                return shared_channel
            if (
                not first_central
                and not second_central
                and first_direction is second_direction
                and first_plan.entry_group_ids != second_plan.entry_group_ids
                and primary_source[first_plan.id] == primary_source[second_plan.id]
                and complete_pairwise_system
                and (
                    # One line's two turns off one source have to become one
                    # stroke, so any daylight between them is the defect.
                    shared_channel.separation > COORD_TOLERANCE
                    if same_line
                    # Distinct lines are lanes of one bundle, so the target is
                    # their pitch rather than coincidence: they conflict when
                    # they stand closer than that, or when one turns across the
                    # other's shared run instead of nesting outside it.
                    else shared_channel.separation
                    < cotravelling_lane_clearance(
                        same_line=False,
                        counter_running=False,
                        curve_radius=ctx.curve_radius,
                    )
                    - COORD_TOLERANCE
                    or _turn_crosses_shared_run(first_segment, second_plan)
                    or _turn_crosses_shared_run(second_segment, first_plan)
                )
            ):
                return shared_channel

    return _landing_trunk_flank_conflict(plans, ctx.graph, ctx.curve_radius)


def _validate_final_convergence_feasibility(
    plans: tuple[ConvergencePlan, ...],
    graph: MetroGraph,
    ctx: _RoutingCtx,
    fixed_channels: tuple[_PlanGapChannel, ...],
    *,
    allow_clearance_requirements: bool = False,
) -> tuple[BoundaryClearanceRequirement, ...]:
    """Reject unresolved geometry after every movable decision is frozen."""
    clearance_requirements: list[BoundaryClearanceRequirement] = []
    plans_by_system: dict[RouteSystemId, list[ConvergencePlan]] = defaultdict(list)
    for plan in plans:
        plans_by_system[plan.system_id].append(plan)
    for system_id, system_plans in plans_by_system.items():
        conflict = _system_conflict(tuple(system_plans), ctx)
        if conflict is not None:
            requirements = (
                _landing_trunk_flank_clearance_requirements(
                    tuple(system_plans), graph, ctx.curve_radius
                )
                if allow_clearance_requirements
                and conflict.kind is ConvergenceConflictKind.NO_APPROACH_SETTLEMENT_ROOM
                else ()
            )
            if requirements:
                clearance_requirements.extend(requirements)
                continue
            raise FinalConvergenceFeasibilityError(
                f"final convergence system {system_id} has unresolved "
                f"{conflict.kind.name.lower().replace('_', '-')} geometry: "
                f"{conflict.measurement}"
            )

    lookup = gap_lookup_geometry(graph)
    plan_channels = tuple(
        (plan, channel)
        for plan in plans
        for channel in _plan_gap_channels(plan, graph, lookup)
    )
    for plan, channel in plan_channels:
        for member_channel in fixed_channels:
            if channel.gap != member_channel.gap or not spans_share_corridor(
                channel.y_lo,
                channel.y_hi,
                member_channel.y_lo,
                member_channel.y_hi,
            ):
                continue
            shared_lines = channel.line_ids & member_channel.line_ids
            if shared_lines:
                separation = abs(channel.coordinate - member_channel.coordinate)
                shared_carrier = _channels_share_source_carrier(channel, member_channel)
                if shared_carrier and separation > COORD_TOLERANCE:
                    joined = ", ".join(sorted(shared_lines))
                    raise FinalConvergenceFeasibilityError(
                        f"final convergence plan {plan.id} has ambiguous "
                        f"same-line member channel for {joined} in gap "
                        f"{channel.gap}"
                    )
                if (
                    not shared_carrier
                    and channel.down is not member_channel.down
                    and separation
                    < cotravelling_lane_clearance(
                        same_line=True,
                        counter_running=True,
                        curve_radius=ctx.curve_radius,
                    )
                    - COORD_TOLERANCE
                ):
                    joined = ", ".join(sorted(shared_lines))
                    raise FinalConvergenceFeasibilityError(
                        f"final convergence plan {plan.id} crowds an opposing "
                        f"same-line member channel for {joined} in gap "
                        f"{channel.gap}"
                    )
                continue
            if _gap_channels_crowd(
                channel, member_channel, ctx.offset_step
            ) and not _member_represented_convergence_lane(
                channel,
                member_channel,
                fixed_channels,
                ctx.offset_step,
            ):
                raise FinalConvergenceFeasibilityError(
                    f"final convergence plan {plan.id} crowds a planned "
                    f"member channel in gap {channel.gap}"
                )
    return tuple(clearance_requirements)


def _resources(
    graph: MetroGraph,
    plans: tuple[ConvergencePlan, ...],
) -> tuple[tuple[SharedReference, ...], tuple[SymbolicDemand, ...]]:
    assert graph.route_topology is not None
    provenance = _plan_provenance(graph, graph.route_topology.connectors)
    references: list[SharedReference] = []
    demands: list[SymbolicDemand] = []
    for plan in plans:
        if not plan.owns_geometry:
            continue
        assert plan.trunk_axis is not None
        span = _plan_span(graph, plan)
        decision_refs = reservation_decision_refs(provenance, plan.connector_ids, span)
        for reference_id, kind in zip(
            plan.shared_reference_ids,
            (SharedReferenceKind.TRUNK, SharedReferenceKind.LANDING_SEQUENCE),
            strict=True,
        ):
            references.append(
                SharedReference(
                    reference_id,
                    plan.system_id,
                    kind,
                    plan.member_ids,
                    CoordinateRegime.LAYOUT_CANVAS,
                    decision_refs,
                )
            )
        demands.extend(
            (
                SymbolicDemand(
                    plan.demand_ids[0],
                    plan.system_id,
                    plan.member_ids,
                    DemandKind.LANES,
                    DemandAxis.Y
                    if plan.trunk_axis.axis is DemandAxis.X
                    else DemandAxis.X,
                    span,
                    len(plan.lane_order),
                    None,
                    None,
                    (plan.shared_reference_ids[0],),
                    (KeepOutClass.SECTION, KeepOutClass.MARKER),
                    decision_refs,
                ),
                SymbolicDemand(
                    plan.demand_ids[1],
                    plan.system_id,
                    tuple(item.member_id for item in plan.landings),
                    DemandKind.RUNWAY,
                    plan.trunk_axis.axis,
                    span,
                    len(plan.landings),
                    max(item.minimum_runway for item in plan.landings),
                    CoordinateRegime.LAYOUT_CANVAS,
                    plan.shared_reference_ids,
                    (KeepOutClass.SECTION, KeepOutClass.MARKER),
                    decision_refs,
                ),
            )
        )
    return tuple(references), tuple(demands)


def _fixed_x_channel_claims(
    plans: tuple[ConvergencePlan, ...],
    edge_order: tuple[ResolvedEdge, ...],
) -> tuple[PlannedConvergenceVerticalChannel, ...]:
    edge_ranks = {edge: rank for rank, edge in enumerate(edge_order)}
    claims: list[PlannedConvergenceVerticalChannel] = []
    for plan in plans:
        if not plan.owns_geometry:
            continue
        assert plan.trunk_axis is not None
        primary = next(
            item
            for item in plan.endpoint_ownership
            if item.member_id == plan.primary_trunk_member_id
        )
        segments = [
            (primary.edge, segment) for segment in _trunk_segments(plan.trunk_axis)
        ]
        segments.extend(
            (landing.edge, landing.opening_turn_segment)
            for landing in plan.landings
            if landing.opening_turn_segment is not None
        )
        segments.extend(
            (continuation.edge, (continuation.start_point, continuation.end_point))
            for continuation in plan.outgoing_continuations
        )
        for segment_rank, (owner_edge, segment) in enumerate(segments):
            start, end = segment
            if (
                owner_edge not in edge_ranks
                or abs(start[0] - end[0]) > COORD_TOLERANCE
                or abs(start[1] - end[1]) <= COORD_TOLERANCE
            ):
                continue
            claims.append(
                PlannedConvergenceVerticalChannel(
                    plan.system_id,
                    owner_edge,
                    owner_edge.source,
                    owner_edge.line_id,
                    edge_ranks[owner_edge],
                    segment_rank,
                    start[0],
                    min(start[1], end[1]),
                    max(start[1], end[1]),
                )
            )
    return tuple(
        sorted(
            claims,
            key=lambda claim: (
                claim.canonical_edge_rank,
                claim.segment_rank,
                claim.owner_edge.source,
                claim.owner_edge.target,
                claim.owner_edge.line_id,
            ),
        )
    )


def _query(
    plans: tuple[ConvergencePlan, ...],
    edge_order: tuple[ResolvedEdge, ...],
    clearance_requirements: tuple[BoundaryClearanceRequirement, ...] = (),
) -> ConvergencePlanExecutionQuery:
    by_edge: dict[ResolvedEdge, ConvergenceRouteMembership] = {}
    for plan in plans:
        if not plan.owns_geometry:
            continue
        landings = {item.member_id: item for item in plan.landings}
        continuations = {item.member_id: item for item in plan.outgoing_continuations}
        ownership_by_member = {item.member_id: item for item in plan.endpoint_ownership}
        for ownership in plan.endpoint_ownership:
            covering_ownership = (
                ownership_by_member[ownership.covered_by_member_id]
                if ownership.covered_by_member_id is not None
                else None
            )
            membership = ConvergenceRouteMembership(
                plan,
                ownership.member_id,
                landings.get(ownership.member_id),
                continuations.get(ownership.member_id),
                ownership,
                covering_ownership.edge if covering_ownership is not None else None,
            )
            if ownership.edge in by_edge:
                raise ValueError("planned convergence edge has more than one owner")
            by_edge[ownership.edge] = membership
    return ConvergencePlanExecutionQuery(
        plans,
        MappingProxyType(by_edge),
        edge_order,
        _fixed_x_channel_claims(plans, edge_order),
        frozenset(RouteSystemId(item.owner_id) for item in clearance_requirements),
    )


def build_convergence_plan_execution(
    graph: MetroGraph,
    ctx: _RoutingCtx,
    scaffold: RouteSemanticScaffold,
    *,
    exit_turn_plans: tuple[ExitTurnPlan, ...],
    fan_plans: tuple[FanPlan, ...],
    member_geometry: MemberGeometryExecution,
    include_resources: bool = True,
    allow_clearance_requirements: bool = False,
) -> ConvergencePlanExecution:
    """Plan every semantic convergence atomically by route system."""
    member_geometry = member_geometry or empty_member_geometry_execution()
    views_by_system: dict[RouteSystemId, list[ResolvedConvergenceView]] = defaultdict(
        list
    )
    for view in scaffold.query.convergences:
        views_by_system[scaffold.system_for(view.group.connector_ids)].append(view)
    exit_turn_plans_by_system: dict[RouteSystemId, list[ExitTurnPlan]] = defaultdict(
        list
    )
    for exit_turn_plan in exit_turn_plans:
        exit_turn_plans_by_system[exit_turn_plan.system_id].append(exit_turn_plan)
    fan_plans_by_system: dict[RouteSystemId, list[FanPlan]] = defaultdict(list)
    for fan_plan in fan_plans:
        if fan_plan.system_id is not None:
            fan_plans_by_system[fan_plan.system_id].append(fan_plan)
    plans: list[ConvergencePlan] = []
    clearance_requirements: list[BoundaryClearanceRequirement] = []
    diagnostics: list[RoutePlanDiagnostic] = []
    for system_id in scaffold.ordered_system_ids:
        views = views_by_system.get(system_id, [])
        if not views:
            continue
        connector_ids = set(
            connector_id for view in views for connector_id in view.group.connector_ids
        )
        memberships = tuple(_plan_membership(scaffold, view) for view in views)
        member_ids = {
            member_id
            for _paths, _edges, members in memberships
            for member_id in members
        }
        upstream_exit_plans = tuple(
            item
            for item in exit_turn_plans_by_system.get(system_id, ())
            if set(item.connector_ids) & connector_ids
            or set(item.member_ids) & member_ids
        )
        upstream_exit_ids = tuple(item.id for item in upstream_exit_plans)
        upstream_fan_ids = tuple(
            item.id
            for item in fan_plans_by_system.get(system_id, ())
            if (
                set(item.connector_ids) & connector_ids
                or set(item.member_ids) & member_ids
            )
        )
        try:
            system_plans = tuple(
                _build_planned_convergence(
                    graph,
                    ctx,
                    scaffold,
                    view,
                    membership,
                    upstream_exit_ids,
                    upstream_fan_ids,
                )
                for view, membership in zip(views, memberships, strict=True)
            )
            on_record = _system_on_record(ctx, memberships)
            if not on_record:
                system_plans = _settle_shared_trunk_channels(
                    system_plans, ctx.curve_radius
                )
                system_plans = _settle_shared_opening_pivots(system_plans, graph)
                system_plans = _settle_shared_source_openings(
                    system_plans, ctx.curve_radius
                )
                system_plans = _settle_opposing_landing_channels(
                    system_plans, graph, upstream_exit_plans, ctx.curve_radius
                )
            if allow_clearance_requirements:
                clearance_requirements.extend(
                    _landing_trunk_flank_clearance_requirements(
                        system_plans, graph, ctx.curve_radius
                    )
                )
            if not on_record:
                system_plans = _settle_landing_trunk_flanks(
                    system_plans, graph, ctx.curve_radius
                )
            exit_owned_flanks = _exit_owned_flanks(system_plans, upstream_exit_plans)
            if not on_record:
                system_plans = _settle_reserved_gap_flanks(system_plans, ctx)
            system_plans = (
                system_plans
                if on_record
                else _settle_opposing_gap_flanks(
                    system_plans,
                    graph,
                    ctx.curve_radius,
                    ctx.offset_step,
                    exit_owned_flanks,
                    _planned_member_gap_channels(
                        system_plans,
                        member_geometry,
                    ),
                    (
                        _fixed_exit_axis_channels(upstream_exit_plans)
                        if ctx.prior_exit_turn_dispositions is not None
                        else frozenset()
                    ),
                )
            )
            system_plans = _reconcile_continuation_ownership(system_plans)
            system_plans = _reconcile_landing_handedness(system_plans)
        except ConvergenceOwnershipConflict as error:
            reason = str(error)
            system_plans = tuple(
                _legacy_plan(scaffold, view, membership, reason)
                for view, membership in zip(views, memberships, strict=True)
            )
            for item in system_plans:
                diagnostics.append(
                    RoutePlanDiagnostic(
                        None,
                        "convergence-plan-legacy",
                        f"convergence system {item.system_id} declined geometry "
                        "ownership: "
                        f"{reason}",
                        blocking=False,
                    )
                )
        plans.extend(system_plans)
    frozen_plans = tuple(plans)
    references, demands = (
        _resources(graph, frozen_plans) if include_resources else ((), ())
    )
    return ConvergencePlanExecution(
        frozen_plans,
        references,
        demands,
        tuple(diagnostics),
        _query(frozen_plans, scaffold.edge_order, tuple(clearance_requirements)),
        tuple(clearance_requirements),
    )


def _settle_convergence_geometry(
    plans: tuple[ConvergencePlan, ...],
    graph: MetroGraph,
    ctx: _RoutingCtx,
    exit_turn_plans: tuple[ExitTurnPlan, ...],
    fixed_channels: tuple[_PlanGapChannel, ...] = (),
    member_runs: tuple[_CotravellingRun, ...] = (),
) -> tuple[ConvergencePlan, ...]:
    """Apply the shared convergence settlement: each plan's trunk, flank and
    landing coordinates are its members' seats, so only the co-travelling
    runs pack and the opening pivots and ownership reconcile."""
    fixed = {
        rank
        for rank, plan in enumerate(plans)
        if _system_on_record(ctx, ((None, plan.resolved_member_edges, None),))
    }
    moving = tuple(plan for rank, plan in enumerate(plans) if rank not in fixed)
    settled = _pack_cotravelling_corridor_runs(moving, graph, member_runs)
    settled = _settle_shared_opening_pivots(settled, graph)
    it = iter(settled)
    settled = tuple(
        plan if rank in fixed else next(it) for rank, plan in enumerate(plans)
    )
    settled = _reconcile_continuation_ownership(settled)
    return _reconcile_landing_handedness(settled)


def _settle_eligible(
    execution: ConvergencePlanExecution,
    exit_turn_plans: tuple[ExitTurnPlan, ...],
    planned_system_ids: frozenset[RouteSystemId],
) -> tuple[tuple[ConvergencePlan, ...], tuple[ExitTurnPlan, ...]]:
    """The geometry-owning plans of *planned_system_ids* and their exit turns."""
    return (
        tuple(
            plan
            for plan in execution.plans
            if plan.system_id in planned_system_ids and plan.owns_geometry
        ),
        tuple(plan for plan in exit_turn_plans if plan.system_id in planned_system_ids),
    )


def _settle_convergence_execution(
    execution: ConvergencePlanExecution,
    graph: MetroGraph,
    ctx: _RoutingCtx,
    *,
    exit_turn_plans: tuple[ExitTurnPlan, ...],
    planned_system_ids: frozenset[RouteSystemId],
    member_geometry: MemberGeometryExecution | None = None,
    include_resources: bool = False,
    allow_clearance_requirements: bool = False,
) -> ConvergencePlanExecution:
    """Settle the eligible owners of *planned_system_ids* back into *execution*.

    With *member_geometry* the pass is the final one: allocated member legs are
    fixed obstacles the corridor runs pack against, and the seats it settles on
    have to survive the feasibility check that closes convergence planning.
    """
    eligible, planned_exit_turns = _settle_eligible(
        execution, exit_turn_plans, planned_system_ids
    )
    fixed_channels = (
        _planned_member_gap_channels(eligible, member_geometry)
        if member_geometry is not None
        else ()
    )
    settled = _settle_convergence_geometry(
        eligible,
        graph,
        ctx,
        planned_exit_turns,
        fixed_channels,
        (
            _member_corridor_runs(eligible, member_geometry, graph)
            if member_geometry is not None
            else ()
        ),
    )
    clearance_requirements = execution.clearance_requirements
    if member_geometry is not None:
        measured_requirements = _validate_final_convergence_feasibility(
            settled,
            graph,
            ctx,
            fixed_channels,
            allow_clearance_requirements=allow_clearance_requirements,
        )
        clearance_requirements = tuple(
            {
                (item.axis, item.boundary, item.owner_id): item
                for item in (*clearance_requirements, *measured_requirements)
            }.values()
        )
    settled_by_id = {plan.id: plan for plan in settled}
    plans = tuple(settled_by_id.get(plan.id, plan) for plan in execution.plans)
    references, demands = _resources(graph, plans) if include_resources else ((), ())
    return ConvergencePlanExecution(
        plans,
        references,
        demands,
        execution.diagnostics,
        _query(plans, execution.query._edge_order, clearance_requirements),
        clearance_requirements,
    )


def settle_global_convergence_execution(
    execution: ConvergencePlanExecution,
    graph: MetroGraph,
    ctx: _RoutingCtx,
    *,
    exit_turn_plans: tuple[ExitTurnPlan, ...],
    member_geometry: MemberGeometryExecution,
    planned_system_ids: frozenset[RouteSystemId],
    include_resources: bool,
    allow_clearance_requirements: bool = False,
) -> ConvergencePlanExecution:
    """Settle post-member eligible owners before final atomic disposition."""
    return _settle_convergence_execution(
        execution,
        graph,
        ctx,
        exit_turn_plans=exit_turn_plans,
        planned_system_ids=planned_system_ids,
        member_geometry=member_geometry,
        include_resources=include_resources,
        allow_clearance_requirements=allow_clearance_requirements,
    )


def settle_preliminary_convergence_execution(
    execution: ConvergencePlanExecution,
    graph: MetroGraph,
    ctx: _RoutingCtx,
    *,
    exit_turn_plans: tuple[ExitTurnPlan, ...],
    planned_system_ids: frozenset[RouteSystemId],
) -> ConvergencePlanExecution:
    """Settle provisional convergence decisions before member allocation."""
    return _settle_convergence_execution(
        execution,
        graph,
        ctx,
        exit_turn_plans=exit_turn_plans,
        planned_system_ids=planned_system_ids,
    )


def restrict_convergence_execution(
    execution: ConvergencePlanExecution,
    graph: MetroGraph,
    planned_system_ids: frozenset[RouteSystemId],
    *,
    include_resources: bool,
) -> ConvergencePlanExecution:
    """Publish convergence records for route systems admitted to emission."""
    plans = tuple(
        plan for plan in execution.plans if plan.system_id in planned_system_ids
    )
    clearance_requirements = tuple(
        item
        for item in execution.clearance_requirements
        if RouteSystemId(item.owner_id) in planned_system_ids
    )
    references, demands = _resources(graph, plans) if include_resources else ((), ())
    return ConvergencePlanExecution(
        plans,
        references,
        demands,
        execution.diagnostics,
        _query(plans, execution.query._edge_order, clearance_requirements),
        clearance_requirements,
    )


def convergence_failure(
    membership: ConvergenceRouteMembership,
    emitted_endpoint: tuple[float, float],
) -> str:
    plan = membership.plan
    connectors = ", ".join(str(item) for item in membership.ownership.connector_ids)
    expected = membership.ownership.endpoint
    return (
        f"convergence system {plan.system_id} connectors {connectors} member "
        f"{membership.member_id} planned join {expected} emitted endpoint "
        f"{emitted_endpoint}"
    )


def _point_on_trunk_geometry(
    point: tuple[float, float], axis: ConvergenceTrunkAxis
) -> bool:
    return any(
        point_to_polyline_distance(point, segment) <= COORD_TOLERANCE
        for segment in _trunk_segments(axis)
    )


def _route_covers_segment(
    route: RoutedPath,
    segment_start: tuple[float, float],
    segment_end: tuple[float, float],
) -> bool:
    if segment_start == segment_end:
        return (
            point_to_polyline_distance(segment_start, route.points) <= COORD_TOLERANCE
        )
    horizontal = abs(segment_start[1] - segment_end[1]) <= COORD_TOLERANCE
    vertical = abs(segment_start[0] - segment_end[0]) <= COORD_TOLERANCE
    if not horizontal and not vertical:
        return False
    coordinate = segment_start[1] if horizontal else segment_start[0]
    extent_start, extent_end = sorted(
        (segment_start[0], segment_end[0])
        if horizontal
        else (segment_start[1], segment_end[1])
    )
    intervals: list[tuple[float, float]] = []
    for start, end in zip(route.points, route.points[1:]):
        if horizontal:
            if (
                abs(start[1] - coordinate) > COORD_TOLERANCE
                or abs(end[1] - coordinate) > COORD_TOLERANCE
            ):
                continue
            interval = (min(start[0], end[0]), max(start[0], end[0]))
        else:
            if (
                abs(start[0] - coordinate) > COORD_TOLERANCE
                or abs(end[0] - coordinate) > COORD_TOLERANCE
            ):
                continue
            interval = (min(start[1], end[1]), max(start[1], end[1]))
        if interval[1] - interval[0] > COORD_TOLERANCE:
            intervals.append(interval)
    covered_until = extent_start
    for interval_start, interval_end in sorted(intervals):
        if interval_end < covered_until - COORD_TOLERANCE:
            continue
        if interval_start > covered_until + COORD_TOLERANCE:
            return False
        covered_until = max(covered_until, interval_end)
        if covered_until >= extent_end - COORD_TOLERANCE:
            return True
    return False


def _trunk_segments(
    axis: ConvergenceTrunkAxis, *, coordinate: float | None = None
) -> tuple[tuple[tuple[float, float], tuple[float, float]], ...]:
    lateral_coordinate = axis.coordinate if coordinate is None else coordinate
    source_longitudinal, target_longitudinal = (
        (axis.extent_start, axis.extent_end)
        if axis.direction in {Direction.R, Direction.D}
        else (axis.extent_end, axis.extent_start)
    )
    source_endpoint = (
        axis.source_endpoint_coordinate
        if axis.source_endpoint_coordinate is not None
        else source_longitudinal
    )
    target_endpoint = (
        axis.target_endpoint_coordinate
        if axis.target_endpoint_coordinate is not None
        else target_longitudinal
    )
    if axis.axis is DemandAxis.X:
        return (
            (
                (axis.extent_start, lateral_coordinate),
                (axis.extent_end, lateral_coordinate),
            ),
            (
                (source_longitudinal, lateral_coordinate),
                (source_longitudinal, axis.source_flank_coordinate),
            ),
            (
                (source_longitudinal, axis.source_flank_coordinate),
                (source_endpoint, axis.source_flank_coordinate),
            ),
            (
                (target_longitudinal, lateral_coordinate),
                (target_longitudinal, axis.target_flank_coordinate),
            ),
            (
                (target_longitudinal, axis.target_flank_coordinate),
                (target_endpoint, axis.target_flank_coordinate),
            ),
        )
    return (
        (
            (lateral_coordinate, axis.extent_start),
            (lateral_coordinate, axis.extent_end),
        ),
        (
            (lateral_coordinate, source_longitudinal),
            (axis.source_flank_coordinate, source_longitudinal),
        ),
        (
            (axis.source_flank_coordinate, source_longitudinal),
            (axis.source_flank_coordinate, source_endpoint),
        ),
        (
            (lateral_coordinate, target_longitudinal),
            (axis.target_flank_coordinate, target_longitudinal),
        ),
        (
            (axis.target_flank_coordinate, target_longitudinal),
            (axis.target_flank_coordinate, target_endpoint),
        ),
    )


def _route_covers_trunk(route: RoutedPath, axis: ConvergenceTrunkAxis) -> bool:
    return all(
        _route_covers_segment(route, start, end) for start, end in _trunk_segments(axis)
    )


def _segments_overlap(
    first: tuple[tuple[float, float], tuple[float, float]],
    second: tuple[tuple[float, float], tuple[float, float]],
) -> bool:
    (a, b), (c, d) = first, second
    first_horizontal = abs(a[1] - b[1]) <= COORD_TOLERANCE
    second_horizontal = abs(c[1] - d[1]) <= COORD_TOLERANCE
    if first_horizontal != second_horizontal:
        return False
    if first_horizontal:
        return (
            abs(a[1] - c[1]) <= COORD_TOLERANCE
            and min(a[0], b[0]) <= max(c[0], d[0]) + COORD_TOLERANCE
            and min(c[0], d[0]) <= max(a[0], b[0]) + COORD_TOLERANCE
        )
    return (
        abs(a[0] - c[0]) <= COORD_TOLERANCE
        and min(a[1], b[1]) <= max(c[1], d[1]) + COORD_TOLERANCE
        and min(c[1], d[1]) <= max(a[1], b[1]) + COORD_TOLERANCE
    )


def _trunk_segment_ranks(
    route: RoutedPath, axis: ConvergenceTrunkAxis
) -> tuple[int, ...]:
    """The route segments *axis* states the coordinate of.

    A flank the axis collapses onto its own coordinate states a point -- the
    corner the trunk turns at -- rather than a run.  Matched as a run it claims
    every leg passing through that point, and through
    :func:`common.convergence_owns_segment_boundary` the leg before that one as
    well, freezing coordinates the axis never states.  The corner itself stays
    owned by that same boundary rule around the trunk's own run, so nothing the
    axis does state is given up.
    """
    planned = [
        item
        for item in _trunk_segments(axis)
        if abs(item[0][0] - item[1][0]) > COORD_TOLERANCE
        or abs(item[0][1] - item[1][1]) > COORD_TOLERANCE
    ]
    return tuple(
        rank
        for rank, segment in enumerate(zip(route.points, route.points[1:]))
        if any(_segments_overlap(segment, item) for item in planned)
    )


# A trunk skeleton is one connected polyline of six points -- five runs --
# travelled from the source member's endpoint to the target member's: the source
# flank run, the source connector, the central run the axis states, the target
# connector, and the target flank run.  ``_trunk_segments`` lists the central run
# low-to-high whatever the travel direction, so an L- or U-running trunk's
# central run is reversed here before it can close the chain.
_TRUNK_SKELETON_SOURCE_FLANK_RANK = 0
_TRUNK_SKELETON_CENTRAL_RANK = 2
_TRUNK_SKELETON_TARGET_FLANK_RANK = 4
_TRUNK_SKELETON_CONNECTOR_RANKS = (1, 3)


def _trunk_skeleton_travel_points(
    axis: ConvergenceTrunkAxis,
) -> list[tuple[float, float]]:
    """*axis*'s complete trunk skeleton as one connected travel-order polyline."""
    central = _trunk_segments(axis)[0]
    if axis.direction in {Direction.L, Direction.U}:
        central = (central[1], central[0])
    runs = (
        _trunk_run_in_travel_order(axis, 2),
        _trunk_run_in_travel_order(axis, 1),
        central,
        _trunk_run_in_travel_order(axis, 3),
        _trunk_run_in_travel_order(axis, 4),
    )
    points = [runs[0][0]]
    for run in runs:
        if not _points_coincide(points[-1], run[0]):
            raise ConvergenceInvariantError(
                "convergence trunk skeleton polyline does not close"
            )
        points.append(run[1])
    return points


def _plan_section_ids(plan: ConvergencePlan, graph: MetroGraph) -> frozenset[str]:
    """The sections *plan*'s members start in, end in, or pass a port of."""
    return frozenset(
        section_id
        for edge in plan.resolved_member_edges
        for endpoint in (edge.source, edge.target)
        if (section_id := graph.section_for_station(endpoint)) is not None
    )


def _on_central_run(point: tuple[float, float], axis: ConvergenceTrunkAxis) -> bool:
    """Whether *point* stands on the central run the exposed scalar states.

    Membership is read from the axis's own declared central coordinate and
    longitudinal extent: the central run is the one coordinate the scalar moves,
    so a dependant either shares that coordinate along the run or it does not.
    This is a structural membership test against the stated run, not a proximity
    search over the trunk polyline.
    """
    lateral = 1 if axis.axis is DemandAxis.X else 0
    longitudinal = 1 - lateral
    low, high = sorted((axis.extent_start, axis.extent_end))
    return (
        abs(point[lateral] - axis.coordinate) <= COORD_TOLERANCE
        and low - COORD_TOLERANCE <= point[longitudinal] <= high + COORD_TOLERANCE
    )


def _skeleton_controlled_point_ranks(axis: ConvergenceTrunkAxis) -> tuple[int, ...]:
    """Trunk skeleton point ranks the exposed scalar moves.

    The central run is always stated; a flank joins it only where it collapses
    onto the moving coordinate, otherwise it stays an uncontrolled fixed dogleg.
    """
    source_collapsed = (
        abs(axis.source_flank_coordinate - axis.coordinate) <= COORD_TOLERANCE
    )
    target_collapsed = (
        abs(axis.target_flank_coordinate - axis.coordinate) <= COORD_TOLERANCE
    )
    ranks: list[int] = []
    if source_collapsed:
        ranks.extend((0, 1))
    ranks.extend((2, 3))
    if target_collapsed:
        ranks.extend((4, 5))
    return tuple(ranks)


class _ConvergenceRoleKind(Enum):
    """The plan field one convergence control role names."""

    SKELETON = "point"
    LANDING_JOIN = "join"
    LANDING_OPENING = "opening"
    LANDING_OPENING_END = "opening-end"
    CONTINUATION_START = "start"
    FEEDER_ENDPOINT = "endpoint"


def _convergence_dependant_roles(
    plan: ConvergencePlan,
) -> Iterator[tuple[str, _ConvergenceRoleKind, EmissionMemberId]]:
    """Role slug, field kind and owning member of every dependant role.

    The single source for the dependant role shapes -- one per landing join,
    per opening turn present and the end of that turn's descent, per
    continuation start and per feeder ownership endpoint.  The completeness
    oracle, the recipe builder and the grant applier all consume this in the
    same order, so a slug rename lands in one place rather than silently
    desyncing hand-written copies.
    """
    for landing in plan.landings:
        yield (
            f"landing:{landing.member_id}|join",
            _ConvergenceRoleKind.LANDING_JOIN,
            landing.member_id,
        )
        if landing.opening_turn_segment is not None:
            yield (
                f"landing:{landing.member_id}|opening",
                _ConvergenceRoleKind.LANDING_OPENING,
                landing.member_id,
            )
            yield (
                f"landing:{landing.member_id}|opening-end",
                _ConvergenceRoleKind.LANDING_OPENING_END,
                landing.member_id,
            )
    for continuation in plan.outgoing_continuations:
        yield (
            f"continuation:{continuation.member_id}|start",
            _ConvergenceRoleKind.CONTINUATION_START,
            continuation.member_id,
        )
    for ownership in plan.endpoint_ownership:
        if ownership.role is ConvergenceEndpointRole.FEEDER:
            yield (
                f"feeder:{ownership.member_id}|endpoint",
                _ConvergenceRoleKind.FEEDER_ENDPOINT,
                ownership.member_id,
            )


def _convergence_dependant_role_slugs(plan: ConvergencePlan) -> Iterator[str]:
    """Bare role-slug for every dependant one eligible plan's scalar governs."""
    for slug, _kind, _member_id in _convergence_dependant_roles(plan):
        yield slug


def _convergence_recipe_role_ids(
    plan: ConvergencePlan, variable_id: str
) -> frozenset[str]:
    """Every control role one eligible plan's complete recipe must name.

    Derived by structural identity -- the trunk skeleton the scalar states plus
    one role per landing join, per opening turn and its descent's end, per
    continuation start and per feeder ownership endpoint the setters move --
    never by geometry.  This is the completeness oracle: a recipe naming a
    different set is missing or inventing a dependant.
    """
    axis = plan.trunk_axis
    assert axis is not None
    roles = {
        f"{variable_id}|point:{rank}" for rank in _skeleton_controlled_point_ranks(axis)
    }
    roles |= {
        f"{variable_id}|{slug}" for slug in _convergence_dependant_role_slugs(plan)
    }
    return frozenset(roles)


def _validate_convergence_recipe_completeness(
    plan: ConvergencePlan,
    variable_id: str,
    recipe: CorridorScalarControlRecipe,
) -> None:
    """Fail closed unless *recipe* names exactly the plan's dependant roles.

    Completeness is measured against the plan-derived structural enumeration, so
    a recipe missing one landing join, opening turn or its end, continuation
    start or feeder endpoint -- or inventing one the plan does not hold -- raises
    rather than validating a partial recipe.
    """
    named = {point.role_id for point in recipe.controlled_points} | {
        point.role_id for point in recipe.fixed_points
    }
    if named != _convergence_recipe_role_ids(plan, variable_id):
        raise ConvergenceInvariantError(
            f"planned convergence {plan.id} has an incomplete control recipe"
        )


def _dependant_anchor_target(
    owner_id: str,
    variable_id: str,
    edge: Edge,
    connector_ids: tuple[ConnectorId, ...],
    role_slug: str,
    point: tuple[float, float],
) -> tuple[CorridorCohortTarget, str, tuple[str, str, str]]:
    """One immutable single-point target a dependant control role resolves onto.

    The dependant lives on its own synthetic target, never spliced into the
    trunk route: the trunk skeleton's five segment ranks stay exactly what the
    scalar states.
    """
    member_id = f"{variable_id}|{role_slug}|anchor"
    edge_key = (
        f"{member_id}|source",
        f"{member_id}|target",
        f"{member_id}|line",
    )
    route = RoutedPath(edge, edge.line_id, [point], is_inter_section=True)
    target = CorridorCohortTarget(
        member_id,
        owner_id,
        edge_key,
        RouteFamilyId.MERGE_TRUNK,
        connector_ids,
        route,
        False,
    )
    return target, member_id, edge_key


def _dependant_control_point(
    owner_id: str,
    variable_id: str,
    edge: Edge,
    connector_ids: tuple[ConnectorId, ...],
    role_slug: str,
    point: tuple[float, float],
    control_axis: int,
    source_coordinate: float,
    co_moving: bool,
) -> tuple[
    CorridorCohortTarget,
    CorridorScalarControlledPoint | CorridorScalarFixedPoint,
    str,
]:
    """Build a dependant's anchor target and its controlled or fixed control.

    A dependant sharing the scalar's coordinate co-moves and is controlled by an
    offset from it; one that keeps its own coordinate is fixed under the scalar
    and named at that coordinate rather than left invisible.
    """
    role_id = f"{variable_id}|{role_slug}"
    target, member_id, edge_key = _dependant_anchor_target(
        owner_id, variable_id, edge, connector_ids, role_slug, point
    )
    control: CorridorScalarControlledPoint | CorridorScalarFixedPoint
    if co_moving:
        control = CorridorScalarControlledPoint(
            member_id=member_id,
            edge_key=edge_key,
            connector_ids=connector_ids,
            point_rank=0,
            axis=control_axis,
            source_offset=point[control_axis] - source_coordinate,
            role_id=role_id,
        )
    else:
        control = CorridorScalarFixedPoint(
            member_id=member_id,
            edge_key=edge_key,
            connector_ids=connector_ids,
            point_rank=0,
            axis=control_axis,
            coordinate=point[control_axis],
            role_id=role_id,
        )
    return target, control, role_id


_OPENING_DESCENT_AXIS = 1
"""Point index an opening turn's descent runs along, whatever the trunk's axis."""


def _convergence_dependant_recipe(
    plan: ConvergencePlan,
    variable_id: str,
    edge: Edge,
    connector_ids: tuple[ConnectorId, ...],
    curve_radius: float,
) -> tuple[
    tuple[CorridorScalarControlledPoint, ...],
    tuple[CorridorScalarFixedPoint, ...],
    tuple[CorridorScalarDirectedRunway, ...],
    tuple[CorridorCohortTarget, ...],
]:
    """Name every per-element dependant one eligible plan's scalar governs.

    Each landing join, continuation start and feeder endpoint relates to the
    scalar on its lateral coordinate.  An opening turn is a vertical descent, so
    its column is an x-value whatever the trunk's axis; the central scalar never
    moves that column, so it is always fixed.  The descent's end co-moves
    exactly when it lands on the lane its landing joins on, so the descent keeps
    reaching the trunk the join moves to.  Every landing carries its approach
    runway as a directed feasibility invariant anchored on the feeder's own
    fixed turn, rather than a re-derived length.  A co-moving descent end
    carries one too, anchored on the descent's fixed start: the descent turns
    at both ends, so it owes a full curve radius to each turn.
    """
    axis = plan.trunk_axis
    assert axis is not None
    lateral = 1 if axis.axis is DemandAxis.X else 0
    source_coordinate = axis.coordinate
    plan_owner_id = str(plan.id)

    controlled: list[CorridorScalarControlledPoint] = []
    fixed: list[CorridorScalarFixedPoint] = []
    runways: list[CorridorScalarDirectedRunway] = []
    targets: list[CorridorCohortTarget] = []

    def add(
        role_slug: str,
        point: tuple[float, float],
        control_axis: int,
        co_moving: bool | None = None,
    ) -> str:
        if co_moving is None:
            co_moving = control_axis == lateral and _on_central_run(point, axis)
        target, control, role_id = _dependant_control_point(
            plan_owner_id,
            variable_id,
            edge,
            connector_ids,
            role_slug,
            point,
            control_axis,
            source_coordinate,
            co_moving,
        )
        targets.append(target)
        if isinstance(control, CorridorScalarControlledPoint):
            controlled.append(control)
        else:
            fixed.append(control)
        return role_id

    def add_runway(
        controlled_role_id: str,
        axis_index: int,
        direction_sign: int,
        minimum_distance: float,
        anchor_coordinate: float,
    ) -> None:
        anchor_member = f"{controlled_role_id}|anchor"
        runways.append(
            CorridorScalarDirectedRunway(
                owner_id=plan_owner_id,
                member_id=anchor_member,
                edge_key=(
                    f"{anchor_member}|source",
                    f"{anchor_member}|target",
                    f"{anchor_member}|line",
                ),
                controlled_role_id=controlled_role_id,
                axis=axis_index,
                direction_sign=direction_sign,
                minimum_distance=minimum_distance,
                anchor_coordinate=anchor_coordinate,
            )
        )

    role_slugs = _convergence_dependant_role_slugs(plan)
    for landing in plan.landings:
        join_point = landing.join_point
        join_co_moving = _on_central_run(join_point, axis)
        join_role = add(next(role_slugs), join_point, lateral)
        if landing.opening_turn_segment is not None:
            assert landing.opening_turn_coordinate is not None
            add(
                next(role_slugs),
                (landing.opening_turn_coordinate, join_point[1]),
                0,
                co_moving=False,
            )
            opening_start, opening_end = landing.opening_turn_segment
            end_co_moving = (
                join_co_moving
                and abs(opening_end[lateral] - join_point[lateral]) <= COORD_TOLERANCE
            )
            end_role = add(
                next(role_slugs), opening_end, lateral, co_moving=end_co_moving
            )
            if end_co_moving and lateral == _OPENING_DESCENT_AXIS:
                add_runway(
                    end_role,
                    _OPENING_DESCENT_AXIS,
                    1 if opening_end[1] > opening_start[1] else -1,
                    2 * curve_radius,
                    opening_start[_OPENING_DESCENT_AXIS],
                )
        approach_index = landing.approach_axis.point_index
        direction_sign = int(landing.approach_direction.sign)
        add_runway(
            join_role,
            approach_index,
            direction_sign,
            curve_radius,
            landing.join_point[approach_index]
            - landing.minimum_runway * direction_sign,
        )
    for continuation in plan.outgoing_continuations:
        add(next(role_slugs), continuation.start_point, lateral)
    for ownership in plan.endpoint_ownership:
        if ownership.role is ConvergenceEndpointRole.FEEDER:
            add(next(role_slugs), ownership.endpoint, lateral)

    return tuple(controlled), tuple(fixed), tuple(runways), tuple(targets)


def _convergence_corridor_target(
    plan: ConvergencePlan,
    ctx: _RoutingCtx,
) -> (
    tuple[
        CorridorCohortTarget,
        tuple[CorridorCohortTarget, ...],
        CorridorScalarVariable,
        CorridorScalarControlRecipe,
    ]
    | None
):
    """Expose one plan-owned trunk skeleton and its dependants as one variable.

    The scalar variable states the central run; its two endpoints, named in the
    control recipe, are the pivots the flank connectors turn on.  A flank
    collapsed onto the trunk coordinate has no connector to turn, so its flank
    run stands on the moving coordinate: its endpoints join the recipe too, so it
    moves with the trunk rather than standing on the coordinate uncontrolled.  A
    flank that keeps its own coordinate stays an uncontrolled, immutable dogleg.

    The recipe also names every per-element dependant the setters move -- each
    landing join, opening turn and its end, continuation start and feeder
    endpoint -- as a controlled point where it shares the scalar's coordinate or
    a fixed point where it keeps its own, each resolving onto its own immutable
    single-point target rather than a vertex spliced into the trunk route.
    """
    axis = plan.trunk_axis
    if axis is None or plan.primary_trunk_member_id is None:
        return None
    ownership = next(
        (
            item
            for item in plan.endpoint_ownership
            if item.member_id == plan.primary_trunk_member_id
        ),
        None,
    )
    if ownership is None:
        return None
    edge_key = (ownership.edge.source, ownership.edge.target, ownership.edge.line_id)
    edge = ctx.edge_by_key.get(edge_key)
    if edge is None:
        return None
    points = _trunk_skeleton_travel_points(axis)
    route = RoutedPath(edge, edge.line_id, points, is_inter_section=True)
    owner_id = str(plan.id)
    variable_id = f"convergence-trunk|{owner_id}"
    member_id = f"{variable_id}|footprint"
    target_edge_key = (
        f"{variable_id}|source",
        f"{variable_id}|target",
        f"{variable_id}|line",
    )
    coordinate_axis = 1 if axis.axis is DemandAxis.X else 0
    source_collapsed = (
        abs(axis.source_flank_coordinate - axis.coordinate) <= COORD_TOLERANCE
    )
    target_collapsed = (
        abs(axis.target_flank_coordinate - axis.coordinate) <= COORD_TOLERANCE
    )
    skeleton_points = tuple(
        CorridorScalarControlledPoint(
            member_id=member_id,
            edge_key=target_edge_key,
            connector_ids=ownership.connector_ids,
            point_rank=point_rank,
            axis=coordinate_axis,
            source_offset=0.0,
            role_id=f"{variable_id}|point:{point_rank}",
        )
        for point_rank in _skeleton_controlled_point_ranks(axis)
    )
    (
        dependant_controlled,
        dependant_fixed,
        dependant_runways,
        dependant_targets,
    ) = _convergence_dependant_recipe(
        plan, variable_id, edge, ownership.connector_ids, ctx.curve_radius
    )
    recipe = CorridorScalarControlRecipe(
        owner_id=owner_id,
        source_coordinate=axis.coordinate,
        controlled_points=(*skeleton_points, *dependant_controlled),
        fixed_points=dependant_fixed,
        directed_runways=dependant_runways,
        governed_member_ids=frozenset(str(member_id) for member_id in plan.member_ids),
    )
    _validate_convergence_recipe_completeness(plan, variable_id, recipe)
    legal_crossings = {_TRUNK_SKELETON_CENTRAL_RANK, *_TRUNK_SKELETON_CONNECTOR_RANKS}
    if source_collapsed:
        legal_crossings.add(_TRUNK_SKELETON_SOURCE_FLANK_RANK)
    if target_collapsed:
        legal_crossings.add(_TRUNK_SKELETON_TARGET_FLANK_RANK)
    target = CorridorCohortTarget(
        member_id,
        owner_id,
        target_edge_key,
        RouteFamilyId.MERGE_TRUNK,
        ownership.connector_ids,
        route,
        True,
        legal_crossing_segment_ranks=frozenset(legal_crossings),
        system_id=str(plan.system_id),
        carrier_ids=_trunk_carrier_ids(plan),
    )
    variable = CorridorScalarVariable(
        variable_id=variable_id,
        owner_kind=CorridorScalarOwnerKind.CONVERGENCE_TRUNK,
        owner_id=owner_id,
        member_id=member_id,
        edge_key=target_edge_key,
        connector_ids=ownership.connector_ids,
        segment_rank=_TRUNK_SKELETON_CENTRAL_RANK,
        axis=coordinate_axis,
        coordinate=axis.coordinate,
    )
    return target, dependant_targets, variable, recipe


def _recipe_drags_entry_port(
    plan: ConvergencePlan,
    recipe: CorridorScalarControlRecipe,
    targets: Iterable[CorridorCohortTarget],
) -> bool:
    """Whether *recipe* moves a point standing on an entry-port lane end.

    Every continuation ends on the lane of the entry port it enters, a station
    the scalar never moves.  A controlled point on that lane end is the port
    itself: moving the scalar would carry the route off the station it has to
    enter, so the trunk's coordinate is pinned to the one it stands on.
    """
    targets_by_identity = {
        (target.member_id, target.edge_key): target for target in targets
    }
    return any(
        _points_coincide(
            targets_by_identity[(point.member_id, point.edge_key)].route.points[
                point.point_rank
            ],
            continuation.end_point,
        )
        for point in recipe.controlled_points
        for continuation in plan.outgoing_continuations
    )


def _pinned_convergence_preference(
    plan: ConvergencePlan, variable_id: str
) -> tuple[float, CorridorCoordinateDomain]:
    """Pin a trunk whose recipe drags an entry port to the coordinate it holds.

    Its only feasible coordinate is that one, whatever clearance band the
    corridor around it would otherwise allow.
    """
    axis = plan.trunk_axis
    assert axis is not None
    return axis.coordinate, CorridorCoordinateDomain(
        variable_id,
        minimum_coordinate=axis.coordinate,
        maximum_coordinate=axis.coordinate,
    )


def _convergence_corridor_preference(
    plan: ConvergencePlan,
    graph: MetroGraph,
    variable_id: str,
) -> tuple[float, CorridorCoordinateDomain]:
    """Read one trunk's preferred coordinate and complete feasible domain."""
    axis = plan.trunk_axis
    assert axis is not None
    coordinate_axis = 1 if axis.axis is DemandAxis.X else 0
    band = corridor_clearance_band(
        graph,
        axis=coordinate_axis,
        section_ids=tuple(_plan_section_ids(plan, graph)),
        coordinate=axis.coordinate,
        run_start=axis.extent_start,
        run_end=axis.extent_end,
    )
    if band is None:
        return axis.coordinate, CorridorCoordinateDomain(variable_id)
    minimum_coordinate = band.lo if math.isfinite(band.lo) else None
    maximum_coordinate = band.hi if math.isfinite(band.hi) else None
    preferred_coordinate = axis.coordinate
    if minimum_coordinate is not None:
        preferred_coordinate = max(preferred_coordinate, minimum_coordinate)
    if maximum_coordinate is not None:
        preferred_coordinate = min(preferred_coordinate, maximum_coordinate)
    return (
        preferred_coordinate,
        CorridorCoordinateDomain(
            variable_id,
            minimum_coordinate=minimum_coordinate,
            maximum_coordinate=maximum_coordinate,
        ),
    )


def _convergence_corridor_region(
    plan: ConvergencePlan,
    graph: MetroGraph,
) -> RowGapRegion | ColumnGapRegion | None:
    """Name the adjacent layout boundary containing a planned trunk."""
    axis = plan.trunk_axis
    assert axis is not None
    if axis.axis is DemandAxis.X:
        upper_row = inter_row_gap_upper_row(graph, axis.coordinate)
        return None if upper_row is None else RowGapRegion(upper_row, upper_row + 1)
    gap = gap_lo_for_x(
        graph,
        axis.coordinate,
        axis.extent_start,
        axis.extent_end,
    )
    return None if gap is None else ColumnGapRegion(gap[0], gap[0] + 1)


def convergence_corridor_requests(
    plans: tuple[ConvergencePlan, ...],
    graph: MetroGraph,
    ctx: _RoutingCtx,
) -> tuple[tuple[CorridorCohortTarget, ...], tuple[CorridorScalarRequest, ...]]:
    """Publish every planned trunk skeleton as one owner-typed scalar request.

    The complete eligible population is fixed before any target is extracted, so
    an eligible plan can only leave through a raised error, never a silent
    ``None``: a plan that owns geometry and holds a trunk axis is guaranteed a
    request.
    """
    eligible = tuple(
        plan
        for plan in plans
        if plan.owns_geometry
        and plan.trunk_axis is not None
        and not _system_on_record(ctx, ((None, plan.resolved_member_edges, None),))
    )
    owner_ids = [str(plan.id) for plan in eligible]
    if len(set(owner_ids)) != len(owner_ids):
        raise ConvergenceInvariantError(
            "convergence corridor requests have duplicate plan owners"
        )
    targets: list[CorridorCohortTarget] = []
    requests: list[CorridorScalarRequest] = []
    for plan in eligible:
        exposed = _convergence_corridor_target(plan, ctx)
        if exposed is None:
            raise ConvergenceInvariantError(
                f"planned convergence {plan.id} has an incomplete trunk identity"
            )
        target, dependant_targets, variable, recipe = exposed
        preferred_coordinate, domain = (
            _pinned_convergence_preference(plan, variable.variable_id)
            if _recipe_drags_entry_port(plan, recipe, (target, *dependant_targets))
            else _convergence_corridor_preference(plan, graph, variable.variable_id)
        )
        targets.append(target)
        targets.extend(dependant_targets)
        requests.append(
            CorridorScalarRequest(
                variable,
                preferred_coordinate,
                domain,
                region=_convergence_corridor_region(plan, graph),
                control_recipe=recipe,
            )
        )
    return tuple(targets), tuple(requests)


CONVERGENCE_CORRIDOR_GRANT_APPLIED = "convergence-corridor-grant-applied"
"""Diagnostic code naming a trunk whose applied corridor grant moved it."""

_SKELETON_RANK_FIELDS = {
    0: "source_flank_coordinate",
    1: "source_flank_coordinate",
    2: "coordinate",
    3: "coordinate",
    4: "target_flank_coordinate",
    5: "target_flank_coordinate",
}


def _with_axis_value(
    point: tuple[float, float], axis: int, value: float
) -> tuple[float, float]:
    return (value, point[1]) if axis == 0 else (point[0], value)


@dataclass(frozen=True)
class _ConvergenceRoleField:
    """The plan field one recipe role id names.

    A ``SKELETON`` field is the trunk travel point at ``rank``; every other
    kind is a field of the member ``member_id`` names.
    """

    kind: _ConvergenceRoleKind
    rank: int | None = None
    member_id: EmissionMemberId | None = None


def _convergence_role_fields(
    plan: ConvergencePlan, variable_id: str
) -> dict[str, _ConvergenceRoleField]:
    """The field every role id of *plan*'s recipe names, keyed by role id."""
    roles = {
        f"{variable_id}|point:{rank}": _ConvergenceRoleField(
            _ConvergenceRoleKind.SKELETON, rank=rank
        )
        for rank in _SKELETON_RANK_FIELDS
    }
    for slug, kind, member_id in _convergence_dependant_roles(plan):
        roles[f"{variable_id}|{slug}"] = _ConvergenceRoleField(
            kind, member_id=member_id
        )
    return roles


def _runway_frame_holds(
    runway: CorridorScalarDirectedRunway,
    kind: _ConvergenceRoleKind,
    landing: ConvergenceLanding,
    controlled: float,
    anchor: float,
) -> bool:
    """Whether *runway* matches the landing field the plan holds."""
    if kind is _ConvergenceRoleKind.LANDING_JOIN:
        return (
            runway.axis == landing.approach_axis.point_index
            and runway.direction_sign == int(landing.approach_direction.sign)
            and abs(
                runway.direction_sign * (controlled - anchor) - landing.minimum_runway
            )
            <= COORD_TOLERANCE_FINE
        )
    segment = landing.opening_turn_segment
    return (
        segment is not None
        and runway.axis == _OPENING_DESCENT_AXIS
        and abs(anchor - segment[0][runway.axis]) <= COORD_TOLERANCE_FINE
        and runway.direction_sign * (controlled - anchor) > 0.0
    )


def _granted_landing_runways(
    variable_id: str,
    recipe: CorridorScalarControlRecipe,
    roles: Mapping[str, _ConvergenceRoleField],
    landings: Mapping[EmissionMemberId, ConvergenceLanding],
    role_point: Callable[[str], tuple[float, float]],
    written: Mapping[str, tuple[int, float]],
) -> dict[EmissionMemberId, float]:
    """Hold every directed runway *recipe* names against the grant's *written* values.

    Raises when a runway was taken on a stale frame or the grant leaves it
    short of its minimum; returns the new runway of each landing join it moved.
    """
    runways: dict[EmissionMemberId, float] = {}
    for runway in recipe.directed_runways:
        runway_role = roles.get(runway.controlled_role_id)
        if runway_role is None or runway_role.kind not in (
            _ConvergenceRoleKind.LANDING_JOIN,
            _ConvergenceRoleKind.LANDING_OPENING_END,
        ):
            raise ConvergenceInvariantError(
                f"corridor grant {variable_id} runway names no landing join or "
                "opening descent end"
            )
        member_id = runway_role.member_id
        assert member_id is not None
        landing = landings[member_id]
        if runway.anchor_coordinate is not None:
            current_anchor = moved_anchor = runway.anchor_coordinate
        else:
            assert runway.anchor_role_id is not None
            current_anchor = role_point(runway.anchor_role_id)[runway.axis]
            anchor_write = written.get(runway.anchor_role_id)
            moved_anchor = (
                anchor_write[1]
                if anchor_write is not None and anchor_write[0] == runway.axis
                else current_anchor
            )
        current = role_point(runway.controlled_role_id)[runway.axis]
        if not _runway_frame_holds(
            runway, runway_role.kind, landing, current, current_anchor
        ):
            raise ConvergenceInvariantError(
                f"corridor grant {variable_id} runway of {runway.controlled_role_id} "
                "was taken on a stale frame"
            )
        controlled_write = written.get(runway.controlled_role_id)
        moved = (
            controlled_write[1]
            if controlled_write is not None and controlled_write[0] == runway.axis
            else current
        )
        if moved == current and moved_anchor == current_anchor:
            continue
        distance = runway.direction_sign * (moved - moved_anchor)
        if distance < runway.minimum_distance - COORD_TOLERANCE_FINE:
            raise ConvergenceInvariantError(
                f"corridor grant {variable_id} leaves {runway.controlled_role_id} a "
                f"{distance:g}px directed runway, short of the "
                f"{runway.minimum_distance:g}px its turns need"
            )
        if runway_role.kind is _ConvergenceRoleKind.LANDING_JOIN:
            runways[member_id] = distance
    return runways


def _granted_convergence_plan(
    plan: ConvergencePlan,
    request: CorridorScalarRequest,
    grant: CorridorScalarGrant,
) -> tuple[ConvergencePlan, RoutePlanDiagnostic | None]:
    """Build the plan *grant* leaves, validating it against *request*'s frame.

    Every controlled role is read in its plan field and must sit on the recipe's
    source frame before anything is written; each is then written with exactly
    ``grant.coordinate + source_offset`` and nothing else changes except the
    runway a moved join owes its fixed turn.  The solver round-trips every
    coordinate through a decimal rational, so a grant within
    ``COORD_TOLERANCE_FINE`` of its source is that source re-expressed rather
    than a move, and leaves *plan* as it is.
    """
    variable = request.variable
    variable_id = variable.variable_id
    recipe = request.control_recipe
    assert recipe is not None
    axis = plan.trunk_axis
    if axis is None or not plan.owns_geometry:
        raise ConvergenceInvariantError(
            f"corridor grant {variable_id} names no eligible convergence plan"
        )
    lateral = 1 if axis.axis is DemandAxis.X else 0
    if (
        abs(axis.coordinate - recipe.source_coordinate) > COORD_TOLERANCE_FINE
        or abs(variable.coordinate - recipe.source_coordinate) > COORD_TOLERANCE_FINE
        or variable.axis != lateral
    ):
        raise ConvergenceInvariantError(
            f"corridor grant {variable_id} was taken on a stale trunk frame"
        )
    _validate_convergence_recipe_completeness(plan, variable_id, recipe)
    roles = _convergence_role_fields(plan, variable_id)
    skeleton = _trunk_skeleton_travel_points(axis)
    landings = {landing.member_id: landing for landing in plan.landings}
    continuations = {item.member_id: item for item in plan.outgoing_continuations}
    feeders = {
        item.member_id: item
        for item in plan.endpoint_ownership
        if item.role is ConvergenceEndpointRole.FEEDER
    }

    def role_point(role_id: str) -> tuple[float, float]:
        role = roles[role_id]
        if role.kind is _ConvergenceRoleKind.SKELETON:
            assert role.rank is not None
            return skeleton[role.rank]
        member_id = role.member_id
        assert member_id is not None
        if role.kind is _ConvergenceRoleKind.CONTINUATION_START:
            return continuations[member_id].start_point
        if role.kind is _ConvergenceRoleKind.FEEDER_ENDPOINT:
            return feeders[member_id].endpoint
        landing = landings[member_id]
        if role.kind is _ConvergenceRoleKind.LANDING_JOIN:
            return landing.join_point
        assert landing.opening_turn_segment is not None
        assert landing.opening_turn_coordinate is not None
        if role.kind is _ConvergenceRoleKind.LANDING_OPENING:
            return (landing.opening_turn_coordinate, landing.join_point[1])
        return landing.opening_turn_segment[1]

    def stale(role_id: str, axis_index: int, expected: float) -> bool:
        return (
            axis_index not in (0, 1)
            or abs(role_point(role_id)[axis_index] - expected) > COORD_TOLERANCE_FINE
        )

    for fixed in recipe.fixed_points:
        if stale(fixed.role_id, fixed.axis, fixed.coordinate):
            raise ConvergenceInvariantError(
                f"corridor grant {variable_id} fixed role {fixed.role_id} was taken "
                "on a stale frame"
            )
    written: dict[str, tuple[int, float]] = {}
    trunk_fields: dict[str, float] = {}
    dependant_writes: dict[
        tuple[_ConvergenceRoleKind, EmissionMemberId], tuple[int, float]
    ] = {}
    for point in recipe.controlled_points:
        if stale(
            point.role_id, point.axis, recipe.source_coordinate + point.source_offset
        ):
            raise ConvergenceInvariantError(
                f"corridor grant {variable_id} controlled role {point.role_id} was "
                "taken on a stale frame"
            )
        value = grant.coordinate + point.source_offset
        written[point.role_id] = (point.axis, value)
        role = roles[point.role_id]
        if role.kind is _ConvergenceRoleKind.SKELETON:
            assert role.rank is not None
            name = _SKELETON_RANK_FIELDS[role.rank]
            if point.axis != lateral or trunk_fields.setdefault(name, value) != value:
                raise ConvergenceInvariantError(
                    f"corridor grant {variable_id} states trunk {name} inconsistently"
                )
            continue
        if role.kind is _ConvergenceRoleKind.LANDING_OPENING:
            raise ConvergenceInvariantError(
                f"corridor grant {variable_id} controls fixed opening column "
                f"{point.role_id}"
            )
        assert role.member_id is not None
        dependant_writes[(role.kind, role.member_id)] = (point.axis, value)
    if trunk_fields.get("coordinate") is None:
        raise ConvergenceInvariantError(
            f"corridor grant {variable_id} does not control its trunk run"
        )

    runways = _granted_landing_runways(
        variable_id, recipe, roles, landings, role_point, written
    )

    for name in ("source_flank_coordinate", "target_flank_coordinate"):
        flank = getattr(axis, name)
        if (
            name not in trunk_fields
            and (flank - axis.coordinate) * (flank - trunk_fields["coordinate"]) <= 0.0
        ):
            raise ConvergenceInvariantError(
                f"corridor grant {variable_id} would reverse its trunk's "
                f"{name.removesuffix('_coordinate').replace('_', ' ')} connector"
            )

    if abs(grant.coordinate_delta) <= COORD_TOLERANCE_FINE:
        return plan, None

    def moved(
        kind: _ConvergenceRoleKind,
        member_id: EmissionMemberId,
        point: tuple[float, float],
    ) -> tuple[float, float]:
        write = dependant_writes.get((kind, member_id))
        return point if write is None else _with_axis_value(point, *write)

    try:
        granted = replace(
            plan,
            trunk_axis=replace(
                axis,
                coordinate=trunk_fields["coordinate"],
                source_flank_coordinate=trunk_fields.get(
                    "source_flank_coordinate", axis.source_flank_coordinate
                ),
                target_flank_coordinate=trunk_fields.get(
                    "target_flank_coordinate", axis.target_flank_coordinate
                ),
            ),
            landings=tuple(
                replace(
                    landing,
                    join_point=moved(
                        _ConvergenceRoleKind.LANDING_JOIN,
                        landing.member_id,
                        landing.join_point,
                    ),
                    minimum_runway=runways.get(
                        landing.member_id, landing.minimum_runway
                    ),
                    opening_turn_segment=(
                        None
                        if landing.opening_turn_segment is None
                        else (
                            landing.opening_turn_segment[0],
                            moved(
                                _ConvergenceRoleKind.LANDING_OPENING_END,
                                landing.member_id,
                                landing.opening_turn_segment[1],
                            ),
                        )
                    ),
                )
                for landing in plan.landings
            ),
            outgoing_continuations=tuple(
                replace(
                    item,
                    start_point=moved(
                        _ConvergenceRoleKind.CONTINUATION_START,
                        item.member_id,
                        item.start_point,
                    ),
                )
                for item in plan.outgoing_continuations
            ),
            endpoint_ownership=tuple(
                replace(
                    item,
                    endpoint=moved(
                        _ConvergenceRoleKind.FEEDER_ENDPOINT,
                        item.member_id,
                        item.endpoint,
                    ),
                )
                if item.role is ConvergenceEndpointRole.FEEDER
                else item
                for item in plan.endpoint_ownership
            ),
        )
    except ValueError as error:
        raise ConvergenceInvariantError(
            f"corridor grant {variable_id} leaves an invalid convergence plan: {error}"
        ) from error
    return granted, RoutePlanDiagnostic(
        plan.primary_trunk_member_id,
        CONVERGENCE_CORRIDOR_GRANT_APPLIED,
        f"convergence {plan.id} trunk granted "
        f"{recipe.source_coordinate:g} -> {grant.coordinate:g}",
        blocking=False,
    )


def apply_convergence_corridor_grants(
    execution: ConvergencePlanExecution,
    requests: Sequence[CorridorScalarRequest],
    grants: Sequence[CorridorScalarGrant],
) -> ConvergencePlanExecution:
    """Materialise accepted trunk grants through their frozen control recipes.

    A materialiser, not a planner: the request and grant populations are
    validated whole and every replacement plan is built before any is
    published, so a defect anywhere leaves *execution* untouched.  Each
    controlled role receives exactly ``grant.coordinate + source_offset`` in the
    one plan field it names; nothing is discovered from current geometry, no
    direction is re-derived, and a move that would shorten a landing's directed
    runway below its turn, or reverse a flank connector, raises rather than
    flipping either.
    """
    requests_by_id: dict[str, CorridorScalarRequest] = {}
    for request in requests:
        if request.variable.variable_id in requests_by_id:
            raise ConvergenceInvariantError(
                f"corridor request {request.variable.variable_id} is duplicated"
            )
        requests_by_id[request.variable.variable_id] = request
    grants_by_id: dict[str, CorridorScalarGrant] = {}
    for grant in grants:
        if grant.variable_id in grants_by_id:
            raise ConvergenceInvariantError(
                f"corridor grant {grant.variable_id} is duplicated"
            )
        grants_by_id[grant.variable_id] = grant
    missing = sorted(requests_by_id.keys() - grants_by_id.keys())
    extra = sorted(grants_by_id.keys() - requests_by_id.keys())
    if missing or extra:
        raise ConvergenceInvariantError(
            "corridor grants do not complete their requests: "
            f"missing={missing}, extra={extra}"
        )
    plans_by_id = {str(plan.id): plan for plan in execution.plans}
    replacements: dict[ConvergencePlanId, ConvergencePlan] = {}
    granted_plan_ids: set[ConvergencePlanId] = set()
    diagnostics: list[RoutePlanDiagnostic] = []
    for variable_id in sorted(requests_by_id):
        request = requests_by_id[variable_id]
        grant = grants_by_id[variable_id]
        variable = request.variable
        if (
            variable.owner_kind is not CorridorScalarOwnerKind.CONVERGENCE_TRUNK
            or grant.owner_kind is not CorridorScalarOwnerKind.CONVERGENCE_TRUNK
            or grant.owner_id != variable.owner_id
            or variable.owner_id not in plans_by_id
        ):
            raise ConvergenceInvariantError(
                f"corridor grant {variable_id} has the wrong owner"
            )
        recipe = request.control_recipe
        if (
            recipe is None
            or grant.control_recipe != recipe
            or recipe.owner_id != variable.owner_id
        ):
            raise ConvergenceInvariantError(
                f"corridor grant {variable_id} does not carry its request's "
                "control recipe"
            )
        if (
            not math.isfinite(grant.coordinate)
            or not math.isfinite(grant.coordinate_delta)
            or abs(
                grant.coordinate_delta - (grant.coordinate - recipe.source_coordinate)
            )
            > COORD_TOLERANCE_FINE
        ):
            raise ConvergenceInvariantError(
                f"corridor grant {variable_id} has a non-finite or inconsistent "
                "coordinate"
            )
        domain = request.domain
        if (
            domain.minimum_coordinate is not None
            and grant.coordinate < domain.minimum_coordinate - COORD_TOLERANCE_FINE
        ) or (
            domain.maximum_coordinate is not None
            and grant.coordinate > domain.maximum_coordinate + COORD_TOLERANCE_FINE
        ):
            raise ConvergenceInvariantError(
                f"corridor grant {variable_id} lies outside its request's domain"
            )
        plan = plans_by_id[variable.owner_id]
        if plan.id in granted_plan_ids:
            raise ConvergenceInvariantError(
                f"convergence {plan.id} carries more than one corridor grant"
            )
        granted_plan_ids.add(plan.id)
        granted, diagnostic = _granted_convergence_plan(plan, request, grant)
        if granted is not plan:
            replacements[plan.id] = granted
        if diagnostic is not None:
            diagnostics.append(diagnostic)
    if not replacements:
        return execution
    plans = tuple(replacements.get(plan.id, plan) for plan in execution.plans)
    return replace(
        execution,
        plans=plans,
        diagnostics=(*execution.diagnostics, *diagnostics),
        query=_query(
            plans, execution.query._edge_order, execution.clearance_requirements
        ),
    )


def _emitted_trunk_run_rank(route: RoutedPath, axis: ConvergenceTrunkAxis) -> int:
    """The rank of the emitted run that carries *axis*'s central trunk.

    The run is the one travelling the trunk's own axis whose span overlaps its
    extent, taken nearest to the planned lane: a route can travel that axis
    several times, and the lane a plan names is not always the one its template
    chose, so neither the coordinate nor the span identifies the run alone.
    """
    horizontal = axis.axis is DemandAxis.X
    candidates: list[tuple[float, float, int]] = []
    for rank, (start, end) in enumerate(zip(route.points, route.points[1:])):
        across, along = (1, 0) if horizontal else (0, 1)
        if abs(start[across] - end[across]) > COORD_TOLERANCE:
            continue
        span = sorted((start[along], end[along]))
        overlap = min(span[1], axis.extent_end) - max(span[0], axis.extent_start)
        if overlap <= COORD_TOLERANCE:
            continue
        candidates.append((abs(start[across] - axis.coordinate), -overlap, rank))
    if not candidates:
        raise ConvergenceInvariantError(
            f"planned trunk run {_trunk_segments(axis)[0]} is absent from member "
            f"{route.edge!r}"
        )
    return min(candidates)[2]


def _seat_planned_run(
    route: RoutedPath,
    rank: int,
    planned: tuple[tuple[float, float], tuple[float, float]],
    graph: MetroGraph,
    offset_in: float,
    offset_out: float,
) -> None:
    """Move ``route.points[rank] -> [rank + 1]`` onto the coordinate *planned* names."""
    base_radius_in = active_curve_radius()
    base_radius_out = active_curve_radius()
    owned_offsets = route.concentric_corner_offsets_by_segment.get(rank)
    owned_bases = route.concentric_corner_bases_by_segment.get(rank)
    if owned_offsets is not None and owned_bases is not None:
        if owned_offsets[0] is not None and owned_bases[0] is not None:
            offset_in = owned_offsets[0]
            base_radius_in = owned_bases[0]
        if owned_offsets[1] is not None and owned_bases[1] is not None:
            offset_out = owned_offsets[1]
            base_radius_out = owned_bases[1]
    horizontal = abs(planned[0][1] - planned[1][1]) <= COORD_TOLERANCE
    coordinate = planned[0][1] if horizontal else planned[0][0]
    start, end = route.points[rank : rank + 2]
    if horizontal:
        from nf_metro.layout.routing.normalize import _set_htrunk_y

        _set_htrunk_y(
            route,
            rank,
            coordinate,
            offset_in=offset_in,
            offset_out=offset_out,
            base_radius=base_radius_in,
            base_radius_out=base_radius_out,
        )
        return
    from nf_metro.layout.routing.normalize import (
        _reconcile_moved_gap_slot,
        _set_vchannel_x,
        _VChannel,
    )

    channel = _VChannel(
        route=route,
        idx=rank,
        x=start[0],
        y_lo=min(start[1], end[1]),
        y_hi=max(start[1], end[1]),
        down=end[1] > start[1],
    )
    _reconcile_moved_gap_slot(channel, coordinate, graph)
    _set_vchannel_x(
        channel,
        coordinate,
        offset_in,
        offset_out=offset_out,
        base_radius=base_radius_in,
        base_radius_out=base_radius_out,
    )


def _seat_route_on_trunk_flanks(
    route: RoutedPath,
    axis: ConvergenceTrunkAxis,
    graph: MetroGraph,
    lane_offset: float,
) -> None:
    """Seat a trunk member's emitted runs on the trunk geometry its plan owns.

    The trunk is one chain -- lead, flank, central run, flank, lead -- so the
    flanks are the runs either side of the central one.  Naming them by position
    is what lets the lane and the flank columns move together: each is measured
    from the others, so identifying any of them by the coordinates it had before
    the plan seated the rest would find a different run or none at all.

    The central run is seated first and carries no lane displacement, because it
    is the lane.  A flank is seated when the plan names a column its emitted run
    is not on, and the seat nests that flank's corners inside the lane band --
    the displacement a template drawing one member alone could not know.

    The lane band spans only the lines converging here, so a flank already on the
    column the plan names is left alone rather than re-derived from it: its
    corners carry the radii the bundle builder sized against every line the flank
    physically travels with, including co-travellers belonging to other systems,
    and a lane band of one would flatten those to the base radius.
    """
    segments = _trunk_segments(axis)
    source_offset = (
        lane_offset if axis.direction in {Direction.R, Direction.D} else -lane_offset
    )
    rank = _emitted_trunk_run_rank(route, axis)
    across = 1 if axis.axis is DemandAxis.X else 0
    if abs(route.points[rank][across] - axis.coordinate) > COORD_TOLERANCE:
        _seat_planned_run(route, rank, segments[0], graph, 0.0, 0.0)
    for flank_rank, flank, offsets in (
        (rank - 1, segments[1], (source_offset, 0.0)),
        (rank + 1, segments[3], (0.0, -source_offset)),
    ):
        if _points_coincide(*flank):
            continue
        if not 0 <= flank_rank < len(route.points) - 1:
            raise ConvergenceInvariantError(
                f"planned trunk flank {flank} is absent from member {route.edge!r}"
            )
        emitted = route.points[flank_rank : flank_rank + 2]
        if all(
            _points_coincide(actual, expected)
            for actual, expected in zip(emitted, flank, strict=True)
        ):
            continue
        _seat_planned_run(route, flank_rank, flank, graph, *offsets)


def _assert_landing_geometry(
    route: RoutedPath,
    plan: ConvergencePlan,
    landing: ConvergenceLanding,
) -> None:
    actual = _landing_approach(route, landing.join_point)
    if actual is None:
        raise ConvergenceInvariantError(
            f"convergence system {plan.system_id} feeder {landing.member_id} "
            "has no emitted approach to its planned join"
        )
    direction, handedness, runway, _cross_run_start = actual
    if (
        direction is not landing.approach_direction
        or handedness is not landing.corner_handedness
        or runway < landing.minimum_runway - COORD_TOLERANCE
    ):
        raise ConvergenceInvariantError(
            f"convergence system {plan.system_id} feeder {landing.member_id} "
            f"planned {landing.approach_direction.value} approach, "
            f"{landing.corner_handedness} handedness, and "
            f"{landing.minimum_runway:g}px runway but emitted "
            f"{direction.value}, {handedness}, and {runway:g}px"
        )
    if landing.opening_turn_coordinate is not None:
        from nf_metro.layout.routing.normalize import _opening_fanout_descent

        opening = _opening_fanout_descent(route)
        emitted_segment = (
            (route.points[opening.idx], route.points[opening.idx + 1])
            if opening is not None
            else None
        )
        if (
            opening is None
            or abs(opening.x - landing.opening_turn_coordinate) > COORD_TOLERANCE
            or emitted_segment != landing.opening_turn_segment
        ):
            raise ConvergenceInvariantError(
                f"convergence system {plan.system_id} feeder {landing.member_id} "
                f"planned opening {landing.opening_turn_segment} but emitted "
                f"{emitted_segment}"
            )


def consume_convergence_route(route: RoutedPath, ctx: _RoutingCtx) -> None:
    """Bind *route* to its convergence plan and seat it where the plan names.

    A route drawn on its corridor record keeps every run and corner the record
    states; the plan owns where its end lands along its last run."""
    from nf_metro.layout.routing.centrelines import drawn_on_record

    query = ctx.convergences
    if query is None:
        return
    membership = query.membership_for_edge(route.edge)
    if membership is None:
        return
    plan = membership.plan
    if not plan.owns_geometry:
        return
    clearance_pending = plan.system_id in query.clearance_requirement_system_ids
    route.convergence_plan_id = str(plan.id)
    route.convergence_member_id = str(membership.member_id)
    landing = membership.landing
    if landing is None:
        continuation = membership.continuation
        if continuation is not None and continuation.covered_by_member_id is not None:
            return
        if (
            not clearance_pending
            and continuation is not None
            and (
                point_to_polyline_distance(continuation.start_point, route.points)
                > COORD_TOLERANCE
                or any(
                    abs(actual - expected) > COORD_TOLERANCE
                    for actual, expected in zip(
                        route.points[-1], continuation.end_point, strict=True
                    )
                )
            )
        ):
            raise ConvergenceInvariantError(
                f"convergence system {plan.system_id} continuation member "
                f"{membership.member_id} differs from its planned endpoints"
            )
        if plan.primary_trunk_member_id == membership.member_id:
            assert plan.trunk_axis is not None
            route.convergence_owned_segment_ranks = _trunk_segment_ranks(
                route, plan.trunk_axis
            )
        return
    opening_rank: int | None = None
    if landing.opening_turn_coordinate is not None:
        from nf_metro.layout.routing.normalize import (
            _opening_fanout_descent,
            _seat_merge_feeder_opening,
        )

        _seat_merge_feeder_opening(
            route,
            landing.opening_turn_coordinate,
            ctx.graph,
            planned=True,
            # The trunk member's every run and both endpoints are stated by the
            # plan, and the seat below puts each on the coordinate it names.
            carry_tail=plan.primary_trunk_member_id != membership.member_id,
        )
        opening = _opening_fanout_descent(route)
        if opening is None:
            if not clearance_pending:
                raise ConvergenceInvariantError(
                    f"convergence system {plan.system_id} feeder {landing.member_id} "
                    "has no emitted opening turn"
                )
        else:
            opening_rank = opening.idx
    if plan.primary_trunk_member_id == membership.member_id:
        if plan.primary_trunk_reason is ConvergenceTrunkReason.SHARED_TERMINAL_APPROACH:
            _bake_route(route, ctx)
            _connect_route_endpoint(route, landing.join_point)
        assert plan.trunk_axis is not None
        lane_rank = plan.lane_order.index(route.line_id)
        lane_offset = (len(plan.lane_order) - lane_rank - 1) * ctx.offset_step
        if not drawn_on_record(
            ctx, (route.edge.source, route.edge.target, route.line_id)
        ):
            _seat_route_on_trunk_flanks(
                route,
                plan.trunk_axis,
                ctx.graph,
                lane_offset,
            )
        route.convergence_owned_segment_ranks = ordered_unique(
            _trunk_segment_ranks(route, plan.trunk_axis)
            + (() if opening_rank is None else (opening_rank,))
        )
        if not clearance_pending:
            _assert_landing_geometry(route, plan, landing)
        return
    elif plan.primary_trunk_reason is ConvergenceTrunkReason.LONGEST_BYPASS:
        assert plan.trunk_axis is not None
        run = _run_from_axis(plan.trunk_axis)
        from nf_metro.layout.routing.normalize import _land_feeder_on_run

        key: _EdgeKey = (route.edge.source, route.edge.target, route.line_id)
        if key in ctx.merge.branch_edges:
            _land_feeder_on_run(route, run, ctx)
    _bake_route(route, ctx)
    _connect_route_endpoint(route, landing.join_point)
    route.convergence_owned_segment_ranks = ordered_unique(
        (len(route.points) - 2,) + (() if opening_rank is None else (opening_rank,))
    )
    endpoint = route.points[-1]
    if not clearance_pending and any(
        abs(actual - expected) > COORD_TOLERANCE
        for actual, expected in zip(endpoint, landing.join_point, strict=True)
    ):
        raise ConvergenceInvariantError(convergence_failure(membership, endpoint))
    if not clearance_pending:
        _assert_landing_geometry(route, plan, landing)


def validate_convergence_plans(
    routes: list[RoutedPath],
    execution: ConvergencePlanExecution,
) -> None:
    """Require every planned emitted feeder to retain its exact endpoint."""
    by_edge = {route_resolved_edge(route): route for route in routes}
    for plan in execution.plans:
        if not plan.owns_geometry:
            continue
        if plan.system_id in execution.query.clearance_requirement_system_ids:
            continue
        assert plan.trunk_axis is not None
        primary_ownership = next(
            item
            for item in plan.endpoint_ownership
            if item.member_id == plan.primary_trunk_member_id
        )
        trunk_route = by_edge.get(primary_ownership.edge)
        if trunk_route is None or not _route_covers_trunk(trunk_route, plan.trunk_axis):
            raise ConvergenceInvariantError(
                f"convergence system {plan.system_id} primary trunk member "
                f"{plan.primary_trunk_member_id} does not emit planned "
                f"{plan.trunk_axis.axis.value}-axis {plan.trunk_axis.coordinate} "
                f"over [{plan.trunk_axis.extent_start}, "
                f"{plan.trunk_axis.extent_end}]"
            )
        for landing in plan.landings:
            route = by_edge.get(landing.edge)
            if route is None:
                raise ConvergenceInvariantError(
                    f"convergence system {plan.system_id} lost member "
                    f"{landing.member_id}"
                )
            endpoint = route.points[-1]
            if (
                not _point_on_trunk_geometry(landing.join_point, plan.trunk_axis)
                or point_to_polyline_distance(landing.join_point, trunk_route.points)
                > COORD_TOLERANCE
            ):
                raise ConvergenceInvariantError(
                    f"convergence system {plan.system_id} feeder "
                    f"{landing.member_id} joins outside its planned trunk axis"
                )
            if landing.member_id == plan.primary_trunk_member_id:
                _assert_landing_geometry(route, plan, landing)
                continue
            if any(
                abs(actual - expected) > COORD_TOLERANCE
                for actual, expected in zip(endpoint, landing.join_point, strict=True)
            ):
                membership = execution.query.membership_for_edge(landing.edge)
                assert membership is not None
                raise ConvergenceInvariantError(
                    convergence_failure(membership, endpoint)
                )
            _assert_landing_geometry(route, plan, landing)
        ownership_by_member = {
            ownership.member_id: ownership for ownership in plan.endpoint_ownership
        }
        covered_continuation_members = {
            continuation.member_id
            for continuation in plan.outgoing_continuations
            if continuation.covered_by_member_id is not None
        }
        for continuation in plan.outgoing_continuations:
            membership = execution.query.membership_for_edge(continuation.edge)
            assert membership is not None
            if continuation.covered_by_member_id is not None:
                carrier = ownership_by_member[continuation.covered_by_member_id]
                route = by_edge.get(carrier.edge)
                if (
                    route is None
                    or point_to_polyline_distance(
                        continuation.start_point, route.points
                    )
                    > COORD_TOLERANCE
                    or point_to_polyline_distance(continuation.end_point, route.points)
                    > COORD_TOLERANCE
                ):
                    raise ConvergenceInvariantError(
                        f"convergence system {plan.system_id} covered continuation "
                        f"{continuation.member_id} is absent from its carrier"
                    )
                continue
            route = by_edge.get(continuation.edge)
            if (
                route is None
                or point_to_polyline_distance(continuation.start_point, route.points)
                > COORD_TOLERANCE
                or any(
                    abs(actual - expected) > COORD_TOLERANCE
                    for actual, expected in zip(
                        route.points[-1], continuation.end_point, strict=True
                    )
                )
            ):
                raise ConvergenceInvariantError(
                    f"convergence system {plan.system_id} continuation member "
                    f"{continuation.member_id} differs from its planned endpoints"
                )
        for ownership in plan.endpoint_ownership:
            if (
                ownership.role
                not in {
                    ConvergenceEndpointRole.TRUNK,
                    ConvergenceEndpointRole.CONTINUATION,
                }
                or ownership.member_id in covered_continuation_members
            ):
                continue
            route = by_edge.get(ownership.edge)
            membership = execution.query.membership_for_edge(ownership.edge)
            if route is None or membership is None:
                raise ConvergenceInvariantError(
                    f"convergence system {plan.system_id} lost endpoint owner "
                    f"{ownership.member_id}"
                )
            endpoint = route.points[-1]
            if any(
                abs(actual - expected) > COORD_TOLERANCE
                for actual, expected in zip(endpoint, ownership.endpoint, strict=True)
            ):
                raise ConvergenceInvariantError(
                    convergence_failure(membership, endpoint)
                )
