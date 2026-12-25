"""Channel and trunk normalization passes run after edge routing."""

from __future__ import annotations

import functools
import itertools
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from math import dist
from typing import TYPE_CHECKING, AbstractSet, Literal, NamedTuple, TypeVar

from networkx import Graph, connected_components

from nf_metro.layout.constants import (
    COORD_TOLERANCE,
    COORD_TOLERANCE_FINE,
    EDGE_TO_BUNDLE_CLEARANCE,
)
from nf_metro.layout.geometry import (
    AxisFrame,
    flow_port_sides,
)
from nf_metro.layout.pass_metrics import (
    active_curve_radius,
)
from nf_metro.layout.route_plan import (
    DemandAxis,
)
from nf_metro.layout.routing.common import (
    ENTRY_SIDE_DIRECTION,
    Direction,
    GapSlot,
    HTrunkSeg,
    RoutedPath,
    _h_segment_penetrates_section,
    apply_route_offsets,
    column_gap_edges,
    gap_lo_for_x,
    gap_lookup_geometry,
    initial_fanout_descent_span,
    is_orthogonal_turn,
    iter_eligible_destination_tail_bundles,
    iter_horizontal_trunks,
    iter_vertical_segments,
    leg_key,
    off_grid_gap_bundle_midpoint,
    packed_cell_neighbor_edges,
    planner_owns_segment,
    planner_owns_segment_or_boundary,
    right_normal_axis_sign,
    row_local_gap_bundle_midpoint,
    section_ids_of_stations,
    segment_direction,
    symmetric_bundle_midpoint,
    turn_unit_vectors,
)
from nf_metro.layout.routing.context import (
    _RoutingCtx,
    port_lane_coord,
)
from nf_metro.layout.routing.corners import (
    _corner_travel_units,
    bend_nests_across_edges,
    concentric_corner_radius_at,
    corner_radius_budget,
    largest_concentric_reference,
    padded_curve_radii,
    reference_anchored_radius,
    resolve_curve_radii,
    shared_leg_radius,
    turn_shift,
    wholesale_corner_translation,
    widest_coincident_radius,
)
from nf_metro.layout.routing.families import (
    LANDING_POINT_SETTLED_LATER_FAMILY_VALUES,
)
from nf_metro.layout.routing.orientation import (
    direction_vector,
    lateral_axis,
)
from nf_metro.layout.routing.reserved_bands import (
    ReservedBand,
    corridor_clearance_band,
)
from nf_metro.parser.model import MetroGraph, PortSide

if TYPE_CHECKING:
    from nf_metro.layout.route_reservations import GapCorridorBand
    from nf_metro.layout.routing.invariants import _CornerObservation
    from nf_metro.layout.routing.member_geometry import MemberGeometryExecution


@dataclass
class _VChannel:
    """One vertical channel segment of a routed inter-section path.

    Records the route, the segment's start index in ``route.points`` (so
    ``points[idx]`` and ``points[idx+1]`` are the channel endpoints), its
    current x, vertical span and direction, plus the indices of any
    flanking corners in ``route.curve_radii`` and whether each corner is
    on the OUTSIDE of its turn for this line (recomputed after re-stack).
    """

    route: RoutedPath
    idx: int
    x: float
    y_lo: float
    y_hi: float
    down: bool


_GroupKey = TypeVar("_GroupKey")
_GroupItem = TypeVar("_GroupItem")


def _group_channels_by(
    routes: list[RoutedPath],
    keyed_spans: Callable[[RoutedPath], Iterable[tuple[_GroupKey, _GroupItem]]],
) -> defaultdict[_GroupKey, list[_GroupItem]]:
    """Bucket per-route channel spans over the inter-section routes.

    ``keyed_spans`` yields ``(bucket_key, item)`` pairs for one route -- none,
    one, or several.  The fan reconciliation passes all share this
    iterate-the-inter-section-routes-and-bucket loop and differ only in which
    span they extract and how they key it, so each supplies its own
    ``keyed_spans`` and keeps its reseat/ordering/guard logic separate.

    Buckets preserve route order (and, within a route, span order): every pass
    reads a bucket's members positionally -- picking a reference member,
    ordering by rank -- so the collection order is part of each pass's contract.
    """
    groups: defaultdict[_GroupKey, list[_GroupItem]] = defaultdict(list)
    for rp in routes:
        if not rp.is_inter_section:
            continue
        for key, item in keyed_spans(rp):
            groups[key].append(item)
    return groups


def _segment_claim_band(
    ctx: _RoutingCtx, route: RoutedPath, idx: int
) -> ReservedBand | None:
    """The reserved band the ledger claims for this route segment, if any."""
    return ctx.reserved_bands.for_segment(
        route.edge.source, route.edge.target, route.line_id, idx
    )


def _segment_corridor_band(
    ctx: _RoutingCtx, route: RoutedPath, idx: int, axis: int, coordinate: float
) -> ReservedBand | GapCorridorBand | None:
    """The band segment *idx* of *route*, held at *coordinate*, owes its corridor.

    A claim over the segment is read ahead of live geometry: settlement widened
    the boundary for that corridor over the corridor's own declared span, and
    re-deriving the band from the drawn coordinate would discard that
    allocation.  A segment no claim names is measured from the gap
    *coordinate* sits in (:func:`corridor_clearance_band`), over the route's
    endpoint sections; a route between no sections spans no gap.  *axis* is
    the segment's own coordinate index.
    """
    claimed = _segment_claim_band(ctx, route, idx)
    if claimed is not None:
        return claimed
    section_ids = _route_endpoint_section_ids(ctx.graph, route)
    if not section_ids:
        return None
    start, end = route.points[idx : idx + 2]
    return corridor_clearance_band(
        ctx.graph,
        axis=axis,
        section_ids=section_ids,
        coordinate=coordinate,
        run_start=start[1 - axis],
        run_end=end[1 - axis],
    )


def _locate_slot_channel_with_slot(
    rp: RoutedPath,
    slot: GapSlot,
    graph: MetroGraph,
    *,
    reclassify_collapsed: bool = False,
) -> tuple[_VChannel, GapSlot] | None:
    """Find the vertical leg on *rp* that *slot* describes, or ``None``.

    The leg is the route segment running ``slot.direction`` whose x sits inside
    the gap ``slot`` names; a handler declares at most one slot per physical
    leg, so direction plus gap membership identifies it uniquely.  Returns
    ``None`` when no segment matches (the leg was nudged out of the gap, so the
    materialization leaves it where the handler placed it).

    A declared row whose inter-column gap holds no section on the far side
    measures zero width, so no x can sit inside it and the bracket test can
    never match.  Given *reclassify_collapsed*, such a slot instead takes a
    unique same-column leg and is re-keyed to the row that leg's geometry
    classifies into: the leg occupies the physical corridor and owes its
    neighbours their clearance, so dropping it would seat the corridor's other
    members without it.  The two readings are exclusive -- a measurable gap is
    always identified by its own bracket -- so asking for the collapsed-row
    reading can only add matches.
    """
    down = slot.direction is Direction.D
    if slot.segment is not None:
        return next(
            (
                (_VChannel(rp, k, x, y_lo, y_hi, down), slot)
                for k, x, y_lo, y_hi, seg_down in iter_vertical_segments(rp)
                if k == slot.segment and seg_down is down
            ),
            None,
        )
    left, right = column_gap_edges(
        graph, slot.gap_lo_col, slot.gap_hi_col, row=slot.row
    )
    collapsed = right <= left
    if collapsed and not reclassify_collapsed:
        return None
    lookup = gap_lookup_geometry(graph) if collapsed else None
    same_column: list[tuple[_VChannel, GapSlot]] = []
    for k, x, y_lo, y_hi, seg_down in iter_vertical_segments(rp):
        if seg_down is not down:
            continue
        channel = _VChannel(route=rp, idx=k, x=x, y_lo=y_lo, y_hi=y_hi, down=down)
        if not collapsed:
            if left - COORD_TOLERANCE <= x <= right + COORD_TOLERANCE:
                return channel, slot
            continue
        match = gap_lo_for_x(graph, x, y_lo, y_hi, lookup=lookup)
        if match is not None and match[0] == slot.gap_lo_col:
            same_column.append((channel, replace(slot, row=match[1])))
    if len(same_column) == 1:
        return same_column[0]
    return None


def _planner_owns_channel(channel: _VChannel) -> bool:
    """Whether a pre-routing plan owns this channel's final geometry."""
    return planner_owns_segment_or_boundary(channel.route, channel.idx)


def assert_planned_exit_turn_radii(
    routes: list[RoutedPath],
    ctx: _RoutingCtx,
    member_geometry: MemberGeometryExecution,
) -> None:
    """Validate terminal settled turns against their standard corner inputs,
    and every corner drawn on its corridor record against the record's corners
    and the radii the freeze gave it (:func:`_assert_record_turn_radii`).

    Routes outside settled gap allocation and pre-adoption routes without a
    published channel rank are covered after member geometry freezes. A
    non-terminal settled member feeds geometry owned by its convergence plan.
    Its final corners are covered by the member and convergence validators.
    """
    if ctx.exit_turns is None:
        return
    from nf_metro.layout.routing.exit_turns import (
        ExitTurnInvariantError,
        planned_exit_turn_corner_offsets,
    )

    _assert_record_turn_radii(routes, ctx, member_geometry)
    for route in routes:
        edge_key = (route.edge.source, route.edge.target, route.line_id)
        settled = ctx.settled_exit_turns.get(edge_key)
        if settled is None:
            continue
        channel_rank = route.exit_turn_segment_rank
        if channel_rank is None:
            continue
        if not settled.validate_corner_radii:
            continue
        membership = ctx.exit_turns.membership_for_edge(route.edge)
        if route.curve_radii is None or membership is None:
            raise ExitTurnInvariantError(
                f"settled exit-turn member {edge_key!r} has incomplete corner ownership"
            )
        planned_offsets = planned_exit_turn_corner_offsets(membership)
        if planned_offsets is None:
            raise ExitTurnInvariantError(
                f"settled exit-turn member {edge_key!r} has no planned corner offsets"
            )
        allocated_offsets = route.concentric_corner_offsets_by_segment.get(channel_rank)
        allocated_bases = route.concentric_corner_bases_by_segment.get(channel_rank)
        if allocated_offsets is None or allocated_bases is None:
            raise ExitTurnInvariantError(
                f"settled exit-turn member {edge_key!r} has no recorded concentric "
                "inputs"
            )
        corner_inputs = tuple(
            zip(
                (channel_rank - 1, channel_rank),
                (
                    allocated if allocated is not None else planned
                    for allocated, planned in zip(
                        allocated_offsets, planned_offsets, strict=True
                    )
                ),
                allocated_bases,
                strict=True,
            )
        )
        # These families settle the landing-side (channel_rank) corner after gap
        # allocation, so only the entry-side (channel_rank - 1) corner exists to
        # hold here. Every other family owns both corners at this point, so a
        # missing landing corner in one of those is a genuine defect.
        if route.exit_turn_family_id in LANDING_POINT_SETTLED_LATER_FAMILY_VALUES:
            corner_inputs = corner_inputs[:1]
        for radius_index, dx, base_radius in corner_inputs:
            if (
                dx is None
                or base_radius is None
                or not 0 <= radius_index < len(route.curve_radii)
                or radius_index + 2 >= len(route.points)
            ):
                raise ExitTurnInvariantError(
                    f"settled exit-turn member {edge_key!r} has incomplete "
                    f"concentric inputs at radius index {radius_index}"
                )
            prev, corner, nxt = route.points[radius_index : radius_index + 3]
            expected_radius = concentric_corner_radius_at(
                prev, corner, nxt, dx, base_radius
            )
            if (
                abs(route.curve_radii[radius_index] - expected_radius)
                > COORD_TOLERANCE_FINE
            ):
                raise ExitTurnInvariantError(
                    f"planned gap channel {route.edge.source}->{route.edge.target} "
                    f"line {route.line_id} corner radius "
                    f"{route.curve_radii[radius_index]!r} at index {radius_index} "
                    "differs from its "
                    f"allocated bundle radius {expected_radius!r}"
                )


def _record_stated_corners(
    route: RoutedPath, ctx: _RoutingCtx
) -> list[tuple[float, float]]:
    """*route*'s polyline as its corridor record states it: the points
    :func:`route_seated` builds from the record's runs and seats."""
    from nf_metro.layout.routing.centrelines import record_corner_base, route_seated
    from nf_metro.layout.routing.exit_turns import ExitTurnInvariantError

    edge = route.edge
    src, tgt = ctx.graph.edge_endpoints(edge)
    seated = route_seated(
        ctx,
        edge,
        src,
        tgt,
        base_radius=record_corner_base(ctx, edge, src, tgt),
        min_radius=COORD_TOLERANCE,
    )
    if seated is None or seated.curve_radii is None:
        raise ExitTurnInvariantError(
            f"record route {edge.source}->{edge.target} line {route.line_id} "
            "has no route on its record"
        )
    return list(seated.points)


def _assert_record_turn_radii(
    routes: list[RoutedPath],
    ctx: _RoutingCtx,
    member_geometry: MemberGeometryExecution,
) -> None:
    """Hold every corner of every route drawn on its corridor record at the
    vertex the record states and at the radius the freeze's concentric cohort
    sizing gave it.  No point or radius is read from a drawn route.  A route's
    ends are not compared: a convergence plan seats a feeder's landing on its
    trunk."""
    from nf_metro.layout.routing.centrelines import drawn_on_record
    from nf_metro.layout.routing.exit_turns import ExitTurnInvariantError

    for route in routes:
        if not drawn_on_record(
            ctx, (route.edge.source, route.edge.target, route.line_id)
        ):
            continue
        label = (
            f"record route {route.edge.source}->{route.edge.target} "
            f"line {route.line_id}"
        )
        stated = _record_stated_corners(route, ctx)
        frozen = member_geometry.frozen_curve_radii(route.edge)
        if frozen is None:
            raise ExitTurnInvariantError(f"{label} has no radii from the freeze")
        if (
            route.curve_radii is None
            or len(stated) != len(route.points)
            or any(
                dist(stated_corner, drawn_corner) > COORD_TOLERANCE_FINE
                for stated_corner, drawn_corner in zip(
                    stated[1:-1], route.points[1:-1], strict=True
                )
            )
        ):
            raise ExitTurnInvariantError(
                f"{label} does not turn at its record's corners"
            )
        for radius_index, (drawn, want) in enumerate(
            zip(route.curve_radii, frozen, strict=True)
        ):
            if abs(drawn - want) > COORD_TOLERANCE_FINE:
                raise ExitTurnInvariantError(
                    f"{label} corner radius {drawn!r} at index "
                    f"{radius_index} differs from its cohort radius {want!r}"
                )


@dataclass
class _HTrunk:
    """One horizontal bypass-trunk segment of an inter-section route.

    The trunk is the interior horizontal leg of a U-shaped bypass
    (``points[k] -> points[k+1]``), flanked by a vertical descent on each
    side.  ``y`` is its current channel Y, ``x_lo``/``x_hi`` its X span,
    and ``dips_down`` records whether the U dips below its flanking legs
    (the common case: source/target sit above the trunk).
    """

    route: RoutedPath
    idx: int
    y: float
    x_lo: float
    x_hi: float
    dips_down: bool
    sign_x: int  # traversal direction along the trunk: +1 left->right, -1 right->left


def _collect_htrunks(
    routes: list[RoutedPath], *, include_exempt: bool = False
) -> list[_HTrunk]:
    """Find every horizontal bypass-trunk segment in inter-section routes.

    A trunk is an interior horizontal segment (not the first or last leg)
    whose two flanking neighbours are both vertical, i.e. the bottom (or
    top) leg of a U-shaped :func:`_route_bypass` route.

    With *include_exempt*, ``normalize_exempt`` routes are collected too;
    callers use these as read-only obstacles (their geometry is owned by
    their own handler and must not be restacked).
    """
    out: list[_HTrunk] = []
    for rp in routes:
        if not rp.is_inter_section:
            continue
        if rp.normalize_exempt and not include_exempt:
            continue
        for k, seg in iter_horizontal_trunks(rp):
            out.append(
                _HTrunk(
                    route=rp,
                    idx=k,
                    y=seg.y,
                    x_lo=seg.x_lo,
                    x_hi=seg.x_hi,
                    dips_down=seg.before_y < seg.y - COORD_TOLERANCE,
                    sign_x=1 if seg.xb > seg.xa else -1,
                )
            )
    return out


SemanticEndCornerKey = tuple[str, str, Direction, Direction]


def semantic_end_corners(
    route: RoutedPath, points: Sequence[tuple[float, float]]
) -> tuple[tuple[SemanticEndCornerKey, int], ...]:
    """*route*'s first and last orthogonal corners on *points*, with their ranks.

    Each is keyed by its kind (``"source"`` or ``"target"``), the station at
    that end of the route, and its incoming and outgoing directions.
    """
    corners: list[tuple[int, Direction, Direction]] = []
    for rank in range(1, len(points) - 1):
        incoming = segment_direction(points[rank - 1], points[rank])
        outgoing = segment_direction(points[rank], points[rank + 1])
        if (
            incoming is not None
            and outgoing is not None
            and incoming is not outgoing
            and is_orthogonal_turn(points[rank - 1], points[rank], points[rank + 1])
        ):
            corners.append((rank, incoming, outgoing))
    if not corners:
        return ()
    (first, first_in, first_out), (last, last_in, last_out) = corners[0], corners[-1]
    return (
        (("source", route.edge.source, first_in, first_out), first),
        (("target", route.edge.target, last_in, last_out), last),
    )


class _ConcentricCorner(NamedTuple):
    route: RoutedPath
    rank: int
    points: list[tuple[float, float]]
    incoming: tuple[float, float]
    outgoing: tuple[float, float]


_Leg = Literal["in", "out"]


class _Cohort(NamedTuple):
    members: list[_ConcentricCorner]
    right_angle: bool
    # Every member's curve must meet this leg at one point.
    shared_leg: _Leg | None = None
    # A cross-edge family seats only with every member at the base radius or
    # wider, else its end-key cohorts are sized in its place.
    across_edges: bool = False
    fallback: tuple[_Cohort, ...] = ()


@dataclass(frozen=True)
class CrossEdgeNesting:
    """Link right-angle corners of distinct edges that bend together.

    A family holding a corner of a route whose ``id`` is in *fixed_route_ids*
    is left out: that radius may not change, and nesting the rest of the
    family without it would leave the bend off-centre.
    """

    fixed_route_ids: frozenset[int] = frozenset()


def _right_angle_directions(
    prev: tuple[float, float], corner: tuple[float, float], nxt: tuple[float, float]
) -> tuple[Direction, Direction] | None:
    """The travel directions into and out of *corner* when its legs are one
    horizontal and one vertical."""
    if not is_orthogonal_turn(prev, corner, nxt):
        return None
    incoming = segment_direction(prev, corner)
    outgoing = segment_direction(corner, nxt)
    assert incoming is not None and outgoing is not None
    return incoming, outgoing


_CornerKeys = defaultdict[tuple[object, ...], list[_ConcentricCorner]]


def _right_angle_corner(
    route: RoutedPath,
    points: list[tuple[float, float]],
    rank: int,
    incoming: Direction,
    outgoing: Direction,
) -> _ConcentricCorner:
    in_vec, out_vec = direction_vector(incoming), direction_vector(outgoing)
    return _ConcentricCorner(
        route,
        rank,
        points,
        (float(in_vec[0]), float(in_vec[1])),
        (float(out_vec[0]), float(out_vec[1])),
    )


def _keyed_concentric_corners(
    routes: list[RoutedPath],
    station_offsets: Mapping[tuple[str, str], float],
) -> tuple[_CornerKeys, _CornerKeys, list[_ConcentricCorner]]:
    """The right-angle and the diagonal corners that may turn with others,
    each keyed so only corners turning the same way at the same kind of place
    share a key, and every other right-angle corner of a handler-sized route
    but its exit-turn corner."""
    right_angle: _CornerKeys = defaultdict(list)
    diagonal: _CornerKeys = defaultdict(list)
    middles: list[_ConcentricCorner] = []
    for route in routes:
        if len(route.points) < 3:
            continue
        points = apply_route_offsets(route, station_offsets)

        right_angles: list[tuple[int, Direction, Direction]] = []
        for rank in range(1, len(points) - 1):
            prev, corner, nxt = points[rank - 1], points[rank], points[rank + 1]
            directions = _right_angle_directions(prev, corner, nxt)
            if directions is not None:
                right_angles.append((rank, *directions))
                continue
            units = turn_unit_vectors(prev, corner, nxt)
            if units is None:
                continue
            u_in, u_out = units
            diagonal[leg_key(u_in), leg_key(u_out)].append(
                _ConcentricCorner(route, rank, points, u_in, u_out)
            )
        if route.curve_radii is None or not right_angles:
            continue
        for kind, owner, (rank, incoming, outgoing) in (
            ("source", route.edge.source, right_angles[0]),
            ("target", route.edge.target, right_angles[-1]),
        ):
            if (
                kind == "source" and route.exit_lane_transition_plan_id is not None
            ) or (kind == "target" and route.exit_turn_segment_rank == rank):
                continue
            right_angle[kind, owner, incoming, outgoing].append(
                _right_angle_corner(route, points, rank, incoming, outgoing)
            )
        middles.extend(
            _right_angle_corner(route, points, rank, incoming, outgoing)
            for rank, incoming, outgoing in right_angles[1:-1]
            if route.exit_turn_segment_rank != rank
        )
    return right_angle, diagonal, middles


def _translation_components(
    corners: list[_ConcentricCorner],
) -> list[list[_ConcentricCorner]]:
    """Group *corners* into chains of wholesale translations of one another."""
    components: list[list[_ConcentricCorner]] = []
    pending = set(range(len(corners)))
    while pending:
        first = pending.pop()
        component = {first}
        frontier = [first]
        while frontier:
            anchor = corners[frontier.pop()]
            for candidate in list(pending):
                other = corners[candidate]
                if wholesale_corner_translation(
                    other.points[other.rank],
                    anchor.points[anchor.rank],
                    other.incoming,
                    other.outgoing,
                ):
                    pending.remove(candidate)
                    component.add(candidate)
                    frontier.append(candidate)
        components.append([corners[index] for index in sorted(component)])
    return components


def _split_at_bundle_gaps(
    component: list[_ConcentricCorner], pitch: float
) -> list[list[_ConcentricCorner]]:
    """Split *component* wherever neighbouring lanes sit two bundle *pitches*
    or more apart across their incoming legs, so separate bundles that happen
    to share a bisector turn on their own. Neighbouring lanes of one bundle sit
    a pitch apart where they leave their stations, a little more across a
    diagonal leg.
    """
    anchor = component[0]
    normal = (-anchor.incoming[1], anchor.incoming[0])
    origin = anchor.points[anchor.rank]

    def offset(member: _ConcentricCorner) -> float:
        vertex = member.points[member.rank]
        return (vertex[0] - origin[0]) * normal[0] + (vertex[1] - origin[1]) * normal[1]

    ordered = sorted(component, key=offset)
    groups: list[list[_ConcentricCorner]] = [[ordered[0]]]
    for prev, member in zip(ordered, ordered[1:]):
        if offset(member) - offset(prev) >= 2 * pitch - COORD_TOLERANCE_FINE:
            groups.append([])
        groups[-1].append(member)
    position = {id(member): index for index, member in enumerate(component)}
    return [sorted(group, key=lambda m: position[id(m)]) for group in groups]


def _concentric_corner_cohorts(
    routes: list[RoutedPath],
    station_offsets: Mapping[tuple[str, str], float],
    respect_owned_corners: bool,
    pitch: float,
    cross_edge: CrossEdgeNesting | None = None,
) -> list[_Cohort]:
    """Group the bundle corners that turn together into cohorts.

    Two kinds of corner take part. A right-angle turn takes part only as a
    route's first or last such turn (its source or landing corner) on a route
    whose handler sized its corners, which is where a bundle's lanes turn
    wholesale. Every other turn - any corner with a diagonal leg - takes part
    wherever it is, its cohort bounded to one bundle: neighbouring lanes less
    than two *pitches* apart. Corners join one cohort when they turn the
    same way and are wholesale translations of one another along their turn's
    bisector. A cohort holding two corners of one route, or (when
    *respect_owned_corners*) any corner a planner owns, is left alone. When
    sizing for the plan (*respect_owned_corners* off), so is a cohort with a
    route its handler left unsized: the plan records that route's radii as
    ``None``, which later passes read as not handler-sized, so only the final
    post-emission sizing may give it radii.

    Given *cross_edge*, right-angle corners on two or more edges that
    :func:`_cross_edge_families` links form one family cohort instead, seated
    only with every member at the base radius or wider and otherwise replaced
    by its members' end-key cohorts.  It takes the place of its first end-key
    cohort, or follows every end-key cohort when it holds none.
    """
    right_angle, diagonal, middles = _keyed_concentric_corners(routes, station_offsets)

    def eligible(group: list[_ConcentricCorner]) -> bool:
        return (
            len(group) >= 2
            and len({id(m.route) for m in group}) == len(group)
            and not (
                respect_owned_corners
                and any(
                    planner_owns_segment_or_boundary(m.route, m.rank) for m in group
                )
            )
            and (
                respect_owned_corners
                or all(m.route.curve_radii is not None for m in group)
            )
        )

    components = [
        component
        for corners in right_angle.values()
        for component in _translation_components(corners)
    ]
    families = (
        []
        if cross_edge is None
        else [
            family
            for family in _cross_edge_families(components, middles, pitch)
            if eligible(family)
            and not any(id(m.route) in cross_edge.fixed_route_ids for m in family)
        ]
    )
    family_of = {
        (id(member.route), member.rank): index
        for index, family in enumerate(families)
        for member in family
    }
    fallbacks: list[list[_Cohort]] = [[] for _ in families]
    cohorts: list[_Cohort | int] = []
    for component in components:
        index = family_of.get((id(component[0].route), component[0].rank))
        if index is None:
            if eligible(component):
                cohorts.append(_Cohort(component, True))
            continue
        if index not in cohorts:
            cohorts.append(index)
        if eligible(component):
            fallbacks[index].append(_Cohort(component, True))
    cohorts.extend(index for index in range(len(families)) if index not in cohorts)
    sized = [
        entry
        if isinstance(entry, _Cohort)
        else _Cohort(
            families[entry],
            True,
            across_edges=True,
            fallback=tuple(fallbacks[entry]),
        )
        for entry in cohorts
    ]
    diagonal_groups = [
        group
        for corners in diagonal.values()
        for component in _translation_components(corners)
        for group in _split_at_bundle_gaps(component, pitch)
    ]
    for groups, shared_leg in _fused_diagonal_families(diagonal_groups):
        family = [member for group in groups for member in group]
        if shared_leg is not None and eligible(family):
            sized.append(_Cohort(family, False, shared_leg))
            continue
        sized.extend(_Cohort(group, False) for group in groups if eligible(group))
    return sized


def _corners_nest(a: _ConcentricCorner, b: _ConcentricCorner, pitch: float) -> bool:
    """Whether two corners turning one bend nest as one corner or as lanes.

    The same line at one vertex is one corner drawn by overlaid routes; distinct
    lines nest by :func:`bend_nests_across_edges`.
    """
    if a.route.line_id == b.route.line_id:
        point_a, point_b = a.points[a.rank], b.points[b.rank]
        return (
            abs(point_a[0] - point_b[0]) <= COORD_TOLERANCE
            and abs(point_a[1] - point_b[1]) <= COORD_TOLERANCE
        )
    return bend_nests_across_edges(
        a.points[a.rank - 1 : a.rank + 2],
        b.points[b.rank - 1 : b.rank + 2],
        a.incoming,
        a.outgoing,
        pitch,
    )


def _cross_edge_families(
    components: list[list[_ConcentricCorner]],
    middles: list[_ConcentricCorner],
    pitch: float,
) -> list[list[_ConcentricCorner]]:
    """Right-angle corners nesting as one bend across two or more edges.

    A family is a connected set of corners under two links: membership of one
    end-key translation component, and :func:`_corners_nest` between corners
    turning the same bend.  A corner traversed backwards turns the same bend.
    Families come in the order of their first corner, end-key corners first,
    members in that order.
    """
    members: dict[tuple[int, int], _ConcentricCorner] = {}
    for corner in [*(m for component in components for m in component), *middles]:
        members.setdefault((id(corner.route), corner.rank), corner)
    keys = list(members)
    linked: Graph[tuple[int, int]] = Graph()
    linked.add_nodes_from(keys)
    for component in components:
        linked.add_edges_from(
            itertools.pairwise((id(m.route), m.rank) for m in component)
        )
    by_bend: defaultdict[tuple[float, float], list[tuple[int, int]]] = defaultdict(list)
    for key, corner in members.items():
        by_bend[
            (
                round(corner.outgoing[0] - corner.incoming[0], 3),
                round(corner.outgoing[1] - corner.incoming[1], 3),
            )
        ].append(key)
    for bend in by_bend.values():
        for index, a in enumerate(bend):
            for b in bend[index + 1 :]:
                if _corners_nest(members[a], members[b], pitch):
                    linked.add_edge(a, b)
    position = {key: index for index, key in enumerate(keys)}
    families = [
        [members[key] for key in sorted(component, key=position.__getitem__)]
        for component in connected_components(linked)
        if len(
            {
                (members[key].route.edge.source, members[key].route.edge.target)
                for key in component
            }
        )
        > 1
    ]
    return sorted(
        families, key=lambda family: position[(id(family[0].route), family[0].rank)]
    )


def _fused_diagonal_families(
    groups: list[list[_ConcentricCorner]],
) -> list[tuple[list[list[_ConcentricCorner]], _Leg | None]]:
    """Join diagonal corner *groups* that one line's fused turns link.

    Edges of one line turning onto, or off, one leg at one vertex draw that leg
    as one stroke, whichever other lines each edge bundles with, so every
    corner of the groups they link is one family whose curves meet that shared
    leg at a single point.  Corners link by line, vertex (to the pixel
    :func:`check_coincident_corner_radii` buckets by) and leg direction,
    outgoing legs first.  A family shares one leg's direction; an unlinked
    group stays alone.
    """
    families: list[tuple[list[int], _Leg | None]] = []
    claimed: set[int] = set()
    sides: tuple[_Leg, _Leg] = ("out", "in")
    for side in sides:
        linked: Graph[int] = Graph()
        linked.add_nodes_from(i for i in range(len(groups)) if i not in claimed)
        by_turn: defaultdict[tuple[object, ...], list[int]] = defaultdict(list)
        for index in linked.nodes:
            for member in groups[index]:
                vertex = member.points[member.rank]
                leg = member.outgoing if side == "out" else member.incoming
                key = (member.route.line_id, round(vertex[0]), round(vertex[1]))
                by_turn[(*key, leg_key(leg))].append(index)
        for indices in by_turn.values():
            linked.add_edges_from(itertools.pairwise(indices))
        for component in connected_components(linked):
            if len(component) > 1:
                families.append((sorted(component), side))
                claimed.update(component)
    families.extend(([i], None) for i in range(len(groups)) if i not in claimed)
    return [
        ([groups[i] for i in indices], side)
        for indices, side in sorted(families, key=lambda family: family[0][0])
    ]


def _shared_leg_projection(
    shared_leg: _Leg | None,
) -> Callable[[_ConcentricCorner], float] | None:
    """How much longer each corner's arm is, up to a constant, for every curve
    of a fused family to meet its *shared_leg* at one point.

    A curve meets its outgoing leg one arm past the vertex and its incoming leg
    one arm before it.
    """
    if shared_leg is None:
        return None
    sign = 1.0 if shared_leg == "in" else -1.0

    def along(corner: _ConcentricCorner) -> float:
        vertex = corner.points[corner.rank]
        leg = corner.incoming if shared_leg == "in" else corner.outgoing
        return sign * (vertex[0] * leg[0] + vertex[1] * leg[1])

    return along


class _SizedBy(NamedTuple):
    order: int
    shift: float
    right_angle: bool


class _PreparedCorner(NamedTuple):
    member: _ConcentricCorner
    radius_index: int
    shift: float
    radii: list[float]
    shared: list[tuple[int, float]]


def _size_concentric_cohorts(
    routes: list[RoutedPath],
    curve_radius: float,
    station_offsets: Mapping[tuple[str, str], float],
    pitch: float,
    *,
    respect_owned_corners: bool = True,
    cross_edge: CrossEdgeNesting | None = None,
) -> list[list[tuple[RoutedPath, int]]]:
    """Size every cohort of bundle corners about one shared centre.

    Each lane's radius is the innermost lane's plus its :func:`turn_shift`
    (for a fused family, its :func:`_shared_leg_projection`), with the
    innermost lane's the largest any lane asks for that every lane's
    :func:`corner_radius_budget` allows. Right-angle corners also publish their
    X offset and reference for the channel passes that read them.

    A diagonal cohort shares each leg with the corner at its far end, unless
    an earlier cohort or a right-angle cohort sizes that corner, or (when
    *respect_owned_corners*) a planner owns it: it counts that corner at no
    more than half of what the leg leaves once both shifts are taken off (a
    corner no cohort sizes has none), plus that corner's own shift, and leaves
    that corner no more than the rest of the leg.  A leg too short for both
    corners at the base radius is so split evenly rather than left to
    whichever corner is sized first.  A corner the leg is not shared with
    counts at its own radius and is never written.

    *cross_edge* adds the cross-edge families of
    :func:`_concentric_corner_cohorts`.  Returns each cohort written, as its
    ``(route, rank)`` members.
    """
    cohorts = _concentric_corner_cohorts(
        routes, station_offsets, respect_owned_corners, pitch, cross_edge
    )
    shifted = {
        id(cohort): _cohort_shifts(cohort)
        for top in cohorts
        for cohort in (top, *top.fallback)
    }
    sized_by = {
        (id(member.route), member.rank - 1): _SizedBy(order, shift, cohort.right_angle)
        for order, top in enumerate(cohorts)
        for cohort in (*top.fallback, top)
        for member, shift in zip(cohort.members, shifted[id(cohort)][1])
    }
    written: list[list[tuple[RoutedPath, int]]] = []
    for order, top in enumerate(cohorts):
        for cohort in (top, *top.fallback):
            if _size_cohort(
                cohort,
                *shifted[id(cohort)],
                order,
                sized_by,
                curve_radius,
                respect_owned_corners,
            ):
                written.append([(m.route, m.rank) for m in cohort.members])
                if cohort is top:
                    break
    return written


def _size_cohort(
    cohort: _Cohort,
    inner_vertex: tuple[float, float],
    shifts: list[float],
    order: int,
    sized_by: Mapping[tuple[int, int], _SizedBy],
    curve_radius: float,
    respect_owned_corners: bool,
) -> bool:
    """Write *cohort*'s radii about one shared centre; ``False``, writing
    nothing, when no reference fits every lane or seats a family at its floor."""
    prepared: list[_PreparedCorner] = []
    budgets: list[tuple[float, float]] = []
    ceiling = curve_radius
    for member, shift in zip(cohort.members, shifts):
        radius_index = member.rank - 1
        radii = padded_curve_radii(
            member.points, member.route.curve_radii, curve_radius
        )
        counted, shared = (
            (radii, [])
            if cohort.right_angle
            else _shared_far_corners(
                member, shift, radii, order, sized_by, respect_owned_corners
            )
        )
        budgets.append(
            (corner_radius_budget(member.points, counted, radius_index), shift)
        )
        ceiling = max(ceiling, radii[radius_index] - shift)
        prepared.append(_PreparedCorner(member, radius_index, shift, radii, shared))
    reference = largest_concentric_reference(ceiling, budgets)
    if reference is None or (
        cohort.across_edges and reference < curve_radius - COORD_TOLERANCE_FINE
    ):
        return False
    for member, radius_index, shift, radii, shared in prepared:
        route = member.route
        route.curve_radii = radii
        route.curve_radii[radius_index] = reference_anchored_radius(shift, reference)
        for neighbour, leg in shared:
            route.curve_radii[neighbour] = shared_leg_radius(
                route.curve_radii[neighbour], leg, route.curve_radii[radius_index]
            )
        if cohort.right_angle:
            member.route.record_concentric_corner(
                radius_index,
                member.points[member.rank][0] - inner_vertex[0],
                reference,
            )
    return True


def _shared_far_corners(
    member: _ConcentricCorner,
    shift: float,
    radii: list[float],
    order: int,
    sized_by: Mapping[tuple[int, int], _SizedBy],
    respect_owned_corners: bool,
) -> tuple[list[float], list[tuple[int, float]]]:
    """The radii *member*'s diagonal corner budgets against, and each
    ``(far corner, leg)`` it shares a leg with, as
    :func:`_size_concentric_cohorts` splits them."""
    radius_index = member.rank - 1
    counted = list(radii)
    shared: list[tuple[int, float]] = []
    for neighbour in (radius_index - 1, radius_index + 1):
        if not 0 <= neighbour < len(radii):
            continue
        sizer = sized_by.get((id(member.route), neighbour))
        if sizer is not None and (sizer.right_angle or sizer.order <= order):
            continue
        if respect_owned_corners and planner_owns_segment_or_boundary(
            member.route, neighbour + 1
        ):
            continue
        other_shift = 0.0 if sizer is None else sizer.shift
        leg = dist(
            member.points[min(radius_index, neighbour) + 1],
            member.points[max(radius_index, neighbour) + 1],
        )
        share = max(0.0, (leg - shift - other_shift) / 2 + other_shift)
        counted[neighbour] = min(counted[neighbour], share)
        shared.append((neighbour, leg))
    return counted, shared


def _cohort_shifts(cohort: _Cohort) -> tuple[tuple[float, float], list[float]]:
    """A cohort's innermost vertex and each member's radius above the innermost."""
    members = cohort.members
    turn_in, turn_out = members[0].incoming, members[0].outgoing
    outward = (turn_in[0] - turn_out[0], turn_in[1] - turn_out[1])
    inner = min(
        members,
        key=lambda m: (
            m.points[m.rank][0] * outward[0] + m.points[m.rank][1] * outward[1]
        ),
    )
    inner_vertex = inner.points[inner.rank]
    along = _shared_leg_projection(cohort.shared_leg)
    if along is not None:
        inner_along = min(along(m) for m in members)
        return inner_vertex, [along(m) - inner_along for m in members]
    return inner_vertex, [
        turn_shift(
            m.points[m.rank - 1],
            m.points[m.rank],
            m.points[m.rank + 1],
            (
                m.points[m.rank][0] - inner_vertex[0],
                m.points[m.rank][1] - inner_vertex[1],
            ),
        )
        for m in members
    ]


def _declared_htrunks(routes: list[RoutedPath]) -> list[_HTrunk]:
    """Every horizontal bypass trunk whose handler declared a :class:`TrunkSlot`.

    The trunks the materialization pass owns: exempt and non-exempt alike,
    filtered to those carrying a declared slot so an undeclared leg (which would
    have no gap to fan into) is left to :func:`_dogleg_off_exempt_trunks`.

    Read on :func:`planner_owns_segment_or_boundary` rather than the
    segment-boundary half alone, which is the rule the guards that close on the
    result read: a trunk leg can itself be a planned exit turn's segment, whose
    Y the fan would then choose against the plan.
    """
    return [
        t
        for t in _collect_htrunks(routes, include_exempt=True)
        if t.route.trunk_slot is not None
        and not planner_owns_segment_or_boundary(t.route, t.idx)
    ]


def _group_channel_trunks(trunks: list[_HTrunk], step: float) -> list[list[_HTrunk]]:
    """Group horizontal bypass trunks that visually share one channel.

    Trunks belong together when they share a dip direction and transitively
    overlap in X within one channel.  Channel membership is decided two ways:

    - When both trunks declare the SAME inter-row gap (the ``gap_upper_row`` on
      their :class:`TrunkSlot`), they share that channel however far apart their
      current Ys sit.  Several bypass routes that dip into one inter-row gap are
      one visual channel even when their per-bundle ``nest_offset`` left them a
      smear of distinct Ys, so they must fan into a single tight ``OFFSET_STEP``
      bundle rather than separate loose groups.
    - For a deep cross-row dive declaring no gap (``gap_upper_row is None``)
      membership falls back to proximity to the NEAREST current member: such
      trunks arrive pre-stacked by their per-bundle ``nest_offset``, so a trunk
      one ``step`` deeper than the group's current deepest member still belongs.
      A genuinely separate channel a full row away (Ys far outside the chain)
      then starts its own group.

    The shared X-overlap requirement keeps distinct corridors in the same gap
    band - different X regions that never overlap - in separate groups.
    """
    band = max(step, COORD_TOLERANCE)

    def _same_channel(o: _HTrunk, t: _HTrunk) -> bool:
        go, gt = o.route.trunk_slot, t.route.trunk_slot
        if (
            go is not None
            and gt is not None
            and go.gap_upper_row is not None
            and go.gap_upper_row == gt.gap_upper_row
        ):
            return True
        return abs(o.y - t.y) <= band

    groups: list[list[_HTrunk]] = []
    for t in sorted(trunks, key=lambda t: (t.dips_down, t.y, t.x_lo)):
        placed = False
        for grp in groups:
            if grp[0].dips_down != t.dips_down:
                continue
            if not any(_same_channel(o, t) for o in grp):
                continue
            if any(t.x_lo < o.x_hi and o.x_lo < t.x_hi for o in grp):
                grp.append(t)
                placed = True
                break
        if not placed:
            groups.append([t])
    return groups


def _final_port_approach(rp: RoutedPath) -> _VChannel | None:
    """The final vertical descent into a port, when the tail ends on a vertical.

    A converging port approach usually ends ``... (vx, y) -> (vx, ey) ->
    (ex, ey)``: a vertical leg into the entry Y, then a short horizontal lead
    into the port (``idx`` points at ``points[-3]``).  When the feeder is
    aligned on the port's own X it lands as a bare vertical drop with no
    horizontal lead -- ``... (vx, y) -> (vx, ey)`` -- and the final segment
    itself is the descent (``idx`` points at ``points[-2]``).  Returns the
    ``_VChannel`` for that vertical, or ``None`` when the tail does not end on
    one.
    """
    pts = rp.points
    if len(pts) < 2:
        return None
    x1, y1 = pts[-1]
    x2, y2 = pts[-2]
    if abs(x2 - x1) <= COORD_TOLERANCE and abs(y2 - y1) > COORD_TOLERANCE:
        return _VChannel(
            route=rp,
            idx=len(pts) - 2,
            x=x1,
            y_lo=min(y1, y2),
            y_hi=max(y1, y2),
            down=y1 > y2,
        )
    if len(pts) < 3:
        return None
    x3, y3 = pts[-3]
    if abs(y2 - y1) > COORD_TOLERANCE or abs(x2 - x1) <= COORD_TOLERANCE:
        return None  # last segment is not a horizontal lead
    if abs(x3 - x2) > COORD_TOLERANCE or abs(y3 - y2) <= COORD_TOLERANCE:
        return None  # second-to-last segment is not a vertical descent
    return _VChannel(
        route=rp,
        idx=len(pts) - 3,
        x=x2,
        y_lo=min(y2, y3),
        y_hi=max(y2, y3),
        down=y2 > y3,
    )


class _Coincidence(NamedTuple):
    """A set of same-line vertical legs to fuse, and the X they share."""

    channels: list[_VChannel]
    ref_x: float


def _reconcile_moved_gap_slot(ch: _VChannel, new_x: float, graph: MetroGraph) -> None:
    """Retarget a fused leg's :class:`GapSlot` to the gap it lands in.

    A coincidence fusion snaps a vertical leg onto a shared reference X that can
    lie in a different inter-column gap than the one the handler declared.  The
    declaration is spent for placement (:func:`_materialize_gap_slots` runs
    earlier), but the render backstop :func:`check_gap_channels_materialized`
    reads it: a leg whose declared gap column disagrees with the gap it occupies
    reads as an undeclared channel and aborts the render.  Point the leg's slot
    at the gap the fused X falls in so the declaration matches the geometry.  A
    fused X outside every gap needs no action -- the backstop only checks in-gap
    legs, so a stale slot describing no leg is inert.  Coordinates are untouched;
    only the symbolic declaration moves.
    """
    new = gap_lo_for_x(graph, new_x, ch.y_lo, ch.y_hi)
    old = gap_lo_for_x(graph, ch.x, ch.y_lo, ch.y_hi)
    if new is None or new == old:
        return
    down = ch.down
    new_lo, new_row = new
    ch.route.gap_slots = [
        s
        for s in ch.route.gap_slots
        if not (
            old is not None
            and s.gap_lo_col == old[0]
            and (s.direction is Direction.D) == down
        )
    ]
    ch.route.declare_gap_slot(
        lo_col=new_lo,
        hi_col=new_lo + 1,
        row=new_row,
        direction=Direction.D if down else Direction.U,
        slot_index=0,
        n_slots=1,
    )


def _seat_merge_feeder_opening(
    route: RoutedPath,
    coordinate: float,
    graph: MetroGraph,
    *,
    planned: bool = False,
    carry_tail: bool = True,
) -> None:
    """Seat a merge feeder's opening turn on its planned shared axis.

    ``carry_tail`` translates everything past the opening with it, which is what
    keeps a route whose whole run hangs off that turn intact.  A caller whose
    plan states the rest of the run independently passes ``False``: carrying the
    tail there would slide geometry the plan has already positioned.
    """
    channel = (
        _opening_fanout_descent(route) if planned else _initial_fanout_descent(route)
    )
    if channel is None:
        return
    delta = coordinate - channel.x
    if abs(delta) <= COORD_TOLERANCE:
        return
    tail_start = channel.idx + 2
    _reconcile_moved_gap_slot(channel, coordinate, graph)
    _set_vchannel_x(channel, coordinate)
    if not carry_tail:
        return
    route.points = [
        (x + delta, y) if rank >= tail_start else (x, y)
        for rank, (x, y) in enumerate(route.points)
    ]


def _unify_coincident_corner_radii(
    routes: list[RoutedPath], *, include_owned: bool = False
) -> None:
    """Give same-line turns shared by several legs one radius.

    Fusing same-line legs onto one channel leaves each with the flanking radius
    its handler assigned -- a solo leg the base radius, a leg that is the outer
    member of a concentric multi-line bundle a wider one.  Where fused legs share
    a turn vertex the two arcs draw concentrically a few pixels apart: the
    doubled corner :func:`check_coincident_corner_radii` forbids.  Snap each
    shared turn to the widest common reference radius every coincident leg can
    draw without clamping, so the fused stroke reads as one clean arc: the
    widest radius any leg asks for, capped by every leg's
    :func:`corner_radius_budget`.  Buckets settle in turn, each against its
    neighbouring corners' radii as they then stand.  Planning
    calls this with ``include_owned`` before immutable templates are published.
    The post-emission call leaves a complete cohort alone when any member is
    planner-owned.

    Bundle-mates of different lines sit ``OFFSET_STEP`` apart and never share a
    vertex, so their concentric nesting is untouched; only truly coincident
    same-line turns collapse.
    """
    buckets: dict[tuple[str, int, int], list[tuple[RoutedPath, int]]] = defaultdict(
        list
    )

    def corner_is_owned(route: RoutedPath, radius_index: int) -> bool:
        return planner_owns_segment_or_boundary(route, radius_index + 1)

    for rp in routes:
        radii = rp.curve_radii
        if radii is None:
            continue
        pts = rp.points
        for k in range(1, len(pts) - 1):
            if k - 1 >= len(radii) or not is_orthogonal_turn(
                pts[k - 1], pts[k], pts[k + 1]
            ):
                continue
            key = (rp.line_id, round(pts[k][0]), round(pts[k][1]))
            buckets[key].append((rp, k - 1))

    for members in buckets.values():
        if len(members) < 2:
            continue
        if not include_owned and any(
            corner_is_owned(route, radius_index) for route, radius_index in members
        ):
            continue
        padded = [
            padded_curve_radii(route.points, route.curve_radii)
            for route, _radius_index in members
        ]
        reference = largest_concentric_reference(
            widest_coincident_radius(
                radii[radius_index]
                for radii, (_route, radius_index) in zip(padded, members)
            ),
            (
                (corner_radius_budget(route.points, radii, radius_index), 0.0)
                for radii, (route, radius_index) in zip(padded, members)
            ),
        )
        if reference is None:
            continue
        for route, radius_index in members:
            assert route.curve_radii is not None
            current_offset = route.concentric_corner_offsets_by_segment.get(
                radius_index + 1, (None, None)
            )[0]
            current_base = route.concentric_corner_bases_by_segment.get(
                radius_index + 1, (None, None)
            )[0]
            if (
                abs(route.curve_radii[radius_index] - reference) > COORD_TOLERANCE_FINE
                or current_offset != 0.0
                or current_base != reference
            ):
                route.curve_radii[radius_index] = reference
                route.record_concentric_corner(radius_index, 0.0, reference)


def _band_clusters(chans: list[_VChannel], band: float) -> list[list[_VChannel]]:
    """Group X-sorted channels, breaking wherever a left-neighbour gap exceeds *band*.

    Channels closer than *band* share a cluster; a wider gap starts a new one,
    so widely-separated descents stay distinct corridors.
    """
    clusters: list[list[_VChannel]] = []
    for ch in sorted(chans, key=lambda c: c.x):
        if clusters and ch.x - clusters[-1][-1].x <= band:
            clusters[-1].append(ch)
        else:
            clusters.append([ch])
    return clusters


def _convergent_port_groups(
    routes: list[RoutedPath], ctx: _RoutingCtx
) -> list[_Coincidence]:
    """Same-line final descents converging on one entry port, grouped to fuse.

    Several inter-section edges of one line can arrive at an entry port as
    separate near-parallel vertical descents (each turning into the port via
    its own short horizontal lead) a few pixels apart.  Where those descents
    sit in a tight band they are one convergence channel and fuse onto the
    member nearest the port (smallest |vx - ex|), so the line arrives as a
    single track and splits only upstream where each feed peels off at its own
    Y; descents staggered more than ``EDGE_TO_BUNDLE_CLEARANCE`` apart are
    distinct corridors and stay separate.

    A merge trunk's route ends at the entry port but carries the merge junction
    as its edge target; map that to the entry port so the trunk and any sibling
    feed of the same line arriving directly at the port (e.g. an exit-port
    source not folded into the merge) share one approach key and fuse.
    """
    entry_port_for = ctx.merge.entry_port_for

    def spans(
        rp: RoutedPath,
    ) -> Iterable[tuple[tuple[str, str, bool], _VChannel]]:
        ch = _final_port_approach(rp)
        if ch is None:
            return
        # Group by the destination port, not its exact terminal (x, y): two
        # same-line descents into one port can land a per-line offset apart
        # before render offsets are applied, and keying on the raw endpoint
        # would split that single convergence into two.
        target = entry_port_for.get(rp.edge.target, rp.edge.target)
        yield (target, rp.line_id, ch.down), ch

    by_port = _group_channels_by(routes, spans)

    groups: list[_Coincidence] = []
    for (target, line_id, _down), chans in by_port.items():
        if len(chans) < 2:
            continue
        ex = chans[0].route.points[-1][0]
        for cluster in _band_clusters(chans, EDGE_TO_BUNDLE_CLEARANCE):
            if len(cluster) < 2:
                continue
            ref_x = min(cluster, key=lambda c: abs(c.x - ex)).x
            groups.append(_Coincidence(cluster, ref_x))
    return groups


def _reseat_concentric_flanking(
    rp: RoutedPath,
    k: int,
    new_coord: float,
    axis: int,
    offset_in: float = 0.0,
    offset_out: float = 0.0,
    base_radius: float | None = None,
    base_radius_out: float | None = None,
) -> None:
    """Move the ``points[k] -> points[k+1]`` segment onto *new_coord* and re-derive
    its two flanking corners concentrically.

    *axis* selects the moved coordinate: ``0`` slides a vertical channel to a new
    X, ``1`` slides a horizontal trunk to a new Y.  Both segment endpoints take
    *new_coord* on that axis and keep their other coordinate, so the segment stays
    straight and the flanking legs stretch to meet it.

    ``offset_in`` / ``offset_out`` are the signed displacements from the bundle's
    reference line at the incoming (``k-1``) and outgoing (``k``) corners.  The
    two corners may pass different reference radii when they belong to separate
    concentric families; otherwise both use ``base_radius``.
    """
    if base_radius is None:
        base_radius = active_curve_radius()
    pts = rp.points
    for j in (k, k + 1):
        px, py = pts[j]
        pts[j] = (new_coord, py) if axis == 0 else (px, new_coord)
    if rp.curve_radii is None:
        return
    radius_out = base_radius if base_radius_out is None else base_radius_out
    _resize_concentric_corner(rp, k - 1, offset_in, base_radius)
    _resize_concentric_corner(rp, k, offset_out, radius_out)


def _resize_concentric_corner(
    rp: RoutedPath, radius_idx: int, offset: float, reference: float
) -> None:
    """Size one corner concentrically at *offset* off a *reference* radius."""
    if rp.curve_radii is None or not 0 <= radius_idx < len(rp.curve_radii):
        return
    rp.record_concentric_corner(radius_idx, offset, reference)
    prev_pt, corner_pt, next_pt = rp.points[radius_idx : radius_idx + 3]
    rp.curve_radii[radius_idx] = concentric_corner_radius_at(
        prev_pt, corner_pt, next_pt, offset, reference
    )


def _set_vchannel_x(
    ch: _VChannel,
    new_x: float,
    offset: float = 0.0,
    *,
    offset_out: float | None = None,
    base_radius: float | None = None,
    base_radius_out: float | None = None,
) -> None:
    """Move a vertical channel to *new_x*, re-deriving its flanking corners.

    Each flanking corner is re-derived from the route's *final* waypoints via
    :func:`concentric_corner_radius_at` -- the same central helper the routing
    handlers use -- rather than hand-set to a fixed radius after the move.

    *offset* is the incoming corner's signed displacement from the reference
    line the bundle nests around.  *offset_out* supplies a distinct displacement
    for the outgoing corner; omitting it applies *offset* to both corners.
    Fusing same-line descents onto one track leaves each a single stroke with no
    nesting, so it passes zero and every corner resolves to the base radius.

    ``base_radius_out`` gives the outgoing corner family its own reference.
    When omitted, both corners use ``base_radius``.
    """
    if base_radius is None:
        base_radius = active_curve_radius()
    _reseat_concentric_flanking(
        ch.route,
        ch.idx,
        new_x,
        axis=0,
        offset_in=offset,
        offset_out=offset if offset_out is None else offset_out,
        base_radius=base_radius,
        base_radius_out=base_radius_out,
    )


def _set_htrunk_y(
    rp: RoutedPath,
    k: int,
    new_y: float,
    offset_in: float = 0.0,
    offset_out: float = 0.0,
    base_radius: float | None = None,
    base_radius_out: float | None = None,
) -> None:
    """Move an interior horizontal trunk (``points[k]->[k+1]``) to *new_y*.

    The horizontal counterpart of :func:`_set_vchannel_x`: it re-derives the
    trunk's two flanking corners from the moved waypoints via
    :func:`concentric_corner_radius_at`, so a fused same-line trunk draws one arc
    at each end rather than a corner sized for its old band.

    ``offset_in`` / ``offset_out`` are the trunk's signed displacement from the
    bundle's reference line at its incoming (``k-1``) and outgoing (``k``)
    corners.  A fused same-line trunk passes zero on both (one stroke, base
    radius).  A distinct-line corridor traverse nests only where it runs
    alongside its bundle-mates: the incoming corner off the shared descent takes
    the line's rank displacement, but the outgoing corner -- where it peels off
    to its own port, alone -- keeps the base radius (zero).
    """
    if base_radius is None:
        base_radius = active_curve_radius()
    _reseat_concentric_flanking(
        rp,
        k,
        new_y,
        axis=1,
        offset_in=offset_in,
        offset_out=offset_out,
        base_radius=base_radius,
        base_radius_out=base_radius_out,
    )


def _opening_fanout_descent(rp: RoutedPath) -> _VChannel | None:
    """The first vertical descent leaving a route's source, when it leads H then V.

    Wraps :func:`initial_fanout_descent_span` in a :class:`_VChannel` whose
    ``idx`` points at ``points[1]``, or ``None`` when the route does not open
    horizontal-then-vertical.
    """
    span = initial_fanout_descent_span(rp)
    if span is None:
        return None
    x, y_lo, y_hi, down = span
    return _VChannel(route=rp, idx=1, x=x, y_lo=y_lo, y_hi=y_hi, down=down)


def _initial_fanout_descent(rp: RoutedPath) -> _VChannel | None:
    channel = _opening_fanout_descent(rp)
    if channel is None:
        return None
    return None if _planner_owns_channel(channel) else channel


def _land_feeder_on_run(rp: RoutedPath, run: HTrunkSeg, ctx: _RoutingCtx) -> None:
    """Terminate one merge feeder on *run*, the trunk leg it converges onto.

    The feeder arrives as a descent into a short tail (:func:`_route_merge_branch`)
    whose level and length were fixed before the channel passes settled where the
    trunk actually runs, so both need re-deriving from the settled leg:

    * The tail moves onto the run's own Y, so the two lines meet on one
      centreline instead of running an offset step apart.
    * The tail is cut to the run it has left before the trunk turns away, so it
      overlaps the trunk rather than reaching past its corner into open space.

    A feeder with less than a radius of run left to travel cannot form that turn
    at all.  It converges on the corner itself: its descent moves onto the
    trunk's own turn column and runs a radius past the run, onto the leg the
    trunk continues into, so the two read as one unbroken column.  When the
    trunk continues back the way the feeder came, the descent already covers
    that leg and stops on the run.
    """
    radius = ctx.curve_radius
    pts = rp.points
    verticals = list(iter_vertical_segments(rp))
    if not verticals:
        return
    k, lead_x, y_lo, y_hi, down = verticals[-1]
    # A feeder with another construction attached to its source can carry more
    # than the four points emitted by the merge-branch builder.
    if k + 2 != len(pts) - 1 or y_hi - y_lo < radius:
        return
    travel = 1.0 if run.xb >= run.xa else -1.0
    along = (run.xb - lead_x) * travel
    if along >= radius:
        pts[k + 2] = (lead_x + travel * min(2 * radius, along), run.y)
        _set_htrunk_y(rp, k + 1, run.y)
        return
    ch = _VChannel(route=rp, idx=k, x=lead_x, y_lo=y_lo, y_hi=y_hi, down=down)
    overlap = radius if (run.after_y > run.y) == down else 0.0
    del pts[k + 2]
    if rp.curve_radii is not None:
        del rp.curve_radii[k:]
    pts[k + 1] = (lead_x, run.y + overlap * (1.0 if down else -1.0))
    _reconcile_moved_gap_slot(ch, run.xb, ctx.graph)
    _set_vchannel_x(ch, run.xb)


class _SlotFeatures(NamedTuple):
    """Riser leg xs and trunk x-spans for one slot.

    ``below`` / ``above`` are the xs of risers whose far end drops below /
    rises above the band; ``spans`` is each trunk's ``(x_lo, x_hi)``.
    """

    below: list[float]
    above: list[float]
    spans: list[tuple[float, float]]


def _trunk_slot_features(slot: list[_HTrunk]) -> _SlotFeatures:
    """Riser xs (below / above the band) and x-spans for one line's trunk slot.

    Each horizontal trunk is flanked by two vertical legs; a leg's far endpoint
    sits either below the trunk (continuing toward the lower row or a peel-off
    target) or above it (rising to the source row / junction).  The two legs
    can split (one up, one down at a peel-off), so they are classified
    individually rather than from the trunk's single ``dips_down`` flag.
    """
    below: list[float] = []
    above: list[float] = []
    spans: list[tuple[float, float]] = []
    for t in slot:
        pts = t.route.points
        k = t.idx
        spans.append((t.x_lo, t.x_hi))
        for leg_x, far_y in (
            (pts[k][0], pts[k - 1][1]),
            (pts[k + 1][0], pts[k + 2][1]),
        ):
            if far_y > t.y + COORD_TOLERANCE:
                below.append(leg_x)
            elif far_y < t.y - COORD_TOLERANCE:
                above.append(leg_x)
    return _SlotFeatures(below, above, spans)


def _trunk_pair_crossings(upper: _SlotFeatures, lower: _SlotFeatures) -> int:
    """Crossings between two trunk slots when *upper* sits above *lower*.

    *upper*'s downward risers cross *lower*'s trunk leg wherever they pass
    through its x-span; *lower*'s upward risers cross *upper*'s leg likewise.
    Risers grazing a span endpoint (a shared corner) are not crossings.
    """

    def _within(x: float, spans: list[tuple[float, float]]) -> bool:
        return any(lo + COORD_TOLERANCE < x < hi - COORD_TOLERANCE for lo, hi in spans)

    return sum(_within(x, lower.spans) for x in upper.below) + sum(
        _within(x, upper.spans) for x in lower.above
    )


def _band_order_crossings(
    order_top_to_bottom: list[list[_HTrunk]],
    feats: dict[int, _SlotFeatures] | None = None,
) -> int:
    """Total riser/leg crossings for a top-to-bottom ordering of trunk slots.

    *feats* optionally supplies each slot's features keyed by ``id(slot)`` so a
    permutation search extracts them once instead of per candidate ordering.
    """
    if feats is None:
        feats = {id(sg): _trunk_slot_features(sg) for sg in order_top_to_bottom}
    return sum(
        _trunk_pair_crossings(
            feats[id(order_top_to_bottom[i])], feats[id(order_top_to_bottom[j])]
        )
        for i in range(len(order_top_to_bottom))
        for j in range(i + 1, len(order_top_to_bottom))
    )


_MAX_BAND_PERMUTE = 6


_SpanOf = dict[int, tuple[float, float]]


def _slot_span(sg: list[_HTrunk]) -> tuple[float, float]:
    """``(x_lo, x_hi)`` envelope of one coincident-Y slot's trunks."""
    return min(t.x_lo for t in sg), max(t.x_hi for t in sg)


def _x_overlap(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Overlapping X extent of two ``(lo, hi)`` spans; 0 when they don't meet.

    A non-zero result means the two spans share a sub-corridor over that many
    px; the ``COORD_TOLERANCE`` floor treats a shared endpoint as no overlap.
    """
    extent = min(a[1], b[1]) - max(a[0], b[0])
    return extent if extent > COORD_TOLERANCE else 0.0


def _pack_band_tracks(order_s2d: list[list[_HTrunk]], span_of: _SpanOf) -> list[int]:
    """Greedy track index per slot for a shallow->deep slot ordering.

    Each slot takes the shallowest track one deeper than every already-placed
    slot it overlaps in X; a slot that shares no sub-corridor with a shallower
    one reuses that shallower track.  The result packs co-travelling trunks
    onto adjacent tracks instead of reserving a fixed concentric depth across
    the whole channel, so a pair sharing one corridor never has an empty track
    wedged between them by trunks that only appear elsewhere in X.
    """
    tracks: list[int] = []
    for i, sg in enumerate(order_s2d):
        span = span_of[id(sg)]
        tr = 0
        for k in range(i):
            if _x_overlap(span_of[id(order_s2d[k])], span):
                tr = max(tr, tracks[k] + 1)
        tracks.append(tr)
    return tracks


def _band_looseness(
    order_s2d: list[list[_HTrunk]], tracks: list[int], span_of: _SpanOf
) -> float:
    """Total empty-track span between X-overlapping slots, area-weighted.

    For each overlapping slot pair the depth gap beyond one track is weighted
    by the length they co-travel, so an ordering that leaves a wide bundle
    split across a reserved track scores worse than one that packs it tight.
    """
    total = 0.0
    for i in range(len(order_s2d)):
        for j in range(i + 1, len(order_s2d)):
            ov = _x_overlap(span_of[id(order_s2d[i])], span_of[id(order_s2d[j])])
            gap = tracks[j] - tracks[i] - 1
            if ov and gap > 0:
                total += gap * ov
    return total


def _expressed_band_orders(
    realized: list[list[_HTrunk]],
) -> Iterator[list[list[_HTrunk]]]:
    """Every top-to-bottom slot order the realized Ys actually express.

    *realized* is one band's slots in Y order.  Slots within
    ``COORD_TOLERANCE`` of each other are coincident: the Ys rank the clusters
    but say nothing about the order inside one, so every arrangement within a
    cluster is equally realized and each is yielded.
    """
    clusters: list[list[list[_HTrunk]]] = []
    prev_y: float | None = None
    for sg in realized:
        y = min(t.y for t in sg)
        if prev_y is not None and y - prev_y <= COORD_TOLERANCE:
            clusters[-1].append(sg)
        else:
            clusters.append([sg])
        prev_y = y
    for combo in itertools.product(*(itertools.permutations(c) for c in clusters)):
        yield [sg for cluster in combo for sg in cluster]


def _band_order_deficits(
    grp: list[_HTrunk], ctx: _RoutingCtx | None = None, *, strict: bool = False
) -> list[tuple[float, int, int]]:
    """``(band y, current crossings, best achievable)`` per suboptimal band.

    One channel group splits into a same-direction band per traversal sign; a
    band that costs more crossings than its best permutation contributes an
    entry.  An empty result means every band in the group is already
    crossing-optimal.

    The band is scored at the cheapest order its Ys express, so a deficit is
    one no arrangement of its coincident slots can absorb: only moving a slot
    past a distinctly-placed one reaches ``best``.

    With *ctx*, a band whose plan honours entry-port lane orders
    (:func:`_ranked_band_order`) is scored over the orders those admit, and Ys
    expressing none of them are a deficit at any crossing count.  *strict*
    also counts a port-ordered slot pair realized at one Y: the coincidence
    leaves their order unstated, so only a restack expresses it.  *strict*
    also reports the free rule's deficit for a port-ordered band, so the port
    order adds restack triggers but never removes one; the restack still lays
    the band out in the port order.
    """
    out: list[tuple[float, int, int]] = []
    for sign in (1, -1):
        band = [t for t in grp if t.sign_x == sign]
        slots = _coincident_trunk_slots(band)
        if len(slots) < 2 or len(slots) > _MAX_BAND_PERMUTE:
            continue
        held = _held_port_constraints(band, slots, ctx)
        feats = {id(sg): _trunk_slot_features(sg) for sg in slots}
        realized = sorted(slots, key=lambda sg: min(t.y for t in sg))
        expressed = list(_expressed_band_orders(realized))
        honoured = [o for o in expressed if _honours_port_order(o, slots, held)]
        cur = min(_band_order_crossings(o, feats) for o in honoured or expressed)
        best = min(
            _band_order_crossings(list(p), feats)
            for p in itertools.permutations(slots)
            if _honours_port_order(list(p), slots, held)
        )
        fused = strict and any(
            abs(min(t.y for t in slots[a]) - min(t.y for t in slots[b]))
            <= COORD_TOLERANCE
            for a, b in held
        )
        free_deficit = (
            strict
            and bool(held)
            and min(
                _band_order_crossings(list(p), feats)
                for p in itertools.permutations(slots)
            )
            < min(_band_order_crossings(o, feats) for o in expressed)
        )
        split = strict and any(
            max(t.y for t in sg) - min(t.y for t in sg) > COORD_TOLERANCE
            for sg in slots
        )
        if best < cur or not honoured or fused or free_deficit or split:
            out.append((min(t.y for t in band), cur, best))
    return out


def _held_port_constraints(
    band: list[_HTrunk], slots: list[list[_HTrunk]], ctx: _RoutingCtx | None
) -> list[tuple[int, int]]:
    """The entry-port slot constraints *band*'s plan honours, else ``[]``."""
    constraints = _band_port_constraints(slots, ctx, [])
    if not constraints:
        return []
    span_of: _SpanOf = {id(sg): _slot_span(sg) for sg in slots}
    return _ranked_band_order(band, slots, span_of, constraints, [])[1]


def _honours_port_order(
    order_top_to_bottom: list[list[_HTrunk]],
    slots: list[list[_HTrunk]],
    constraints: list[tuple[int, int]],
) -> bool:
    """Whether every ``(a, b)`` constraint has ``slots[a]`` above ``slots[b]``."""
    pos = {id(sg): k for k, sg in enumerate(order_top_to_bottom)}
    return all(pos[id(slots[a])] < pos[id(slots[b])] for a, b in constraints)


def _band_port_constraints(
    slots: list[list[_HTrunk]],
    ctx: _RoutingCtx | None,
    recorded: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    """Slot pairs ``(a, b)`` an entry port's lane order puts *a* above *b*
    (:func:`_port_lane_order_pairs` along the band's travel), with every
    pair the plan nests at a corner (:func:`_recorded_band_pairs`) in place
    of any other constraint on the same two slots."""
    if ctx is None or not ctx.station_offsets:
        return []
    travel = Direction.R if slots[0][0].sign_x > 0 else Direction.L
    pairs = _port_lane_order_pairs(
        [sg[0].route.line_id for sg in slots],
        [_slot_entry_reach(ctx.graph, sg) for sg in slots],
        travel,
        ctx,
    )
    held = {frozenset(pair) for pair in recorded}
    return [pair for pair in pairs if frozenset(pair) not in held] + recorded


def _entry_order_pair(
    ctx: _RoutingCtx,
    port_id: str,
    first: tuple[int, str],
    second: tuple[int, str],
    travel: Direction,
) -> tuple[int, int] | None:
    """``(a, b)`` with *a* the index whose line *port_id*'s lanes put first
    along the lateral screen axis of a bundle running in *travel*, or ``None``
    when the port holds the two lines on one lane or not at all."""
    graph, offsets = ctx.graph, ctx.station_offsets or {}
    (i, line_i), (j, line_j) = first, second
    if (port_id, line_i) not in offsets or (port_id, line_j) not in offsets:
        return None
    port = graph.stations[port_id]
    coord_i, coord_j = (
        port_lane_coord(graph, port, line, offsets, ctx.positive_fan)
        for line in (line_i, line_j)
    )
    if abs(coord_i - coord_j) <= COORD_TOLERANCE:
        return None
    sign = right_normal_axis_sign(travel) * right_normal_axis_sign(
        ENTRY_SIDE_DIRECTION[graph.ports[port_id].side]
    )
    return (i, j) if sign * coord_i < sign * coord_j else (j, i)


def _port_lane_order_pairs(
    lines: Sequence[str],
    reach: Sequence[Mapping[str, set[str]]],
    travel: Direction,
    ctx: _RoutingCtx,
) -> list[tuple[int, int]]:
    """Index pairs ``(a, b)`` an entry port's lane order puts first along the
    bundle's lateral screen axis.

    Two distinct lines of a bundle running in *travel* that both reach one
    entry port from disjoint sources (*reach*, per line, as
    :func:`_slot_entry_reach` gives it) turn off the bundle and into that port
    without crossing, so each keeps its side of the direction of travel: the
    line right of the other where it enters the port is right of it all along
    the bundle.  Only a port whose lanes run along the bundle's lateral axis
    decides (:func:`_port_decides_lane_order`), and the first such port in id
    order decides a pair.
    """
    graph = ctx.graph
    lane_axis = lateral_axis(travel)
    out: list[tuple[int, int]] = []
    for i, j in itertools.combinations(range(len(lines)), 2):
        line_i, line_j = lines[i], lines[j]
        if line_i == line_j:
            continue
        for port_id in sorted(reach[i].keys() & reach[j].keys()):
            if reach[i][port_id] & reach[j][port_id]:
                continue
            if not _port_decides_lane_order(graph, port_id, lane_axis):
                continue
            pair = _entry_order_pair(ctx, port_id, (i, line_i), (j, line_j), travel)
            if pair is None:
                continue
            out.append(pair)
            break
    return out


def _slot_entry_reach(
    graph: MetroGraph, slot: Sequence[_HTrunk] | Sequence[_VChannel]
) -> dict[str, set[str]]:
    """``{port id: trunk sources}`` for the ports one slot's line leads to.

    A trunk reaches its own edge's target and every target its source sends
    the same line to, each taken as the port it is or the port a single
    same-line edge leads to from it (one merge or junction hop).
    """
    reach: dict[str, set[str]] = {}
    for trunk in slot:
        edge = trunk.route.edge
        line = trunk.route.line_id
        targets = [edge.target] + [
            e.target for e in graph.edges_from(edge.source) if e.line_id == line
        ]
        for target in targets:
            if target not in graph.ports:
                onward = [
                    e.target for e in graph.edges_from(target) if e.line_id == line
                ]
                if len(onward) != 1 or onward[0] not in graph.ports:
                    continue
                target = onward[0]
            reach.setdefault(target, set()).add(edge.source)
    return reach


def _port_decides_lane_order(
    graph: MetroGraph, port_id: str, lane_axis: DemandAxis
) -> bool:
    """Whether *port_id* is a flow-side entry whose lanes run along *lane_axis*
    and no source sends it more than one line."""
    lines_by_source: defaultdict[str, set[str]] = defaultdict(set)
    for edge in graph.edges_to(port_id):
        lines_by_source[edge.source].add(edge.line_id)
    port = graph.ports[port_id]
    return (
        port.is_entry
        and port.side
        in flow_port_sides(direction := graph.section_for_port(port).direction)
        and AxisFrame.axes_for_direction(direction)[1] == lane_axis.value
        and all(len(lines) < 2 for lines in lines_by_source.values())
    )


def _shared_source_pairs(
    sources: Sequence[set[str]], lines: Sequence[str]
) -> list[tuple[int, int]]:
    """Index pairs of distinct lines whose *sources* intersect."""
    return [
        (i, j)
        for i, j in itertools.combinations(range(len(lines)), 2)
        if lines[i] != lines[j] and sources[i] & sources[j]
    ]


def _port_order_refused(
    free_pos: Sequence[int],
    ported_pos: Sequence[int],
    shared_pairs: Sequence[tuple[int, int]],
) -> bool:
    """Whether the port order reverses a pair of lanes leaving one source
    station, or wedges an unrelated lane between such a pair where the free
    order does not.  Positions are indexed like the pairs."""
    shared = {frozenset(pair) for pair in shared_pairs}

    def _interleaved(pos: Sequence[int]) -> bool:
        return any(
            min(pos[i], pos[j]) < pos[k] < max(pos[i], pos[j])
            and frozenset((k, i)) not in shared
            and frozenset((k, j)) not in shared
            for i, j in shared_pairs
            for k in range(len(pos))
        )

    reverses_shared = any(
        (free_pos[i] < free_pos[j]) != (ported_pos[i] < ported_pos[j])
        for i, j in shared_pairs
    )
    return reverses_shared or (_interleaved(ported_pos) and not _interleaved(free_pos))


def _ranked_band_order(
    band: list[_HTrunk],
    slots: list[list[_HTrunk]],
    span_of: _SpanOf,
    constraints: list[tuple[int, int]],
    recorded: Sequence[tuple[int, int]] = (),
) -> tuple[list[list[_HTrunk]], list[tuple[int, int]]]:
    """The band's best top-to-bottom slot order and the constraints it honours.

    The *recorded* constraints (:func:`_recorded_band_pairs`) bind: where the
    best order (:func:`_cheapest_band_order`) breaks one, the best order
    honouring the recorded ones alone stands, else the first order of the
    best one's permutations that honours them.
    """
    order, honoured = _cheapest_band_order(band, slots, span_of, constraints)
    if not recorded or _honours_port_order(order, slots, list(recorded)):
        return order, honoured
    held_order, held = _cheapest_band_order(band, slots, span_of, list(recorded))
    if _honours_port_order(held_order, slots, list(recorded)):
        return held_order, held
    honouring = next(
        (
            list(perm)
            for perm in itertools.permutations(order)
            if _honours_port_order(list(perm), slots, list(recorded))
        ),
        None,
    )
    if honouring is None:
        return order, honoured
    return honouring, list(recorded)


def _cheapest_band_order(
    band: list[_HTrunk],
    slots: list[list[_HTrunk]],
    span_of: _SpanOf,
    constraints: list[tuple[int, int]],
) -> tuple[list[list[_HTrunk]], list[tuple[int, int]]]:
    """The band's cheapest top-to-bottom slot order and the constraints it
    honours.

    Orders rank by crossings, then packed looseness, then heuristic position
    (see :func:`_plan_trunk_band`).  The best order honouring *constraints*
    replaces the free best unless it reverses two slots that leave one source
    station, wedges an unrelated slot between such a pair where the free order
    does not, or packs onto more tracks: each of those costs the band more
    than the port order it buys.
    """
    heuristic = _heuristic_slot_order(slots)
    # `_restack_trunk_band` lays slot 0 at the channel-interior extreme: the
    # BOTTOM (largest y) for a downward dip, the TOP for an upward dip.  Score
    # crossings in top-to-bottom space, then convert the winner back to slots.
    dips = band[0].dips_down
    h_ttb = list(reversed(heuristic)) if dips else heuristic
    h_rank = {id(sg): r for r, sg in enumerate(h_ttb)}
    feats = {id(sg): _trunk_slot_features(sg) for sg in slots}

    def _tracks(perm: list[list[_HTrunk]]) -> list[int]:
        return _pack_band_tracks(perm if dips else list(reversed(perm)), span_of)

    def _key(perm: list[list[_HTrunk]]) -> tuple[float, ...]:
        # Crossings first; then packed looseness so tight bundles beat split
        # ones; then heuristic position.  The heuristic scores (.., 0, 1, ..),
        # the smallest tuple, so a crossing- and looseness-optimal band keeps
        # the widest-reaching slot outermost.
        s2d = perm if dips else list(reversed(perm))
        looseness = _band_looseness(s2d, _pack_band_tracks(s2d, span_of), span_of)
        return (
            _band_order_crossings(perm, feats),
            looseness,
            *(h_rank[id(sg)] for sg in perm),
        )

    perms = [list(p) for p in itertools.permutations(h_ttb)]
    free = min(perms, key=_key)
    admitted = (
        [p for p in perms if _honours_port_order(p, slots, constraints)]
        if constraints
        else []
    )
    if not admitted:
        return free, []
    ported = min(admitted, key=_key)
    shared_pairs = _shared_source_pairs(
        [{t.route.edge.source for t in sg} for sg in slots],
        [sg[0].route.line_id for sg in slots],
    )

    def _positions(perm: list[list[_HTrunk]]) -> list[int]:
        pos = {id(sg): k for k, sg in enumerate(perm)}
        return [pos[id(sg)] for sg in slots]

    taller = max(_tracks(ported)) > max(_tracks(free))
    if taller or _port_order_refused(
        _positions(free), _positions(ported), shared_pairs
    ):
        return free, []
    return ported, constraints


def _heuristic_slot_order(slots: list[list[_HTrunk]]) -> list[list[_HTrunk]]:
    """Slots widest-reaching first, then leftmost, then highest."""
    return sorted(
        slots,
        key=lambda sg: (
            -max(t.x_hi - t.x_lo for t in sg),
            min(t.x_lo for t in sg),
            min(t.y for t in sg),
        ),
    )


def _suboptimal_trunk_bands(
    routes: list[RoutedPath], ctx: _RoutingCtx
) -> list[tuple[float, int, int]]:
    """Same-direction inter-row trunk bands whose realized Y order leaves
    avoidable crossings: ``(band y, current crossings, best achievable)``.

    Reconstructs the bands :func:`_materialize_trunk_slots` reorders and scores
    each through :func:`_band_order_deficits`, the rule that pass reorders on,
    so both read one definition of a suboptimal order.  The population here is
    the narrower of the two -- destination-owned tails are dropped -- so every
    band this reports is one that pass could have reordered, and an empty
    result means every band it scores is crossing-optimal.
    """
    destination_owned = {
        id(trunk.route)
        for _bundle, trunks, _targets in iter_eligible_destination_tail_bundles(
            routes, ctx.graph, ctx.offset_step, ctx.curve_radius
        )
        for trunk in trunks.values()
    }
    trunks = [
        trunk
        for trunk in _declared_htrunks(routes)
        if id(trunk.route) not in destination_owned
    ]
    if len(trunks) < 2:
        return []
    groups = _group_channel_trunks(trunks, ctx.offset_step)
    out: list[tuple[float, int, int]] = []
    for grp in groups:
        if len({id(t.route) for t in grp}) < 2:
            continue
        out.extend(_band_order_deficits(grp, ctx))
    return out


def _coincident_trunk_slots(grp: list[_HTrunk]) -> list[list[_HTrunk]]:
    """Partition one channel group's trunks into coincident-Y slots.

    Trunks carrying the SAME ``line_id`` whose X-spans overlap belong to one
    metro line's shared path (a fan-out or fan-in) and are placed on ONE
    slot so they coincide along their common span, de-duplicating the line
    into a single drawn track that splits only where the spans diverge
    (issue #484).  Every other trunk is its own slot, so distinct lines -
    and disjoint same-line trunks - keep their separate concentric slots.
    """
    slots: list[list[_HTrunk]] = []
    for t in grp:
        for sg in slots:
            if sg[0].route.line_id != t.route.line_id:
                continue
            # Opposing flows of one line are distinct paths, not a fan to merge.
            if sg[0].sign_x != t.sign_x:
                continue
            if any(t.x_lo < o.x_hi and o.x_lo < t.x_hi for o in sg):
                sg.append(t)
                break
        else:
            slots.append([t])
    return slots


def _corridor_leadout_right(chans: list[_VChannel], default: bool) -> bool:
    """Whether a rigid bundle's deep-end horizontal legs extend rightward.

    Each channel meets the inter-section trunk at its deep (``y_hi``) endpoint;
    the leg there runs toward the trunk's continuation, so its travel direction
    is what the deep-end crossing model must mirror.  A rightward bypass's DOWN
    descent leads its trunk RIGHT and its UP ascent receives it from the LEFT; a
    leftward bypass mirrors both, which a plain ``down`` discriminant cannot see.

    Only a rigid bundle -- every channel one line of a single ``(source,
    target)`` edge -- has such a trunk; a junction fan-out or merge corridor
    diverges to different ends at its deep endpoints, where those legs are the
    peel-offs the ``down``-keyed crossing model already orders, so they keep the
    *default*.  Within a rigid bundle, returns the majority rightward verdict
    over channels that have a flanking horizontal, falling back to *default*
    when none do (a bare vertical drop carries no direction).
    """
    if len({(c.route.edge.source, c.route.edge.target) for c in chans}) != 1:
        return default
    votes: list[bool] = []
    for ch in chans:
        pts = ch.route.points
        deep, far = (ch.idx + 1, ch.idx + 2) if ch.down else (ch.idx, ch.idx - 1)
        if not 0 <= far < len(pts):
            continue
        dx = pts[far][0] - pts[deep][0]
        if abs(dx) > COORD_TOLERANCE:
            votes.append(dx > 0)
    if not votes:
        return default
    return votes.count(True) >= votes.count(False)


def _distinct_line_order(chans: list[_VChannel]) -> list[str]:
    """Left-to-right order of the distinct lines in one gap-bundle corridor.

    Channels sharing a ``line_id`` collapse to a single slot, so the order
    is over distinct lines.  The ordering minimises crossings between each
    line's vertical leg and the others' horizontal lead-outs.

    A line's vertical leg spans the gap from the shared trunk level (near
    the junction) down to its deepest turn-off; each channel segment turns
    off horizontally at its deep endpoint (``y_hi``).  For a DOWN bundle
    that lead-out extends RIGHTWARD toward the target; for an UP bundle the
    lead-in extends LEFTWARD from the source.  When line A sits LEFT of B:

    * DOWN: B's (right-placed, deeper) vertical crosses each A lead-out that
      turns off shallower than B's deepest point.
    * UP: A's (left-placed, deeper) vertical crosses each B lead-in (which
      extends left under A) that attaches shallower than A's deepest point.

    The pairwise comparator picks, for each pair, the side incurring fewer
    crossings; ties keep the incoming x order.  This places a deep bypass
    before a shallow neighbour (variant_calling: qc before main) yet still
    puts a shallow long-reach line before a deeper multi-target fan when
    that strictly reduces crossings (genomeassembly: hic before assemblies),
    and mirrors the rule for UP bundles (subworkflows: the deeper
    preprocess_reporting sits to the RIGHT).
    """
    cost = _line_pair_costs(chans)
    rep_x: dict[str, float] = {}
    for ch in chans:
        lid = ch.route.line_id
        rep_x[lid] = min(rep_x.get(lid, ch.x), ch.x)

    def cmp(a: str, b: str) -> int:
        # Avoid fan-side weaves first, then deep-end divergence crossings: a
        # crossover at the divergence reads as one clean fork, while a weave
        # at the fan reads as a tangle.
        (aa, ca), (ab, cb) = cost(a, b), cost(b, a)
        if aa != ab:
            return -1 if aa < ab else 1
        if ca != cb:
            return -1 if ca < cb else 1
        if rep_x[a] != rep_x[b]:
            return -1 if rep_x[a] < rep_x[b] else 1
        return -1 if a < b else (1 if a > b else 0)

    order = sorted(rep_x, key=functools.cmp_to_key(cmp))
    return _fork_line_order(order, chans)


def _fork_line_order(order: list[str], chans: list[_VChannel]) -> list[str]:
    """*order* with the lines whose every channel here leaves one station,
    turning from its departure lane straight into the gap, in the station's
    lane order carried round that turn (the outside lane takes the outside
    column).  Read from the channels' own route points, so no frame sign
    enters."""
    forks: dict[str, dict[str, float]] = defaultdict(dict)
    owner: dict[str, str | None] = {}
    for ch in chans:
        pts, lid, src = ch.route.points, ch.route.line_id, ch.route.edge.source
        first = ch.idx == 1 and abs(pts[0][1] - pts[1][1]) <= COORD_TOLERANCE
        owner[lid] = src if first and owner.get(lid, src) == src else None
        if first:
            turn = (pts[1][0] - pts[0][0]) * (pts[2][1] - pts[1][1])
            forks[src].setdefault(lid, -pts[0][1] if turn > 0 else pts[0][1])
    for src, lanes in forks.items():
        mine = {lid: lane for lid, lane in lanes.items() if owner[lid] == src}
        slots = sorted(order.index(lid) for lid in mine)
        for slot, lid in zip(slots, sorted(mine, key=lambda k: mine[k])):
            order[slot] = lid
    return order


def _line_pair_costs(chans: list[_VChannel]) -> Callable[[str, str], tuple[int, int]]:
    """``(approach, peel)`` crossings when line *a* sits left of line *b* in one
    gap-bundle corridor: the fan-side weave and deep-end divergence terms
    :func:`_distinct_line_order` ranks a pair by."""
    down = chans[0].down if chans else True
    # The deep-end crossing model nests by the trunk's travel direction, not the
    # vertical's: a leftward bypass leads its DOWN trunk LEFT, so the rightward
    # default (``down``) would mirror the order and twist the bundle at the
    # corner.  Read the leg direction from geometry; fall back to ``down`` for a
    # bare drop with no flanking horizontal.
    lead_right = _corridor_leadout_right(chans, down)

    # Per line: the deep turn-off depths of each segment (always y_hi), the
    # deepest reach, and the source-side approach Y of each segment (y_lo for a
    # DOWN bundle, y_hi for UP) plus the line's vertical-span extremes for the
    # approach-side test.
    turns: dict[str, list[float]] = defaultdict(list)
    deepest: dict[str, float] = {}
    approach: dict[str, list[float]] = defaultdict(list)
    span_lo: dict[str, float] = {}
    span_hi: dict[str, float] = {}
    for ch in chans:
        lid = ch.route.line_id
        turns[lid].append(ch.y_hi)
        deepest[lid] = max(deepest.get(lid, ch.y_hi), ch.y_hi)
        approach[lid].append(ch.y_lo if down else ch.y_hi)
        span_lo[lid] = min(span_lo.get(lid, ch.y_lo), ch.y_lo)
        span_hi[lid] = max(span_hi.get(lid, ch.y_hi), ch.y_hi)

    def peel_crossings_if_left(a: str, b: str) -> int:
        # Deep-end (divergence) crossings when a is placed LEFT of b.
        if lead_right:
            # b's deeper vertical crosses a's shallower right-going lead-outs.
            return sum(1 for t in turns[a] if t < deepest[b] - COORD_TOLERANCE)
        # Leftward: a's deeper vertical crosses b's shallower lead-outs.
        return sum(1 for t in turns[b] if t < deepest[a] - COORD_TOLERANCE)

    # The approach-weave term models a fan whose lead-ins enter from the LEFT
    # and descend rightward (a bypass overtaking its down-turns on the right).
    # A leftward-descending fan (source to the right of its channels) is the
    # mirror image, where the deep-end ordering already nests the lines; the
    # rightward-only term would mis-order it, so restrict it to fans whose
    # source sits left of every descent channel.
    fan_rightward = all(
        ch.route.points and ch.route.points[0][0] <= ch.x + COORD_TOLERANCE
        for ch in chans
    )

    def approach_crossings_if_left(a: str, b: str) -> int:
        # Source-end (fan) crossings when a is placed LEFT of b: the RIGHT
        # line's lead-in, extending from the shared junction past the LEFT
        # line's vertical, pierces that vertical's span.  This is the weave a
        # bypass makes when it descends on the far side of the fan but
        # approaches from the bundle's near side; ordering it out avoids the
        # tangle the deep-end-only test cannot see.
        if not fan_rightward:
            return 0
        right = b  # a is LEFT, so b sits to the RIGHT
        lo, hi = span_lo[a], span_hi[a]
        return sum(
            1
            for y in approach[right]
            if lo + COORD_TOLERANCE < y < hi - COORD_TOLERANCE
        )

    def costs(a: str, b: str) -> tuple[int, int]:
        return approach_crossings_if_left(a, b), peel_crossings_if_left(a, b)

    return costs


def _restack_channel(
    ch: _VChannel,
    new_x: float,
    i: int,
    n: int,
    step: float,
    base_radius: float,
) -> None:
    """Move one vertical channel to *new_x* and recompute its corner radii.

    Shifts the channel's two endpoints (which share x) to *new_x*; the
    flanking horizontal segments stretch.  The re-stacked channel behaves
    exactly like line *i* of an *n*-line standard L-shape. The bundle is
    ordered left-to-right with ``i`` growing rightward, so each corner can find
    its innermost rank directly from its final travel directions and derive the
    radius through :func:`concentric_corner_radius_at`.
    """
    rp = ch.route
    pts = rp.points
    k = ch.idx
    pts[k] = (new_x, pts[k][1])
    pts[k + 1] = (new_x, pts[k + 1][1])

    if rp.curve_radii is None:
        return
    for radius_idx in (k - 1, k):
        if not 0 <= radius_idx < len(rp.curve_radii):
            continue
        prev, corner, nxt = pts[radius_idx : radius_idx + 3]
        dx = restacked_corner_offset(prev, corner, nxt, i, n, step)
        rp.record_concentric_corner(radius_idx, dx, base_radius)
        rp.curve_radii[radius_idx] = concentric_corner_radius_at(
            prev, corner, nxt, dx, base_radius
        )
    r_first = rp.curve_radii[k - 1] if 0 <= k - 1 < len(rp.curve_radii) else base_radius

    # A first-segment lead-in hugging its junction is usually shorter than the
    # outer members' r_first, and resolve_curve_radii would clamp the radius to
    # the lead length, losing the bundle's shared centre.  The extra length
    # overlaps the upstream same-line tail (re-joined by
    # _join_fanout_upstream_tails), so it is free.
    if k == 1:
        lx, ly = pts[0]
        if abs(ly - pts[1][1]) < COORD_TOLERANCE:
            pts[0] = (restacked_lead_start(lx, new_x, r_first), ly)


def restacked_corner_offset(
    prev: tuple[float, float],
    corner: tuple[float, float],
    nxt: tuple[float, float],
    i: int,
    n: int,
    step: float,
) -> float:
    """Signed displacement of line *i* of an *n*-line bundle, ordered
    left-to-right, from the line its re-stacked channel's *corner* turns about."""
    if abs(corner[0] - prev[0]) > COORD_TOLERANCE:
        ux = -1.0 if corner[0] > prev[0] else 1.0
    else:
        ux = 1.0 if nxt[0] > corner[0] else -1.0
    inner_rank = n - 1 if ux > 0 else 0
    return (i - inner_rank) * step


def restacked_lead_start(lead_x: float, channel_x: float, radius: float) -> float:
    """Start of a lead-in onto a channel at *channel_x* long enough for a
    *radius* corner."""
    if lead_x <= channel_x:
        return min(lead_x, channel_x - radius)
    return max(lead_x, channel_x + radius)


def _gap_channel_base(
    graph: MetroGraph,
    lo: int,
    row: int | None,
    n: int,
    offset_step: float,
    anchor_section_id: str | None = None,
    anchor_side: PortSide | None = None,
    split_face: float | None = None,
) -> float:
    """Centred midline x for a bundle of *n* lines in gap ``(lo, lo+1)``.

    This is only the initial placement during routing; the post-routing
    :func:`_materialize_gap_slots` pass re-stacks every inter-section
    channel into its final centred / B-separated position, so the value
    here just needs to land the channel in the right gap.

    When *anchor_section_id* and *anchor_side* are given, a packed cell-mate
    of that section on *anchor_side* (see :func:`packed_cell_neighbor_edges`)
    takes priority over the column-level gap: the column edge can sit on the
    far side of a cell-mate, well past the section the channel is meant to
    hug.

    A gap beyond the outermost column is bounded on one side only, and
    :func:`off_grid_gap_bundle_midpoint` seats the bundle against that one
    edge.  :func:`_materialize_gap_slots` names each channel's gap by the
    stricter ``require_both_columns`` reading, which reports such a gap as
    degenerate and passes over it, so what this returns for one is the
    channel's final position rather than an initial placement.

    A lower column ``lo`` on the grid but absent from *row* leaves the gap no
    lower edge in that row: :func:`row_local_gap_bundle_midpoint` seats the
    channel against the upper column's real edge, the box it descends beside,
    rather than centring it on a span reaching back to the coordinate origin.

    *split_face* is the near face of the section the bundle stays in its row
    up to; it seats :data:`EDGE_TO_BUNDLE_CLEARANCE` off it on the
    *anchor_side* travel side.
    """
    width = max(0, n - 1) * offset_step
    edges = None
    if anchor_section_id is not None and anchor_side is not None:
        edges = packed_cell_neighbor_edges(graph, anchor_section_id, anchor_side)
    if edges is None:
        off_grid = off_grid_gap_bundle_midpoint(graph, lo, row, width)
        if off_grid is not None:
            return off_grid
        if split_face is not None and anchor_side is not None:
            reach = EDGE_TO_BUNDLE_CLEARANCE + width / 2
            return split_face + (reach if anchor_side is PortSide.LEFT else -reach)
        row_local = row_local_gap_bundle_midpoint(graph, lo, row, width)
        if row_local is not None:
            return row_local
        edges = column_gap_edges(graph, lo, lo + 1, row=row, require_both_columns=False)
    return symmetric_bundle_midpoint(*edges, [width], 0)


def _clear_channel_x_in_band(
    graph: MetroGraph,
    x: float,
    y_lo: float,
    y_hi: float,
    clearance: float,
    exclude_section_ids: AbstractSet[str],
    bound_left: float | None = None,
    bound_right: float | None = None,
) -> float:
    """Nudge a vertical channel *x* clear of every section its Y-band pierces.

    A bypass channel placed in the source row's column gap can still pierce
    an oversized section in another row that the descent crosses (its bbox
    extends past the source-row gap edges).  Scan all sections whose bbox
    overlaps the open vertical interval ``(y_lo, y_hi)``; if *x* sits inside
    one, shift it to the nearer cleared edge (``bbox_x - clearance`` or
    ``bbox_x + bbox_w + clearance``).  Iterate so a single shift that lands
    inside an adjacent box is resolved.  ``bound_left`` / ``bound_right``
    cap the search so the channel never leaves the inter-column gap; when a
    clear position can't be found within the bounds the original *x* is
    returned (the normalization pass / overlap guards remain the backstop).
    """
    lo_y, hi_y = (y_lo, y_hi) if y_lo <= y_hi else (y_hi, y_lo)
    for _ in range(8):
        blocker = None
        for s in graph.sections.values():
            if s.bbox_w <= 0 or s.id in exclude_section_ids:
                continue
            sx_l = s.bbox_x
            sx_r = s.bbox_x + s.bbox_w
            if not (sx_l - clearance < x < sx_r + clearance):
                continue
            if lo_y < s.bbox_y + s.bbox_h and s.bbox_y < hi_y:
                blocker = (sx_l, sx_r)
                break
        if blocker is None:
            return x
        sx_l, sx_r = blocker
        left_x = sx_l - clearance
        right_x = sx_r + clearance
        left_ok = bound_left is None or left_x >= bound_left
        right_ok = bound_right is None or right_x <= bound_right
        if left_ok and (not right_ok or abs(left_x - x) <= abs(right_x - x)):
            x = left_x
        elif right_ok:
            x = right_x
        else:
            return x
    return x


def _h_segment_crosses_other_section(
    graph: MetroGraph,
    x1: float,
    x2: float,
    y: float,
    exclude_section_ids: AbstractSet[str],
    margin: float = 0.0,
) -> bool:
    """Return True if a horizontal segment at *y* crosses any section interior.

    Sections listed in *exclude_section_ids* are skipped entirely.  All
    other sections are tested against the segment's open interior via
    :func:`_h_segment_penetrates_section`.  The horizontal segment runs from
    ``min(x1, x2)`` to ``max(x1, x2)``.
    """
    lo_x, hi_x = (x1, x2) if x1 <= x2 else (x2, x1)
    for s in graph.sections.values():
        if s.id in exclude_section_ids:
            continue
        if _h_segment_penetrates_section(lo_x, hi_x, y, s, margin):
            return True
    return False


class _CorridorRun(NamedTuple):
    """One straight leg of a route, and the band its corridor leaves it.

    ``lo``/``hi`` are ``None`` for a leg that may not be reseated -- one whose
    coordinate a plan owns, whose flanks would break, or whose boundary offers no
    coordinate satisfying both clearances -- and for a leg in no gap at all.  It
    takes part all the same: it occupies a stretch of its corridor, and so bounds
    where the legs beside it may sit.

    ``forward`` is whether the leg travels toward increasing coordinates, which
    with its line identity is what says how much room it and a neighbour need.
    """

    route: RoutedPath
    idx: int
    axis: int
    coordinate: float
    run_lo: float
    run_hi: float
    lo: float | None
    hi: float | None
    forward: bool

    @property
    def movable(self) -> bool:
        return self.lo is not None and self.hi is not None


def _iter_axis_aligned_legs(
    rp: RoutedPath,
) -> Iterator[tuple[int, int, float, float, float, bool]]:
    """``(idx, axis, coordinate, run_start, run_end, turning)`` for each straight leg.

    Every axis-aligned leg is yielded: a leg that may not move occupies its
    corridor all the same, and so bounds where the legs around it may sit.
    *axis* is the leg's own coordinate index (``1`` for a horizontal leg's Y,
    ``0`` for a vertical leg's X).

    *turning* says the leg is interior and both its flanking legs run
    perpendicular to it, which together are the condition for moving its
    coordinate: the flanks then stretch along their own length and stay
    straight.  A leg flanked by a diagonal would break that diagonal's angle,
    and an end leg is attached to a port or station marker, so neither may
    move.
    """
    pts = rp.points
    for k in range(len(pts) - 1):
        x0, y0 = pts[k]
        x1, y1 = pts[k + 1]
        along_x = abs(x1 - x0) > COORD_TOLERANCE
        along_y = abs(y1 - y0) > COORD_TOLERANCE
        if along_x is along_y:
            continue
        interior = 1 <= k <= len(pts) - 3
        if along_x:
            turning = interior and (
                abs(pts[k - 1][0] - x0) <= COORD_TOLERANCE
                and abs(pts[k + 2][0] - x1) <= COORD_TOLERANCE
            )
            yield k, 1, y0, x0, x1, turning
        else:
            turning = interior and (
                abs(pts[k - 1][1] - y0) <= COORD_TOLERANCE
                and abs(pts[k + 2][1] - y1) <= COORD_TOLERANCE
            )
            yield k, 0, x0, y0, y1, turning


def _route_endpoint_section_ids(graph: MetroGraph, rp: RoutedPath) -> tuple[str, ...]:
    """The sections this route runs between, which span its corridor claims."""
    return section_ids_of_stations(
        graph,
        *(
            station
            for station_id in (rp.edge.source, rp.edge.target)
            if (station := graph.stations.get(station_id)) is not None
        ),
    )


def _corridor_run_band(
    ctx: _RoutingCtx,
    route: RoutedPath,
    idx: int,
    axis: int,
    section_ids: tuple[str, ...],
    coordinate: float,
) -> tuple[float, float] | None:
    """The band this leg must be held inside, or ``None`` where it may not move.

    A claimed leg is held inside its own claim's realised band, the identity
    the closing guard scores it against, so containment consumes the
    reservation rather than confirming wherever the leg sits.  An unclaimed
    leg, on the first routing pass (which publishes the ledger and so has none
    to read) or the re-route, is held inside its gap's clearance band
    (:func:`_segment_corridor_band`).
    """
    # A plan-owned leg's own coordinate is fixed, and so is the length of the
    # leg feeding into it (the planned turn's ``minimum_runway``), which is
    # why the leg *before* an owned one is frozen too.  The leg *after* an
    # owned one runs on the perpendicular axis and shares only an endpoint
    # with it, so moving that leg's own coordinate changes the owned leg's
    # length, never the fixed coordinate itself, and needs no such freeze.
    touches_planned_geometry = any(
        planner_owns_segment(route, rank)
        for rank in (idx, idx + 1)
        if 0 <= rank < len(route.points) - 1
    )
    if not section_ids or touches_planned_geometry:
        return None
    band = _segment_corridor_band(ctx, route, idx, axis, coordinate)
    return None if band is None else (band.lo, band.hi)


def _corridor_runs(
    routes: list[RoutedPath],
    ctx: _RoutingCtx,
    *,
    fixed_segment_keys: frozenset[tuple[int, int]] = frozenset(),
) -> list[_CorridorRun]:
    """Every straight leg of every inter-section route, with the band it may hold.

    Legs outside any gap, and legs nothing may reseat, are collected without a
    band: the bundles are read off the drawn geometry, so a leg left out of the
    reading is one whose mates could be moved off it.
    """
    graph = ctx.graph
    out: list[_CorridorRun] = []
    for rp in routes:
        if not rp.is_inter_section:
            continue
        section_ids = _route_endpoint_section_ids(graph, rp)
        for idx, axis, coordinate, start, end, turning in _iter_axis_aligned_legs(rp):
            run_lo, run_hi = min(start, end), max(start, end)
            band = (
                _corridor_run_band(ctx, rp, idx, axis, section_ids, coordinate)
                if turning and (id(rp), idx) not in fixed_segment_keys
                else None
            )
            out.append(
                _CorridorRun(
                    rp,
                    idx,
                    axis,
                    coordinate,
                    run_lo,
                    run_hi,
                    band[0] if band is not None else None,
                    band[1] if band is not None else None,
                    end >= start,
                )
            )
    return out


def _reanchor_concentric_corner_fans(
    population: list[RoutedPath],
    offsets: Mapping[tuple[str, str], float],
    curve_radius: float,
) -> None:
    """Reseat every off-floor concentric fan's innermost lane at *curve_radius*.

    A concentric fan (see :func:`concentric_corner_fans`) is a set of bundle
    corners that turn together and share an arc centre across edges.  Sizing a
    corner's reference from the wrong cohort -- the global packed-band index or
    the max across all bundle members rather than the lines co-turning at that
    corner -- shifts the whole fan uniformly, so it stays concentric but seats
    its innermost lane off *curve_radius* (above it when the reference line is
    interior to the fan, below it when the anchor is an outside lane).

    For each such fan re-derive every member's radius from the fan's own X
    displacements with the innermost lane (the one that reaches the smallest
    radius at this turn) pinned at *curve_radius*, preserving each lane's step
    spacing.  The corrected value is written to both ``curve_radii`` and the
    stored concentric-corner description so any exit-turn-adjacent reseat
    downstream reads a consistent reference.

    Pinning the innermost lane at *curve_radius* is only committed when every
    member's segment budget can honour it; raising a lane above a runway too
    short for it would draw a hard corner where a curve was asked for.  When
    *curve_radius* does not fit, the reference is the largest every lane's leg
    budget (:func:`corner_radius_budget`) allows once its offset is taken off,
    as :func:`_size_concentric_cohorts` sizes it.  A fan whose budget
    cannot even reach its own floor is left unraised, which
    :func:`check_orthogonal_turns_form_curves` reads as a deliberately tight
    inner arc.
    """
    from nf_metro.layout.routing.invariants import concentric_corner_fans

    for fan in concentric_corner_fans(population, offsets):
        members: list[tuple[_CornerObservation, int, float, float]] = []
        for observation in fan:
            route = observation.route
            if route.curve_radii is None:
                members = []
                break
            index = observation.rank - 1
            resolved = resolve_curve_radii(observation.points, route.curve_radii)
            turn_in, turn_out = _corner_travel_units(
                observation.points[observation.rank - 1],
                observation.points[observation.rank],
                observation.points[observation.rank + 1],
            )
            term = observation.points[observation.rank][0] * (turn_out[0] - turn_in[0])
            members.append((observation, index, resolved[index], term))
        if not members:
            continue
        floor_radius = min(radius for _o, _i, radius, _t in members)
        if abs(floor_radius - curve_radius) <= COORD_TOLERANCE:
            continue
        innermost = max(members, key=lambda member: member[3])[0]
        innermost_vertex = innermost.points[innermost.rank]
        innermost_x = innermost_vertex[0]

        prepared: list[tuple[_CornerObservation, int, float, float]] = []
        lanes: list[tuple[float, float]] = []
        for observation, index, _resolved, _term in members:
            displacement = observation.points[observation.rank][0] - innermost_x
            budget = corner_radius_budget(
                observation.points,
                padded_curve_radii(observation.points, observation.route.curve_radii),
                index,
            )
            vertex = observation.points[observation.rank]
            shift = turn_shift(
                observation.points[observation.rank - 1],
                vertex,
                observation.points[observation.rank + 1],
                (vertex[0] - innermost_vertex[0], vertex[1] - innermost_vertex[1]),
            )
            lanes.append((budget, shift))
            prepared.append((observation, index, displacement, shift))
        reference = largest_concentric_reference(curve_radius, lanes)
        if reference is None or (reference < curve_radius and reference < floor_radius):
            continue

        for observation, index, displacement, shift in prepared:
            radii = list(observation.route.curve_radii or ())
            radii[index] = reference_anchored_radius(shift, reference)
            observation.route.curve_radii = radii
            observation.route.record_concentric_corner(index, displacement, reference)
