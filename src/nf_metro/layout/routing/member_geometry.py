"""Immutable non-convergence member templates shared by planning and emission."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, TypeVar

from nf_metro.layout.constants import (
    COORD_TOLERANCE,
    COORD_TOLERANCE_FINE,
)
from nf_metro.layout.geometry import (
    measured_distance,
)
from nf_metro.layout.route_plan import (
    ConvergenceDisposition,
    ConvergencePlan,
    EmissionMemberId,
    EmissionRole,
    ExitTurnAssignment,
    ExitTurnAxisId,
    ExitTurnPlanId,
    FanPlanId,
    RouteMemberGapChannel,
    RouteMemberGeometryPlan,
    RouteMemberGeometryPlanId,
    RouteSemanticScaffold,
    RouteSystemId,
)
from nf_metro.layout.routing.common import (
    Direction,
    GapSlot,
    RoutedPath,
    SourceTurnout,
    _points_coincide,
    feasible_same_destination_approach_proposals,
    iter_plannable_short_same_destination_bundles,
    right_normal_axis_sign,
    same_destination_approach_slots,
    segment_direction,
)
from nf_metro.layout.routing.context import (
    SettledExitTurn,
    _RoutingCtx,
)
from nf_metro.layout.routing.corners import (
    concentric_corner_radius_at,
    resolve_curve_radius_at,
)
from nf_metro.layout.routing.families import RouteFamilyId
from nf_metro.layout.routing.inter_section_handlers import (
    _route_inter_section,
)
from nf_metro.layout.routing.normalize import (
    CrossEdgeNesting,
    _locate_slot_channel_with_slot,
    _reanchor_concentric_corner_fans,
    _reseat_concentric_flanking,
    _segment_corridor_band,
    _size_concentric_cohorts,
    _unify_coincident_corner_radii,
)
from nf_metro.layout.routing.orientation import direction_axis
from nf_metro.layout.routing.reserved_bands import (
    ReservedBand,
    resolved_band,
)
from nf_metro.layout.settlement_demand import (
    BoundaryClearanceRequirement,
    BoundaryClearanceRequirementKind,
    SettlementAxis,
)
from nf_metro.parser.model import Edge, MetroGraph, PortSide
from nf_metro.parser.route_topology import (
    ConnectorId,
    EndpointGroupId,
    ResolvedEdge,
    resolved_edge_of,
    route_resolved_edge,
    semantic_route_id,
)

if TYPE_CHECKING:
    from nf_metro.layout.route_reservations import GapCorridorBand


class MemberGeometryDeclinedError(RuntimeError):
    """A classified non-convergence member produced no canonical template."""


_IdT = TypeVar("_IdT")


@dataclass(frozen=True, slots=True)
class _MemberCandidate:
    route: RoutedPath
    family_id: RouteFamilyId
    system_id: RouteSystemId
    carrier_id: str
    connector_ids: tuple[ConnectorId, ...]


def _member_candidate_identity(
    resolved: ResolvedEdge, scaffold: RouteSemanticScaffold
) -> tuple[str, tuple[ConnectorId, ...]]:
    """The carrier id and connector ids every member candidate shares."""
    return (
        semantic_route_id("member-channel-carrier", resolved.source, resolved.target),
        tuple(scaffold.connector_ids_for_edge(resolved)),
    )


@dataclass(frozen=True, slots=True)
class _SourceTurnoutCandidate:
    route: RoutedPath
    incoming: RoutedPath
    continuing: RoutedPath | None
    incoming_direction: Direction
    outgoing_direction: Direction


@dataclass(frozen=True, slots=True)
class MemberGeometryExecution:
    plans: tuple[RouteMemberGeometryPlan, ...]
    failure_reasons: Mapping[RouteSystemId, str]
    _by_edge: Mapping[ResolvedEdge, RouteMemberGeometryPlan]
    settled_exit_turns: Mapping[tuple[str, str, str], SettledExitTurn] = field(
        default_factory=lambda: MappingProxyType({})
    )
    _semantic_corner_templates: Mapping[
        ResolvedEdge,
        tuple[
            tuple[float, ...] | None,
            tuple[tuple[int, tuple[float | None, float | None]], ...],
            tuple[tuple[int, tuple[float | None, float | None]], ...],
        ],
    ] = field(default_factory=lambda: MappingProxyType({}))
    clearance_requirements: tuple[BoundaryClearanceRequirement, ...] = ()

    def plan_for_edge(
        self, edge: Edge | ResolvedEdge
    ) -> RouteMemberGeometryPlan | None:
        resolved = resolved_edge_of(edge)
        return self._by_edge.get(resolved)

    def gap_channels(
        self, *, excluding: frozenset[ResolvedEdge] = frozenset()
    ) -> tuple[tuple[frozenset[str], RouteMemberGapChannel], ...]:
        """Every provisional member channel outside *excluding*."""
        return tuple(
            (frozenset((plan.edge.line_id,)), channel)
            for plan in self.plans
            if plan.edge not in excluding
            for channel in plan.gap_channels
        )

    def apply_semantic_corner_template(self, route: RoutedPath) -> None:
        """Apply the pre-publication corner cohort decision for *route*."""
        resolved = route_resolved_edge(route)
        template = self._semantic_corner_templates.get(resolved)
        if template is None:
            return
        radii, offsets, bases = template
        route.curve_radii = None if radii is None else list(radii)
        route.concentric_corner_offsets_by_segment = dict(offsets)
        route.concentric_corner_bases_by_segment = dict(bases)

    def frozen_curve_radii(self, edge: Edge | ResolvedEdge) -> tuple[float, ...] | None:
        """The corner radii the freeze gave *edge*'s route, or ``None`` when
        the freeze stated none."""
        template = self._semantic_corner_templates.get(resolved_edge_of(edge))
        return None if template is None else template[0]


def empty_member_geometry_execution() -> MemberGeometryExecution:
    return MemberGeometryExecution((), MappingProxyType({}), MappingProxyType({}))


def _member_geometry_plan_id(
    scaffold: RouteSemanticScaffold, candidate: _MemberCandidate
) -> RouteMemberGeometryPlanId:
    route = candidate.route
    resolved = route_resolved_edge(route)
    return RouteMemberGeometryPlanId(
        semantic_route_id(
            "route-member-geometry",
            candidate.system_id,
            scaffold.member_id_by_edge[resolved],
            candidate.family_id.value,
        )
    )


def _allocated_turn(
    route: RoutedPath,
    run_direction: Direction | None,
    turn_direction: Direction | None,
) -> tuple[Direction, Direction, int] | None:
    if run_direction is None or turn_direction is None:
        if len(route.points) < 3:
            return None
        run_direction = segment_direction(route.points[0], route.points[1])
        turn_direction = segment_direction(route.points[1], route.points[2])
    if run_direction is None or turn_direction is None:
        return None
    if (run_direction in {Direction.R, Direction.L}) == (
        turn_direction in {Direction.R, Direction.L}
    ):
        return None
    candidate_ranks = tuple(
        index
        for index in range(1, len(route.points) - 1)
        if segment_direction(route.points[index - 1], route.points[index])
        is run_direction
        and segment_direction(route.points[index], route.points[index + 1])
        is turn_direction
    )
    if not candidate_ranks:
        return None
    preferred_rank = route.exit_turn_segment_rank
    rank = (
        candidate_ranks[0]
        if preferred_rank is None
        else min(candidate_ranks, key=lambda item: abs(item - preferred_rank))
    )
    return run_direction, turn_direction, rank


@dataclass(frozen=True, slots=True)
class _SettledTurnHeading:
    """The source bundle one deferred turn leaves on."""

    plan_id: ExitTurnPlanId
    source_id: str
    run_direction: Direction
    turn_direction: Direction
    pinning_group_id: EndpointGroupId | None


@dataclass(frozen=True, slots=True)
class _SettledTurnLadder:
    """One heading's arms that a single origin holds laterally apart."""

    heading: _SettledTurnHeading
    id: EndpointGroupId


@dataclass(frozen=True, slots=True)
class _SettledTurnCandidate:
    """One deferred source turn as the jointly seated population draws it."""

    route: RoutedPath
    edge_key: tuple[str, str, str]
    heading: _SettledTurnHeading
    entry_group_id: EndpointGroupId
    rank: int
    lane_rank: int
    launch_coordinate: float
    required_runway: float
    axis_coordinate: float
    corner_offsets: tuple[float | None, float | None]
    validate_corner_radii: bool

    @property
    def run_direction(self) -> Direction:
        return self.heading.run_direction

    @property
    def turn_direction(self) -> Direction:
        return self.heading.turn_direction


def _lane_connected_entry_groups(
    lanes_by_group: Mapping[EndpointGroupId, set[int]],
) -> Iterator[set[EndpointGroupId]]:
    """Yield the entry groups a lane joins, directly or transitively."""
    groups_by_lane: defaultdict[int, set[EndpointGroupId]] = defaultdict(set)
    for group_id, lanes in lanes_by_group.items():
        for lane in lanes:
            groups_by_lane[lane].add(group_id)
    unseated = set(lanes_by_group)
    while unseated:
        component: set[EndpointGroupId] = set()
        frontier = [min(unseated)]
        while frontier:
            group_id = frontier.pop()
            if group_id in component:
                continue
            component.add(group_id)
            frontier.extend(
                other
                for lane in lanes_by_group[group_id]
                for other in groups_by_lane[lane]
            )
        unseated -= component
        yield component


def _settled_turn_ladders(
    candidates: Iterable[_SettledTurnCandidate],
) -> Mapping[tuple[_SettledTurnHeading, EndpointGroupId], _SettledTurnLadder]:
    """Name the ladder each of a heading's entry groups is seated on.

    A ladder states one axis per lane, so entry groups that put members on a
    common lane are held to one origin.  Entry groups sharing no lane state
    nothing about each other's axes: they stand at their own destinations'
    depths, and holding them to one origin drags the nearer one out to the
    furthest one's lane.
    """
    lanes_by_group: defaultdict[
        _SettledTurnHeading, defaultdict[EndpointGroupId, set[int]]
    ] = defaultdict(lambda: defaultdict(set))
    for candidate in candidates:
        lanes_by_group[candidate.heading][candidate.entry_group_id].add(
            candidate.lane_rank
        )
    return {
        (heading, group_id): _SettledTurnLadder(heading, min(component))
        for heading, lanes_by_group_id in lanes_by_group.items()
        for component in _lane_connected_entry_groups(lanes_by_group_id)
        for group_id in sorted(component)
    }


def _turn_corridor_band(
    candidate: _SettledTurnCandidate, coordinate: float, ctx: _RoutingCtx
) -> ReservedBand | GapCorridorBand | None:
    """The clearance band the run leaving *candidate*'s turn owes its corridor.

    The run leaving the turn travels along the turn direction, so the
    coordinate it holds is the one the *run into* the turn advances along --
    hence the band's axis is the run's, and its extent the perpendicular.
    """
    axis = direction_axis(candidate.run_direction).point_index
    return _segment_corridor_band(
        ctx, candidate.route, candidate.rank, axis, coordinate
    )


def _ladder_origin(
    ladder: _SettledTurnLadder,
    candidates: Sequence[_SettledTurnCandidate],
    lane_offsets: Mapping[tuple[str, str, str], float],
    ctx: _RoutingCtx,
) -> float:
    """The coordinate a ladder's lane offsets are measured out from.

    Members whose seated axes already read as one ladder state the origin
    between them, and it travels only far enough to give the deepest corner its
    radius -- or, on a lone member, the runway that member declares.  Members
    whose axes disagree describe no single ladder, so the origin is the furthest
    of what any of them holds or requires.
    """
    run_sign = ladder.heading.run_direction.sign
    actual_origins = [
        candidate.axis_coordinate - lane_offsets[candidate.edge_key]
        for candidate in candidates
    ]
    if any(
        abs(origin - actual_origins[0]) > COORD_TOLERANCE
        for origin in actual_origins[1:]
    ):
        required_origins = [
            candidate.launch_coordinate
            + run_sign * candidate.required_runway
            - lane_offsets[candidate.edge_key]
            for candidate in candidates
        ]
        origins = (*actual_origins, *required_origins)
        return max(origins) if run_sign > 0 else min(origins)
    reference_axis = min(
        (candidate.axis_coordinate for candidate in candidates),
        key=lambda coordinate: coordinate * run_sign,
    )
    radius_deficit = max(
        (
            concentric_corner_radius_at(
                candidate.route.points[candidate.rank - 1],
                candidate.route.points[candidate.rank],
                candidate.route.points[candidate.rank + 1],
                candidate.axis_coordinate - reference_axis,
                ctx.curve_radius,
            )
            - (candidate.axis_coordinate - candidate.launch_coordinate) * run_sign
            for candidate in candidates
        ),
        default=0.0,
    )
    # A member declares its own minimum runway, but one origin serves the whole
    # ladder: raising it to one member's minimum carries every mate past theirs.
    # The concentric radius their mutual displacement implies is the demand the
    # ladder states jointly, so a declared minimum joins it only on a lone
    # member, and only when short by a coordinate this frame can express.
    if len(candidates) == 1:
        (solo,) = candidates
        shortfall = (
            solo.required_runway
            - (solo.axis_coordinate - solo.launch_coordinate) * run_sign
        )
        if shortfall > COORD_TOLERANCE:
            radius_deficit = max(radius_deficit, shortfall)
    return actual_origins[0] + run_sign * max(0.0, radius_deficit)


def _corridor_hold_shift(
    candidates: Sequence[_SettledTurnCandidate],
    origin: float,
    lane_offsets: Mapping[tuple[str, str, str], float],
    ctx: _RoutingCtx,
) -> float:
    """How far a ladder must travel to stand inside its members' corridors.

    A planned turn stands where its ladder's origin puts it, so the origin is
    the only point at which the clearance can be applied.

    The ladder travels rigidly, so one shift has to satisfy every member.
    Where none does, the corridors it crosses are sized for fewer lanes than
    they carry, and the origin stands as the ladder's own geometry states it.
    """
    lo_shift = -math.inf
    hi_shift = math.inf
    for candidate in candidates:
        seated = origin + lane_offsets[candidate.edge_key]
        band = _turn_corridor_band(candidate, seated, ctx)
        if band is None:
            continue
        lo_shift = max(lo_shift, band.lo - seated)
        hi_shift = min(hi_shift, band.hi - seated)
    allowed = resolved_band(lo_shift, hi_shift)
    return 0.0 if allowed is None else allowed.hold(0.0)


def _settled_exit_turns(
    routes: Iterable[RoutedPath],
    ctx: _RoutingCtx,
    pending_plan_ids: frozenset[ExitTurnPlanId],
) -> Mapping[tuple[str, str, str], SettledExitTurn]:
    """Read deferred source turns from the jointly seated route population.

    A route drawn on its corridor record holds its seat: its turn settles
    where it was drawn, and no ladder moves it."""
    if ctx.exit_turns is None or not pending_plan_ids:
        return MappingProxyType({})
    candidates: list[_SettledTurnCandidate] = []

    for route in routes:
        membership = ctx.exit_turns.membership_for_edge(route.edge)
        if membership is None or membership.plan.id not in pending_plan_ids:
            continue
        assignment = membership.assignment
        if assignment is None:
            continue
        allocated_turn = _allocated_turn(
            route, assignment.run_direction, assignment.turn_direction
        )
        if allocated_turn is None:
            continue
        run_direction, turn_direction, rank = allocated_turn
        axis = direction_axis(run_direction).point_index
        launch_coordinate = route.points[rank - 1][axis]
        axis_coordinate = route.points[rank][axis]
        runway = abs(axis_coordinate - launch_coordinate)
        candidates.append(
            _SettledTurnCandidate(
                route=route,
                edge_key=(route.edge.source, route.edge.target, route.line_id),
                heading=_SettledTurnHeading(
                    membership.plan.id,
                    route.edge.source,
                    run_direction,
                    turn_direction,
                    (
                        membership.axis.pinning_group_id
                        if membership.axis is not None
                        else None
                    ),
                ),
                entry_group_id=assignment.entry_group_id,
                rank=rank,
                lane_rank=assignment.source_lane_rank,
                launch_coordinate=launch_coordinate,
                required_runway=(
                    assignment.minimum_runway
                    if assignment.minimum_runway is not None
                    else runway
                ),
                axis_coordinate=axis_coordinate,
                corner_offsets=route.concentric_corner_offsets_by_segment.get(
                    rank, (None, None)
                ),
                validate_corner_radii=EmissionRole.TERMINAL in assignment.roles,
            )
        )
    from nf_metro.layout.routing.centrelines import drawn_on_record

    settled: dict[tuple[str, str, str], SettledExitTurn] = {}
    for candidate in candidates:
        if drawn_on_record(ctx, candidate.edge_key):
            settled[candidate.edge_key] = SettledExitTurn(
                candidate.run_direction,
                candidate.turn_direction,
                candidate.launch_coordinate,
                abs(candidate.axis_coordinate - candidate.launch_coordinate),
                candidate.axis_coordinate,
                candidate.corner_offsets,
                candidate.validate_corner_radii,
            )
    candidates = [c for c in candidates if c.edge_key not in settled]
    ladders = _settled_turn_ladders(candidates)
    members: defaultdict[_SettledTurnLadder, list[_SettledTurnCandidate]] = defaultdict(
        list
    )
    for candidate in candidates:
        members[ladders[(candidate.heading, candidate.entry_group_id)]].append(
            candidate
        )
    lane_offsets: dict[tuple[str, str, str], float] = {}
    for cohort_candidates in members.values():
        lane_index = {
            lane_rank: index
            for index, lane_rank in enumerate(
                sorted({candidate.lane_rank for candidate in cohort_candidates})
            )
        }
        for candidate in cohort_candidates:
            lane_offsets[candidate.edge_key] = (
                right_normal_axis_sign(candidate.turn_direction)
                * lane_index[candidate.lane_rank]
                * ctx.offset_step
            )
    origin_by_ladder: dict[_SettledTurnLadder, float] = {}
    for ladder, cohort_candidates in members.items():
        origin = _ladder_origin(ladder, cohort_candidates, lane_offsets, ctx)
        origin_by_ladder[ladder] = origin + _corridor_hold_shift(
            cohort_candidates, origin, lane_offsets, ctx
        )
    translated_axes = {
        candidate.edge_key: (
            origin_by_ladder[ladders[(candidate.heading, candidate.entry_group_id)]]
            + lane_offsets[candidate.edge_key]
        )
        for candidate in candidates
    }
    reference_axes = {
        ladder: min(
            (translated_axes[candidate.edge_key] for candidate in cohort_candidates),
            key=lambda coordinate: coordinate * ladder.heading.run_direction.sign,
        )
        for ladder, cohort_candidates in members.items()
    }
    for candidate in candidates:
        route = candidate.route
        rank = candidate.rank
        translated_axis = translated_axes[candidate.edge_key]
        existing_bases = route.concentric_corner_bases_by_segment.get(
            rank, (None, None)
        )
        offset_out = (
            candidate.corner_offsets[1]
            if candidate.corner_offsets[1] is not None
            else 0.0
        )
        base_radius_out = (
            existing_bases[1]
            if existing_bases[1] is not None
            else (
                route.curve_radii[rank]
                if route.curve_radii is not None and rank < len(route.curve_radii)
                else ctx.curve_radius
            )
        )
        ladder = ladders[(candidate.heading, candidate.entry_group_id)]
        _reseat_concentric_flanking(
            route,
            rank,
            translated_axis,
            axis=direction_axis(candidate.run_direction).point_index,
            offset_in=translated_axis - reference_axes[ladder],
            offset_out=offset_out,
            base_radius=ctx.curve_radius,
            base_radius_out=base_radius_out,
        )
        settled[candidate.edge_key] = SettledExitTurn(
            candidate.run_direction,
            candidate.turn_direction,
            candidate.launch_coordinate,
            abs(translated_axis - candidate.launch_coordinate),
            translated_axis,
            route.concentric_corner_offsets_by_segment.get(
                rank, candidate.corner_offsets
            ),
            candidate.validate_corner_radii,
        )
    return MappingProxyType(settled)


def _adopt_allocated_pending_paths(
    candidates: Iterable[RoutedPath],
    population: Iterable[RoutedPath],
    ctx: _RoutingCtx,
    pending_plan_ids: frozenset[ExitTurnPlanId],
) -> None:
    """Copy the gap population's final representative onto each pending member."""
    assert ctx.exit_turns is not None
    allocated: dict[tuple[str, str, str], RoutedPath] = {}
    for route in population:
        membership = ctx.exit_turns.membership_for_edge(route.edge)
        if membership is None or membership.plan.id not in pending_plan_ids:
            continue
        assignment = membership.assignment
        if (
            assignment is None
            or _allocated_turn(
                route, assignment.run_direction, assignment.turn_direction
            )
            is None
        ):
            continue
        allocated[(route.edge.source, route.edge.target, route.line_id)] = route
    for route in candidates:
        source = allocated.get((route.edge.source, route.edge.target, route.line_id))
        if source is None or source is route:
            continue
        route.points[:] = source.points
        route.curve_radii = (
            None if source.curve_radii is None else list(source.curve_radii)
        )
        route.gap_slots[:] = source.gap_slots
        route.trunk_slot = source.trunk_slot
        route.concentric_corner_offsets_by_segment = dict(
            source.concentric_corner_offsets_by_segment
        )
        route.concentric_corner_bases_by_segment = dict(
            source.concentric_corner_bases_by_segment
        )


def _route_template(
    edge: Edge,
    family_id: RouteFamilyId,
    ctx: _RoutingCtx,
) -> RoutedPath:
    source, target = ctx.graph.edge_endpoints(edge)
    route = _route_inter_section(
        edge,
        source,
        target,
        ctx,
        planned_family_id=family_id,
    )
    if route is None:
        raise MemberGeometryDeclinedError("canonical family declined its member")
    return route


def _convergence_context_route(
    ctx: _RoutingCtx,
    key: tuple[str, str, str],
    family_id: RouteFamilyId | None,
) -> RoutedPath | None:
    """One convergence-owned leg, emitted solely as gap-population context.

    A gap pass seats a channel on the slot its rank among every co-resident
    stroke earns, so a convergence leg has to reach those passes even though it
    contributes no candidate: a rank read from the candidates alone is a
    different rank, and freezing the channel makes it permanent.
    """
    edge = ctx.edge_by_key.get(key)
    if edge is None or family_id is None:
        return None
    return _route_template(edge, family_id, ctx)


def _typed_id(factory: Callable[[str], _IdT], value: str | None) -> _IdT | None:
    """*value* read into its own id space, leaving an absent id absent.

    A route carries its ids as bare strings while a plan record names the space
    each belongs to, so one conversion serves every crossing between the two.
    """
    return None if value is None else factory(value)


def _complete_concentric_corner_description(
    route: RoutedPath,
) -> tuple[
    dict[int, tuple[float | None, float | None]],
    dict[int, tuple[float | None, float | None]],
]:
    """Describe every frozen radius through the standard corner inputs."""
    offsets = dict(route.concentric_corner_offsets_by_segment)
    bases = dict(route.concentric_corner_bases_by_segment)
    for radius_index, radius in enumerate(route.curve_radii or ()):
        prev, corner, nxt = route.points[radius_index : radius_index + 3]
        primary_rank = radius_index + 1
        offset = offsets.get(primary_rank, (None, None))[0]
        base_radius = bases.get(primary_rank, (None, None))[0]
        if (
            offset is None
            or base_radius is None
            or abs(
                concentric_corner_radius_at(
                    prev,
                    corner,
                    nxt,
                    offset,
                    base_radius,
                )
                - radius
            )
            > COORD_TOLERANCE_FINE
        ):
            offset = 0.0
            base_radius = radius
        for segment_rank, tuple_index in (
            (radius_index, 1),
            (radius_index + 1, 0),
        ):
            if not 0 < segment_rank < len(route.points) - 1:
                continue
            pair = list(offsets.get(segment_rank, (None, None)))
            references = list(bases.get(segment_rank, (None, None)))
            pair[tuple_index] = offset
            references[tuple_index] = base_radius
            offsets[segment_rank] = (pair[0], pair[1])
            bases[segment_rank] = (references[0], references[1])
    return offsets, bases


def _semantic_corner_template(
    route: RoutedPath,
) -> tuple[
    tuple[float, ...] | None,
    tuple[tuple[int, tuple[float | None, float | None]], ...],
    tuple[tuple[int, tuple[float | None, float | None]], ...],
]:
    offsets, bases = _complete_concentric_corner_description(route)
    return (
        None if route.curve_radii is None else tuple(route.curve_radii),
        tuple(sorted(offsets.items())),
        tuple(sorted(bases.items())),
    )


def _located_gap_channels(
    route: RoutedPath, graph: MetroGraph
) -> tuple[tuple[RouteMemberGapChannel, ...], tuple[GapSlot, ...]]:
    """*route*'s distinct located gap channels, and its slots localized."""
    channels: list[RouteMemberGapChannel] = []
    channel_claims: set[tuple[int, int, int | None, Direction]] = set()
    localized_slots: list[GapSlot] = []
    for slot in route.gap_slots:
        located = _locate_slot_channel_with_slot(route, slot, graph)
        if located is None:
            localized_slots.append(slot)
            continue
        channel, localized_slot = located
        localized_slots.append(localized_slot)
        claim = (
            channel.idx,
            localized_slot.gap_lo_col,
            localized_slot.row,
            localized_slot.direction,
        )
        if claim in channel_claims:
            continue
        channel_claims.add(claim)
        channels.append(
            RouteMemberGapChannel(
                channel.idx,
                route.points[channel.idx],
                route.points[channel.idx + 1],
                localized_slot.gap_lo_col,
                localized_slot.row,
                localized_slot.direction,
            )
        )
    return tuple(channels), tuple(localized_slots)


def _freeze_plan(
    scaffold: RouteSemanticScaffold,
    candidate: _MemberCandidate,
    ctx: _RoutingCtx,
    reservation_ids_by_member: Mapping[EmissionMemberId, tuple[str, ...]],
    *,
    owns_complete_path: bool = False,
) -> RouteMemberGeometryPlan:
    route = candidate.route
    family_id = candidate.family_id
    system_id = candidate.system_id
    resolved = route_resolved_edge(route)
    member_id = scaffold.member_id_by_edge[resolved]
    channels, localized_slots = _located_gap_channels(route, ctx.graph)
    plan_id = _member_geometry_plan_id(scaffold, candidate)
    corner_offsets, corner_bases = _complete_concentric_corner_description(route)
    return RouteMemberGeometryPlan(
        plan_id,
        system_id,
        member_id,
        resolved,
        candidate.connector_ids,
        family_id,
        tuple(route.points),
        None if route.curve_radii is None else tuple(route.curve_radii),
        route.offset_regime,
        route.normalize_exempt,
        localized_slots,
        route.trunk_slot,
        channels,
        tuple(sorted(corner_offsets.items())),
        tuple(sorted(corner_bases.items())),
        exit_turn_plan_id=_typed_id(ExitTurnPlanId, route.exit_turn_plan_id),
        exit_turn_member_id=_typed_id(EmissionMemberId, route.exit_turn_member_id),
        exit_turn_family_id=route.exit_turn_family_id,
        exit_turn_axis_id=_typed_id(ExitTurnAxisId, route.exit_turn_axis_id),
        exit_turn_segment_rank=route.exit_turn_segment_rank,
        exit_lane_transition_plan_id=_typed_id(
            ExitTurnPlanId, route.exit_lane_transition_plan_id
        ),
        source_turnout=route.source_turnout,
        fan_plan_id=_typed_id(FanPlanId, route.fan_plan_id),
        fan_route_emitter=route.fan_route_emitter,
        consumed_reservation_ids=reservation_ids_by_member.get(member_id, ()),
        owns_complete_path=owns_complete_path,
    )


def _short_destination_clearance_requirement(
    graph: MetroGraph,
    port_id: str,
    owner_id: RouteSystemId,
    shortfall: float,
) -> BoundaryClearanceRequirement | None:
    target = graph.section_for_port(graph.ports[port_id])
    boundary = target.grid_row
    if boundary < 1:
        return None
    negative = tuple(
        section
        for section in graph.sections.values()
        if section.grid_row + section.grid_row_span <= boundary
    )
    if not negative:
        return None
    negative_edge = max(section.bbox_y + section.bbox_h for section in negative)
    blockers = tuple(
        sorted(
            section.id
            for section in negative
            if abs(section.bbox_y + section.bbox_h - negative_edge) <= COORD_TOLERANCE
        )
    )
    current = measured_distance(negative_edge, target.bbox_y)
    return BoundaryClearanceRequirement(
        SettlementAxis.ROW,
        boundary,
        str(owner_id),
        current + shortfall,
        blockers,
        (target.id,),
        f"route system {owner_id} same-destination corner runway",
    )


_BoundaryRequirementKey = tuple[
    SettlementAxis,
    int,
    str,
    tuple[str, ...],
    tuple[str, ...],
    BoundaryClearanceRequirementKind,
]


def _record_boundary_clearance_requirement(
    requirements: dict[_BoundaryRequirementKey, BoundaryClearanceRequirement],
    requirement: BoundaryClearanceRequirement,
) -> None:
    """Keep section-pair demands independent and coalesce exact duplicates.

    The key names ``axis`` and ``kind`` alongside the section pair so
    same-numbered boundaries on different axes never collapse into one entry
    that silently keeps only the first requirement's typed identity.
    """
    key = (
        requirement.axis,
        requirement.boundary,
        requirement.owner_id,
        requirement.negative_section_ids,
        requirement.positive_section_ids,
        requirement.kind,
    )
    current = requirements.setdefault(key, requirement)
    requirements[key] = replace(
        current,
        required=max(current.required, requirement.required),
    )


def _plan_source_turnouts(
    routes: Sequence[RoutedPath],
    graph: MetroGraph,
    curve_radius: float,
) -> None:
    """Freeze cross-member source curves for vertical arms of hidden forks."""
    incoming_by_line_target: defaultdict[tuple[str, str], list[RoutedPath]] = (
        defaultdict(list)
    )
    outgoing_by_line_source: defaultdict[tuple[str, str], list[RoutedPath]] = (
        defaultdict(list)
    )
    routes_by_source: defaultdict[str, list[RoutedPath]] = defaultdict(list)
    for route in routes:
        incoming_by_line_target[route.line_id, route.edge.target].append(route)
        outgoing_by_line_source[route.line_id, route.edge.source].append(route)
        routes_by_source[route.edge.source].append(route)

    candidates: list[_SourceTurnoutCandidate] = []
    for route in routes:
        if not route.is_inter_section or len(route.points) < 2:
            continue
        source = graph.stations.get(route.edge.source)
        target_port = graph.ports.get(route.edge.target)
        outgoing_direction = segment_direction(route.points[0], route.points[1])
        if (
            source is None
            or route.edge.source not in graph.junction_ids
            or not source.is_port
            or bool(source.label)
            or target_port is None
            or not target_port.is_entry
            or target_port.side not in (PortSide.TOP, PortSide.BOTTOM)
            or outgoing_direction not in (Direction.U, Direction.D)
        ):
            continue
        incoming = tuple(
            candidate
            for candidate in incoming_by_line_target[route.line_id, route.edge.source]
            if len(candidate.points) >= 2
            and _points_coincide(candidate.points[-1], route.points[0])
            and segment_direction(candidate.points[-2], candidate.points[-1])
            in (Direction.R, Direction.L)
        )
        if len(incoming) != 1:
            continue
        incoming_direction = segment_direction(
            incoming[0].points[-2], incoming[0].points[-1]
        )
        assert incoming_direction in (Direction.R, Direction.L)
        horizontal_siblings = tuple(
            candidate
            for candidate in outgoing_by_line_source[route.line_id, route.edge.source]
            if candidate is not route
            and len(candidate.points) >= 2
            and _points_coincide(candidate.points[0], route.points[0])
            and segment_direction(candidate.points[0], candidate.points[1])
            in (Direction.R, Direction.L)
        )
        continuing = tuple(
            candidate
            for candidate in horizontal_siblings
            if segment_direction(candidate.points[0], candidate.points[1])
            is incoming_direction
        )
        if horizontal_siblings and not continuing:
            continue
        selected = (
            min(continuing, key=lambda candidate: candidate.edge.target)
            if continuing
            else None
        )
        candidates.append(
            _SourceTurnoutCandidate(
                route,
                incoming[0],
                selected,
                incoming_direction,
                outgoing_direction,
            )
        )

    grouped: defaultdict[
        tuple[str, Direction, Direction], list[_SourceTurnoutCandidate]
    ] = defaultdict(list)
    for candidate in candidates:
        grouped[
            (
                candidate.route.edge.source,
                candidate.incoming_direction,
                candidate.outgoing_direction,
            )
        ].append(candidate)

    direction_vectors = {
        Direction.R: (1.0, 0.0),
        Direction.L: (-1.0, 0.0),
        Direction.U: (0.0, -1.0),
        Direction.D: (0.0, 1.0),
    }
    for members in grouped.values():
        incoming_vector = direction_vectors[members[0].incoming_direction]
        outgoing_vector = direction_vectors[members[0].outgoing_direction]
        radius_axis = (
            incoming_vector[0] - outgoing_vector[0],
            incoming_vector[1] - outgoing_vector[1],
        )
        peer_projections = [
            (route.points[0][0] * radius_axis[0])
            + (route.points[0][1] * radius_axis[1])
            for route in routes_by_source[members[0].route.edge.source]
            if len(route.points) >= 2
            and segment_direction(route.points[0], route.points[1])
            is members[0].outgoing_direction
            and any(
                len(incoming.points) >= 2
                and _points_coincide(incoming.points[-1], route.points[0])
                and segment_direction(incoming.points[-2], incoming.points[-1])
                is members[0].incoming_direction
                for incoming in incoming_by_line_target[
                    route.line_id, route.edge.source
                ]
            )
        ]
        projections = [
            (member.route.points[0][0] * radius_axis[0])
            + (member.route.points[0][1] * radius_axis[1])
            for member in members
        ]
        minimum = min(peer_projections)
        radii = [
            curve_radius + (projection - minimum) / 2.0 for projection in projections
        ]
        centres = [
            (
                member.route.points[0][0] - radius * radius_axis[0],
                member.route.points[0][1] - radius * radius_axis[1],
            )
            for member, radius in zip(members, radii, strict=True)
        ]
        if any(not _points_coincide(centre, centres[0]) for centre in centres[1:]):
            continue
        maximum_radius = max(radii)
        if any(
            member.continuing is not None
            and math.dist(member.continuing.points[0], member.continuing.points[1])
            < maximum_radius
            for member in members
        ):
            continue
        if any(
            math.dist(member.incoming.points[-2], member.incoming.points[-1]) < radius
            or math.dist(member.route.points[0], member.route.points[1]) < radius
            for member, radius in zip(members, radii, strict=True)
        ):
            continue
        for member, radius in zip(members, radii, strict=True):
            member.route.source_turnout = SourceTurnout(
                member.incoming.edge.source,
                (
                    member.continuing.edge.target
                    if member.continuing is not None
                    else None
                ),
                member.incoming_direction,
                member.outgoing_direction,
                radius,
            )


def _settle_plannable_short_destination_cohorts(
    routes: list[RoutedPath],
    graph: MetroGraph,
    ctx: _RoutingCtx,
    scaffold: RouteSemanticScaffold,
    *,
    allow_clearance_requirements: bool,
) -> tuple[
    Mapping[tuple[str, str, str], SettledExitTurn],
    tuple[BoundaryClearanceRequirement, ...],
]:
    """Publish the row demand of complete short-run cohorts too short for
    their corners, with the exit turns their members draw."""
    settled_turns: dict[tuple[str, str, str], SettledExitTurn] = {}
    if not allow_clearance_requirements:
        return MappingProxyType(settled_turns), ()

    def settled_turn(
        route: RoutedPath,
        assignment: ExitTurnAssignment,
        points: Sequence[tuple[float, float]],
    ) -> SettledExitTurn:
        assert assignment.run_direction is not None
        assert assignment.turn_direction is not None
        assert assignment.minimum_runway is not None
        rank = len(points) - 3
        return SettledExitTurn(
            assignment.run_direction,
            assignment.turn_direction,
            points[rank - 1][0],
            assignment.minimum_runway,
            points[rank][0],
            route.concentric_corner_offsets_by_segment.get(rank, (None, None)),
            False,
        )

    requirements: dict[_BoundaryRequirementKey, BoundaryClearanceRequirement] = {}
    for bundle in iter_plannable_short_same_destination_bundles(
        routes,
        graph,
        ctx.offset_step,
        ctx.curve_radius,
        require_short_overlap=False,
    ):
        resolved = tuple(route_resolved_edge(route) for route, _tail in bundle.entries)
        system_ids = {scaffold.system_for_edge(edge) for edge in resolved}
        if len(system_ids) != 1:
            continue
        system_id = next(iter(system_ids))
        slots = same_destination_approach_slots(bundle, graph, ctx.offset_step)
        cohort_member_ids = {scaffold.member_id_by_edge[edge] for edge in resolved}
        replannable_plan_ids: set[str] = set()
        memberships = {}
        if ctx.exit_turns is not None:
            for route, _tail in bundle.entries:
                membership = ctx.exit_turns.membership_for_edge(route.edge)
                if membership is None or membership.axis is None:
                    continue
                assignment = membership.assignment
                if (
                    assignment is not None
                    and membership.axis.claimant_member_ids == (membership.member_id,)
                    and membership.member_id in cohort_member_ids
                    and assignment.run_direction in {Direction.R, Direction.L}
                    and assignment.turn_direction in {Direction.U, Direction.D}
                    and route.exit_turn_segment_rank == len(route.points) - 3
                ):
                    replannable_plan_ids.add(str(membership.plan.id))
                    memberships[id(route)] = membership
        proposals = feasible_same_destination_approach_proposals(
            graph,
            routes,
            bundle,
            slots,
            movable_route_ids=frozenset(id(route) for route, _tail in bundle.entries),
            replannable_exit_turn_plan_ids=frozenset(replannable_plan_ids),
        )
        if proposals is None:
            continue

        vertical_lo = max(
            min(tail.trunk_y, tail.port_y) for tail in bundle.per_line.values()
        )
        vertical_hi = min(
            max(tail.trunk_y, tail.port_y) for tail in bundle.per_line.values()
        )
        shortfall = 2 * ctx.curve_radius - (vertical_hi - vertical_lo)
        if shortfall <= COORD_TOLERANCE:
            continue
        requirement = _short_destination_clearance_requirement(
            graph, bundle.port_id, system_id, shortfall
        )
        if requirement is None:
            continue
        _record_boundary_clearance_requirement(requirements, requirement)
        for proposal in proposals:
            route = proposal.route
            membership = memberships.get(id(route))
            if membership is None or membership.assignment is None:
                continue
            settled_turns[(route.edge.source, route.edge.target, route.line_id)] = (
                settled_turn(route, membership.assignment, route.points)
            )
    return MappingProxyType(settled_turns), tuple(
        requirements[key] for key in sorted(requirements)
    )


def build_member_geometry_execution(
    graph: MetroGraph,
    ctx: _RoutingCtx,
    scaffold: RouteSemanticScaffold,
    *,
    family_by_edge: Mapping[ResolvedEdge, RouteFamilyId],
    convergence_plans: tuple[ConvergencePlan, ...] = (),
    complete_path_system_ids: frozenset[RouteSystemId] = frozenset(),
    reservation_ids_by_member: Mapping[EmissionMemberId, tuple[str, ...]] | None = None,
    pending_exit_turn_plan_ids: frozenset[ExitTurnPlanId] = frozenset(),
    settled_exit_turn_plan_ids: frozenset[ExitTurnPlanId] = frozenset(),
    allow_clearance_requirements: bool = False,
) -> MemberGeometryExecution:
    """Freeze each eligible non-convergence member's sole production template."""
    cohort_settled_turns: Mapping[tuple[str, str, str], SettledExitTurn] = (
        MappingProxyType({})
    )
    clearance_requirements: tuple[BoundaryClearanceRequirement, ...] = ()
    convergence_edges = frozenset(
        edge
        for plan in convergence_plans
        if plan.disposition is ConvergenceDisposition.PLANNED
        for edge in plan.resolved_member_edges
    )
    reservation_ids = reservation_ids_by_member or {}
    candidates: list[_MemberCandidate] = []
    context_routes: list[RoutedPath] = []
    failures: dict[RouteSystemId, str] = {}
    edges_by_system: dict[RouteSystemId, list[ResolvedEdge]] = defaultdict(list)
    for resolved in scaffold.edge_order:
        edges_by_system[scaffold.system_for_edge(resolved)].append(resolved)
    built_start = len(ctx.built_routes)
    try:
        for system_id in scaffold.ordered_system_ids:
            system_edges = tuple(edges_by_system.get(system_id, ()))
            system_start = len(ctx.built_routes)
            system_candidates: list[_MemberCandidate] = []
            for resolved in system_edges:
                key = (resolved.source, resolved.target, resolved.line_id)
                if resolved in convergence_edges:
                    context = _convergence_context_route(
                        ctx, key, family_by_edge.get(resolved)
                    )
                    if context is not None:
                        context_routes.append(context)
                    continue
                edge = ctx.edge_by_key.get(key)
                if edge is None:
                    failures[system_id] = "missing-emission-edge"
                    break
                family_id = family_by_edge.get(resolved)
                if family_id is None:
                    failures[system_id] = "missing-production-family"
                    break
                try:
                    route = _route_template(edge, family_id, ctx)
                except MemberGeometryDeclinedError:
                    failures[system_id] = "canonical-template-declined-member"
                    break
                carrier_id, connector_ids = _member_candidate_identity(
                    resolved, scaffold
                )
                system_candidates.append(
                    _MemberCandidate(
                        route,
                        family_id,
                        system_id,
                        carrier_id,
                        connector_ids,
                    )
                )
                ctx.built_routes.append(route)
            if system_id not in failures:
                candidates.extend(system_candidates)
                continue

            del ctx.built_routes[system_start:]

        candidate_routes = [candidate.route for candidate in candidates]
        # Each channel pass ranks a gap over its whole population, and the freeze
        # makes that rank permanent, so the immutable convergence strokes travel
        # with the candidates rather than being discovered after the fact.
        member_population = [*candidate_routes, *context_routes]
        deferred_exit_turn_ownership: list[
            tuple[RoutedPath, str | None, int | None]
        ] = []
        if settled_exit_turn_plan_ids:
            for route in candidate_routes:
                if route.exit_turn_plan_id not in settled_exit_turn_plan_ids:
                    continue
                deferred_exit_turn_ownership.append(
                    (route, route.exit_turn_axis_id, route.exit_turn_segment_rank)
                )
                route.exit_turn_axis_id = None
                route.exit_turn_segment_rank = None
        allocation_population = (
            [*ctx.built_routes[built_start:], *context_routes]
            if pending_exit_turn_plan_ids
            else member_population
        )
        normalization_population = member_population
        cohort_settled_turns, clearance_requirements = (
            _settle_plannable_short_destination_cohorts(
                normalization_population,
                graph,
                ctx,
                scaffold,
                allow_clearance_requirements=allow_clearance_requirements,
            )
        )
        if pending_exit_turn_plan_ids:
            allocated_turns = _settled_exit_turns(
                allocation_population,
                ctx,
                pending_exit_turn_plan_ids,
            )
            _adopt_allocated_pending_paths(
                candidate_routes,
                allocation_population,
                ctx,
                pending_exit_turn_plan_ids,
            )
        else:
            allocated_turns = MappingProxyType({})
        settled_exit_turns = MappingProxyType(
            {**allocated_turns, **cohort_settled_turns}
        )
        for route, axis_id, segment_rank in deferred_exit_turn_ownership:
            route.exit_turn_axis_id = axis_id
            route.exit_turn_segment_rank = segment_rank
        _size_concentric_cohorts(
            normalization_population,
            ctx.curve_radius,
            ctx.station_offsets or {},
            ctx.offset_step,
            respect_owned_corners=False,
            cross_edge=CrossEdgeNesting(),
        )
        _plan_source_turnouts(normalization_population, graph, ctx.curve_radius)
        # The freeze is the last word on an owned route's radii, and a
        # post-emission pass skips a frozen or owned route, so the concentric
        # fans a per-corner reference seated off the floor are re-anchored to
        # the corner radius here, before the plan captures them.
        _reanchor_concentric_corner_fans(
            normalization_population, ctx.station_offsets or {}, ctx.curve_radius
        )
        _restore_clear_planned_landing_radii(normalization_population, ctx.curve_radius)
        semantic_corner_templates = {
            route_resolved_edge(route): _semantic_corner_template(route)
            for route in normalization_population
        }
        plans = tuple(
            _freeze_plan(
                scaffold,
                candidate,
                ctx,
                reservation_ids,
                owns_complete_path=candidate.system_id in complete_path_system_ids,
            )
            for candidate in candidates
        )
        semantic_corner_templates.update(
            {
                plan.edge: (
                    plan.curve_radii,
                    plan.concentric_corner_offsets_by_segment,
                    plan.concentric_corner_bases_by_segment,
                )
                for plan in plans
            }
        )
    finally:
        del ctx.built_routes[built_start:]

    return MemberGeometryExecution(
        plans,
        MappingProxyType(failures),
        MappingProxyType({plan.edge: plan for plan in plans}),
        settled_exit_turns,
        MappingProxyType(semantic_corner_templates),
        clearance_requirements,
    )


def settle_member_geometry_corner_cohorts(
    execution: MemberGeometryExecution,
    scaffold: RouteSemanticScaffold,
    family_by_edge: Mapping[ResolvedEdge, RouteFamilyId],
    ctx: _RoutingCtx,
) -> MemberGeometryExecution:
    """Freeze exact same-line corner cohorts after every geometry owner settles."""
    routes: list[RoutedPath] = []
    plan_by_edge = {plan.edge: plan for plan in execution.plans}
    built_start = len(ctx.built_routes)
    try:
        for resolved in scaffold.edge_order:
            if resolved not in execution._semantic_corner_templates:
                continue
            edge = ctx.edge_by_key.get(
                (resolved.source, resolved.target, resolved.line_id)
            )
            family_id = family_by_edge.get(resolved)
            if edge is None or family_id is None:
                continue
            plan = plan_by_edge.get(resolved)
            route = (
                fresh_member_route(plan, edge)
                if plan is not None
                else _route_template(edge, family_id, ctx)
            )
            execution.apply_semantic_corner_template(route)
            routes.append(route)
            ctx.built_routes.append(route)
        _unify_coincident_corner_radii(routes, include_owned=True)
    finally:
        del ctx.built_routes[built_start:]

    route_by_edge = {route_resolved_edge(route): route for route in routes}
    plans = tuple(
        replace(
            plan,
            curve_radii=(
                None
                if route_by_edge[plan.edge].curve_radii is None
                else tuple(route_by_edge[plan.edge].curve_radii or ())
            ),
            concentric_corner_offsets_by_segment=tuple(
                sorted(
                    route_by_edge[
                        plan.edge
                    ].concentric_corner_offsets_by_segment.items()
                )
            ),
            concentric_corner_bases_by_segment=tuple(
                sorted(
                    route_by_edge[plan.edge].concentric_corner_bases_by_segment.items()
                )
            ),
        )
        for plan in execution.plans
    )
    templates = dict(execution._semantic_corner_templates)
    templates.update(
        {
            resolved: _semantic_corner_template(route)
            for resolved, route in route_by_edge.items()
        }
    )
    templates.update(
        {
            plan.edge: (
                plan.curve_radii,
                plan.concentric_corner_offsets_by_segment,
                plan.concentric_corner_bases_by_segment,
            )
            for plan in plans
        }
    )
    return MemberGeometryExecution(
        plans,
        execution.failure_reasons,
        MappingProxyType({plan.edge: plan for plan in plans}),
        execution.settled_exit_turns,
        MappingProxyType(templates),
        execution.clearance_requirements,
    )


def _restore_clear_planned_landing_radii(
    routes: Sequence[RoutedPath], curve_radius: float
) -> None:
    """Give a settled fan landing its standard curve when its runway permits."""
    by_plan: defaultdict[str, list[RoutedPath]] = defaultdict(list)
    for route in routes:
        if route.exit_turn_plan_id is not None:
            by_plan[route.exit_turn_plan_id].append(route)
    for members in by_plan.values():
        if len({route.line_id for route in members}) < 2:
            continue
        for route in members:
            rank = route.exit_turn_segment_rank
            if (
                rank is None
                or route.curve_radii is None
                or rank >= len(route.curve_radii)
                or route.curve_radii[rank] >= curve_radius - COORD_TOLERANCE_FINE
            ):
                continue
            desired = list(route.curve_radii)
            desired[rank] = curve_radius
            if (
                resolve_curve_radius_at(route.points, desired, rank)
                < curve_radius - COORD_TOLERANCE_FINE
            ):
                continue
            route.record_concentric_corner(rank, 0.0, curve_radius)
            route.curve_radii[rank] = curve_radius


def fresh_member_route(plan: RouteMemberGeometryPlan, edge: Edge) -> RoutedPath:
    """Materialise a normalizable path carrying its immutable owned segments."""
    route = RoutedPath(
        edge,
        edge.line_id,
        list(plan.points),
        is_inter_section=True,
        curve_radii=None if plan.curve_radii is None else list(plan.curve_radii),
        offset_regime=plan.offset_regime,
        normalize_exempt=plan.normalize_exempt,
        gap_slots=list(plan.gap_slots),
        trunk_slot=plan.trunk_slot,
        concentric_corner_offsets_by_segment=dict(
            plan.concentric_corner_offsets_by_segment
        ),
        concentric_corner_bases_by_segment=dict(
            plan.concentric_corner_bases_by_segment
        ),
        exit_turn_plan_id=plan.exit_turn_plan_id,
        exit_turn_member_id=plan.exit_turn_member_id,
        exit_turn_family_id=plan.exit_turn_family_id,
        exit_turn_axis_id=plan.exit_turn_axis_id,
        fan_plan_id=plan.fan_plan_id,
        fan_route_emitter=plan.fan_route_emitter,
        exit_turn_segment_rank=plan.exit_turn_segment_rank,
        exit_lane_transition_plan_id=plan.exit_lane_transition_plan_id,
        source_turnout=plan.source_turnout,
        member_geometry_plan_id=str(plan.id),
        route_system_owned_segment_ranks=plan.owned_segment_ranks,
    )
    return route


def validate_member_geometry_emission(
    routes: list[RoutedPath], execution: MemberGeometryExecution
) -> None:
    """Require every emitted member to retain its owned geometry.

    The plan owns each owned segment's points, every gap channel and the corner
    radii beside them, so a later pass that moves any of them is a second owner
    of a planned coordinate.
    """
    for route in routes:
        plan = execution.plan_for_edge(route.edge)
        if plan is None:
            continue
        if tuple(route.route_system_owned_segment_ranks) != plan.owned_segment_ranks:
            raise RuntimeError(f"member geometry plan {plan.id} lost channel ownership")
        for channel in plan.gap_channels:
            actual = tuple(
                route.points[channel.segment_rank : channel.segment_rank + 2]
            )
            if actual != (channel.start, channel.end):
                raise RuntimeError(
                    f"member geometry plan {plan.id} channel geometry changed"
                )
        for mismatch in _owned_segment_mismatches(route, plan):
            raise RuntimeError(mismatch)
        radii = route.curve_radii or ()
        planned_radii = plan.curve_radii or ()
        for channel in plan.gap_channels:
            offsets = route.concentric_corner_offsets_by_segment.get(
                channel.segment_rank
            )
            bases = route.concentric_corner_bases_by_segment.get(channel.segment_rank)
            first_radius_index = max(0, channel.segment_rank - 1)
            for radius_index in range(
                first_radius_index,
                min(channel.segment_rank + 1, len(planned_radii)),
            ):
                input_index = radius_index - (channel.segment_rank - 1)
                if radius_index >= len(radii):
                    raise RuntimeError(
                        f"member geometry plan {plan.id} lost corner radius at index "
                        f"{radius_index}"
                    )
                offset = None if offsets is None else offsets[input_index]
                base = None if bases is None else bases[input_index]
                if offsets is None or bases is None or offset is None or base is None:
                    raise RuntimeError(
                        f"member geometry plan {plan.id} corner radius at index "
                        f"{radius_index} has no concentric inputs"
                    )
                if radius_index + 2 >= len(route.points):
                    raise RuntimeError(
                        f"member geometry plan {plan.id} corner radius at index "
                        f"{radius_index} has no complete corner points"
                    )
                previous, corner, following = route.points[
                    radius_index : radius_index + 3
                ]
                expected_radius = concentric_corner_radius_at(
                    previous,
                    corner,
                    following,
                    offset,
                    base_radius=base,
                )
                actual_radius = radii[radius_index]
                if abs(actual_radius - expected_radius) > COORD_TOLERANCE_FINE:
                    raise RuntimeError(
                        f"member geometry plan {plan.id} corner radius "
                        f"{actual_radius!r} at index {radius_index} differs from "
                        f"its concentric radius {expected_radius!r}"
                    )
        planned_offsets = dict(plan.concentric_corner_offsets_by_segment)
        planned_bases = dict(plan.concentric_corner_bases_by_segment)
        for radius_index in range(len(planned_radii)):
            if not _owns_corner(plan, radius_index):
                continue
            for mismatch in _owned_corner_radius_mismatches(route, plan, radius_index):
                raise RuntimeError(mismatch)
            for segment_rank, tuple_index in (
                (radius_index, 1),
                (radius_index + 1, 0),
            ):
                expected_offset = planned_offsets.get(segment_rank, (None, None))[
                    tuple_index
                ]
                actual_offset = route.concentric_corner_offsets_by_segment.get(
                    segment_rank, (None, None)
                )[tuple_index]
                expected_base = planned_bases.get(segment_rank, (None, None))[
                    tuple_index
                ]
                actual_base = route.concentric_corner_bases_by_segment.get(
                    segment_rank, (None, None)
                )[tuple_index]
                if actual_offset != expected_offset or actual_base != expected_base:
                    raise RuntimeError(
                        f"member geometry plan {plan.id} owned corner inputs changed "
                        f"at index {radius_index}"
                    )


def owned_geometry_mismatches(
    route: RoutedPath, plan: RouteMemberGeometryPlan
) -> list[str]:
    """Every owned segment point and owned corner radius *route* draws off *plan*."""
    return [
        *_owned_segment_mismatches(route, plan),
        *(
            mismatch
            for radius_index in range(len(plan.curve_radii or ()))
            if _owns_corner(plan, radius_index)
            for mismatch in _owned_corner_radius_mismatches(route, plan, radius_index)
        ),
    ]


def _owns_corner(plan: RouteMemberGeometryPlan, radius_index: int) -> bool:
    return any(
        owned_rank in plan.owned_segment_ranks
        for owned_rank in (radius_index, radius_index + 1)
    )


def _owned_segment_mismatches(
    route: RoutedPath, plan: RouteMemberGeometryPlan
) -> Iterator[str]:
    for rank in plan.owned_segment_ranks:
        if tuple(route.points[rank : rank + 2]) != plan.points[rank : rank + 2]:
            yield (
                f"member geometry plan {plan.id} owned segment {rank} geometry changed"
            )


def _owned_corner_radius_mismatches(
    route: RoutedPath, plan: RouteMemberGeometryPlan, radius_index: int
) -> Iterator[str]:
    radii = route.curve_radii or ()
    planned_radius = (plan.curve_radii or ())[radius_index]
    if radius_index >= len(radii):
        yield (
            f"member geometry plan {plan.id} lost owned corner radius at "
            f"index {radius_index}"
        )
        return
    if abs(radii[radius_index] - planned_radius) > COORD_TOLERANCE_FINE:
        yield (
            f"member geometry plan {plan.id} owned corner radius changed "
            f"at index {radius_index}"
        )


def _departure(route: RoutedPath) -> tuple[str, Direction | None]:
    return route.edge.source, segment_direction(route.points[0], route.points[1])
