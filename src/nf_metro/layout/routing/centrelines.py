"""Centreline templates for inter-section routes.

A handler describes only the bundle's **centreline** -- the axis-aligned
polyline the bundle's centre follows -- plus the co-travelling lines.
:func:`~nf_metro.layout.routing.bundle.build_concentric_bundle` then fans every
line as a rigid parallel offset of that centreline with concentric corners.  No
handler assembles per-line ``points`` or ``curve_radii`` by hand, so a bundle
can neither flip (the lines keep a constant side-of-travel order) nor pinch
(every corner radius is derived from the turn geometry).

Each builder gathers the bundle for an edge with :func:`gather_bundle`, lays
out the centreline from the handler's named geometry, and returns the single
:class:`RoutedPath` for the calling edge.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, NamedTuple

from nf_metro.layout.constants import COORD_TOLERANCE, COORD_TOLERANCE_FINE
from nf_metro.layout.fan_geometry import symmetric_lane_offsets
from nf_metro.layout.geometry import (
    axis_point,
    axis_split,
    segment_intersects_bbox,
)
from nf_metro.layout.pass_metrics import min_straight_edge
from nf_metro.layout.route_plan import RouteFamilyId
from nf_metro.layout.routing.bundle import (
    _right_normal,
    build_concentric_bundle,
    build_offset_bundle,
    build_tapered_bundle,
)
from nf_metro.layout.routing.common import (
    ENTRY_SIDE_DIRECTION,
    EXIT_SIDE_DIRECTION,
    Direction,
    OffsetRegime,
    RoutedPath,
    horizontal_direction,
    segment_direction,
)
from nf_metro.layout.routing.context import (
    _EdgeKey,
    _get_offset,
    _RoutingCtx,
    lane_is_clear_in_corridor,
)
from nf_metro.layout.routing.orientation import direction_axis
from nf_metro.layout.routing.perp import node_lane
from nf_metro.parser.model import Edge, MetroGraph, PortSide, Station

if TYPE_CHECKING:
    from nf_metro.layout.corridor_membership import RunLegs

_Vec = tuple[float, float]
_Member = tuple[Edge, str, float]
_TaperedMember = tuple[Edge, str, float, float]


def route_lane_transition(
    edge: Edge,
    p_src: _Vec,
    p_tgt: _Vec,
    *,
    source_offset: float,
    target_offset: float,
    run_direction: Direction,
    source_runway: float,
    target_runway: float,
    diagonal_run: float,
    place_at_source: bool,
    is_inter_section: bool,
) -> RoutedPath:
    """Realise a planned lane hand-off along either cardinal flow axis."""
    primary_axis = direction_axis(run_direction).value
    source_primary, source_secondary = axis_split(primary_axis, p_src)
    target_primary, target_secondary = axis_split(primary_axis, p_tgt)
    source_point = axis_point(
        primary_axis, source_primary, source_secondary + source_offset
    )
    target_point = axis_point(
        primary_axis, target_primary, target_secondary + target_offset
    )
    sign = run_direction.sign
    lateral_delta = target_secondary + target_offset - source_secondary - source_offset
    available_run = (target_primary - source_primary) * sign
    if (
        source_runway <= 0
        or target_runway <= 0
        or diagonal_run <= 0
        or abs(abs(lateral_delta) - diagonal_run) > COORD_TOLERANCE
        or available_run
        < source_runway + diagonal_run + target_runway - COORD_TOLERANCE
    ):
        raise ValueError("lane-transition template inputs are inconsistent")
    if place_at_source:
        diagonal_start = source_primary + sign * source_runway
        diagonal_end = diagonal_start + sign * diagonal_run
    else:
        diagonal_end = target_primary - sign * target_runway
        diagonal_start = diagonal_end - sign * diagonal_run
    return RoutedPath(
        edge=edge,
        line_id=edge.line_id,
        points=[
            source_point,
            axis_point(
                primary_axis,
                diagonal_start,
                source_secondary + source_offset,
            ),
            axis_point(
                primary_axis,
                diagonal_end,
                target_secondary + target_offset,
            ),
            target_point,
        ],
        is_inter_section=is_inter_section,
        offset_regime=OffsetRegime.BAKED,
        normalize_exempt=True,
    )


def gather_member_edges(
    graph: MetroGraph, edge: Edge
) -> tuple[list[Edge], list[str], dict[str, Edge]]:
    """The bundle of edges co-travelling ``edge.source -> edge.target``.

    Returns ``(member_edges, line_ids, edge_by_line)``: every edge sharing this
    edge's source and target, the distinct line ids in first-seen order, and a
    ``line_id -> edge`` map.  The membership query carries no offset convention,
    so callers that need a per-line offset other than :func:`_get_offset` (e.g.
    a perpendicular riser lateral or a TB trunk X) keep that logic at the call
    site and feed these line ids to it.
    """
    member_edges = [e for e in graph.edges_to(edge.target) if e.source == edge.source]
    line_ids = list(dict.fromkeys(e.line_id for e in member_edges))
    edge_by_line = {e.line_id: e for e in member_edges}
    return member_edges, line_ids, edge_by_line


def fan_offsets(n: int, step: float) -> list[float]:
    """The signed offsets of an *n*-line bundle centred on its own mean.

    Line ``j`` sits at ``(j - (n-1)/2) * step``, so the set is symmetric about
    zero with half-width ``(n-1)/2 * step``.  A handler that routes a bundle's
    lines one at a time passes this as ``bundle_offsets`` so the builder can
    anchor each corner on the innermost line without seeing the siblings.
    """
    return list(symmetric_lane_offsets(n, step))


def gather_bundle(ctx: _RoutingCtx, edge: Edge) -> tuple[list[_Member], float, float]:
    """Collect the bundle of lines co-travelling ``edge.source -> edge.target``.

    Returns ``(members, src_center, tgt_center)``.  ``members`` is one
    ``(edge, line_id, signed_offset)`` per line, with ``signed_offset`` the
    line's station-offset displacement from the bundle's source-side mean -- so
    the bundle is centred on its source mean and a single rigid offset
    reproduces each line's fan position on every leg.  ``src_center`` /
    ``tgt_center`` are the mean source / target offsets: the centreline's own
    displacement from the raw port coordinate on each side.

    The source-only view of :func:`gather_tapered_bundle`, for callers that fan
    one rigid offset on every leg.
    """
    members, src_center, tgt_center = gather_tapered_bundle(ctx, edge)
    return [(e, lid, src) for e, lid, src, _tgt in members], src_center, tgt_center


def gather_tapered_bundle(
    ctx: _RoutingCtx, edge: Edge
) -> tuple[list[_TaperedMember], float, float]:
    """Collect a co-travelling bundle as a *tapering* one.

    Like :func:`gather_bundle`, but each member is ``(edge, line_id,
    src_offset, tgt_offset)``: the line's displacement from the bundle's
    source-side mean *and* from its target-side mean.  When the two spreads
    differ the bundle tapers, and feeding these members to
    :func:`build_tapered_bundle` lands each line on its own offset at both ends
    rather than baking the source spread onto the target endpoints.  When the
    spreads match it is rigid and the result equals :func:`gather_bundle`'s.
    ``src_center`` / ``tgt_center`` are the mean source / target offsets to
    centre the centreline on each side.
    """
    _member_edges, line_ids, edge_by_line = gather_member_edges(ctx.graph, edge)

    src_offs = {lid: _get_offset(ctx, edge.source, lid) for lid in line_ids}
    tgt_offs = {lid: _get_offset(ctx, edge.target, lid) for lid in line_ids}
    src_center = sum(src_offs.values()) / len(src_offs)
    tgt_center = sum(tgt_offs.values()) / len(tgt_offs)
    members = [
        (edge_by_line[lid], lid, src_offs[lid] - src_center, tgt_offs[lid] - tgt_center)
        for lid in line_ids
    ]
    return members, src_center, tgt_center


def route_along(
    edge: Edge,
    members: list[_Member],
    centerline: list[_Vec],
    *,
    base_radius: float,
    min_radius: float | None = None,
    bundle_offsets: Sequence[float] | None = None,
    normalize_exempt: bool = True,
) -> RoutedPath | None:
    """Fan *members* along *centerline* and return the route for *edge*.

    The single seam between a handler's named geometry and
    :func:`build_concentric_bundle`: the handler builds the centreline, this
    fans the bundle and picks out the calling edge's line.  A handler that
    routes its siblings one at a time passes the full bundle's offsets as
    *bundle_offsets* so the lone member anchors against the whole spread.
    """
    routes = build_concentric_bundle(
        members,
        centerline,
        base_radius=base_radius,
        min_radius=min_radius,
        bundle_offsets=bundle_offsets,
        normalize_exempt=normalize_exempt,
    )
    return next((r for r in routes if r.line_id == edge.line_id), None)


def route_offset(
    edge: Edge,
    members: list[tuple[Edge, str, list[float]]],
    centerline: list[_Vec],
    *,
    base_radius: float,
    min_radius: float | None = None,
    bundle_offsets: Sequence[Sequence[float]] | None = None,
    normalize_exempt: bool = True,
) -> RoutedPath | None:
    """Fan per-leg-offset *members* along *centerline* and return *edge*'s line.

    The offset-bundle analogue of :func:`route_along`: the seam between a
    handler's centreline and :func:`build_offset_bundle` for a staircase that
    fans by a different amount on more than two legs.  A handler routing its
    siblings one at a time passes the full bundle's per-leg offsets as
    *bundle_offsets* so the lone member anchors against the whole spread.
    """
    routes = build_offset_bundle(
        members,
        centerline,
        base_radius,
        min_radius=min_radius,
        bundle_offsets=bundle_offsets,
        normalize_exempt=normalize_exempt,
    )
    return next((r for r in routes if r.line_id == edge.line_id), None)


class SeamError(RuntimeError):
    """An emitter's stated route disagrees with its connection's record."""


def record_runs(ctx: _RoutingCtx, key: _EdgeKey) -> tuple[RunLegs, ...]:
    """The runs the corridor record states for connection *key*."""
    plan = ctx.graph._corridor_plan
    record = plan.record if plan is not None else None
    if record is None or ctx.seats is None or key not in record.runs:
        raise SeamError(f"{key} has no record runs to seat")
    return record.runs[key]


def run_seats(ctx: _RoutingCtx, key: _EdgeKey) -> list[float | None]:
    """Each of *key*'s record runs' seat, ``None`` for a run that passes no
    corridor leg and so holds the lateral its emitter states."""
    plan = ctx.graph._corridor_plan
    assert plan is not None and plan.record is not None and ctx.seats is not None
    record = plan.record
    out: list[float | None] = []
    for i, _run in enumerate(record.runs[key]):
        seated = _corridor_legs(ctx, key, i)
        missing = [n for n in seated if (key, n) not in ctx.seats]
        if missing:
            raise SeamError(f"{key} run {i}: corridor legs {missing} hold no seat")
        found = sorted({ctx.seats[(key, n)] for n in seated})
        if found and found[-1] - found[0] > COORD_TOLERANCE:
            raise SeamError(f"{key} run {i} holds legs on seats {found}")
        out.append(found[0] if found else None)
    return out


def _corridor_legs(ctx: _RoutingCtx, key: _EdgeKey, i: int) -> list[int]:
    """The indices of the corridor legs of *key*'s record run *i*."""
    from nf_metro.layout.corridor_membership import flat_legs

    plan = ctx.graph._corridor_plan
    assert plan is not None and plan.record is not None
    legs = flat_legs(plan.record.runs[key])[0]
    return [n for n in plan.record.run_legs(key, i) if legs[n].key is not None]


_SINGLE_RUN_BUILDER_FAMILIES = frozenset(
    {
        RouteFamilyId.SAME_Y_STRAIGHT,
        RouteFamilyId.TOP_ENTRY_L_SHAPE,
        RouteFamilyId.BOTTOM_ENTRY_L_SHAPE,
        RouteFamilyId.PERP_EXIT,
        RouteFamilyId.TB_BOTTOM_EXIT,
    }
)
"""Families whose builder draws a connection its record states as one run.
The record cannot draw those: it states a run out of a merge junction
along an axis the junction holds no lane on, or against the travel drawn,
and states one run between ends on different lanes.  A seated leg of such
a connection is seated on the builder's lane: its neighbours are spaced
against that seat, and
:func:`~nf_metro.layout.routing.context.assert_seats_hold` refuses a
builder drawing off it."""


def drawn_on_record(ctx: _RoutingCtx, key: _EdgeKey) -> bool:
    """Whether connection *key* is drawn on its corridor record: the record
    states it a turn or more, or one run of a family the record draws, so
    every lateral but its ends' is the record's.  A connection inside a
    section has no record; one between two sections that the record leaves
    out is an error."""
    plan = ctx.graph._corridor_plan
    record = plan.record if plan is not None else None
    if plan is None or record is None or ctx.seats is None:
        return False
    runs = record.runs.get(key)
    if runs is None:
        graph = ctx.graph
        if all(n in graph.ports or n in graph.junction_ids for n in key[:2]):
            raise SeamError(f"{key} joins two sections and has no record runs")
        return False
    if len(runs) > 1:
        return True
    path = plan.paths.get(key)
    return path is not None and path.family not in _SINGLE_RUN_BUILDER_FAMILIES


def loops_round_box(runs: Sequence[RunLegs]) -> bool:
    """Whether a connection's record *runs* turn back round a section: a run
    crosses between two runs along the connection's first axis that travel
    opposite ways, and one section stands on the inner side both of that run
    and of one of the two.  A turn back round no single section, such as one
    from a port onto the same side of the next section, is no loop."""

    def bounds(run: RunLegs, side: int) -> set[str]:
        return {
            section
            for leg in run.legs
            if leg.key is not None
            for section in (leg.key.low if side < 0 else leg.key.high)
        }

    return any(
        before.axis == runs[0].axis
        and before.sign != after.sign
        and bounds(across, after.sign)
        & (bounds(before, across.sign) | bounds(after, -across.sign))
        for before, across, after in zip(runs, runs[1:], runs[2:])
    )


class SeatedRoute(NamedTuple):
    """One line's route as its corridor record states it: the axis and
    screen sign of each run (``x`` a vertical run), its two ends and each
    run's lateral."""

    axes: str
    signs: tuple[int, ...]
    start: _Vec
    end: _Vec
    laterals: tuple[float, ...]


def trunk_ride(ctx: _RoutingCtx, key: _EdgeKey) -> float:
    """How far *key*'s line rides the trunk it stops on: two corner radii, or
    where the lines that leave its source to stop short of its port nest in
    the turn, the length of their outermost arc."""
    plan = ctx.graph._corridor_plan
    if plan is None or plan.record is None or ctx.seats is None:
        return 2 * ctx.curve_radius
    ports = ctx.merge.entry_port_for
    seats = [
        seat
        for other, runs in plan.record.runs.items()
        if other[0] == key[0]
        and runs[-1].stop
        and ports.get(other[1], other[1]) == ports.get(key[1], key[1])
        and (seat := run_seats(ctx, other)[-1]) is not None
    ]
    width = max(seats, default=0.0) - min(seats, default=0.0)
    return ctx.curve_radius + max(ctx.curve_radius, width)


def seated_route(
    ctx: _RoutingCtx, edge: Edge, src: Station, tgt: Station
) -> SeatedRoute:
    """*edge*'s line on its record's runs: it leaves *src*, where its line
    departs from the run that brings it there (:func:`fork_departure`), and
    lands on *tgt* (a merge junction's entry port, where that port states a
    lane across the last run) on its own track, and holds its seat on every
    run that passes a corridor leg.  A run that stops on a merge
    trunk's run turns onto the trunk's seat and rides it in the trunk's
    travel for :func:`trunk_ride`.

    A merge junction stands on either side of the one entry port the record
    reads both ends of its hop from, and a widened gap can carry it across, so
    that hop travels as the junction and the port are placed."""
    key = (edge.source, edge.target, edge.line_id)
    runs = record_runs(ctx, key)
    axes = "".join(run.axis for run in runs)
    port = ctx.merge.entry_port_for.get(edge.target)
    if port is not None and node_lane(ctx, port, edge.line_id, axes[-1]) is not None:
        tgt = ctx.graph.stations[port]
    start = axis_point(
        axes[0],
        axis_split(axes[0], own_track(ctx, src, edge.line_id, axes[0]))[0],
        axis_split(axes[0], fork_departure(ctx, edge.line_id, src))[1],
    )
    last = runs[-1]
    end = None if last.stop else own_track(ctx, tgt, edge.line_id, axes[-1])
    laterals: list[float] = []
    for i, (run, seat) in enumerate(zip(runs, run_seats(ctx, key), strict=True)):
        if seat is not None:
            laterals.append(seat)
        elif i == 0:
            laterals.append(axis_split(run.axis, start)[0])
        elif i == len(runs) - 1 and end is not None:
            laterals.append(axis_split(run.axis, end)[0])
        else:
            raise SeamError(f"{key} run {i} has no lateral")
    signs = [run.sign for run in runs]
    if end is not None and len(runs) == 1 and edge.source in ctx.merge.junctions:
        step = axis_split(axes, end)[1] - axis_split(axes, start)[1]
        signs = [1 if step > 0 else -1] if abs(step) > COORD_TOLERANCE else signs
    if end is None:
        trunk_axis, trunk_sign, trunk_seat = _joined_trunk(ctx, key, last)
        if _joins_straight(ctx, key, last):
            end = axis_point(
                last.axis,
                laterals[-1],
                trunk_seat + last.sign * 2 * ctx.curve_radius,
            )
        else:
            laterals.append(trunk_seat)
            signs.append(trunk_sign)
            axes += trunk_axis
            end = axis_point(
                trunk_axis,
                trunk_seat,
                laterals[-2] + trunk_sign * trunk_ride(ctx, key),
            )
    return SeatedRoute(axes, tuple(signs), start, end, tuple(laterals))


def _level_lead_start(
    ctx: _RoutingCtx,
    edge: Edge,
    src: Station,
    runs: Sequence[RunLegs],
    start: _Vec,
) -> _Vec:
    """Where a level lead (:attr:`RunLegs.level`) is drawn from: the lead has
    no length of its own, so the line turns into its riser off the run that
    brings it to *src*.  That run is the turn's runway: the line's own
    corner radius before the riser, or less where a station feeding *src* on
    this line stands nearer behind the riser, on the line's own track.  The
    first riser the bundle's travel meets is the innermost of the turn and
    takes the base radius; each other line's arc is wider by how far beyond
    it its own riser stands."""
    axis, sign = runs[0].axis, runs[0].sign

    def riser_of(line_id: str) -> float:
        seat = run_seats(ctx, (edge.source, edge.target, line_id))[1]
        return axis_split(axis, start)[1] if seat is None else seat

    riser = riser_of(edge.line_id)
    _members, line_ids, _by_line = gather_member_edges(ctx.graph, edge)
    radius = ctx.curve_radius + max((riser - riser_of(i)) * sign for i in line_ids)
    behind = (
        (riser - axis_split(axis, (station.x, station.y))[1]) * sign
        for e in ctx.graph.edges
        if e.target == src.id
        and e.line_id == edge.line_id
        and (station := ctx.graph.stations.get(e.source)) is not None
    )
    lead = min(radius, min((d for d in behind if d > 0), default=radius))
    return axis_point(axis, axis_split(axis, start)[0], riser - sign * lead)


def fork_departure(ctx: _RoutingCtx, line_id: str, node: Station) -> _Vec:
    """Where *line_id* leaves the run that brings it to *node*: *node* itself,
    or, where a branch opens on a level lead (:func:`_level_lead_start`), the
    start of the lead furthest back along that run.  The run ends there and
    every branch of the line starts there."""
    here = (node.x, node.y)
    leads: list[tuple[float, _Vec]] = []
    for branch in ctx.graph.edges_from(node.id):
        key = (branch.source, branch.target, branch.line_id)
        if branch.line_id != line_id or not drawn_on_record(ctx, key):
            continue
        runs = record_runs(ctx, key)
        if runs[0].level:
            axis = runs[0].axis
            track = own_track(ctx, node, line_id, axis)
            lead = _level_lead_start(ctx, branch, node, runs, track)
            across, along = axis_split(axis, here)[0], axis_split(axis, lead)[1]
            leads.append((along * runs[0].sign, axis_point(axis, across, along)))
    return min(leads)[1] if leads else here


def _joins_straight(ctx: _RoutingCtx, key: _EdgeKey, last: RunLegs) -> bool:
    """Whether *key*'s stopping run *last* joins its merge trunk straight on
    (:func:`~nf_metro.layout.corridor_order.straight_join`): it rides on as
    the trunk's next run, which holds its lane."""
    from nf_metro.layout.corridor_order import straight_join

    plan = ctx.graph._corridor_plan
    assert plan is not None and plan.record is not None
    siblings = [
        runs
        for other, runs in plan.record.runs.items()
        if other != key and other[1:] == key[1:]
    ]
    return straight_join(last, siblings) is not None


def _joined_trunk(
    ctx: _RoutingCtx, key: _EdgeKey, last: RunLegs
) -> tuple[str, int, float]:
    """The axis, travel sign and seat of the merge trunk's run that *key*'s
    stopping run *last* joins."""
    other, i = _trunk_run(ctx, key, last)
    run = record_runs(ctx, other)[i]
    seat = run_seats(ctx, other)[i]
    assert seat is not None
    return run.axis, run.sign, seat


def _trunk_run(ctx: _RoutingCtx, key: _EdgeKey, last: RunLegs) -> tuple[_EdgeKey, int]:
    """The connection and run index of the merge trunk's run that *key*'s
    stopping run *last* joins: the seated run of another connection of its
    line into its merge junction lying across *last* in the strip it stops
    at."""
    plan = ctx.graph._corridor_plan
    assert plan is not None and plan.record is not None
    for other, runs in plan.record.runs.items():
        if other == key or other[1:] != key[1:]:
            continue
        for i, run in enumerate(runs):
            if run.axis != last.axis and run.lateral == last.end:
                if run_seats(ctx, other)[i] is not None:
                    return other, i
    raise SeamError(f"{key} stops on no trunk run")


def _run_pinned(ctx: _RoutingCtx, key: _EdgeKey, i: int) -> bool:
    """Whether the placed ports fix run *i* of *key*'s lateral: a route end
    on its node's own track, or a seat placed from a pin."""
    runs = record_runs(ctx, key)
    if i == len(runs):
        return _run_pinned(ctx, *_trunk_run(ctx, key, runs[-1]))
    if run_seats(ctx, key)[i] is None:
        return True
    plan = ctx.graph._corridor_plan
    assert plan is not None and plan.record is not None
    pinned = plan.record.seats.pinned_legs()
    return all((key, n) in pinned for n in _corridor_legs(ctx, key, i))


def bundle_routes(
    ctx: _RoutingCtx, edge: Edge, src: Station, tgt: Station
) -> dict[str, SeatedRoute]:
    """The :func:`seated_route` of every line co-travelling with *edge*."""
    members, _line_ids, _by_line = gather_member_edges(ctx.graph, edge)
    return {member.line_id: seated_route(ctx, member, src, tgt) for member in members}


def short_runs(
    ctx: _RoutingCtx, key: _EdgeKey, route: SeatedRoute, mates: Iterable[SeatedRoute]
) -> list[tuple[int, float, bool]]:
    """Each interior run of *key*'s seated *route* shorter than its two
    corners: its index, the length it leaves them and whether both its
    neighbours' laterals are pinned, so the record states it as an offset.
    A run narrower than its bundle leaves no length a corner could be fitted
    to, so no pin makes it an offset.
    Where the run's two turns are opposite, the bundle of *mates* keeps its
    order through both, so every line's two corners nest by the bundle's
    width between them, which the run holds besides."""
    out = []
    mates = list(mates)
    for i in range(1, len(route.axes) - 1):
        run = stretch = abs(route.laterals[i + 1] - route.laterals[i - 1])
        if route.signs[i - 1] == route.signs[i + 1]:
            across = [mate.laterals[i] for mate in mates]
            stretch -= max(across) - min(across)
        if 0 < run and stretch < 2 * ctx.curve_radius - COORD_TOLERANCE_FINE:
            pinned = _run_pinned(ctx, key, i - 1) and _run_pinned(ctx, key, i + 1)
            out.append((i, stretch, pinned and stretch > 0))
    return out


def record_corner_base(
    ctx: _RoutingCtx, edge: Edge, src: Station, tgt: Station
) -> float:
    """The base radius *edge*'s record states for its corners: half the
    shortest run its pinned laterals leave under two corners, else the
    context's radius (:func:`short_runs`)."""
    key = (edge.source, edge.target, edge.line_id)
    mine = seated_route(ctx, edge, src, tgt)
    mates = bundle_routes(ctx, edge, src, tgt).values()
    return min(
        (
            stretch / 2
            for _i, stretch, pinned in short_runs(ctx, key, mine, mates)
            if pinned
        ),
        default=ctx.curve_radius,
    )


def _drawn_sign(axis: str, a: _Vec, b: _Vec, stated: int) -> int:
    """*stated*, the screen sign the record gives a run drawn from *a* to
    *b*; a run drawn against it is a seat the record cannot draw."""
    step = axis_split(axis, b)[1] - axis_split(axis, a)[1]
    if step * stated < -COORD_TOLERANCE:
        raise SeamError(f"run {a}->{b} travels against its record's sign {stated}")
    return stated


def _run_normal(axis: str, sign: int) -> _Vec:
    travel = (0.0, float(sign)) if axis == "x" else (float(sign), 0.0)
    return _right_normal(travel)


_SECTION_INSET = 2.0


def _centreline(route: SeatedRoute) -> list[_Vec]:
    """*route*'s polyline: its ends and the corner between each two runs."""
    corners = [
        axis_point(axis, route.laterals[i], route.laterals[i + 1])
        for i, axis in enumerate(route.axes[:-1])
    ]
    return [route.start, *corners, route.end]


def section_crossed(graph: MetroGraph, edge: Edge, route: SeatedRoute) -> str | None:
    """The first section holding neither end of *edge* whose box the seated
    *route* enters.  A seat stands clear of every such box once its gap
    holds the room its group states; before then a group may overrun its
    walls by the room it is short of, so this is asked of the drawn seats."""
    points = _centreline(route)
    own = {
        graph.section_for_station(edge.source),
        graph.section_for_station(edge.target),
    }
    for sid, section in graph.sections.items():
        if sid in own or min(section.bbox_w, section.bbox_h) <= 2 * _SECTION_INSET:
            continue
        box = (
            section.bbox_x + _SECTION_INSET,
            section.bbox_y + _SECTION_INSET,
            section.bbox_x + section.bbox_w - _SECTION_INSET,
            section.bbox_y + section.bbox_h - _SECTION_INSET,
        )
        if any(
            segment_intersects_bbox(a[0], a[1], b[0], b[1], box)
            for a, b in zip(points, points[1:], strict=False)
        ):
            return sid
    return None


def route_seated(
    ctx: _RoutingCtx,
    edge: Edge,
    src: Station,
    tgt: Station,
    *,
    base_radius: float,
    min_radius: float | None = None,
    normalize_exempt: bool = True,
) -> RoutedPath | None:
    """Route *edge*'s bundle on its record and return *edge*'s line.

    Every co-travelling line takes its own :func:`seated_route`; the lines
    fan from *edge*'s own polyline, so every corner nests on the bundle's
    innermost line.
    """
    members, _line_ids, _by_line = gather_member_edges(ctx.graph, edge)
    stated = bundle_routes(ctx, edge, src, tgt)
    mine = stated[edge.line_id]
    for line_id, other in stated.items():
        if (other.axes, other.signs) != (mine.axes, mine.signs):
            raise SeamError(
                f"{line_id} runs {other.axes}, {edge.line_id} runs {mine.axes}"
            )
    centreline = _centreline(mine)
    normals = [
        _run_normal(axis, _drawn_sign(axis, centreline[i], centreline[i + 1], sign))
        for i, (axis, sign) in enumerate(zip(mine.axes, mine.signs, strict=True))
    ]
    leg_offsets = [
        (
            member,
            member.line_id,
            [
                (stated[member.line_id].laterals[i] - mine.laterals[i])
                * (normals[i][0] if axis == "x" else normals[i][1])
                for i, axis in enumerate(mine.axes)
            ],
        )
        for member in members
    ]
    return route_offset(
        edge,
        leg_offsets,
        centreline,
        base_radius=base_radius,
        min_radius=min_radius,
        normalize_exempt=normalize_exempt,
    )


def own_track(ctx: _RoutingCtx, node: Station, line_id: str, axis: str) -> _Vec:
    """Where *line_id* meets *node* on a run along *axis*: across the run on
    the node's lane (:func:`~nf_metro.layout.routing.perp.node_lane`), along
    it at the node."""
    lane = node_lane(ctx, node.id, line_id, axis)
    if lane is None:
        raise SeamError(f"{node.id} states no {axis} lane for {line_id}")
    return axis_point(axis, lane, axis_split(axis, (node.x, node.y))[1])


def route_tapered(
    edge: Edge,
    members: list[_TaperedMember],
    centerline: list[_Vec],
    *,
    transition_leg: int,
    base_radius: float,
    min_radius: float | None = None,
    normalize_exempt: bool = False,
) -> RoutedPath | None:
    """Fan a bundle and return the route for *edge*, tapering when it must.

    Each member carries a source and target offset.  When every line's two
    offsets match the bundle is rigid: it is routed through :func:`route_along`
    and left un-exempt so the post-routing passes can bundle it with any
    gap-mates (channels into different targets that share one inter-column gap
    collapse into one concentric bundle there, not here) -- unless the caller
    passes *normalize_exempt* to opt a wrap loop out, whose outward-side port
    approach a normalize restack would misread as a backtrack.

    When the spreads differ the bundle tapers, and a single rigid offset cannot
    land each line on its true offset at both ends.  Then it is built with
    :func:`build_tapered_bundle` -- the offset switches at *transition_leg* --
    and always marked ``normalize_exempt``, since a normalize restack would
    re-size its transition corner as if it were wholesale and pinch the bundle.
    """
    if all(abs(src - tgt) <= COORD_TOLERANCE for _e, _lid, src, tgt in members):
        return route_along(
            edge,
            [(e, lid, src) for e, lid, src, _tgt in members],
            centerline,
            base_radius=base_radius,
            min_radius=min_radius,
            normalize_exempt=normalize_exempt,
        )
    routes = build_tapered_bundle(
        members,
        centerline,
        transition_leg,
        base_radius=base_radius,
        min_radius=min_radius,
        normalize_exempt=True,
    )
    return next((r for r in routes if r.line_id == edge.line_id), None)


def route_tapered_anchored(
    member: _TaperedMember,
    centerline: list[_Vec],
    *,
    transition_leg: int,
    base_radius: float,
    src_bundle_offsets: Sequence[float],
    tgt_bundle_offsets: Sequence[float],
    min_radius: float | None = None,
    normalize_exempt: bool = True,
) -> RoutedPath:
    """Route one tapering *member* anchored on two independent channel fans.

    :func:`route_tapered` derives the corner anchors from the members it routes,
    so the source-region and target-region corners share one fan.  A bundle
    whose two ends are *separately* fanned -- the source-region legs by one
    channel's line count and the target-region legs by another's, the two paired
    asymmetrically so neither channel's spread pulls the other's per-corner
    anchor -- cannot describe its anchors that way.  This routes a single member
    (``(edge, line_id, src_offset, tgt_offset)``) and assembles that paired
    ``bundle_offsets`` from the two fans: every source-channel offset paired with
    *member*'s own target offset, and *member*'s own source offset paired with
    every target-channel offset.  The builder then anchors the source-region
    corners on the source channel's innermost-of-turn line and the target-region
    corners on the target channel's, so a tapering loop whose two channels carry
    different line counts nests correctly at both ends.
    """
    _e, _lid, src_off, tgt_off = member
    bundle = [(s, tgt_off) for s in src_bundle_offsets] + [
        (src_off, t) for t in tgt_bundle_offsets
    ]
    routes = build_tapered_bundle(
        [member],
        centerline,
        transition_leg,
        base_radius=base_radius,
        min_radius=min_radius,
        bundle_offsets=bundle,
        normalize_exempt=normalize_exempt,
    )
    return routes[0]


def route_hvh_tapered(
    ctx: _RoutingCtx,
    edge: Edge,
    src: Station,
    tgt: Station,
    channel_x: float,
    *,
    base_radius: float,
    min_radius: float | None = None,
    fit_segment: bool = False,
) -> RoutedPath | None:
    """Route a horizontal -> vertical -> horizontal bundle through *channel_x*.

    The shared template for an inter-section L-shape: gather the co-travelling
    bundle, lay its centreline out of the source port, down the channel at
    *channel_x*, and into the target port, and taper each line to its own offset
    at both ends (the vertical leg is the transition).  With *fit_segment* the
    base radius shrinks to fit a vertical leg shorter than its two corners.
    Opposing horizontal legs form a half-turn, so the target screen-normal is
    opposite the path-normal used to carry bundle order through the corners.
    """
    members, src_center, tgt_center = gather_tapered_bundle(ctx, edge)
    sy_c = src.y + src_center
    ty_c = tgt.y + tgt_center
    if fit_segment:
        seg = abs(ty_c - sy_c)
        if seg > 0 and 2 * base_radius > seg:
            base_radius = seg / 2
    centerline = [
        (src.x, sy_c),
        (channel_x, sy_c),
        (channel_x, ty_c),
        (tgt.x, ty_c),
    ]
    if (channel_x - src.x) * (tgt.x - channel_x) < 0:
        members = [
            (member_edge, line_id, source_offset, -target_offset)
            for member_edge, line_id, source_offset, target_offset in members
        ]
    reversed_route = horizontal_direction(tgt.x - src.x) is Direction.L
    transition_leg = 1
    if reversed_route:
        centerline.reverse()
        members = [
            (member_edge, line_id, target_offset, source_offset)
            for member_edge, line_id, source_offset, target_offset in members
        ]
        transition_leg = 2
    route = route_tapered(
        edge,
        members,
        centerline,
        transition_leg=transition_leg,
        base_radius=base_radius,
        min_radius=min_radius,
    )
    if route is not None and reversed_route:
        route.points.reverse()
        if route.curve_radii is not None:
            route.curve_radii.reverse()
    return route


def _lane_change_step(
    edge: Edge,
    ctx: _RoutingCtx,
    p_src: _Vec,
    p_tgt: _Vec,
) -> RoutedPath | None:
    """One line's lane change across a straight connector, drawn as a step.

    Ends that hold the line on different lanes have to climb the difference
    somewhere.  Spread across the whole run it reads as neither a turn nor a
    level run, and carries a chevron pointing off-axis; drawn against the target
    port it is the 45-degree hand-off :func:`route_lane_transition` states.

    ``None`` leaves the caller to draw one slope: a run into a merge ends where
    the convergence planner re-seats it rather than at the coordinate routed
    here, so the target runway is not this route's to spend, and a diagonal or
    collapsed raw segment has no single direction to align the step with.
    """
    run_direction = segment_direction(p_src, p_tgt)
    source_offset = _get_offset(ctx, edge.source, edge.line_id)
    target_offset = _get_offset(ctx, edge.target, edge.line_id)
    diagonal_run = abs(p_tgt[1] + target_offset - p_src[1] - source_offset)
    run = abs(p_tgt[0] - p_src[0])
    if (
        diagonal_run <= COORD_TOLERANCE
        or run + COORD_TOLERANCE < 2 * min_straight_edge() + diagonal_run
        or edge.target not in ctx.graph.ports
        or run_direction is None
    ):
        return None
    return route_lane_transition(
        edge,
        p_src,
        p_tgt,
        source_offset=source_offset,
        target_offset=target_offset,
        run_direction=run_direction,
        source_runway=min_straight_edge(),
        target_runway=min_straight_edge(),
        diagonal_run=diagonal_run,
        place_at_source=_place_hand_off_at_source(
            ctx, edge, p_src, p_tgt, run_direction, source_offset, target_offset
        ),
        is_inter_section=True,
    )


def _place_hand_off_at_source(
    ctx: _RoutingCtx,
    edge: Edge,
    p_src: _Vec,
    p_tgt: _Vec,
    run_direction: Direction,
    source_offset: float,
    target_offset: float,
) -> bool:
    """Where along a straight connector's run its lane hand-off should sit.

    A hand-off drawn against the target port holds the source lane across the
    whole run, so it reads as a turn against the port -- the wanted default.  But
    that source lane is carried straight into the port's shared approach, and if
    another line already occupies that lane there the two run flush.  When that
    happens the line must reach its target lane at the source end instead,
    provided the target lane is itself clear across the run; flipping into an
    occupied target lane would only relocate the clash.

    A hand-off sits only on a runway end outside its own port's section: a run
    that leaves a source port against the port's exit direction, or reaches a
    target port against its entry direction, starts or ends inside that port's
    box, so the other end takes it.  With both ends inside, it stays at the
    source end (refused under ``validate``).

    With no offset regime every lane collapses to its station coordinate, so the
    two corridors resolve identically and this keeps the default placement.
    """
    source_inside = _run_end_inside_port_section(
        ctx.graph, edge.source, run_direction, EXIT_SIDE_DIRECTION
    )
    target_inside = _run_end_inside_port_section(
        ctx.graph, edge.target, run_direction, ENTRY_SIDE_DIRECTION
    )
    if source_inside and target_inside:
        if ctx.graph._validate_active:
            raise ValueError(
                f"straight connector {edge.source}->{edge.target} "
                f"({edge.line_id}) has no runway end outside its own sections"
            )
        return True
    if source_inside or target_inside:
        return target_inside
    offsets = ctx.station_offsets or {}
    primary_axis = direction_axis(run_direction).value
    _, source_secondary = axis_split(primary_axis, p_src)
    _, target_secondary = axis_split(primary_axis, p_tgt)
    source_lane_corridor = (
        (edge.source, source_offset),
        (edge.target, source_secondary + source_offset - target_secondary),
    )
    if lane_is_clear_in_corridor(
        ctx.graph, offsets, edge.line_id, source_lane_corridor
    ):
        return False
    target_lane_corridor = (
        (edge.source, target_secondary + target_offset - source_secondary),
        (edge.target, target_offset),
    )
    return lane_is_clear_in_corridor(
        ctx.graph, offsets, edge.line_id, target_lane_corridor
    )


def _run_end_inside_port_section(
    graph: MetroGraph,
    station_id: str,
    run_direction: Direction,
    side_direction: Mapping[PortSide, Direction],
) -> bool:
    """Whether a run end at a port lies inside the port's section.

    True when the port's side direction (*side_direction*: the exit map for a
    source end, the entry map for a target end) is the reverse of the run.
    """
    port = graph.ports.get(station_id)
    if port is None or port.side not in side_direction:
        return False
    side = side_direction[port.side]
    return (
        direction_axis(side) == direction_axis(run_direction)
        and side.sign != run_direction.sign
    )


def route_straight(
    edge: Edge,
    ctx: _RoutingCtx,
    p_src: _Vec,
    p_tgt: _Vec,
    *,
    base_radius: float,
    normalize_exempt: bool = False,
) -> RoutedPath | None:
    """Straight connector as a two-vertex centreline.

    The bundle fans perpendicular to the run.  A straight trunk segment must
    keep its bundle on the same screen side as the rest of the line, so the
    centreline is laid out in the canonical travel direction (left-to-right or
    top-to-bottom) and the emitted points reversed back to source-first if the
    edge runs the other way -- otherwise the perpendicular normal would flip the
    fan on a right-to-left or serpentine segment.  A bundle whose two ends sit at
    different ranks would need a diagonal centreline (which
    :func:`build_concentric_bundle` forbids), so each line takes the step
    :func:`_lane_change_step` draws, falling back to a direct segment whose
    per-line offsets the renderer applies where no step fits.
    """
    members, src_center, tgt_center = gather_bundle(ctx, edge)
    src_pt = (p_src[0], p_src[1] + src_center)
    tgt_pt = (p_tgt[0], p_tgt[1] + tgt_center)
    dx = tgt_pt[0] - src_pt[0]
    dy = tgt_pt[1] - src_pt[1]
    if abs(dx) > COORD_TOLERANCE and abs(dy) > COORD_TOLERANCE:
        return _lane_change_step(edge, ctx, p_src, p_tgt) or RoutedPath(
            edge=edge,
            line_id=edge.line_id,
            points=[p_src, p_tgt],
            is_inter_section=True,
            normalize_exempt=normalize_exempt,
        )

    reverse = dx < -COORD_TOLERANCE or dy < -COORD_TOLERANCE
    centerline = [tgt_pt, src_pt] if reverse else [src_pt, tgt_pt]
    route = route_along(
        edge,
        members,
        centerline,
        base_radius=base_radius,
        normalize_exempt=normalize_exempt,
    )
    if route is not None and reverse:
        route.points = list(reversed(route.points))
    return route
