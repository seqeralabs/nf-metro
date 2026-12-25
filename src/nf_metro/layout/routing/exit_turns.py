"""Whole-group source-turn planning before inter-section route emission."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import TypeVar

from nf_metro.layout.constants import COORD_TOLERANCE, COORD_TOLERANCE_FINE
from nf_metro.layout.corridor_plan import (
    CorridorShape,
    decided_rise_direction,
    decided_shape,
)
from nf_metro.layout.geometry import axis_split, lanes_run_along_y
from nf_metro.layout.lane_plan import gap_counter_runners
from nf_metro.layout.pass_metrics import min_straight_edge
from nf_metro.layout.route_plan import (
    CoordinateRegime,
    DemandAxis,
    DemandId,
    DemandKind,
    EmissionMemberId,
    EmissionRole,
    ExitLaneOrderSource,
    ExitLaneTransition,
    ExitLaneTransitionPlacement,
    ExitSourceLane,
    ExitTurnAssignment,
    ExitTurnAxis,
    ExitTurnAxisId,
    ExitTurnDisposition,
    ExitTurnPlan,
    ExitTurnPlanId,
    GridSpan,
    KeepOutClass,
    ResolvedEndpointGroup,
    RoutePlan,
    RoutePlanDiagnostic,
    RoutePlanProvenance,
    RouteSemanticScaffold,
    RouteSystemId,
    SharedReference,
    SharedReferenceId,
    SharedReferenceKind,
    SymbolicDemand,
    _member_roles,
    _plan_provenance,
    build_route_semantic_scaffold,
    exit_turn_coordinate_cohorts,
    grid_span_for_sections,
    ordered_turn_coordinate_span,
    ordered_unique,
    reservation_decision_refs,
    turn_handedness,
)
from nf_metro.layout.routing.centrelines import (
    drawn_on_record,
    gather_tapered_bundle,
    route_lane_transition,
    run_seats,
    seated_route,
)
from nf_metro.layout.routing.common import (
    EXIT_SIDE_DIRECTION,
    Direction,
    OffsetRegime,
    RoutedPath,
    apply_route_offsets,
    column_gap_edges,
    horizontal_direction,
    right_normal_axis_sign,
    segment_direction,
    vertical_direction,
)
from nf_metro.layout.routing.context import (
    _RoutingCtx,
    _tb_x_offset,
    fan_turning_slots,
    slot_is_available,
)
from nf_metro.layout.routing.families import (
    LANDING_POINT_SETTLED_LATER_FAMILY_VALUES,
    RouteFamilyId,
)
from nf_metro.layout.routing.inter_section_handlers import (
    BELOW_SHAPES,
    LEFT_ENTRY_SHAPES,
    PACKED_CELL_SAME_ROW_SHAPES,
    _around_section_below_geometry,
    _around_stack_geometry,
    _bottom_exit_junction_exit_port,
    _bottom_exit_junction_geometry,
    _build_inter_facts,
    _bypass_geometry,
    _BypassGeometry,
    _inter_section_rule_for_family,
    _InterFacts,
    _junction_exit_lane_x,
    _l_shape_fan_source_turn,
    _l_shape_mid_x,
    _left_entry_band_hop_source_seam,
    _left_entry_gap_above_geometry,
    _left_entry_over_top_geometry,
    _left_entry_wrap_geometry,
    _merge_branch_lead_x,
    _merge_trunk_enters_perpendicular,
    _perp_entry_l_geometry,
    _perp_exit_geometry,
    _perp_exit_over_geometry,
    _PerpExitGeometry,
    _right_entry_below_channel_y,
    _right_entry_cross_row_channel_y,
    _right_entry_over_top_geometry,
    _right_entry_wrap_geometry,
    _SourceSeam,
    _tb_bottom_exit_geometry,
    _wrap_fan_geometry,
    bypass_line_draws_a_chained_trunk,
    cellmate_gap_drop_column,
    classify_inter_section_family,
    draws_over_top_loop,
    left_exit_around_below_geometry,
    loops_round_right_entry,
    packed_cell_handoff_carrier,
    perp_exit_farside_entry_wrap_geometry,
    restacked_seam,
    seated_bypass_descent,
    seated_left_exit_under_target_seam,
    u_bypass_descent_geometry,
)
from nf_metro.layout.routing.normalize import (
    _reseat_concentric_flanking,
)
from nf_metro.layout.routing.orientation import (
    direction_axis,
    direction_vector,
    get_point_coordinate,
    lateral_axis,
)
from nf_metro.layout.routing.perp import _perp_entry_crossing_x, _perp_riser_lateral
from nf_metro.parser.model import Edge, MetroGraph, PortSide, Station
from nf_metro.parser.route_topology import (
    ConnectorId,
    EndpointGroup,
    EndpointGroupId,
    ResolvedEdge,
    semantic_route_id,
)

PLANNED_EXIT_FAMILIES = frozenset(
    {
        RouteFamilyId.SAME_Y_STRAIGHT,
        RouteFamilyId.STANDARD_L_SHAPE,
        RouteFamilyId.MERGE_BRANCH,
        RouteFamilyId.MERGE_ENTRY,
        RouteFamilyId.RIGHT_ENTRY_CROSS_ROW_WRAP,
        RouteFamilyId.TOP_ENTRY_L_SHAPE,
        RouteFamilyId.BOTTOM_ENTRY_L_SHAPE,
        RouteFamilyId.TB_BOTTOM_EXIT,
        RouteFamilyId.PERP_EXIT,
        RouteFamilyId.LEFT_ENTRY_WRAP,
        RouteFamilyId.SERPENTINE_LEFT,
        RouteFamilyId.TB_PERP_EXIT_OVER,
        RouteFamilyId.TB_BOTTOM_EXIT_AROUND_STACK,
        RouteFamilyId.BYPASS_FAMILY,
        RouteFamilyId.BYPASS_L_SHAPE,
        RouteFamilyId.BYPASS_LEFT_ENTRY,
        RouteFamilyId.BYPASS_LEFT_EXIT_AROUND_BELOW,
        RouteFamilyId.BOTTOM_EXIT_JUNCTION,
        RouteFamilyId.BOTTOM_EXIT_JUNCTION_RIGHT_LANDINGS,
        RouteFamilyId.BOTTOM_EXIT_JUNCTION_VIA_GAP,
        RouteFamilyId.RIGHT_ENTRY_WRAP,
        RouteFamilyId.MERGE_TRUNK,
        RouteFamilyId.MERGE_TRUNK_AROUND_BELOW,
        RouteFamilyId.RIGHT_ENTRY_PLOUGH_BYPASS,
        RouteFamilyId.SAME_X_VERTICAL_DROP,
        RouteFamilyId.LEFT_EXIT_FAR_SIDE_WRAP,
        RouteFamilyId.PERP_EXIT_FAR_SIDE_WRAP,
        RouteFamilyId.LEFT_ENTRY_CORRIDOR,
        RouteFamilyId.MERGE_ENTRY_STRAIGHT,
        RouteFamilyId.MERGE_ENTRY_CORRIDOR,
        RouteFamilyId.MERGE_ENTRY_AROUND_BELOW,
        RouteFamilyId.MERGE_ENTRY_PERPENDICULAR,
        RouteFamilyId.BYPASS_CELLMATE_GAP_DROP,
        RouteFamilyId.BYPASS_PACKED_CELL_SAME_ROW,
        RouteFamilyId.BYPASS_RIGHT_ENTRY_CROSS_ROW,
    }
)

GAP_ALLOCATION_PENDING = "gap-allocation-pending"
"""Internal first-pass verdict replaced after joint gap allocation."""

RECORD_OWNS_TURNS = "corridor-record-owns-the-turns"
"""The corridor record's seats are not this group's lane order at lane pitch, so
the record alone states where its lines turn."""

# Families whose source seam is a perpendicular-exit centreline.
_PERPENDICULAR_EXIT_FAMILIES = frozenset(
    {RouteFamilyId.PERP_EXIT, RouteFamilyId.TB_PERP_EXIT_OVER}
)

# Families the straight-connector builder draws, one per run axis.
_STRAIGHT_CONNECTOR_FAMILIES = frozenset(
    {RouteFamilyId.SAME_Y_STRAIGHT, RouteFamilyId.SAME_X_VERTICAL_DROP}
)

# Families whose builder only ever leaves the source along the column, keyed to
# the decline each states when asked for a run that leaves along the row.
_OFF_COLUMN_RUN_DECLINES: Mapping[RouteFamilyId, str] = MappingProxyType(
    {
        RouteFamilyId.TB_BOTTOM_EXIT: "unsupported-subshape:nonvertical-tb-exit",
        RouteFamilyId.TB_BOTTOM_EXIT_AROUND_STACK: (
            "unsupported-subshape:nonvertical-tb-exit"
        ),
        **dict.fromkeys(
            _PERPENDICULAR_EXIT_FAMILIES, "unsupported-subshape:nonvertical-perp-exit"
        ),
    }
)

_EdgeKey = tuple[str, str, str]

_TurnCohortKey = tuple[Direction, Direction, EndpointGroupId | None]
"""Source heading plus, where destinations contest it, the one that pins it.

One ladder holds a heading's arms laterally apart from a single origin, and a
structurally fixed axis anywhere on it pins that origin for every arm. Two
destinations pinning the same heading to columns of their own choosing state
an origin apiece, which no single arithmetic ladder can carry, so each takes
its own. Everything else keeps the shared ladder: splitting a heading nothing
contests would strip its arms of the only separation they have.
"""


class ExitTurnInvariantError(RuntimeError):
    """A planned source turn was not emitted exactly as committed."""


class DepartureTurnAxisError(ExitTurnInvariantError):
    """A source's departure records would turn two lines on one axis, or one
    line on two axes, of a single turn cohort.

    Every turn axis belongs to exactly one line, so the plan has no geometry
    to state for such a cohort.
    """


@dataclass(frozen=True, slots=True)
class _ExitTurnGeometryState:
    family_id: str | None
    axis_id: str | None
    segment_rank: int | None
    lead_in_start: tuple[float, float] | None
    segment_start: tuple[float, float] | None
    segment_end: tuple[float, float] | None
    transition_plan_id: str | None
    transition_points: tuple[tuple[float, float], ...] | None
    transition_radii: tuple[float, ...] | None
    transition_regime: OffsetRegime | None


@dataclass(frozen=True, slots=True)
class _ExitTurnSnapshot:
    geometry: Mapping[tuple[str, ...], _ExitTurnGeometryState]
    plans_by_id: Mapping[str, ExitTurnPlan]


@dataclass(frozen=True, slots=True)
class _Membership:
    plan: ExitTurnPlan
    member_id: EmissionMemberId
    assignment: ExitTurnAssignment | None
    axis: ExitTurnAxis | None


@dataclass(frozen=True, slots=True)
class _TransitionMembership:
    plan: ExitTurnPlan
    transition: ExitLaneTransition


_MembershipT = TypeVar("_MembershipT", _Membership, _TransitionMembership)


@dataclass(frozen=True, slots=True)
class ExitTurnPlanQuery:
    """Read-only lookup used by production dispatch and invariants."""

    plans: tuple[ExitTurnPlan, ...]
    _by_edge: Mapping[_EdgeKey, _Membership]
    _transition_by_edge: Mapping[_EdgeKey, _TransitionMembership]

    def membership_for_edge(self, edge: Edge | ResolvedEdge) -> _Membership | None:
        return self._by_edge.get((edge.source, edge.target, edge.line_id))

    def transition_for_edge(
        self, edge: Edge | ResolvedEdge
    ) -> _TransitionMembership | None:
        return self._transition_by_edge.get((edge.source, edge.target, edge.line_id))

    def replacing_plans(
        self, replacements: Mapping[ExitTurnPlanId, ExitTurnPlan]
    ) -> ExitTurnPlanQuery:
        """Return a query whose memberships reference replacement plan records."""

        def replace_membership(membership: _MembershipT) -> _MembershipT:
            return replace(
                membership,
                plan=replacements.get(membership.plan.id, membership.plan),
            )

        return ExitTurnPlanQuery(
            tuple(replacements.get(plan.id, plan) for plan in self.plans),
            MappingProxyType(
                {
                    key: replace_membership(membership)
                    for key, membership in self._by_edge.items()
                }
            ),
            MappingProxyType(
                {
                    key: replace_membership(membership)
                    for key, membership in self._transition_by_edge.items()
                }
            ),
        )

    def restrict_to_systems(
        self, system_ids: frozenset[RouteSystemId]
    ) -> ExitTurnPlanQuery:
        plans = tuple(plan for plan in self.plans if plan.system_id in system_ids)
        return ExitTurnPlanQuery(
            plans,
            MappingProxyType(
                {
                    key: membership
                    for key, membership in self._by_edge.items()
                    if membership.plan.system_id in system_ids
                }
            ),
            MappingProxyType(
                {
                    key: membership
                    for key, membership in self._transition_by_edge.items()
                    if membership.plan.system_id in system_ids
                }
            ),
        )


def route_planned_lane_transition(
    edge: Edge,
    ctx: _RoutingCtx,
    *,
    is_inter_section: bool,
) -> RoutedPath | None:
    """Realise a lane hand-off committed by the exit-turn planner."""
    membership = (
        ctx.exit_turns.transition_for_edge(edge) if ctx.exit_turns is not None else None
    )
    if membership is None:
        return None
    transition = membership.transition
    route = route_lane_transition(
        edge,
        transition.source_point,
        transition.target_point,
        source_offset=transition.source_offset,
        target_offset=transition.target_offset,
        run_direction=transition.run_direction,
        source_runway=transition.source_runway,
        target_runway=transition.target_runway,
        diagonal_run=transition.diagonal_run,
        place_at_source=(transition.placement is ExitLaneTransitionPlacement.SOURCE),
        is_inter_section=is_inter_section,
    )
    route.exit_lane_transition_plan_id = str(membership.plan.id)
    return route


def _owns_no_shared_resource(plan: ExitTurnPlan) -> bool:
    """Whether *plan* can be published without publishing a shared resource.

    A plan that claims no reference, demand, or turn axis is inert geometry-wise,
    so the compatibility census can carry it even when its system emits through
    the established templates and publishes no settlement resources of its own.
    """
    return (
        plan.reference_id is None
        and not plan.demand_ids
        and not plan.foreign_reference_ids
        and not plan.axes
    )


_PASS_LEVEL_DIAGNOSTIC_CODES = frozenset({"exit-turn-disposition-adopted"})
"""Diagnostics describing the planning pass rather than a published plan.

Narrowing the published record to one set of systems must not discard these:
they are the only observable evidence that a frozen verdict was replayed, and a
replay whose evidence is dropped cannot be told apart from one that never ran.
"""


@dataclass(frozen=True, slots=True)
class ExitTurnExecution:
    """Immutable planning output shared by ordinary and observed routing."""

    scaffold: RouteSemanticScaffold | None
    plans: tuple[ExitTurnPlan, ...]
    references: tuple[SharedReference, ...]
    demands: tuple[SymbolicDemand, ...]
    diagnostics: tuple[RoutePlanDiagnostic, ...]
    query: ExitTurnPlanQuery

    def restrict_to_systems(
        self, system_ids: frozenset[RouteSystemId]
    ) -> ExitTurnExecution:
        plans = tuple(
            plan
            for plan in self.plans
            if plan.system_id in system_ids
            or (
                plan.disposition is ExitTurnDisposition.LEGACY
                and _owns_no_shared_resource(plan)
            )
        )
        owned = tuple(plan for plan in plans if plan.system_id in system_ids)
        reference_ids = {
            plan.reference_id for plan in owned if plan.reference_id is not None
        }
        demand_ids = {demand_id for plan in owned for demand_id in plan.demand_ids}
        diagnostic_member_ids = {
            plan.member_ids[0]
            for plan in plans
            if plan.member_ids and plan.legacy_reason is not None
        }
        return ExitTurnExecution(
            self.scaffold,
            plans,
            tuple(item for item in self.references if item.id in reference_ids),
            tuple(item for item in self.demands if item.id in demand_ids),
            tuple(
                item
                for item in self.diagnostics
                if item.member_id in diagnostic_member_ids
                or item.code in _PASS_LEVEL_DIAGNOSTIC_CODES
            ),
            self.query.restrict_to_systems(system_ids),
        )


def promote_pending_gap_allocation(
    execution: ExitTurnExecution,
) -> tuple[ExitTurnExecution, frozenset[ExitTurnPlanId]]:
    """Make deferred groups provisional owners while their gap seats are found."""
    pending = frozenset(
        plan.id
        for plan in execution.plans
        if plan.legacy_reason == GAP_ALLOCATION_PENDING
    )
    if not pending:
        return execution, pending
    promoted = {
        plan.id: replace(
            plan,
            disposition=ExitTurnDisposition.PLANNED,
            legacy_reason=None,
        )
        for plan in execution.plans
        if plan.id in pending
    }
    query = execution.query.replacing_plans(promoted)
    pending_members = {
        member_id
        for plan in execution.plans
        if plan.id in pending
        for member_id in plan.member_ids
    }
    return (
        ExitTurnExecution(
            execution.scaffold,
            query.plans,
            execution.references,
            execution.demands,
            tuple(
                diagnostic
                for diagnostic in execution.diagnostics
                if not (
                    diagnostic.code == "exit-turn-legacy"
                    and diagnostic.member_id in pending_members
                )
            ),
            query,
        ),
        pending,
    )


def decline_unsettled_gap_allocation(
    execution: ExitTurnExecution,
) -> ExitTurnExecution:
    """Keep placement-only observations routable when no turn can be measured."""
    pending_members = {
        plan.member_ids[0]
        for plan in execution.plans
        if plan.legacy_reason == GAP_ALLOCATION_PENDING and plan.member_ids
    }
    replacements = {
        plan.id: replace(
            plan,
            disposition=ExitTurnDisposition.LEGACY,
            legacy_reason="missing-source-turn",
        )
        for plan in execution.plans
        if plan.legacy_reason == GAP_ALLOCATION_PENDING
    }
    if not replacements:
        return execution
    query = execution.query.replacing_plans(replacements)
    return ExitTurnExecution(
        execution.scaffold,
        query.plans,
        execution.references,
        execution.demands,
        tuple(
            replace(
                diagnostic,
                message=diagnostic.message.replace(
                    GAP_ALLOCATION_PENDING, "missing-source-turn"
                ),
            )
            if diagnostic.code == "exit-turn-legacy"
            and diagnostic.member_id in pending_members
            else diagnostic
            for diagnostic in execution.diagnostics
        ),
        query,
    )


@dataclass(frozen=True, slots=True)
class _AssignmentSeed:
    edge: ResolvedEdge
    member_id: EmissionMemberId
    connector_ids: tuple[ConnectorId, ...]
    entry_group_id: EndpointGroupId
    family_id: RouteFamilyId
    lane_rank: int
    roles: tuple[EmissionRole, ...]
    run_direction: Direction | None
    turn_direction: Direction | None
    launch_coordinate: float | None
    minimum_runway: float | None
    fixed_axis: float | None


@dataclass(frozen=True, slots=True)
class _ClassifiedMember:
    edge: ResolvedEdge
    member_id: EmissionMemberId
    connector_ids: tuple[ConnectorId, ...]
    entry_group_id: EndpointGroupId
    family_id: RouteFamilyId
    lane_rank: int
    run_direction: Direction | None
    turn_direction: Direction | None
    launch_coordinate: float | None
    minimum_runway: float | None
    fixed_axis: float | None


@dataclass(frozen=True, slots=True)
class _LadderPin:
    """One turning seed's claim on a column, as its ladder states it."""

    group_id: EndpointGroupId
    lane_rank: int
    column: float


@dataclass(frozen=True, slots=True)
class _AssignmentClassification:
    seeds: tuple[_AssignmentSeed, ...]
    unclassified_member_ids: tuple[EmissionMemberId, ...]
    legacy_reason: str | None


@dataclass(frozen=True, slots=True)
class _AxisPlan:
    axes: tuple[ExitTurnAxis, ...]
    axis_by_member: Mapping[EmissionMemberId, ExitTurnAxis]
    minimum_runway: float
    legacy_reason: str | None


@dataclass(frozen=True, slots=True)
class _SourceTurnRequirement:
    """Pre-emission source-turn inputs selected by a production subshape."""

    run_direction: Direction | None
    turn_direction: Direction | None
    launch_coordinate: float | None
    minimum_runway: float | None
    fixed_axis: float | None
    legacy_reason: str | None = None

    @classmethod
    def declined(cls, reason: str) -> _SourceTurnRequirement:
        """No requirement at all: *reason* names who settles the turn instead."""
        return cls(None, None, None, None, None, reason)

    @classmethod
    def from_seam(cls, seam: _SourceSeam) -> _SourceTurnRequirement:
        """The requirement the seam a resolved centreline opens on already states."""
        return cls(
            seam.run_direction,
            seam.turn_direction,
            seam.launch_coordinate,
            seam.minimum_runway,
            seam.axis_coordinate,
        )


@dataclass(frozen=True, slots=True)
class _LaneOwnership:
    station_ids_by_line: Mapping[str, tuple[str, ...]]
    transitions: tuple[ExitLaneTransition, ...]
    legacy_reason: str | None


@dataclass(frozen=True, slots=True)
class _PlannerIndexes:
    member_edges_by_exit_group: Mapping[EndpointGroupId, tuple[ResolvedEdge, ...]]
    member_ids_by_system: Mapping[RouteSystemId, tuple[EmissionMemberId, ...]]
    endpoint_by_id: Mapping[EndpointGroupId, ResolvedEndpointGroup]


@dataclass(frozen=True, slots=True)
class _BuiltGroupPlan:
    plan: ExitTurnPlan
    reference: SharedReference | None
    demands: tuple[SymbolicDemand, ...]
    diagnostic: RoutePlanDiagnostic | None
    assignments_by_edge: Mapping[ResolvedEdge, ExitTurnAssignment]


@dataclass(frozen=True, slots=True)
class _CompatibilityChannelClaim:
    line_id: str
    axis: DemandAxis
    coordinate: float
    cross_lo: float
    cross_hi: float


def _edge_key(edge: ResolvedEdge) -> _EdgeKey:
    return edge.source, edge.target, edge.line_id


def _graph_edge(edge_by_key: Mapping[_EdgeKey, Edge], edge: ResolvedEdge) -> Edge:
    return edge_by_key[_edge_key(edge)]


def _connector_span(
    graph: MetroGraph,
    scaffold: RouteSemanticScaffold,
    connector_ids: tuple[ConnectorId, ...],
) -> GridSpan:
    return grid_span_for_sections(
        graph,
        (
            section_id
            for connector_id in connector_ids
            for connector in (scaffold.query.connector(connector_id),)
            for section_id in (connector.source_section, connector.target_section)
        ),
    )


def _build_planner_indexes(scaffold: RouteSemanticScaffold) -> _PlannerIndexes:
    edges_by_exit_group: defaultdict[EndpointGroupId, list[ResolvedEdge]] = defaultdict(
        list
    )
    member_ids_by_system: defaultdict[RouteSystemId, list[EmissionMemberId]] = (
        defaultdict(list)
    )
    for edge in scaffold.edge_order:
        connector_ids = ordered_unique(
            ref.connector_id for ref in scaffold.refs_by_edge[edge]
        )
        member_ids_by_system[scaffold.system_for(connector_ids)].append(
            scaffold.member_id_by_edge[edge]
        )
        for exit_group_id in ordered_unique(
            scaffold.query.connector(connector_id).exit_group_id
            for connector_id in connector_ids
        ):
            edges_by_exit_group[exit_group_id].append(edge)
    return _PlannerIndexes(
        MappingProxyType(
            {group_id: tuple(edges) for group_id, edges in edges_by_exit_group.items()}
        ),
        MappingProxyType(
            {
                system_id: tuple(member_ids)
                for system_id, member_ids in member_ids_by_system.items()
            }
        ),
        MappingProxyType(
            {item.id: item for item in scaffold.resolution.endpoint_groups}
        ),
    )


def _source_lane_order(
    ctx: _RoutingCtx,
    source_id: str,
    exit_port_id: str,
    run_direction: Direction,
    line_ids: tuple[str, ...],
    section_id: str,
) -> tuple[tuple[str, float], ...] | None:
    if ctx.station_offsets is None:
        return None
    exit_port = ctx.graph.ports.get(exit_port_id)
    # A TOP/BOTTOM exit off a horizontal-flow section leaves on the riser
    # lateral, which reflects the per-line offset on a BOTTOM port; the
    # vertical-flow section lane frame ranks those lanes the other way round.
    perpendicular_exit = (
        exit_port is not None
        and exit_port.side in (PortSide.TOP, PortSide.BOTTOM)
        and section_id not in ctx.tb_sections
    )

    def riser_lateral(line_id: str) -> float:
        if perpendicular_exit:
            assert exit_port is not None
            return _perp_riser_lateral(ctx, exit_port_id, line_id, exit_port.side)
        return _tb_x_offset(ctx, source_id, line_id, section_id)

    graph_rank = {line_id: rank for rank, line_id in enumerate(ctx.graph.lines)}
    values = []
    for line_id in line_ids:
        key = (source_id, line_id)
        port_key = (exit_port_id, line_id)
        if key not in ctx.station_offsets and port_key not in ctx.station_offsets:
            return None
        offset = (
            ctx.station_offsets[key]
            if key in ctx.station_offsets
            else ctx.station_offsets[port_key]
        )
        lateral_coordinate = (
            ctx.graph.stations[source_id].y + offset
            if run_direction in {Direction.R, Direction.L}
            else ctx.graph.stations[source_id].x + riser_lateral(line_id)
        )
        values.append((line_id, offset, lateral_coordinate))
    if len({coordinate for _line, _offset, coordinate in values}) != len(values):
        return None
    return tuple(
        (line_id, offset)
        for line_id, offset, _coordinate in sorted(
            values,
            key=lambda item: (
                item[2] * right_normal_axis_sign(run_direction),
                graph_rank.get(item[0], len(graph_rank)),
            ),
        )
    )


def _perp_exit_family_geometry(
    edge: Edge,
    family_id: RouteFamilyId,
    src: Station,
    tgt: Station,
    ctx: _RoutingCtx,
) -> _PerpExitGeometry:
    """The perpendicular-exit centreline *family_id* emits for *edge*.

    A trailing perpendicular exit off a vertical-flow section always goes up and
    over; a perpendicular exit off a horizontal-flow one may instead drop
    straight, which its own resolver decides.
    """
    if family_id is RouteFamilyId.TB_PERP_EXIT_OVER:
        return _perp_exit_over_geometry(edge, src, tgt, ctx)
    geometry = _perp_exit_geometry(_build_inter_facts(edge, src, tgt, ctx))
    assert geometry is not None
    return geometry


def _perp_exit_turn_requirement(
    geometry: _PerpExitGeometry,
) -> _SourceTurnRequirement:
    """The source turn a resolved perpendicular-exit centreline leaves on."""
    if geometry.seam.turn_direction is None:
        return _SourceTurnRequirement(
            geometry.seam.run_direction, None, None, None, None
        )
    assert geometry.seam.minimum_runway is not None
    return _SourceTurnRequirement.from_seam(geometry.seam)


def _bottom_exit_junction_turn_requirement(
    edge: Edge,
    ctx: _RoutingCtx,
    src: Station,
    tgt: Station,
) -> _SourceTurnRequirement:
    """The source seam emitted by the plain bottom-exit-junction leaf."""
    exit_pid, exit_sec = _bottom_exit_junction_exit_port(ctx, edge.source)

    def exit_x_offset(line_id: str) -> float:
        return _junction_exit_lane_x(ctx, exit_pid, line_id, exit_sec)

    members, _source_center, tgt_center = gather_tapered_bundle(ctx, edge)
    geometry = _bottom_exit_junction_geometry(
        edge, src, tgt, exit_x_offset, members, tgt_center
    )
    return _SourceTurnRequirement.from_seam(geometry.seam)


def _left_entry_wrap_turn_requirement(
    edge: Edge,
    source_run_direction: Direction,
    ctx: _RoutingCtx,
    src: Station,
    tgt: Station,
) -> _SourceTurnRequirement:
    """The turn a left-entry wrap opens with, by the leaf that draws it."""
    if source_run_direction not in {Direction.R, Direction.L}:
        return _SourceTurnRequirement.declined(
            "unsupported-subshape:nonhorizontal-left-entry-wrap"
        )
    facts = _build_inter_facts(edge, src, tgt, ctx)
    wrap_kind = decided_shape(ctx.graph, edge, LEFT_ENTRY_SHAPES)
    if wrap_kind is CorridorShape.WRAP:
        wrap_geometry = _left_entry_wrap_geometry(facts)
    elif wrap_kind is CorridorShape.GAP_ABOVE:
        assert facts.tgt_row is not None
        wrap_geometry = _left_entry_gap_above_geometry(
            ctx, edge, src, tgt, facts.i, facts.n, facts.tgt_row
        )
    elif wrap_kind in BELOW_SHAPES:
        wrap_geometry = _around_section_below_geometry(
            ctx, edge, src, tgt, facts.i, facts.n
        )
    elif wrap_kind is CorridorShape.BAND_HOP:
        wrap_geometry = _left_entry_band_hop_source_seam(facts)
    else:
        return _SourceTurnRequirement.declined(
            f"unsupported-subshape:left-entry-{wrap_kind.value}"
        )
    return _SourceTurnRequirement.from_seam(wrap_geometry.seam)


def _right_entry_wrap_turn_requirement(
    edge: Edge,
    ctx: _RoutingCtx,
    src: Station,
    tgt: Station,
) -> _SourceTurnRequirement:
    """The turn a RIGHT-entry wrap opens with, by the leaf that draws it.

    Every leaf leads horizontally out of the source and turns into a column of
    its own: the cross-row wrap into the lead-out gap beside the source, the
    same-row loop into the channel over the target's top or, recorded round
    below, toward the channel under the target row.
    """
    facts = _build_inter_facts(edge, src, tgt, ctx)
    if draws_over_top_loop(facts):
        over_top = _right_entry_over_top_geometry(ctx, edge, src, tgt)
        return _SourceTurnRequirement.from_seam(over_top.seam)
    if loops_round_right_entry(facts):
        return _right_entry_channel_turn(facts, _right_entry_below_channel_y(facts))
    return _SourceTurnRequirement.from_seam(_right_entry_wrap_geometry(facts).wrap.seam)


def _right_entry_cross_row_turn_requirement(
    edge: Edge,
    ctx: _RoutingCtx,
    src: Station,
    tgt: Station,
) -> _SourceTurnRequirement:
    """The turn a RIGHT entry fed from the left opens with, at its wrap column:
    toward the first channel the wrap runs in
    (:func:`_right_entry_cross_row_channel_y`)."""
    facts = _build_inter_facts(edge, src, tgt, ctx)
    if facts.is_left_fed:
        return _SourceTurnRequirement.declined(
            "unsupported-subshape:left-exit-right-entry-step"
        )
    return _right_entry_channel_turn(
        facts,
        _right_entry_cross_row_channel_y(facts),
        vertical_direction(tgt.y - src.y),
    )


def _right_entry_channel_turn(
    facts: _InterFacts, channel_y: float | None, fan_turn: Direction | None = None
) -> _SourceTurnRequirement:
    """The turn a RIGHT-entry wrap leading out to its wrap column opens with:
    toward *channel_y*, or along *fan_turn* where the wrap drops straight in
    (``None``).  The wrap column is fanned along *fan_turn*, else toward the
    channel."""
    src = facts.src
    turn = fan_turn if channel_y is None else vertical_direction(channel_y - src.y)
    assert turn is not None
    _fan, _size, _delta, axis = _wrap_fan_geometry(
        facts.ctx,
        facts.edge,
        src,
        facts.i,
        facts.n,
        turn if fan_turn is None else fan_turn,
    )
    return _SourceTurnRequirement(
        horizontal_direction(axis - src.x),
        turn,
        src.x,
        abs(axis - src.x),
        axis,
    )


def _straight_connector_turn_requirement(
    family_id: RouteFamilyId,
    source_run_direction: Direction,
    src: Station,
    tgt: Station,
) -> _SourceTurnRequirement:
    """The run a straight connector states, on whichever axis it is drawn on.

    One builder draws both straights, so the two families differ only in the
    axis their run and their separation are measured along.
    """
    horizontal = family_id is RouteFamilyId.SAME_Y_STRAIGHT
    run_axis = {Direction.R, Direction.L} if horizontal else {Direction.U, Direction.D}
    if source_run_direction not in run_axis:
        return _SourceTurnRequirement.declined(
            "unsupported-subshape:straight-across-its-run-axis"
        )
    delta = (tgt.x - src.x) if horizontal else (tgt.y - src.y)
    if abs(delta) <= COORD_TOLERANCE:
        return _SourceTurnRequirement.declined(
            "unsupported-subshape:degenerate-straight"
        )
    if horizontal:
        actual_run = Direction.R if delta > 0 else Direction.L
    else:
        actual_run = Direction.D if delta > 0 else Direction.U
    if actual_run is not source_run_direction:
        return _SourceTurnRequirement.declined("unsupported-subshape:opposed-straight")
    return _SourceTurnRequirement(actual_run, None, None, None, None)


_ROUTE_DERIVED_LEAF_FAMILIES = frozenset(
    {
        RouteFamilyId.BOTTOM_EXIT_JUNCTION_RIGHT_LANDINGS,
        RouteFamilyId.BOTTOM_EXIT_JUNCTION_VIA_GAP,
        RouteFamilyId.LEFT_ENTRY_CORRIDOR,
        RouteFamilyId.MERGE_ENTRY_CORRIDOR,
        RouteFamilyId.MERGE_ENTRY_AROUND_BELOW,
        RouteFamilyId.MERGE_ENTRY_PERPENDICULAR,
        RouteFamilyId.MERGE_TRUNK_AROUND_BELOW,
        RouteFamilyId.SERPENTINE_LEFT,
    }
)


def _route_derived_turn_requirement(
    edge: Edge,
    family_id: RouteFamilyId,
    ctx: _RoutingCtx,
) -> _SourceTurnRequirement:
    """Read the opening turn from the exact named leaf production builds."""
    src, tgt = ctx.graph.edge_endpoints(edge)
    facts = _build_inter_facts(edge, src, tgt, ctx)
    rule = _inter_section_rule_for_family(family_id)
    assert rule is not None
    route = rule.route(facts)
    if route is None:
        return _SourceTurnRequirement.declined("invalid-source-turn-requirement")
    points = apply_route_offsets(route, ctx.station_offsets or {})
    if len(points) < 3:
        return _SourceTurnRequirement.declined("invalid-source-turn-requirement")
    launch, corner, after = points[:3]
    run_direction = segment_direction(launch, corner)
    turn_direction = segment_direction(corner, after)
    if run_direction is None or turn_direction is None:
        return _SourceTurnRequirement.declined("invalid-source-turn-requirement")
    launch_coordinate = (
        launch[0] if run_direction in {Direction.R, Direction.L} else launch[1]
    )
    axis_coordinate = (
        corner[0] if run_direction in {Direction.R, Direction.L} else corner[1]
    )
    return _SourceTurnRequirement(
        run_direction,
        turn_direction,
        launch_coordinate,
        abs(axis_coordinate - launch_coordinate),
        axis_coordinate,
    )


_ENTRY_COLUMN_L_SHAPES = frozenset(
    {
        RouteFamilyId.STANDARD_L_SHAPE,
        RouteFamilyId.TOP_ENTRY_L_SHAPE,
        RouteFamilyId.BOTTOM_ENTRY_L_SHAPE,
    }
)


def _source_turn_requirement(
    edge: Edge,
    family_id: RouteFamilyId,
    source_run_direction: Direction,
    ctx: _RoutingCtx,
    exit_port_id: str | None = None,
) -> _SourceTurnRequirement:
    src = ctx.graph.stations[edge.source]
    tgt = ctx.graph.stations[edge.target]
    if drawn_on_record(ctx, (edge.source, edge.target, edge.line_id)):
        return _record_turn_requirement(edge, src, tgt, ctx)
    return _family_turn_requirement(
        edge, family_id, source_run_direction, ctx, src, tgt, exit_port_id
    )


def _family_turn_requirement(
    edge: Edge,
    family_id: RouteFamilyId,
    source_run_direction: Direction,
    ctx: _RoutingCtx,
    src: Station,
    tgt: Station,
    exit_port_id: str | None,
) -> _SourceTurnRequirement:
    fan = ctx.junction_fan_info.get((edge.source, edge.target, edge.line_id))
    if (
        fan is not None
        and family_id not in _ENTRY_COLUMN_L_SHAPES
        and edge.target not in ctx.merge.junctions
        and fan_turning_slots(ctx, edge.source) == {fan[0]}
    ):
        # A fan's lone turning line descends in a gap slot of its own, seated
        # with the gap's other channels rather than on the fan's stagger.  An
        # L-shape lands on its entry's column and a merge feeder on its
        # convergence's, so neither column is the gap's to seat.
        return _SourceTurnRequirement.declined(GAP_ALLOCATION_PENDING)
    off_column_decline = _OFF_COLUMN_RUN_DECLINES.get(family_id)
    if off_column_decline is not None and source_run_direction not in {
        Direction.U,
        Direction.D,
    }:
        return _SourceTurnRequirement.declined(off_column_decline)
    if family_id is RouteFamilyId.MERGE_ENTRY_STRAIGHT:
        return _SourceTurnRequirement.declined(
            "unsupported-subshape:merge-entry-straight"
        )
    if family_id in _ROUTE_DERIVED_LEAF_FAMILIES:
        return _route_derived_turn_requirement(edge, family_id, ctx)
    if family_id in {
        RouteFamilyId.BYPASS_CELLMATE_GAP_DROP,
        RouteFamilyId.BYPASS_PACKED_CELL_SAME_ROW,
    }:
        return _bypass_turn_requirement(
            edge, family_id, source_run_direction, ctx, src, tgt
        )
    if family_id is RouteFamilyId.BYPASS_RIGHT_ENTRY_CROSS_ROW:
        return _right_entry_cross_row_turn_requirement(edge, ctx, src, tgt)
    if family_id is RouteFamilyId.BYPASS_LEFT_ENTRY:
        return _left_entry_wrap_turn_requirement(
            edge, source_run_direction, ctx, src, tgt
        )
    if family_id is RouteFamilyId.BYPASS_LEFT_EXIT_AROUND_BELOW:
        return _left_exit_around_below_turn_requirement(
            _build_inter_facts(edge, src, tgt, ctx)
        )
    if family_id is RouteFamilyId.TB_BOTTOM_EXIT:
        geometry = _tb_bottom_exit_geometry(edge, src, tgt, ctx)
        if geometry.seam.turn_direction is None:
            return _SourceTurnRequirement(
                geometry.seam.run_direction, None, None, None, None
            )
        assert geometry.seam.minimum_runway is not None
        return _SourceTurnRequirement.from_seam(geometry.seam)
    if family_id in _PERPENDICULAR_EXIT_FAMILIES:
        return _perp_exit_turn_requirement(
            _perp_exit_family_geometry(edge, family_id, src, tgt, ctx)
        )
    if family_id is RouteFamilyId.TB_BOTTOM_EXIT_AROUND_STACK:
        stack_geometry = _around_stack_geometry(_build_inter_facts(edge, src, tgt, ctx))
        return _SourceTurnRequirement.from_seam(stack_geometry.seam)
    if family_id in _STRAIGHT_CONNECTOR_FAMILIES:
        return _straight_connector_turn_requirement(
            family_id, source_run_direction, src, tgt
        )
    if family_id in {
        RouteFamilyId.TOP_ENTRY_L_SHAPE,
        RouteFamilyId.BOTTOM_ENTRY_L_SHAPE,
    }:
        target_port = ctx.graph.ports.get(edge.target)
        expected_side = (
            PortSide.TOP
            if family_id is RouteFamilyId.TOP_ENTRY_L_SHAPE
            else PortSide.BOTTOM
        )
        if (
            edge.source in ctx.graph.junctions
            and target_port is not None
            and target_port.side is expected_side
            and abs(
                ctx.graph.stations[edge.source].x - ctx.graph.stations[edge.target].x
            )
            <= COORD_TOLERANCE
        ):
            axis = tgt.x
            feeder_x = (
                ctx.graph.stations[exit_port_id].x
                if exit_port_id is not None
                else src.x
            )
            if exit_port_id is not None and abs(tgt.x - feeder_x) <= COORD_TOLERANCE:
                # The emitter prepends a lead-out only for a feeder standing off
                # the junction's column, so a feeder on it is drawn as a bare
                # vertical with no run to turn off.  That feeder column is the
                # exit port's; a caller naming no port is asking only where the
                # axis stands.
                return _SourceTurnRequirement(
                    vertical_direction(tgt.y - src.y), None, None, None, None
                )
            run = horizontal_direction(tgt.x - feeder_x)
            # The drop peels off the trunk one corner radius before the turn
            # column, or at the feeder itself when that is the nearer of the
            # two.  Asking a whole radius of the shorter launch is what refuses
            # a turn column too close to its feeder to open a full corner.
            lead_in = min(ctx.curve_radius, abs(tgt.x - feeder_x))
            return _SourceTurnRequirement(
                run,
                vertical_direction(tgt.y - src.y),
                axis - run.sign * lead_in,
                ctx.curve_radius,
                axis,
            )
        _bundle_index, bundle_size = ctx.bundle_info.get(
            (edge.source, edge.target, edge.line_id), (0, 1)
        )
        entry_geometry = _perp_entry_l_geometry(
            edge, src, tgt, bundle_size, ctx, expected_side, planned=True
        )
        assert entry_geometry is not None
        if entry_geometry.seam.turn_direction is None:
            return _SourceTurnRequirement(
                entry_geometry.seam.run_direction, None, None, None, None
            )
        assert entry_geometry.seam.minimum_runway is not None
        return _SourceTurnRequirement.from_seam(entry_geometry.seam)
    if family_id is RouteFamilyId.MERGE_BRANCH:
        facts = _build_inter_facts(edge, src, tgt, ctx)
        assert facts.src_col is not None
        axis = _merge_branch_lead_x(src, ctx, facts.src_col, edge) + (
            ctx.station_offsets or {}
        ).get((edge.target, edge.line_id), 0.0)
        return _SourceTurnRequirement(
            horizontal_direction(axis - src.x),
            decided_rise_direction(ctx.graph, edge),
            src.x,
            ctx.curve_radius,
            axis,
        )
    if family_id is RouteFamilyId.MERGE_ENTRY:
        facts = _build_inter_facts(edge, src, tgt, ctx)
        entry_port = facts.merge_ep
        assert entry_port is not None
        fan = ctx.junction_fan_info.get((edge.source, edge.target, edge.line_id))
        if fan is not None:
            fan_geometry = _l_shape_fan_source_turn(edge, src, entry_port, fan, ctx)
            return _SourceTurnRequirement(
                fan_geometry.run_direction,
                fan_geometry.turn_direction,
                fan_geometry.launch_x,
                abs(fan_geometry.axis_x - fan_geometry.launch_x),
                fan_geometry.axis_x,
            )
        axis = _l_shape_mid_x(edge, src, entry_port, facts.n, ctx)
        return _SourceTurnRequirement(
            horizontal_direction(axis - src.x),
            vertical_direction(entry_port.y - src.y),
            src.x,
            ctx.curve_radius,
            axis,
        )
    if family_id is RouteFamilyId.LEFT_ENTRY_WRAP:
        return _left_entry_wrap_turn_requirement(
            edge, source_run_direction, ctx, src, tgt
        )
    if family_id is RouteFamilyId.RIGHT_ENTRY_CROSS_ROW_WRAP:
        return _right_entry_cross_row_turn_requirement(edge, ctx, src, tgt)
    if family_id is RouteFamilyId.RIGHT_ENTRY_WRAP:
        return _right_entry_wrap_turn_requirement(edge, ctx, src, tgt)
    if family_id is RouteFamilyId.BYPASS_FAMILY:
        return _bypass_turn_requirement(
            edge, family_id, source_run_direction, ctx, src, tgt
        )
    if family_id is RouteFamilyId.RIGHT_ENTRY_PLOUGH_BYPASS:
        # The plough draws its hop through the U-shaped bypass builder itself,
        # so the shape it opens with is that family's, seated column and all.
        return _u_bypass_turn_requirement(_build_inter_facts(edge, src, tgt, ctx))
    if family_id is RouteFamilyId.MERGE_TRUNK:
        return _merge_trunk_turn_requirement(edge, ctx)
    if family_id is RouteFamilyId.BOTTOM_EXIT_JUNCTION:
        return _bottom_exit_junction_turn_requirement(edge, ctx, src, tgt)
    if family_id is RouteFamilyId.LEFT_EXIT_FAR_SIDE_WRAP:
        # The dispatch rule claims the single-hop reading of the loop the
        # bypass family draws for the multi-hop one, from the same builder.
        return _left_exit_around_below_turn_requirement(
            _build_inter_facts(edge, src, tgt, ctx)
        )
    if family_id is RouteFamilyId.PERP_EXIT_FAR_SIDE_WRAP:
        perp_wrap = perp_exit_farside_entry_wrap_geometry(
            _build_inter_facts(edge, src, tgt, ctx)
        )
        return _SourceTurnRequirement.from_seam(perp_wrap.seam)
    return _standard_l_shape_turn_requirement(edge, src, tgt, ctx)


def _record_turn_requirement(
    edge: Edge, src: Station, tgt: Station, ctx: _RoutingCtx
) -> _SourceTurnRequirement:
    """The turn a connection drawn on its record opens with: its first run
    from its source's own track onto its second run's lateral."""
    route = seated_route(ctx, edge, src, tgt)
    launch = axis_split(route.axes[0], route.start)[1]
    return _SourceTurnRequirement(
        _run_direction(route.axes[0], route.signs[0]),
        _run_direction(route.axes[1], route.signs[1]),
        launch,
        abs(route.laterals[1] - launch),
        route.laterals[1],
    )


def _run_direction(axis: str, sign: int) -> Direction:
    if axis == "x":
        return Direction.D if sign > 0 else Direction.U
    return Direction.R if sign > 0 else Direction.L


def _standard_l_shape_turn_requirement(
    edge: Edge,
    src: Station,
    tgt: Station,
    ctx: _RoutingCtx,
) -> _SourceTurnRequirement:
    """The turn a plain L-shape opens with, at the column its bundle turns on."""
    turn_delta = tgt.y - src.y
    if abs(turn_delta) <= COORD_TOLERANCE:
        return _SourceTurnRequirement.declined("missing-source-turn")
    fan = ctx.junction_fan_info.get((edge.source, edge.target, edge.line_id))
    if fan is not None:
        fan_geometry = _l_shape_fan_source_turn(edge, src, tgt, fan, ctx)
        return _SourceTurnRequirement(
            fan_geometry.run_direction,
            fan_geometry.turn_direction,
            fan_geometry.launch_x,
            abs(fan_geometry.axis_x - fan_geometry.launch_x),
            fan_geometry.axis_x,
        )
    return _plain_l_shape_turn_requirement(edge, src, tgt, ctx)


def _plain_l_shape_turn_requirement(
    edge: Edge,
    src: Station,
    tgt: Station,
    ctx: _RoutingCtx,
) -> _SourceTurnRequirement:
    """The turn a plain L-shape opens with onto the seat it descends on."""
    turn_delta = tgt.y - src.y
    if abs(turn_delta) <= COORD_TOLERANCE:
        return _SourceTurnRequirement.declined("missing-source-turn")
    seat = run_seats(ctx, (edge.source, edge.target, edge.line_id))[1]
    assert seat is not None
    return _SourceTurnRequirement(
        horizontal_direction(seat - src.x),
        vertical_direction(turn_delta),
        src.x,
        abs(seat - src.x),
        None,
    )


def _seam_also_feeds_a_merge(edge: Edge, ctx: _RoutingCtx) -> bool:
    """Whether a *sibling* off this edge's source feeds a merge junction.

    The edge's own destinations are excluded: a trunk carrying the whole merge
    reaches a junction by definition, and the corner at issue is one another
    family turns off, not one the seam draws itself.
    """
    return any(
        member.target != edge.target and member.target in ctx.merge.junctions
        for member in ctx.graph.edges_from(edge.source)
    )


def _u_bypass_source_turn(
    edge: Edge, geometry: _BypassGeometry, ctx: _RoutingCtx
) -> _SourceTurnRequirement:
    """The turn a built U-shaped bypass opens with, at the column it stands on.

    Both the bypass family and a merge trunk open on this U, so the axes each
    of them cannot speak for are the same three, each named for the owner that
    settles it.
    """
    if _seam_also_feeds_a_merge(edge, ctx):
        # A merge branch turns off the same corner the descent opens on, and the
        # two families size that corner from different bundles: a plan naming
        # the descent's column names a radius the merge branch owns too.
        return _SourceTurnRequirement.declined("merge-branch-shares-the-descent-corner")
    seated = seated_bypass_descent(edge, geometry, ctx)
    if seated is None or seated.width != geometry.g1_n:
        # The descent shares its channel with runs the reservation seats as one
        # group.  Where this member is not stated in that group, or the group is
        # narrower than the gap's own population of the channel, neither where
        # the group lands nor the stagger the two flanking corners are sized
        # from follows from the member's own claim.
        return _SourceTurnRequirement.declined(GAP_ALLOCATION_PENDING)
    if bypass_line_draws_a_chained_trunk(edge, ctx):
        # Freezing this descent takes it out of the gap's movable population,
        # and the gap allocator then seats the rest of that population one step
        # over.  The X spans that move re-pack the inter-row band this line's
        # two chained trunks share, onto tracks that fuse two of its strokes.
        return _SourceTurnRequirement.declined(GAP_ALLOCATION_PENDING)
    if geometry.seam.turn_direction is None:
        # The descent has no depth: the lead-out and the below-row traverse
        # stand on one level, so the seam's whole source-side geometry is a
        # single run and its first corner is the far gap's rise.  The only
        # requirement derivable from that run is a straight continuation into
        # the entry, which is not the shape the member goes on to draw.
        return _SourceTurnRequirement.declined("invalid-source-turn-requirement")
    return _SourceTurnRequirement.from_seam(
        restacked_seam(geometry.seam, seated.column, seated.rank, seated.width, ctx)
    )


def _seam_carries_a_bundle_elsewhere(edge: Edge, ctx: _RoutingCtx) -> bool:
    """Whether another destination off this seam takes several lines at once.

    A destination reached by one line contests no lane order, so the seam's own
    ladder is free to state it.  A destination reached by several has an order
    of its own, settled where the bundle lands rather than where it leaves.
    """
    reached: Counter[str] = Counter(
        member.target for member in ctx.graph.edges_from(edge.source)
    )
    return any(target != edge.target and n > 1 for target, n in reached.items())


def _merge_trunk_turn_requirement(
    edge: Edge,
    ctx: _RoutingCtx,
) -> _SourceTurnRequirement:
    """The turn a merge trunk opens with, by the shape it draws to the entry port.

    The trunk carries the whole merge to the entry port standing behind its
    junction, and it does so on the same U the bypass family draws, so it states
    its turn the same way.  The arm whose LEFT entry port has no channel on its
    own side loops under the target instead -- a different shape, drawn by
    :func:`~nf_metro.layout.routing.inter_section_handlers._route_around_section_below`,
    which states no turn of its own.
    """
    if _seam_carries_a_bundle_elsewhere(edge, ctx):
        # The trunk shares its seam with a bundle bound elsewhere, and a plan
        # here is a plan for the whole seam: the lanes it would hand that bundle
        # are the ones the port it lands on has already ordered.
        return _SourceTurnRequirement.declined(
            "entry-bundle-owns-the-shared-seam-lanes"
        )
    if _merge_trunk_enters_perpendicular(ctx, edge):
        return _route_derived_turn_requirement(edge, RouteFamilyId.MERGE_TRUNK, ctx)
    geometry = u_bypass_descent_geometry(edge, ctx)
    assert geometry is not None
    return _u_bypass_source_turn(edge, geometry, ctx)


def _bypass_turn_requirement(
    edge: Edge,
    family_id: RouteFamilyId,
    source_run_direction: Direction,
    ctx: _RoutingCtx,
    src: Station,
    tgt: Station,
) -> _SourceTurnRequirement:
    """The turn a multi-column hop opens with, by the shape its leaf draws.

    Cell-mate and packed-cell families turn per their decided corridor; any
    other bypass family uses the U-shaped bypass's turn.
    """
    facts = _build_inter_facts(edge, src, tgt, ctx)
    if family_id is RouteFamilyId.BYPASS_CELLMATE_GAP_DROP:
        column = cellmate_gap_drop_column(facts)
        if column is None:
            return _u_bypass_turn_requirement(facts)
        return _plain_l_shape_turn_requirement(edge, src, tgt, ctx)
    if family_id is RouteFamilyId.BYPASS_PACKED_CELL_SAME_ROW:
        return _packed_cell_same_row_turn_requirement(
            edge, source_run_direction, ctx, src, tgt, facts
        )
    return _u_bypass_turn_requirement(facts)


def _left_exit_around_below_turn_requirement(
    facts: _InterFacts,
) -> _SourceTurnRequirement:
    """The turn a LEFT exit looping under a far-side LEFT entry opens with."""
    return _SourceTurnRequirement.from_seam(
        seated_left_exit_under_target_seam(
            left_exit_around_below_geometry(facts), facts.ctx
        )
    )


def _packed_cell_same_row_turn_requirement(
    edge: Edge,
    source_run_direction: Direction,
    ctx: _RoutingCtx,
    src: Station,
    tgt: Station,
    facts: _InterFacts,
) -> _SourceTurnRequirement:
    """The turn a hop boxed in by a same-row packed cell-mate opens with.

    Three corridors reach the entry past the cell-mate: a hand-over that
    leaves on a packed sibling's descent, the row-top corridor, and the
    left-entry wrap family's.
    """
    handoff = packed_cell_handoff_carrier(facts)
    if handoff is not None:
        carrier, descent = handoff
        return _u_bypass_source_turn(carrier, descent, ctx)
    if (
        decided_shape(ctx.graph, edge, PACKED_CELL_SAME_ROW_SHAPES)
        is not CorridorShape.OVER_TOP
    ):
        return _left_entry_wrap_turn_requirement(
            edge, source_run_direction, ctx, src, tgt
        )
    return _SourceTurnRequirement.from_seam(_left_entry_over_top_geometry(facts).seam)


def _u_bypass_turn_requirement(facts: _InterFacts) -> _SourceTurnRequirement:
    """The turn the U-shaped hop opens with, for every family that draws one."""
    return _u_bypass_source_turn(facts.edge, _bypass_geometry(facts), facts.ctx)


def _fixed_axis(
    edge: Edge,
    family_id: RouteFamilyId,
    ctx: _RoutingCtx,
) -> float | None:
    source = ctx.graph.stations[edge.source]
    target = ctx.graph.stations[edge.target]
    source_port = ctx.graph.ports.get(
        ctx.divergence_exit_ports.get(edge.source, edge.source)
    )
    source_run = (
        Direction.U
        if source_port is not None and source_port.side is PortSide.TOP
        else Direction.D
        if source_port is not None and source_port.side is PortSide.BOTTOM
        else horizontal_direction(target.x - source.x)
    )
    return _source_turn_requirement(
        edge,
        family_id,
        source_run,
        ctx,
    ).fixed_axis


def _roles(
    graph: MetroGraph,
    edge: ResolvedEdge,
    family_id: RouteFamilyId,
    *,
    continuation: bool,
) -> tuple[EmissionRole, ...]:
    roles = set(_member_roles(graph, edge, family_id))
    roles.add(EmissionRole.CONTINUATION if continuation else EmissionRole.PEEL_OFF)
    return tuple(role for role in EmissionRole if role in roles)


def _lane_transition(
    graph: MetroGraph,
    edge: ResolvedEdge,
    claimant_member_ids: tuple[EmissionMemberId, ...],
    source_offset: float,
    target_offset: float,
    source_lane_offset: float,
    target_lane_offset: float,
    run_direction: Direction,
    placement: ExitLaneTransitionPlacement,
) -> ExitLaneTransition | None:
    source = graph.stations[edge.source]
    target = graph.stations[edge.target]
    primary_delta = (
        target.x - source.x
        if direction_axis(run_direction) is DemandAxis.X
        else target.y - source.y
    )
    source_lateral = (
        source.y + source_offset
        if direction_axis(run_direction) is DemandAxis.X
        else source.x + source_offset
    )
    target_lateral = (
        target.y + target_offset
        if direction_axis(run_direction) is DemandAxis.X
        else target.x + target_offset
    )
    diagonal = abs(target_lateral - source_lateral)
    if diagonal <= COORD_TOLERANCE:
        return None
    if primary_delta * run_direction.sign < 2 * min_straight_edge() + diagonal:
        return None
    return ExitLaneTransition(
        edge,
        claimant_member_ids,
        (source.x, source.y),
        (target.x, target.y),
        source_offset,
        target_offset,
        source_lane_offset,
        target_lane_offset,
        run_direction,
        placement,
        diagonal,
        min_straight_edge(),
        min_straight_edge(),
    )


def _lane_transition_order_is_preserved(
    transitions: Iterable[ExitLaneTransition],
) -> bool:
    groups: dict[
        tuple[str, str, Direction],
        list[tuple[float, float]],
    ] = defaultdict(list)
    for transition in transitions:
        if direction_axis(transition.run_direction) is DemandAxis.X:
            source_lateral = transition.source_point[1] + transition.source_offset
            target_lateral = transition.target_point[1] + transition.target_offset
        else:
            source_lateral = transition.source_point[0] + transition.source_offset
            target_lateral = transition.target_point[0] + transition.target_offset
        groups[
            (
                transition.edge.source,
                transition.edge.target,
                transition.run_direction,
            )
        ].append((source_lateral, target_lateral))
    return all(
        (source_a - source_b) * (target_a - target_b) >= 0
        for values in groups.values()
        for index, (source_a, target_a) in enumerate(values)
        for source_b, target_b in values[index + 1 :]
    )


def _source_lane_ownership(
    graph: MetroGraph,
    offsets: Mapping[tuple[str, str], float],
    exit_port_id: str,
    source_id: str,
    line_id: str,
    claimant_member_ids: tuple[EmissionMemberId, ...],
    desired: float,
    run_direction: Direction,
    ctx: _RoutingCtx,
) -> tuple[tuple[str, ...], tuple[ExitLaneTransition, ...], str | None]:
    stations = [exit_port_id]
    if source_id != exit_port_id:
        stations.append(source_id)
    section_id = graph.ports[exit_port_id].section_id
    exit_station = graph.stations[exit_port_id]
    candidates = [
        edge.source
        for edge in graph.edges_to(exit_port_id)
        if edge.line_id == line_id
        and graph.stations[edge.source].section_id == section_id
        and (
            abs(graph.stations[edge.source].y - exit_station.y) <= COORD_TOLERANCE
            if direction_axis(run_direction) is DemandAxis.X
            else abs(graph.stations[edge.source].x - exit_station.x) <= COORD_TOLERANCE
        )
    ]
    mismatched = [
        station_id
        for station_id in candidates
        if abs(
            _offset_across_run(graph, offsets, station_id, line_id, run_direction)
            - desired
        )
        > COORD_TOLERANCE
    ]
    if not mismatched:
        return tuple(stations), (), None
    if len(candidates) != 1:
        return (), (), "ambiguous-source-lane-boundary"
    candidate = candidates[0]
    source_lane_offset = _offset_across_run(
        graph, offsets, candidate, line_id, run_direction
    )
    target_lane_offset = desired
    source_offset = source_lane_offset
    target_offset = target_lane_offset
    if direction_axis(run_direction) is DemandAxis.Y:
        source_ctx = replace(ctx, station_offsets=dict(offsets))
        target_offsets = dict(offsets)
        target_offsets[exit_port_id, line_id] = desired
        target_ctx = replace(ctx, station_offsets=target_offsets)
        source_offset = (
            0.0
            if source_lane_offset == 0.0
            else _tb_x_offset(
                source_ctx,
                candidate,
                line_id,
                graph.stations[candidate].section_id,
            )
        )
        target_offset = _tb_x_offset(
            target_ctx,
            exit_port_id,
            line_id,
            graph.stations[exit_port_id].section_id,
        )
    transition = _lane_transition(
        graph,
        ResolvedEdge(candidate, exit_port_id, line_id),
        claimant_member_ids,
        source_offset,
        target_offset,
        source_lane_offset,
        target_lane_offset,
        run_direction,
        ExitLaneTransitionPlacement.TARGET,
    )
    if transition is None:
        return (), (), "source-lane-transition-has-no-runway"
    return tuple(stations), (transition,), None


def _offset_across_run(
    graph: MetroGraph,
    offsets: Mapping[tuple[str, str], float],
    station_id: str,
    line_id: str,
    run_direction: Direction,
) -> float:
    """*line_id*'s offset at *station_id* across a run heading
    *run_direction*: its stored offset where the station's section lays its
    lanes across that run, else zero, every lane then leaving the station on
    its own coordinate across the run."""
    section_id = graph.stations[station_id].section_id
    assert section_id is not None
    section = graph.sections[section_id]
    across = lanes_run_along_y(section.direction) is (
        direction_axis(run_direction) is DemandAxis.X
    )
    return offsets.get((station_id, line_id), 0.0) if across else 0.0


def _holds_lane(
    graph: MetroGraph,
    offsets: Mapping[tuple[str, str], float],
    station_id: str,
    line_id: str,
    desired: float,
) -> bool:
    """Whether *station_id* already holds *line_id* on *desired* with that
    slot free: a continuation claims a downstream station only where the lane
    plan keeps the line on its source lane, never relaning it."""
    return abs(
        offsets.get((station_id, line_id), 0.0) - desired
    ) <= COORD_TOLERANCE and slot_is_available(
        graph, offsets, station_id, line_id, desired
    )


def _continuation_lane_ownership(
    graph: MetroGraph,
    offsets: Mapping[tuple[str, str], float],
    source_id: str,
    entry_id: str,
    line_id: str,
    claimant_member_id: EmissionMemberId,
    desired: float,
    run_direction: Direction,
    family_id: RouteFamilyId,
    ctx: _RoutingCtx,
) -> tuple[tuple[str, ...], tuple[ExitLaneTransition, ...], str | None]:
    if family_id is RouteFamilyId.TB_BOTTOM_EXIT:
        source_offsets = dict(offsets)
        source_offsets[source_id, line_id] = desired
        seam_ctx = replace(ctx, station_offsets=source_offsets, built_routes=[])
        resolved_edge = ResolvedEdge(source_id, entry_id, line_id)
        edge = _graph_edge(ctx.edge_by_key, resolved_edge)
        source, target = graph.edge_endpoints(edge)
        source_crossing = _tb_bottom_exit_geometry(
            edge,
            source,
            target,
            seam_ctx,
        ).points[-1][0]
        target_crossing = _perp_entry_crossing_x(
            seam_ctx,
            entry_id,
            line_id,
            target.x,
        )
        if (
            target_crossing is None
            or abs(source_crossing - target_crossing) > COORD_TOLERANCE
        ):
            return (), (), "unresolved-perpendicular-entry-seam"
        return (), (), None

    if family_id in _PERPENDICULAR_EXIT_FAMILIES:
        source_offsets = dict(offsets)
        source_offsets[source_id, line_id] = desired
        seam_ctx = replace(ctx, station_offsets=source_offsets, built_routes=[])
        resolved_edge = ResolvedEdge(source_id, entry_id, line_id)
        edge = _graph_edge(ctx.edge_by_key, resolved_edge)
        source, target = graph.edge_endpoints(edge)
        geometry = _perp_exit_family_geometry(edge, family_id, source, target, seam_ctx)
        # A column-aligned drop lands on the target trunk's own per-line X, which
        # the crossing oracle does not describe; the generic in-section walk below
        # is what owns that lane.
        if not geometry.aligned_drop:
            target_crossing = _perp_entry_crossing_x(
                seam_ctx,
                entry_id,
                line_id,
                target.x,
            )
            if (
                target_crossing is None
                or abs(geometry.cross_lo - target_crossing) > COORD_TOLERANCE
            ):
                return (), (), "unresolved-perpendicular-entry-seam"
            return (), (), None

    stations = []
    transitions = []
    if not _holds_lane(graph, offsets, entry_id, line_id, desired):
        source_lane_offset = desired
        target_lane_offset = offsets.get((entry_id, line_id), 0.0)
        source_offset = source_lane_offset
        target_offset = target_lane_offset
        if direction_axis(run_direction) is DemandAxis.Y:
            source_offsets = dict(offsets)
            source_offsets[source_id, line_id] = desired
            source_offset = _tb_x_offset(
                replace(ctx, station_offsets=source_offsets),
                source_id,
                line_id,
                graph.stations[source_id].section_id,
            )
            target_offset = _tb_x_offset(
                replace(ctx, station_offsets=dict(offsets)),
                entry_id,
                line_id,
                graph.stations[entry_id].section_id,
            )
        transition = _lane_transition(
            graph,
            ResolvedEdge(source_id, entry_id, line_id),
            (claimant_member_id,),
            source_offset,
            target_offset,
            source_lane_offset,
            target_lane_offset,
            run_direction,
            ExitLaneTransitionPlacement.SOURCE,
        )
        if transition is None:
            return (), (), "continuation-transition-has-no-runway"
        return (), (transition,), None
    stations.append(entry_id)
    section_id = graph.stations[entry_id].section_id
    current = entry_id
    seen = {entry_id}
    while True:
        current_station = graph.stations[current]
        candidates = [
            edge.target
            for edge in graph.edges_from(current)
            if edge.line_id == line_id
            and edge.target not in seen
            and graph.stations[edge.target].section_id == section_id
            and (
                abs(graph.stations[edge.target].y - current_station.y)
                <= COORD_TOLERANCE
                if direction_axis(run_direction) is DemandAxis.X
                else abs(graph.stations[edge.target].x - current_station.x)
                <= COORD_TOLERANCE
            )
        ]
        if len(candidates) != 1:
            break
        candidate = candidates[0]
        candidate_port = graph.ports.get(candidate)
        if candidate_port is not None and not candidate_port.is_entry:
            break
        if not _holds_lane(graph, offsets, candidate, line_id, desired):
            source_lane_offset = desired
            target_lane_offset = offsets.get((candidate, line_id), 0.0)
            source_offset = source_lane_offset
            target_offset = target_lane_offset
            if direction_axis(run_direction) is DemandAxis.Y:
                source_offsets = dict(offsets)
                source_offsets[current, line_id] = desired
                source_offset = _tb_x_offset(
                    replace(ctx, station_offsets=source_offsets),
                    current,
                    line_id,
                    graph.stations[current].section_id,
                )
                target_offset = _tb_x_offset(
                    replace(ctx, station_offsets=dict(offsets)),
                    candidate,
                    line_id,
                    graph.stations[candidate].section_id,
                )
            transition = _lane_transition(
                graph,
                ResolvedEdge(current, candidate, line_id),
                (claimant_member_id,),
                source_offset,
                target_offset,
                source_lane_offset,
                target_lane_offset,
                run_direction,
                ExitLaneTransitionPlacement.SOURCE,
            )
            if transition is None:
                return (), (), "continuation-transition-has-no-runway"
            transitions.append(transition)
            break
        current = candidate
        seen.add(current)
        stations.append(current)
    return tuple(stations), tuple(transitions), None


def _classify_assignment_seeds(
    graph: MetroGraph,
    ctx: _RoutingCtx,
    scaffold: RouteSemanticScaffold,
    exit_group: EndpointGroup,
    outbound_edges: tuple[ResolvedEdge, ...],
    lane_rank: Mapping[str, int],
    source_run_direction: Direction,
    exit_port_id: str,
) -> _AssignmentClassification:
    classified: list[_ClassifiedMember] = []
    unclassified: list[EmissionMemberId] = []
    straight_edges: list[ResolvedEdge] = []
    reason: str | None = None
    for edge in outbound_edges:
        connector_ids = ordered_unique(
            ref.connector_id
            for ref in scaffold.refs_by_edge[edge]
            if ref.connector_id in exit_group.connector_ids
        )
        entry_group_ids = ordered_unique(
            scaffold.query.connector(item).entry_group_id for item in connector_ids
        )
        if len(entry_group_ids) != 1:
            reason = reason or "multiple-destinations"
            unclassified.append(scaffold.member_id_by_edge[edge])
            continue
        graph_edge = _graph_edge(ctx.edge_by_key, edge)
        src, tgt = graph.edge_endpoints(graph_edge)
        family_id = classify_inter_section_family(graph_edge, src, tgt, ctx)
        if family_id is None:
            reason = reason or "missing-production-family"
            unclassified.append(scaffold.member_id_by_edge[edge])
            continue
        if family_id not in PLANNED_EXIT_FAMILIES:
            reason = reason or f"unsupported-family:{family_id.value}"
            requirement = _SourceTurnRequirement.declined(
                f"unsupported-family:{family_id.value}"
            )
        else:
            requirement = _source_turn_requirement(
                graph_edge,
                family_id,
                source_run_direction,
                ctx,
                exit_port_id,
            )
        settled = ctx.settled_exit_turns.get((edge.source, edge.target, edge.line_id))
        if settled is not None:
            if (
                requirement.run_direction is None
                or requirement.turn_direction is None
                or requirement.launch_coordinate is None
                or requirement.minimum_runway is None
            ):
                requirement = _route_derived_turn_requirement(
                    graph_edge, family_id, ctx
                )
            if (
                requirement.run_direction is not None
                and requirement.turn_direction is not None
                and requirement.launch_coordinate is not None
                and requirement.minimum_runway is not None
            ):
                requirement = replace(
                    requirement,
                    launch_coordinate=settled.launch_coordinate,
                    minimum_runway=settled.minimum_runway,
                    fixed_axis=settled.axis_coordinate,
                    legacy_reason=None,
                )
            else:
                requirement = _SourceTurnRequirement(
                    settled.run_direction,
                    settled.turn_direction,
                    settled.launch_coordinate,
                    settled.minimum_runway,
                    settled.axis_coordinate,
                )
        if (
            family_id is RouteFamilyId.MERGE_BRANCH
            and requirement.turn_direction is not None
            and requirement.run_direction is not source_run_direction
        ):
            requirement = replace(
                requirement,
                legacy_reason="opposed-source-run",
            )
        reason = reason or requirement.legacy_reason
        if requirement.turn_direction is None and requirement.legacy_reason is None:
            straight_edges.append(edge)
        elif (
            requirement.turn_direction is None
            and family_id is not RouteFamilyId.MERGE_ENTRY
        ):
            reason = reason or "missing-source-turn"
        classified.append(
            _ClassifiedMember(
                edge,
                scaffold.member_id_by_edge[edge],
                connector_ids,
                entry_group_ids[0],
                family_id,
                lane_rank[edge.line_id],
                requirement.run_direction,
                requirement.turn_direction,
                requirement.launch_coordinate,
                requirement.minimum_runway,
                requirement.fixed_axis,
            )
        )
    straight_set = frozenset(straight_edges)
    # A turn-less member states its lane's ray out of the shared source, and a
    # lane's turn-less members all draw that one ray: they land at different
    # depths along it.  What no ray can do is leave the source both ways, so a
    # lane whose turn-less members disagree on the run direction states a run
    # opposed to itself.
    straight_runs_by_lane: defaultdict[str, set[Direction | None]] = defaultdict(set)
    for item in classified:
        if item.edge in straight_set:
            straight_runs_by_lane[item.edge.line_id].add(item.run_direction)
    if any(len(runs) > 1 for runs in straight_runs_by_lane.values()):
        reason = reason or "opposed-source-run"
    seeds = tuple(
        _AssignmentSeed(
            item.edge,
            item.member_id,
            item.connector_ids,
            item.entry_group_id,
            item.family_id,
            item.lane_rank,
            _roles(
                graph,
                item.edge,
                item.family_id,
                continuation=item.edge in straight_set,
            ),
            item.run_direction,
            item.turn_direction,
            item.launch_coordinate,
            item.minimum_runway,
            item.fixed_axis,
        )
        for item in classified
    )
    return _AssignmentClassification(seeds, tuple(unclassified), reason)


def _pinned_ladders_clear_each_other(
    pins: Iterable[_LadderPin], curve_radius: float
) -> bool:
    """Whether separately pinned ladders of one heading draw two corners.

    Each corner takes a radius of the shared run before its turn column, so
    ladders pinned less than a radius apart open corners that overlap on the
    run: those arms leave one bundle at one corner, and a corner one bundle
    turns is nested from a single origin at the plan's own spacing.  Splitting
    such a heading per destination lets each pin size its arc from a centre of
    its own, which draws the bundle opening out through the bend.  The pins are
    honoured as two ladders only once their corners stand clear of each other,
    where each really is a stroke of its own; otherwise the heading keeps its
    single shared ladder and the fixed-origin agreement check speaks for it.
    """
    pinned = tuple(pins)
    return all(
        first.group_id == second.group_id
        or abs(first.column - second.column) >= curve_radius - COORD_TOLERANCE
        for first in pinned
        for second in pinned
    )


def _pinned_ladders_keep_bundle_order(
    pins: Iterable[_LadderPin], turn_direction: Direction
) -> bool:
    """Whether separately pinned ladders of one heading nest without crossing.

    Lanes leave the shared run in their bundle's lateral order and carry that
    order round the bend: the lane on the outside of the turn runs on furthest
    before it can leave, so it turns last.  One ladder seats its own lanes that
    way by construction; across two ladders only the pins say so, and pins that
    step the other way draw strokes that swap sides inside the arc.
    """
    progression = right_normal_axis_sign(turn_direction)
    pinned = tuple(pins)
    return all(
        first.group_id == second.group_id
        or second.lane_rank <= first.lane_rank
        or (second.column - first.column) * progression >= -COORD_TOLERANCE
        for first in pinned
        for second in pinned
    )


def _lane_arms_read_as_one_stroke(
    known: Iterable[float], coordinate: float, curve_radius: float
) -> bool:
    """Whether an arm turning at *coordinate* keeps one stroke with *known*.

    A corner takes one radius of the shared run before its turn column, so arms
    a radius or more apart open corners that never overlap and the lane reads
    as one stroke forking late; arms on one column are one corner.  Between the
    two the corners share run, and the lane is drawn as two near-parallel
    tracks instead of one.
    """
    return all(
        abs(item - coordinate) <= COORD_TOLERANCE
        or abs(item - coordinate) >= curve_radius - COORD_TOLERANCE
        for item in known
    )


def _turn_cohort_key_by_member(
    seeds: Iterable[_AssignmentSeed],
    curve_radius: float,
) -> dict[EmissionMemberId, _TurnCohortKey]:
    """Place every turning seed on the ladder that will carry its turn axis."""
    turning = tuple(
        seed
        for seed in seeds
        if seed.run_direction is not None and seed.turn_direction is not None
    )
    pinned: dict[tuple[Direction, Direction], set[_LadderPin]] = defaultdict(set)
    for seed in turning:
        assert seed.run_direction is not None and seed.turn_direction is not None
        if seed.fixed_axis is not None:
            pinned[seed.run_direction, seed.turn_direction].add(
                _LadderPin(seed.entry_group_id, seed.lane_rank, seed.fixed_axis)
            )
    laddered_headings = frozenset(
        (run_direction, turn_direction)
        for (run_direction, turn_direction), pins in pinned.items()
        if len({pin.group_id for pin in pins}) > 1
        and _pinned_ladders_clear_each_other(pins, curve_radius)
        and _pinned_ladders_keep_bundle_order(pins, turn_direction)
    )
    keys: dict[EmissionMemberId, _TurnCohortKey] = {}
    for seed in turning:
        assert seed.run_direction is not None and seed.turn_direction is not None
        contested = (
            seed.fixed_axis is not None
            and (seed.run_direction, seed.turn_direction) in laddered_headings
        )
        keys[seed.member_id] = (
            seed.run_direction,
            seed.turn_direction,
            seed.entry_group_id if contested else None,
        )
    return keys


def _plan_turn_axes(
    ctx: _RoutingCtx,
    plan_id: ExitTurnPlanId,
    source_run_direction: Direction,
    ordered_lanes: tuple[tuple[str, float], ...],
    seeds: tuple[_AssignmentSeed, ...],
) -> _AxisPlan:
    lane_ranks = {line_id: i for i, (line_id, _offset) in enumerate(ordered_lanes)}
    for seed in seeds:
        assert seed.lane_rank == lane_ranks[seed.edge.line_id], (
            "the route-plan checker re-derives turn ranks from the source lanes, "
            "which carry the ordered-lane ranks"
        )
    turning_seeds = tuple(seed for seed in seeds if seed.turn_direction is not None)
    minimum_runway = max(
        (
            seed.minimum_runway
            for seed in turning_seeds
            if seed.minimum_runway is not None
        ),
        default=ctx.curve_radius,
    )
    if not turning_seeds:
        return _AxisPlan((), MappingProxyType({}), minimum_runway, None)
    if any(
        seed.run_direction not in set(Direction)
        or seed.turn_direction not in set(Direction)
        or direction_axis(seed.run_direction)
        is not direction_axis(source_run_direction)
        or direction_axis(seed.run_direction) is direction_axis(seed.turn_direction)
        or seed.launch_coordinate is None
        or seed.minimum_runway is None
        or seed.minimum_runway <= 0
        for seed in turning_seeds
    ):
        return _AxisPlan(
            (), MappingProxyType({}), minimum_runway, "invalid-source-turn-requirement"
        )

    cohort_key = _turn_cohort_key_by_member(turning_seeds, ctx.curve_radius)
    cohorts: dict[_TurnCohortKey, list[_AssignmentSeed]] = defaultdict(list)
    for seed in turning_seeds:
        key = cohort_key[seed.member_id]
        membership = (
            ctx.exit_turns.membership_for_edge(seed.edge)
            if ctx.exit_turns is not None
            and _edge_key(seed.edge) in ctx.settled_exit_turns
            else None
        )
        if membership is not None and membership.axis is not None:
            key = (
                key[0],
                key[1],
                membership.axis.pinning_group_id,
            )
        cohorts[key].append(seed)

    built_axes: list[ExitTurnAxis] = []
    axis_by_member: dict[EmissionMemberId, ExitTurnAxis] = {}
    lane_coordinates: dict[tuple[Direction, Direction, int], set[float]] = defaultdict(
        set
    )
    for (run_direction, turn_direction, pinning_group_id), cohort in cohorts.items():
        rank_lines = {(seed.lane_rank, seed.edge.line_id) for seed in cohort}
        cohort_ranks = {rank for rank, _line in rank_lines}
        cohort_lines = {line for _rank, line in rank_lines}
        if not len(rank_lines) == len(cohort_ranks) == len(cohort_lines):
            raise DepartureTurnAxisError(
                f"exit turn from {cohort[0].edge.source!r} heading "
                f"{run_direction.value} then {turn_direction.value}: its departure "
                "records put two lines on one turn axis or one line on two, as "
                f"(rank, line) {sorted(rank_lines)}"
            )
        ranks = tuple(sorted(cohort_ranks))
        # A planned lane no line takes at the exit (one the record holds for
        # another feeder's line) keeps its column; an exit line turning off in
        # another cohort does not.
        cohort_rank = {
            rank: index
            + abs(ordered_lanes[rank][1] - ordered_lanes[ranks[0]][1]) / ctx.offset_step
            - (rank - ranks[0])
            for index, rank in enumerate(ranks)
        }
        progression = right_normal_axis_sign(turn_direction)
        fixed_origins = tuple(
            seed.fixed_axis
            - progression * cohort_rank[seed.lane_rank] * ctx.offset_step
            for seed in cohort
            if seed.fixed_axis is not None
        )
        spread = max(fixed_origins, default=0.0) - min(fixed_origins, default=0.0)
        recorded = [drawn_on_record(ctx, _edge_key(seed.edge)) for seed in cohort]
        if any(recorded) and not (all(recorded) and spread <= COORD_TOLERANCE_FINE):
            return _AxisPlan(
                (), MappingProxyType({}), minimum_runway, RECORD_OWNS_TURNS
            )
        if any(
            abs(item - fixed_origins[0]) > COORD_TOLERANCE for item in fixed_origins[1:]
        ):
            return _AxisPlan(
                (), MappingProxyType({}), minimum_runway, GAP_ALLOCATION_PENDING
            )
        if fixed_origins:
            origin = fixed_origins[0]
            coordinates = {
                rank: origin + progression * cohort_rank[rank] * ctx.offset_step
                for rank in ranks
            }
        else:
            required_origins = tuple(
                seed.launch_coordinate
                + run_direction.sign * seed.minimum_runway
                - progression * cohort_rank[seed.lane_rank] * ctx.offset_step
                for seed in cohort
                if seed.launch_coordinate is not None
                and seed.minimum_runway is not None
            )
            origin = (
                max(required_origins)
                if run_direction.sign > 0
                else min(required_origins)
            )
            coordinates = {
                rank: origin + progression * cohort_rank[rank] * ctx.offset_step
                for rank in ranks
            }
        insufficient_runway = tuple(
            seed
            for seed in cohort
            if seed.launch_coordinate is not None
            and seed.minimum_runway is not None
            and (coordinates[seed.lane_rank] - seed.launch_coordinate)
            * run_direction.sign
            < seed.minimum_runway - COORD_TOLERANCE
        )
        if insufficient_runway:
            reason = (
                "insufficient-structural-runway"
                if any(
                    seed.family_id
                    in {
                        RouteFamilyId.TOP_ENTRY_L_SHAPE,
                        RouteFamilyId.BOTTOM_ENTRY_L_SHAPE,
                    }
                    for seed in insufficient_runway
                )
                else "insufficient-fixed-runway"
            )
            return _AxisPlan((), MappingProxyType({}), minimum_runway, reason)
        for rank in ranks:
            known = lane_coordinates[run_direction, turn_direction, rank]
            if not _lane_arms_read_as_one_stroke(
                known, coordinates[rank], ctx.curve_radius
            ):
                return _AxisPlan(
                    (),
                    MappingProxyType({}),
                    minimum_runway,
                    "lane-arms-pinned-to-overlapping-corners",
                )
            known.add(coordinates[rank])
        for rank in ranks:
            rank_seeds = tuple(seed for seed in cohort if seed.lane_rank == rank)
            lane_line = rank_seeds[0].edge.line_id
            claimant_ids = tuple(seed.member_id for seed in rank_seeds)
            fixed_seed = next(
                (
                    seed
                    for seed in rank_seeds
                    if seed.fixed_axis is not None
                    and _edge_key(seed.edge) not in ctx.settled_exit_turns
                ),
                None,
            )
            coordinate = coordinates[rank]
            fixed_anchor_id = None
            fixed_anchor_offset = None
            if fixed_seed is not None:
                target_anchored = fixed_seed.family_id in {
                    RouteFamilyId.MERGE_BRANCH,
                    RouteFamilyId.TOP_ENTRY_L_SHAPE,
                    RouteFamilyId.BOTTOM_ENTRY_L_SHAPE,
                    RouteFamilyId.BOTTOM_EXIT_JUNCTION,
                    RouteFamilyId.BOTTOM_EXIT_JUNCTION_RIGHT_LANDINGS,
                    RouteFamilyId.BOTTOM_EXIT_JUNCTION_VIA_GAP,
                }
                fixed_anchor_id = (
                    fixed_seed.edge.target
                    if target_anchored
                    else fixed_seed.edge.source
                )
                fixed_anchor_offset = (
                    (ctx.station_offsets or {}).get(
                        (fixed_seed.edge.target, fixed_seed.edge.line_id),
                        0.0,
                    )
                    if fixed_seed.family_id is RouteFamilyId.MERGE_BRANCH
                    else 0.0
                )
            fixed_anchor_coordinate = (
                coordinate - fixed_anchor_offset
                if fixed_anchor_offset is not None
                else None
            )
            axis = ExitTurnAxis(
                ExitTurnAxisId(
                    semantic_route_id(
                        "exit-turn-axis",
                        plan_id,
                        lane_line,
                        run_direction.value,
                        turn_direction.value,
                        (
                            None
                            if all(
                                _edge_key(seed.edge) in ctx.settled_exit_turns
                                for seed in rank_seeds
                            )
                            else pinning_group_id
                        ),
                    )
                ),
                lane_line,
                direction_axis(run_direction),
                coordinate,
                rank,
                claimant_ids,
                fixed_anchor_id,
                fixed_anchor_coordinate,
                fixed_anchor_offset,
                pinning_group_id,
            )
            built_axes.append(axis)
            for seed in rank_seeds:
                axis_by_member[seed.member_id] = axis
    return _AxisPlan(
        tuple(built_axes), MappingProxyType(axis_by_member), minimum_runway, None
    )


def _plan_lane_ownership(
    graph: MetroGraph,
    ctx: _RoutingCtx,
    exit_port_id: str,
    source_id: str,
    seeds: tuple[_AssignmentSeed, ...],
    ordered_lanes: tuple[tuple[str, float], ...],
    source_run_direction: Direction,
) -> _LaneOwnership:
    assert ctx.station_offsets is not None
    lane_offsets = dict(ordered_lanes)
    station_ids_by_line: dict[str, list[str]] = defaultdict(list)
    transitions: list[ExitLaneTransition] = []
    for line_id, input_offset in ordered_lanes:
        claimant_member_ids = tuple(
            seed.member_id for seed in seeds if seed.edge.line_id == line_id
        )
        stations, lane_transitions, reason = _source_lane_ownership(
            graph,
            ctx.station_offsets,
            exit_port_id,
            source_id,
            line_id,
            claimant_member_ids,
            input_offset,
            source_run_direction,
            ctx,
        )
        if reason is not None:
            return _LaneOwnership(MappingProxyType({}), (), reason)
        station_ids_by_line[line_id].extend(stations)
        transitions.extend(lane_transitions)
    for seed in seeds:
        if seed.turn_direction is not None:
            continue
        stations, lane_transitions, reason = _continuation_lane_ownership(
            graph,
            ctx.station_offsets,
            source_id,
            seed.edge.target,
            seed.edge.line_id,
            seed.member_id,
            lane_offsets[seed.edge.line_id],
            seed.run_direction or source_run_direction,
            seed.family_id,
            ctx,
        )
        if reason is not None:
            return _LaneOwnership(MappingProxyType({}), (), reason)
        station_ids_by_line[seed.edge.line_id].extend(stations)
        transitions.extend(lane_transitions)
    if not _lane_transition_order_is_preserved(transitions):
        return _LaneOwnership(
            MappingProxyType({}),
            (),
            "lane-transition-order-inversion",
        )
    return _LaneOwnership(
        MappingProxyType(
            {
                line_id: tuple(ordered_unique(station_ids))
                for line_id, station_ids in station_ids_by_line.items()
            }
        ),
        tuple(transitions),
        None,
    )


def _build_group_plan(
    graph: MetroGraph,
    ctx: _RoutingCtx,
    scaffold: RouteSemanticScaffold,
    indexes: _PlannerIndexes,
    exit_group: EndpointGroup,
    provenance: RoutePlanProvenance,
) -> _BuiltGroupPlan:
    query = scaffold.query
    exit_port_id = query.exit_port(exit_group.id)
    divergence = next(
        (
            item
            for item in query.divergences
            if item.group.exit_group_id == exit_group.id
        ),
        None,
    )
    source_id = divergence.junction_id if divergence is not None else exit_port_id
    system_id = scaffold.system_for(exit_group.connector_ids)
    plan_id = ExitTurnPlanId(
        semantic_route_id("exit-turn-plan", system_id, exit_group.id, source_id)
    )
    member_edges = tuple(
        edge
        for edge in indexes.member_edges_by_exit_group.get(exit_group.id, ())
        if (
            edge.source == source_id
            or (
                divergence is not None
                and edge.source == exit_port_id
                and edge.target == source_id
            )
        )
    )
    member_ids = tuple(scaffold.member_id_by_edge[edge] for edge in member_edges)
    system_member_ids = indexes.member_ids_by_system.get(system_id, ())
    outbound_edges = tuple(edge for edge in member_edges if edge.source == source_id)
    reason: str | None = None
    represented_connectors = {
        ref.connector_id
        for edge in outbound_edges
        for ref in scaffold.refs_by_edge[edge]
        if ref.connector_id in exit_group.connector_ids
    }
    missing_connectors = tuple(
        item for item in exit_group.connector_ids if item not in represented_connectors
    )
    if not outbound_edges or missing_connectors:
        reason = "missing-outbound-member"

    run_direction = EXIT_SIDE_DIRECTION[exit_group.side]
    source_axis = direction_axis(run_direction)
    line_ids = ordered_unique(edge.line_id for edge in (outbound_edges or member_edges))
    if len(line_ids) == 1 and len(outbound_edges) == 1 and reason is None:
        reason = "single-member-group"
    ordered_lanes = _source_lane_order(
        ctx,
        source_id,
        exit_port_id,
        run_direction,
        line_ids,
        exit_group.section_id,
    )
    lane_order_source = ExitLaneOrderSource.STATION_OFFSETS
    if ordered_lanes is None:
        lane_order_source = ExitLaneOrderSource.GRAPH_LINE_ORDER_FALLBACK
        if reason is None:
            reason = "missing-or-ambiguous-source-order"
        graph_rank = {line_id: rank for rank, line_id in enumerate(graph.lines)}
        ordered_lanes = tuple(
            (line_id, 0.0)
            for line_id in sorted(
                line_ids,
                key=lambda line_id: graph_rank.get(line_id, len(graph_rank)),
            )
        )
    lane_rank = {line_id: rank for rank, (line_id, _offset) in enumerate(ordered_lanes)}

    classification = _classify_assignment_seeds(
        graph,
        ctx,
        scaffold,
        exit_group,
        outbound_edges,
        lane_rank,
        run_direction,
        exit_port_id,
    )
    seeds = classification.seeds
    unclassified_member_ids = classification.unclassified_member_ids
    reason = reason or classification.legacy_reason
    lane_offsets = dict(ordered_lanes)
    ownership = _LaneOwnership(MappingProxyType({}), (), None)
    if reason is None:
        ownership = _plan_lane_ownership(
            graph,
            ctx,
            exit_port_id,
            source_id,
            seeds,
            ordered_lanes,
            run_direction,
        )
        reason = ownership.legacy_reason
    if reason is None:
        tentative_offsets = dict(ctx.station_offsets or {})
        for line_id, station_ids in ownership.station_ids_by_line.items():
            for station_id in station_ids:
                tentative_offsets[station_id, line_id] = lane_offsets[line_id]
        final_classification = _classify_assignment_seeds(
            graph,
            replace(ctx, station_offsets=tentative_offsets, built_routes=[]),
            scaffold,
            exit_group,
            outbound_edges,
            lane_rank,
            run_direction,
            exit_port_id,
        )
        if final_classification.legacy_reason is not None:
            reason = final_classification.legacy_reason
        elif tuple(seed.family_id for seed in final_classification.seeds) != tuple(
            seed.family_id for seed in seeds
        ):
            reason = "family-changed-after-lane-compaction"
        else:
            seeds = final_classification.seeds
    axis_plan = _AxisPlan((), MappingProxyType({}), ctx.curve_radius, None)
    if reason is None:
        assert run_direction is not None
        axis_plan = _plan_turn_axes(
            replace(ctx, station_offsets=tentative_offsets, built_routes=[]),
            plan_id,
            run_direction,
            ordered_lanes,
            seeds,
        )
        reason = axis_plan.legacy_reason
    axes = axis_plan.axes
    axis_by_member = axis_plan.axis_by_member
    minimum_runway = axis_plan.minimum_runway
    station_ids_by_line = ownership.station_ids_by_line
    lane_transitions = ownership.transitions
    if reason is not None:
        axes = ()
        axis_by_member = MappingProxyType({})
        station_ids_by_line = MappingProxyType({})
        lane_transitions = ()
    disposition = (
        ExitTurnDisposition.PLANNED if reason is None else ExitTurnDisposition.LEGACY
    )
    source_lanes = tuple(
        ExitSourceLane(
            line_id,
            rank,
            tuple(
                scaffold.member_id_by_edge[edge]
                for edge in member_edges
                if edge.line_id == line_id
            ),
            station_ids_by_line.get(line_id, ()),
            input_offset,
        )
        for rank, (line_id, input_offset) in enumerate(ordered_lanes)
    )
    assignments = tuple(
        ExitTurnAssignment(
            seed.member_id,
            seed.entry_group_id,
            indexes.endpoint_by_id[seed.entry_group_id].section_id,
            graph.sections[
                indexes.endpoint_by_id[seed.entry_group_id].section_id
            ].grid_col,
            graph.sections[
                indexes.endpoint_by_id[seed.entry_group_id].section_id
            ].grid_row,
            indexes.endpoint_by_id[seed.entry_group_id].side,
            seed.lane_rank,
            seed.family_id,
            seed.roles,
            seed.run_direction,
            seed.turn_direction,
            seed.launch_coordinate,
            seed.minimum_runway,
            turn_handedness(seed.run_direction, seed.turn_direction)
            if seed.turn_direction is not None and seed.run_direction is not None
            else None,
            (
                axis_by_member[seed.member_id].id
                if disposition is ExitTurnDisposition.PLANNED
                and seed.turn_direction is not None
                else None
            ),
        )
        for seed in seeds
    )
    span = _connector_span(graph, scaffold, exit_group.connector_ids)
    decision_refs = reservation_decision_refs(
        provenance, exit_group.connector_ids, span
    )
    reference = None
    built_demands: list[SymbolicDemand] = []
    reference_id = None
    if disposition is ExitTurnDisposition.PLANNED and axes:
        reference_id = SharedReferenceId(
            semantic_route_id("shared-reference", plan_id, "ordered-turns")
        )
        turning_claimants = tuple(
            seed.member_id for seed in seeds if seed.turn_direction is not None
        )
        cohort_coordinates = exit_turn_coordinate_cohorts(
            (
                seed.run_direction,
                seed.turn_direction,
                axis.pinning_group_id,
                axis.coordinate,
            )
            for seed in seeds
            if (axis := axis_plan.axis_by_member.get(seed.member_id)) is not None
            and seed.run_direction is not None
            and seed.turn_direction is not None
        )
        ordered_turn_span = ordered_turn_coordinate_span(cohort_coordinates)
        reference = SharedReference(
            reference_id,
            system_id,
            SharedReferenceKind.ORDERED_TURNS,
            turning_claimants,
            CoordinateRegime.LAYOUT_CANVAS,
            decision_refs,
        )
        ordered_demand_id = DemandId(
            semantic_route_id("symbolic-demand", plan_id, "ordered-turns")
        )
        runway_demand_id = DemandId(
            semantic_route_id("symbolic-demand", plan_id, "runway")
        )
        built_demands.extend(
            (
                SymbolicDemand(
                    ordered_demand_id,
                    system_id,
                    turning_claimants,
                    DemandKind.ORDERED_TURNS,
                    source_axis if source_axis is not None else DemandAxis.X,
                    span,
                    len(axes),
                    ordered_turn_span,
                    CoordinateRegime.LAYOUT_CANVAS,
                    (reference_id,),
                    (KeepOutClass.SECTION, KeepOutClass.MARKER),
                    decision_refs,
                ),
                SymbolicDemand(
                    runway_demand_id,
                    system_id,
                    turning_claimants,
                    DemandKind.RUNWAY,
                    source_axis if source_axis is not None else DemandAxis.X,
                    span,
                    len(axes),
                    minimum_runway,
                    CoordinateRegime.LAYOUT_CANVAS,
                    (reference_id,),
                    (KeepOutClass.SECTION, KeepOutClass.MARKER),
                    decision_refs,
                ),
            )
        )
    if disposition is ExitTurnDisposition.PLANNED:
        for transition in lane_transitions:
            built_demands.append(
                SymbolicDemand(
                    DemandId(
                        semantic_route_id(
                            "symbolic-demand",
                            plan_id,
                            "lane-transition",
                            transition.edge.source,
                            transition.edge.target,
                            transition.edge.line_id,
                        )
                    ),
                    system_id,
                    transition.claimant_member_ids,
                    DemandKind.RUNWAY,
                    direction_axis(transition.run_direction),
                    span,
                    1,
                    transition.source_runway
                    + transition.diagonal_run
                    + transition.target_runway,
                    CoordinateRegime.LAYOUT_CANVAS,
                    (),
                    (KeepOutClass.SECTION, KeepOutClass.MARKER),
                    decision_refs,
                )
            )
    demands = tuple(built_demands)
    plan = ExitTurnPlan(
        plan_id,
        system_id,
        exit_group.id,
        exit_port_id,
        divergence.group.id if divergence is not None else None,
        source_id,
        run_direction,
        source_axis if source_axis is not None else DemandAxis.X,
        exit_group.connector_ids,
        system_member_ids,
        member_ids,
        source_lanes,
        lane_order_source,
        tuple(lane_transitions),
        axes,
        assignments,
        tuple(unclassified_member_ids),
        ctx.offset_step,
        minimum_runway,
        reference_id,
        tuple(item.id for item in demands),
        (),
        disposition,
        reason,
        decision_refs,
        _nest_order(axes, run_direction),
    )
    diagnostic = (
        RoutePlanDiagnostic(
            member_ids[0] if member_ids else None,
            "exit-turn-legacy",
            f"exit group {exit_group.id} declined geometry ownership: {reason}",
            blocking=False,
        )
        if disposition is ExitTurnDisposition.LEGACY
        else None
    )
    assignment_by_edge = {
        seed.edge: assignment
        for seed, assignment in zip(seeds, assignments, strict=True)
    }
    return _BuiltGroupPlan(
        plan,
        reference,
        demands,
        diagnostic,
        MappingProxyType(assignment_by_edge),
    )


def _nest_order(
    axes: Sequence[ExitTurnAxis], run_direction: Direction | None
) -> tuple[str, ...]:
    """The axes' lines in the order they turn off a run in *run_direction*."""
    vector = direction_vector(run_direction) if run_direction is not None else (1, 0)
    ordered = sorted(
        axes,
        key=lambda axis: (
            axis.coordinate * (vector[0] if axis.axis is DemandAxis.X else vector[1]),
            axis.line_id,
        ),
    )
    return tuple(dict.fromkeys(axis.line_id for axis in ordered))


def _legacy_plan(plan: ExitTurnPlan, reason: str) -> ExitTurnPlan:
    return replace(
        plan,
        nest_order=(),
        source_lanes=tuple(
            replace(
                lane,
                station_ids=(),
            )
            for lane in plan.source_lanes
        ),
        lane_transitions=(),
        axes=(),
        assignments=tuple(
            replace(assignment, axis_id=None) for assignment in plan.assignments
        ),
        reference_id=None,
        demand_ids=(),
        foreign_reference_ids=(),
        disposition=ExitTurnDisposition.LEGACY,
        legacy_reason=reason,
    )


def _index_unique_member_owners(
    plans: Iterable[ExitTurnPlan],
) -> dict[EmissionMemberId, ExitTurnPlan]:
    owners: dict[EmissionMemberId, ExitTurnPlan] = {}
    for plan in plans:
        for member_id in plan.member_ids:
            incumbent = owners.setdefault(member_id, plan)
            if incumbent.id == plan.id:
                continue
            raise ExitTurnInvariantError(
                f"{_failure(incumbent, f'member {member_id} has another owner')}; "
                f"{_failure(plan, f'member {member_id} has another owner')}"
            )
    return owners


def _adopt_prior_dispositions(
    ctx: _RoutingCtx,
    plans: Iterable[ExitTurnPlan],
    reasons: dict[ExitTurnPlanId, str],
) -> frozenset[ExitTurnPlanId]:
    """Redraw the frozen pass's exit-turn dispositions on a settlement re-route.

    The cross-plan fallback verdicts are measured on live coordinates, so a
    re-route across settled geometry can reach a different verdict than the
    pass whose plan was frozen -- wider gaps clear an overlap, or a consumed
    reserved band creates one.  Those verdicts are decisions, and settlement
    does not own decisions: the frozen reason stands, in both directions.

    Returns the plan ids where the frozen reason actually differed from this
    pass's own fresh verdict, for the caller to publish as a diagnostic.
    """
    prior = ctx.prior_exit_turn_dispositions
    if prior is None:
        return frozenset()
    planned = {
        plan.id for plan in plans if plan.disposition is ExitTurnDisposition.PLANNED
    }
    shared = planned & prior.keys()
    overridden = frozenset(
        plan_id for plan_id in shared if reasons.get(plan_id) != prior.get(plan_id)
    )
    held = {
        plan_id: reason for plan_id in shared if (reason := prior[plan_id]) is not None
    }
    for plan_id in shared:
        reasons.pop(plan_id, None)
    reasons.update(held)
    return overridden


def _cross_plan_fallback_reasons(
    graph: MetroGraph,
    ctx: _RoutingCtx,
    plans: Iterable[ExitTurnPlan],
    assignments_by_plan: Mapping[
        ExitTurnPlanId, Mapping[ResolvedEdge, ExitTurnAssignment]
    ],
) -> dict[ExitTurnPlanId, str]:
    plans = tuple(plans)
    reasons: dict[ExitTurnPlanId, str] = {}
    compatibility_channels = _compatibility_channel_claims(
        graph,
        ctx,
        plans,
        assignments_by_plan,
    )
    station_owners: defaultdict[tuple[str, str], set[ExitTurnPlanId]] = defaultdict(set)
    planned_station_offsets: dict[tuple[str, str], float] = {}
    for plan in plans:
        if plan.disposition is not ExitTurnDisposition.PLANNED:
            continue
        for lane in plan.source_lanes:
            for station_id in lane.station_ids:
                key = station_id, lane.line_id
                owners = station_owners[key]
                if owners and plan.id not in owners:
                    for owner in owners:
                        reasons[owner] = "shared-source-ownership-conflict"
                    reasons[plan.id] = "shared-source-ownership-conflict"
                owners.add(plan.id)
                planned_station_offsets[key] = lane.input_offset
    for plan in plans:
        if plan.disposition is not ExitTurnDisposition.PLANNED or plan.id in reasons:
            continue
        assignment_by_id = {item.member_id: item for item in plan.assignments}
        for axis in plan.axes:
            merge_anchored = any(
                assignment_by_id[member_id].planned_family_id
                is RouteFamilyId.MERGE_BRANCH
                for member_id in axis.claimant_member_ids
            )
            if not merge_anchored or axis.fixed_anchor_id is None:
                continue
            proposed = planned_station_offsets.get((axis.fixed_anchor_id, axis.line_id))
            if (
                proposed is not None
                and axis.fixed_anchor_offset is not None
                and abs(proposed - axis.fixed_anchor_offset) > COORD_TOLERANCE
            ):
                reasons[plan.id] = "fixed-anchor-owned-by-another-plan"
                break
    for plan in plans:
        if (
            plan.disposition is not ExitTurnDisposition.PLANNED
            or plan.id in reasons
            or not plan.axes
        ):
            continue
        axis_ranges = {
            axis.id: _planned_axis_cross_range(
                graph,
                ctx,
                plan,
                axis,
                assignments_by_plan[plan.id],
            )
            for axis in plan.axes
        }
        if any(
            plan.source_axis is channel.axis
            and axis.line_id != channel.line_id
            and abs(axis.coordinate - channel.coordinate) <= COORD_TOLERANCE
            and _ranges_overlap(
                *axis_ranges[axis.id],
                channel.cross_lo,
                channel.cross_hi,
            )
            for axis in plan.axes
            for channel in compatibility_channels
        ):
            reasons[plan.id] = GAP_ALLOCATION_PENDING
            continue
        if any(
            first.line_id != second.line_id
            and abs(first.coordinate - second.coordinate) <= COORD_TOLERANCE
            and _ranges_overlap(
                *axis_ranges[first.id],
                *axis_ranges[second.id],
            )
            for rank, first in enumerate(plan.axes)
            for second in plan.axes[rank + 1 :]
        ):
            reasons[plan.id] = "overlapping-planned-turn-axes"
    for plan in plans:
        if plan.id not in reasons and _turns_beside_a_counter_runner(
            graph, ctx, plan, assignments_by_plan[plan.id]
        ):
            reasons[plan.id] = GAP_ALLOCATION_PENDING
    _add_shared_axis_contention_fallbacks(
        graph, ctx, plans, assignments_by_plan, reasons
    )
    _add_station_lane_collision_fallbacks(graph, ctx, plans, reasons)
    return reasons


def _turns_beside_a_counter_runner(
    graph: MetroGraph,
    ctx: _RoutingCtx,
    plan: ExitTurnPlan,
    assignments: Mapping[ResolvedEdge, ExitTurnAssignment],
) -> bool:
    """Whether a column the plan states stands on a recorded gap leg another
    leg runs against, and the gap's joint allocation has not yet seated it."""
    for edge, assignment in assignments.items():
        found = gap_counter_runners(graph, edge.target, edge.line_id)
        if not found or not found[1] or _edge_key(edge) in ctx.settled_exit_turns:
            continue
        left, right = column_gap_edges(graph, found[0], found[0] + 1)
        if any(
            assignment.member_id in axis.claimant_member_ids
            and axis.axis is DemandAxis.X
            and left <= axis.coordinate <= right
            for axis in plan.axes
        ):
            return True
    return False


def _add_shared_axis_contention_fallbacks(
    graph: MetroGraph,
    ctx: _RoutingCtx,
    plans: Iterable[ExitTurnPlan],
    assignments_by_plan: Mapping[
        ExitTurnPlanId, Mapping[ResolvedEdge, ExitTurnAssignment]
    ],
    reasons: dict[ExitTurnPlanId, str],
) -> None:
    """Refuse two plans that run one line down one column in both directions.

    Groups that turn a line onto one column and travel it the same way share
    one stroke, which is how branches gather onto a trunk.  Groups that travel
    it opposite ways are two tracks in one column: the leaf builders lane one
    of them aside, onto a column neither plan states.  Each plan reads its own
    group, so neither can be taken as the one that keeps the column.
    """
    claims = tuple(
        (
            plan.id,
            axis,
            _planned_axis_cross_range(
                graph, ctx, plan, axis, assignments_by_plan[plan.id]
            ),
            _axis_turn_directions(axis, assignments_by_plan[plan.id]),
        )
        for plan in plans
        if plan.disposition is ExitTurnDisposition.PLANNED and plan.id not in reasons
        for axis in plan.axes
    )
    for rank, (first_id, first, first_range, first_turns) in enumerate(claims):
        for second_id, second, second_range, second_turns in claims[rank + 1 :]:
            if (
                first_id == second_id
                or first.line_id != second.line_id
                or first.axis is not second.axis
                or abs(first.coordinate - second.coordinate) > COORD_TOLERANCE
                or len(first_turns | second_turns) < 2
                or not _ranges_overlap(*first_range, *second_range)
            ):
                continue
            reasons.setdefault(first_id, "overlapping-planned-turn-axes")
            reasons.setdefault(second_id, "overlapping-planned-turn-axes")


def _axis_turn_directions(
    axis: ExitTurnAxis, assignments: Mapping[ResolvedEdge, ExitTurnAssignment]
) -> frozenset[Direction]:
    """The ways the members claiming *axis* travel along it."""
    turns = {item.member_id: item.turn_direction for item in assignments.values()}
    return frozenset(
        turn
        for member_id in axis.claimant_member_ids
        if (turn := turns.get(member_id)) is not None
    )


def _compatibility_channel_claims(
    graph: MetroGraph,
    ctx: _RoutingCtx,
    plans: Iterable[ExitTurnPlan],
    assignments_by_plan: Mapping[
        ExitTurnPlanId, Mapping[ResolvedEdge, ExitTurnAssignment]
    ],
) -> tuple[_CompatibilityChannelClaim, ...]:
    """Descent channels the leaf builders draw, whoever plans the source turn.

    A stack-bypass feeder always descends its clear-gap channel: a plan owns
    only the source turn, never the legs beyond it, so the channel is a hazard
    to every other plan's turn axis regardless of this plan's disposition.
    """
    claims: list[_CompatibilityChannelClaim] = []
    for plan in plans:
        for edge, assignment in assignments_by_plan[plan.id].items():
            if (
                assignment.planned_family_id
                is not RouteFamilyId.TB_BOTTOM_EXIT_AROUND_STACK
            ):
                continue
            graph_edge = _graph_edge(ctx.edge_by_key, edge)
            source, target = graph.edge_endpoints(graph_edge)
            geometry = _around_stack_geometry(
                _build_inter_facts(graph_edge, source, target, ctx)
            )
            claims.append(
                _CompatibilityChannelClaim(
                    edge.line_id,
                    DemandAxis.X,
                    geometry.channel_x,
                    geometry.channel_y_lo,
                    geometry.channel_y_hi,
                )
            )
    return tuple(claims)


def _add_station_lane_collision_fallbacks(
    graph: MetroGraph,
    ctx: _RoutingCtx,
    plans: Iterable[ExitTurnPlan],
    reasons: dict[ExitTurnPlanId, str],
) -> None:
    claims: defaultdict[tuple[str, str], list[tuple[ExitTurnPlan, ExitSourceLane]]] = (
        defaultdict(list)
    )
    stations = set()
    for plan in plans:
        if plan.disposition is not ExitTurnDisposition.PLANNED:
            continue
        for lane in plan.source_lanes:
            for station_id in lane.station_ids:
                claims[station_id, lane.line_id].append((plan, lane))
                stations.add(station_id)

    while True:
        additions: dict[ExitTurnPlanId, str] = {}
        for station_id in stations:
            lines = set(graph.station_lines(station_id))
            lines.update(line_id for sid, line_id in claims if sid == station_id)
            final: dict[str, tuple[float, ExitTurnPlanId | None]] = {}
            for line_id in lines:
                active = tuple(
                    (plan, lane)
                    for plan, lane in claims.get((station_id, line_id), ())
                    if plan.id not in reasons
                )
                if active:
                    plan, lane = active[0]
                    final[line_id] = lane.input_offset, plan.id
                else:
                    final[line_id] = (
                        (ctx.station_offsets or {}).get((station_id, line_id), 0.0),
                        None,
                    )
            ordered = tuple(final.items())
            for rank, (_first_line, (first_offset, first_owner)) in enumerate(ordered):
                for _second_line, (second_offset, second_owner) in ordered[rank + 1 :]:
                    if abs(first_offset - second_offset) > COORD_TOLERANCE:
                        continue
                    for owner in (first_owner, second_owner):
                        if owner is not None:
                            additions[owner] = "shared-station-lane-collision"
        additions = {
            plan_id: reason
            for plan_id, reason in additions.items()
            if plan_id not in reasons
        }
        if not additions:
            return
        reasons.update(additions)


def _ranges_overlap(
    first_lo: float,
    first_hi: float,
    second_lo: float,
    second_hi: float,
) -> bool:
    return min(first_hi, second_hi) - max(first_lo, second_lo) > COORD_TOLERANCE


def _planned_axis_cross_range(
    graph: MetroGraph,
    ctx: _RoutingCtx,
    plan: ExitTurnPlan,
    axis: ExitTurnAxis,
    assignments: Mapping[ResolvedEdge, ExitTurnAssignment],
) -> tuple[float, float]:
    lane_by_line = {lane.line_id: lane for lane in plan.source_lanes}
    edge_by_member = {item.member_id: edge for edge, item in assignments.items()}
    assignment_by_member = {item.member_id: item for item in assignments.values()}
    values: list[float] = []
    for member_id in axis.claimant_member_ids:
        edge = edge_by_member[member_id]
        assignment = assignment_by_member[member_id]
        source = graph.stations[edge.source]
        target = graph.stations[edge.target]
        lane = lane_by_line[edge.line_id]
        target_offset = (ctx.station_offsets or {}).get(
            (edge.target, edge.line_id), 0.0
        )
        if plan.source_axis is DemandAxis.X:
            values.extend((source.y + lane.input_offset, target.y + target_offset))
        else:
            source_offsets = dict(ctx.station_offsets or {})
            source_offsets[edge.source, edge.line_id] = lane.input_offset
            tentative_ctx = replace(ctx, station_offsets=source_offsets)
            if assignment.planned_family_id in _PERPENDICULAR_EXIT_FAMILIES:
                perp_geometry = _perp_exit_family_geometry(
                    _graph_edge(ctx.edge_by_key, edge),
                    assignment.planned_family_id,
                    source,
                    target,
                    tentative_ctx,
                )
                values.extend((perp_geometry.cross_lo, perp_geometry.cross_hi))
                continue
            if (
                assignment.planned_family_id
                is RouteFamilyId.TB_BOTTOM_EXIT_AROUND_STACK
            ):
                stack_geometry = _around_stack_geometry(
                    _build_inter_facts(
                        _graph_edge(ctx.edge_by_key, edge),
                        source,
                        target,
                        tentative_ctx,
                    )
                )
                values.extend((stack_geometry.cross_lo, stack_geometry.cross_hi))
                continue
            if assignment.planned_family_id is RouteFamilyId.BOTTOM_EXIT_JUNCTION:
                graph_edge = _graph_edge(ctx.edge_by_key, edge)
                exit_pid, exit_sec = _bottom_exit_junction_exit_port(
                    tentative_ctx, edge.source
                )

                def bej_exit_x_offset(
                    line_id: str, _pid: str = exit_pid, _sec: str = exit_sec
                ) -> float:
                    return _junction_exit_lane_x(tentative_ctx, _pid, line_id, _sec)

                bej_members, _bej_source_center, bej_tgt_center = gather_tapered_bundle(
                    tentative_ctx, graph_edge
                )
                bej_geometry = _bottom_exit_junction_geometry(
                    graph_edge,
                    source,
                    target,
                    bej_exit_x_offset,
                    bej_members,
                    bej_tgt_center,
                )
                vertical_leg_x = bej_geometry.vx - bej_geometry.lane_offset
                values.extend((vertical_leg_x, target.x))
                continue
            if assignment.planned_family_id in {
                RouteFamilyId.BOTTOM_EXIT_JUNCTION_RIGHT_LANDINGS,
                RouteFamilyId.BOTTOM_EXIT_JUNCTION_VIA_GAP,
            }:
                graph_edge = _graph_edge(ctx.edge_by_key, edge)
                rule = _inter_section_rule_for_family(assignment.planned_family_id)
                assert rule is not None
                route = rule.route(
                    _build_inter_facts(graph_edge, source, target, tentative_ctx)
                )
                if route is None:
                    raise ExitTurnInvariantError(
                        _failure(plan, "bottom-exit leaf has no production geometry")
                    )
                values.extend(point[0] for point in route.points)
                continue
            if assignment.planned_family_id is not RouteFamilyId.TB_BOTTOM_EXIT:
                graph_edge = _graph_edge(ctx.edge_by_key, edge)
                rule = _inter_section_rule_for_family(assignment.planned_family_id)
                route = (
                    None
                    if rule is None
                    else rule.route(
                        _build_inter_facts(
                            graph_edge,
                            source,
                            target,
                            tentative_ctx,
                        )
                    )
                )
                if route is None:
                    raise ExitTurnInvariantError(
                        _failure(
                            plan,
                            "vertical turn axis has no production geometry",
                        )
                    )
                values.extend(point[0] for point in route.points)
                continue
            geometry = _tb_bottom_exit_geometry(
                _graph_edge(ctx.edge_by_key, edge),
                source,
                target,
                tentative_ctx,
            )
            if geometry.bundle_offsets is None:
                values.extend((geometry.points[0][0], geometry.points[-1][0]))
            else:
                effective_offset = _tb_x_offset(
                    tentative_ctx,
                    edge.source,
                    edge.line_id,
                    source.section_id,
                )
                values.extend(
                    (source.x + effective_offset, target.x + effective_offset)
                )
    return min(values), max(values)


def _build_group_plans(
    graph: MetroGraph,
    ctx: _RoutingCtx,
    scaffold: RouteSemanticScaffold,
    indexes: _PlannerIndexes,
    provenance: RoutePlanProvenance,
) -> tuple[_BuiltGroupPlan, ...]:
    return tuple(
        _build_group_plan(
            graph,
            ctx,
            scaffold,
            indexes,
            exit_group,
            provenance,
        )
        for exit_group in scaffold.topology.exit_groups
    )


def _apply_cross_plan_fallbacks(
    plans: list[ExitTurnPlan],
    references: list[SharedReference],
    demands: list[SymbolicDemand],
    diagnostics: list[RoutePlanDiagnostic],
    assignments_by_plan: dict[ExitTurnPlanId, dict[ResolvedEdge, ExitTurnAssignment]],
    reasons: Mapping[ExitTurnPlanId, str],
) -> tuple[list[ExitTurnPlan], list[SharedReference], list[SymbolicDemand]]:
    if not reasons:
        return plans, references, demands
    conflicting_reference_ids = {
        plan.reference_id
        for plan in plans
        if plan.id in reasons and plan.reference_id is not None
    }
    conflicting_demand_ids = {
        demand_id
        for plan in plans
        if plan.id in reasons
        for demand_id in plan.demand_ids
    }
    plans = [
        _legacy_plan(plan, reasons[plan.id]) if plan.id in reasons else plan
        for plan in plans
    ]
    references = [
        item for item in references if item.id not in conflicting_reference_ids
    ]
    demands = [item for item in demands if item.id not in conflicting_demand_ids]
    for plan in plans:
        if plan.id not in reasons:
            continue
        assignment_by_id = {item.member_id: item for item in plan.assignments}
        assignments_by_plan[plan.id] = {
            edge: assignment_by_id[assignment.member_id]
            for edge, assignment in assignments_by_plan[plan.id].items()
        }
        diagnostics.append(
            RoutePlanDiagnostic(
                plan.member_ids[0] if plan.member_ids else None,
                "exit-turn-legacy",
                f"exit group {plan.exit_group_id} declined geometry ownership: "
                f"{reasons[plan.id]}",
                blocking=False,
            )
        )
    return plans, references, demands


def build_exit_turn_execution(
    graph: MetroGraph,
    ctx: _RoutingCtx,
    *,
    adopt_prior_dispositions: bool = True,
) -> ExitTurnExecution:
    """Plan every complete exit group before the first handler emits geometry."""
    fan_execution = graph.fan_plan_execution
    scaffold = fan_execution.scaffold if fan_execution is not None else None
    if scaffold is None:
        scaffold = build_route_semantic_scaffold(
            graph,
            ctx.topology,
            coupled_connector_groups=tuple(
                plan.connector_ids for plan in graph.fan_plans if plan.connector_ids
            ),
        )
    if scaffold is None:
        query = ExitTurnPlanQuery((), MappingProxyType({}), MappingProxyType({}))
        return ExitTurnExecution(None, (), (), (), (), query)
    provenance = _plan_provenance(graph, scaffold.topology.connectors)
    indexes = _build_planner_indexes(scaffold)
    built_groups = _build_group_plans(graph, ctx, scaffold, indexes, provenance)
    plans: list[ExitTurnPlan] = []
    references: list[SharedReference] = []
    demands: list[SymbolicDemand] = []
    diagnostics: list[RoutePlanDiagnostic] = []
    assignments_by_plan: dict[
        ExitTurnPlanId, dict[ResolvedEdge, ExitTurnAssignment]
    ] = {}
    for built in built_groups:
        plans.append(built.plan)
        assignments_by_plan[built.plan.id] = dict(built.assignments_by_edge)
        if built.reference is not None:
            references.append(built.reference)
        demands.extend(built.demands)
        if built.diagnostic is not None:
            diagnostics.append(built.diagnostic)

    cross_plan_reasons = _cross_plan_fallback_reasons(
        graph,
        ctx,
        plans,
        assignments_by_plan,
    )
    overridden_dispositions = (
        _adopt_prior_dispositions(ctx, plans, cross_plan_reasons)
        if adopt_prior_dispositions
        else frozenset()
    )
    if overridden_dispositions:
        adopted_by_id = {plan.id: plan for plan in plans}
        for plan_id in overridden_dispositions:
            adopted_plan = adopted_by_id[plan_id]
            diagnostics.append(
                RoutePlanDiagnostic(
                    adopted_plan.member_ids[0] if adopted_plan.member_ids else None,
                    "exit-turn-disposition-adopted",
                    f"exit group {adopted_plan.exit_group_id} disposition adopted "
                    "from the frozen settlement pass, overriding this pass's own "
                    "fresh cross-plan verdict",
                    blocking=False,
                )
            )
    plans, references, demands = _apply_cross_plan_fallbacks(
        plans,
        references,
        demands,
        diagnostics,
        assignments_by_plan,
        cross_plan_reasons,
    )
    plan_by_id = {plan.id: plan for plan in plans}
    owner_by_member = _index_unique_member_owners(plans)
    membership_by_edge = {}
    for edge, member_id in scaffold.member_id_by_edge.items():
        member_owner_plan = owner_by_member.get(member_id)
        if member_owner_plan is None:
            continue
        assignment = assignments_by_plan[member_owner_plan.id].get(edge)
        axis = (
            next(
                item for item in member_owner_plan.axes if item.id == assignment.axis_id
            )
            if assignment is not None and assignment.axis_id is not None
            else None
        )
        membership_by_edge[_edge_key(edge)] = _Membership(
            plan_by_id[member_owner_plan.id], member_id, assignment, axis
        )
    transition_by_edge = {}
    for plan in plans:
        if plan.disposition is not ExitTurnDisposition.PLANNED:
            continue
        for transition in plan.lane_transitions:
            transition_key = _edge_key(transition.edge)
            if transition_key in transition_by_edge:
                raise ExitTurnInvariantError(
                    _failure(plan, "lane transition has more than one owner")
                )
            transition_by_edge[transition_key] = _TransitionMembership(plan, transition)
    query = ExitTurnPlanQuery(
        tuple(plans),
        MappingProxyType(membership_by_edge),
        MappingProxyType(transition_by_edge),
    )
    return ExitTurnExecution(
        scaffold,
        tuple(plans),
        tuple(references),
        tuple(demands),
        tuple(diagnostics),
        query,
    )


def _opening_turn_segment(
    route: RoutedPath, run_direction: Direction, turn_direction: Direction
) -> int | None:
    points = route.points
    if len(points) >= 3:
        before, start, end = points[:3]
        if (
            segment_direction(before, start) is run_direction
            and segment_direction(start, end) is turn_direction
        ):
            return 1
    return None


def _expected_fixed_anchor_offset(
    axis: ExitTurnAxis,
    assignments: tuple[ExitTurnAssignment, ...],
    station_offsets: Mapping[tuple[str, str], float],
) -> float | None:
    families = {item.planned_family_id for item in assignments}
    if RouteFamilyId.MERGE_BRANCH in families and axis.fixed_anchor_id is not None:
        return station_offsets.get((axis.fixed_anchor_id, axis.line_id))
    return 0.0 if families else None


def _fixed_axis_matches_plan(
    axis: ExitTurnAxis,
    assignments: tuple[ExitTurnAssignment, ...],
    station_offsets: Mapping[tuple[str, str], float],
) -> bool:
    expected_offset = _expected_fixed_anchor_offset(
        axis,
        assignments,
        station_offsets,
    )
    return (
        axis.fixed_anchor_id is not None
        and axis.fixed_anchor_coordinate is not None
        and axis.fixed_anchor_offset is not None
        and expected_offset is not None
        and abs(axis.fixed_anchor_offset - expected_offset) <= COORD_TOLERANCE
        and abs(axis.coordinate - axis.fixed_anchor_coordinate - expected_offset)
        <= COORD_TOLERANCE
    )


def planned_exit_turn_corner_offsets(
    membership: _Membership,
) -> tuple[float, float] | None:
    """Return the signed concentric offsets committed for a planned turn."""
    assignment = membership.assignment
    if (
        assignment is None
        or membership.axis is None
        or assignment.run_direction is None
        or assignment.turn_direction is None
    ):
        return None
    run_direction = assignment.run_direction
    axis_by_id = {axis.id: axis for axis in membership.plan.axes}
    member_settled_axis_id = ExitTurnAxisId(
        semantic_route_id(
            "exit-turn-axis",
            membership.plan.id,
            membership.axis.line_id,
            assignment.run_direction.value,
            assignment.turn_direction.value,
            None,
        )
    )
    turn_cohort = tuple(
        item
        for item in membership.plan.assignments
        if item.run_direction is assignment.run_direction
        and item.turn_direction is assignment.turn_direction
        and item.axis_id is not None
    )
    if (
        membership.axis.pinning_group_id is not None
        and membership.axis.id == member_settled_axis_id
    ) or len(
        {
            item.entry_group_id
            for item in turn_cohort
            if item.axis_id is not None
            and axis_by_id[item.axis_id].fixed_anchor_id is not None
        }
    ) > 1:
        turn_cohort = tuple(
            item
            for item in turn_cohort
            if item.entry_group_id == assignment.entry_group_id
        )
    cohort_axis_ids = {item.axis_id for item in turn_cohort}
    reference_axis = min(
        (axis for axis in membership.plan.axes if axis.id in cohort_axis_ids),
        key=lambda item: item.coordinate * run_direction.sign,
    )
    offset = membership.axis.coordinate - reference_axis.coordinate
    shares_terminal_destination_entry = any(
        item.member_id != assignment.member_id
        and item.entry_group_id == assignment.entry_group_id
        and EmissionRole.TERMINAL in item.roles
        for item in turn_cohort
    )
    return offset, offset if shares_terminal_destination_entry else 0.0


def consume_exit_turn_route(
    route: RoutedPath,
    family_id: RouteFamilyId,
    ctx: _RoutingCtx,
) -> None:
    """Bind one emitted route to its precomputed source-turn assignment."""
    if ctx.exit_turns is None:
        return
    membership = ctx.exit_turns.membership_for_edge(route.edge)
    if membership is None or membership.plan.disposition is ExitTurnDisposition.LEGACY:
        return
    route.exit_turn_plan_id = str(membership.plan.id)
    route.exit_turn_member_id = str(membership.member_id)
    route.exit_turn_family_id = family_id.value
    assignment = membership.assignment
    if assignment is None:
        return
    if family_id is not assignment.planned_family_id:
        raise ExitTurnInvariantError(
            _failure(membership.plan, "production family changed during dispatch")
        )
    if membership.axis is None:
        return
    axis_assignments = tuple(
        item
        for item in membership.plan.assignments
        if item.axis_id == membership.axis.id
    )
    if membership.axis.fixed_anchor_id is not None:
        expected_axis = _fixed_axis(route.edge, family_id, ctx)
        if (
            expected_axis is None
            or abs(expected_axis - membership.axis.coordinate) > COORD_TOLERANCE
            or not _fixed_axis_matches_plan(
                membership.axis,
                axis_assignments,
                ctx.station_offsets or {},
            )
        ):
            raise ExitTurnInvariantError(
                _failure(
                    membership.plan,
                    "fixed turn axis does not match its structural anchor",
                )
            )
    run = assignment.run_direction
    turn = assignment.turn_direction
    if (
        run is None
        or turn is None
        or assignment.launch_coordinate is None
        or assignment.minimum_runway is None
    ):
        raise ExitTurnInvariantError(
            _failure(membership.plan, "planned turn has incomplete source geometry")
        )
    segment_rank = _opening_turn_segment(route, run, turn)
    if segment_rank is None:
        raise ExitTurnInvariantError(
            _failure(membership.plan, "planned member emitted without a source turn")
        )
    source_axis = membership.axis.axis
    segment_start, segment_end = route.points[segment_rank : segment_rank + 2]
    settled = ctx.settled_exit_turns.get(
        (route.edge.source, route.edge.target, route.line_id)
    )
    axis_changed = (
        abs(
            get_point_coordinate(segment_start, source_axis)
            - membership.axis.coordinate
        )
        > COORD_TOLERANCE
        or abs(
            get_point_coordinate(segment_end, source_axis) - membership.axis.coordinate
        )
        > COORD_TOLERANCE
    )
    on_record = drawn_on_record(
        ctx, (route.edge.source, route.edge.target, route.line_id)
    )
    if axis_changed and on_record:
        raise ExitTurnInvariantError(
            _failure(
                membership.plan,
                "a route drawn on its corridor record turns off the column its "
                "plan states",
            )
        )
    planned_corner_offsets = planned_exit_turn_corner_offsets(membership)
    if planned_corner_offsets is None:
        raise ExitTurnInvariantError(
            _failure(membership.plan, "planned turn has no standard corner offsets")
        )
    if route.curve_radii is None:
        from nf_metro.layout.routing.corners import concentric_corner_radius_at

        route.curve_radii = [
            concentric_corner_radius_at(
                route.points[index],
                route.points[index + 1],
                route.points[index + 2],
                0.0,
                ctx.curve_radius,
            )
            for index in range(len(route.points) - 2)
        ]
    existing_offsets = route.concentric_corner_offsets_by_segment.get(segment_rank)
    existing_bases = route.concentric_corner_bases_by_segment.get(segment_rank)
    offset_out = (
        existing_offsets[1]
        if existing_offsets is not None and existing_offsets[1] is not None
        else 0.0
    )
    base_radius_out = (
        existing_bases[1]
        if existing_bases is not None and existing_bases[1] is not None
        else (
            route.curve_radii[segment_rank]
            if route.curve_radii is not None and segment_rank < len(route.curve_radii)
            else ctx.curve_radius
        )
    )
    radius_in = (
        route.curve_radii[segment_rank - 1]
        if route.curve_radii is not None and segment_rank - 1 < len(route.curve_radii)
        else ctx.curve_radius
    )
    offset_in = (
        planned_corner_offsets[0] if settled is not None or axis_changed else 0.0
    )
    base_radius_in = (
        ctx.curve_radius if settled is not None or axis_changed else radius_in
    )
    if not on_record:
        _reseat_concentric_flanking(
            route,
            segment_rank,
            membership.axis.coordinate,
            axis=0 if source_axis is DemandAxis.X else 1,
            offset_in=offset_in,
            offset_out=offset_out,
            base_radius=base_radius_in,
            base_radius_out=base_radius_out,
        )
    lead, start, end = route.points[segment_rank - 1 : segment_rank + 2]
    source_turn_changed = (
        abs(get_point_coordinate(lead, source_axis) - assignment.launch_coordinate)
        > COORD_TOLERANCE
        or segment_direction(lead, start) is not run
        or (
            get_point_coordinate(start, source_axis)
            - get_point_coordinate(lead, source_axis)
        )
        * run.sign
        < assignment.minimum_runway - COORD_TOLERANCE
        or segment_direction(start, end) is not turn
    )
    if source_turn_changed and settled is None:
        raise ExitTurnInvariantError(
            _failure(membership.plan, "source turn changed during dispatch")
        )
    route.exit_turn_axis_id = str(membership.axis.id)
    route.exit_turn_segment_rank = segment_rank


def exit_turn_failure(plan: ExitTurnPlan, detail: str) -> str:
    """Attribute a runtime failure to its route system and connectors."""
    connectors = ", ".join(str(item) for item in plan.connector_ids)
    return (
        f"exit-turn plan {plan.id} in system {plan.system_id} ({connectors}): {detail}"
    )


_failure = exit_turn_failure


def snapshot_exit_turn_segments(
    routes: list[RoutedPath],
    plans: tuple[ExitTurnPlan, ...] = (),
) -> _ExitTurnSnapshot:
    """Capture every planner-owned segment and hand-off after template emission."""
    values: dict[tuple[str, ...], _ExitTurnGeometryState] = {}
    for route in routes:
        if route.exit_turn_axis_id is not None:
            rank = route.exit_turn_segment_rank
            if rank is None:
                continue
            # The turn leg of these families ends in a channel a later pass
            # seats against geometry the plan does not state, so how far along
            # the axis it runs is not the planner's to hold; the axis it stands
            # on is, and :func:`validate_exit_turn_plans` holds that to the end.
            landing_point_settled_later = (
                route.exit_turn_family_id in LANDING_POINT_SETTLED_LATER_FAMILY_VALUES
            )
            values[
                (
                    "axis",
                    route.exit_turn_plan_id or "",
                    route.exit_turn_member_id or "",
                )
            ] = _ExitTurnGeometryState(
                route.exit_turn_family_id,
                route.exit_turn_axis_id,
                rank,
                route.points[rank - 1],
                route.points[rank],
                None if landing_point_settled_later else route.points[rank + 1],
                None,
                None,
                None,
                None,
            )
        if route.exit_lane_transition_plan_id is not None:
            values[
                (
                    "transition",
                    route.exit_lane_transition_plan_id,
                    route.edge.source,
                    route.edge.target,
                    route.line_id,
                )
            ] = _ExitTurnGeometryState(
                route.exit_turn_family_id,
                None,
                None,
                None,
                None,
                None,
                route.exit_lane_transition_plan_id,
                tuple(route.points),
                tuple(route.curve_radii) if route.curve_radii is not None else None,
                route.offset_regime,
            )
    return _ExitTurnSnapshot(
        MappingProxyType(values),
        MappingProxyType({str(plan.id): plan for plan in plans}),
    )


def assert_exit_turn_snapshot(
    routes: list[RoutedPath],
    snapshot: _ExitTurnSnapshot,
    pass_name: str,
) -> None:
    """Reject a legacy pass that changes geometry owned by the planner."""
    current = snapshot_exit_turn_segments(routes).geometry
    if current.keys() != snapshot.geometry.keys():
        changed_key = next(
            iter(current.keys() ^ snapshot.geometry.keys()),
            None,
        )
        detail = f"{pass_name} changed planned exit-turn geometry membership"
        plan = (
            snapshot.plans_by_id.get(changed_key[1])
            if changed_key is not None and len(changed_key) > 1
            else None
        )
        raise ExitTurnInvariantError(
            exit_turn_failure(plan, detail) if plan is not None else detail
        )
    for key, state in snapshot.geometry.items():
        if current[key] != state:
            detail = f"{pass_name} changed planned exit-turn geometry {key}"
            plan = snapshot.plans_by_id.get(key[1]) if len(key) > 1 else None
            raise ExitTurnInvariantError(
                exit_turn_failure(plan, detail) if plan is not None else detail
            )


def validate_exit_turn_plans(
    graph: MetroGraph,
    routes: list[RoutedPath],
    plan: RoutePlan | tuple[ExitTurnPlan, ...],
    station_offsets: dict[tuple[str, str], float],
    skip_system_ids: frozenset[RouteSystemId] = frozenset(),
) -> None:
    """Validate planned membership, compact lanes, and final owned geometry."""
    routes_by_member = defaultdict(list)
    routes_by_edge = defaultdict(list)
    for route in routes:
        routes_by_edge[(route.edge.source, route.edge.target, route.line_id)].append(
            route
        )
        if route.exit_turn_member_id is not None:
            routes_by_member[route.exit_turn_member_id].append(route)
    edge_by_key = {
        (edge.source, edge.target, edge.line_id): edge for edge in graph.edges
    }
    exit_turn_plans = plan.exit_turn_plans if isinstance(plan, RoutePlan) else plan
    for exit_turn_plan in exit_turn_plans:
        if (
            exit_turn_plan.disposition is not ExitTurnDisposition.PLANNED
            or exit_turn_plan.system_id in skip_system_ids
        ):
            continue
        for lane in exit_turn_plan.source_lanes:
            for station_id in lane.station_ids:
                if (
                    station_id not in graph.stations
                    or lane.line_id not in graph.station_lines(station_id)
                ):
                    raise ExitTurnInvariantError(
                        _failure(
                            exit_turn_plan,
                            "source lane owns an unknown station or line",
                        )
                    )
                if (station_id, lane.line_id) not in station_offsets or (
                    abs(station_offsets[(station_id, lane.line_id)] - lane.input_offset)
                    > COORD_TOLERANCE
                ):
                    raise ExitTurnInvariantError(
                        _failure(
                            exit_turn_plan,
                            "source lane compaction was not preserved",
                        )
                    )
        for transition in exit_turn_plan.lane_transitions:
            transition_routes = routes_by_edge[_edge_key(transition.edge)]
            if len(transition_routes) != 1:
                raise ExitTurnInvariantError(
                    _failure(
                        exit_turn_plan,
                        "lane transition does not bind exactly one route",
                    )
                )
            route = transition_routes[0]
            try:
                graph_edge = _graph_edge(edge_by_key, transition.edge)
            except KeyError as error:
                raise ExitTurnInvariantError(
                    _failure(exit_turn_plan, "lane transition edge is unknown")
                ) from error
            try:
                expected_route = route_lane_transition(
                    graph_edge,
                    transition.source_point,
                    transition.target_point,
                    source_offset=transition.source_offset,
                    target_offset=transition.target_offset,
                    run_direction=transition.run_direction,
                    source_runway=transition.source_runway,
                    target_runway=transition.target_runway,
                    diagonal_run=transition.diagonal_run,
                    place_at_source=(
                        transition.placement is ExitLaneTransitionPlacement.SOURCE
                    ),
                    is_inter_section=route.is_inter_section,
                )
            except ValueError as error:
                raise ExitTurnInvariantError(
                    _failure(
                        exit_turn_plan,
                        "lane transition cannot satisfy its geometry requirements",
                    )
                ) from error
            if (
                route.exit_lane_transition_plan_id != str(exit_turn_plan.id)
                or route.offset_regime is not OffsetRegime.BAKED
                or route.points != expected_route.points
                or route.curve_radii != expected_route.curve_radii
            ):
                raise ExitTurnInvariantError(
                    _failure(
                        exit_turn_plan,
                        "lane transition differs from its template decision",
                    )
                )
        axis_by_id = {str(item.id): item for item in exit_turn_plan.axes}
        assignment_by_axis = {
            axis.id: tuple(
                item for item in exit_turn_plan.assignments if item.axis_id == axis.id
            )
            for axis in exit_turn_plan.axes
        }
        for axis in exit_turn_plan.axes:
            assignments = assignment_by_axis[axis.id]
            if axis.fixed_anchor_id is not None:
                if not _fixed_axis_matches_plan(
                    axis,
                    assignments,
                    station_offsets,
                ):
                    raise ExitTurnInvariantError(
                        _failure(
                            exit_turn_plan,
                            "fixed turn axis moved away from its structural anchor",
                        )
                    )
            if any(
                assignment.run_direction is None
                or assignment.launch_coordinate is None
                or assignment.minimum_runway is None
                or (axis.coordinate - assignment.launch_coordinate)
                * assignment.run_direction.sign
                < assignment.minimum_runway - COORD_TOLERANCE
                for assignment in assignments
            ):
                raise ExitTurnInvariantError(
                    _failure(
                        exit_turn_plan,
                        "planned source turn does not satisfy its runway demand",
                    )
                )
        for assignment in exit_turn_plan.assignments:
            member_routes = routes_by_member[str(assignment.member_id)]
            if len(member_routes) != 1:
                raise ExitTurnInvariantError(
                    _failure(
                        exit_turn_plan,
                        "assignment does not bind exactly one route",
                    )
                )
            route = member_routes[0]
            if route.exit_turn_family_id != assignment.planned_family_id.value:
                raise ExitTurnInvariantError(
                    _failure(
                        exit_turn_plan,
                        "emitted route family differs from its assignment",
                    )
                )
            if assignment.axis_id is None:
                if route.exit_turn_axis_id is not None:
                    raise ExitTurnInvariantError(
                        _failure(
                            exit_turn_plan,
                            "straight continuation acquired a turn",
                        )
                    )
                if route.exit_lane_transition_plan_id is None:
                    points = apply_route_offsets(route, station_offsets)
                    if (
                        assignment.run_direction is None
                        or segment_direction(points[0], points[-1])
                        is not assignment.run_direction
                        or abs(
                            get_point_coordinate(
                                points[0], lateral_axis(assignment.run_direction)
                            )
                            - get_point_coordinate(
                                points[-1], lateral_axis(assignment.run_direction)
                            )
                        )
                        > COORD_TOLERANCE
                    ):
                        raise ExitTurnInvariantError(
                            _failure(
                                exit_turn_plan,
                                "straight continuation changed source lane",
                            )
                        )
                continue
            if (
                route.exit_turn_axis_id != str(assignment.axis_id)
                or route.exit_turn_segment_rank is None
            ):
                raise ExitTurnInvariantError(
                    _failure(exit_turn_plan, "turn assignment metadata is incomplete")
                )
            rendered_points = apply_route_offsets(route, station_offsets)
            lead_in = rendered_points[route.exit_turn_segment_rank - 1]
            start, end = rendered_points[
                route.exit_turn_segment_rank : route.exit_turn_segment_rank + 2
            ]
            axis = axis_by_id[str(assignment.axis_id)]
            expected_axis = axis.coordinate
            actual = get_point_coordinate(start, axis.axis)
            if (
                abs(actual - expected_axis) > COORD_TOLERANCE
                or abs(get_point_coordinate(end, axis.axis) - expected_axis)
                > COORD_TOLERANCE
                or assignment.run_direction is None
                or assignment.launch_coordinate is None
                or assignment.minimum_runway is None
                or abs(
                    get_point_coordinate(lead_in, axis.axis)
                    - assignment.launch_coordinate
                )
                > COORD_TOLERANCE
                or segment_direction(lead_in, start) is not assignment.run_direction
                or (
                    get_point_coordinate(start, axis.axis)
                    - get_point_coordinate(lead_in, axis.axis)
                )
                * assignment.run_direction.sign
                < assignment.minimum_runway - COORD_TOLERANCE
                or assignment.turn_direction is None
                or segment_direction(start, end) is not assignment.turn_direction
            ):
                raise ExitTurnInvariantError(
                    _failure(
                        exit_turn_plan,
                        "emitted turn differs from its planned axis or direction "
                        f"(axis {actual:g}, expected {expected_axis:g}; "
                        f"launch {lead_in!r}, expected "
                        f"{assignment.launch_coordinate!r})",
                    )
                )
