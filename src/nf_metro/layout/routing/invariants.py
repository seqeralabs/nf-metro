"""Runtime invariants on the output of :func:`route_edges`.

:func:`check_bundle_order_preserved` asserts that for any pair of
routes sharing ``(edge.source, edge.target)``, the lines' relative
side (left vs right of travel) is CONSTANT across the parallel
waypoint walk.  A flip is a visible line crossing.

Why pairwise-index walk?  Bundled routes share a waypoint count and
the same sequence of cardinal tangents, so segment k of A and
segment k of B are "the same segment, parallel-offset".  Corner-xy
clustering fails: per-line offsets put each line's corners at
slightly different xy, so tight tolerance misses real bugs while
loose tolerance flags every concentric corner.

Returns a list of :class:`BundleOrderViolation`; the caller decides
whether to log, raise, or ignore.  Tests in
``tests/test_bundle_order_invariant.py`` exercise it against every
gallery example and topology fixture.
"""

from __future__ import annotations

import inspect
import math
import warnings
from collections import defaultdict, deque
from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass
from enum import Enum, StrEnum
from functools import cache
from typing import Any, Literal, NamedTuple, Protocol

from nf_metro.layout.constants import (
    BUNDLE_TO_BUNDLE_CLEARANCE,
    COORD_TOLERANCE,
    COORD_TOLERANCE_FINE,
    EDGE_TO_BUNDLE_CLEARANCE,
    FLOW_ALIGNED_PORT_ADVICE,
    OFFSET_STEP,
    SAME_COORD_TOLERANCE,
    SAME_Y_TOLERANCE,
    SECTION_HEADER_ROUTE_CLEARANCE,
    X_SPACING,
    Y_SPACING,
    graph_offset_step,
)
from nf_metro.layout.corridor_plan import CorridorShape, corridor_record_of
from nf_metro.layout.geometry import (
    Axis,
    AxisFrame,
    axis_split,
    cotravelling_lane_clearance,
    flow_entry_side,
    grid_spans_overlap,
    lanes_run_along_y,
    point_to_polyline_distance,
    section_bbox_span,
    section_row_span,
    segment_intersects_bbox,
)
from nf_metro.layout.lane_plan import (
    entry_crossed_pairs,
    entry_crossing_lines,
    recorded_crossing_pairs,
)
from nf_metro.layout.pass_metrics import (
    active_curve_radius,
    active_metrics,
    bypass_clearance,
    inter_row_edge_clearance,
    min_corridor_y_overlap,
)
from nf_metro.layout.phase_state import GuardSpec
from nf_metro.layout.phases._common import marker_cross_exempt
from nf_metro.layout.route_topology import (
    convergence_entry_port_id,
    convergence_junction_ids,
    divergence_junction_sources,
    merge_fanout_junction_ids,
)
from nf_metro.layout.routing.common import (
    NO_LANDING_ORDERS,
    CorridorLane,
    DestinationTailTrunk,
    Direction,
    HTrunkSeg,
    OffsetRegime,
    PeeloffTail,
    RoutedPath,
    _vert_horiz_cross,
    apply_route_offsets,
    convergence_owns_segment_boundary,
    corridor_lanes,
    corridor_runs,
    exempt_dogleg_lanes,
    feasible_same_destination_approach_proposals,
    gap_lo_for_x,
    gap_lookup_geometry,
    horizontal_direction,
    inter_row_gap_band,
    is_orthogonal_turn,
    is_side_entry_port,
    iter_eligible_destination_tail_bundles,
    iter_horizontal_trunks,
    iter_opposing_entry_confluences,
    iter_port_peeloff_bundles,
    iter_same_destination_approach_bundles,
    iter_vertical_segments,
    junction_source_ports,
    leg_direction_sequence,
    leg_key,
    merge_fanout_pivot_reference,
    opening_horizontal_vertical,
    opposing_entry_confluence_slots,
    peeloff_target_slots,
    perp_entry_consumer,
    planner_owns_segment_or_boundary,
    port_peeloff_tail,
    resolve_section,
    same_destination_approach_slots,
    segment_direction,
    segments_properly_cross,
    tail_on_slot,
    trunk_segment_crossings,
    turn_unit_vectors,
    vertical_direction,
    vertical_flow_sections,
)
from nf_metro.layout.routing.context import partial_flat_continuation_lines
from nf_metro.layout.seam_topology import (
    entry_fan_receives_stacked_reversed_bundle,
)
from nf_metro.parser.model import (
    Edge,
    LayoutGeometryWarning,
    MetroGraph,
    PermissiveGuardWarning,
    PortSide,
    Section,
    Station,
    is_bypass_v,
)
from nf_metro.parser.route_topology import (
    ResolvedEdge,
    RouteTopologyQuery,
    build_route_topology_query,
    route_resolved_edge,
)

# Segments shorter than this are sub-pixel artefacts of per-line
# offsets and carry no meaningful direction of travel.
_MIN_SEGMENT_LENGTH = 1.0


class _HasMessage(Protocol):
    def message(self) -> str: ...


class Side(Enum):
    """Side of a line relative to its bundle mate's trajectory."""

    LEFT = "LEFT"
    RIGHT = "RIGHT"


@dataclass(frozen=True)
class BundleOrderViolation:
    """One bundle-order violation.  ``corner_xy`` = waypoint where the
    flip was first observed on line A; ``in_tangent`` / ``out_tangent``
    = travel directions before / on the offending segment;
    ``segment_index`` = the offending segment's index in line A's
    points list (``points[k]`` -> ``points[k+1]``).
    """

    edge_source: str
    edge_target: str
    line_a: str
    line_b: str
    corner_xy: tuple[float, float]
    in_tangent: Direction
    out_tangent: Direction
    before: Side
    after: Side
    segment_index: int = -1

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        cx, cy = self.corner_xy
        return (
            f"bundle {self.edge_source!r}->{self.edge_target!r} "
            f"corner ({cx:.1f},{cy:.1f}) "
            f"in={self.in_tangent.value} out={self.out_tangent.value} "
            f"segment={self.segment_index}: "
            f"expected line {self.line_a!r} on {self.before.value} of "
            f"line {self.line_b!r} (matching incoming run); "
            f"observed {self.line_a!r} on {self.after.value} of "
            f"line {self.line_b!r} on outgoing run"
        )


def _segment_unit_perp(
    p1: tuple[float, float], p2: tuple[float, float]
) -> tuple[float, float] | None:
    """Unit perpendicular ``(-dy, dx)/|seg|``; ``None`` for sub-pixel segments."""
    dx = p2[0] - p1[0]
    dy = p2[1] - p1[1]
    length = (dx * dx + dy * dy) ** 0.5
    if length < _MIN_SEGMENT_LENGTH:
        return None
    return (-dy / length, dx / length)


def _side_sign(
    a_p1: tuple[float, float],
    b_p1: tuple[float, float],
    perp: tuple[float, float],
) -> int:
    """Sign of ``(A - B) . perp``: +1 LEFT, -1 RIGHT, 0 for a coincident pair."""
    dxp = a_p1[0] - b_p1[0]
    dyp = a_p1[1] - b_p1[1]
    proj = dxp * perp[0] + dyp * perp[1]
    if abs(proj) <= COORD_TOLERANCE_FINE:
        return 0
    return 1 if proj > 0 else -1


def _segment_cardinal(
    p1: tuple[float, float], p2: tuple[float, float]
) -> Direction | None:
    """Cardinal direction with GENEROUS off-axis tolerance; ``None`` if degenerate."""
    dx = p2[0] - p1[0]
    dy = p2[1] - p1[1]
    if abs(dx) < _MIN_SEGMENT_LENGTH and abs(dy) < _MIN_SEGMENT_LENGTH:
        return None
    if abs(dx) >= abs(dy):
        return horizontal_direction(dx)
    return vertical_direction(dy)


def check_bundle_order_preserved(
    routes: list[RoutedPath],
) -> list[BundleOrderViolation]:
    """Return one :class:`BundleOrderViolation` per bundled pair whose
    relative side flips along the parallel waypoint walk.

    Routes are grouped by ``(edge.source, edge.target)``.  For each
    pair ``(A, B)`` in a bundle with matching waypoint counts, side
    sign of A relative to B is sampled at each segment's midpoint;
    the invariant is that the sign is CONSTANT across all
    non-coincident segments.  Skipped: single-line bundles, pairs
    with mismatched waypoint counts, sub-pixel / coincident segments.
    """
    violations: list[BundleOrderViolation] = []

    bundles: dict[tuple[str, str], list[RoutedPath]] = defaultdict(list)
    for r in routes:
        bundles[(r.edge.source, r.edge.target)].append(r)

    for (src_id, tgt_id), bundle in bundles.items():
        if len(bundle) < 2:
            continue
        for ai in range(len(bundle)):
            for bi in range(ai + 1, len(bundle)):
                v = _check_pair(src_id, tgt_id, bundle[ai], bundle[bi])
                if v is not None:
                    violations.append(v)

    return violations


def _check_pair(
    src_id: str,
    tgt_id: str,
    a_route: RoutedPath,
    b_route: RoutedPath,
) -> BundleOrderViolation | None:
    """Walk two bundled routes in parallel; return the first sign flip.

    The bundle's travel direction per segment is the routes' midpoint
    tangent (parallel by construction; averaged against per-line
    nudges).  The side sign is sampled at each segment's MIDPOINT to
    average out per-line corner displacement at L-shape endpoints; at
    a true crossing the midpoint sign disagrees with its neighbour's.
    """
    if len(a_route.points) != len(b_route.points) or len(a_route.points) < 2:
        return None

    last_sign = 0
    last_dir: Direction | None = None
    for k in range(len(a_route.points) - 1):
        a_p1, a_p2 = a_route.points[k], a_route.points[k + 1]
        b_p1, b_p2 = b_route.points[k], b_route.points[k + 1]
        mid_p1 = ((a_p1[0] + b_p1[0]) * 0.5, (a_p1[1] + b_p1[1]) * 0.5)
        mid_p2 = ((a_p2[0] + b_p2[0]) * 0.5, (a_p2[1] + b_p2[1]) * 0.5)
        perp = _segment_unit_perp(mid_p1, mid_p2)
        if perp is None:
            continue
        a_mid = ((a_p1[0] + a_p2[0]) * 0.5, (a_p1[1] + a_p2[1]) * 0.5)
        b_mid = ((b_p1[0] + b_p2[0]) * 0.5, (b_p1[1] + b_p2[1]) * 0.5)
        sign = _side_sign(a_mid, b_mid, perp)
        if sign == 0:
            continue
        cur_dir = _segment_cardinal(mid_p1, mid_p2)
        if last_sign != 0 and sign != last_sign:
            # ``last_dir`` and ``cur_dir`` are non-None whenever we reach
            # here: both were set on iterations that already passed the
            # ``perp is None`` / ``sign == 0`` gates, which require the
            # same >= 1px segment length ``_segment_cardinal`` does.
            assert last_dir is not None and cur_dir is not None
            return BundleOrderViolation(
                edge_source=src_id,
                edge_target=tgt_id,
                line_a=a_route.line_id,
                line_b=b_route.line_id,
                corner_xy=a_p1,
                in_tangent=last_dir,
                out_tangent=cur_dir,
                before=Side.LEFT if last_sign > 0 else Side.RIGHT,
                after=Side.LEFT if sign > 0 else Side.RIGHT,
                segment_index=k,
            )
        last_sign = sign
        last_dir = cur_dir

    return None


# ---------------------------------------------------------------------------
# Shared-run turn order preservation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SharedRunTurnFlip:
    """Two lines sharing one run out of a source turn onto crossing columns.

    Several lines leave ``source_id`` bundled on one horizontal run and each
    turns onto a vertical.  Concentric turns share a centre ``(xc, yc)``, so the
    line at radius ``r`` runs at ``y = yc - sy*r`` and turns at
    ``x = xc + sx*r``: a larger radius is simultaneously further against the
    turn's vertical sense and further along its horizontal one.  The line on the
    outside of the bend must therefore turn last.  When two lines' run order and
    turn-column order disagree they swap sides inside the arc and cross.

    ``run_dir`` / ``turn_dir`` are the shared run's and the turn's travel
    directions; the per-line run Y and turn X are the coordinates that disagree.
    """

    source_id: str
    line_a: str
    line_b: str
    run_y_a: float
    run_y_b: float
    turn_x_a: float
    turn_x_b: float
    run_dir: Direction
    turn_dir: Direction

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"shared run out of {self.source_id!r} turns {self.run_dir.value}->"
            f"{self.turn_dir.value} with crossing columns: line {self.line_a!r} "
            f"runs at y={self.run_y_a:.1f} and turns at x={self.turn_x_a:.1f}, "
            f"line {self.line_b!r} runs at y={self.run_y_b:.1f} and turns at "
            f"x={self.turn_x_b:.1f}; the outer line of the bend must turn last, "
            f"so these two swap sides inside the arc"
        )


class _OpeningTurn(NamedTuple):
    """A route's opening horizontal run and the vertical it turns onto.

    ``corridor_y`` is the Y of a horizontal leg that immediately reverses the
    run after the turn -- the bottom of a ``]``-shaped U-turn onto a corridor
    running back against ``run_dir`` -- or ``None`` for a terminal turn or one
    whose next leg continues in the run's own direction.
    :func:`_shared_run_turn_flip` reads it to spot a translated fold, whose
    reversal makes the pair's crossing structurally forced rather than a fixable
    ordering bug; see that function for the geometric argument.
    """

    run_y: float
    turn_x: float
    run_dir: Direction
    turn_dir: Direction
    corridor_y: float | None


def _reversed_corridor_y(
    pts: Sequence[tuple[float, float]], run_dir: Direction
) -> float | None:
    """The Y of a corridor the route U-turns onto against ``run_dir``.

    The leg right after the opening riser (``pts[2] -> pts[3]``): when it is
    horizontal and travels opposite to ``run_dir`` the route has folded into a
    ``]``-shape, and that leg's Y is the corridor the bundle re-forms on.  A
    same-direction next leg is a staircase, not a U-turn, and yields ``None``.
    """
    if len(pts) < 4:
        return None
    (x2, y2), (x3, y3) = pts[2], pts[3]
    if abs(y3 - y2) > COORD_TOLERANCE or abs(x3 - x2) <= COORD_TOLERANCE:
        return None
    if (x3 - x2 > 0) == (run_dir is Direction.R):
        return None
    return y2


def _same_sign(a: float, b: float) -> bool:
    """Whether two deltas point the same way -- one line on one side of another."""
    return (a > 0) == (b > 0)


def _opening_turn(pts: Sequence[tuple[float, float]]) -> _OpeningTurn | None:
    """The horizontal-run-then-vertical opening of a route, else ``None``."""
    opening = opening_horizontal_vertical(pts)
    if opening is None:
        return None
    (_x0, y0), (x1, _y1), _end = opening
    run_dir = segment_direction(opening[0], opening[1])
    turn_dir = segment_direction(opening[1], opening[2])
    assert run_dir is not None and turn_dir is not None
    return _OpeningTurn(
        run_y=y0,
        turn_x=x1,
        run_dir=run_dir,
        turn_dir=turn_dir,
        corridor_y=_reversed_corridor_y(pts, run_dir),
    )


def _shared_run_turn_flip(
    source_id: str, line_a: str, line_b: str, a: _OpeningTurn, b: _OpeningTurn
) -> SharedRunTurnFlip | None:
    """The violation for one pair, or ``None`` when their turns nest correctly.

    ``None`` also when either coordinate pair is within tolerance: two lines on
    one lane, or turning at one column, are a single track rather than a nesting
    to compare.

    A ``]``-shaped U-turn folds the opening run down its turn column and back
    onto a reversed corridor; each route's run->turn->corridor triple is one
    bracket.  When both routes fold and their run-Y and corridor-Y order agree
    -- concretely ``(a.run_y - b.run_y > 0) == (a.corridor_y - b.corridor_y > 0)``,
    each line on the same side of the other on the run and on the corridor -- the
    two brackets are congruent and translated the same way on both legs, so they
    intersect wherever they are placed.  That crossing is inherent to the fold,
    not a fixable bundle-order flip, so the pair is exempt.  A concentric fold
    straddles a shared centre (the orders disagree), where the turn-column
    comparison below reads the nesting correctly.
    """
    if a.corridor_y is not None and b.corridor_y is not None:
        run_dy = a.run_y - b.run_y
        corridor_dy = a.corridor_y - b.corridor_y
        is_forced_crossing = (
            abs(run_dy) > COORD_TOLERANCE
            and abs(corridor_dy) > COORD_TOLERANCE
            and _same_sign(run_dy, corridor_dy)
        )
        if is_forced_crossing:
            return None
    run_cmp = a.turn_dir.sign * (a.run_y - b.run_y)
    turn_cmp = a.run_dir.sign * (a.turn_x - b.turn_x)
    if abs(run_cmp) <= COORD_TOLERANCE or abs(turn_cmp) <= COORD_TOLERANCE:
        return None
    if not _same_sign(run_cmp, turn_cmp):
        return None
    return SharedRunTurnFlip(
        source_id=source_id,
        line_a=line_a,
        line_b=line_b,
        run_y_a=a.run_y,
        run_y_b=b.run_y,
        turn_x_a=a.turn_x,
        turn_x_b=b.turn_x,
        run_dir=a.run_dir,
        turn_dir=a.turn_dir,
    )


def check_shared_run_turn_preserves_bundle_order(
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[SharedRunTurnFlip]:
    """Return pairs whose shared-run order contradicts their turn-column order.

    :func:`check_bundle_order_preserved` compares routes sharing one
    ``(source, target)`` edge by walking them in parallel.  Lines that leave one
    source bundled on a single run but head for *different* targets are never
    compared that way -- their point counts and shapes diverge past the turn --
    yet while they share the run they are one bundle, and the turn each takes off
    it must keep that bundle's order (see :class:`SharedRunTurnFlip`).

    Grouped by source and by the turn's direction pair, so only lines whose
    turns belong to one concentric family are compared: a line turning up off the
    run shares no centre with one turning down.  A line resolving to more than
    one turn column in a group is a fan rather than a single bundle member and is
    skipped.
    """
    groups: dict[tuple[str, Direction, Direction], dict[str, list[_OpeningTurn]]] = (
        defaultdict(lambda: defaultdict(list))
    )
    for rp in routes:
        turn = _opening_turn(apply_route_offsets(rp, offsets))
        if turn is None:
            continue
        key = (rp.edge.source, turn.run_dir, turn.turn_dir)
        groups[key][rp.line_id].append(turn)

    violations: list[SharedRunTurnFlip] = []
    for (source_id, _run_dir, _turn_dir), by_line in groups.items():
        single = {
            lid: turns[0]
            for lid, turns in by_line.items()
            if max(t.turn_x for t in turns) - min(t.turn_x for t in turns)
            <= COORD_TOLERANCE
        }
        lines = sorted(single)
        for ia in range(len(lines)):
            for ib in range(ia + 1, len(lines)):
                la, lb = lines[ia], lines[ib]
                flip = _shared_run_turn_flip(source_id, la, lb, single[la], single[lb])
                if flip is not None:
                    violations.append(flip)
    return violations


# ---------------------------------------------------------------------------
# Merge-fed confluence band/descent order
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MergeConfluenceBandCross:
    """Two lines converging on one side port cross where the band turns down.

    Distinct lines sharing one horizontal band into a common side entry port must
    nest concentrically all the way in: the band's outer-to-inner Y order has to
    agree with the descent's outer-to-inner X order.  When the band is reordered
    downstream of the descent, or a merge-fed leg's descent is stacked against a
    direct leg's on the opposite convention, the two swap sides and cross at the
    corner where the shared band turns down.
    """

    port_id: str
    line_a: str
    line_b: str
    crossing_xy: tuple[float, float]

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        x, y = self.crossing_xy
        return (
            f"lines {self.line_a!r} and {self.line_b!r} converging into port "
            f"{self.port_id!r} cross at ({x:.1f}, {y:.1f}): their shared band and "
            f"their descent into the port disagree on nesting order"
        )


def _descent_is_plan_owned(route: RoutedPath) -> bool:
    """Whether a plan owns the final descent riser (``points[-3]``) of a tail."""
    return planner_owns_segment_or_boundary(route, len(route.points) - 3)


def _terminal_entry_port_id(graph: MetroGraph, route: RoutedPath) -> str | None:
    """The side entry port a route reaches, resolving through merge junctions.

    A merge-fed leg ends at a junction whose own edge carries it on into the
    port; follow that chain to the port so the leg joins the port's confluence.
    Returns ``None`` when the chain leaves no side entry port.
    """
    current = route.edge.target
    seen: set[str] = set()
    while current not in seen:
        seen.add(current)
        port = graph.ports.get(current)
        if port is not None:
            return current if port.is_entry else None
        if current not in graph.junction_ids:
            return None
        onward = {
            edge.target
            for edge in graph.edges_from(current)
            if edge.line_id == route.edge.line_id
        }
        if len(onward) != 1:
            return None
        current = next(iter(onward))
    return None


def check_merge_confluence_band_order(
    routes: list[RoutedPath], graph: MetroGraph
) -> list[MergeConfluenceBandCross]:
    """Return each distinct-line pair that crosses converging into one side port.

    :func:`check_bundle_order_preserved` compares routes sharing one
    ``(source, target)`` edge, and :func:`check_peeloff_concentric` groups by the
    route's literal target, so neither pairs a line entering a port directly with
    one arriving through a merge junction -- the two land in different buckets.
    A pass reordering their shared band into the port after the descent it feeds
    is settled leaves the two on opposite nesting conventions.

    Resolve each peel-off tail's port through the merge chain, group the tails by
    their turn-direction triple so only concentric-family members compare, then
    flag a distinct-line pair that co-travels one band into one descent corridor
    yet ranks outer-to-inner one way on the band and the other on the descent: the
    band's Y order and the descent's X order carry opposite signs across the turn,
    so the two swap sides and cross where the band drops.  A pair on separate
    bands or descents, or nesting correctly, is left alone.
    """
    violations: list[MergeConfluenceBandCross] = []
    by_group: dict[tuple[str, int, int, int], list[tuple[RoutedPath, PeeloffTail]]] = (
        defaultdict(list)
    )
    for rp in routes:
        if not rp.is_inter_section:
            continue
        tail = port_peeloff_tail(rp)
        if tail is None:
            continue
        port_id = _terminal_entry_port_id(graph, rp)
        if port_id is None or not is_side_entry_port(graph, port_id):
            continue
        by_group[
            (port_id, tail.trunk_sign, tail.vertical_sign, tail.port_lead_sign)
        ].append((rp, tail))

    for (port_id, trunk_sign, vertical_sign, _lead_sign), members in by_group.items():
        for ai in range(len(members)):
            for bi in range(ai + 1, len(members)):
                (ra, ta), (rb, tb) = members[ai], members[bi]
                if ra.line_id == rb.line_id:
                    continue
                if _descent_is_plan_owned(ra) and _descent_is_plan_owned(rb):
                    continue  # a crossing both plans state is the plans' to fix
                band_overlap = min(ta.x_hi, tb.x_hi) - max(ta.x_lo, tb.x_lo)
                if band_overlap <= COORD_TOLERANCE:
                    continue
                if (
                    abs(ta.trunk_y - tb.trunk_y) > EDGE_TO_BUNDLE_CLEARANCE
                    or abs(ta.peel_x - tb.peel_x) > EDGE_TO_BUNDLE_CLEARANCE
                ):
                    continue
                run_cmp = vertical_sign * (ta.trunk_y - tb.trunk_y)
                turn_cmp = trunk_sign * (ta.peel_x - tb.peel_x)
                if abs(run_cmp) <= COORD_TOLERANCE or abs(turn_cmp) <= COORD_TOLERANCE:
                    continue
                if (run_cmp > 0) == (turn_cmp > 0):
                    violations.append(
                        MergeConfluenceBandCross(
                            port_id, ra.line_id, rb.line_id, (ta.peel_x, ta.trunk_y)
                        )
                    )
    return violations


# ---------------------------------------------------------------------------
# TB exit-corner column-order preservation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TBExitColumnFlip:
    """A TB section's exit-corner drop reverses the in-section column order.

    At ``station_id`` a line drops out of the vertical in-section column and
    turns through a LEFT/RIGHT exit port.  The drop leg is a continuation of
    the column, so each line's drop X must keep the column's left/right
    ordering; when the corner handler derives the drop X from a different
    reversal convention than the column, two lines swap X and cross *at the
    feeder station marker* before they leave the box.
    """

    section_id: str
    station_id: str
    line_a: str
    line_b: str
    column_x_a: float
    column_x_b: float
    drop_x_a: float
    drop_x_b: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"TB exit corner flips column order at station {self.station_id!r} "
            f"(section {self.section_id!r}): lines {self.line_a!r}/{self.line_b!r} "
            f"run x={self.column_x_a:.1f}/{self.column_x_b:.1f} in the column but "
            f"drop at x={self.drop_x_a:.1f}/{self.drop_x_b:.1f} into the exit port"
        )


def _vertical_x_at_station(
    pts: Sequence[tuple[float, float]], station: Station, *, at_end: bool
) -> float | None:
    """X of the vertical segment touching the station endpoint, else ``None``.

    ``at_end`` selects the last segment (a column edge ending at the station)
    versus the first (an exit edge leaving it).  Returns ``None`` when that
    segment is not vertical.
    """
    if len(pts) < 2:
        return None
    if at_end:
        a, b = pts[-1], pts[-2]
    else:
        a, b = pts[0], pts[1]
    if abs(a[1] - station.y) > SAME_Y_TOLERANCE:
        return None
    if abs(a[0] - b[0]) <= COORD_TOLERANCE and abs(a[1] - b[1]) > COORD_TOLERANCE:
        return a[0]
    return None


def _per_line_drop_x(
    graph: MetroGraph,
    station: Station,
    neighbors: list[str],
    by_edge: dict[tuple[str, str, str], RoutedPath],
    offsets: dict[tuple[str, str], float],
    *,
    at_end: bool,
) -> dict[str, float]:
    """Per-line vertical X at ``station`` across edges to/from ``neighbors``.

    Lines that resolve to more than one distinct X (a fan, not a single
    column) are dropped so only the simple-bundle case is compared.
    """
    neighbor_set = set(neighbors)
    incident = graph.edges_to(station.id) if at_end else graph.edges_from(station.id)
    result: dict[str, float] = {}
    multi: set[str] = set()
    for edge in incident:
        nb = edge.source if at_end else edge.target
        if nb not in neighbor_set:
            continue
        rp = by_edge.get((edge.source, edge.target, edge.line_id))
        if rp is None:
            continue
        x = _vertical_x_at_station(
            apply_route_offsets(rp, offsets), station, at_end=at_end
        )
        if x is None:
            continue
        if edge.line_id in result and abs(result[edge.line_id] - x) > COORD_TOLERANCE:
            multi.add(edge.line_id)
        result[edge.line_id] = x
    for lid in multi:
        result.pop(lid, None)
    return result


def check_tb_exit_corner_preserves_column_order(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[TBExitColumnFlip]:
    """Return TB exit corners that reverse the in-section bundle order.

    In a TB section the bundle runs as a vertical column.  Where a station
    turns the bundle out through a LEFT/RIGHT exit port, the drop into that
    corner continues the column, so each line's drop X must keep the column's
    left/right ordering.  A handler that derives the drop X from a different
    reversal convention than the column swaps two lines' X and crosses them at
    the feeder station marker.
    """
    tb_sections = vertical_flow_sections(graph)
    if not tb_sections:
        return []

    by_edge: dict[tuple[str, str, str], RoutedPath] = {}
    for r in routes:
        by_edge[(r.edge.source, r.edge.target, r.line_id)] = r

    violations: list[TBExitColumnFlip] = []
    for station in graph.stations.values():
        sid = station.section_id
        if sid not in tb_sections or station.is_port:
            continue
        exit_targets = [
            edge.target
            for edge in graph.edges_from(station.id)
            if (p := graph.ports.get(edge.target)) is not None
            and not p.is_entry
            and p.side in (PortSide.LEFT, PortSide.RIGHT)
        ]
        if not exit_targets:
            continue
        column_sources = [
            edge.source
            for edge in graph.edges_to(station.id)
            if not (s := graph.station_for_edge_source(edge)).is_port
            and s.section_id == sid
        ]
        if not column_sources:
            continue
        col_x = _per_line_drop_x(
            graph, station, column_sources, by_edge, offsets, at_end=True
        )
        drop_x = _per_line_drop_x(
            graph, station, exit_targets, by_edge, offsets, at_end=False
        )
        shared = sorted(set(col_x) & set(drop_x))
        for ia in range(len(shared)):
            for ib in range(ia + 1, len(shared)):
                la, lb = shared[ia], shared[ib]
                col_cmp = col_x[la] - col_x[lb]
                drop_cmp = drop_x[la] - drop_x[lb]
                if abs(col_cmp) <= COORD_TOLERANCE or abs(drop_cmp) <= COORD_TOLERANCE:
                    continue
                if (col_cmp > 0) != (drop_cmp > 0):
                    violations.append(
                        TBExitColumnFlip(
                            section_id=sid,
                            station_id=station.id,
                            line_a=la,
                            line_b=lb,
                            column_x_a=col_x[la],
                            column_x_b=col_x[lb],
                            drop_x_a=drop_x[la],
                            drop_x_b=drop_x[lb],
                        )
                    )
    return violations


# ---------------------------------------------------------------------------
# Seam approach == departure
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SeamApproachDepartureMismatch:
    """An inter-section approach that lands a line off its section lane.

    At ``port_id`` (the entry port of ``section_id``) the inter-section route
    for ``line_id`` delivers it to lane coordinate ``approach`` on the section's
    lane axis, but the section's own lane discipline (:func:`context.lane_x`)
    places the line at ``departure``.  When they disagree the line must jog
    sideways at the seam, and two lines whose deliveries cross to reach their
    lanes cross visibly.
    """

    section_id: str
    port_id: str
    line_id: str
    approach: float
    departure: float

    def message(self) -> str:
        return (
            f"seam at {self.port_id!r} (section {self.section_id!r}): line "
            f"{self.line_id!r} approaches lane {self.approach:.1f} but the "
            f"section draws it at {self.departure:.1f} "
            f"(delta {self.approach - self.departure:+.1f})"
        )


def check_seam_approach_equals_departure(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[SeamApproachDepartureMismatch]:
    """Inter-section approaches that land a line off its section lane.

    The governing seam property of the rotation-unification series: at every
    inter-section seam the approach draw must place each line on the same lane
    coordinate the section's own draw assigns it (:func:`context.lane_x`).  When
    they agree the bundle runs through the seam without a sideways jog, so it
    cannot cross; when they disagree the order can flip.

    Checked at **continuation seams** -- where the port's edge runs along the
    section's lane (secondary) axis, so the approach lands directly on that axis
    at the port: a TOP/BOTTOM entry into a vertical section, a LEFT/RIGHT entry
    into a horizontal one.  A perpendicular entry (a TOP entry into a horizontal
    section, say) lands on the flow boundary and an intervening run-in carries
    the line to its lane, so its endpoint is not the lane coordinate and the
    property does not apply.

    The approach coordinate is read from the inter-section route's final
    endpoint -- the point on the section boundary the line is delivered to --
    projected onto the lane axis.  The departure coordinate is ``lane_x`` for
    the same line.  A horizontal section draws its lanes the same way an
    inter-section approach lands them, so its seams agree; a vertical section
    whose draw reflects the lane fan rather than rotating it lands its lanes on
    the opposite side of the column, which this flags.
    """
    from nf_metro.layout.routing.context import lane_x
    from nf_metro.layout.routing.reversal import tb_positive_fan_sections

    positive_fan = tb_positive_fan_sections(graph)
    mismatches: list[SeamApproachDepartureMismatch] = []
    for route in routes:
        if not route.is_inter_section:
            continue
        port = graph.ports.get(route.edge.target)
        if port is None or not port.is_entry:
            continue
        section = graph.section_for_port(port)
        primary_axis, _lane_axis = AxisFrame.axes_for_direction(section.direction)
        edge_runs_lateral = port.side in (PortSide.LEFT, PortSide.RIGHT)
        if lanes_run_along_y(section.direction) != edge_runs_lateral:
            continue
        points = apply_route_offsets(route, offsets)
        if not points:
            continue
        approach = axis_split(primary_axis, points[-1])[1]
        departure = lane_x(graph, section, route.line_id, offsets, positive_fan)
        if abs(approach - departure) > COORD_TOLERANCE:
            mismatches.append(
                SeamApproachDepartureMismatch(
                    section_id=section.id,
                    port_id=port.id,
                    line_id=route.line_id,
                    approach=approach,
                    departure=departure,
                )
            )
    return mismatches


@dataclass(frozen=True)
class PortLaneDiscontinuity:
    """One line whose routes meet a shared port at differing coordinates.

    Every route ending or starting at ``port_id`` for ``line_id`` must deliver
    that line to the same point: the intra-section trunk leaving an exit port,
    the inter-section bundle continuing from it, and the next section's entry
    drop are one stroke and must touch.  ``coords`` are the distinct endpoints
    found; their spread is the visible gap.
    """

    port_id: str
    line_id: str
    coords: tuple[tuple[float, float], ...]

    def message(self) -> str:
        span_x = max(c[0] for c in self.coords) - min(c[0] for c in self.coords)
        span_y = max(c[1] for c in self.coords) - min(c[1] for c in self.coords)
        pts = ", ".join(f"({x:.1f},{y:.1f})" for x, y in self.coords)
        return (
            f"port {self.port_id!r} line {self.line_id!r}: routes meet at "
            f"{pts}; span ({span_x:.1f},{span_y:.1f}) > {COORD_TOLERANCE:.1f}px "
            "-- trunk and its outgoing/continuing bundle do not share the lane"
        )


def check_seam_segments_meet_at_port(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[PortLaneDiscontinuity]:
    """Routes touching a shared port must deliver each line to one coordinate.

    A line crossing a port -- the trunk arriving at an exit, the inter-section
    bundle leaving it, the entry drop on the far side -- passes through one X
    (one Y for a horizontal seam) per line.  When the section's trunk draws its
    lane on one side of the port and the outgoing bundle on the other (the
    rotation lane vs the reflected riser), the strokes part company at the port
    and the output hangs disconnected.  This flags that gap at its source: the
    per-line endpoints of every route meeting the port must agree.
    """
    by_port_line: dict[tuple[str, str], list[tuple[float, float]]] = defaultdict(list)
    for route in routes:
        points = apply_route_offsets(route, offsets)
        if not points:
            continue
        for endpoint, node_id in (
            (points[0], route.edge.source),
            (points[-1], route.edge.target),
        ):
            if node_id in graph.ports:
                by_port_line[(node_id, route.line_id)].append(endpoint)
    discontinuities: list[PortLaneDiscontinuity] = []
    for (port_id, line_id), coords in by_port_line.items():
        if len(coords) < 2:
            continue
        span_x = max(c[0] for c in coords) - min(c[0] for c in coords)
        span_y = max(c[1] for c in coords) - min(c[1] for c in coords)
        if span_x > COORD_TOLERANCE or span_y > COORD_TOLERANCE:
            discontinuities.append(
                PortLaneDiscontinuity(port_id, line_id, tuple(coords))
            )
    return discontinuities


# ---------------------------------------------------------------------------
# Fan-out junction tail join
# ---------------------------------------------------------------------------

# A gap ALONG the upstream travel direction reads as a visible "bite"
# at the corner apex (the line stops short of its own bend); anything
# larger than this is the seam / notch the tail join closes.  A PERPENDICULAR
# gap up to a stroke width is hidden under the line and tolerated.
_TAIL_JOIN_TANGENT_TOLERANCE = COORD_TOLERANCE


@dataclass(frozen=True)
class FanoutTailGap:
    """One upstream/downstream handoff mismatch at a fan-out junction.

    ``junction_id`` is the fan-out junction; ``line_id`` the metro line
    whose ``port -> junction`` route ends at ``upstream_end`` while its
    paired ``junction -> target`` route begins at ``downstream_start``.
    ``tangent_gap`` is the component of the offset ALONG the upstream
    travel direction -- the visible along-line "bite" at the apex.
    """

    junction_id: str
    line_id: str
    upstream_source: str
    downstream_target: str
    upstream_end: tuple[float, float]
    downstream_start: tuple[float, float]
    tangent_gap: float

    def message(self) -> str:
        ux, uy = self.upstream_end
        dx, dy = self.downstream_start
        return (
            f"fan-out junction {self.junction_id!r} line {self.line_id!r}: "
            f"upstream {self.upstream_source!r}->{self.junction_id!r} ends at "
            f"({ux:.1f},{uy:.1f}) but downstream {self.junction_id!r}->"
            f"{self.downstream_target!r} starts at ({dx:.1f},{dy:.1f}); "
            f"along-travel gap {self.tangent_gap:.1f}px > "
            f"{_TAIL_JOIN_TANGENT_TOLERANCE:.1f}px (visible apex notch)"
        )


@dataclass(frozen=True)
class FanoutLaneDiscontinuity:
    """A collinear fan-out handoff that swaps a line onto another lane."""

    junction_id: str
    line_id: str
    upstream_end: tuple[float, float]
    downstream_start: tuple[float, float]

    def message(self) -> str:
        return (
            f"fan-out junction {self.junction_id!r} line {self.line_id!r}: "
            f"incoming lane ends at {self.upstream_end} but its horizontal "
            f"continuation starts at {self.downstream_start}"
        )


def fanout_junctions(graph) -> dict[str, str]:  # noqa: ANN001 - MetroGraph (avoid cycle)
    """Map resolved divergence junction ids to their upstream exit ports."""
    return divergence_junction_sources(graph)


def _fanout_route_maps(
    routes: list[RoutedPath],
    fanouts: dict[str, str],
    graph,  # noqa: ANN001 - MetroGraph (avoid import cycle)
) -> tuple[dict[tuple[str, str], RoutedPath], dict[tuple[str, str], RoutedPath]]:
    """Index fan-out-incident routes by ``(junction_id, line_id)``.

    Returns ``(upstream, downstream)``: ``upstream`` holds each
    ``port -> junction`` route, ``downstream`` the ``junction -> target``
    route whose start sits at the junction.  Both the apex-gap check and
    the routing pass that closes it consume these maps, so the keying is
    defined once.

    The handoff representative must be a branch that leaves at the junction,
    not one whose lead-in is back-extended along the trunk. A back-extended
    start would read as an along-trunk gap the apex check falsely flags, so the
    downstream nearest the junction wins.
    """
    upstream: dict[tuple[str, str], RoutedPath] = {}
    downstream: dict[tuple[str, str], RoutedPath] = {}
    for r in routes:
        if not r.points:
            continue
        if r.edge.target in fanouts:
            upstream[(r.edge.target, r.line_id)] = r
        if r.edge.source in fanouts:
            key = (r.edge.source, r.line_id)
            junction = graph.stations.get(r.edge.source)
            incumbent = downstream.get(key)
            if incumbent is None or (
                junction is not None
                and _start_dist(r, junction) < _start_dist(incumbent, junction)
            ):
                downstream[key] = r
    return upstream, downstream


def _start_dist(route: RoutedPath, station) -> float:  # noqa: ANN001 - Station
    """Distance from a route's first waypoint to a station's position."""
    x, y = route.points[0]
    return abs(x - station.x) + abs(y - station.y)


def check_fanout_tail_join(
    routes: list[RoutedPath],
    graph,  # noqa: ANN001 - MetroGraph (avoid import cycle)
) -> list[FanoutTailGap]:
    """Return gaps where a fan-out junction's upstream tail does not meet
    its paired downstream route.

    For every fan-out junction (see :func:`fanout_junctions`), the
    component of the offset between an incoming ``port -> junction``
    route's end and the SAME-line outgoing ``junction -> target`` route's
    start, measured ALONG the upstream travel direction, must be within
    ``_TAIL_JOIN_TANGENT_TOLERANCE``.  A larger along-travel gap is the
    visible apex notch (the line stops short of its own bend) that this
    invariant guards against.  A purely perpendicular offset (the inner
    bundle member's concentric approach Y) is hidden under the stroke and
    not flagged.
    """
    fanouts = fanout_junctions(graph)
    if not fanouts:
        return []

    upstream, downstream = _fanout_route_maps(routes, fanouts, graph)

    gaps: list[FanoutTailGap] = []
    for (jid, line_id), up in upstream.items():
        down = downstream.get((jid, line_id))
        if down is None or len(up.points) < 2:
            continue
        ux, uy = up.points[-1]
        dx, dy = down.points[0]
        # Travel direction of the upstream tail (its last segment).
        p_prev = up.points[-2]
        tx, ty = ux - p_prev[0], uy - p_prev[1]
        seg_len = (tx * tx + ty * ty) ** 0.5
        if seg_len < _MIN_SEGMENT_LENGTH:
            continue
        # Project the (downstream_start - upstream_end) offset onto the unit
        # travel direction.  A positive component means the downstream starts
        # PAST the junction along the incoming travel -- the branch stops short
        # of its own bend, the visible apex notch.  A negative one means it
        # starts BEHIND with its lead-in over the incoming trunk. That overlaps
        # the trunk rather than gapping it, so only the forward component is a
        # notch.
        tangent_gap = ((dx - ux) * tx + (dy - uy) * ty) / seg_len
        if tangent_gap > _TAIL_JOIN_TANGENT_TOLERANCE:
            gaps.append(
                FanoutTailGap(
                    junction_id=jid,
                    line_id=line_id,
                    upstream_source=up.edge.source,
                    downstream_target=down.edge.target,
                    upstream_end=(ux, uy),
                    downstream_start=(dx, dy),
                    tangent_gap=tangent_gap,
                )
            )
    return gaps


def check_fanout_lane_continuity(
    routes: list[RoutedPath],
    graph,  # noqa: ANN001 - MetroGraph (avoid import cycle)
) -> list[FanoutLaneDiscontinuity]:
    """Return same-line horizontal fan-out handoffs that change lane."""
    fanouts = fanout_junctions(graph)
    upstream, downstream = _fanout_route_maps(routes, fanouts, graph)
    discontinuities: list[FanoutLaneDiscontinuity] = []
    for key, up in upstream.items():
        down = downstream.get(key)
        if down is None or len(up.points) < 2 or len(down.points) < 2:
            continue
        up_start, up_end = up.points[-2:]
        down_start, down_end = down.points[:2]
        if (
            abs(up_start[1] - up_end[1]) <= COORD_TOLERANCE
            and abs(down_start[1] - down_end[1]) <= COORD_TOLERANCE
            and (up_end[0] - up_start[0]) * (down_end[0] - down_start[0]) > 0.0
            and abs(up_end[0] - down_start[0]) <= COORD_TOLERANCE
            and abs(up_end[1] - down_start[1]) > COORD_TOLERANCE
        ):
            discontinuities.append(
                FanoutLaneDiscontinuity(key[0], key[1], up_end, down_start)
            )
    return discontinuities


# Minimum effective radius an orthogonal inter-section turn must reach unless it
# deliberately asked for a tighter arc.  Below this, a horizontal-to-vertical
# turn reads as a hard corner rather than a formed curve.
_ORTHOGONAL_TURN_FLOOR = 3.0
_ORTHOGONAL_TURN_TOL = SAME_COORD_TOLERANCE


@dataclass(frozen=True)
class StarvedTurnViolation:
    """An inter-section orthogonal turn starved below a formed curve.

    A horizontal-to-vertical turn whose effective (segment-budget-clamped)
    radius falls below both the floor and the radius its route requested: the
    run into the corner was shorter than a curve radius, so it draws as a hard
    90 instead of a rounded arc.  ``requested`` is the handler's desired radius
    at the corner and ``effective`` is what the adjacent segment budget allowed.
    """

    source: str
    target: str
    line_id: str
    corner: tuple[float, float]
    effective: float
    requested: float

    def message(self) -> str:
        return (
            f"edge {self.source!r}->{self.target!r} line {self.line_id!r}: "
            f"orthogonal turn at ({self.corner[0]:.0f}, {self.corner[1]:.0f}) "
            f"rounds to radius {self.effective:.1f} (requested {self.requested:.1f}); "
            f"the run into the turn is shorter than a curve radius, so it draws "
            f"as a hard corner -- give the descent/turn a full curve radius of "
            f"runway clear of the section it leaves"
        )


def check_orthogonal_turns_form_curves(
    graph: MetroGraph,
    routes: list[RoutedPath],
) -> list[StarvedTurnViolation]:
    """Flag inter-section orthogonal turns starved below a formed curve.

    Every direction change an inter-section route makes between a horizontal run
    and a vertical one must round to a real arc.  When the run into the turn is
    shorter than a curve radius (a descent channel crammed against the section it
    leaves), :func:`resolve_curve_radii` clamps the corner toward zero and it
    draws as a hard 90.  A corner is a violation when its effective radius falls
    below both the floor and the radius the handler asked for; a deliberately
    tight concentric inner arc (one that requested a radius below the floor) is
    left alone, since it curves as designed.
    """
    violations: list[StarvedTurnViolation] = []
    for rp in routes:
        if not rp.is_inter_section:
            continue
        pts = rp.points
        if len(pts) < 3:
            continue
        effective = _resolved_corner_radii(rp, pts)
        desired = rp.curve_radii
        for k, eff in enumerate(effective):
            i = k + 1
            prev, curr, nxt = pts[i - 1], pts[i], pts[i + 1]
            if not is_orthogonal_turn(prev, curr, nxt):
                continue
            requested = (
                desired[k]
                if desired and k < len(desired) and desired[k] is not None
                else active_curve_radius()
            )
            floor = min(_ORTHOGONAL_TURN_FLOOR, requested)
            if eff < floor - _ORTHOGONAL_TURN_TOL:
                violations.append(
                    StarvedTurnViolation(
                        source=rp.edge.source,
                        target=rp.edge.target,
                        line_id=rp.line_id,
                        corner=curr,
                        effective=eff,
                        requested=requested,
                    )
                )
    return violations


@dataclass(frozen=True)
class PlannedFanLandingRadiusViolation:
    """A planned fan axis leaves room for a normal landing but requests less."""

    source: str
    target: str
    line_id: str
    corner: tuple[float, float]
    requested: float
    effective: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"planned fan {self.source!r}->{self.target!r} line {self.line_id!r}: "
            f"landing corner at ({self.corner[0]:.0f}, {self.corner[1]:.0f}) "
            f"requests radius {self.requested:.1f} and resolves to "
            f"{self.effective:.1f}, despite having runway for the standard "
            f"{active_curve_radius():.1f}px curve"
        )


def check_planned_fan_landing_radius(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[PlannedFanLandingRadiusViolation]:
    """Return shifted multi-line fan axes that compress an unblocked landing."""
    from nf_metro.layout.routing.corners import (
        resolve_curve_radii,
        resolve_curve_radius_at,
    )

    by_plan: defaultdict[str, list[RoutedPath]] = defaultdict(list)
    for route in routes:
        if (
            route.exit_turn_plan_id is not None
            and route.exit_turn_axis_id is not None
            and route.exit_turn_segment_rank is not None
            and route.edge.source in graph.junction_ids
        ):
            by_plan[route.exit_turn_plan_id].append(route)

    violations: list[PlannedFanLandingRadiusViolation] = []
    for members in by_plan.values():
        if len({route.line_id for route in members}) < 2:
            continue
        for route in members:
            rank = route.exit_turn_segment_rank
            assert rank is not None
            points = apply_route_offsets(route, offsets)
            landing_radius_index = rank
            landing_point_index = landing_radius_index + 1
            if landing_point_index + 1 >= len(points) or not is_orthogonal_turn(
                points[landing_point_index - 1],
                points[landing_point_index],
                points[landing_point_index + 1],
            ):
                continue
            desired = list(
                route.curve_radii
                or [active_curve_radius() for _ in range(max(0, len(points) - 2))]
            )
            if landing_radius_index >= len(desired):
                continue
            requested = desired[landing_radius_index]
            desired[landing_radius_index] = active_curve_radius()
            available = resolve_curve_radius_at(
                points,
                desired,
                landing_radius_index,
            )
            if available < active_curve_radius() - _ORTHOGONAL_TURN_TOL:
                continue
            effective = resolve_curve_radii(points, route.curve_radii)[
                landing_radius_index
            ]
            if (
                requested >= active_curve_radius() - _ORTHOGONAL_TURN_TOL
                and effective >= active_curve_radius() - _ORTHOGONAL_TURN_TOL
            ):
                continue
            violations.append(
                PlannedFanLandingRadiusViolation(
                    route.edge.source,
                    route.edge.target,
                    route.line_id,
                    points[landing_point_index],
                    requested,
                    effective,
                )
            )
    return violations


# ---------------------------------------------------------------------------
# Merge-port approach-side slot allocation
# ---------------------------------------------------------------------------

# Feeders sharing a port's row land within a few px of its base Y once
# per-line offsets are applied; a perpendicular feeder arrives from a
# different section row, a whole section-height away.  10px cleanly
# separates the two without tripping on multi-line bundle spread.
_MERGE_APPROACH_Y_TOL = 10.0


@dataclass(frozen=True)
class MergePortApproachViolation:
    """A line slotted on the wrong side of a multi-feeder merge port.

    At an LR/RL entry port fed by more than one exit port, a line that
    arrives perpendicular to the bundle (rising from a section below or
    descending from one above, with no horizontal co-travel in the
    port's row) must take the bundle slot nearest its approach side: the
    bottom slot when rising from below, the top slot when descending
    from above.  Otherwise its perpendicular riser crosses over the
    lines that arrive horizontally.  ``offset`` is the offending line's
    Y offset at the port; ``bound`` is the horizontal-co-traveller
    offset it violates.
    """

    port_id: str
    line_id: str
    approach: str  # "below" or "above"
    offset: float
    bound: float

    def message(self) -> str:
        slot = "bottom" if self.approach == "below" else "top"
        return (
            f"merge port {self.port_id!r} line {self.line_id!r}: arrives "
            f"from {self.approach} but sits at offset {self.offset:.1f}, on the wrong "
            f"side of horizontal co-travellers (bound {self.bound:.1f}); "
            f"a perpendicular re-joining line must take the {slot} slot to "
            f"avoid crossing the bundle"
        )


def _immediate_feeder(graph, port_id: str, line_id: str):  # noqa: ANN001, ANN202
    """Return ``(source_station, is_junction)`` feeding ``line_id`` in.

    Uses the IMMEDIATE edge source - it does not walk back through a
    junction.  Whether the source is a fan/merge junction matters: only
    a line fed by a direct exit port at a different row is a clean
    inter-section edge the router L-shapes into the port with a riser at
    the boundary (a true perpendicular join).  A junction-fed line may
    drop to the port's row far upstream and co-travel horizontally, so
    its junction's Y does not describe how it approaches the port.
    """
    for edge in graph.edges_to(port_id):
        if edge.line_id != line_id:
            continue
        src = graph.station_for_edge_source(edge)
        return src, edge.source in graph.junctions
    return None, False


def bypass_horizontal_targets(
    graph,  # noqa: ANN001 - MetroGraph (avoid import cycle)
    port_id: str,
) -> dict[str, Station]:
    """Return mapping from line_id to first internal target for bypass lines.

    A bypass line co-travels horizontally to an entry port (its feeder is a
    junction at the port's own Y) but its first downstream station inside the
    section sits at a different Y.
    """
    port_st = graph.stations.get(port_id)
    if port_st is None:
        return {}
    outgoing = {e.line_id: e for e in graph.edges_from(port_id)}
    result: dict[str, Station] = {}
    for lid in graph.station_lines(port_id):
        src, is_junction = _immediate_feeder(graph, port_id, lid)
        if src is None or not is_junction:
            continue
        if abs(src.y - port_st.y) > _MERGE_APPROACH_Y_TOL:
            continue
        edge = outgoing.get(lid)
        if edge is None:
            continue
        tgt = graph.station_for_edge_target(edge)
        if tgt.is_port:
            continue
        if abs(tgt.y - port_st.y) > COORD_TOLERANCE_FINE:
            result[lid] = tgt
    return result


def classify_merge_port_feeders(
    graph,  # noqa: ANN001 - MetroGraph (avoid import cycle)
    port_id: str,
) -> tuple[list[str], list[str], list[str]] | None:
    """Classify a merge port's feeder lines by approach side.

    Returns ``(horizontal, below, above)`` line-id lists for an LR/RL
    entry port fed by at least two distinct feeders, with at least one
    horizontal co-traveller and at least one perpendicular feeder.  A
    line is horizontal when its immediate feeder sits in the port's own
    row; it is ``below`` / ``above`` only when fed by a direct exit port
    (not a junction) a row below / above the port - the clean
    inter-section edge that arrives perpendicular at the boundary.  A
    line dropped into the row by an upstream fan/merge junction
    co-travels horizontally and is not a perpendicular joiner, so it is
    left unclassified.  Bypass horizontal lines (junction-derived,
    same-Y feeder, but heading to a deeper station) are excluded from
    the horizontal list so they do not inflate ``max_horiz`` and push
    perpendicular lines into unnecessary outer slots.  Returns ``None``
    when the port is not such a reconvergence merge - i.e. when there
    is no approach-side decision to make.
    """
    port_obj = graph.ports.get(port_id)
    if port_obj is None or not port_obj.is_entry:
        return None
    if port_obj.side not in (PortSide.LEFT, PortSide.RIGHT):
        return None
    port_st = graph.stations.get(port_id)
    if port_st is None:
        return None

    bypass_lids = set(bypass_horizontal_targets(graph, port_id))
    distinct_sources: set[int] = set()
    horizontal: list[str] = []
    below: list[str] = []
    above: list[str] = []
    for lid in graph.station_lines(port_id):
        src, is_junction = _immediate_feeder(graph, port_id, lid)
        if src is None:
            continue
        distinct_sources.add(id(src))
        if lid in bypass_lids:
            continue
        dy = src.y - port_st.y
        if abs(dy) <= _MERGE_APPROACH_Y_TOL:
            horizontal.append(lid)
        elif is_junction:
            continue
        elif dy > 0:
            below.append(lid)
        else:
            above.append(lid)
    if len(distinct_sources) < 2:
        return None
    if not horizontal or not (below or above):
        return None
    return horizontal, below, above


def _feeding_exits(graph: MetroGraph, port_id: str, line_id: str) -> set[str]:
    """The exit ports *line_id* reaches *port_id* from, through junctions."""
    found: set[str] = set()
    seen: set[str] = set()
    stack = [port_id]
    while stack:
        node = stack.pop()
        for edge in graph.edges_to(node):
            if edge.line_id != line_id or edge.source in seen:
                continue
            seen.add(edge.source)
            if edge.source in graph.junction_ids:
                stack.append(edge.source)
            elif edge.source in graph.ports and not graph.ports[edge.source].is_entry:
                found.add(edge.source)
    return found


def check_merge_port_approach_side(
    graph,  # noqa: ANN001 - MetroGraph (avoid import cycle)
    offsets: dict[tuple[str, str], float],
) -> list[MergePortApproachViolation]:
    """Return merge ports where a perpendicular feeder is mis-slotted.

    For every reconvergence merge port (see
    :func:`classify_merge_port_feeders`), a line rising from below must
    sit at or below every horizontal co-traveller, and a line descending
    from above must sit at or above every horizontal co-traveller.  A
    co-traveller leaving one exit port in the joiner's bundle bounds nothing:
    the two keep that exit's order across the seam.
    """
    violations: list[MergePortApproachViolation] = []
    for port_id in graph.ports:
        classified = classify_merge_port_feeders(graph, port_id)
        if classified is None:
            continue
        horizontal, below, above = classified
        exits = {
            lid: _feeding_exits(graph, port_id, lid)
            for lid in {*horizontal, *below, *above}
        }

        def bounds(joiner: str) -> list[float]:
            return [
                offsets.get((port_id, lid), 0.0)
                for lid in horizontal
                if not exits[lid] & exits[joiner]
            ]

        for lid in below:
            bound = bounds(lid)
            if not bound:
                continue
            max_horiz = max(bound)
            off = offsets.get((port_id, lid), 0.0)
            if off < max_horiz - COORD_TOLERANCE_FINE:
                violations.append(
                    MergePortApproachViolation(
                        port_id=port_id,
                        line_id=lid,
                        approach="below",
                        offset=off,
                        bound=max_horiz,
                    )
                )
        for lid in above:
            bound = bounds(lid)
            if not bound:
                continue
            min_horiz = min(bound)
            off = offsets.get((port_id, lid), 0.0)
            if off > min_horiz + COORD_TOLERANCE_FINE:
                violations.append(
                    MergePortApproachViolation(
                        port_id=port_id,
                        line_id=lid,
                        approach="above",
                        offset=off,
                        bound=min_horiz,
                    )
                )
    return violations


@dataclass(frozen=True)
class FanPortBundleGapViolation:
    """A multi-line station's bundle inflated by a wider same-Y fan port.

    A station on a section trunk row shares its Y with a fan-in/fan-out port
    that aggregates more lines than the station carries.  Snapping the
    station's lines onto the port's spread slots pulls one line out of the
    station's own bundle, opening an empty interior lane so the marker draws
    wider than its line count.  ``levels`` are the station's distinct offset
    lanes; ``expected`` is the contiguous run they should form.
    """

    station_id: str
    port_id: str
    levels: tuple[float, ...]
    expected: tuple[float, ...]

    def message(self) -> str:
        return (
            f"station {self.station_id!r} borders wider fan port "
            f"{self.port_id!r} on its own row and its bundle lanes "
            f"{list(self.levels)} are not the contiguous run "
            f"{list(self.expected)}; an empty interior lane widens the marker"
        )


def fan_port_and_station(
    graph,  # noqa: ANN001 - MetroGraph (avoid import cycle)
    edge: Edge,
) -> tuple[str, str] | None:
    """Return ``(port_id, station_id)`` when *edge* joins a multi-line station
    to a strictly-wider fan port, else ``None``.

    A fan-in convergence or fan-out hub port aggregates more lines than the
    station it borders.  A station carrying two or more lines is the only one
    whose own bundle the port's spread slots can inflate; a single-line
    station stays contiguous at any offset, and an equal-or-narrower port has
    no spread to leak.  The same-Y / same-section context that decides whether
    the mismatch actually reaches the station's bundle is left to the caller.
    """
    src = graph.stations[edge.source]
    tgt = graph.stations[edge.target]
    if src.is_port == tgt.is_port:
        return None
    port_id, station_id = (
        (edge.source, edge.target) if src.is_port else (edge.target, edge.source)
    )
    n_station = len(graph.station_lines(station_id))
    if n_station <= 1 or len(graph.station_lines(port_id)) <= n_station:
        return None
    return port_id, station_id


def check_station_bundle_contiguous_at_fan_port(
    graph,  # noqa: ANN001 - MetroGraph (avoid import cycle)
    offsets: dict[tuple[str, str], float],
) -> list[FanPortBundleGapViolation]:
    """Return multi-line stations whose bundle a wider same-Y port inflated.

    For every multi-line station bordering a strictly-wider port at the same
    base Y (the trunk-row station of a fan-in convergence or fan-out hub), the
    station's distinct offset lanes must form one contiguous ``OFFSET_STEP``
    run.  The port's slot spread is owned by the lane plan and
    resolved into the station via a routing riser, so it must not leak into the
    station's own marker bundle.
    """
    step = graph_offset_step(graph)
    pairs = {
        pair
        for edge in graph.edges
        if (pair := fan_port_and_station(graph, edge)) is not None
    }
    violations: list[FanPortBundleGapViolation] = []
    for port_id, station_id in sorted(pairs):
        port_y = graph.stations[port_id].y
        station_y = graph.stations[station_id].y
        if abs(port_y - station_y) > SAME_Y_TOLERANCE:
            continue
        levels = distinct_offset_levels(
            offsets.get((station_id, lid), 0.0)
            for lid in graph.station_lines(station_id)
        )
        if max_interior_offset_gap(levels, step) is None:
            continue
        expected = [levels[0] + i * step for i in range(len(levels))]
        violations.append(
            FanPortBundleGapViolation(
                station_id=station_id,
                port_id=port_id,
                levels=tuple(round(v, 2) for v in levels),
                expected=tuple(round(v, 2) for v in expected),
            )
        )
    return violations


def check_convergence_shallow_feeder_concentric(
    graph,  # noqa: ANN001 - MetroGraph (avoid import cycle)
    offsets: dict[tuple[str, str], float],
) -> list[str]:
    """Shallow feeders at a climbing convergence must nest port-near the risers.

    At a LEFT entry where bypass feeders climb in from off the port row and a
    flat shallow feeder joins them at the port row (the fan-out-junction turn),
    the shallow feeder must take a port-near slot above the climbing risers.
    Slotted port-far it weaves across the turning bundle at the corner.  The same
    holds at any flow-side entry of an LR or RL section where same-row bypass
    lines join flat feeders (:func:`same_row_bypass_entry`): each bypass line
    must sit on the side of the flat band it arrives from, below it when it
    climbs in and above it when it comes down.  The lane plan's port orders
    (``build_lane_plan``) assign the slot.  A pair of lines the lane plan
    records crossing at the entry (:func:`entry_crossed_pairs`) is exempt.
    """
    from nf_metro.layout.routing.offsets import (
        _convergence_feeders,
        same_row_bypass_entry,
    )
    from nf_metro.layout.routing.reversal import detect_reversed_sections

    if graph.compact_offsets:
        return []
    reversed_sections = detect_reversed_sections(graph)
    messages: list[str] = []
    for port_id, port in graph.ports.items():
        if not port.is_entry:
            continue
        sec = graph.section_for_port(port)
        if not lanes_run_along_y(sec.direction) or (
            port.side is not flow_entry_side(sec.direction)
        ):
            continue
        feeders = (
            _convergence_feeders(graph, port_id)
            if port.side is PortSide.LEFT and port.section_id not in reversed_sections
            else None
        )
        descending: list[str] = []
        if feeders is not None:
            shallow = [lid for lid, _, is_bypass in feeders if not is_bypass]
            bypass = [lid for lid, _, is_bypass in feeders if is_bypass]
        else:
            entry = same_row_bypass_entry(graph, port_id)
            if entry is None:
                continue
            shallow, bypass = list(entry.flat), list(entry.rising)
            descending = list(entry.descending)
        if not shallow:
            continue
        lane = {lid: offsets.get((port_id, lid), 0.0) for lid in graph.lines}
        crossed = entry_crossed_pairs(graph, port_id)
        weaving = [
            (lane[s], lane[b])
            for s in shallow
            for b in bypass
            if lane[s] > lane[b] + COORD_TOLERANCE_FINE
            and frozenset((s, b)) not in crossed
        ]
        if weaving:
            max_shallow = max(s for s, _b in weaving)
            min_bypass = min(b for _s, b in weaving)
            messages.append(
                f"convergence entry {port_id!r}: shallow feeder sits at offset "
                f"{max_shallow:.1f}, port-far of the climbing risers (min "
                f"{min_bypass:.1f}); it weaves across the turning bundle "
                f"instead of nesting on top"
            )
        crossing = [
            (lane[s], lane[d])
            for s in shallow
            for d in descending
            if lane[d] > lane[s] - COORD_TOLERANCE_FINE
            and frozenset((s, d)) not in crossed
        ]
        if crossing:
            min_shallow = min(s for s, _d in crossing)
            max_descending = max(d for _s, d in crossing)
            messages.append(
                f"convergence entry {port_id!r}: a line coming down into the "
                f"port sits at offset {max_descending:.1f}, not above the "
                f"flat feeders (min {min_shallow:.1f}); it crosses them to "
                f"reach its lane"
            )
    return messages


@dataclass(frozen=True)
class MergePortOutgoingFlip:
    """A perpendicular line re-joined at a merge port that flips its slot on
    the outgoing run, crossing the trunk between the merge and its consumer.

    ``port_offset`` is the slot the line takes at the merge port; it flips to
    ``flipped_offset`` at ``at_station`` further along the merge row.
    """

    port_id: str
    line_id: str
    port_offset: float
    flipped_offset: float
    at_station: str

    def message(self) -> str:
        return (
            f"merge port {self.port_id!r} line {self.line_id!r}: takes slot "
            f"{self.port_offset:.1f} at the merge but flips to "
            f"{self.flipped_offset:.1f} at {self.at_station!r} on the same "
            "row, crossing the trunk on the outgoing run; a re-joined line "
            "must keep its slot to its consumer"
        )


def check_merge_port_outgoing_side_preserved(
    graph,  # noqa: ANN001 - MetroGraph (avoid import cycle)
    offsets: dict[tuple[str, str], float],
) -> list[MergePortOutgoingFlip]:
    """Return merge ports whose re-joined line flips slot on the outgoing run.

    A line re-slotted at a merge port (see
    :func:`classify_merge_port_feeders`) keeps that slot along the merge
    row down to its consumer; any same-row downstream station carrying it at
    a different offset is a crossover of the trunk.
    """
    violations: list[MergePortOutgoingFlip] = []
    for port_id in graph.ports:
        classified = classify_merge_port_feeders(graph, port_id)
        if classified is None:
            continue
        _horizontal, below, above = classified
        perp = list(below) + list(above)
        if not perp:
            continue
        row_y = graph.stations[port_id].y
        port_offs = {lid: offsets.get((port_id, lid), 0.0) for lid in perp}
        visited = {port_id}
        queue = deque([port_id])
        while queue:
            cur = queue.popleft()
            for edge in graph.edges_from(cur):
                tgt_id = edge.target
                if tgt_id in visited:
                    continue
                tgt = graph.stations[tgt_id]
                if abs(tgt.y - row_y) > SAME_Y_TOLERANCE:
                    continue
                visited.add(tgt_id)
                tgt_lines = graph.station_lines(tgt_id)
                for lid in perp:
                    if lid not in tgt_lines:
                        continue
                    off = offsets.get((tgt_id, lid), 0.0)
                    if abs(off - port_offs[lid]) > COORD_TOLERANCE_FINE:
                        violations.append(
                            MergePortOutgoingFlip(
                                port_id=port_id,
                                line_id=lid,
                                port_offset=port_offs[lid],
                                flipped_offset=off,
                                at_station=tgt_id,
                            )
                        )
                queue.append(tgt_id)
    return violations


# ---------------------------------------------------------------------------
# Exit port preserves the single entry bundle's order
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExitBundleOrderViolation:
    """An LR/RL exit port whose bundle disagrees with the single entry
    bundle feeding the section, kinking a straight-through line.

    ``entry_order`` / ``exit_order`` are the shared lines sorted by their
    per-line offset at each port. ``gap`` is set instead of ``exit_order``
    when the shared lines keep the entry's relative order but the exit port
    reserves an offset slot for a line that terminates inside the section
    without reaching this port.
    """

    section_id: str
    entry_port: str
    exit_port: str
    entry_order: tuple[str, ...]
    exit_order: tuple[str, ...] | None = None
    gap: float | None = None

    def __post_init__(self) -> None:
        if (self.exit_order is None) == (self.gap is None):
            raise ValueError("exactly one of exit_order or gap must be set")

    def message(self) -> str:
        if self.gap is not None:
            return (
                f"section {self.section_id!r}: exit port {self.exit_port!r} "
                f"leaves a {self.gap:.1f}px gap in its bundle inherited from "
                f"entry {self.entry_port!r} (order {self.entry_order}); a "
                "line that terminates inside the section reserves a slot at "
                "the exit it never reaches"
            )
        return (
            f"section {self.section_id!r}: exit port {self.exit_port!r} "
            f"re-orders the bundle from its single entry {self.entry_port!r} "
            f"(entry order {self.entry_order} != exit order {self.exit_order}); "
            "a straight-through line is pushed off its incoming slot"
        )


def _lines_reaching_exit(
    graph,  # noqa: ANN001 - MetroGraph (avoid import cycle)
    reference_id: str,
    exit_port_id: str,
    lines: set[str],
) -> set[str]:
    """The lines whose run carries on from *reference_id* to *exit_port_id*.

    An inherited slot binds a stroke that travels the section end to end.  A
    line whose run stops inside the section and whose name reappears on a
    separate run leaving it shares the name only: no stroke spans the section
    for the exit slot to keep, so the two ends are free to differ.
    """
    return {
        line_id
        for line_id in lines
        if exit_port_id in graph.line_reach(line_id, (reference_id,))
    }


def _entry_order_reference(
    graph,  # noqa: ANN001 - MetroGraph (avoid import cycle)
    entry_id: str,
) -> str:
    """The station holding the lane order an exit port must inherit.

    A flow-aligned (LEFT/RIGHT) entry stores the run's own lane order, so it is
    its own reference.  A perpendicular (TOP/BOTTOM) entry stores a lateral on
    the crossing axis instead -- the per-line drop column -- which the entry
    corner transposes into the trunk, so the order to inherit is the one at the
    station the drop turns into.
    """
    if graph.ports[entry_id].side in (PortSide.LEFT, PortSide.RIGHT):
        return entry_id
    consumer = perp_entry_consumer(graph, entry_id)
    return consumer.id if consumer is not None else entry_id


def _leaves_the_row(
    graph: MetroGraph,
    reference_id: str,
    exit_port_id: str,
    line_id: str,
) -> bool:
    """Whether *line_id* reaches a station off *reference_id*'s lane-axis
    coordinate inside the exit's section on its way to *exit_port_id*."""
    section_id = graph.ports[exit_port_id].section_id
    lateral = "y" if lanes_run_along_y(graph.sections[section_id].direction) else "x"
    level = getattr(graph.stations[reference_id], lateral)
    seen = {reference_id}
    stack = [reference_id]
    while stack:
        node = stack.pop()
        for edge in graph.edges_from(node):
            target = edge.target
            if edge.line_id != line_id or target in seen or target == exit_port_id:
                continue
            station = graph.stations[target]
            if station.section_id != section_id:
                continue
            seen.add(target)
            if not station.is_port and abs(getattr(station, lateral) - level) > (
                COORD_TOLERANCE
            ):
                return True
            stack.append(target)
    return False


def _reversals_all_leave_the_row(
    graph: MetroGraph,
    reference_id: str,
    exit_port_id: str,
    entry_order: tuple[str, ...],
    exit_order: tuple[str, ...],
) -> bool:
    """Whether every pair *exit_order* reverses from *entry_order* is two
    lines that both leave the entry's row inside the section."""
    rank = {lid: i for i, lid in enumerate(exit_order)}
    leaves = {
        lid: _leaves_the_row(graph, reference_id, exit_port_id, lid)
        for lid in entry_order
    }
    return all(
        leaves[a] and leaves[b]
        for i, a in enumerate(entry_order)
        for b in entry_order[i + 1 :]
        if rank[a] > rank[b]
    )


def check_exit_inherits_entry_bundle_order(
    graph,  # noqa: ANN001 - MetroGraph (avoid import cycle)
    offsets: dict[tuple[str, str], float],
) -> list[ExitBundleOrderViolation]:
    """Return LR/RL exit ports that re-order or gap a single incoming bundle.

    When a left/right section has exactly one entry port whose lines are a
    superset of an exit port's lines, that entry bundle establishes the
    order; the exit port must keep the shared lines in the same relative
    vertical order, on contiguous offset slots, so a line travelling
    straight through keeps its slot and no slot is left reserved for a line
    that terminates inside the section without reaching this port. TB
    sections are exempt: their exit reverses offsets for concentric arcs.

    Only the lines whose run reaches the exit from the entry are held to that
    order (:func:`_lines_reaching_exit`); a name shared by two disjoint runs
    inside the section has no stroke spanning it to keep on one slot.

    The order an exit inherits comes from :func:`_entry_order_reference`, which
    for a perpendicular entry is the trunk rather than the port itself.

    Two lines that both leave the entry's row inside the section part there
    and take their own order, which the plan rejoins them in: their pair is
    not held to the entry's order.  A line running level through the section
    keeps its order against every other line.
    """

    def _order(port_id: str, lines: set[str]) -> tuple[str, ...]:
        return tuple(
            sorted(lines, key=lambda lid: (offsets.get((port_id, lid), 0.0), lid))
        )

    violations: list[ExitBundleOrderViolation] = []
    for port_id, port in graph.ports.items():
        if port.is_entry or port.side not in (PortSide.LEFT, PortSide.RIGHT):
            continue
        section = graph.section_for_port(port)
        if section.direction not in ("LR", "RL"):
            continue
        entry_ports = list(section.entry_ports)
        if len(entry_ports) != 1:
            continue
        entry_id = entry_ports[0]
        reference_id = _entry_order_reference(graph, entry_id)
        exit_lines = set(graph.station_lines(port_id))
        if len(exit_lines) < 2 or not exit_lines.issubset(
            graph.station_lines(reference_id)
        ):
            continue
        if partial_flat_continuation_lines(graph, port_id, exit_lines):
            continue
        through_lines = _lines_reaching_exit(graph, reference_id, port_id, exit_lines)
        through_entry_order = _order(reference_id, through_lines)
        through_exit_order = _order(port_id, through_lines)
        if through_entry_order != through_exit_order:
            if _reversals_all_leave_the_row(
                graph, reference_id, port_id, through_entry_order, through_exit_order
            ):
                continue
            violations.append(
                ExitBundleOrderViolation(
                    section_id=section.id,
                    entry_port=entry_id,
                    exit_port=port_id,
                    entry_order=through_entry_order,
                    exit_order=through_exit_order,
                )
            )
            continue
        levels = distinct_offset_levels(
            offsets.get((port_id, lid), 0.0) for lid in exit_lines
        )
        gap = max_interior_offset_gap(levels, graph_offset_step(graph))
        if gap is not None:
            violations.append(
                ExitBundleOrderViolation(
                    section_id=section.id,
                    entry_port=entry_id,
                    exit_port=port_id,
                    entry_order=_order(reference_id, exit_lines),
                    gap=gap,
                )
            )
    return violations


# ---------------------------------------------------------------------------
# Partial-line fan-branch offset gaps
# ---------------------------------------------------------------------------


def distinct_offset_levels(values: Iterable[float]) -> list[float]:
    """Return ascending offset levels, merging values within tolerance.

    Coincident lines (offsets within ``COORD_TOLERANCE_FINE``) collapse
    to a single level so they are treated as one occupied slot.
    """
    levels: list[float] = []
    for v in sorted(values):
        if not levels or v - levels[-1] > COORD_TOLERANCE_FINE:
            levels.append(v)
    return levels


def max_interior_offset_gap(
    levels: Sequence[float], offset_step: float = OFFSET_STEP
) -> float | None:
    """Return the widest gap between adjacent *levels* over one bundle slot.

    Distinct occupied levels are expected one ``offset_step`` apart; a wider
    gap means a slot is reserved for a line that carries no station there
    (e.g. one absent from a partial branch, or terminating before a shared
    exit port). Returns ``None`` when every gap is at most one slot wide.
    """
    gaps = [
        levels[i + 1] - levels[i]
        for i in range(len(levels) - 1)
        if levels[i + 1] - levels[i] > offset_step + COORD_TOLERANCE_FINE
    ]
    return max(gaps) if gaps else None


def is_independent_fan_branch(graph: MetroGraph, station_id: str) -> bool:
    """Return whether a station is an independent fan branch.

    Such a station carries two or more lines that all arrive from a
    fan-out and leave to a fan-in at other rows: it has no edge to a
    same-section neighbour on its own base Y, so no straight horizontal
    through-track runs through its marker.  Re-compacting its present
    lines onto consecutive offset slots therefore cannot bend a shared
    track - the only connections are the fan-out / fan-in curves, which
    bend regardless.

    A station with a same-Y same-section neighbour (a port, a hidden
    pass-through, or another station) is excluded: its lines genuinely
    run straight across that neighbour and must keep their bundle slots.
    """
    st = graph.stations.get(station_id)
    if st is None or st.is_port or st.is_hidden or st.section_id is None:
        return False
    if station_id in graph.junctions:
        return False
    if len(graph.station_lines(station_id)) < 2:
        return False
    neighbours = [e.target for e in graph.edges_from(station_id)]
    neighbours += [e.source for e in graph.edges_to(station_id)]
    for other_id in neighbours:
        other = graph.stations.get(other_id)
        if other is None or other.section_id != st.section_id:
            continue
        if abs(other.y - st.y) <= SAME_Y_TOLERANCE:
            return False
    return True


@dataclass(frozen=True)
class PartialBranchGapViolation:
    """An independent fan branch whose present lines reserve an absent
    line's offset slot, leaving a gap in its marker.

    ``offsets`` is the sorted ``(line_id, offset)`` tuple of the lines
    the station actually carries; the gap is the missing slot between
    two of them.
    """

    station_id: str
    offsets: tuple[tuple[str, float], ...]

    def message(self) -> str:
        slots = ", ".join(f"{lid}={off:.1f}" for lid, off in self.offsets)
        return (
            f"station {self.station_id!r} is an independent fan branch but "
            f"its lines reserve an absent-line slot ({slots}); present lines "
            f"must occupy consecutive offset slots with no gap"
        )


@dataclass(frozen=True)
class CollinearOverlapViolation:
    """Two distinct-line inter-section segments drawn on top of each other.

    ``axis`` is ``"V"`` or ``"H"``; ``coord`` is the shared channel
    position (X for vertical, Y for horizontal); ``span`` is the
    overlapping length along the axis.
    """

    line_a: str
    line_b: str
    edge_a: tuple[str, str]
    edge_b: tuple[str, str]
    axis: str
    coord: float
    span: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"collinear overlay: line {self.line_a!r} "
            f"({self.edge_a[0]}->{self.edge_a[1]}) and line {self.line_b!r} "
            f"({self.edge_b[0]}->{self.edge_b[1]}) coincide on the {self.axis} "
            f"channel at {self.coord:.1f} over {self.span:.1f}px"
        )


@dataclass(frozen=True)
class DiagonalOverlapViolation:
    """Two distinct-line diagonal segments running on top of each other.

    The axis-aligned :class:`CollinearOverlapViolation` cannot see this: a
    fixed-axis (Y for LR, baked-X for TB) per-line offset gives a perpendicular
    separation of only ``OFFSET_STEP * sin(theta)`` on a diagonal, which
    collapses toward zero as the diagonal nears the offset axis.  ``perp_sep`` is
    the measured perpendicular gap between the two co-running diagonals;
    ``span`` is the overlapping length along the shared direction.
    """

    line_a: str
    line_b: str
    edge_a: tuple[str, str]
    edge_b: tuple[str, str]
    perp_sep: float
    span: float
    min_sep: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"diagonal overlay: line {self.line_a!r} "
            f"({self.edge_a[0]}->{self.edge_a[1]}) and line {self.line_b!r} "
            f"({self.edge_b[0]}->{self.edge_b[1]}) run {self.perp_sep:.2f}px apart "
            f"on a shared diagonal over {self.span:.1f}px "
            f"(need >= {self.min_sep:.1f}px)"
        )


_COLLINEAR_LATERAL_TOL = COORD_TOLERANCE
_COLLINEAR_MIN_VISIBLE_SPAN = 20.0


def _collinear_min_span() -> float:
    """Overlap along a shared channel that two distinct lines may brush through.

    Each end of an overlapping run is where a line turns onto or off it, and
    each turn takes a curve radius of the run, so what a viewer sees stacked is
    the span less two radii.  The threshold holds that visible length at
    ``_COLLINEAR_MIN_VISIBLE_SPAN``; a radius below the base keeps the base
    radius's 40px.
    """
    return max(40.0, _COLLINEAR_MIN_VISIBLE_SPAN + 2 * active_curve_radius())


# A diagonal bundle's lines must keep a true perpendicular separation, not a
# fixed-axis one whose perpendicular component degrades to zero as the diagonal
# nears the offset axis.  Flag any distinct-line pair that runs closer than this
# along a shared diagonal: half an OFFSET_STEP is the point at which ~3-4px
# strokes visibly fuse into one fat line.
_DIAGONAL_MIN_PERP_SEP = OFFSET_STEP * 0.5
_DIAGONAL_SLOPE_TOL = 0.12  # radians (~7 degrees); near-parallel diagonals


def _axis_aligned(
    p1: tuple[float, float], p2: tuple[float, float]
) -> tuple[str | None, float]:
    """Classify a segment as vertical/horizontal and return its channel coord."""
    (x1, y1), (x2, y2) = p1, p2
    if abs(x1 - x2) < COORD_TOLERANCE_FINE and abs(y1 - y2) > _COLLINEAR_LATERAL_TOL:
        return "V", (x1 + x2) * 0.5
    if abs(y1 - y2) < COORD_TOLERANCE_FINE and abs(x1 - x2) > _COLLINEAR_LATERAL_TOL:
        return "H", (y1 + y2) * 0.5
    return None, 0.0


def _collinear_overlay_violations(
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
    endpoint_xy: dict[str, tuple[float, float]],
    *,
    inter_section: bool,
) -> list[CollinearOverlapViolation]:
    """Pairs of distinct-line axis-aligned segments drawn exactly on top.

    Shared core of the inter- and intra-section collinear-overlay checks.
    Scans the ``is_inter_section == inter_section`` routes, builds their
    final offset-applied axis-aligned segments, and flags any
    different-line pair whose channel coordinate coincides within
    ``_COLLINEAR_LATERAL_TOL`` and whose overlap along the axis exceeds
    :func:`_collinear_min_span`.  Overlaps that merely converge onto a shared
    endpoint in ``endpoint_xy`` (a port for inter-section routes, any
    station for intra-section routes) are excused.
    """
    segs: list[tuple[str, tuple[str, str], str, float, float, float]] = []
    for rp in routes:
        if rp.is_inter_section != inter_section:
            continue
        pts = apply_route_offsets(rp, offsets)
        edge = (rp.edge.source, rp.edge.target)
        for p1, p2 in zip(pts, pts[1:]):
            axis, coord = _axis_aligned(p1, p2)
            if axis is None:
                continue
            if axis == "V":
                lo, hi = sorted((p1[1], p2[1]))
            else:
                lo, hi = sorted((p1[0], p2[0]))
            segs.append((rp.line_id, edge, axis, coord, lo, hi))

    violations: list[CollinearOverlapViolation] = []
    for i in range(len(segs)):
        la, ea, ax_a, c_a, lo_a, hi_a = segs[i]
        for j in range(i + 1, len(segs)):
            lb, eb, ax_b, c_b, lo_b, hi_b = segs[j]
            if la == lb or ax_a != ax_b:
                continue
            if abs(c_a - c_b) > _COLLINEAR_LATERAL_TOL:
                continue
            olo, ohi = max(lo_a, lo_b), min(hi_a, hi_b)
            span = ohi - olo
            if span <= _collinear_min_span():
                continue
            if _converges_at_shared_port(endpoint_xy, ea, eb, ax_a, c_a, olo, ohi):
                continue
            violations.append(
                CollinearOverlapViolation(
                    line_a=la,
                    line_b=lb,
                    edge_a=ea,
                    edge_b=eb,
                    axis=ax_a,
                    coord=c_a,
                    span=span,
                )
            )
    return violations


def _inter_section_collinear(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[CollinearOverlapViolation]:
    """Distinct-line inter-section segments drawn exactly on top.

    Two co-travelling lines that share a bundle must occupy distinct
    parallel slots (at least ``OFFSET_STEP`` apart laterally).  When a
    bundling/offset defect collapses them to the same channel they
    render as one stroke obscuring the other.  This scan looks at the
    final, offset-applied geometry: it flags pairs of DIFFERENT-line
    axis-aligned inter-section segments whose channel coordinate
    coincides within ``_COLLINEAR_LATERAL_TOL`` and whose overlap along
    the axis exceeds :func:`_collinear_min_span`.

    Legitimate cases are excluded: lines converging onto a shared
    endpoint port (an unavoidable single approach), tight parallel
    bundles (>= one ``OFFSET_STEP`` apart never coincide), and short
    trunk-level lead-ins below the min span.
    """
    port_xy = {
        pid: (graph.stations[pid].x, graph.stations[pid].y)
        for pid in graph.ports
        if pid in graph.stations
    }
    return _collinear_overlay_violations(routes, offsets, port_xy, inter_section=True)


def _intra_section_collinear(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[CollinearOverlapViolation]:
    """Distinct-line *intra-section* segments drawn exactly on top.

    The intra-section counterpart to :func:`_inter_section_collinear`
    (which only scans ``is_inter_section`` routes).  Two distinct lines
    running inside one section must keep their parallel slots there too; a
    collapse hides one line behind another within the section body.
    Convergence onto a shared endpoint station (a real merge/fork node, not
    a boundary port) is excused, so genuine reconvergences are not flagged.
    """
    station_xy = {sid: (st.x, st.y) for sid, st in graph.stations.items()}
    # Edges internal to a rail-mode section legitimately run several
    # co-travelling lines on parallel rails; the rail router (not this
    # normal-pass geometry) renders them, so they are not an overlay defect.
    # Drop them before the overlay scan.
    if getattr(graph, "has_rail_sections", False):
        routes = [r for r in routes if not _edge_in_rail_section(graph, r.edge)]
    return _collinear_overlay_violations(
        routes, offsets, station_xy, inter_section=False
    )


def _edge_in_rail_section(graph: MetroGraph, edge: Edge) -> bool:
    """True when both endpoints of *edge* are real stations of one rail section."""
    src, tgt = graph.edge_endpoints(edge)
    if src.is_port or tgt.is_port:
        return False
    return (
        src.section_id is not None
        and src.section_id == tgt.section_id
        and graph.is_rail_section(src.section_id)
    )


def _converges_at_shared_port(
    port_xy: dict[str, tuple[float, float]],
    edge_a: tuple[str, str],
    edge_b: tuple[str, str],
    axis: str,
    coord: float,
    olo: float,
    ohi: float,
) -> bool:
    """True when the overlap is a brief convergence onto a shared port.

    Distinct lines may touch at a shared endpoint port (an unavoidable
    single point), but a long co-run alongside the port is a real overlay:
    the convergence must collapse to the port, not run parallel-on-top for
    a meaningful length.  Excuse the overlap only when it reaches the port
    marker AND extends no further than :func:`_collinear_min_span` from it.
    """
    tol = COORD_TOLERANCE + _COLLINEAR_LATERAL_TOL
    for pid in (set(edge_a) & set(edge_b)) & port_xy.keys():
        px, py = port_xy[pid]
        if axis == "V":
            anchor = py
            on_channel = abs(px - coord) <= tol
        else:
            anchor = px
            on_channel = abs(py - coord) <= tol
        if not on_channel or not (olo - tol <= anchor <= ohi + tol):
            continue
        # Distance the overlap reaches away from the port along the axis.
        reach = max(anchor - olo, ohi - anchor)
        if reach <= _collinear_min_span():
            return True
    return False


_Seg = tuple[tuple[float, float], tuple[float, float]]


def _diagonal_segments(
    rp: RoutedPath, offsets: dict[tuple[str, str], float]
) -> list[_Seg]:
    """Final-render diagonal segments of *rp* (both axes change appreciably)."""
    pts = apply_route_offsets(rp, offsets)
    out: list[_Seg] = []
    for p1, p2 in zip(pts, pts[1:]):
        if (
            abs(p1[0] - p2[0]) > _COLLINEAR_LATERAL_TOL
            and abs(p1[1] - p2[1]) > _COLLINEAR_LATERAL_TOL
        ):
            out.append((p1, p2))
    return out


def _diagonal_coincidence(seg_a: _Seg, seg_b: _Seg) -> tuple[float, float] | None:
    """Perpendicular gap and overlap span of two near-parallel diagonals.

    Returns ``None`` when the segments are not near-parallel, do not overlap
    when projected onto the shared direction, or cross (opposite-sign
    perpendicular offsets at the overlap ends) -- a crossing is a normal metro
    junction, not a parallel overlay.  Otherwise returns ``(perp_sep, span)``
    where ``perp_sep`` is the *widest* perpendicular gap across the overlap and
    ``span`` its projected length.

    Keying on the widest gap is what separates a true co-running bundle (close
    at both ends) from a fan diverging out of a shared hub (close at the hub end
    only): the diverging pair is wide at the far end, so it is not flagged even
    though it is near-parallel and shares an endpoint.
    """
    (ax1, ay1), (ax2, ay2) = seg_a
    (bx1, by1), (bx2, by2) = seg_b
    ang_a = math.atan2(ay2 - ay1, ax2 - ax1)
    ang_b = math.atan2(by2 - by1, bx2 - bx1)
    # Compare as undirected lines: a half-turn between the two travel
    # directions is the same orientation.
    d = abs(ang_a - ang_b) % math.pi
    d = min(d, math.pi - d)
    if d > _DIAGONAL_SLOPE_TOL:
        return None

    ux, uy = ax2 - ax1, ay2 - ay1
    length = math.hypot(ux, uy)
    if length < COORD_TOLERANCE:
        return None
    ux, uy = ux / length, uy / length
    nx, ny = -uy, ux  # unit normal of seg_a

    def project(px: float, py: float) -> float:
        return (px - ax1) * ux + (py - ay1) * uy

    def perp(px: float, py: float) -> float:
        return (px - ax1) * nx + (py - ay1) * ny

    tb_lo, tb_hi = project(bx1, by1), project(bx2, by2)
    pb_lo, pb_hi = perp(bx1, by1), perp(bx2, by2)
    olo, ohi = max(0.0, min(tb_lo, tb_hi)), min(length, max(tb_lo, tb_hi))
    span = ohi - olo
    if span <= _collinear_min_span():
        return None
    if abs(tb_hi - tb_lo) < COORD_TOLERANCE:
        return None

    # Perpendicular gap is linear in the projection parameter, so evaluate it at
    # the two ends of the overlap interval.  A sign flip between them is a
    # crossing (not a parallel overlay); otherwise the widest of the two is how
    # far the lines ever separate across the shared run.

    def perp_at(t: float) -> float:
        frac = (t - tb_lo) / (tb_hi - tb_lo)
        return pb_lo + frac * (pb_hi - pb_lo)

    g_lo, g_hi = perp_at(olo), perp_at(ohi)
    if g_lo * g_hi < -COORD_TOLERANCE_FINE:
        return None
    return max(abs(g_lo), abs(g_hi)), span


def _diagonal_collinear(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[DiagonalOverlapViolation]:
    """Distinct-line diagonal segments collapsed on top of each other.

    The diagonal counterpart to :func:`_inter_section_collinear` and
    :func:`_intra_section_collinear`, which only inspect
    axis-aligned segments.  A bundle's per-line offset is applied along a fixed
    axis, so on a diagonal the perpendicular separation shrinks to
    ``OFFSET_STEP * sin(theta)`` and the lines fuse into one stroke.  This flags
    any different-line pair whose diagonals run near-parallel, overlap by more
    than :func:`_collinear_min_span`, and stay closer than ``_DIAGONAL_MIN_PERP_SEP``
    apart without crossing.  Rail-section internal edges (rendered on explicit
    parallel rails) are excluded, matching the axis-aligned intra check.
    """
    skip_rail = getattr(graph, "has_rail_sections", False)
    diags: list[tuple[str, tuple[str, str], _Seg]] = []
    for rp in routes:
        if skip_rail and _edge_in_rail_section(graph, rp.edge):
            continue
        for seg in _diagonal_segments(rp, offsets):
            diags.append((rp.line_id, (rp.edge.source, rp.edge.target), seg))

    min_sep = graph_offset_step(graph) * 0.5
    violations: list[DiagonalOverlapViolation] = []
    for i in range(len(diags)):
        la, ea, sa = diags[i]
        for j in range(i + 1, len(diags)):
            lb, eb, sb = diags[j]
            if la == lb:
                continue
            result = _diagonal_coincidence(sa, sb)
            if result is None:
                continue
            perp_sep, span = result
            if perp_sep >= min_sep:
                continue
            violations.append(
                DiagonalOverlapViolation(
                    line_a=la,
                    line_b=lb,
                    edge_a=ea,
                    edge_b=eb,
                    perp_sep=perp_sep,
                    span=span,
                    min_sep=min_sep,
                )
            )
    return violations


CollinearScope = Literal["inter", "intra", "diagonal"]

_ALL_COLLINEAR_SCOPES: tuple[CollinearScope, ...] = ("inter", "intra", "diagonal")


def check_collinear_distinct_lines(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
    *,
    scopes: Collection[CollinearScope] = _ALL_COLLINEAR_SCOPES,
) -> list[CollinearOverlapViolation | DiagonalOverlapViolation]:
    """Return distinct lines drawn collinearly on top of one another.

    Two different lines that share a bundle must occupy distinct parallel
    slots; a bundling/offset defect that collapses them to one channel
    renders as a single stroke obscuring the other.  This is the single
    always-on overlay check, selectable by *scopes* over three cohesive
    scans of the final, offset-applied geometry:

    * ``"inter"`` -- inter-section axis-aligned segments whose channel
      coordinate coincides (ports converging on a shared endpoint,
      one-``OFFSET_STEP`` bundles, and short lead-ins are excused).
    * ``"intra"`` -- the intra-section counterpart (convergence onto a
      shared endpoint station is excused; rail-section internals run on
      explicit parallel rails and are dropped before the scan).
    * ``"diagonal"`` -- near-parallel diagonals fused within
      ``OFFSET_STEP * sin(theta)`` without crossing.

    The render chokepoint runs every scope; the strike-clearance probe in
    ``phases/spacing.py`` runs only the orthogonal pair, and the unit tests
    exercise each scope in isolation.
    """
    violations: list[CollinearOverlapViolation | DiagonalOverlapViolation] = []
    if "inter" in scopes:
        violations.extend(_inter_section_collinear(graph, routes, offsets))
    if "intra" in scopes:
        violations.extend(_intra_section_collinear(graph, routes, offsets))
    if "diagonal" in scopes:
        violations.extend(_diagonal_collinear(graph, routes, offsets))
    return violations


def check_partial_branch_offset_gaps(
    graph: MetroGraph,
    offsets: dict[tuple[str, str], float],
    *,
    offset_step: float = OFFSET_STEP,
) -> list[PartialBranchGapViolation]:
    """Return independent fan branches whose marker reserves an absent slot.

    Only meaningful under ``compact_offsets``: that mode promises to
    tighten bundle spacing, so a partial-line branch should sit on
    consecutive slots rather than reserve a gap for lines it does not
    carry.  A non-compact branch keeps a slot for any line a station of
    its own section rides, which is what holds a bundle's order steady
    across the section, so its interior gaps are deliberate and this
    check stays a no-op there.  The narrower non-compact rule -- no slot
    reserved for a line the section does not carry at all -- is settled
    by the lane plan's track lanes (``build_lane_plan``) rather than reported
    here.
    """
    if not graph.compact_offsets:
        return []
    violations: list[PartialBranchGapViolation] = []
    for sid in graph.stations:
        if not is_independent_fan_branch(graph, sid):
            continue
        sorted_offs = sorted(
            (offsets.get((sid, lid), 0.0), lid) for lid in graph.station_lines(sid)
        )
        levels = distinct_offset_levels(off for off, _ in sorted_offs)
        if max_interior_offset_gap(levels, offset_step) is not None:
            violations.append(
                PartialBranchGapViolation(
                    station_id=sid,
                    offsets=tuple((lid, off) for off, lid in sorted_offs),
                )
            )
    return violations


@dataclass(frozen=True)
class SameLineParallelRun:
    """Two same-line segments running parallel a few pixels apart over a span.

    The two segments share an endpoint - one source fans out to several
    targets, or several feeds converge on one port - yet travel their common
    stretch in adjacent channels instead of one merged trunk, so the single
    line renders as two parallel same-colour tracks.
    """

    line_id: str
    edge_a: tuple[str, str]
    edge_b: tuple[str, str]
    axis: str
    sep: float
    span: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"same-line parallel run: line {self.line_id!r} "
            f"({self.edge_a[0]}->{self.edge_a[1]}) and "
            f"({self.edge_b[0]}->{self.edge_b[1]}) run parallel on the "
            f"{self.axis} axis {self.sep:.1f}px apart over {self.span:.1f}px"
        )


def check_no_same_line_parallel_descents(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[SameLineParallelRun]:
    """Return same-line vertical descents that share an endpoint yet run parallel.

    A line that fans out from one source to several targets (or converges
    on one port from several feeds) must descend as a SINGLE trunk over the
    span its branches travel together, splitting only where each branch
    turns off.  When the branches instead occupy adjacent offset slots they
    render as two parallel same-colour tracks that read as two routes.

    Flags pairs of same-line vertical inter-section segments that share a
    source or target endpoint, sit more than ``_COLLINEAR_LATERAL_TOL`` but
    no more than ``EDGE_TO_BUNDLE_CLEARANCE`` apart (a merged trunk falls
    below the floor; genuinely-distant corridors above the ceiling), and
    overlap by more than :func:`_collinear_min_span`.
    """
    segs: list[tuple[str, tuple[str, str], float, float, float]] = []
    for rp in routes:
        if not rp.is_inter_section:
            continue
        pts = apply_route_offsets(rp, offsets)
        edge = (rp.edge.source, rp.edge.target)
        for p1, p2 in zip(pts, pts[1:]):
            axis, coord = _axis_aligned(p1, p2)
            if axis != "V":
                continue
            lo, hi = sorted((p1[1], p2[1]))
            segs.append((rp.line_id, edge, coord, lo, hi))

    violations: list[SameLineParallelRun] = []
    for i in range(len(segs)):
        la, ea, xa, lo_a, hi_a = segs[i]
        for j in range(i + 1, len(segs)):
            lb, eb, xb, lo_b, hi_b = segs[j]
            if la != lb:
                continue
            if ea[0] != eb[0] and ea[1] != eb[1]:
                continue
            sep = abs(xa - xb)
            if sep <= _COLLINEAR_LATERAL_TOL or sep > EDGE_TO_BUNDLE_CLEARANCE:
                continue
            olo, ohi = max(lo_a, lo_b), min(hi_a, hi_b)
            span = ohi - olo
            if span <= _collinear_min_span():
                continue
            violations.append(
                SameLineParallelRun(
                    line_id=la,
                    edge_a=ea,
                    edge_b=eb,
                    axis="V",
                    sep=sep,
                    span=span,
                )
            )
    return violations


@dataclass(frozen=True)
class FusedCotravellingLanes:
    """Two distinct lines drawn closer than one nesting step over a shared run.

    Co-travelling distinct lines nest one offset step apart, which leaves a
    hairline of background showing between their strokes.  A pair closer than
    that draws as a single two-tone stripe, so along the shared stretch one of
    the two lines is not there to read.
    """

    first_line: str
    second_line: str
    axis: str
    first_coord: float
    second_coord: float
    separation: float
    required: float
    span: tuple[float, float]
    route_system_ids: tuple[str, ...] = ()
    plan_ids: tuple[str, ...] = ()

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        ownership = ""
        if self.route_system_ids or self.plan_ids:
            systems = ", ".join(self.route_system_ids) or "unattributed"
            plans = ", ".join(self.plan_ids) or "unattributed"
            ownership = f"; route systems [{systems}], owning plans [{plans}]"
        return (
            f"fused co-travelling lines: {self.first_line!r} at "
            f"{self.axis}={self.first_coord:.2f} and {self.second_line!r} at "
            f"{self.axis}={self.second_coord:.2f} travel together "
            f"{self.separation:.2f}px apart, under the {self.required:.2f}px "
            f"nesting step, over the "
            f"{self.span[1] - self.span[0]:.1f}px they share from "
            f"{self.span[0]:.1f} to {self.span[1]:.1f}{ownership}"
        )


def _lane_owner_ids(
    lane: CorridorLane,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Route-system and exact plan IDs that freeze one corridor lane."""
    systems: dict[str, None] = {}
    plans: dict[str, None] = {}
    for run in lane.runs:
        route = run.route
        if route.route_system_id is not None:
            systems[route.route_system_id] = None
        if (
            convergence_owns_segment_boundary(route, run.idx)
            and route.convergence_plan_id is not None
        ):
            plans[route.convergence_plan_id] = None
        if (
            run.idx in route.route_system_owned_segment_ranks
            and route.member_geometry_plan_id is not None
        ):
            plans[route.member_geometry_plan_id] = None
        if route.fan_route_emitter is not None and route.fan_plan_id is not None:
            plans[str(route.fan_plan_id)] = None
        if (
            route.exit_turn_axis_id is not None
            and route.exit_turn_segment_rank == run.idx
            and route.exit_turn_plan_id is not None
        ):
            plans[route.exit_turn_plan_id] = None
    return tuple(systems), tuple(plans)


def check_no_fused_cotravelling_lines(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[FusedCotravellingLanes]:
    """Return co-travelling tracks of distinct lines drawn within one step.

    The distinct-line counterpart of
    :func:`check_no_same_line_parallel_descents`.
    A reservation band names the room a corridor is left, not the lane it takes
    inside it, so independently-placed corridors crossing one boundary can each
    be held in that one band and close on each other; the two then paint one
    stripe and hide a line.

    Scanned on the offset-applied polylines, which is what the renderer draws.
    Plan-owned tracks are reported with their route-system and plan attribution.
    Their coordinates cannot be repaired at this post-freeze chokepoint, so a
    violation identifies the pre-freeze owner that failed to seat them.
    """
    step = graph_offset_step(graph)
    lanes = corridor_lanes(
        run
        for rp in routes
        if rp.is_inter_section
        for run in corridor_runs(rp, apply_route_offsets(rp, offsets))
    )
    violations: list[FusedCotravellingLanes] = []
    for i, first in enumerate(lanes):
        for second in lanes[i + 1 :]:
            span = first.fused_span(second, step)
            if span is None:
                continue
            first_systems, first_plans = _lane_owner_ids(first)
            second_systems, second_plans = _lane_owner_ids(second)
            violations.append(
                FusedCotravellingLanes(
                    first_line=first.line_id,
                    second_line=second.line_id,
                    axis="X" if first.axis == 0 else "Y",
                    first_coord=first.coord,
                    second_coord=second.coord,
                    separation=abs(first.coord - second.coord),
                    required=step,
                    span=span,
                    route_system_ids=tuple(
                        dict.fromkeys((*first_systems, *second_systems))
                    ),
                    plan_ids=tuple(dict.fromkeys((*first_plans, *second_plans))),
                )
            )
    return violations


@dataclass(frozen=True)
class MergeFanoutPivotSplit:
    """A merge fan-out branch whose first corner drifts off the shared pivot.

    The branches of a merge fan-out leave one source together and should pivot
    through a single first corner before each turns off to its own merge.  This
    flags a branch whose first-corner X sits away from the shared pivot, so the
    fork's lead-out reads as forking into two columns instead of one.
    """

    source: str
    line_id: str
    target: str
    pivot_x: float
    reference_x: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"merge fan-out split: line {self.line_id!r} from {self.source} "
            f"to {self.target} pivots at x={self.pivot_x:.1f}, off the shared "
            f"fork corner x={self.reference_x:.1f}"
        )


def _first_corner(pts: Sequence[tuple[float, float]]) -> tuple[float, bool] | None:
    """First-corner X and turn direction where a route opens into a vertical leg.

    Returns ``(x, down)`` for the first vertical segment (the opening pivot
    corner), or ``None`` when the route opens with no vertical turn (a straight
    run into an adjacent merge, which has no corner to share).
    """
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if abs(x1 - x0) <= COORD_TOLERANCE and abs(y1 - y0) > COORD_TOLERANCE:
            return x0, y1 > y0
    return None


def check_merge_fanout_pivots_shared(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[MergeFanoutPivotSplit]:
    """Return merge fan-out branches whose first corner is off the shared pivot.

    A merge fan-out's branches should pivot through one shared first corner (see
    :func:`merge_fanout_junction_ids`). Branches are grouped by source and turn
    DIRECTION: an up-turning arm and a down-turning arm of one fork leave on the
    same lead but never share a column (sharing one would fold the line back
    over itself), so only same-direction arms are held to a common corner.  For
    each group this derives the shared pivot with
    :func:`merge_fanout_pivot_reference` and flags any branch off it.
    """
    topology = build_route_topology_query(graph)
    fanouts = set(merge_fanout_junction_ids(graph, topology))
    if not fanouts:
        return []
    merges = set(convergence_junction_ids(graph, topology))
    by_key: dict[tuple[str, bool], list[tuple[str, str, float]]] = defaultdict(list)
    for rp in routes:
        if not rp.is_inter_section or rp.edge.source not in fanouts:
            continue
        if rp.edge.target not in merges:
            continue
        corner = _first_corner(apply_route_offsets(rp, offsets))
        if corner is not None:
            cx, down = corner
            by_key[(rp.edge.source, down)].append((rp.edge.target, rp.line_id, cx))

    violations: list[MergeFanoutPivotSplit] = []
    for (src, _down), branches in by_key.items():
        xs = [x for _tgt, _lid, x in branches]
        source_x = graph.stations[src].x if src in graph.stations else xs[0]
        ref = merge_fanout_pivot_reference(xs, source_x, COORD_TOLERANCE)
        if ref is None:
            continue
        for tgt, lid, x in branches:
            if abs(x - ref) > COORD_TOLERANCE:
                violations.append(
                    MergeFanoutPivotSplit(
                        source=src,
                        line_id=lid,
                        target=tgt,
                        pivot_x=x,
                        reference_x=ref,
                    )
                )
    return violations


# A vertical riser this close outside a section edge reads as climbing the box;
# a minimal side-exit lead-in (one curve radius off the port) lands exactly
# here, whereas a deliberate descent channel is seated a further offset step out.
def _min_riser_edge_clearance() -> float:
    return active_curve_radius() + COORD_TOLERANCE


@dataclass(frozen=True)
class RiserHugsSectionEdge:
    """An inter-section vertical riser hugging one wall of an inter-column gap.

    The riser rises in the corridor between two sections that flank it on both
    sides, yet holds an X a hair off one wall while its Y-span overlaps that
    section, so it renders as a line climbing the outside of the box rather than
    rising down the middle of the clear gap.  A minimal lead-in off a side exit
    port produces exactly this when the target is a TOP entry reached over the
    top: the riser sits one curve radius past the source box edge and climbs it.
    """

    line_id: str
    edge: tuple[str, str]
    x: float
    section_id: str
    edge_x: float
    span: float

    @property
    def clearance(self) -> float:
        """Lateral gap between the riser and the wall it hugs."""
        return abs(self.x - self.edge_x)

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"riser hugs section edge: line {self.line_id!r} "
            f"({self.edge[0]}->{self.edge[1]}) climbs vertically at x={self.x:.1f}, "
            f"{self.clearance:.1f}px off wall section {self.section_id!r} "
            f"(edge x={self.edge_x:.1f}) of its inter-column gap over "
            f"{self.span:.1f}px of the wall's height"
        )


_Flank = tuple[Section, float, float]


def _flanking_walls(
    sections: list[Section], x: float, lo: float, hi: float
) -> tuple[_Flank | None, _Flank | None]:
    """Nearest section walls flanking a riser at *x* over ``[lo, hi]``.

    Returns ``(left, right)``; each is ``(section, facing_edge_x, y_overlap)`` for
    the nearest section whose right edge sits at/left of *x* (left flank) and
    whose left edge sits at/right of *x* (right flank).  Only sections whose
    Y-extent overlaps the riser by more than a curve radius count, so a box
    stacked above or below the gap is not mistaken for a flank.  Either side is
    ``None`` when open.
    """
    left: _Flank | None = None
    right: _Flank | None = None
    for sec in sections:
        overlap = min(hi, sec.bbox_y + sec.bbox_h) - max(lo, sec.bbox_y)
        if overlap <= active_curve_radius():
            continue
        right_edge = sec.bbox_x + sec.bbox_w
        if right_edge <= x + COORD_TOLERANCE and (left is None or right_edge > left[1]):
            left = (sec, right_edge, overlap)
        left_edge = sec.bbox_x
        if left_edge >= x - COORD_TOLERANCE and (right is None or left_edge < right[1]):
            right = (sec, left_edge, overlap)
    return left, right


def check_no_riser_hugs_section_edge(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[RiserHugsSectionEdge]:
    """Return inter-section vertical risers hugging one wall of their gap.

    A vertical inter-section leg flanked by a section on *both* sides -- rising
    in an inter-column gap -- must clear both walls by ``_min_riser_edge_clearance()``.
    One that instead sits within that band of a wall climbs the outside of the
    box rather than the middle of the gap.

    Only two-sided gaps are checked: a fan-out trunk descending in an open
    column (a section on one side, open on the other) legitimately sits a curve
    radius off its feeder, and a drop into a TOP/BOTTOM port rides the target
    trunk X *inside* the box span, so neither is flanked on both sides.

    Scoped to routes into a TOP entry: that lead-in rises through the gap over
    the target's top and is the shape the corridor-centred riser owns.  A riser
    reaching a LEFT/RIGHT entry is a separate class routed by other handlers and
    is not covered here.

    A junction feeding a TOP port directly below it (shared X) is exempt: its
    straight drop rides the junction's own lane, not a side-exit lead-in seated
    against a wall, so running a curve radius outside a flanking box is a clean
    descent rather than a wall-hug.  This mirrors the routing decision in
    :func:`_perp_entry_junction_straight_drop`, which takes that drop for the
    same reason.
    """
    sections = [s for s in graph.sections.values() if s.bbox_w > 0 and s.bbox_h > 0]
    violations: list[RiserHugsSectionEdge] = []
    for rp in routes:
        if not rp.is_inter_section:
            continue
        tgt_port = graph.ports.get(rp.edge.target)
        if tgt_port is None or tgt_port.side is not PortSide.TOP:
            continue
        if rp.edge.source in graph.junctions:
            src_junction = graph.stations.get(rp.edge.source)
            if (
                src_junction is not None
                and abs(src_junction.x - tgt_port.x) <= COORD_TOLERANCE
            ):
                continue
        pts = apply_route_offsets(rp, offsets)
        edge = (rp.edge.source, rp.edge.target)
        for p1, p2 in zip(pts, pts[1:]):
            if abs(p1[0] - p2[0]) > COORD_TOLERANCE:
                continue
            if abs(p1[1] - p2[1]) <= COORD_TOLERANCE:
                continue
            x = p1[0]
            lo, hi = sorted((p1[1], p2[1]))
            left, right = _flanking_walls(sections, x, lo, hi)
            if left is None or right is None:
                continue
            near = left if (x - left[1]) <= (right[1] - x) else right
            near_sec, near_edge, span = near
            if abs(x - near_edge) >= _min_riser_edge_clearance():
                continue
            violations.append(
                RiserHugsSectionEdge(
                    line_id=rp.line_id,
                    edge=edge,
                    x=x,
                    section_id=near_sec.id,
                    edge_x=near_edge,
                    span=span,
                )
            )
    return violations


@dataclass(frozen=True)
class BareVerticalStackedPortDrop:
    """A stacked RIGHT-exit -> RIGHT-entry feed drawn as a bare vertical.

    When a section's RIGHT exit and its target's RIGHT entry stack in one grid
    column, both ports pin to the column's shared right edge, so they land at
    the same X.  A straight vertical connector between them leaves the RIGHT
    exit travelling downward (not out its outward side) and enters the RIGHT
    port from directly above (not from the right), skipping both outward corner
    curves -- and, when a second feed terminates at the same entry, forces that
    feed onto its own parallel channel instead of a shared descent.  The feed
    must bow out into the descent channel past the port's outward edge so both
    ports curve and co-terminating feeds share one channel.
    """

    line_id: str
    edge: tuple[str, str]
    port_x: float
    departs_horizontally: bool
    approaches_from_right: bool

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        faults = []
        if not self.departs_horizontally:
            faults.append("leaves the exit downward")
        if not self.approaches_from_right:
            faults.append("enters the port from above")
        return (
            f"stacked RIGHT-exit -> RIGHT-entry feed drawn as a bare vertical: "
            f"line {self.line_id!r} ({self.edge[0]}->{self.edge[1]}) "
            f"{' and '.join(faults)} at the shared column edge x={self.port_x:.1f} "
            f"instead of bowing out into the descent channel past the port's "
            f"outward edge"
        )


def check_stacked_right_ports_bow_out(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[BareVerticalStackedPortDrop]:
    """Return stacked RIGHT-exit -> RIGHT-entry feeds drawn as bare verticals.

    Scoped to an inter-section feed whose source is a RIGHT exit port and whose
    target is a RIGHT entry port on a section stacked in the *same* grid column
    a different row away: the two ports share the column's right-edge X.  The
    feed must leave the exit rightward and approach the entry from the right
    (the outward-side corner curves); a straight vertical between the coincident
    ports does neither.
    """
    violations: list[BareVerticalStackedPortDrop] = []
    for rp in routes:
        if not rp.is_inter_section:
            continue
        src_port = graph.ports.get(rp.edge.source)
        tgt_port = graph.ports.get(rp.edge.target)
        if src_port is None or tgt_port is None:
            continue
        if src_port.is_entry or src_port.side is not PortSide.RIGHT:
            continue
        if not tgt_port.is_entry or tgt_port.side is not PortSide.RIGHT:
            continue
        src_sec = graph.section_for_port(src_port)
        tgt_sec = graph.section_for_port(tgt_port)
        if src_sec.grid_col != tgt_sec.grid_col or src_sec.grid_row == tgt_sec.grid_row:
            continue

        pts = apply_route_offsets(rp, offsets)
        if len(pts) < 2:
            continue
        departs_horizontally = pts[1][0] - pts[0][0] > COORD_TOLERANCE
        approaches_from_right = pts[-2][0] - pts[-1][0] > COORD_TOLERANCE
        if departs_horizontally and approaches_from_right:
            continue
        violations.append(
            BareVerticalStackedPortDrop(
                line_id=rp.line_id,
                edge=(rp.edge.source, rp.edge.target),
                port_x=pts[-1][0],
                departs_horizontally=departs_horizontally,
                approaches_from_right=approaches_from_right,
            )
        )
    return violations


@dataclass
class SplitFanoutDescent:
    """Two same-line fan-out descents that overlap in Y at distinct Xs.

    Both branches leave one source horizontal-then-vertical and descend
    through a common Y band, yet open in separate channels instead of one
    fused trunk.  A split that begins before either branch turns off puts the
    farther-reaching branch on the inside of the nearer one, so its onward
    horizontal run crosses the nearer branch's descent.
    """

    line_id: str
    source: str
    x_a: float
    x_b: float
    sep: float
    overlap: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"split same-line fan-out: line {self.line_id!r} leaves "
            f"{self.source} as two descents {self.sep:.1f}px apart "
            f"(x={self.x_a:.1f}, {self.x_b:.1f}) overlapping {self.overlap:.1f}px "
            f"in Y instead of one fused trunk"
        )


def _turning_points(
    points: Sequence[tuple[float, float]],
) -> list[tuple[float, float]]:
    """*points* reduced to its ends and the points where it turns: a point
    repeating its predecessor, or lying straight on between its neighbours,
    is dropped, so a zero-length leg does not hide the turn after it."""
    kept: list[tuple[float, float]] = []
    for point in points:
        if kept and math.dist(kept[-1], point) <= COORD_TOLERANCE:
            continue
        if len(kept) >= 2:
            (ax, ay), (bx, by) = kept[-2], kept[-1]
            cross = (bx - ax) * (point[1] - by) - (by - ay) * (point[0] - bx)
            onward = (bx - ax) * (point[0] - bx) + (by - ay) * (point[1] - by)
            if onward > 0 and abs(cross) <= COORD_TOLERANCE * math.dist(
                kept[-2], point
            ):
                kept[-1] = point
                continue
        kept.append(point)
    return kept


def _authored_branch_ends(
    topology: RouteTopologyQuery | None, route: RoutedPath
) -> tuple[frozenset[str], frozenset[str]]:
    """The source stations and target sections of the authored edges *route*
    draws a leg of, through the ports and hidden junctions between them.
    Both are empty when the graph records no authored edge for the leg."""
    if topology is None:
        return frozenset(), frozenset()
    connectors = [
        topology.connector(connector_id)
        for connector_id in topology.connector_ids_for_edge(route_resolved_edge(route))
    ]
    return (
        frozenset(connector.source for connector in connectors),
        frozenset(connector.target_section for connector in connectors),
    )


def check_no_split_same_line_fanout_descents(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[SplitFanoutDescent]:
    """Return same-line fan-out descents that overlap in Y at distinct Xs.

    Several inter-section edges of one line fanning out from a single source
    must descend as ONE trunk over the span their branches travel together,
    splitting only where each branch turns off.  When two such descents
    overlap in their Y span yet sit at distinct Xs, the split has begun before
    either branch diverges; the farther branch then crosses the nearer one's
    descent (issue #702).  Coincident descents (a fused trunk) are the wanted
    state and never flag.  Two descents are two branches rather than a split
    only when their authored edges (:func:`_authored_branch_ends`) leave from
    no common station and feed no common section.
    """
    topology = build_route_topology_query(graph)
    by_source: dict[
        tuple[str, str, bool],
        list[tuple[float, float, float, frozenset[str], frozenset[str]]],
    ] = defaultdict(list)
    for rp in routes:
        if not rp.is_inter_section:
            continue
        opening = opening_horizontal_vertical(_turning_points(rp.points))
        if opening is None:
            continue
        _start, (x, y_turn), (_x, y_end) = opening
        y_lo, y_hi, down = min(y_turn, y_end), max(y_turn, y_end), y_end > y_turn
        # A descent in the source's own column is the fused trunk dropping
        # straight through the fork (a rounded aligned peel-off), not a branch
        # that split into its own lane; it never crosses a sibling.
        source_station = graph.stations.get(rp.edge.source)
        if source_station is not None and abs(x - source_station.x) <= COORD_TOLERANCE:
            continue
        by_source[(rp.edge.source, rp.line_id, down)].append(
            (x, y_lo, y_hi, *_authored_branch_ends(topology, rp))
        )

    violations: list[SplitFanoutDescent] = []
    for (source, line_id, _down), descents in by_source.items():
        if len(descents) < 2:
            continue
        for i in range(len(descents)):
            xa, lo_a, hi_a, starts_a, feeds_a = descents[i]
            for j in range(i + 1, len(descents)):
                xb, lo_b, hi_b, starts_b, feeds_b = descents[j]
                if (
                    starts_a
                    and starts_b
                    and starts_a.isdisjoint(starts_b)
                    and feeds_a.isdisjoint(feeds_b)
                ):
                    continue
                overlap = min(hi_a, hi_b) - max(lo_a, lo_b)
                if overlap <= COORD_TOLERANCE:
                    continue
                sep = abs(xa - xb)
                if sep <= COORD_TOLERANCE:
                    continue
                violations.append(
                    SplitFanoutDescent(
                        line_id=line_id,
                        source=source,
                        x_a=xa,
                        x_b=xb,
                        sep=sep,
                        overlap=overlap,
                    )
                )
    return violations


@dataclass(frozen=True)
class PackedCellHandoffDivergence:
    """Same-line branches into a packed row open in opposite directions."""

    line_id: str
    source: str
    near_target: str
    far_target: str
    near_down: bool
    far_down: bool

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        near_direction = "down" if self.near_down else "up"
        far_direction = "down" if self.far_down else "up"
        return (
            f"packed-cell same-line handoff diverges at {self.source}: "
            f"line {self.line_id!r} opens {near_direction} toward "
            f"{self.near_target} but {far_direction} toward {self.far_target} "
            f"instead of sharing one corridor before splitting"
        )


@dataclass(frozen=True)
class PackedCellHandoffLeavesLate:
    """A hand-over that runs on along the shared track past its carrier's
    turn off it and crosses another line there."""

    line_id: str
    source: str
    carrier_target: str
    hand_over_target: str

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"packed-cell hand-over leaves late at {self.source}: line "
            f"{self.line_id!r} runs on toward {self.hand_over_target} across "
            f"another line past where its carrier turns off toward "
            f"{self.carrier_target}"
        )


class _Parting(NamedTuple):
    """Where two polylines from one source part, and how each leaves there."""

    part: tuple[float, float]
    opens_a: int
    """The screen sign of the first polyline's first vertical move from
    :attr:`part`, 0 where it makes none."""
    opens_b: int
    """The same for the second polyline."""
    leaver: int | None
    """Which of the two (0 or 1) leaves a leg they run on together, ``None``
    where they part at a point."""
    onward: tuple[float, float] | None
    """Where the other turns off that leg."""


def _parting(
    a: Sequence[tuple[float, float]], b: Sequence[tuple[float, float]]
) -> _Parting | None:
    """Where two polylines from one source part.  Two legs running on
    together from the last shared point part where the nearer of the two
    turns.  Polylines that do not start at one point part at the source:
    each is read from its own start, and the part is the first one's start.
    ``None`` where one runs the whole of the other."""
    a, b = _turning_points(a), _turning_points(b)
    if not a or not b:
        return None

    def opens(tail: Sequence[tuple[float, float]]) -> int:
        return next((sy for _sx, sy in leg_direction_sequence(tail) if sy), 0)

    if math.dist(a[0], b[0]) > COORD_TOLERANCE:
        return _Parting(a[0], opens(a), opens(b), None, None)
    i = 1
    while i < min(len(a), len(b)) and math.dist(a[i], b[i]) <= COORD_TOLERANCE:
        i += 1
    if i >= min(len(a), len(b)):
        return None
    shared = a[i - 1]
    legs = [(p[0] - shared[0], p[1] - shared[1]) for p in (a[i], b[i])]
    (ax, ay), (bx, by) = legs
    reach = max(math.hypot(ax, ay), math.hypot(bx, by))
    on_together = (
        ax * bx + ay * by > 0 and abs(ax * by - ay * bx) <= COORD_TOLERANCE * reach
    )
    leaver = None
    part = shared
    onward = None
    if on_together:
        leaver = 0 if math.dist(shared, a[i]) <= math.dist(shared, b[i]) else 1
        part, onward = (a[i], b[i])[leaver], (a[i], b[i])[1 - leaver]
    return _Parting(part, opens([part, *a[i:]]), opens([part, *b[i:]]), leaver, onward)


def _parts_beside(graph: MetroGraph, part: tuple[float, float], near: Section) -> bool:
    """Whether *part* lies in the gap beside *near*'s left edge: no other
    box of *near*'s grid row, or overlapping *near*'s height, stands between
    it and that edge."""
    x = part[0]
    if x >= near.bbox_x - COORD_TOLERANCE:
        return False
    top, bottom = near.bbox_y, near.bbox_y + near.bbox_h
    return not any(
        section.id != near.id
        and section.bbox_w > 0
        and (
            grid_spans_overlap(
                section_row_span(section), (near.grid_row, near.grid_row)
            )
            or (section.bbox_y < bottom and top < section.bbox_y + section.bbox_h)
        )
        and section.bbox_x < near.bbox_x
        and section.bbox_x + section.bbox_w > x + COORD_TOLERANCE
        for section in graph.sections.values()
    )


def check_packed_cell_same_line_handoff(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[PackedCellHandoffDivergence | PackedCellHandoffLeavesLate]:
    """Return packed-cell same-line branches that part in opposite directions
    before the gap beside the nearer target, and hand-overs that run on
    across another line past their carrier's turn.

    When a source sits left of two horizontally packed sections and feeds both
    through LEFT entries on one line, the two branches travel together as far
    as the gap beside the nearer target and may part there, one up and one
    down.  Branches that part in opposite directions anywhere short of that
    gap wrap the whole row although they could travel together.

    The corridor order books the shared track's crossings against the
    carrier's lane alone, so a hand-over (:attr:`CorridorShape.HANDOFF`)
    running on past the carrier's turn off that track crosses an unbooked
    line wherever another line lies between the two turns.
    :func:`~nf_metro.layout.corridor_order.lead_parts` asks for the hand-over
    to turn off first only where the seat relates the two lanes.  This check
    refuses a crossing run-on wherever one is drawn, as where a hand-over's
    jog lies wholly under the row; a run-on that crosses nothing passes.
    """
    pack_for_section = {
        section_id: tuple(members)
        for members in graph.cell_packs.values()
        if len(members) > 1
        for section_id in members
    }
    grouped: dict[
        tuple[str, str],
        list[tuple[RoutedPath, Section, tuple[str, ...], list[tuple[float, float]]]],
    ] = defaultdict(list)
    for rp in routes:
        if not rp.is_inter_section:
            continue
        target_port = graph.ports.get(rp.edge.target)
        source_station = graph.stations.get(rp.edge.source)
        target = graph.stations.get(rp.edge.target)
        if (
            target_port is None
            or not target_port.is_entry
            or target_port.side is not PortSide.LEFT
            or source_station is None
            or target is None
            or target.x <= source_station.x + COORD_TOLERANCE
        ):
            continue
        target_section = graph.section_for_port(target_port)
        pack = pack_for_section.get(target_section.id)
        if pack is None:
            continue
        grouped[(rp.edge.source, rp.line_id)].append(
            (rp, target_section, pack, apply_route_offsets(rp, offsets))
        )

    plan = graph._corridor_plan
    paths = {} if plan is None else plan.paths

    @cache
    def drawn() -> tuple[tuple[str, list[tuple[float, float]]], ...]:
        return tuple((rp.line_id, apply_route_offsets(rp, offsets)) for rp in routes)

    violations: list[PackedCellHandoffDivergence | PackedCellHandoffLeavesLate] = []
    for (source_id, line_id), branches in grouped.items():
        for i, (rp_a, section_a, pack_a, pts_a) in enumerate(branches):
            for rp_b, section_b, pack_b, pts_b in branches[i + 1 :]:
                if pack_a != pack_b or section_a.id == section_b.id:
                    continue
                parting = _parting(pts_a, pts_b)
                if parting is None:
                    continue
                part, opens_a, opens_b, leaver, onward = parting
                ends = ((rp_a, section_a, opens_a), (rp_b, section_b, opens_b))
                near = 0 if section_a.bbox_x <= section_b.bbox_x else 1
                near_rp, near_section, near_opens = ends[near]
                far_rp, far_section, far_opens = ends[1 - near]
                if (
                    near_section.bbox_x + near_section.bbox_w
                    > far_section.bbox_x + COORD_TOLERANCE
                ):
                    continue
                far_path = paths.get(
                    (far_rp.edge.source, far_rp.edge.target, far_rp.line_id)
                )
                if (
                    far_path is not None
                    and far_path.shape is CorridorShape.HANDOFF
                    and leaver == near
                    and onward is not None
                    and any(
                        other_line != line_id
                        and any(_routes_crossings((part, onward), pts))
                        for other_line, pts in drawn()
                    )
                ):
                    violations.append(
                        PackedCellHandoffLeavesLate(
                            line_id=line_id,
                            source=source_id,
                            carrier_target=near_rp.edge.target,
                            hand_over_target=far_rp.edge.target,
                        )
                    )
                    continue
                if opens_a * opens_b >= 0 or _parts_beside(graph, part, near_section):
                    continue
                violations.append(
                    PackedCellHandoffDivergence(
                        line_id=line_id,
                        source=source_id,
                        near_target=near_rp.edge.target,
                        far_target=far_rp.edge.target,
                        near_down=near_opens > 0,
                        far_down=far_opens > 0,
                    )
                )
    return violations


@dataclass(frozen=True)
class DistinctFanoutCrossing:
    """Two distinct lines leaving one fan-out junction cross before diverging.

    Several distinct lines fanning out from a single junction must descend as
    one bundle and split only where each peels into its target.  When the line
    peeling to the nearer target rides the outer side of the descent, its drop
    crosses the farther line's onward run; when the bundle's lead-in Y order is
    out of phase with the descent X order, the two cross at the shared corner.
    Either way the two colours cross in open space instead of running parallel.
    """

    junction: str
    line_a: str
    line_b: str
    x: float
    y: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"distinct fan-out crossing: lines {self.line_a!r} and "
            f"{self.line_b!r} leaving {self.junction} cross at "
            f"({self.x:.1f},{self.y:.1f}) instead of staying bundled until they "
            f"peel into their targets"
        )


def _route_axis_segments(
    rp: RoutedPath,
) -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float]]]:
    """Split *rp*'s polyline into vertical and horizontal interior segments.

    Returns ``(verticals, horizontals)`` where each vertical is ``(x, y0, y1)``
    and each horizontal ``(y, x0, x1)``; sub-pixel segments are dropped.
    """
    verticals: list[tuple[float, float, float]] = []
    horizontals: list[tuple[float, float, float]] = []
    for (x0, y0), (x1, y1) in zip(rp.points, rp.points[1:]):
        if abs(x1 - x0) <= COORD_TOLERANCE and abs(y1 - y0) > COORD_TOLERANCE:
            verticals.append((x0, y0, y1))
        elif abs(y1 - y0) <= COORD_TOLERANCE and abs(x1 - x0) > COORD_TOLERANCE:
            horizontals.append((y0, x0, x1))
    return verticals, horizontals


def check_no_distinct_line_fanout_crossing(
    graph,  # noqa: ANN001 - MetroGraph (avoid import cycle)
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],  # noqa: ARG001 - uniform guard signature
) -> list[DistinctFanoutCrossing]:
    """Return distinct-line pairs that cross while diverging from a fan-out
    junction whose lines peel off to disjoint targets.

    Scoped to *clean divergence* junctions -- distinct lines peeling to disjoint
    targets, all dropping the same way to different columns
    (:func:`fanout_divergence_peel_order`).  There the bundle should descend as
    one unit and split only where each line turns into its target, so a riser of
    one line piercing a horizontal run of another is the avoidable crossing this
    guards against.  Shared corners and endpoints are excluded, so the genuine
    divergence never flags.  Co-travelling and mixed-target fans are out of scope
    (they carry tolerated weaves and are left to the general crossing report).
    """
    from nf_metro.layout.routing.context import fanout_divergence_peel_order

    line_priority = {lid: i for i, lid in enumerate(graph.lines.keys())}
    clean = {
        jid
        for jid in fanout_junctions(graph)
        if fanout_divergence_peel_order(graph, jid, line_priority) is not None
    }
    if not clean:
        return []

    by_junction: dict[str, list[RoutedPath]] = defaultdict(list)
    for rp in routes:
        if rp.edge.source in clean and len(rp.points) >= 2:
            by_junction[rp.edge.source].append(rp)

    violations: list[DistinctFanoutCrossing] = []
    for jid, rps in by_junction.items():
        for i in range(len(rps)):
            for j in range(i + 1, len(rps)):
                a, b = rps[i], rps[j]
                if a.line_id == b.line_id:
                    continue
                va, ha = _route_axis_segments(a)
                vb, hb = _route_axis_segments(b)
                hit = _first_axis_crossing(va, hb) or _first_axis_crossing(vb, ha)
                if hit is not None:
                    violations.append(
                        DistinctFanoutCrossing(
                            junction=jid,
                            line_a=a.line_id,
                            line_b=b.line_id,
                            x=hit[0],
                            y=hit[1],
                        )
                    )
    return violations


def _first_axis_crossing(
    verticals: list[tuple[float, float, float]],
    horizontals: list[tuple[float, float, float]],
) -> tuple[float, float] | None:
    """First interior crossing of a vertical against a horizontal, or ``None``."""
    for vx, vy0, vy1 in verticals:
        for hy, hx0, hx1 in horizontals:
            if _vert_horiz_cross(vx, vy0, vy1, hy, hx0, hx1):
                return vx, hy
    return None


@dataclass(frozen=True)
class FanMergeCrossing:
    """A fork or merge at which two partitioning lines cross each other.

    At a non-port station several lines fan out to (or converge from) in-section
    neighbours.  Distinct lines that each reach exactly one side -- a partition,
    not a shared concentric fan -- must stay clear of one another between the
    station and where they peel apart.  When the lane order at the station
    disagrees with the order of the neighbours they head to/from, the two routes
    cross.  The crossing is read as a true segment intersection, so it holds for
    a horizontal section's rows and a vertical section's columns alike, and the
    bundle-mate guard misses it only because the crossing lines ride different
    edges.
    """

    section_id: str
    station_id: str
    is_fork: bool
    line_a: str
    line_b: str
    cross_x: float
    cross_y: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        kind = "fork" if self.is_fork else "merge"
        return (
            f"{kind} crossing at station {self.station_id!r} "
            f"(section {self.section_id!r}): partitioning lines "
            f"{self.line_a!r}/{self.line_b!r} cross at "
            f"({self.cross_x:.1f}, {self.cross_y:.1f}) -- their lane order is "
            f"transposed against the neighbours they connect"
        )


def _segments_properly_cross(
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    p4: tuple[float, float],
) -> tuple[float, float] | None:
    """The interior intersection of segments ``p1p2`` and ``p3p4``, or ``None``.

    Proper crossing only: segments that merely touch at a shared endpoint (the
    fork/merge station two routes emanate from) or run collinear do not count, so
    the common station is never mistaken for a crossing.
    """

    return segments_properly_cross(p1, p2, p3, p4, reject_collinear_touch=False)


def _routes_crossings(
    a: Sequence[tuple[float, float]], b: Sequence[tuple[float, float]]
) -> Iterator[tuple[float, float]]:
    """Yield proper segment intersections between polylines *a* and *b*."""
    for i in range(len(a) - 1):
        for j in range(len(b) - 1):
            hit = _segments_properly_cross(a[i], a[i + 1], b[j], b[j + 1])
            if hit is not None:
                yield hit


def _routes_first_crossing(
    a: Sequence[tuple[float, float]], b: Sequence[tuple[float, float]]
) -> tuple[float, float] | None:
    """First proper segment intersection between polylines *a* and *b*, or ``None``."""
    return next(_routes_crossings(a, b), None)


@dataclass(frozen=True)
class SectionLineRecrossing:
    """Two lines that cross more than once inside one section."""

    section_id: str
    line_a: str
    line_b: str
    crossings: tuple[tuple[float, float], ...]

    def message(self) -> str:
        points = ", ".join(f"({x:.1f}, {y:.1f})" for x, y in self.crossings)
        return (
            f"lines {self.line_a!r}/{self.line_b!r} cross and recross in "
            f"section {self.section_id!r} at {points}"
        )


def check_stacked_split_no_line_recrossing(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[SectionLineRecrossing]:
    """Return line pairs that cross twice after a reversing stacked split entry."""
    eligible_sections = {
        section.id
        for section in graph.sections.values()
        if entry_fan_receives_stacked_reversed_bundle(graph, section)
    }
    if not eligible_sections:
        return []
    paths_by_section_line: dict[tuple[str, str], list[list[tuple[float, float]]]] = (
        defaultdict(list)
    )
    for route in routes:
        source = graph.stations.get(route.edge.source)
        target = graph.stations.get(route.edge.target)
        if source is None or target is None or source.section_id != target.section_id:
            continue
        section_id = source.section_id
        if section_id not in eligible_sections:
            continue
        paths_by_section_line[(section_id, route.line_id)].append(
            apply_route_offsets(route, offsets)
        )

    violations: list[SectionLineRecrossing] = []
    section_lines: dict[str, list[str]] = defaultdict(list)
    for section_id, line_id in paths_by_section_line:
        section_lines[section_id].append(line_id)
    for section_id, line_ids in section_lines.items():
        ordered_lines = sorted(set(line_ids))
        for index, line_a in enumerate(ordered_lines):
            for line_b in ordered_lines[index + 1 :]:
                crossings: list[tuple[float, float]] = []
                for path_a in paths_by_section_line[(section_id, line_a)]:
                    for path_b in paths_by_section_line[(section_id, line_b)]:
                        for hit in _routes_crossings(path_a, path_b):
                            if not any(
                                abs(hit[0] - prior[0]) <= COORD_TOLERANCE
                                and abs(hit[1] - prior[1]) <= COORD_TOLERANCE
                                for prior in crossings
                            ):
                                crossings.append(hit)
                            if len(crossings) == 2:
                                break
                        if len(crossings) == 2:
                            break
                    if len(crossings) == 2:
                        break
                if len(crossings) >= 2:
                    violations.append(
                        SectionLineRecrossing(
                            section_id,
                            line_a,
                            line_b,
                            tuple(crossings),
                        )
                    )
    return violations


def _fan_merge_partition_legs(
    graph: MetroGraph,
    station: Station,
    section_id: str,
    route_by_edge: dict[tuple[str, str, str], list[tuple[float, float]]],
    *,
    is_fork: bool,
) -> tuple[
    list[tuple[str, str, list[tuple[float, float]]]],
    dict[str, set[str]],
]:
    """The intra-section fan/merge legs incident to *station* and their routes.

    A leg is ``(line_id, neighbour_id, route_points)``.  Also returns, per
    neighbour, the set of lines reaching it, so a caller can tell a partitioning
    pair (each line to one side) from a shared concentric fan (a line on both).
    """
    incident = graph.edges_from(station.id) if is_fork else graph.edges_to(station.id)
    legs: list[tuple[str, str, list[tuple[float, float]]]] = []
    lines_by_neighbour: dict[str, set[str]] = defaultdict(set)
    for edge in incident:
        nb_id = edge.target if is_fork else edge.source
        nb = graph.stations.get(nb_id)
        if nb is None or nb.is_port or nb.section_id != section_id:
            continue
        pts = route_by_edge.get((edge.source, edge.target, edge.line_id))
        if pts is None or len(pts) < 2:
            continue
        legs.append((edge.line_id, nb_id, pts))
        lines_by_neighbour[nb_id].add(edge.line_id)
    return legs, lines_by_neighbour


def check_fan_merge_no_partition_crossing(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[FanMergeCrossing]:
    """Return forks/merges where two partitioning lines cross.

    At a fork (one station, several outbound edges) the lines must leave in the
    lane order of the in-section neighbours they peel toward; at a merge the
    incoming lines must dock in their sources' lane order.  Two distinct lines
    that each reach exactly one neighbour cross whenever that order flips -- a
    crossing :func:`check_bundle_order_preserved` cannot see, since it compares
    only lines sharing one edge, and :func:`check_no_distinct_line_fanout_crossing`
    skips, since it is scoped to fan-out junctions.  A line present on both sides
    is a shared concentric fan, not a partition, so its tolerated weave is
    excluded.

    Scoped to vertical-flow sections: such a section is the horizontal model
    rotated 90 degrees, and a rotation preserves the horizontal layout's
    non-crossing, so a transposed fork/merge bundle there is a lane-sign defect.
    Horizontal sections stack lanes on Y and route a far-row feeder into a merge
    on a perpendicular riser, a tolerated weave that genuinely crosses, so the
    same intolerance does not apply there.
    """
    route_by_edge = {
        (rp.edge.source, rp.edge.target, rp.line_id): apply_route_offsets(rp, offsets)
        for rp in routes
    }
    violations: list[FanMergeCrossing] = []
    for station in graph.stations.values():
        sid = station.section_id
        if station.is_port or sid is None or sid not in graph.sections:
            continue
        section = graph.sections[sid]
        if lanes_run_along_y(section.direction) or graph.is_rail_section(sid):
            continue
        for is_fork in (True, False):
            legs, lines_by_neighbour = _fan_merge_partition_legs(
                graph, station, sid, route_by_edge, is_fork=is_fork
            )
            for ia in range(len(legs)):
                for ib in range(ia + 1, len(legs)):
                    la, nb_a, pts_a = legs[ia]
                    lb, nb_b, pts_b = legs[ib]
                    if la == lb or nb_a == nb_b:
                        continue
                    if la in lines_by_neighbour[nb_b] or lb in lines_by_neighbour[nb_a]:
                        continue
                    hit = _routes_first_crossing(pts_a, pts_b)
                    if hit is not None:
                        violations.append(
                            FanMergeCrossing(
                                section_id=sid,
                                station_id=station.id,
                                is_fork=is_fork,
                                line_a=la,
                                line_b=lb,
                                cross_x=hit[0],
                                cross_y=hit[1],
                            )
                        )
    return violations


@dataclass(frozen=True)
class TrunkContinuationJog:
    """A same-lane continuation edge whose route jogs off its lane.

    Within one section, an edge between two non-port stations that share the
    section's lane-axis coordinate (the trunk column for a TB/BT section, the
    trunk row for an LR/RL one) is a straight continuation along the flow axis.
    Its routed line must keep a constant lane coordinate; a change means the
    line's per-station offset shifted across the edge so the router drew a
    diagonal where a straight run belongs (issue #929).
    """

    line_id: str
    source: str
    target: str
    section_id: str
    lane_lo: float
    lane_hi: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"trunk-continuation jog: line {self.line_id!r} on edge "
            f"{self.source}->{self.target} in section {self.section_id!r} shares a "
            f"lane at both ends but its route spans lane "
            f"{self.lane_lo:.1f}..{self.lane_hi:.1f} "
            f"(>{COORD_TOLERANCE:.1f}px) instead of running straight"
        )


def _line_runs_lane_through(
    graph: MetroGraph,
    route_by_edge: dict[tuple[str, str, str], RoutedPath],
    sid: str,
    line_id: str,
    primary_axis: str,
    lane: float,
) -> bool:
    """Whether *line_id* runs straight along *lane* through *sid*.

    True when the line is drawn on *lane* at *sid* and has an in-section
    neighbour whose centre is collinear with *sid* on that lane, so it owns the
    trunk there rather than merely crossing it.
    """
    on_lane = False
    has_collinear_neighbour = False
    for e in (*graph.edges_to(sid), *graph.edges_from(sid)):
        if e.line_id != line_id:
            continue
        rp = route_by_edge.get((e.source, e.target, e.line_id))
        if rp is not None:
            end = rp.points[-1] if e.target == sid else rp.points[0]
            if abs(axis_split(primary_axis, end)[1] - lane) < COORD_TOLERANCE:
                on_lane = True
        other = graph.stations.get(e.source if e.target == sid else e.target)
        if other is not None and not other.is_port:
            other_lane = axis_split(primary_axis, (other.x, other.y))[1]
            if abs(other_lane - lane) < COORD_TOLERANCE:
                has_collinear_neighbour = True
    return on_lane and has_collinear_neighbour


def _displaced_by_collinear_trunk_owner(
    graph: MetroGraph,
    route_by_edge: dict[tuple[str, str, str], RoutedPath],
    edge: Edge,
    rp: RoutedPath,
    primary_axis: str,
    lane: float,
) -> bool:
    """Whether this collinear edge's line is merely displaced by a sibling that
    owns the trunk lane via its own collinear neighbour (issue #1012).

    The jog checker assumes one straight line per merge lane.  When a
    continuation runs straight along the lane through a merge, a collinear feeder
    sibling is pushed to an outboard slot and steps to it -- a legitimate
    displacement, not a trunk jog.  Returns True at the displaced (off-lane) end
    when another line runs straight along the lane there.
    """
    ends = (
        (edge.source, axis_split(primary_axis, rp.points[0])[1]),
        (edge.target, axis_split(primary_axis, rp.points[-1])[1]),
    )
    for b_id, drawn in ends:
        if abs(drawn - lane) < COORD_TOLERANCE:
            continue
        for sib in graph.station_lines(b_id):
            if sib != edge.line_id and _line_runs_lane_through(
                graph, route_by_edge, b_id, sib, primary_axis, lane
            ):
                return True
    return False


def check_trunk_continuation_drops_straight(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[TrunkContinuationJog]:
    """Return same-lane continuation edges whose route jogs off its lane.

    Within a section, an edge between two non-port stations sharing the
    section's lane-axis coordinate (X for TB/BT, Y for LR/RL) continues straight
    along the flow axis.  Its line must keep a constant lane coordinate -- a
    sibling peeling to another lane is a different edge, excluded by the
    shared-lane gate.  A jog means the continuing line's offset changed across
    the edge, which happens on TB/BT where the offset is reversed against a
    per-station bundle max that shrinks at a solo child (issue #929).
    """
    route_by_edge = {(rp.edge.source, rp.edge.target, rp.line_id): rp for rp in routes}
    violations: list[TrunkContinuationJog] = []
    for edge in graph.edges:
        src, tgt = graph.edge_endpoints(edge)
        if src.is_port or tgt.is_port:
            continue
        sec_id = src.section_id
        if sec_id is None or sec_id != tgt.section_id:
            continue
        section = graph.sections.get(sec_id)
        if section is None:
            continue
        # The jog is a property of a lane drawn reversed against a per-station
        # bundle max (the vertical-flow axis).  Sections that stack lanes on Y
        # (LR/RL) draw the lane un-reversed, and rail sections bake absolute
        # lane Ys, so neither exhibits it.
        if lanes_run_along_y(section.direction) or graph.is_rail_section(sec_id):
            continue
        primary_axis, _secondary_axis = AxisFrame.axes_for_direction(section.direction)
        src_lane = axis_split(primary_axis, (src.x, src.y))[1]
        tgt_lane = axis_split(primary_axis, (tgt.x, tgt.y))[1]
        if abs(src_lane - tgt_lane) >= COORD_TOLERANCE:
            continue
        rp = route_by_edge.get((edge.source, edge.target, edge.line_id))
        if rp is None or len(rp.points) < 2:
            continue
        lanes = [axis_split(primary_axis, pt)[1] for pt in rp.points]
        lane_lo, lane_hi = min(lanes), max(lanes)
        if lane_hi - lane_lo < COORD_TOLERANCE:
            continue
        if _displaced_by_collinear_trunk_owner(
            graph, route_by_edge, edge, rp, primary_axis, src_lane
        ):
            continue
        violations.append(
            TrunkContinuationJog(
                line_id=edge.line_id,
                source=edge.source,
                target=edge.target,
                section_id=sec_id,
                lane_lo=lane_lo,
                lane_hi=lane_hi,
            )
        )
    return violations


@dataclass(frozen=True)
class DoglegCrossesExemptTrunk:
    """A non-exempt trunk doglegged off an exempt run that crosses it.

    An ``normalize_exempt`` horizontal run (wrap / around-section loop) and a
    different line's bypass trunk share an inter-row channel within a bundle
    gap.  Cleared to one side they read as a tight parallel bundle; cleared to
    the wrong side the movable trunk's riser pierces the exempt run (and the
    exempt riser pierces the movable run), so the two colours cross twice
    instead of running parallel (issue #702).
    """

    line_id: str
    exempt_line: str
    edge: tuple[str, str]
    exempt_edge: tuple[str, str]
    x: float
    y: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"dogleg crossing: line {self.line_id!r} "
            f"({self.edge[0]}->{self.edge[1]}) crosses exempt trunk "
            f"{self.exempt_line!r} ({self.exempt_edge[0]}->"
            f"{self.exempt_edge[1]}) at ({self.x:.1f},{self.y:.1f}) instead of "
            f"running parallel above or below it"
        )


def _exempt_dogleg_crossing_forced(
    graph: MetroGraph | None, movable: HTrunkSeg, exempt: HTrunkSeg
) -> bool:
    """Whether no parallel lane clears *movable* off *exempt* crossing-free.

    Seated one corridor separation below or above the exempt run (each clamped
    to the inter-row gap), does a candidate placement of the trunk avoid the run?
    When both candidates cross -- the movable trunk enters the run's span from
    one side and leaves from the other -- the crossing is topological, not the
    wrong-side #702 landing the check exists to catch, so it is not flagged.
    """
    counter_running = (movable.xb > movable.xa) != (exempt.xb > exempt.xa)
    separation = cotravelling_lane_clearance(
        # Callers reach this helper only for distinct-line pairs (the guard
        # filters on edge.source, the remedy pass on line_id), so the movable
        # and exempt run never share a line.
        same_line=False,
        counter_running=counter_running,
        curve_radius=active_curve_radius(),
    )
    band = inter_row_gap_band(graph, movable.y) if graph is not None else None
    lanes = exempt_dogleg_lanes(movable, exempt, separation=separation, band=band)
    below_clear = lanes.below_ok and lanes.below_crossing is None
    above_clear = lanes.above_ok and lanes.above_crossing is None
    return not (below_clear or above_clear)


def check_no_dogleg_crosses_exempt_trunk(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[DoglegCrossesExemptTrunk]:
    """Return non-exempt trunks that cross an exempt trunk they bundle with.

    A movable bypass trunk nudged off an ``normalize_exempt`` run of a
    different line must clear to the side that keeps the two parallel; landing
    on the side whose riser pierces the exempt run trades one fused stroke for
    a double crossing (issue #702).  Only pairs sharing an inter-row channel
    (within ``2 * OFFSET_STEP`` in Y and overlapping in X) are considered, so a
    legitimate bundle a full gap apart never flags.  A trunk that transits the
    exempt run's span -- entering from one side and leaving on the other, so no
    parallel lane is crossing-free -- crosses of necessity and is exempt.
    """
    exempt = [
        (rp, rank, seg)
        for rp in routes
        if rp.is_inter_section and rp.normalize_exempt
        for rank, seg in iter_horizontal_trunks(rp)
    ]
    if not exempt:
        return []
    violations: list[DoglegCrossesExemptTrunk] = []
    k = {id(r): (r.edge.source, r.edge.target, r.line_id) for r in routes}
    forced = recorded_crossing_pairs(graph) if graph is not None else frozenset()
    for rp in routes:
        if not rp.is_inter_section or rp.normalize_exempt:
            continue
        for rank, seg in iter_horizontal_trunks(rp):
            for erp, exempt_rank, eseg in exempt:
                if erp.line_id == rp.line_id or (k[id(rp)], k[id(erp)]) in forced:
                    continue
                if abs(seg.y - eseg.y) >= 2 * OFFSET_STEP:
                    continue
                if seg.x_lo >= eseg.x_hi or eseg.x_lo >= seg.x_hi:
                    continue
                # A crossing between two trunks off one junction is a
                # shared-corner artifact, resolved per-crossing by the arc test
                # below; the forced-transit exemption is its complement, for the
                # distinct-source trunk that has to cross a run spanning it.
                if rp.edge.source != erp.edge.source and _exempt_dogleg_crossing_forced(
                    graph, seg, eseg
                ):
                    continue
                for pt in trunk_segment_crossings(seg, eseg):
                    if _same_source_corner_axis_contact(
                        rp,
                        rank,
                        seg,
                        erp,
                        exempt_rank,
                        eseg,
                        pt,
                    ):
                        continue
                    violations.append(
                        DoglegCrossesExemptTrunk(
                            line_id=rp.line_id,
                            exempt_line=erp.line_id,
                            edge=(rp.edge.source, rp.edge.target),
                            exempt_edge=(erp.edge.source, erp.edge.target),
                            x=pt[0],
                            y=pt[1],
                        )
                    )
    return violations


class _ResolvedCornerArc(NamedTuple):
    envelope: tuple[float, float, float, float]
    horizontal_ray: int
    vertical_ray: int


def _resolved_trunk_corner_arc(
    route: RoutedPath, trunk_rank: int, end_rank: int
) -> _ResolvedCornerArc | None:
    """Resolve one trunk-end corner into its rounded tangent envelope."""
    from nf_metro.layout.routing.corners import resolve_curve_radii

    corner_rank = trunk_rank + end_rank
    radius_rank = corner_rank - 1
    if not 0 < corner_rank < len(route.points) - 1:
        return None
    radii = resolve_curve_radii(route.points, route.curve_radii)
    if radius_rank < 0 or radius_rank >= len(radii):
        return None
    radius = radii[radius_rank]
    if radius <= COORD_TOLERANCE_FINE:
        return None

    previous = route.points[corner_rank - 1]
    corner = route.points[corner_rank]
    following = route.points[corner_rank + 1]
    adjacent = (previous, following)
    horizontal = [
        point
        for point in adjacent
        if abs(point[1] - corner[1]) <= COORD_TOLERANCE
        and abs(point[0] - corner[0]) > COORD_TOLERANCE
    ]
    vertical = [
        point
        for point in adjacent
        if abs(point[0] - corner[0]) <= COORD_TOLERANCE
        and abs(point[1] - corner[1]) > COORD_TOLERANCE
    ]
    if len(horizontal) != 1 or len(vertical) != 1:
        return None
    horizontal_point = horizontal[0]
    vertical_point = vertical[0]
    horizontal_ray = 1 if horizontal_point[0] > corner[0] else -1
    vertical_ray = 1 if vertical_point[1] > corner[1] else -1
    tangent_x = corner[0] + horizontal_ray * radius
    tangent_y = corner[1] + vertical_ray * radius
    return _ResolvedCornerArc(
        (
            min(corner[0], tangent_x),
            min(corner[1], tangent_y),
            max(corner[0], tangent_x),
            max(corner[1], tangent_y),
        ),
        horizontal_ray,
        vertical_ray,
    )


def _point_in_corner_arc_envelope(
    point: tuple[float, float], arc: _ResolvedCornerArc
) -> bool:
    x, y = point
    x_lo, y_lo, x_hi, y_hi = arc.envelope
    return (
        x_lo - COORD_TOLERANCE_FINE <= x <= x_hi + COORD_TOLERANCE_FINE
        and y_lo - COORD_TOLERANCE_FINE <= y <= y_hi + COORD_TOLERANCE_FINE
    )


def _same_source_corner_axis_contact(
    route: RoutedPath,
    trunk_rank: int,
    segment: HTrunkSeg,
    exempt_route: RoutedPath,
    exempt_trunk_rank: int,
    exempt_segment: HTrunkSeg,
    crossing: tuple[float, float],
) -> bool:
    """Whether rounded same-source corners remove a raw axis intersection.

    Both effective arcs must cover the raw intersection and turn away from one
    another from the same horizontal approach. Proximity without those resolved
    corner facts is a real crossing, not an exemption.
    """
    if route.edge.source != exempt_route.edge.source:
        return False

    x, y = crossing
    for end_rank, (route_x, exempt_x) in enumerate(
        (
            (segment.xa, exempt_segment.xa),
            (segment.xb, exempt_segment.xb),
        )
    ):
        raw_contacts = (
            (exempt_x, segment.y),
            (route_x, exempt_segment.y),
        )
        if not any(
            abs(x - contact_x) < COORD_TOLERANCE
            and abs(y - contact_y) < COORD_TOLERANCE
            for contact_x, contact_y in raw_contacts
        ):
            continue
        if abs(route_x - exempt_x) >= 2 * OFFSET_STEP:
            continue
        route_arc = _resolved_trunk_corner_arc(route, trunk_rank, end_rank)
        exempt_arc = _resolved_trunk_corner_arc(
            exempt_route, exempt_trunk_rank, end_rank
        )
        if route_arc is None or exempt_arc is None:
            continue
        if (
            route_arc.horizontal_ray != exempt_arc.horizontal_ray
            or route_arc.vertical_ray != -exempt_arc.vertical_ray
        ):
            continue
        if _point_in_corner_arc_envelope(
            crossing, route_arc
        ) and _point_in_corner_arc_envelope(crossing, exempt_arc):
            return True
    return False


def _merge_spans(spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Merge overlapping / touching ``(lo, hi)`` intervals into maximal runs."""
    out: list[tuple[float, float]] = []
    for lo, hi in sorted(spans):
        if out and lo <= out[-1][1] + COORD_TOLERANCE:
            out[-1] = (out[-1][0], max(out[-1][1], hi))
        else:
            out.append((lo, hi))
    return out


@dataclass(frozen=True)
class StackedElbowGraze:
    """Two opposing elbows in one inter-section gap whose corners graze.

    Two different lines descend the same gap in vertical risers that are
    *stacked* (their spans meet at one elbow band rather than running
    parallel), yet sit within ``BUNDLE_TO_BUNDLE_CLEARANCE`` of each other in
    X.  Their turning corners then overlap, so the elbow of one line touches
    the riser/elbow of the other instead of the two being distributed across
    the gap width.
    """

    line_a: str
    line_b: str
    edge_a: tuple[str, str]
    edge_b: tuple[str, str]
    x_a: float
    x_b: float
    y_overlap: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"stacked-elbow graze: risers of {self.line_a!r} "
            f"({self.edge_a[0]}->{self.edge_a[1]}) at x={self.x_a:.1f} and "
            f"{self.line_b!r} ({self.edge_b[0]}->{self.edge_b[1]}) at "
            f"x={self.x_b:.1f} overlap only {self.y_overlap:.1f}px in Y yet sit "
            f"{abs(self.x_a - self.x_b):.1f}px apart (< {BUNDLE_TO_BUNDLE_CLEARANCE}); "
            f"their opposing elbows graze instead of distributing across the gap"
        )


def check_stacked_elbow_clearance(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[StackedElbowGraze]:
    """Return stacked, non-parallel inter-section risers packed too tightly.

    Two vertical inter-section risers of different lines that merely *meet*
    at one elbow band - their Y spans overlap by less than
    ``min_corridor_y_overlap()`` - are not a parallel bundle: one is a deep
    descent landing on a lane the other then leaves.  When such a pair sits
    within ``BUNDLE_TO_BUNDLE_CLEARANCE`` in X, the corners off the two risers
    overlap and graze.  They must instead be distributed across the gap as
    separate corridors, which puts at least ``BUNDLE_TO_BUNDLE_CLEARANCE``
    between them.

    Risers that genuinely overlap in Y (a real parallel bundle) are exempt:
    their concentric corners are expected to nest at ``OFFSET_STEP``.  Risers
    sharing a source or target endpoint are exempt too: those are one fan-out
    or fan-in, whose branches legitimately stack at one elbow as they diverge
    from / converge on the shared node.

    Each line's vertical inter-section segments are first merged into maximal
    runs per X column, so a bundle whose riser is split into segments by
    intermediate corners is compared as one tall run (and so reads as a long
    parallel overlap, exempt) rather than as short segment fragments that
    could each show a spurious tiny overlap.
    """
    by_line_x: dict[tuple[str, float], list[tuple[float, float]]] = defaultdict(list)
    edge_of: dict[tuple[str, float], tuple[str, str]] = {}
    for rp in routes:
        if not rp.is_inter_section:
            continue
        pts = apply_route_offsets(rp, offsets)
        edge = (rp.edge.source, rp.edge.target)
        for p1, p2 in zip(pts, pts[1:]):
            axis, coord = _axis_aligned(p1, p2)
            if axis != "V":
                continue
            xkey = round(coord / COORD_TOLERANCE) * COORD_TOLERANCE
            lo, hi = sorted((p1[1], p2[1]))
            by_line_x[(rp.line_id, xkey)].append((lo, hi))
            edge_of[(rp.line_id, xkey)] = edge

    risers: list[tuple[str, tuple[str, str], float, float, float]] = []
    for (line_id, xkey), spans in by_line_x.items():
        for lo, hi in _merge_spans(spans):
            risers.append((line_id, edge_of[(line_id, xkey)], xkey, lo, hi))

    violations: list[StackedElbowGraze] = []
    for i in range(len(risers)):
        la, ea, xa, lo_a, hi_a = risers[i]
        for j in range(i + 1, len(risers)):
            lb, eb, xb, lo_b, hi_b = risers[j]
            if la == lb:
                continue
            if ea[0] == eb[0] or ea[1] == eb[1]:
                continue
            if abs(xa - xb) >= BUNDLE_TO_BUNDLE_CLEARANCE - COORD_TOLERANCE:
                continue
            overlap = min(hi_a, hi_b) - max(lo_a, lo_b)
            # Lower bound: the two risers must genuinely meet (a non-meeting
            # pair leaves a Y gap and so cannot graze); upper bound is the
            # parallel-run floor.
            if not (COORD_TOLERANCE < overlap < min_corridor_y_overlap()):
                continue
            violations.append(
                StackedElbowGraze(
                    line_a=la,
                    line_b=lb,
                    edge_a=ea,
                    edge_b=eb,
                    x_a=xa,
                    x_b=xb,
                    y_overlap=overlap,
                )
            )
    return violations


# ---------------------------------------------------------------------------
# Bundle-corner concentricity
# ---------------------------------------------------------------------------

# Arc-centre spread above this reads as a visible pinch/gap through the bend.
_CONCENTRIC_CENTRE_TOLERANCE = COORD_TOLERANCE
# A corner counts as wholesale-translated only when both flanking legs are
# offset from the bundle-mate by the same amount; a difference above this means
# one leg is pinned (a transition corner), where non-concentric is intended.
_WHOLESALE_LEG_TOLERANCE = COORD_TOLERANCE


@dataclass(frozen=True)
class NonConcentricCornerViolation:
    """A wholesale-translated bundle corner whose arcs don't share a centre.

    At a corner where the whole bend translates per line (both flanking legs
    offset by the same perpendicular distance), the bundle-mates' arcs must
    share a common centre so the inter-line gap stays constant through the
    bend.  ``centre_spread`` is the distance between the two arc centres;
    anything above tolerance pinches or gaps the bundle mid-curve.
    """

    edge_source: str
    edge_target: str
    line_a: str
    line_b: str
    corner_index: int
    corner_xy: tuple[float, float]
    centre_spread: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        cx, cy = self.corner_xy
        return (
            f"non-concentric bundle corner {self.edge_source!r}->"
            f"{self.edge_target!r} at ({cx:.1f},{cy:.1f}) "
            f"(corner #{self.corner_index}): lines {self.line_a!r} and "
            f"{self.line_b!r} translate the whole corner together yet their "
            f"arc centres are {self.centre_spread:.1f}px apart "
            f"(> {_CONCENTRIC_CENTRE_TOLERANCE:.1f}px) - the bundle pinches "
            f"through the bend.  Size the corner via "
            f"concentric_corner_radius(_at), not a hand-signed radius"
        )


def _arc_centre(
    corner: tuple[float, float],
    radius: float,
    turn_in: tuple[float, float],
    turn_out: tuple[float, float],
) -> tuple[float, float]:
    """Centre of the rounded-corner arc: ``corner + radius * (turn_out - turn_in)``."""
    ux = turn_out[0] - turn_in[0]
    uy = turn_out[1] - turn_in[1]
    return (corner[0] + radius * ux, corner[1] + radius * uy)


def _resolved_corner_radii(
    rp: RoutedPath, pts: list[tuple[float, float]]
) -> list[float]:
    """Effective (segment-clamped) radius at each corner of *pts*."""
    from nf_metro.layout.routing.corners import resolve_curve_radii

    return resolve_curve_radii(pts, rp.curve_radii)


class _CornerCohortKey(NamedTuple):
    kind: Literal["edge", "source", "target", "exit-plan"]
    owner: str
    target: str | None
    order: int | None
    reverse_order: int | None
    incoming: tuple[float, float]
    outgoing: tuple[float, float]


class _CornerObservation(NamedTuple):
    route: RoutedPath
    points: list[tuple[float, float]]
    rank: int
    incoming: tuple[float, float]
    outgoing: tuple[float, float]


def check_concentric_bundle_corners(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[NonConcentricCornerViolation]:
    """Return wholesale-translated bundle corners whose arcs aren't concentric.

    The correctness check the corner-radius *source* ratchet
    (``tests/test_corner_radius_ratchet.py``) explicitly cannot perform: a
    radius traceable to an approved helper can nest non-concentrically when the
    caller hand-picks the wrong sign.

    Corresponding corners are grouped by semantic edge position, shared source
    or target ownership, and explicit exit-turn plans.  Waypoint indices are
    local to each route and need not match.  Every corner is classified from
    the *final* offset-applied geometry: a corner is **wholesale-translated**
    (must be concentric) when the two flanking legs are each offset from the
    mate by the same perpendicular distance, and a **transition** corner
    (skipped) when one leg is pinned.  At a wholesale corner the two arc centres
    (``corner + radius * (turn_out - turn_in)``, using the segment-clamped
    radius) must coincide within tolerance; a larger spread is a visible pinch.
    """
    corner_cohorts: dict[_CornerCohortKey, list[_CornerObservation]] = defaultdict(list)
    for route in routes:
        points = apply_route_offsets(route, offsets)
        corners: list[tuple[int, tuple[float, float], tuple[float, float]]] = []
        for rank in range(1, len(points) - 1):
            if not is_orthogonal_turn(points[rank - 1], points[rank], points[rank + 1]):
                continue
            incoming = _segment_unit(points[rank - 1], points[rank])
            outgoing = _segment_unit(points[rank], points[rank + 1])
            assert incoming is not None and outgoing is not None
            corners.append((rank, incoming, outgoing))
        for order, (rank, incoming, outgoing) in enumerate(corners):
            observation = _CornerObservation(route, points, rank, incoming, outgoing)
            reverse_order = len(corners) - order - 1
            corner_cohorts[
                _CornerCohortKey(
                    "edge",
                    route.edge.source,
                    route.edge.target,
                    order,
                    reverse_order,
                    incoming,
                    outgoing,
                )
            ].append(observation)
            if order == 0:
                corner_cohorts[
                    _CornerCohortKey(
                        "source",
                        route.edge.source,
                        None,
                        None,
                        None,
                        incoming,
                        outgoing,
                    )
                ].append(observation)
            if reverse_order == 0:
                corner_cohorts[
                    _CornerCohortKey(
                        "target",
                        route.edge.target,
                        None,
                        None,
                        None,
                        incoming,
                        outgoing,
                    )
                ].append(observation)
            if (
                route.exit_turn_plan_id is not None
                and route.exit_turn_segment_rank == rank
            ):
                corner_cohorts[
                    _CornerCohortKey(
                        "exit-plan",
                        route.exit_turn_plan_id,
                        route.edge.source,
                        None,
                        None,
                        incoming,
                        outgoing,
                    )
                ].append(observation)

    candidate_pairs: dict[
        tuple[tuple[int, int], tuple[int, int]],
        tuple[_CornerObservation, _CornerObservation],
    ] = {}
    stable_routes = sorted(
        routes,
        key=lambda route: (
            route.edge.source,
            route.edge.target,
            route.line_id,
            route.route_system_id or "",
            route.emission_member_id or "",
            tuple(route.points),
        ),
    )
    route_order = {id(route): index for index, route in enumerate(stable_routes)}
    for cohort in corner_cohorts.values():
        for ai, observation_a in enumerate(cohort):
            for observation_b in cohort[ai + 1 :]:
                key_a = (route_order[id(observation_a.route)], observation_a.rank)
                key_b = (route_order[id(observation_b.route)], observation_b.rank)
                if key_a <= key_b:
                    candidate_pairs[key_a, key_b] = observation_a, observation_b
                else:
                    candidate_pairs[key_b, key_a] = observation_b, observation_a

    violations: list[NonConcentricCornerViolation] = []
    radii_by_route: dict[int, list[float]] = {}
    for observation_a, observation_b in candidate_pairs.values():
        route_a, points_a, rank_a, incoming, outgoing = observation_a
        route_b, points_b, rank_b, _incoming_b, _outgoing_b = observation_b
        radii_a = radii_by_route.get(id(route_a))
        if radii_a is None:
            radii_a = _resolved_corner_radii(route_a, points_a)
            radii_by_route[id(route_a)] = radii_a
        radii_b = radii_by_route.get(id(route_b))
        if radii_b is None:
            radii_b = _resolved_corner_radii(route_b, points_b)
            radii_by_route[id(route_b)] = radii_b
        translated = _translated_corner(
            points_a[rank_a],
            radii_a[rank_a - 1],
            points_b[rank_b],
            radii_b[rank_b - 1],
            incoming,
            outgoing,
        )
        if translated is not None and translated[2] > _CONCENTRIC_CENTRE_TOLERANCE:
            violations.append(
                NonConcentricCornerViolation(
                    edge_source=(
                        route_a.edge.source
                        if route_a.edge.source == route_b.edge.source
                        else "target seam"
                    ),
                    edge_target=(
                        route_a.edge.target
                        if route_a.edge.target == route_b.edge.target
                        else "source seam"
                    ),
                    line_a=route_a.line_id,
                    line_b=route_b.line_id,
                    corner_index=rank_a,
                    corner_xy=points_a[rank_a],
                    centre_spread=translated[2],
                )
            )
    return violations


_XY = tuple[float, float]


@dataclass(frozen=True)
class NonNestedCornerPair:
    """Two lines' corners that bend together a few lanes apart off one arc centre.

    The outer corner is the one farther from the shared bend's centre, so a
    concentric pair has ``outer_radius == inner_radius + lane_gap``.
    """

    outer_line: str
    outer_edge: tuple[str, str]
    outer_xy: tuple[float, float]
    outer_radius: float
    inner_line: str
    inner_edge: tuple[str, str]
    inner_xy: tuple[float, float]
    inner_radius: float
    lane_gap: float
    centre_spread: float

    def message(self) -> str:
        """Human-readable summary of the pair."""
        return (
            f"non-nested corners: {self.outer_line!r} "
            f"{self.outer_edge[0]!r}->{self.outer_edge[1]!r} at "
            f"({self.outer_xy[0]:.1f},{self.outer_xy[1]:.1f}) r="
            f"{self.outer_radius:.1f} bends {self.lane_gap:.1f}px outside "
            f"{self.inner_line!r} {self.inner_edge[0]!r}->{self.inner_edge[1]!r} "
            f"at ({self.inner_xy[0]:.1f},{self.inner_xy[1]:.1f}) r="
            f"{self.inner_radius:.1f}; their arc centres are "
            f"{self.centre_spread:.1f}px apart"
        )


def check_cross_edge_corners_concentric(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[NonNestedCornerPair]:
    """Return corner pairs of distinct lines that translate a bend together off-centre.

    Any two routes are compared, whatever edges they belong to, which is what
    sets this apart from :func:`check_concentric_bundle_corners`: corners on
    unrelated edges that turn the same way and nest as lanes of one bundle by
    :func:`~nf_metro.layout.routing.corners.bend_nests_across_edges`, the
    predicate the routing nests them by, must share an arc centre.  A corner
    traversed in the opposite direction shares the bend.  Each physical pair is
    reported once, however many same-line routes overlay either corner.
    """
    from nf_metro.layout.routing.corners import bend_nests_across_edges

    offset_step = graph_offset_step(graph)
    by_bend: defaultdict[_XY, list[tuple[RoutedPath, list[_XY], float, _XY, _XY]]] = (
        defaultdict(list)
    )
    for route in routes:
        points = apply_route_offsets(route, offsets)
        radii = _resolved_corner_radii(route, points)
        for rank in range(1, len(points) - 1):
            if not is_orthogonal_turn(points[rank - 1], points[rank], points[rank + 1]):
                continue
            incoming = _segment_unit(points[rank - 1], points[rank])
            outgoing = _segment_unit(points[rank], points[rank + 1])
            assert incoming is not None and outgoing is not None
            bend = (outgoing[0] - incoming[0], outgoing[1] - incoming[1])
            by_bend[bend].append(
                (
                    route,
                    points[rank - 1 : rank + 2],
                    radii[rank - 1],
                    incoming,
                    outgoing,
                )
            )

    found: dict[frozenset[tuple[str, float, float]], NonNestedCornerPair] = {}
    for bend, corners in by_bend.items():
        for index, (route_a, corner_a, radius_a, incoming, outgoing) in enumerate(
            corners
        ):
            for route_b, corner_b, radius_b, _incoming, _outgoing in corners[
                index + 1 :
            ]:
                if route_a.line_id == route_b.line_id or not bend_nests_across_edges(
                    corner_a, corner_b, incoming, outgoing, offset_step
                ):
                    continue
                point_a, point_b = corner_a[1], corner_b[1]
                lane_gap = abs(point_b[0] - point_a[0])
                translated = _translated_corner(
                    point_a, radius_a, point_b, radius_b, incoming, outgoing
                )
                if translated is None or translated[2] <= _CONCENTRIC_CENTRE_TOLERANCE:
                    continue
                key = frozenset(
                    (
                        (route_a.line_id, round(point_a[0], 1), round(point_a[1], 1)),
                        (route_b.line_id, round(point_b[0], 1), round(point_b[1], 1)),
                    )
                )
                if key in found:
                    continue
                toward_centre = (point_b[0] - point_a[0]) * bend[0] + (
                    point_b[1] - point_a[1]
                ) * bend[1]
                outer, inner = (
                    ((route_a, point_a, radius_a), (route_b, point_b, radius_b))
                    if toward_centre > 0
                    else ((route_b, point_b, radius_b), (route_a, point_a, radius_a))
                )
                found[key] = NonNestedCornerPair(
                    outer_line=outer[0].line_id,
                    outer_edge=(outer[0].edge.source, outer[0].edge.target),
                    outer_xy=outer[1],
                    outer_radius=outer[2],
                    inner_line=inner[0].line_id,
                    inner_edge=(inner[0].edge.source, inner[0].edge.target),
                    inner_xy=inner[1],
                    inner_radius=inner[2],
                    lane_gap=lane_gap,
                    centre_spread=translated[2],
                )
    return list(found.values())


def _fan_corner_observations(
    route: RoutedPath, points: list[tuple[float, float]]
) -> list[_CornerObservation]:
    """Interior orthogonal-turn corners of *points*, minus the exit-turn corner.

    ``_settled_exit_turns`` anchors a route's own exit-turn corner, so it is not
    a re-derivable member of any concentric fan and is left out here.
    """
    corners: list[_CornerObservation] = []
    for rank in range(1, len(points) - 1):
        if route.exit_turn_segment_rank == rank:
            continue
        if not is_orthogonal_turn(points[rank - 1], points[rank], points[rank + 1]):
            continue
        incoming = _segment_unit(points[rank - 1], points[rank])
        outgoing = _segment_unit(points[rank], points[rank + 1])
        assert incoming is not None and outgoing is not None
        corners.append(_CornerObservation(route, points, rank, incoming, outgoing))
    return corners


def concentric_corner_fans(
    routes: list[RoutedPath],
    offsets: Mapping[tuple[str, str], float],
) -> list[list[_CornerObservation]]:
    """Group concentric bundle corners into fans by shared arc centre.

    A *fan* is a maximal set of interior corners that turn the same way and share
    one arc centre.  Because a 90-degree corner's arc centre is ``corner +
    radius * (turn_out - turn_in)``, two corners coincide there only when they
    translate the whole corner together along the turn diagonal and nest one
    concentric family -- a transition corner (one leg pinned) lands on its own
    centre and drops out.  Grouping on the centre alone unifies a fan across any
    number of edges, so a bundle converging on a shared junction from sibling
    edges reads as one fan at every corner it turns together, not just its first
    and last.  Each route's own exit-turn corner is excluded (anchored
    separately).  Only fans spanning two or more distinct lines -- the ones whose
    innermost lane the corner radius floor governs -- are returned.

    This is the single definition of "one concentric fan" shared by the
    re-anchoring pass that seats each innermost lane at the floor and the oracle
    that checks it did.
    """
    observations: list[_CornerObservation] = []
    centres: list[tuple[float, float]] = []
    for route in routes:
        points = apply_route_offsets(route, offsets)
        resolved: list[float] | None = None
        for observation in _fan_corner_observations(route, points):
            if resolved is None:
                resolved = _resolved_corner_radii(route, points)
            index = observation.rank - 1
            if index >= len(resolved):
                continue
            observations.append(observation)
            centres.append(
                _arc_centre(
                    observation.points[observation.rank],
                    resolved[index],
                    observation.incoming,
                    observation.outgoing,
                )
            )

    cells: dict[
        tuple[tuple[float, float], tuple[float, float], int, int], list[int]
    ] = defaultdict(list)
    for i, (observation, centre) in enumerate(zip(observations, centres)):
        cells[
            (
                observation.incoming,
                observation.outgoing,
                round(centre[0]),
                round(centre[1]),
            )
        ].append(i)

    parent = list(range(len(observations)))

    def find(node: int) -> int:
        root = node
        while parent[root] != root:
            root = parent[root]
        while parent[node] != root:
            parent[node], node = root, parent[node]
        return root

    def union(a: int, b: int) -> None:
        parent[find(a)] = find(b)

    for (incoming, outgoing, ix, iy), indices in cells.items():
        for other in indices[1:]:
            union(indices[0], other)
        # A centre rounded to the cell boundary can land one cell over from a
        # concentric mate, so bridge the eight neighbours within tolerance.
        for offset_x in (-1, 0, 1):
            for offset_y in (-1, 0, 1):
                if offset_x == 0 and offset_y == 0:
                    continue
                neighbour = cells.get(
                    (incoming, outgoing, ix + offset_x, iy + offset_y)
                )
                if not neighbour:
                    continue
                base = centres[indices[0]]
                for other in neighbour:
                    if math.dist(base, centres[other]) <= _CONCENTRIC_CENTRE_TOLERANCE:
                        union(indices[0], other)

    components: dict[int, list[_CornerObservation]] = defaultdict(list)
    for i, observation in enumerate(observations):
        components[find(i)].append(observation)

    return [
        component
        for component in components.values()
        if len({observation.route.line_id for observation in component}) >= 2
    ]


@dataclass(frozen=True)
class SubFloorBundleCorner:
    """A concentric bundle fan seats its innermost lane off the corner radius.

    A bundle of ``n`` lines nesting one lane-step apart draws one radius set at
    every 90-degree turn it makes together -- the corner radius for the innermost
    line of that turn, one step wider for each line further out -- and only
    reassigns which line is innermost as the turn direction flips.  Anchoring the
    fan's *reference* line rather than its *tightest* line at the floor shifts the
    whole nest uniformly, seating the innermost lane off the corner radius -- above
    it when the reference line is interior, below it when the anchor is an inside
    lane.  The innermost resolved radius must equal the corner radius exactly.

    Runway-clamped corners (the resolved radius falls short of the route's
    declared radius because a short leg cannot fit it) are excluded: that shrink
    is a geometric necessity, not a sizing defect.
    """

    edge_source: str
    edge_target: str
    corner_index: int
    radii: tuple[float, ...]

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"concentric fan {self.edge_source!r}->{self.edge_target!r} corner "
            f"{self.corner_index} draws radii {list(self.radii)}, seating its "
            f"innermost lane at {min(self.radii):.0f} rather than "
            f"the corner radius {active_curve_radius():.0f}"
        )


def check_bundle_corner_radius_floor(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[SubFloorBundleCorner]:
    """Return concentric bundle fans whose innermost lane is off the corner radius.

    A corpus oracle over bundle radius sizing rather than a render guard: an
    off-floor arc renders without aborting (a pinch or slack, not undrawable
    geometry), so promoting it to an always-on render abort would fail maps that
    are imperfect rather than broken.

    Each fan is the full cross-edge set of corners that turn together and share
    an arc centre (see :func:`concentric_corner_fans`), so a bundle whose true
    innermost lane lives on a sibling edge is judged whole rather than as a
    per-edge fragment.  Every such fan must seat its innermost lane at
    the corner radius exactly.
    """
    violations: list[SubFloorBundleCorner] = []
    for fan in concentric_corner_fans(routes, offsets):
        members: list[tuple[_CornerObservation, float]] = []
        runway_clamped = False
        for observation in fan:
            resolved = _resolved_corner_radii(observation.route, observation.points)
            index = observation.rank - 1
            if index >= len(resolved):
                runway_clamped = True
                break
            declared = observation.route.curve_radii
            declared_radius = (
                declared[index]
                if declared is not None and index < len(declared)
                else active_curve_radius()
            )
            # A corner drawing short of its declared radius is runway-clamped, a
            # geometric limit rather than a sizing choice this oracle governs.
            if resolved[index] < declared_radius - COORD_TOLERANCE:
                runway_clamped = True
                break
            members.append((observation, resolved[index]))
        if runway_clamped or not members:
            continue
        innermost = min(radius for _observation, radius in members)
        if abs(innermost - active_curve_radius()) <= COORD_TOLERANCE:
            continue
        witness = min(members, key=lambda member: member[1])[0]
        radii = tuple(sorted(round(radius, 1) for _observation, radius in members))
        violations.append(
            SubFloorBundleCorner(
                witness.route.edge.source,
                witness.route.edge.target,
                witness.rank,
                radii,
            )
        )
    return violations


@dataclass(frozen=True)
class NonStandardSourceCornerViolation:
    """A bundled planned source corner lacks reproducible standard inputs."""

    edge: tuple[str, str]
    line_id: str
    corner_index: int
    detail: str

    def message(self) -> str:
        return (
            f"planned source bundle corner {self.edge[0]!r}->{self.edge[1]!r} "
            f"line {self.line_id!r} at index {self.corner_index} {self.detail}"
        )


def check_standard_source_bundle_corner_inputs(
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[NonStandardSourceCornerViolation]:
    """Require every multi-member planned source turn to state standard inputs."""
    from nf_metro.layout.routing.corners import concentric_corner_radius_at

    cohorts: dict[tuple[str, str], list[RoutedPath]] = defaultdict(list)
    for route in routes:
        if (
            route.exit_turn_plan_id is not None
            and route.exit_turn_segment_rank is not None
        ):
            cohorts[route.exit_turn_plan_id, route.edge.source].append(route)

    violations: list[NonStandardSourceCornerViolation] = []
    for cohort in cohorts.values():
        if len(cohort) < 2:
            continue
        for route in cohort:
            rank = route.exit_turn_segment_rank
            assert rank is not None
            radius_index = rank - 1
            points = apply_route_offsets(route, offsets)
            radii = _resolved_corner_radii(route, points)
            inputs = route.concentric_corner_offsets_by_segment.get(rank)
            bases = route.concentric_corner_bases_by_segment.get(rank)
            if (
                route.curve_radii is None
                or radius_index >= len(radii)
                or inputs is None
                or bases is None
                or inputs[0] is None
                or bases[0] is None
            ):
                violations.append(
                    NonStandardSourceCornerViolation(
                        (route.edge.source, route.edge.target),
                        route.line_id,
                        radius_index,
                        "has no complete standard radius calculation",
                    )
                )
                continue
            previous, corner, following = points[radius_index : radius_index + 3]
            expected = concentric_corner_radius_at(
                previous, corner, following, inputs[0], bases[0]
            )
            if abs(radii[radius_index] - expected) > COORD_TOLERANCE_FINE:
                violations.append(
                    NonStandardSourceCornerViolation(
                        (route.edge.source, route.edge.target),
                        route.line_id,
                        radius_index,
                        f"draws radius {radii[radius_index]:.1f} but its "
                        f"standard inputs resolve to {expected:.1f}",
                    )
                )
    return violations


class FanOpeningFailure(str, Enum):
    """Why a structurally expected fan opening has no usable first turn."""

    DEGENERATE = "degenerate"
    NON_CARDINAL = "non-cardinal"
    WRONG_AXIS = "wrong-axis"
    MALFORMED = "malformed"


@dataclass(frozen=True)
class FanOpeningGeometryViolation:
    """A semantic fan member cannot form the expected orthogonal opening."""

    junction_id: str
    target_id: str
    line_id: str
    failure: FanOpeningFailure

    def message(self) -> str:
        return (
            f"fan-out junction {self.junction_id!r}: line {self.line_id!r} to "
            f"{self.target_id!r} has a {self.failure.value} opening"
        )


def _translated_corner(
    point_a: tuple[float, float],
    radius_a: float,
    point_b: tuple[float, float],
    radius_b: float,
    incoming: tuple[float, float],
    outgoing: tuple[float, float],
) -> tuple[tuple[float, float], tuple[float, float], float] | None:
    """Resolve corresponding arc centres when both flanking legs translate."""
    from nf_metro.layout.routing.corners import wholesale_corner_translation

    if not wholesale_corner_translation(
        point_a, point_b, incoming, outgoing, _WHOLESALE_LEG_TOLERANCE
    ):
        return None
    centre_a = _arc_centre(point_a, radius_a, incoming, outgoing)
    centre_b = _arc_centre(point_b, radius_b, incoming, outgoing)
    return (
        centre_a,
        centre_b,
        math.hypot(centre_a[0] - centre_b[0], centre_a[1] - centre_b[1]),
    )


def _pair_corner_violation(
    src_id: str,
    tgt_id: str,
    ra: RoutedPath,
    pa: list[tuple[float, float]],
    radii_a: list[float],
    rb: RoutedPath,
    pb: list[tuple[float, float]],
    radii_b: list[float],
) -> NonConcentricCornerViolation | None:
    """First non-concentric wholesale corner between two bundled routes."""
    for k in range(1, len(pa) - 1):
        turn_in = _segment_unit(pa[k - 1], pa[k])
        turn_out = _segment_unit(pa[k], pa[k + 1])
        if turn_in is None or turn_out is None:
            continue
        # Real 90-degree turn only: a straight pass-through has turn_out == turn_in
        # so (turn_out - turn_in) is zero and the centre test is degenerate.
        if (
            abs(turn_in[0] * turn_out[0] + turn_in[1] * turn_out[1])
            > COORD_TOLERANCE_FINE
        ):
            continue
        if k - 1 >= len(radii_a) or k - 1 >= len(radii_b):
            continue
        translated = _translated_corner(
            pa[k], radii_a[k - 1], pb[k], radii_b[k - 1], turn_in, turn_out
        )
        if translated is not None and translated[2] > _CONCENTRIC_CENTRE_TOLERANCE:
            return NonConcentricCornerViolation(
                edge_source=src_id,
                edge_target=tgt_id,
                line_a=ra.line_id,
                line_b=rb.line_id,
                corner_index=k,
                corner_xy=pa[k],
                centre_spread=translated[2],
            )
    return None


@dataclass(frozen=True)
class CoincidentCornerRadiusViolation:
    """Two same-line routes turning at one vertex with unequal corner radii.

    Same-line legs fused onto one channel share the turn vertex ``corner_xy``
    and continue as a single stroke,
    yet each carries its own resolved corner radius (``radius_a`` vs
    ``radius_b``).  Drawn independently the two arcs nest concentrically a few
    pixels apart -- a doubled corner where one clean turn should be.  This is the
    coincident-corner case :func:`check_concentric_bundle_corners` skips (it
    tests *offset* bundle-mates, which nest by design; two legs sharing the exact
    vertex carry no offset to nest).
    """

    line_id: str
    corner_xy: tuple[float, float]
    edge_a: tuple[str, str]
    edge_b: tuple[str, str]
    radius_a: float
    radius_b: float

    def message(self) -> str:
        return (
            f"line {self.line_id}: coincident turn at "
            f"({self.corner_xy[0]:.1f}, {self.corner_xy[1]:.1f}) draws radius "
            f"{self.radius_a:.1f} ({self.edge_a[0]}->{self.edge_a[1]}) and "
            f"{self.radius_b:.1f} ({self.edge_b[0]}->{self.edge_b[1]}) - a fused "
            f"same-line stroke doubles at the corner"
        )


def check_coincident_corner_radii(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[CoincidentCornerRadiusViolation]:
    """Return same-line turns shared by two routes that draw as two corners.

    Classifies every turn on the *final* offset-applied geometry and buckets it
    by ``(line, vertex)``.  Concentrically nested bundle-mates sit
    ``OFFSET_STEP`` apart in separate buckets; only legs sharing the vertex
    within a pixel land together, and those are one stroke.  At a right-angle
    turn their resolved (segment-clamped) radii must match.  A diagonal turn is
    bucketed by each leg's direction too, and its legs sharing that leg must
    meet it where their curves leave it, one radius past (or before) the
    vertex, at one point.  A disagreement is a doubled corner.
    """
    buckets: dict[
        tuple[object, ...], list[tuple[RoutedPath, tuple[float, float], float, float]]
    ] = defaultdict(list)
    for r in routes:
        pts = apply_route_offsets(r, offsets)
        if len(pts) < 3:
            continue
        radii = _resolved_corner_radii(r, pts)
        for k in range(1, min(len(pts) - 1, len(radii) + 1)):
            prev, corner, nxt = pts[k - 1], pts[k], pts[k + 1]
            at = (r.line_id, round(corner[0]), round(corner[1]))
            arm = radii[k - 1]
            if is_orthogonal_turn(prev, corner, nxt):
                buckets[at].append((r, corner, arm, arm))
                continue
            units = turn_unit_vectors(prev, corner, nxt)
            if units is None:
                continue
            u_in, u_out = units
            for side, leg, sign in (("in", u_in, -1.0), ("out", u_out, 1.0)):
                meets = corner[0] * leg[0] + corner[1] * leg[1] + sign * arm
                buckets[(*at, side, leg_key(leg))].append((r, corner, arm, meets))

    violations: list[CoincidentCornerRadiusViolation] = []
    for members in buckets.values():
        if len(members) < 2:
            continue
        lo = min(members, key=lambda m: m[3])
        hi = max(members, key=lambda m: m[3])
        if hi[3] - lo[3] > COORD_TOLERANCE:
            violations.append(
                CoincidentCornerRadiusViolation(
                    line_id=lo[0].line_id,
                    corner_xy=lo[1],
                    edge_a=(lo[0].edge.source, lo[0].edge.target),
                    edge_b=(hi[0].edge.source, hi[0].edge.target),
                    radius_a=lo[2],
                    radius_b=hi[2],
                )
            )
    return violations


@dataclass(frozen=True)
class PerpEntryBoundaryViolation:
    """A line that reverses lateral direction crossing a perpendicular port.

    At a shared TOP/BOTTOM entry port, the inter-section approach lands at
    ``approach_x`` while the same line's intra-section drop departs at
    ``departure_x``.  When these disagree the line jogs onto the port marker
    and back off it - an S-cusp on the section boundary.  ``port_y`` is the
    boundary the two crossings straddle.
    """

    port_id: str
    line_id: str
    approach_x: float
    departure_x: float
    port_y: float

    def message(self) -> str:
        return (
            f"perp entry port {self.port_id} line {self.line_id}: approach "
            f"crosses boundary y={self.port_y:.1f} at x={self.approach_x:.1f} "
            f"but departure leaves at x={self.departure_x:.1f} "
            f"(lateral reversal at boundary)"
        )


def _boundary_crossing_x(
    points: list[tuple[float, float]], port_y: float, *, approach: bool
) -> float | None:
    """X of the vertical leg by which a route touches a perpendicular port.

    A route into the port (``approach``) reaches ``port_y`` with its last
    vertical segment; a route out of it (departure) leaves ``port_y`` with its
    first vertical segment.  Either way the line crosses the boundary at that
    segment's X.  A horizontal jog onto the port marker is the segment *after*
    (approach) or *before* (departure) this leg, so it does not mask the true
    crossing X.  Returns ``None`` when no vertical leg touches the boundary.
    """
    segments = list(zip(points, points[1:]))
    if approach:
        segments = list(reversed(segments))
    for (x1, y1), (x2, y2) in segments:
        touches_boundary = min(abs(y1 - port_y), abs(y2 - port_y)) <= COORD_TOLERANCE
        if (
            touches_boundary
            and abs(x2 - x1) <= COORD_TOLERANCE
            and abs(y2 - y1) > COORD_TOLERANCE
        ):
            return x1
    return None


def check_perp_entry_boundary_consistent(
    graph: MetroGraph,
    routes: list[RoutedPath],
) -> list[PerpEntryBoundaryViolation]:
    """Return lines that reverse lateral direction crossing a perp entry port.

    For each TOP/BOTTOM entry port, a line that *approaches* via an
    inter-section route and *continues* via an intra-section drop must cross the
    section boundary at one consistent per-line X: the approach's vertical leg
    into the boundary and the departure's vertical leg out of it must share that
    X.  A mismatch is the boundary jitter where the line lands on the port
    marker, then re-fans off it.  Merge ports with more than one approach for a
    line are exempt: those feeders genuinely converge, so a single crossing X is
    not defined.
    """
    approaches: dict[tuple[str, str], list[RoutedPath]] = defaultdict(list)
    departures: dict[tuple[str, str], RoutedPath] = {}
    for r in routes:
        if len(r.points) < 2:
            continue
        approaches[(r.edge.target, r.line_id)].append(r)
        departures.setdefault((r.edge.source, r.line_id), r)

    violations: list[PerpEntryBoundaryViolation] = []
    for pid, port in graph.ports.items():
        if not port.is_entry or port.side not in (PortSide.TOP, PortSide.BOTTOM):
            continue
        pst = graph.stations.get(pid)
        if pst is None:
            continue
        for line_id in graph.station_lines(pid):
            feeders = approaches.get((pid, line_id), [])
            departure = departures.get((pid, line_id))
            if len(feeders) != 1 or departure is None:
                continue
            ax = _boundary_crossing_x(feeders[0].points, pst.y, approach=True)
            dx = _boundary_crossing_x(departure.points, pst.y, approach=False)
            if ax is None or dx is None:
                continue
            if abs(ax - dx) > COORD_TOLERANCE:
                violations.append(
                    PerpEntryBoundaryViolation(pid, line_id, ax, dx, pst.y)
                )
    return violations


def _segment_unit(
    p1: tuple[float, float], p2: tuple[float, float]
) -> tuple[float, float] | None:
    """Unit travel vector for an axis-aligned segment.

    Returns ``None`` for a sub-pixel segment or a diagonal one (both axes
    significant): concentric nesting is defined only for the orthogonal
    horizontal/vertical legs of a 90-degree bend, so a diagonal leg carries no
    corner to test.
    """
    dx = p2[0] - p1[0]
    dy = p2[1] - p1[1]
    if abs(dx) < _MIN_SEGMENT_LENGTH and abs(dy) < _MIN_SEGMENT_LENGTH:
        return None
    if min(abs(dx), abs(dy)) > COORD_TOLERANCE:
        return None  # diagonal: not an orthogonal corner leg
    if abs(dx) >= abs(dy):
        return (1.0 if dx > 0 else -1.0, 0.0)
    return (0.0, 1.0 if dy > 0 else -1.0)


# A merge branch endpoint farther than this from the converging structure
# (its trunk, the merge junction, or the entry port) reads as a stub hanging
# in open space rather than a route that joins the trunk.  Two corner radii
# of slack covers the branch's turn-in arc and per-line bundle offsets; a real
# desync between the branch drop level and the trunk channel is an order of
# magnitude larger.
def _merge_branch_hang_tol() -> float:
    return 2 * active_curve_radius()


@dataclass
class MergeBranchHang:
    """A merge feeder route that terminates disconnected from the trunk.

    At a reconvergence merge, the non-trunk feeders ("branches") descend to
    the trunk's bypass channel and turn into it.  When the branch's drop
    level disagrees with the channel the trunk route actually runs, the
    branch ends in open space, hundreds of pixels from the trunk it should
    join.  ``gap`` is the distance from the branch endpoint to the nearest
    converging structure (a sibling feeder's path, the merge junction, or
    the entry port).
    """

    merge_id: str
    line_id: str
    source: str
    endpoint: tuple[float, float]
    gap: float

    def message(self) -> str:
        return (
            f"merge {self.merge_id!r}: feeder {self.line_id!r} from "
            f"{self.source!r} ends at "
            f"({self.endpoint[0]:.1f},{self.endpoint[1]:.1f}), {self.gap:.1f}px "
            f"from the trunk it should join -- a route hanging in open space"
        )


_FAN_IN_DIVERGENCE_SPREAD_TOL = 16.0
"""Slack allowed between sibling branches' fan-in divergence positions.

Each leg's divergence carries that leg's own bundle offset and the nesting
stagger that keeps a bundle's diagonals parallel through the turn, so the seats
scatter by one offset step even when a single hub sets all of them: the widest a
shipped fixture draws is 12.8px, on a two-branch diamond.  A seat measured from
the branch instead scatters by the spread of the branch labels' half-widths,
which starts around 20px for labels of ordinary length and grows with them.
"""


@dataclass(frozen=True)
class RaggedFanInDivergence:
    """A join hub whose branches peel off for it at scattered positions."""

    join_id: str
    line_id: str
    divergences: tuple[tuple[str, float], ...]

    @property
    def spread(self) -> float:
        """Distance between the earliest and latest branch divergence."""
        xs = [x for _, x in self.divergences]
        return max(xs) - min(xs)

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        seats = ", ".join(f"{sid}@{x:.1f}" for sid, x in self.divergences)
        return (
            f"join {self.join_id!r} on line {self.line_id!r}: its branches peel "
            f"off across {self.spread:.1f}px ({seats}) -- every branch of one "
            f"diamond must diverge off the join hub, at one shared position"
        )


def _peels_between_hubs(
    graph: MetroGraph, branch: Station, in_edge: Edge, out_edge: Edge
) -> bool:
    """Whether one line carries *branch* from a fork hub to a join hub, peeled.

    Peeled means the branch sits off both hubs' rows, so its run is bounded by a
    convergence diagonal on one side and a divergence diagonal on the other; a
    branch sharing a hub's row draws one straight run with no transition to seat.
    A port is a section boundary rather than a hub -- its lateral spread sets the
    transition, not a fork/join reservation -- so a port-bounded pass-through does
    not qualify.
    """
    fork = graph.stations.get(in_edge.source)
    join = graph.stations.get(out_edge.target)
    if fork is None or join is None or fork.is_port or join.is_port:
        return False
    return (
        out_edge.line_id == in_edge.line_id
        and fork.section_id == branch.section_id == join.section_id
        and abs(branch.y - fork.y) > COORD_TOLERANCE
        and abs(branch.y - join.y) > COORD_TOLERANCE
        and len(graph.edges_from(fork.id)) >= 2
        and len(graph.edges_to(join.id)) >= 2
    )


def _diamond_branch_legs(graph: MetroGraph) -> Iterator[tuple[Station, Edge]]:
    """Yield ``(branch, out_edge)`` per peeled branch of a symmetric diamond."""
    if graph.diamond_style != "symmetric":
        return
    for branch in graph.stations.values():
        section = graph.sections.get(branch.section_id or "")
        if section is None or not lanes_run_along_y(section.direction):
            continue
        if branch.is_port or branch.is_hidden or branch.off_track:
            continue
        for in_edge in graph.edges_to(branch.id):
            for out_edge in graph.edges_from(branch.id):
                if _peels_between_hubs(graph, branch, in_edge, out_edge):
                    yield branch, out_edge


def _flat_run_end(pts: list[tuple[float, float]], *, from_start: bool) -> float | None:
    """The x where the flat run at one end of *pts* leaves that end's level.

    Reads the drawn polyline rather than the station, so the level compared is
    the bundle lane the stroke actually rides.  ``None`` when the whole polyline
    is flat, which leaves no diagonal to have been seated.
    """
    if len(pts) < 2:
        return None
    walk = pts if from_start else pts[::-1]
    level = walk[0][1]
    last = walk[0][0]
    for x, y in walk[1:]:
        if abs(y - level) > COORD_TOLERANCE:
            return last
        last = x
    return None


def check_diamond_fan_in_diverges_together(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[RaggedFanInDivergence]:
    """Return join hubs whose diamond branches peel off at scattered positions.

    Every branch of one diamond crosses the same column gap to reach the join
    hub, so the hub's reservation is what sets where each peels off and they leave
    together: one fan, arriving at one point.  A divergence measured from the
    branch instead -- past its own name label, so the diagonal clears the text --
    puts each row at a different place, scattered by that row's label width, and
    the convergence stops reading as a fan.  Such a seat also lies inside the
    label's x-extent, leaving the strike-clearance loop a strike to grow runway
    columns against.

    Scoped to the peeled branches of one diamond (see
    :func:`_diamond_branch_legs`), the only set sharing both hubs and therefore
    the gap their seats are reserved in.  A leg drawing no diagonal seated no
    transition, so it is left out rather than reported.
    """
    by_key = {(r.edge.source, r.edge.target, r.line_id): r for r in routes}
    seats: dict[tuple[str, str], list[tuple[str, float]]] = defaultdict(list)
    for branch, out_edge in _diamond_branch_legs(graph):
        leg = by_key.get((out_edge.source, out_edge.target, out_edge.line_id))
        if leg is None:
            continue
        divergence = _flat_run_end(apply_route_offsets(leg, offsets), from_start=True)
        if divergence is None:
            continue
        seats[out_edge.target, out_edge.line_id].append((branch.id, divergence))

    violations: list[RaggedFanInDivergence] = []
    for (join_id, line_id), found in sorted(seats.items()):
        if len(found) < 2:
            continue
        ragged = RaggedFanInDivergence(
            join_id=join_id,
            line_id=line_id,
            divergences=tuple(sorted(found)),
        )
        if ragged.spread > _FAN_IN_DIVERGENCE_SPREAD_TOL:
            violations.append(ragged)
    return violations


@dataclass(frozen=True)
class MergeFeederOffTrunk:
    """A merge feeder that stops beside the trunk instead of on it.

    The precision counterpart of :class:`MergeBranchHang`, which reports a
    feeder stranded in open space.  A terminus only a few pixels off the trunk
    clears that report and draws a stub with a visible stroke cap.  Two shapes
    do: a landing on a parallel lane an offset step off the trunk's centreline,
    where the two strokes read as a smear rather than a junction; and a tail
    carried past the trunk's own corner, where the run it was meant to overlap
    has turned away and the overshoot lies over nothing.  ``gap`` is the
    distance from the feeder's terminus to the nearest point of the structure
    it converges on.
    """

    merge_id: str
    line_id: str
    source: str
    endpoint: tuple[float, float]
    gap: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"merge {self.merge_id!r}: feeder {self.line_id!r} from "
            f"{self.source!r} terminates at "
            f"({self.endpoint[0]:.1f},{self.endpoint[1]:.1f}), {self.gap:.1f}px "
            f"off the trunk it converges on -- a feeder must end ON the trunk's "
            f"centreline, at or before the trunk's own corner"
        )


_FeederPolylines = list[tuple[Edge, list[tuple[float, float]]]]


def _iter_merge_convergences(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> Iterator[tuple[str, Station, Station, _FeederPolylines]]:
    """Yield ``(merge_id, merge_station, entry_port, feeder_polylines)`` per merge.

    The shared reading for both merge-endpoint checks: a reconvergence merge has
    at least two feeders and one entry-port successor, and each feeder is read as
    the offset-applied geometry actually drawn for it.  Merges that are not a
    reconvergence, or whose markers are missing, are skipped.
    """
    by_key = {(r.edge.source, r.edge.target, r.line_id): r for r in routes}
    topology = build_route_topology_query(graph)
    merge_ports: tuple[tuple[str, str | None], ...] = (
        tuple(
            (convergence.junction_id, convergence.entry_port_id)
            for convergence in topology.convergences
        )
        if topology is not None
        else tuple(
            (merge_id, convergence_entry_port_id(graph, merge_id))
            for merge_id in convergence_junction_ids(graph)
        )
    )
    for merge_id, entry_port_id in merge_ports:
        feeders = list(graph.edges_to(merge_id))
        entry_port = (
            graph.stations.get(entry_port_id) if entry_port_id is not None else None
        )
        merge_st = graph.stations.get(merge_id)
        if len(feeders) < 2 or entry_port is None or merge_st is None:
            continue
        polylines = [
            (e, apply_route_offsets(r, offsets))
            for e in feeders
            if (r := by_key.get((e.source, e.target, e.line_id))) is not None
            and len(r.points) >= 2
        ]
        yield merge_id, merge_st, entry_port, polylines


def check_merge_feeders_land_on_trunk(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[MergeFeederOffTrunk]:
    """Return merge feeders whose terminus lies beside the trunk, not on it.

    Scoped to the feeders whose source is itself a junction, the same set
    ``_classify_merge_edges`` draws its trunk and branches from.  A feeder
    arriving straight off an exit port carries the whole bundle's lateral spread
    into the junction marker, which can exceed any fixed endpoint tolerance
    without anything being wrong.

    Such a feeder ends one of two ways, and each has its own tolerance:

    * **At a marker** -- the merge junction or the entry port.  A marker is
      line-agnostic while the arriving stroke rides its own bundle lane, so a
      terminus within :func:`_merge_branch_hang_tol` of one counts as arrived.
    * **On a sibling's path** -- the trunk it converges onto.  Here the slack is
      :data:`COORD_TOLERANCE`, because the point of converging is that the two
      lines become one stroke; a terminus a bundle offset off the trunk's
      centreline, or past the corner where that centreline turns away, draws a
      stub with a visible cap.

    A feeder that reaches neither is the defect.
    :func:`check_merge_branches_meet_trunk` reports the same structure at hang
    scale (a stub stranded in open space); this one is the precision oracle over
    the same endpoints.
    """
    junction_ids = graph.junction_ids
    violations: list[MergeFeederOffTrunk] = []
    for merge_id, merge_st, entry_port, polylines in _iter_merge_convergences(
        graph, routes, offsets
    ):
        markers = [(merge_st.x, merge_st.y), (entry_port.x, entry_port.y)]
        for edge, pts in polylines:
            if edge.source not in junction_ids:
                continue
            end = pts[-1]
            if min(math.dist(end, m) for m in markers) <= _merge_branch_hang_tol():
                continue
            gap = min(
                (
                    point_to_polyline_distance(end, other)
                    for other_edge, other in polylines
                    if other_edge is not edge
                ),
                default=float("inf"),
            )
            if gap > COORD_TOLERANCE:
                violations.append(
                    MergeFeederOffTrunk(
                        merge_id=merge_id,
                        line_id=edge.line_id,
                        source=edge.source,
                        endpoint=end,
                        gap=gap,
                    )
                )
    return violations


def check_merge_branches_meet_trunk(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[MergeBranchHang]:
    """Return merge feeders whose route ends disconnected from the trunk.

    A reconvergence merge junction has at least two predecessors and a single
    entry-port successor.  Each feeder route must terminate where it joins the
    converging structure: a branch lands on the trunk's channel, the trunk
    reaches the entry port.  A feeder whose endpoint is farther than
    :func:`_merge_branch_hang_tol` from every sibling feeder's path, the merge
    junction, and the entry port is a stub hanging in open space -- the
    symptom of the branch drop level disagreeing with the trunk's real channel.
    """
    violations: list[MergeBranchHang] = []
    for merge_id, merge_st, entry_port, polylines in _iter_merge_convergences(
        graph, routes, offsets
    ):
        for edge, pts in polylines:
            end = pts[-1]
            d_merge = math.dist(end, (merge_st.x, merge_st.y))
            d_entry = math.dist(end, (entry_port.x, entry_port.y))
            d_sibling = min(
                (
                    point_to_polyline_distance(end, other)
                    for other_edge, other in polylines
                    if other_edge is not edge
                ),
                default=float("inf"),
            )
            gap = min(d_merge, d_entry, d_sibling)
            if gap > _merge_branch_hang_tol():
                violations.append(
                    MergeBranchHang(
                        merge_id=merge_id,
                        line_id=edge.line_id,
                        source=edge.source,
                        endpoint=end,
                        gap=gap,
                    )
                )
    return violations


# A routed endpoint farther than this from every real anchor (a station/
# port/junction marker or another route's path) reads as a path hanging in
# open space rather than one terminating on the structure it serves.  Two
# corner radii of slack covers the endpoint's turn-in arc and the per-line
# bundle offset that fans it off the marker; a genuine hang (a desynced drop
# level, a stub that never reaches its trunk) is an order of magnitude larger.
def _hanging_route_tol() -> float:
    return 2 * active_curve_radius()


@dataclass(frozen=True)
class HangingRoute:
    """A routed path whose endpoint terminates disconnected from any anchor.

    Every route must begin and end on a real anchor: a station, port, or
    junction marker, or a point on another route it legitimately joins (a
    bundle mate, a branch onto a trunk, a peel-off).  An endpoint farther than
    :func:`_hanging_route_tol` from all of those is a stub hanging in open
    space -- the universal symptom underneath the family-specific endpoint
    desyncs (merge branches, rail stubs).  ``which`` names the offending end
    (``"source"`` or ``"target"``); ``gap`` is the distance to the nearest
    anchor.
    """

    source: str
    target: str
    line_id: str
    which: str
    endpoint: tuple[float, float]
    gap: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"route {self.source!r}->{self.target!r} on {self.line_id!r}: "
            f"{self.which} endpoint "
            f"({self.endpoint[0]:.1f},{self.endpoint[1]:.1f}) is {self.gap:.1f}px "
            f"from the nearest station, port, junction, or joining route -- "
            f"a path hanging in open space"
        )


def check_no_hanging_routes(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
    *,
    routes_to_check: Collection[RoutedPath] | None = None,
) -> list[HangingRoute]:
    """Return routes whose endpoints terminate disconnected from any anchor.

    The general backstop for the hanging-path defect class: it asserts the
    property every family-specific endpoint guard encodes locally -- that a
    routed segment terminates at a real anchor -- once, over every route.  An
    endpoint is anchored when it lies within :func:`_hanging_route_tol` of a
    station/port/junction's lanes as drawn (:func:`drawn_lane_span`; all live in
    ``graph.stations``, including terminus/file-icon hosts) or of any *other*
    route's rendered path (the
    join point of a bundle mate, a branch onto its trunk, or a peel-off).

    Rail-mode endpoints are skipped: a rail stub terminates on its rail rather
    than a marker, a distinct idiom with its own dedicated stub tracking.  This
    complements -- and does not replace -- the precise family-specific checks
    such as :func:`check_merge_branches_meet_trunk`; they stay as sharper
    diagnostics.
    """
    subject_ids = (
        {id(route) for route in routes_to_check}
        if routes_to_check is not None
        else None
    )
    from nf_metro.layout.routing.offsets import drawn_lane_span

    rail_anchors = [
        drawn_lane_span(graph, st, offsets)
        for st in graph.stations.values()
        if graph.station_is_rail(st.id)
    ]
    own_spans: dict[str, tuple[tuple[float, float], tuple[float, float]]] = {}
    other_anchors: list[tuple[tuple[float, float], tuple[float, float]]] | None = None
    rendered = [(r, apply_route_offsets(r, offsets)) for r in routes]
    polylines = [(r, pts) for r, pts in rendered if len(pts) >= 2]

    violations: list[HangingRoute] = []
    for r, pts in rendered:
        if len(pts) < 2 or (subject_ids is not None and id(r) not in subject_ids):
            continue
        ends = (("source", pts[0], r.edge.source), ("target", pts[-1], r.edge.target))
        for which, end, node in ends:
            if graph.station_is_rail(node):
                continue
            own = graph.stations.get(node)
            if own is not None:
                own_span = own_spans.get(node)
                if own_span is None:
                    own_span = own_spans[node] = drawn_lane_span(graph, own, offsets)
                if point_to_polyline_distance(end, own_span) <= _hanging_route_tol():
                    continue
            if other_anchors is None:
                other_anchors = [
                    drawn_lane_span(graph, st, offsets)
                    for st in graph.stations.values()
                    if not graph.station_is_rail(st.id)
                ]
            d_marker = min(
                (
                    point_to_polyline_distance(end, anchor)
                    for anchor in (*rail_anchors, *other_anchors)
                ),
                default=float("inf"),
            )
            if d_marker <= _hanging_route_tol():
                continue
            d_join = min(
                (
                    point_to_polyline_distance(end, other_pts)
                    for other, other_pts in polylines
                    if other is not r
                ),
                default=float("inf"),
            )
            if d_join <= _hanging_route_tol():
                continue
            violations.append(
                HangingRoute(
                    source=r.edge.source,
                    target=r.edge.target,
                    line_id=r.line_id,
                    which=which,
                    endpoint=end,
                    gap=min(d_marker, d_join),
                )
            )
    return violations


# px: doubles as the floor below which an endpoint offset is negligible and the
# slack within which a terminal segment counts as horizontal (so its Y-shift is
# a lateral separation rather than an along-travel displacement).
_LATERAL_OFFSET_TOL = COORD_TOLERANCE


@dataclass(frozen=True)
class RegimeOffsetMisapplied:
    """A deferred route's endpoint separation would shift it along its travel.

    A :attr:`~nf_metro.layout.routing.common.OffsetRegime.DEFERRED` route's
    line separation is applied at render as a Y-shift of its endpoints, which
    only reads as a lateral separation when the terminal segment is horizontal
    (the run travels in X).  A deferred route whose terminal segment is
    vertical carries a non-zero endpoint offset that the renderer would apply
    *along* the line's own travel rather than across it -- the route belongs in
    the :attr:`~nf_metro.layout.routing.common.OffsetRegime.BAKED` regime
    (a TB / rail / bundle path that pre-bakes its separation) but was left
    deferred.  This is the latent two-regimes defect made loud.
    """

    source: str
    target: str
    line_id: str
    which: str
    offset: float
    segment: tuple[tuple[float, float], tuple[float, float]]

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        (x1, y1), (x2, y2) = self.segment
        return (
            f"deferred route {self.source!r}->{self.target!r} on "
            f"{self.line_id!r}: {self.which} offset {self.offset:.1f}px applies "
            f"along a non-horizontal terminal segment "
            f"(({x1:.1f},{y1:.1f})->({x2:.1f},{y2:.1f})); the route must be "
            f"OffsetRegime.BAKED, not DEFERRED"
        )


def check_deferred_offsets_apply_laterally(
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[RegimeOffsetMisapplied]:
    """Flag deferred routes whose endpoint separation is not a lateral shift.

    The render-time offset regime (:func:`apply_route_offsets`) shifts a
    deferred route's endpoints in Y; that is a clean per-line separation only
    when the terminal segment runs horizontally.  A deferred route with a
    non-zero endpoint offset on a vertical terminal segment would be
    mis-separated -- the structural signature of a route left in the wrong
    regime -- so it must instead bake its separation
    (:attr:`~nf_metro.layout.routing.common.OffsetRegime.BAKED`).
    """
    violations: list[RegimeOffsetMisapplied] = []
    for r in routes:
        if r.offset_regime is not OffsetRegime.DEFERRED or len(r.points) < 2:
            continue
        ends = (
            ("source", r.edge.source, r.points[0], r.points[1]),
            ("target", r.edge.target, r.points[-1], r.points[-2]),
        )
        for which, node, end, neighbour in ends:
            off = offsets.get((node, r.line_id), 0.0)
            if abs(off) <= _LATERAL_OFFSET_TOL:
                continue
            if abs(end[1] - neighbour[1]) <= _LATERAL_OFFSET_TOL:
                continue  # terminal segment is horizontal: shift is lateral
            violations.append(
                RegimeOffsetMisapplied(
                    source=r.edge.source,
                    target=r.edge.target,
                    line_id=r.line_id,
                    which=which,
                    offset=off,
                    segment=(end, neighbour),
                )
            )
    return violations


@dataclass(frozen=True)
class PerpExitLeadInOverdip:
    """A cross-column perp-exit lead-in clears a section it never passes under.

    The exit-side down-leg of
    :func:`~nf_metro.layout.routing.inter_section_handlers._route_perp_exit_over`'s
    ``crosses_box`` shape drops at the exit X and runs only to the inter-column
    gap, so it should clear just the sections under that span.  A leg seated
    below (BOTTOM exit) or above (TOP exit) a section whose X extent it never
    overlaps loops needlessly to the canvas edge around a box it doesn't cross.
    """

    source: str
    target: str
    section_id: str
    leg_y: float
    section_edge: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"perp-exit lead-in {self.source!r}->{self.target!r} corridor at "
            f"y={self.leg_y:.1f} overshoots section {self.section_id!r} "
            f"(edge y={self.section_edge:.1f}) it never passes under"
        )


def check_perp_exit_over_leadin_clears_only_spanned_sections(
    graph: MetroGraph, routes: list[RoutedPath]
) -> list[PerpExitLeadInOverdip]:
    """Return crosses_box perp-exit lead-ins overshooting an un-spanned section.

    ``_route_perp_exit_over`` drops out of a TOP/BOTTOM exit, crosses to the
    inter-column gap, then climbs to the entry-side corridor.  The first leg --
    from the exit X to the gap -- need only clear the source column's sections;
    if it dips below (BOTTOM exit) or rises above (TOP exit) a section in a
    different column it never travels under, the route loops to the canvas edge.
    """
    tol = COORD_TOLERANCE
    violations: list[PerpExitLeadInOverdip] = []
    for r in routes:
        src_port = graph.ports.get(r.edge.source)
        tgt_port = graph.ports.get(r.edge.target)
        if (
            src_port is None
            or tgt_port is None
            or src_port.is_entry
            or not tgt_port.is_entry
            or src_port.side not in (PortSide.TOP, PortSide.BOTTOM)
            or tgt_port.side not in (PortSide.TOP, PortSide.BOTTOM)
            or not r.is_inter_section
            or len(r.points) != 6
        ):
            continue
        src_sec = resolve_section(graph, graph.stations.get(r.edge.source))
        if src_sec is None:
            continue
        (sx, _sy), (cx, cy), (gx, _gy), *_rest = r.points
        if abs(cx - sx) > tol:  # not the exit-drop-first shape
            continue
        is_bottom = src_port.side == PortSide.BOTTOM
        leg_lo, leg_hi = sorted((sx, gx))
        for s in graph.sections.values():
            if s.id == src_sec.id or s.grid_row != src_sec.grid_row or s.bbox_h <= 0:
                continue
            s_lo, s_hi = s.bbox_x, s.bbox_x + s.bbox_w
            if leg_hi > s_lo + tol and s_hi > leg_lo + tol:
                continue  # leg passes under this section; clearing it is expected
            # The corridor must clear the source section's own depth; a same-row
            # section no deeper (BOTTOM exit) or no higher (TOP exit) than the
            # source never pushes it past where the source already does, so
            # dipping past such a section is incidental, not a loop around it.
            if (
                is_bottom
                and s.bbox_y + s.bbox_h <= src_sec.bbox_y + src_sec.bbox_h + tol
            ):
                continue
            if not is_bottom and s.bbox_y >= src_sec.bbox_y - tol:
                continue
            if is_bottom and cy > s.bbox_y + s.bbox_h + tol:
                violations.append(
                    PerpExitLeadInOverdip(
                        r.edge.source, r.edge.target, s.id, cy, s.bbox_y + s.bbox_h
                    )
                )
            elif not is_bottom and cy < s.bbox_y - tol:
                violations.append(
                    PerpExitLeadInOverdip(
                        r.edge.source, r.edge.target, s.id, cy, s.bbox_y
                    )
                )
    return violations


@dataclass(frozen=True)
class RightEntryNeedlessDive:
    """A RIGHT entry fed from above loops below the box though a drop-in fits.

    the right-entry cross-row route
    drops straight down the source's outward side into the RIGHT port when that
    descent column is clear past the target's right edge, reserving the
    around-below loop for cases where the direct drop is obstructed.  A route
    that dives below the target box while the drop-in column was clear took the
    loop needlessly.
    """

    source: str
    target: str
    dive_y: float
    box_bottom: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"RIGHT-entry feed {self.source!r}->{self.target!r} dives to "
            f"y={self.dive_y:.1f} below target box bottom {self.box_bottom:.1f} "
            f"though a clear drop-in down the outward side reaches the entry Y"
        )


def check_right_entry_drop_in_when_clear(
    graph: MetroGraph, routes: list[RoutedPath]
) -> list[RightEntryNeedlessDive]:
    """Return RIGHT-entry-from-above routes that loop below a clear drop-in.

    A feed from a higher row into a RIGHT entry whose source already sits past
    the target's right edge can drop straight down the source's outward side to
    the entry Y; the descent X the route leads out to (``points[1].x``) and the
    router's own :func:`_right_entry_drop_in_is_clear` decide whether that drop
    is unobstructed.  A route diving below the target box while that drop-in was
    clear is a needless around-below loop.
    """
    from nf_metro.layout.routing.inter_section_handlers import (
        _right_entry_drop_in_is_clear,
    )

    tol = COORD_TOLERANCE
    violations: list[RightEntryNeedlessDive] = []
    for r in routes:
        tgt_port = graph.ports.get(r.edge.target)
        if (
            tgt_port is None
            or not tgt_port.is_entry
            or tgt_port.side is not PortSide.RIGHT
            or not r.is_inter_section
            or len(r.points) < 2
        ):
            continue
        src_sec = resolve_section(graph, graph.stations.get(r.edge.source))
        tgt_sec = resolve_section(graph, graph.stations.get(r.edge.target))
        if (
            src_sec is None
            or tgt_sec is None
            or src_sec.grid_row is None
            or tgt_sec.grid_row is None
            or src_sec.grid_row >= tgt_sec.grid_row
            or tgt_sec.bbox_h <= 0
        ):
            continue
        box_bottom = tgt_sec.bbox_y + tgt_sec.bbox_h
        dive_y = max(y for _, y in r.points)
        if dive_y <= box_bottom + tol:
            continue
        src_station = graph.stations.get(r.edge.source)
        tgt_station = graph.stations.get(r.edge.target)
        if src_station is None or tgt_station is None:
            continue
        corner_x = r.points[1][0]
        if _right_entry_drop_in_is_clear(graph, src_station, tgt_station, corner_x):
            violations.append(
                RightEntryNeedlessDive(r.edge.source, r.edge.target, dive_y, box_bottom)
            )
    return violations


@dataclass(frozen=True)
class RightEntryCorridorJog:
    """A RIGHT-entry feed reaches a clear descent corridor by a mid-run jog.

    A RIGHT-entry wrap fed from a source LEFT of the entry leads straight to the
    descent corridor at the top corner and drops in when that corridor admits a
    clean straight descent
    (:func:`~nf_metro.layout.routing.inter_section_handlers._right_entry_corridor_drop_in_is_clear`).
    A route that instead steps onto the corridor X partway down the descent
    leaves a visible lateral kink where a single straight run was available.
    """

    source: str
    target: str
    jog_y: float
    descent_x: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"RIGHT-entry feed {self.source!r}->{self.target!r} reaches its "
            f"descent corridor x={self.descent_x:.1f} only at y={self.jog_y:.1f} "
            f"(a mid-descent lateral jog) though a clean straight drop down that "
            f"corridor from the source row was clear"
        )


def _initial_run(
    points: list[tuple[float, float]],
) -> tuple[tuple[float, float] | None, float]:
    """Direction and length of the first non-degenerate cardinal run."""
    direction: tuple[float, float] | None = None
    length = 0.0
    for start, end in zip(points, points[1:]):
        segment_direction = _segment_unit(start, end)
        if segment_direction is None:
            continue
        if direction is None:
            direction = segment_direction
        elif segment_direction != direction:
            break
        length += math.hypot(end[0] - start[0], end[1] - start[1])
    return direction, length


def _terminal_direction(
    points: list[tuple[float, float]],
) -> tuple[float, float] | None:
    """Direction of the final non-degenerate cardinal segment."""
    for start, end in reversed(list(zip(points, points[1:]))):
        direction = _segment_unit(start, end)
        if direction is not None:
            return direction
    return None


@dataclass(frozen=True)
class _FanOpeningShape:
    """First three routed legs of one semantic fan member."""

    route: RoutedPath
    points: list[tuple[float, float]]
    directions: tuple[tuple[float, float], tuple[float, float], tuple[float, float]]
    lengths: tuple[float, float, float]
    radii: list[float]


def _axis_segment(
    start: tuple[float, float], end: tuple[float, float]
) -> tuple[FanOpeningFailure | None, tuple[float, float] | None, float]:
    """Classify one routed leg without conflating collapse and diagonal travel."""
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    length = math.hypot(dx, dy)
    if length < _MIN_SEGMENT_LENGTH:
        return FanOpeningFailure.DEGENERATE, None, length
    if min(abs(dx), abs(dy)) > COORD_TOLERANCE:
        return FanOpeningFailure.NON_CARDINAL, None, length
    return None, _segment_unit(start, end), length


def _fan_opening_shape(
    route: RoutedPath, points: list[tuple[float, float]]
) -> tuple[_FanOpeningShape | None, FanOpeningFailure | None]:
    """Classify an exact cardinal A-B-C opening or its failed first leg."""
    if len(points) < 4:
        return None, FanOpeningFailure.MALFORMED
    segments = [_axis_segment(points[index], points[index + 1]) for index in range(3)]
    failures = tuple(segment[0] for segment in segments)
    directions = tuple(segment[1] for segment in segments)
    if failures[0] is not None:
        if (
            failures[1:] == (None, None)
            and directions[1] is not None
            and directions[2] is not None
            and abs(
                directions[1][0] * directions[2][0]
                + directions[1][1] * directions[2][1]
            )
            <= COORD_TOLERANCE_FINE
        ):
            return None, failures[0]
        return None, FanOpeningFailure.MALFORMED
    if any(failure is not None for failure in failures[1:]):
        return None, next(failure for failure in failures[1:] if failure is not None)
    first, middle, last = directions
    if first is None or middle is None or last is None:
        return None, FanOpeningFailure.MALFORMED
    if (
        abs(first[0] * middle[0] + first[1] * middle[1]) > COORD_TOLERANCE_FINE
        or abs(middle[0] * last[0] + middle[1] * last[1]) > COORD_TOLERANCE_FINE
    ):
        return None, FanOpeningFailure.MALFORMED
    if first[1] == 0.0 and middle[0] == 0.0:
        # Reuse the routing primitive's exact H-V definition.  It deliberately
        # rejects a collapsed or diagonal leg instead of silently skipping it.
        if opening_horizontal_vertical(points) is None:
            return None, FanOpeningFailure.MALFORMED
    return (
        _FanOpeningShape(
            route,
            points,
            (first, middle, last),
            (segments[0][2], segments[1][2], segments[2][2]),
            _resolved_corner_radii(route, points),
        ),
        None,
    )


def _middle_runs_overlap(a: _FanOpeningShape, b: _FanOpeningShape) -> bool:
    """Whether two corresponding opening channels share meaningful travel."""
    direction = a.directions[1]
    axis = 1 if direction[1] else 0
    a_lo, a_hi = sorted((a.points[1][axis], a.points[2][axis]))
    b_lo, b_hi = sorted((b.points[1][axis], b.points[2][axis]))
    return min(a_hi, b_hi) - max(a_lo, b_lo) > COORD_TOLERANCE


def _planned_fork_edges(graph: MetroGraph) -> dict[str, set[tuple[str, str, str]]]:
    """Resolved first-branch edges frozen by each complete fan plan."""
    return {
        plan.fork_station_id: {
            (edge.source, edge.target, edge.line_id)
            for edge in plan.resolved_member_edges
            if edge.source == plan.fork_station_id
        }
        for plan in graph.fan_plans
        if plan.owns_geometry
    }


@dataclass(frozen=True)
class _FanOpeningContext:
    upstream: dict[tuple[str, str], RoutedPath]
    points: dict[int, list[tuple[float, float]]]
    shapes: dict[int, _FanOpeningShape]
    failures: dict[int, FanOpeningFailure]
    families: tuple[tuple[RoutedPath, ...], ...]
    expected_ids: frozenset[int]
    curve_ids: frozenset[int]
    entry_runways: dict[str, float]


def _opening_tails_compatible(
    points_a: list[tuple[float, float]], points_b: list[tuple[float, float]]
) -> bool:
    """Whether planned routes declare the same two cardinal opening legs."""
    if len(points_a) < 4 or len(points_b) < 4:
        return False
    segments_a = [
        _axis_segment(points_a[index], points_a[index + 1]) for index in (1, 2)
    ]
    segments_b = [
        _axis_segment(points_b[index], points_b[index + 1]) for index in (1, 2)
    ]
    directions_a = tuple(segment[1] for segment in segments_a)
    directions_b = tuple(segment[1] for segment in segments_b)
    if (
        any(segment[0] is not None for segment in (*segments_a, *segments_b))
        or directions_a != directions_b
        or directions_a[0] is None
        or directions_a[1] is None
        or abs(
            directions_a[0][0] * directions_a[1][0]
            + directions_a[0][1] * directions_a[1][1]
        )
        > COORD_TOLERANCE_FINE
    ):
        return False
    return True


def _opening_tails_correspond(
    points_a: list[tuple[float, float]], points_b: list[tuple[float, float]]
) -> bool:
    """Whether compatible tails occupy one translated opening channel."""
    if not _opening_tails_compatible(points_a, points_b):
        return False
    corner_delta = (
        points_b[1][0] - points_a[1][0],
        points_b[1][1] - points_a[1][1],
    )
    channel_delta = (
        points_b[2][0] - points_a[2][0],
        points_b[2][1] - points_a[2][1],
    )
    return (
        math.hypot(
            corner_delta[0] - channel_delta[0],
            corner_delta[1] - channel_delta[1],
        )
        <= COORD_TOLERANCE
    )


def _fan_opening_context(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> _FanOpeningContext:
    """Resolve semantic opening families and cache their rendered geometry."""
    fanouts = fanout_junctions(graph)
    upstream, _downstream = _fanout_route_maps(routes, fanouts, graph)
    points = {id(route): apply_route_offsets(route, offsets) for route in routes}
    planned_edges = _planned_fork_edges(graph)
    planned: dict[str, list[RoutedPath]] = defaultdict(list)
    outgoing: dict[tuple[str, str], list[RoutedPath]] = defaultdict(list)
    for route in routes:
        outgoing[(route.edge.source, route.line_id)].append(route)
        edge = (route.edge.source, route.edge.target, route.line_id)
        if edge in planned_edges.get(route.edge.source, set()):
            planned[route.edge.source].append(route)

    families = tuple(
        (route_a, route_b)
        for members in planned.values()
        for index, route_a in enumerate(members)
        for route_b in members[index + 1 :]
        if route_a.line_id != route_b.line_id
        and _opening_tails_compatible(points[id(route_a)], points[id(route_b)])
    )
    family_ids = frozenset(id(route) for members in families for route in members)
    expected = set(family_ids)
    emitter_ids = {id(route) for route in routes if route.fan_route_emitter is not None}
    expected.update(emitter_ids)
    curve_ids = {
        id(route)
        for route_a, route_b in families
        if _opening_tails_correspond(points[id(route_a)], points[id(route_b)])
        for route in (route_a, route_b)
    }
    curve_ids.update(emitter_ids)
    for route in routes:
        incoming = upstream.get((route.edge.source, route.line_id))
        if (
            route.edge.source not in fanouts
            or not route.is_inter_section
            or incoming is None
            or graph.ports.get(incoming.edge.source) is None
            or graph.ports[incoming.edge.source].side is not PortSide.BOTTOM
            or len(points[id(route)]) < 3
        ):
            continue
        incoming_direction = _terminal_direction(points[id(incoming)])
        if any(
            sibling is not route
            and _initial_run(points[id(sibling)])[0] == incoming_direction
            for sibling in outgoing[(route.edge.source, route.line_id)]
        ):
            expected.add(id(route))
            curve_ids.add(id(route))
    shapes: dict[int, _FanOpeningShape] = {}
    failures: dict[int, FanOpeningFailure] = {}
    for route in routes:
        if id(route) not in expected:
            continue
        shape, failure = _fan_opening_shape(route, points[id(route)])
        if shape is not None:
            shapes[id(route)] = shape
        elif failure is not None:
            failures[id(route)] = failure
    return _FanOpeningContext(
        upstream,
        points,
        shapes,
        failures,
        families,
        frozenset(expected),
        frozenset(curve_ids),
        {
            plan.fork_station_id: plan.entry_runway or 0.0
            for plan in graph.fan_plans
            if plan.owns_geometry
        },
    )


def check_fan_opening_geometry(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[
    FanOpeningGeometryViolation | StarvedTurnViolation | NonConcentricCornerViolation
]:
    """Validate semantic fan openings independently of normalizer metadata.

    Fan-plan membership and final route incidence determine the candidate
    family.  The route does not self-certify through a rank or exemption flag:
    every corresponding distinct-line member is classified, malformed first
    legs remain visible as typed violations, and all formed arcs are compared.
    """
    context = _fan_opening_context(graph, routes, offsets)

    violations: list[
        FanOpeningGeometryViolation
        | StarvedTurnViolation
        | NonConcentricCornerViolation
    ] = []
    for route in routes:
        if id(route) not in context.expected_ids:
            continue
        outgoing = context.points[id(route)]
        incoming = context.upstream.get((route.edge.source, route.line_id))
        if incoming is None:
            violations.append(
                FanOpeningGeometryViolation(
                    route.edge.source,
                    route.edge.target,
                    route.line_id,
                    FanOpeningFailure.MALFORMED,
                )
            )
            continue
        incoming_points = context.points[id(incoming)]
        incoming_direction = _terminal_direction(incoming_points)
        if route.fan_route_emitter is not None and (
            not outgoing
            or not incoming_points
            or math.hypot(
                incoming_points[-1][0] - outgoing[0][0],
                incoming_points[-1][1] - outgoing[0][1],
            )
            > COORD_TOLERANCE
        ):
            violations.append(
                FanOpeningGeometryViolation(
                    route.edge.source,
                    route.edge.target,
                    route.line_id,
                    FanOpeningFailure.MALFORMED,
                )
            )
        failure = context.failures.get(id(route))
        if failure is not None:
            violations.append(
                FanOpeningGeometryViolation(
                    route.edge.source,
                    route.edge.target,
                    route.line_id,
                    failure,
                )
            )
            continue
        if id(route) not in context.curve_ids:
            continue
        shape = context.shapes.get(id(route))
        if shape is None:
            outgoing_direction, runway = _initial_run(outgoing)
            if outgoing_direction is None or len(outgoing) < 3:
                continue
        else:
            outgoing_direction = shape.directions[0]
            runway = shape.lengths[0]
        if incoming_direction is None or outgoing_direction != incoming_direction:
            violations.append(
                FanOpeningGeometryViolation(
                    route.edge.source,
                    route.edge.target,
                    route.line_id,
                    FanOpeningFailure.WRONG_AXIS,
                )
            )
            continue
        requested = active_curve_radius()
        if route.fan_route_emitter is not None:
            requested = max(
                requested, context.entry_runways.get(route.edge.source, 0.0)
            )
        if runway < requested - COORD_TOLERANCE:
            corner = outgoing[1] if len(outgoing) > 1 else outgoing[0]
            violations.append(
                StarvedTurnViolation(
                    route.edge.source,
                    route.edge.target,
                    route.line_id,
                    corner,
                    runway,
                    requested,
                )
            )

    checked_floor: set[int] = set()
    for members in context.families:
        formed = [
            context.shapes[id(route)]
            for route in members
            if id(route) in context.shapes
        ]
        for ai, a in enumerate(formed):
            for b in formed[ai + 1 :]:
                if (
                    a.route.line_id == b.route.line_id
                    or a.route.edge.target == b.route.edge.target
                    or not _middle_runs_overlap(a, b)
                    or not _opening_tails_correspond(a.points, b.points)
                ):
                    continue
                corresponding = tuple(
                    _translated_corner(
                        a.points[index],
                        a.radii[index - 1],
                        b.points[index],
                        b.radii[index - 1],
                        a.directions[index - 1],
                        a.directions[index],
                    )
                    for index in (1, 2)
                )
                if any(corner is None for corner in corresponding):
                    continue
                checked_floor.update((id(a.route), id(b.route)))
                violation = _pair_corner_violation(
                    a.route.edge.source,
                    "fan opening",
                    a.route,
                    a.points[:4],
                    a.radii[:2],
                    b.route,
                    b.points[:4],
                    b.radii[:2],
                )
                if violation is not None:
                    violations.append(violation)
        for shape in formed:
            if id(shape.route) not in checked_floor:
                continue
            for corner_index in (1, 2):
                radius = shape.radii[corner_index - 1]
                if radius < active_curve_radius() - COORD_TOLERANCE_FINE:
                    violations.append(
                        StarvedTurnViolation(
                            shape.route.edge.source,
                            shape.route.edge.target,
                            shape.route.line_id,
                            shape.points[corner_index],
                            radius,
                            active_curve_radius(),
                        )
                    )
    return violations


def _leaves_through_bottom_exit(graph: MetroGraph, source_id: str) -> bool:
    """Whether a route from *source_id* leaves through a BOTTOM exit port,
    directly or through the fan-out junction that port feeds."""
    port = graph.ports.get(source_id)
    if port is not None:
        feeders = [port]
    elif source_id in graph.junction_ids:
        feeders = list(junction_source_ports(graph, source_id))
    else:
        return False
    return any(not p.is_entry and p.side is PortSide.BOTTOM for p in feeders)


def check_right_entry_corridor_descent_no_jog(
    graph: MetroGraph, routes: list[RoutedPath]
) -> list[RightEntryCorridorJog]:
    """Return RIGHT-entry routes that step onto a clear corridor mid-descent.

    A cross-row feed into a RIGHT entry descends a corridor X just past the
    target's right edge (``points[-2].x``).  When the source sits LEFT of the
    port and that corridor admits a clean straight drop from the source row
    (:func:`~nf_metro.layout.routing.inter_section_handlers._right_entry_corridor_drop_in_is_clear`),
    the route must reach the corridor X at the top of the descent, not partway
    down.  A first arrival on the corridor X below the source lead-in Y is a
    redundant lateral jog the straight drop-in would have avoided.

    The straight drop exists only for a line leaving its section sideways.  A
    line whose exit port (through its fan-out junction, if it leaves from one)
    is on the BOTTOM side starts in that exit's own column and has to step
    across to the corridor, so it is not checked.
    """
    from nf_metro.layout.routing.inter_section_handlers import (
        _right_entry_corridor_drop_in_is_clear,
    )

    tol = COORD_TOLERANCE
    violations: list[RightEntryCorridorJog] = []
    for r in routes:
        if _leaves_through_bottom_exit(graph, r.edge.source):
            continue
        tgt_port = graph.ports.get(r.edge.target)
        if (
            tgt_port is None
            or not tgt_port.is_entry
            or tgt_port.side is not PortSide.RIGHT
            or not r.is_inter_section
            or len(r.points) < 4
        ):
            continue
        src_station = graph.stations.get(r.edge.source)
        tgt_station = graph.stations.get(r.edge.target)
        if src_station is None or tgt_station is None:
            continue
        src_sec = resolve_section(graph, src_station)
        tgt_sec = resolve_section(graph, tgt_station)
        if (
            src_sec is None
            or tgt_sec is None
            or src_sec.grid_row is None
            or tgt_sec.grid_row is None
            or src_sec.grid_col is None
            or tgt_sec.grid_col is None
            or src_sec.grid_row >= tgt_sec.grid_row
            or src_sec.grid_col != tgt_sec.grid_col
        ):
            # Same-column (source stacked directly above target) is the only case
            # with a redundant lead-in jog; an adjacent- or farther-column source
            # runs its traverse through the natural inter-row / bypass channel.
            continue
        descent_x = r.points[-2][0]
        # The wrap leads rightward from a source LEFT of the port, so its descent
        # corridor sits right of the source.  A source right of the corridor took
        # a leftward plough-deflection (a different handler), not this wrap.
        if src_station.x >= descent_x - tol:
            continue
        lead_in_y = r.points[0][1]
        arrival_y = next(
            (py for px, py in r.points[:-1] if abs(px - descent_x) <= tol), None
        )
        if arrival_y is None or arrival_y <= lead_in_y + tol:
            continue
        if _right_entry_corridor_drop_in_is_clear(
            graph, src_station, tgt_station, descent_x
        ):
            violations.append(
                RightEntryCorridorJog(
                    r.edge.source, r.edge.target, arrival_y, descent_x
                )
            )
    return violations


@dataclass
class BottomRowClimbDive:
    """A bottommost-row source dives below its row to climb to a higher target.

    :func:`~nf_metro.layout.routing.inter_section_handlers._route_bypass` keeps
    a bottommost-row source's run at its own Y when the row level to the right
    is clear (no same-row section in the spanned columns), since the sections
    that classified the edge as a bypass sit in higher rows above that run.  A
    route diving below the source box while its corridor was clear took the
    canvas-floor loop needlessly.
    """

    source: str
    target: str
    dive_y: float
    box_bottom: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"bottommost-row climb {self.source!r}->{self.target!r} dives to "
            f"y={self.dive_y:.1f} below source box bottom {self.box_bottom:.1f} "
            f"though its row-level corridor to the target was clear"
        )


@dataclass
class BottomRowClimbOffTrack:
    """A bottom-row level run that stepped off its source's offset track.

    When a bottommost-row climb keeps its run at row level, the line leaves its
    exit port on its own per-line offset track and runs flat until the climb at
    the end.  A traverse sitting on a different Y than the source endpoint means
    the line took a gratuitous vertical step off its offset at the exit corner.
    """

    source: str
    target: str
    run_y: float
    src_y: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"bottommost-row climb {self.source!r}->{self.target!r} runs its "
            f"traverse at y={self.run_y:.1f}, off the source track "
            f"y={self.src_y:.1f} -- a dogleg step off the line's offset at the "
            f"exit corner"
        )


def _iter_bottom_row_climbs(
    graph: MetroGraph, routes: list[RoutedPath]
) -> Iterator[tuple[RoutedPath, Section]]:
    """Yield ``(route, source_section)`` for each row-level bottom-row climb.

    A bottommost-row source climbing to a higher-row entry port over a clear
    corridor keeps its run at row level (see
    :func:`~nf_metro.layout.routing.inter_section_handlers._route_bypass`).  The
    two guards below police that run from different angles, so they share this
    gate.
    """
    from nf_metro.layout.routing.inter_section_handlers import (
        _is_row_level_bottom_row_climb,
    )

    for r in routes:
        if not r.is_inter_section or len(r.points) < 2:
            continue
        src_sec = resolve_section(graph, graph.stations.get(r.edge.source))
        tgt_sec = resolve_section(graph, graph.stations.get(r.edge.target))
        if (
            src_sec is None
            or tgt_sec is None
            or src_sec.grid_row is None
            or tgt_sec.grid_row is None
            or src_sec.bbox_h <= 0
        ):
            continue
        if not _is_row_level_bottom_row_climb(
            graph,
            r.edge,
            src_sec.grid_row,
            tgt_sec.grid_row,
            src_sec.grid_col,
            tgt_sec.grid_col,
        ):
            continue
        yield r, src_sec


def check_bottom_row_climb_stays_at_row_level(
    graph: MetroGraph, routes: list[RoutedPath]
) -> list[BottomRowClimbDive]:
    """Return bottommost-row climbs that dive below a clear row-level corridor.

    When the source sits in the bottommost content row, the target is in a
    higher row, and the spanned columns hold no same-row section, the run can
    stay at the source's Y and climb at the end.  A route that instead dips
    below the source box took a gratuitous downward dogleg.
    """
    tol = COORD_TOLERANCE
    violations: list[BottomRowClimbDive] = []
    for r, src_sec in _iter_bottom_row_climbs(graph, routes):
        box_bottom = src_sec.bbox_y + src_sec.bbox_h
        dive_y = max(y for _, y in r.points)
        if dive_y > box_bottom + tol:
            violations.append(
                BottomRowClimbDive(r.edge.source, r.edge.target, dive_y, box_bottom)
            )
    return violations


def check_bottom_row_climb_run_on_source_track(
    graph: MetroGraph, routes: list[RoutedPath]
) -> list[BottomRowClimbOffTrack]:
    """Return bottom-row climbs whose level run stepped off the source track.

    When the climb stays at row level, the line leaves its exit port on its own
    per-line offset track and runs flat until the end-of-traverse climb.  An
    offset line whose long horizontal traverse instead sits on the bare
    port-marker row took a gratuitous vertical step off its offset right at the
    exit corner.  Only flagged when the source endpoint genuinely carries an
    offset and the traverse landed back on the marker row: a legitimate climb
    runs its traverse far from both, not on the marker.
    """
    tol = COORD_TOLERANCE
    violations: list[BottomRowClimbOffTrack] = []
    for r, _src_sec in _iter_bottom_row_climbs(graph, routes):
        src_station = graph.stations.get(r.edge.source)
        if src_station is None:
            continue
        marker_y = src_station.y
        src_y = r.points[0][1]
        if abs(src_y - marker_y) <= tol:
            continue  # no per-line offset at the port, so no off-track step
        best_dx = 0.0
        run_y = src_y
        for (x0, y0), (x1, y1) in zip(r.points, r.points[1:]):
            if abs(y1 - y0) <= tol and abs(x1 - x0) > best_dx:
                best_dx = abs(x1 - x0)
                run_y = y0
        if abs(run_y - marker_y) <= tol and abs(run_y - src_y) > tol:
            violations.append(
                BottomRowClimbOffTrack(r.edge.source, r.edge.target, run_y, src_y)
            )
    return violations


@dataclass
class ExitRowEarlyUpStep:
    """A same-row bypass steps up to a mid-lane above a clear exit row.

    When the source row threads clear of every intervening section across the
    span, the bypass should run straight along that row and turn up once into
    the target (see
    :func:`~nf_metro.layout.routing.inter_section_handlers._route_bypass`).  A
    route that instead steps up to a lane above the source for the long
    traverse, then up again into the target, took an avoidable kink at the exit.
    """

    source: str
    target: str
    run_y: float
    src_y: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"exit-row bypass {self.source!r}->{self.target!r} runs its traverse "
            f"at y={self.run_y:.1f}, above the clear exit row y={self.src_y:.1f} "
            f"-- an avoidable up-step kink before the end-of-traverse climb"
        )


def check_exit_row_bypass_no_early_upstep(
    graph: MetroGraph, routes: list[RoutedPath]
) -> list[ExitRowEarlyUpStep]:
    """Return same-row bypasses that step up to a mid-lane over a clear corridor.

    When source and target share a grid row, the target is a real entry port,
    a same-row section between them sits entirely above the exit row (so the
    bypass lane hugs its bottom above the source -- ``base_y < sy``), and the
    source row threads clear of every section across the span, the bypass must
    run its traverse at the source row and climb only at the end.  A horizontal
    run sitting *above* the source row while it overlaps such a section's column
    is the early up-step this polices.  An up-step that lands at the target
    port's own Y (the final approach to a port on a higher row) is not policed.
    """
    from nf_metro.layout.routing.normalize import _h_segment_crosses_other_section

    tol = COORD_TOLERANCE
    violations: list[ExitRowEarlyUpStep] = []
    for r in routes:
        if not r.is_inter_section or len(r.points) < 2:
            continue
        tgt_port = graph.ports.get(r.edge.target)
        if tgt_port is None or not tgt_port.is_entry:
            continue
        src_station = graph.stations.get(r.edge.source)
        tgt_station = graph.stations.get(r.edge.target)
        if src_station is None or tgt_station is None:
            continue
        src_sec = resolve_section(graph, src_station)
        tgt_sec = resolve_section(graph, tgt_station)
        if (
            src_sec is None
            or tgt_sec is None
            or src_sec.grid_row is None
            or tgt_sec.grid_row is None
            or src_sec.grid_row != tgt_sec.grid_row
        ):
            continue
        src_y = src_station.y
        exclude = {sid for sid in (src_sec.id, tgt_sec.id) if sid is not None}
        if _h_segment_crosses_other_section(
            graph,
            src_station.x,
            tgt_station.x,
            src_y,
            exclude,
            margin=bypass_clearance(),
        ):
            continue
        lo, hi = (
            min(src_sec.grid_col, tgt_sec.grid_col),
            max(src_sec.grid_col, tgt_sec.grid_col),
        )
        lane_sources = [
            s
            for s in graph.sections.values()
            if s.bbox_w > 0
            and lo < s.grid_col < hi
            and s.grid_row == src_sec.grid_row
            and s.bbox_y + s.bbox_h < src_y - tol
        ]
        for (x0, y0), (x1, y1) in zip(r.points, r.points[1:]):
            if abs(y1 - y0) > tol or y0 >= src_y - tol:
                continue
            seg_lo, seg_hi = min(x0, x1), max(x0, x1)
            if any(
                seg_lo < s.bbox_x + s.bbox_w and seg_hi > s.bbox_x for s in lane_sources
            ):
                violations.append(
                    ExitRowEarlyUpStep(r.edge.source, r.edge.target, y0, src_y)
                )
                break
    return violations


@dataclass
class UndeclaredGapChannel:
    """A vertical inter-section leg sits in a gap with no :class:`GapSlot`.

    The member geometry plan and the reservation regions know a leg's gap only
    from its slot, so an in-gap leg without one is invisible to them.  A handler
    that emits a gap channel must call :meth:`RoutedPath.declare_gap_slot` for it.
    """

    line_id: str
    edge: tuple[str, str]
    x: float
    lo_col: int
    down: bool

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        d = "down" if self.down else "up"
        return (
            f"undeclared gap channel: line {self.line_id!r} "
            f"({self.edge[0]}->{self.edge[1]}) runs {d} at x={self.x:.1f} in "
            f"gap (cols {self.lo_col},{self.lo_col + 1}) with no declared GapSlot"
        )


def check_gap_channels_materialized(
    graph: MetroGraph,
    routes: list[RoutedPath],
) -> list[UndeclaredGapChannel]:
    """Return inter-section gap channels a handler placed but did not declare.

    Every non-exempt inter-section route's vertical leg that lands inside an
    inter-column gap must carry a matching :class:`GapSlot`.  A leg in a gap
    with no slot of the same low column and direction is undeclared.
    """
    lookup = gap_lookup_geometry(graph)
    out: list[UndeclaredGapChannel] = []
    for rp in routes:
        if not rp.is_inter_section or rp.normalize_exempt:
            continue
        declared = {(s.gap_lo_col, s.direction is Direction.D) for s in rp.gap_slots}
        for _k, x, y_lo, y_hi, down in iter_vertical_segments(rp):
            match = gap_lo_for_x(
                graph,
                x,
                y_lo,
                y_hi,
                lookup=lookup,
            )
            if match is None:
                continue
            lo, _row = match
            if (lo, down) not in declared:
                out.append(
                    UndeclaredGapChannel(
                        line_id=rp.line_id,
                        edge=(rp.edge.source, rp.edge.target),
                        x=x,
                        lo_col=lo,
                        down=down,
                    )
                )
    return out


@dataclass(frozen=True)
class OpposingGapChannelCrowding:
    """Opposite-running vertical bundles share an under-separated gap corridor."""

    line_a: str
    line_b: str
    edge_a: tuple[str, str]
    edge_b: tuple[str, str]
    gap_lo_col: int
    row: int | None
    x_a: float
    x_b: float
    y_overlap: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"opposing gap channels: line {self.line_a!r} "
            f"({self.edge_a[0]}->{self.edge_a[1]}) at x={self.x_a:.1f} and "
            f"line {self.line_b!r} ({self.edge_b[0]}->{self.edge_b[1]}) at "
            f"x={self.x_b:.1f} run in opposite directions through gap "
            f"(cols {self.gap_lo_col},{self.gap_lo_col + 1}, row {self.row}) "
            f"with {self.y_overlap:.1f}px of shared corridor but only "
            f"{abs(self.x_a - self.x_b):.1f}px between them "
            f"(< {BUNDLE_TO_BUNDLE_CLEARANCE})"
        )


def check_opposing_gap_channel_clearance(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[OpposingGapChannelCrowding]:
    """Return counter-running vertical gap bundles closer than the bundle floor.

    A substantial Y overlap means two vertical legs share one true corridor,
    rather than merely meeting within their rounded elbow zones. Opposite-running
    bundles in that corridor must keep :data:`BUNDLE_TO_BUNDLE_CLEARANCE` between
    their nearest centrelines so they read as separate streams.
    """
    lookup = gap_lookup_geometry(graph)
    channels: defaultdict[
        tuple[int, int | None],
        list[tuple[RoutedPath, float, float, float, bool]],
    ] = defaultdict(list)
    for route in routes:
        if not route.is_inter_section:
            continue
        points = apply_route_offsets(route, offsets)
        for (x0, y0), (x1, y1) in zip(points, points[1:]):
            if abs(x1 - x0) >= COORD_TOLERANCE:
                continue
            y_lo, y_hi = sorted((y0, y1))
            if y_hi - y_lo <= COORD_TOLERANCE:
                continue
            match = gap_lo_for_x(
                graph,
                x0,
                y_lo,
                y_hi,
                lookup=lookup,
            )
            if match is not None:
                channels[match].append((route, x0, y_lo, y_hi, y1 > y0))

    violations: list[OpposingGapChannelCrowding] = []
    for (lo_col, row), group in channels.items():
        for i, (a, xa, alo, ahi, adown) in enumerate(group):
            for b, xb, blo, bhi, bdown in group[i + 1 :]:
                if adown is bdown or a.line_id == b.line_id:
                    continue
                overlap = min(ahi, bhi) - max(alo, blo)
                if overlap <= min_corridor_y_overlap():
                    continue
                if abs(xa - xb) >= BUNDLE_TO_BUNDLE_CLEARANCE - COORD_TOLERANCE:
                    continue
                violations.append(
                    OpposingGapChannelCrowding(
                        line_a=a.line_id,
                        line_b=b.line_id,
                        edge_a=(a.edge.source, a.edge.target),
                        edge_b=(b.edge.source, b.edge.target),
                        gap_lo_col=lo_col,
                        row=row,
                        x_a=xa,
                        x_b=xb,
                        y_overlap=overlap,
                    )
                )
    return violations


@dataclass
class UndeclaredTrunk:
    """An inter-section route's horizontal bypass trunk carries no :class:`TrunkSlot`.

    The trunk band checks group trunks by their declared gap, so an undeclared
    trunk is left out of its gap's band.  A handler that emits a U-shaped bypass
    must route through :func:`_route_inter_section` (which calls
    :func:`_declare_trunk`) so its trunk is annotated.
    """

    line_id: str
    edge: tuple[str, str]
    y: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"undeclared trunk: line {self.line_id!r} "
            f"({self.edge[0]}->{self.edge[1]}) runs a horizontal bypass trunk at "
            f"y={self.y:.1f} with no declared TrunkSlot"
        )


def check_trunks_declared(routes: list[RoutedPath]) -> list[UndeclaredTrunk]:
    """Return inter-section horizontal trunks a handler placed but did not declare.

    Every inter-section route carrying a U-shaped bypass trunk must annotate it
    with a :class:`TrunkSlot` naming its gap.  A trunk on a route with no slot
    escaped the declaration chokepoint.
    """
    out: list[UndeclaredTrunk] = []
    for rp in routes:
        if not rp.is_inter_section or rp.trunk_slot is not None:
            continue
        trunks = list(iter_horizontal_trunks(rp))
        if trunks:
            out.append(
                UndeclaredTrunk(
                    line_id=rp.line_id,
                    edge=(rp.edge.source, rp.edge.target),
                    y=trunks[0][1].y,
                )
            )
    return out


@dataclass
class PeeloffBundleCrossing:
    """A peel-off bundle into a LEFT entry port misses its concentric band.

    Lines riding one shared bypass trunk that rise into a common LEFT entry port
    must turn in concentrically: one band of channels a bundle pitch apart, with
    the riser peel-x (and the port-slot Y) ordered by trunk depth.  A member off
    the slot its trunk depth earns rises across the lines stacked with it,
    crossing them just before the port; a band spread wider than the bundle
    holds lanes no line in the corridor runs in, and draws as a gap between
    strokes that arrive together.
    """

    port_id: str
    line_id: str
    peel_x: float
    expected_peel_x: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"peel-off bundle into port {self.port_id!r}: line {self.line_id!r} "
            f"rises at peel-x {self.peel_x:.1f} but its trunk depth earns the "
            f"slot at {self.expected_peel_x:.1f} (the bundle does not nest into "
            "one concentric band at the port)"
        )


@dataclass(frozen=True)
class OpposingEntryConfluenceOrderViolation:
    """An opposing feeder changes side before a shared entry-port corner."""

    port_id: str
    line_id: str
    peel_x: float
    expected_peel_x: float
    pair_crossings: int

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"opposing entry confluence at port {self.port_id!r}: line "
            f"{self.line_id!r} descends at x={self.peel_x:.1f}, but its "
            f"destination lane earns x={self.expected_peel_x:.1f}; the feeder "
            f"pair crosses {self.pair_crossings} time(s) before the port"
        )


def check_opposing_entry_confluence_order(
    graph: MetroGraph,
    routes: list[RoutedPath],
) -> list[OpposingEntryConfluenceOrderViolation]:
    """Return opposing feeder bundles whose approach order flips at the port."""
    out: list[OpposingEntryConfluenceOrderViolation] = []
    step = graph_offset_step(graph)
    for bundle in iter_opposing_entry_confluences(routes, graph, step):
        slots = opposing_entry_confluence_slots(bundle, graph, step)
        by_line = {route.line_id: route for route, _tail in bundle.entries}
        for route, tail in bundle.entries:
            expected = slots[route.line_id]
            if abs(tail.peel_x - expected.peel_x) <= COORD_TOLERANCE:
                continue
            pair_crossings = sum(
                _segments_properly_cross(a0, a1, b0, b1) is not None
                for other_line, other in by_line.items()
                if other_line != route.line_id
                for a0, a1 in zip(route.points, route.points[1:])
                for b0, b1 in zip(other.points, other.points[1:])
            )
            out.append(
                OpposingEntryConfluenceOrderViolation(
                    bundle.port_id,
                    route.line_id,
                    tail.peel_x,
                    expected.peel_x,
                    pair_crossings,
                )
            )
    return out


def turnoff_held_depths(
    graph: MetroGraph,
    routes: list[RoutedPath],
    trunks: Mapping[str, DestinationTailTrunk],
) -> set[float]:
    """The trunk depths inside a destination-tail bundle's band that a line
    which has turned off still holds, so the bundle does not close over them.

    A lane keeps its depth along a straight.  Where a line runs the bundle's
    trunk between two members and turns off before the port, the members on
    the side it turns to are crossed there; the lane it leaves stays empty to
    the port.  The depth is held only where the drawing shows all of:

    - the line's trunk runs the members' way at that depth and ends at its
      own turn-off, a vertical that leaves the gap for a row of sections,
      inside the trunk of every member it turns across;
    - it crosses each such member once in the whole of the two routes, and
      no member on the side it turns away from;
    - the crossing is forced: the two leave one node together and reach the
      trunk round the same turns, so their order there is the node's, or the
      line comes onto the trunk from the side it does not turn off to, under
      a member already running there;
    - the corridor record states that crossing, of that pair, at a turn
      that connection's leaving end makes.

    Anything else leaves the depth owed to the bundle."""
    record = getattr(getattr(graph, "_corridor_plan", None), "record", None)
    if record is None or len(trunks) < 2:
        return set()
    recorded = {
        (tuple(corner.edge), frozenset(crossing.lines))
        for crossing in record.crossings
        for corner in crossing.corners
        if not corner.at_start
    }
    depths = sorted(trunk.y for trunk in trunks.values())
    sign = next(iter(trunks.values())).sign_x
    held: set[float] = set()
    for route in routes:
        if not route.is_inter_section or route.line_id in trunks:
            continue
        pts = route.points
        for k in range(1, len(pts) - 2):
            (xa, ya), (xb, yb), (xc, yc) = pts[k], pts[k + 1], pts[k + 2]
            if (
                abs(ya - yb) > COORD_TOLERANCE
                or abs(xb - xc) > COORD_TOLERANCE
                or abs(pts[k - 1][0] - xa) > COORD_TOLERANCE
                or (xb - xa) * sign <= COORD_TOLERANCE
                or not depths[0] + COORD_TOLERANCE < ya < depths[-1] - COORD_TOLERANCE
                or any(abs(ya - depth) <= COORD_TOLERANCE for depth in depths)
                or not any(
                    lo <= yc <= hi
                    for lo, hi in (
                        section_bbox_span(section, "y")
                        for section in graph.sections.values()
                    )
                )
            ):
                continue
            side = 1 if yc > ya else -1
            came = 1 if pts[k - 1][1] > ya else -1
            crossed = 0
            sound = True
            for line_id, trunk in trunks.items():
                member = trunk.route
                crossings = sum(
                    _segments_properly_cross(a0, a1, b0, b1) is not None
                    for a0, a1 in zip(pts, pts[1:])
                    for b0, b1 in zip(member.points, member.points[1:])
                )
                if (trunk.y - ya) * side < 0:
                    sound = sound and crossings == 0
                    continue
                together = (
                    route.edge.source == member.edge.source
                    and trunk.idx == k
                    and all(
                        _same_heading(pts[j], pts[j + 1], q0, q1)
                        for j, (q0, q1) in enumerate(
                            zip(member.points[:k], member.points[1 : k + 1])
                        )
                    )
                )
                landed = came == -side and trunk.x_lo < xa < trunk.x_hi
                sound = (
                    sound
                    and crossings == 1
                    and trunk.x_lo < xb < trunk.x_hi
                    and (trunk.y - ya) * (trunk.y - yc) < 0
                    and (together or landed)
                    and (
                        (route.edge.source, route.edge.target, route.line_id),
                        frozenset((route.line_id, line_id)),
                    )
                    in recorded
                )
                crossed += 1
            if sound and crossed:
                held.add(ya)
    return held


def _same_heading(
    a0: tuple[float, float],
    a1: tuple[float, float],
    b0: tuple[float, float],
    b1: tuple[float, float],
) -> bool:
    def heading(p: tuple[float, float], q: tuple[float, float]) -> tuple[int, int]:
        dx, dy = q[0] - p[0], q[1] - p[1]
        return (
            (dx > COORD_TOLERANCE) - (dx < -COORD_TOLERANCE),
            (dy > COORD_TOLERANCE) - (dy < -COORD_TOLERANCE),
        )

    return heading(a0, a1) == heading(b0, b1)


@dataclass(frozen=True)
class LooseDestinationTail:
    """A same-port destination tail remains outside its eager bundle slot."""

    port_id: str
    line_id: str
    trunk_y: float
    expected_trunk_y: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"destination-tail bundle into port {self.port_id!r}: line "
            f"{self.line_id!r} runs at trunk y={self.trunk_y:.1f}, but its "
            f"destination order earns y={self.expected_trunk_y:.1f}"
        )


def check_peeloff_concentric(
    graph: MetroGraph,
    routes: list[RoutedPath],
    curve_radius: float | None = None,
    landing_orders: Mapping[str, Sequence[str]] = NO_LANDING_ORDERS,
) -> list[PeeloffBundleCrossing | LooseDestinationTail]:
    """Return peel-off bundles that do not nest into one band at a LEFT entry port.

    Every contiguous concentric peel-off bundle - lines sharing one bypass trunk
    rising into a common LEFT entry port - owes the band
    :class:`PeeloffBundleCrossing` describes.  That band is set up front (the
    lane plan's port orders seat the port slots), so the bundle nests through
    the standard layout path rather than by repair here.  A port in
    *landing_orders* owes the band in the order the plan lands it.  A depth
    in the band that a turned-off line holds (:func:`turnoff_held_depths`)
    is not the bundle's to close over.
    """
    if curve_radius is None:
        curve_radius = active_curve_radius()
    step = graph_offset_step(graph)
    out: list[PeeloffBundleCrossing | LooseDestinationTail] = []
    checked: set[tuple[str, int, int, int]] = set()
    for bundle, trunks, target_ys in iter_eligible_destination_tail_bundles(
        routes, graph, step, curve_radius
    ):
        checked.add(
            (
                bundle.port_id,
                bundle.trunk_sign,
                bundle.vertical_sign,
                bundle.port_lead_sign,
            )
        )
        loose = False
        held = turnoff_held_depths(graph, routes, trunks)
        owed = iter(
            depth
            for n in range(len(trunks) + len(held))
            for depth in (min(target_ys.values()) + n * step,)
            if not any(abs(depth - at) <= COORD_TOLERANCE for at in held)
        )
        expected = {
            line_id: next(owed)
            for line_id in sorted(target_ys, key=target_ys.__getitem__)
        }
        for line_id, trunk in trunks.items():
            expected_y = expected[line_id]
            if abs(trunk.y - expected_y) <= COORD_TOLERANCE:
                continue
            loose = True
            out.append(
                LooseDestinationTail(
                    port_id=bundle.port_id,
                    line_id=line_id,
                    trunk_y=trunk.y,
                    expected_trunk_y=expected_y,
                )
            )
        if loose:
            continue
        targets = peeloff_target_slots(bundle, step, landing_orders)
        for line_id, tail in bundle.per_line.items():
            slot = targets[line_id]
            if not tail_on_slot(tail, slot):
                out.append(
                    PeeloffBundleCrossing(
                        port_id=bundle.port_id,
                        line_id=line_id,
                        peel_x=tail.peel_x,
                        expected_peel_x=slot.peel_x,
                    )
                )

    for bundle in iter_port_peeloff_bundles(routes, graph, step):
        key = (
            bundle.port_id,
            bundle.trunk_sign,
            bundle.vertical_sign,
            bundle.port_lead_sign,
        )
        if key in checked:
            continue
        targets = peeloff_target_slots(bundle, step, landing_orders)
        for line_id, tail in bundle.per_line.items():
            slot = targets[line_id]
            if not tail_on_slot(tail, slot):
                out.append(
                    PeeloffBundleCrossing(
                        port_id=bundle.port_id,
                        line_id=line_id,
                        peel_x=tail.peel_x,
                        expected_peel_x=slot.peel_x,
                    )
                )
    return out


@dataclass(frozen=True)
class PortCornerOvershoot:
    """A route's approach corner overshoots its LEFT/RIGHT port past the box.

    The interior segment reaching a LEFT/RIGHT port turns into the port from
    inside the section.  Its corner (the waypoint before the port) must sit on
    the interior side of the port; when it lands on the *outward* side, the
    stroke bulges past the section boundary and doubles back to the port -- the
    near-edge exit corner defect (issue #1314).
    """

    source: str
    target: str
    line_id: str
    port_id: str
    port_x: float
    corner_x: float
    overshoot: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"route {self.source!r}->{self.target!r} on {self.line_id!r}: "
            f"approach corner x={self.corner_x:.1f} overshoots port "
            f"{self.port_id!r} (x={self.port_x:.1f}) by {self.overshoot:.1f}px, "
            f"bulging outside the section and doubling back"
        )


def check_port_corner_within_bbox(
    graph: MetroGraph,
    routes: list[RoutedPath],
) -> list[PortCornerOvershoot]:
    """Return routes whose interior approach corner overshoots a LEFT/RIGHT port.

    A route reaching a LEFT/RIGHT port from inside its section (the intra-section
    leg ending at an exit port, or starting at an entry port) turns into the port
    with a corner one segment before it.  That corner must lie on the interior
    side of the port; if it lands past the port on the outward side, the route
    leaves the section bbox and doubles back -- the near-edge exit corner defect
    (issue #1314).  The exterior leg of each port (an inter-section route
    departing an exit port or arriving at an entry port) legitimately runs
    outward, so only the interior side is checked.

    The comparison is in X only, and per-line offsets shift endpoints in Y, so
    the raw route points suffice -- no offset application is needed.
    """
    out: list[PortCornerOvershoot] = []
    for r in routes:
        pts = r.points
        if len(pts) < 2:
            continue
        for node, at_end in ((r.edge.target, True), (r.edge.source, False)):
            port = graph.ports.get(node)
            if port is None or port.side not in (PortSide.LEFT, PortSide.RIGHT):
                continue
            interior = at_end != port.is_entry
            if not interior:
                continue
            port_pt = pts[-1] if at_end else pts[0]
            corner = pts[-2] if at_end else pts[1]
            outward = 1.0 if port.side is PortSide.RIGHT else -1.0
            overshoot = outward * (corner[0] - port_pt[0])
            if overshoot > COORD_TOLERANCE:
                out.append(
                    PortCornerOvershoot(
                        source=r.edge.source,
                        target=r.edge.target,
                        line_id=r.line_id,
                        port_id=node,
                        port_x=port_pt[0],
                        corner_x=corner[0],
                        overshoot=overshoot,
                    )
                )
    return out


@dataclass(frozen=True)
class LooseSameDestinationFinalVertical:
    """One final port approach outside its destination bundle slot."""

    port_id: str
    line_id: str
    actual_x: float
    expected_x: float

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        return (
            f"line {self.line_id!r} enters port {self.port_id!r} on "
            f"x={self.actual_x:.1f}, expected destination bundle slot "
            f"x={self.expected_x:.1f}"
        )


def check_same_destination_approach_bundle(
    graph: MetroGraph,
    routes: list[RoutedPath],
) -> list[LooseSameDestinationFinalVertical]:
    """Return eligible H-V-H approaches outside their tight destination slots."""
    out: list[LooseSameDestinationFinalVertical] = []
    step = graph_offset_step(graph)
    for bundle in iter_same_destination_approach_bundles(routes, graph, step):
        slots = same_destination_approach_slots(bundle, graph, step)
        if (
            feasible_same_destination_approach_proposals(graph, routes, bundle, slots)
            is None
        ):
            continue
        for route, tail in bundle.entries:
            expected_x = slots[route.line_id].peel_x
            if abs(tail.peel_x - expected_x) <= COORD_TOLERANCE:
                continue
            out.append(
                LooseSameDestinationFinalVertical(
                    bundle.port_id,
                    route.line_id,
                    tail.peel_x,
                    expected_x,
                )
            )
    return out


class CurveInvariantError(RuntimeError):
    """A rendered route contains a bundle-curve defect.

    Covers a bundle flip (a line crosses its bundle-mate), a non-concentric
    wholesale corner (pinched arcs), or two distinct lines collapsed onto one
    channel.  Raised on the render path itself so a routing handler can never
    silently draw a defective curve, independent of ``compute_layout``'s
    ``validate`` flag.
    """


def _outside_recorded_crossings(
    graph: MetroGraph,
    routes: Sequence[RoutedPath],
    violations: list[BundleOrderViolation],
) -> list[BundleOrderViolation]:
    """*violations* less each pair a recorded entry crossing exchanges on the
    last segment into its entry
    (:func:`~nf_metro.layout.lane_plan.entry_crossing_lines`)."""
    last = {(r.edge.source, r.edge.target): len(r.points) - 2 for r in routes}
    return [
        violation
        for violation in violations
        if violation.segment_index
        != last.get((violation.edge_source, violation.edge_target))
        or not {violation.line_a, violation.line_b}
        <= entry_crossing_lines(graph, violation.edge_target)
    ]


def render_curve_violations(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
    *,
    curve_radius: float | None = None,
    landing_orders: Mapping[str, Sequence[str]] = NO_LANDING_ORDERS,
) -> list[tuple[str, Sequence[_HasMessage]]]:
    """Every render-time curve check, labelled, with the violations it finds.

    The check set :func:`assert_render_curve_invariants` enforces on every
    render.  *landing_orders* holds the landing order the routes' plan decided
    for each port it lands whole.
    """
    if curve_radius is None:
        curve_radius = active_curve_radius()
    return [
        (
            "bundle order (line crosses its bundle-mate)",
            _outside_recorded_crossings(
                graph, routes, check_bundle_order_preserved(routes)
            ),
        ),
        (
            "non-concentric bundle corner",
            check_concentric_bundle_corners(graph, routes, offsets),
        ),
        (
            "planned source bundle corner outside standard machinery",
            check_standard_source_bundle_corner_inputs(routes, offsets),
        ),
        (
            "doubled coincident corner (same-line legs disagree on radius)",
            check_coincident_corner_radii(graph, routes, offsets),
        ),
        (
            "collinear distinct lines",
            check_collinear_distinct_lines(graph, routes, offsets),
        ),
        (
            "same-line parallel descents",
            check_no_same_line_parallel_descents(graph, routes, offsets),
        ),
        (
            "fused co-travelling distinct lines",
            check_no_fused_cotravelling_lines(graph, routes, offsets),
        ),
        (
            "packed-cell same-line handoff",
            check_packed_cell_same_line_handoff(graph, routes, offsets),
        ),
        (
            "riser hugs section edge",
            check_no_riser_hugs_section_edge(graph, routes, offsets),
        ),
        (
            "bare vertical between stacked RIGHT ports",
            check_stacked_right_ports_bow_out(graph, routes, offsets),
        ),
        (
            "merge branch hanging in open space",
            check_merge_branches_meet_trunk(graph, routes, offsets),
        ),
        (
            "route hanging in open space",
            check_no_hanging_routes(graph, routes, offsets),
        ),
        (
            "deferred route offset applied along travel",
            check_deferred_offsets_apply_laterally(routes, offsets),
        ),
        (
            "bottommost-row climb dives below clear corridor",
            check_bottom_row_climb_stays_at_row_level(graph, routes),
        ),
        (
            "bottommost-row climb run off source track",
            check_bottom_row_climb_run_on_source_track(graph, routes),
        ),
        (
            "exit-row bypass steps up over clear corridor",
            check_exit_row_bypass_no_early_upstep(graph, routes),
        ),
        (
            "undeclared gap channel",
            check_gap_channels_materialized(graph, routes),
        ),
        (
            "opposing gap channels under-separated",
            check_opposing_gap_channel_clearance(graph, routes, offsets),
        ),
        (
            "undeclared trunk",
            check_trunks_declared(routes),
        ),
        (
            "peel-off bundle braids into port",
            check_peeloff_concentric(graph, routes, curve_radius, landing_orders),
        ),
        (
            "opposing feeder confluence changes lane order",
            check_opposing_entry_confluence_order(graph, routes),
        ),
        (
            "same-destination final vertical bundle",
            check_same_destination_approach_bundle(graph, routes),
        ),
        ("fan opening geometry", check_fan_opening_geometry(graph, routes, offsets)),
        (
            "planned fan landing curve compressed despite clear runway",
            check_planned_fan_landing_radius(graph, routes, offsets),
        ),
        (
            "inter-section orthogonal turn starved below a formed curve",
            check_orthogonal_turns_form_curves(graph, routes),
        ),
        (
            "merge fan-out branches split off one fork corner",
            check_merge_fanout_pivots_shared(graph, routes, offsets),
        ),
        (
            "port approach corner overshoots the section boundary",
            check_port_corner_within_bbox(graph, routes),
        ),
    ]


def assert_render_curve_invariants(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
    *,
    curve_radius: float | None = None,
    landing_orders: Mapping[str, Sequence[str]] = NO_LANDING_ORDERS,
) -> None:
    """Raise :class:`CurveInvariantError` if the final render routes are defective.

    Runs the bundle-curve correctness checks on the *final* ``route_edges``
    output -- the exact geometry the renderer is about to draw.  The
    stage-boundary guards in :func:`compute_layout` only run under
    ``validate=True`` (off for ``nf-metro render``), so a handler that builds a
    bundle with an inconsistent fan (flip), a hand-picked corner radius
    (non-concentric), or a collapsed channel could reach the canvas unchecked.
    This closes that gap: every render path routes through here, so such a
    curve aborts the render with a message naming the offending edge instead of
    being drawn.

    It is a **backstop**, not the primary correctness mechanism.  Every
    inter-section route is built from a centreline through the bundle builder
    (see ``docs/dev/inter_section_dispatch.mdx``), which makes a flip, a pinch,
    or a collinear overlay impossible by construction.  In normal operation
    these checks never fire; a failure means a genuinely new, un-tabled shape
    reached the renderer built some other way, and the fix is to route it
    through the builder too -- not to relax the check.

    ``graph.permissive`` (``--permissive`` / ``%%metro permissive:``) downgrades
    the abort to a warning, as a supported best-effort render mode.

    A perpendicular entry port whose feeder descends outside the section's
    own box (``graph._cross_column_perp_bridge_ports``) is held on the
    section's column and reached by a best-effort L-shaped lead-in, a shape the
    builder cannot always make clean.  A failure every one of whose named routes
    is such a lead-in downgrades to a warning naming the actionable fix; every
    other failure in the map aborts.

    *landing_orders* is the plan's landing order for each port it decided
    (:func:`~nf_metro.layout.routing.landing_deal.planned_landing_orders` of
    the plan that emitted *routes*).
    """
    if curve_radius is None:
        curve_radius = active_curve_radius()
    named_checks = render_curve_violations(
        graph,
        routes,
        offsets,
        curve_radius=curve_radius,
        landing_orders=landing_orders,
    )
    # A permissive render warns on every failure below, so nothing is bridged.
    bridged_ports: set[str] = (
        set() if graph.permissive else graph._cross_column_perp_bridge_ports
    )
    defects: list[str] = []
    bridged: list[str] = []
    hit_ports: set[str] = set()
    for label, violations in named_checks:
        on_bridge = []
        for violation in violations:
            ports = _bridged_lead_in_ports(violation, bridged_ports)
            if ports:
                on_bridge.append(violation)
                hit_ports |= ports
        _summarise(label, on_bridge, bridged)
        _summarise(label, [v for v in violations if v not in on_bridge], defects)

    if bridged:
        sections = sorted({graph.ports[pid].section_id for pid in hit_ports})
        warnings.warn(
            f"section(s) {', '.join(sections)} have a perpendicular connection "
            f"bridged across grid columns; routing draws a best-effort lead-in "
            f"and the bundle geometry along it may be imperfect. "
            f"{FLOW_ALIGNED_PORT_ADVICE}\n  " + "\n  ".join(bridged),
            category=LayoutGeometryWarning,
            stacklevel=2,
        )
    if not defects:
        return

    detail = "\n  ".join(defects)
    msg = (
        "render aborted: a routing handler produced defective bundle curves. "
        "The handler for the named edge built the bundle with an inconsistent "
        "fan (flip), a hand-picked corner radius (non-concentric), or a "
        "collapsed channel. Size wholesale corners via "
        "concentric_corner_radius_at and fan every leg consistently.\n  "
        f"{detail}"
    )
    if graph.permissive:
        warnings.warn(msg, category=PermissiveGuardWarning, stacklevel=2)
        return
    raise CurveInvariantError(msg)


# ---------------------------------------------------------------------------
# A bypass is one whole-lane detour
# ---------------------------------------------------------------------------


class BypassClause(StrEnum):
    """The ways a drawn bypass fails to be one whole-lane detour."""

    # A route of the leg runs through another station's drawn marker, whichever
    # line it carries.
    MARKER_STRIKE = "marker_strike"
    # One authored edge resolves to more than one path.
    DRAWN_TWICE = "drawn_twice"
    # A helper serves a station outside the flow span between the leg's ends.
    STRAY_HELPER = "stray_helper"
    # A displaced helper sits inside one column slot of a column neighbour.
    PART_LANE_DETOUR = "part_lane_detour"
    # A helper detours round a column none of whose stations lies within one
    # column slot of either end lane.
    NEEDLESS_DETOUR = "needless_detour"
    # A leg's displaced helpers do not share one lane.
    CHAIN_CHANGES_LANE = "chain_changes_lane"
    # One line has several displaced helpers round the same station.
    UNSHARED_LOOP = "unshared_loop"
    # A loop that returns to its lane has its flat run off the centre of the
    # stations it skips.
    LOOP_OFF_CENTRE = "loop_off_centre"


@dataclass(frozen=True)
class BypassDetourViolation:
    """A leg that passes a station is not one whole-lane detour round it.

    ``source_id`` and ``target_id`` are the leg's endpoints (the authored
    edge's, for ``drawn_twice``; absent for ``unshared_loop``, which spans
    legs), and ``station_id`` is the station the clause is about.
    """

    clause: BypassClause
    line_id: str
    detail: str
    source_id: str | None = None
    target_id: str | None = None
    station_id: str | None = None

    def message(self) -> str:
        """Human-readable summary suitable for the engine error message."""
        leg = (
            f" leg {self.source_id!r} -> {self.target_id!r}"
            if self.source_id and self.target_id
            else ""
        )
        at = f" at station {self.station_id!r}" if self.station_id else ""
        return (
            f"bypass clause {self.clause.value!r}: line {self.line_id!r}{leg}{at}: "
            f"{self.detail}"
        )


@dataclass(frozen=True)
class _BypassLeg:
    """One stretch of an authored edge between two non-helper nodes.

    ``flow`` and ``lane`` are the axes along and across the flow of the leg's
    section, ``lane.step`` being the lane pitch.
    """

    source: str
    target: str
    line_id: str
    helpers: tuple[str, ...]
    section_id: str
    flow: Axis
    lane: Axis
    source_flow: float
    target_flow: float
    source_lane: float
    target_lane: float
    routes: tuple[RoutedPath, ...]

    def violation(
        self, clause: BypassClause, station_id: str | None, detail: str
    ) -> BypassDetourViolation:
        return BypassDetourViolation(
            clause,
            self.line_id,
            detail,
            source_id=self.source,
            target_id=self.target,
            station_id=station_id,
        )


@dataclass
class _Point:
    """A route point, readable through :meth:`Axis.get` like a station."""

    x: float
    y: float


def _strictly_between(value: float, end_a: float, end_b: float) -> bool:
    low, high = sorted((end_a, end_b))
    return low + COORD_TOLERANCE < value < high - COORD_TOLERANCE


def _within(value: float, end_a: float, end_b: float) -> bool:
    low, high = sorted((end_a, end_b))
    return low - COORD_TOLERANCE <= value <= high + COORD_TOLERANCE


def _bypass_legs(path: Sequence[ResolvedEdge]) -> list[tuple[ResolvedEdge, ...]]:
    """Split a resolved edge path after every edge that ends on a real node."""
    legs: list[tuple[ResolvedEdge, ...]] = []
    current: list[ResolvedEdge] = []
    for edge in path:
        current.append(edge)
        if not is_bypass_v(edge.target):
            legs.append(tuple(current))
            current = []
    if current:
        legs.append(tuple(current))
    return legs


def _leg_section(graph: MetroGraph, edges: tuple[ResolvedEdge, ...]) -> str | None:
    """The section a leg is drawn in, or ``None`` for a cross-section leg."""
    if len(edges) > 1:
        return graph.stations[edges[0].target].section_id
    source_section = graph.section_for_station(edges[0].source)
    target_section = graph.section_for_station(edges[0].target)
    return source_section if source_section == target_section else None


def _make_bypass_leg(
    graph: MetroGraph,
    edges: tuple[ResolvedEdge, ...],
    routes_by_edge: Mapping[tuple[str, str, str], list[RoutedPath]],
) -> _BypassLeg | None:
    source, target = edges[0].source, edges[-1].target
    stations = graph.stations
    if source not in stations or target not in stations:
        return None
    section = graph.sections.get(_leg_section(graph, edges) or "")
    if section is None:
        return None
    frame = AxisFrame.for_direction(
        section.direction,
        graph._resolved_x_spacing or X_SPACING,
        graph._resolved_y_spacing or Y_SPACING,
    )
    flow, lane = frame.primary, frame.secondary
    return _BypassLeg(
        source=source,
        target=target,
        line_id=edges[0].line_id,
        helpers=tuple(edge.target for edge in edges[:-1]),
        section_id=section.id,
        flow=flow,
        lane=lane,
        source_flow=flow.get(stations[source]),
        target_flow=flow.get(stations[target]),
        source_lane=lane.get(stations[source]),
        target_lane=lane.get(stations[target]),
        routes=tuple(
            route
            for edge in edges
            for route in routes_by_edge.get(
                (edge.source, edge.target, edge.line_id), []
            )
        ),
    )


def _marker_boxes(
    graph: MetroGraph,
    offsets: dict[tuple[str, str], float],
    leg: _BypassLeg,
) -> list[tuple[str, tuple[float, float, float, float]]]:
    """Drawn marker boxes of the leg's section's stations, bar the leg's ends.

    A box spans the bundle's drawn offsets (:func:`drawn_bundle_span`), which sit
    on the side the renderer draws them, across the section's lane axis.
    """
    from nf_metro.layout.routing.offsets import drawn_bundle_span

    radius = active_metrics().station_radius * graph.stroke_scale
    boxes = []
    for sid in graph.sections[leg.section_id].station_ids:
        station = graph.stations.get(sid)
        if (
            station is None
            or station.is_port
            or station.is_hidden
            or sid in graph.junction_ids
            or sid in (leg.source, leg.target)
            or marker_cross_exempt(graph, sid)
        ):
            continue
        low, high = drawn_bundle_span(graph, station, offsets)
        centre = leg.lane.get(station) + (low + high) / 2
        half = (high - low) / 2 + radius
        if leg.lane.name == "x":
            box = (centre - half, station.y - radius, centre + half, station.y + radius)
        else:
            box = (station.x - radius, centre - half, station.x + radius, centre + half)
        boxes.append((sid, box))
    return boxes


def _first_segment_in(
    points: Sequence[tuple[float, float]], box: tuple[float, float, float, float]
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    for a, b in zip(points, points[1:]):
        if segment_intersects_bbox(a[0], a[1], b[0], b[1], box):
            return a, b
    return None


def _marker_strikes(
    leg: _BypassLeg,
    boxes: Sequence[tuple[str, tuple[float, float, float, float]]],
    drawn: Mapping[int, list[tuple[float, float]]],
) -> list[BypassDetourViolation]:
    found = []
    for sid, box in boxes:
        for route in leg.routes:
            hit = _first_segment_in(drawn[id(route)], box)
            if hit is not None:
                (x0, y0), (x1, y1) = hit
                found.append(
                    leg.violation(
                        BypassClause.MARKER_STRIKE,
                        sid,
                        f"runs through the marker on ({x0:.1f}, {y0:.1f}) -> "
                        f"({x1:.1f}, {y1:.1f})",
                    )
                )
                break
    return found


def _off_lane(graph: MetroGraph, leg: _BypassLeg, helper_id: str) -> bool:
    return (
        abs(leg.lane.get(graph.stations[helper_id]) - leg.source_lane) > COORD_TOLERANCE
    )


def _displaced_helpers(graph: MetroGraph, leg: _BypassLeg) -> list[str]:
    """The leg's helpers that sit off the lane the leg starts on."""
    return [v for v in leg.helpers if _off_lane(graph, leg, v)]


def _column_slot(
    graph: MetroGraph, leg: _BypassLeg, helper_id: str
) -> tuple[list[float], float]:
    """The lanes of a helper's column peers, and the column's slot.

    A helper is an ordinary station of the column it passes, so its detour is
    measured in that column's own spacing: the lane pitch, or the narrower gap
    two neighbouring peers of the helper keep where the column packs tighter.
    The column is the skipped station's, wherever along the flow the helper
    itself is drawn, unless that station lies outside the leg's span.
    """
    helper = graph.stations[helper_id]
    skipped = graph.stations.get(helper.bypasses_station_id or "", helper)
    helper_flow = leg.flow.get(skipped)
    if not _strictly_between(helper_flow, leg.source_flow, leg.target_flow):
        helper_flow = leg.flow.get(helper)
    lanes = sorted(
        leg.lane.get(station)
        for sid in graph.sections[leg.section_id].station_ids
        if sid != helper_id
        and (station := graph.stations.get(sid)) is not None
        and not station.is_port
        and not station.off_track
        and sid not in graph.junction_ids
        and abs(leg.flow.get(station) - helper_flow) <= COORD_TOLERANCE
    )
    helper_lane = leg.lane.get(graph.stations[helper_id])
    gaps = [
        b - a
        for a, b in zip(lanes, lanes[1:])
        if b - a > COORD_TOLERANCE and not a < helper_lane < b
    ]
    return lanes, min([*gaps, leg.lane.step])


def _helper_clauses(graph: MetroGraph, leg: _BypassLeg) -> list[BypassDetourViolation]:
    stations = graph.stations
    found: list[BypassDetourViolation] = []
    end_lanes = (leg.source_lane, leg.target_lane)
    clear_columns: list[str] = []
    displaced = 0
    for helper_id in leg.helpers:
        skipped_id = stations[helper_id].bypasses_station_id
        if skipped_id not in stations:
            continue
        skipped = stations[skipped_id]
        if not _strictly_between(
            leg.flow.get(skipped), leg.source_flow, leg.target_flow
        ):
            found.append(
                leg.violation(
                    BypassClause.STRAY_HELPER,
                    skipped_id,
                    f"helper {helper_id!r} serves a station outside the leg's span",
                )
            )
        if not _off_lane(graph, leg, helper_id):
            continue
        displaced += 1
        peers, slot = _column_slot(graph, leg, helper_id)
        helper_lane = leg.lane.get(stations[helper_id])
        nearest = min((abs(lane - helper_lane) for lane in peers), default=slot)
        # The row pitch is the lane unit only where lanes stack along Y.
        if leg.lane.name == "y" and nearest < slot - COORD_TOLERANCE:
            found.append(
                leg.violation(
                    BypassClause.PART_LANE_DETOUR,
                    skipped_id,
                    f"helper {helper_id!r} sits {nearest:.1f} from a column "
                    f"neighbour, inside its {slot:.1f} slot",
                )
            )
        if all(
            abs(lane - end) > slot + COORD_TOLERANCE
            for lane in peers
            for end in end_lanes
        ):
            clear_columns.append(skipped_id)
    # A chained detour is one detour: it is needless only when no column it
    # passes holds a station within a slot of the leg's lane.
    if displaced and len(clear_columns) == displaced:
        found.append(
            leg.violation(
                BypassClause.NEEDLESS_DETOUR,
                clear_columns[0],
                "the leg detours round columns with no station within one "
                "column slot of either end lane",
            )
        )
    return found


def _leaves_lane_at(leg: _BypassLeg, flow: float) -> bool:
    """Whether the leg's drawn route is off its source lane at *flow*."""
    for route in leg.routes:
        for a, b in zip(route.points, route.points[1:]):
            fa, fb = leg.flow.get(_Point(*a)), leg.flow.get(_Point(*b))
            if (
                not min(fa, fb) - COORD_TOLERANCE
                <= flow
                <= max(fa, fb) + COORD_TOLERANCE
            ):
                continue
            la, lb = leg.lane.get(_Point(*a)), leg.lane.get(_Point(*b))
            t = 0.0 if abs(fb - fa) <= COORD_TOLERANCE else (flow - fa) / (fb - fa)
            if abs(la + t * (lb - la) - leg.source_lane) > COORD_TOLERANCE:
                return True
    return False


def _loop_off_centre(
    leg: _BypassLeg, skipped_flows: Sequence[float], skipped_id: str
) -> BypassDetourViolation | None:
    """The flat of a returning loop must be centred over the stations it skips."""
    points = [_Point(*p) for route in leg.routes for p in route.points]
    if not points:
        return None
    depths = [abs(leg.lane.get(p) - leg.source_lane) for p in points]
    deepest = max(depths)
    flat = [
        leg.flow.get(p)
        for p, depth in zip(points, depths)
        if deepest - depth <= COORD_TOLERANCE
    ]
    flat_lo, flat_hi = min(flat), max(flat)
    offset = (flat_lo + flat_hi) / 2 - (min(skipped_flows) + max(skipped_flows)) / 2
    if abs(offset) <= COORD_TOLERANCE:
        return None
    return leg.violation(
        BypassClause.LOOP_OFF_CENTRE,
        skipped_id,
        f"loop flat {flat_lo:.1f}-{flat_hi:.1f} sits {offset:+.1f} off the centre "
        f"of the {len(skipped_flows)} station(s) it skips",
    )


def _leg_clauses(
    graph: MetroGraph,
    offsets: dict[tuple[str, str], float],
    leg: _BypassLeg,
    drawn: Mapping[int, list[tuple[float, float]]],
) -> list[BypassDetourViolation]:
    boxes = _marker_boxes(graph, offsets, leg)
    found = _marker_strikes(leg, boxes, drawn)
    found += _helper_clauses(graph, leg)
    displaced = _displaced_helpers(graph, leg)
    helper_lanes = [leg.lane.get(graph.stations[v]) for v in displaced]
    if helper_lanes and max(helper_lanes) - min(helper_lanes) > COORD_TOLERANCE:
        found.append(
            leg.violation(
                BypassClause.CHAIN_CHANGES_LANE,
                None,
                "its helpers sit on different lanes: "
                + ", ".join(f"{lane:.1f}" for lane in helper_lanes),
            )
        )
    # A station the leg passes on its own lane is struck, judged as one
    # above, not skipped: the loop is centred over the ones it leaves the
    # lane to pass.
    skipped = [
        (sid, flow)
        for sid, _box in boxes
        if _strictly_between(
            flow := leg.flow.get(graph.stations[sid]),
            leg.source_flow,
            leg.target_flow,
        )
        and _within(leg.lane.get(graph.stations[sid]), leg.source_lane, leg.target_lane)
        and _leaves_lane_at(leg, flow)
    ]
    returns_to_lane = abs(leg.source_lane - leg.target_lane) <= COORD_TOLERANCE
    if displaced and returns_to_lane and skipped:
        off_centre = _loop_off_centre(
            leg, [flow for _sid, flow in skipped], skipped[0][0]
        )
        if off_centre is not None:
            found.append(off_centre)
    return found


def _unshared_loops(
    graph: MetroGraph, legs: Sequence[_BypassLeg]
) -> list[BypassDetourViolation]:
    """Lines that detour round one station with more than one helper."""
    loops: dict[tuple[str, str], set[str]] = defaultdict(set)
    for leg in legs:
        for helper_id in _displaced_helpers(graph, leg):
            skipped_id = graph.stations[helper_id].bypasses_station_id
            if skipped_id in graph.stations:
                loops[(skipped_id, leg.line_id)].add(helper_id)
    return [
        BypassDetourViolation(
            BypassClause.UNSHARED_LOOP,
            line_id,
            f"{len(helpers)} helpers detour round it separately: "
            + ", ".join(sorted(helpers)),
            station_id=station_id,
        )
        for (station_id, line_id), helpers in loops.items()
        if len(helpers) > 1
    ]


def check_bypass_is_one_whole_lane_detour(
    graph: MetroGraph,
    routes: list[RoutedPath],
    offsets: dict[tuple[str, str], float],
) -> list[BypassDetourViolation]:
    """Return each way a drawn bypass is not one whole-lane detour.

    A leg passing a station is drawn as one detour: a single helper path
    displaced a whole lane pitch, centred over the stations it skips, and drawn
    once.  Each authored edge's resolved paths are cut into legs at the real
    stations they reach, and a leg drawn inside one section is measured on that
    section's drawn geometry against :class:`BypassClause`.

    Reported against the corpus, not the render path: the defects render without
    aborting, so ``tests/test_bypass_detour_oracle_2140.py`` lists the fixtures
    that carry one.
    """
    resolution = graph.route_resolution
    if resolution is None:
        return []
    routes_by_edge: dict[tuple[str, str, str], list[RoutedPath]] = defaultdict(list)
    for route in routes:
        routes_by_edge[(route.edge.source, route.edge.target, route.line_id)].append(
            route
        )
    drawn = {id(route): apply_route_offsets(route, offsets) for route in routes}
    legs: list[_BypassLeg] = []
    violations: list[BypassDetourViolation] = []
    for record in resolution.authored_edges:
        if len(record.edge_paths) > 1:
            first = record.edge_paths[0]
            violations.append(
                BypassDetourViolation(
                    BypassClause.DRAWN_TWICE,
                    first[0].line_id,
                    f"authored edge {record.authored_edge_id} is drawn along "
                    f"{len(record.edge_paths)} paths",
                    source_id=first[0].source,
                    target_id=first[-1].target,
                )
            )
        seen: set[tuple[ResolvedEdge, ...]] = set()
        for path in record.edge_paths:
            for edges in _bypass_legs(path):
                if edges in seen:
                    continue
                seen.add(edges)
                leg = _make_bypass_leg(graph, edges, routes_by_edge)
                if leg is not None:
                    legs.append(leg)
                    violations += _leg_clauses(graph, offsets, leg, drawn)
    return violations + _unshared_loops(graph, legs)


class RecordRunClearanceError(RuntimeError):
    """A run drawn on its corridor record stands closer to a section box or
    header than the clearance its axis owes."""


@dataclass(frozen=True)
class RecordRunClearance:
    """One drawn record run too close to a section it neither leaves nor
    enters, or to a section header."""

    edge: tuple[str, str, str]
    section_id: str
    keepout: Literal["box", "header"]
    distance: float
    limit: float
    at: float
    span: tuple[float, float]

    def message(self) -> str:
        source, target, line_id = self.edge
        return (
            f"record run {source}->{target} line {line_id!r} at {self.at:g} "
            f"({self.span[0]:g}..{self.span[1]:g}) stands {self.distance:.1f}px "
            f"off {self.section_id}'s {self.keepout}, short of {self.limit:g}px"
        )


def _clearance_node_sections(graph: MetroGraph) -> dict[str, frozenset[str]]:
    """The sections each route end belongs to for the clearance check.

    A station or port belongs to its own section.  A fork junction, which
    stands in no section, belongs to the section of the exit port that feeds
    it and to no other; a merge node to the section of the entry port it
    feeds."""
    fed_by_exit: defaultdict[str, set[str]] = defaultdict(set)
    feeds_entry: defaultdict[str, set[str]] = defaultdict(set)
    for edge in graph.edges:
        source = graph.ports.get(edge.source)
        target = graph.ports.get(edge.target)
        if source is not None and not source.is_entry and target is None:
            station = graph.stations.get(edge.target)
            if station is None or not station.section_id:
                fed_by_exit[edge.target].add(source.section_id)
        if target is not None and target.is_entry and source is None:
            station = graph.stations.get(edge.source)
            if station is None or not station.section_id:
                feeds_entry[edge.source].add(target.section_id)
    out: dict[str, frozenset[str]] = {}
    for node in {*graph.stations, *graph.ports, *fed_by_exit, *feeds_entry}:
        station = graph.stations.get(node)
        port = graph.ports.get(node)
        if station is not None and station.section_id:
            out[node] = frozenset({station.section_id})
        elif port is not None:
            out[node] = frozenset({port.section_id})
        else:
            out[node] = frozenset(fed_by_exit[node] or feeds_entry[node])
    return out


def check_record_run_clearance(
    graph: MetroGraph,
    routes: Sequence[RoutedPath],
    polylines: Sequence[Sequence[tuple[float, float]]],
    header_keepouts: Mapping[str, tuple[float, float, float, float]],
) -> list[RecordRunClearance]:
    """Drawn record runs closer to a box or header than their axis allows.

    Measured from the final polylines, the section boxes and the header
    keepouts alone, for every route its corridor record states a turn or more.
    Each axis-aligned segment keeps :func:`inter_row_edge_clearance` off a box it
    runs across (along x) and ``EDGE_TO_BUNDLE_CLEARANCE`` off one it runs
    beside (along y), for every box holding neither end of the route whose
    extent along the segment overlaps it.  A segment standing between two
    boxes of one grid column (row, for a segment along x) whose facing edges
    are closer than two of those clearances is held to equal distance from
    both instead.  Every header keepout the segment passes is kept
    ``SECTION_HEADER_ROUTE_CLEARANCE`` off.  A segment through a box or a
    header is a crossing, which other checks own.
    """
    record = corridor_record_of(graph)
    if record is None:
        return []
    tol = SAME_COORD_TOLERANCE
    row_limit = inter_row_edge_clearance()
    owners = _clearance_node_sections(graph)
    boxes = {
        sid: (s.bbox_x, s.bbox_y, s.bbox_x + s.bbox_w, s.bbox_y + s.bbox_h)
        for sid, s in graph.sections.items()
        if s.bbox_w > 0 and s.bbox_h > 0
    }
    out: list[RecordRunClearance] = []
    for route, polyline in zip(routes, polylines, strict=True):
        key = (route.edge.source, route.edge.target, route.line_id)
        if len(record.runs.get(key, ())) < 2:
            continue
        own = owners.get(key[0], frozenset()) | owners.get(key[1], frozenset())
        for (x0, y0), (x1, y1) in zip(polyline, polyline[1:]):
            along_x = abs(y0 - y1) <= tol < abs(x0 - x1)
            along_y = abs(x0 - x1) <= tol < abs(y0 - y1)
            if not (along_x or along_y):
                continue
            at = y0 if along_x else x0
            lo, hi = sorted((x0, x1) if along_x else (y0, y1))

            def gaps(
                rects: Mapping[str, tuple[float, float, float, float]],
            ) -> dict[str, tuple[float, int]]:
                found: dict[str, tuple[float, int]] = {}
                for sid, (bx0, by0, bx1, by1) in rects.items():
                    a0, a1, n0, n1 = (
                        (bx0, bx1, by0, by1) if along_x else (by0, by1, bx0, bx1)
                    )
                    if hi <= a0 + tol or lo >= a1 - tol:
                        continue
                    if at < n0:
                        found[sid] = (n0 - at, 1)
                    elif at > n1:
                        found[sid] = (at - n1, -1)
                return found

            limit = row_limit if along_x else EDGE_TO_BUNDLE_CLEARANCE
            near = {
                sid: gap
                for sid, gap in gaps(boxes).items()
                if sid not in own and gap[0] < limit - COORD_TOLERANCE_FINE
            }
            for sid, (distance, side) in near.items():
                cell = graph.sections[sid]
                facing = [
                    other_distance
                    for other, (other_distance, other_side) in gaps(boxes).items()
                    if other not in own
                    and other_side == -side
                    and (
                        graph.sections[other].grid_col == cell.grid_col
                        if along_y
                        else graph.sections[other].grid_row == cell.grid_row
                    )
                    and distance + other_distance < 2 * limit
                ]
                if any(abs(distance - other) <= tol for other in facing):
                    continue
                out.append(
                    RecordRunClearance(key, sid, "box", distance, limit, at, (lo, hi))
                )
            for sid, (distance, _side) in gaps(header_keepouts).items():
                if distance < SECTION_HEADER_ROUTE_CLEARANCE - COORD_TOLERANCE_FINE:
                    out.append(
                        RecordRunClearance(
                            key,
                            sid,
                            "header",
                            distance,
                            SECTION_HEADER_ROUTE_CLEARANCE,
                            at,
                            (lo, hi),
                        )
                    )
    return out


@dataclass(frozen=True)
class RecordCornerSpread:
    """Two record routes turning together whose drawn arcs have two centres."""

    edges: tuple[tuple[str, str, str], tuple[str, str, str]]
    corners: tuple[tuple[float, float], tuple[float, float]]
    offset: float
    spread: float

    def message(self) -> str:
        (a_source, a_target, a_line), (b_source, b_target, b_line) = self.edges
        return (
            f"non-concentric record corner: {a_source}->{a_target} line "
            f"{a_line!r} at {self.corners[0]} and {b_source}->{b_target} line "
            f"{b_line!r} at {self.corners[1]}, {self.offset:g}px apart on both "
            f"legs, draw arcs whose centres stand {self.spread:.2f}px apart"
        )


class _DrawnCorner(NamedTuple):
    route: int
    edge: tuple[str, str, str]
    corner: tuple[float, float]
    incoming: tuple[float, float]
    outgoing: tuple[float, float]
    centre: tuple[float, float]
    incoming_span: tuple[float, float]
    outgoing_span: tuple[float, float]


def _drawn_unit(
    start: tuple[float, float], end: tuple[float, float]
) -> tuple[float, float] | None:
    length = math.hypot(end[0] - start[0], end[1] - start[1])
    if length < 1e-9:
        return None
    return ((end[0] - start[0]) / length, (end[1] - start[1]) / length)


def _drawn_arc_centre(
    before: tuple[float, float],
    incoming: tuple[float, float],
    after: tuple[float, float],
    outgoing: tuple[float, float],
) -> tuple[float, float] | None:
    """Where the normals to the legs at the drawn tangent points meet."""
    turn = incoming[0] * outgoing[1] - incoming[1] * outgoing[0]
    if abs(turn) < 1e-9:
        return None
    side = 1.0 if turn > 0 else -1.0
    n_in = (-incoming[1] * side, incoming[0] * side)
    n_out = (-outgoing[1] * side, outgoing[0] * side)
    det = n_out[0] * n_in[1] - n_in[0] * n_out[1]
    if abs(det) < 1e-12:
        return None
    gap_x, gap_y = after[0] - before[0], after[1] - before[1]
    along = (n_out[0] * gap_y - gap_x * n_out[1]) / det
    return (before[0] + along * n_in[0], before[1] + along * n_in[1])


def check_record_corner_concentricity(
    graph: MetroGraph,
    routes: Sequence[RoutedPath],
    polylines: Sequence[Sequence[tuple[float, float]]],
    curve_radii: Sequence[Sequence[float] | None],
    curve_radius: float,
) -> list[RecordCornerSpread]:
    """Record-route corners that turn together but are drawn off one centre.

    Each arc centre is found from the drawn stroke alone: where the normals to
    the two legs at its drawn tangent points meet.  Two corners of different
    routes, both drawn on their corridor record, turn together when their
    incoming legs run the same way, their outgoing legs run the same way, the
    legs overlap on both sides of the corner, and one route stands the same
    signed distance from the other on both legs (a lane that changes sides at
    the corner is a crossing, not a nested pair).  Such a pair is a parallel
    offset of one stroke, so its arcs share a centre.
    """
    from nf_metro.layout.routing.corners import curve_tangents, resolve_curve_radii

    record = corridor_record_of(graph)
    if record is None:
        return []
    tol = SAME_COORD_TOLERANCE
    by_turn: defaultdict[tuple[float, ...], list[_DrawnCorner]] = defaultdict(list)
    for index, (route, polyline, radii) in enumerate(
        zip(routes, polylines, curve_radii, strict=True)
    ):
        edge = (route.edge.source, route.edge.target, route.line_id)
        if len(record.runs.get(edge, ())) < 2:
            continue
        points = [(float(x), float(y)) for x, y in polyline]
        resolved = resolve_curve_radii(
            points,
            None if radii is None else list(radii),
            default_radius=curve_radius,
        )
        for rank, tangent in enumerate(curve_tangents(points, resolved), start=1):
            if not tangent.curved:
                continue
            incoming = _drawn_unit(points[rank - 1], points[rank])
            outgoing = _drawn_unit(points[rank], points[rank + 1])
            if incoming is None or outgoing is None:
                continue
            centre = _drawn_arc_centre(
                tangent.before, incoming, tangent.after, outgoing
            )
            if centre is None:
                continue

            def span(
                far: tuple[float, float], axis: tuple[float, float]
            ) -> tuple[float, float]:
                ends = (
                    far[0] * axis[0] + far[1] * axis[1],
                    tangent.corner[0] * axis[0] + tangent.corner[1] * axis[1],
                )
                return (min(ends), max(ends))

            by_turn[tuple(round(value, 6) for value in (*incoming, *outgoing))].append(
                _DrawnCorner(
                    index,
                    edge,
                    tangent.corner,
                    incoming,
                    outgoing,
                    centre,
                    span(points[rank - 1], incoming),
                    span(points[rank + 1], outgoing),
                )
            )

    out: list[RecordCornerSpread] = []
    for corners in by_turn.values():
        for position, a in enumerate(corners):
            for b in corners[position + 1 :]:
                if a.route == b.route:
                    continue
                dx, dy = b.corner[0] - a.corner[0], b.corner[1] - a.corner[1]
                incoming_offset = a.incoming[0] * dy - a.incoming[1] * dx
                outgoing_offset = a.outgoing[0] * dy - a.outgoing[1] * dx
                if (
                    abs(incoming_offset) <= tol
                    or abs(incoming_offset - outgoing_offset) > tol
                    or min(a.incoming_span[1], b.incoming_span[1])
                    <= max(a.incoming_span[0], b.incoming_span[0])
                    or min(a.outgoing_span[1], b.outgoing_span[1])
                    <= max(a.outgoing_span[0], b.outgoing_span[0])
                ):
                    continue
                spread = math.hypot(
                    a.centre[0] - b.centre[0], a.centre[1] - b.centre[1]
                )
                if spread > tol:
                    out.append(
                        RecordCornerSpread(
                            (a.edge, b.edge),
                            (a.corner, b.corner),
                            abs(incoming_offset),
                            spread,
                        )
                    )
    return out


def _summarise(label: str, violations: Sequence[_HasMessage], out: list[str]) -> None:
    """Append one ``[label] first-message (+N more)`` line when non-empty."""
    if not violations:
        return
    extra = f" (+{len(violations) - 1} more)" if len(violations) > 1 else ""
    out.append(f"[{label}] {violations[0].message()}{extra}")


_EDGE_FIELDS = ("edge", "edge_a", "edge_b")
_EDGE_FIELD_PAIRS = (("source", "target"), ("edge_source", "edge_target"))


def _violation_edges(violation: _HasMessage) -> set[tuple[str, str]]:
    """The ``(source, target)`` edges a violation names in its fields."""
    edges: set[tuple[str, str]] = set()
    for name in _EDGE_FIELDS:
        if hasattr(violation, name):
            source, target = getattr(violation, name)
            edges.add((source, target))
    for src, tgt in _EDGE_FIELD_PAIRS:
        if hasattr(violation, src) and hasattr(violation, tgt):
            edges.add((getattr(violation, src), getattr(violation, tgt)))
    return edges


def _bridged_lead_in_ports(violation: _HasMessage, bridged_ports: set[str]) -> set[str]:
    """The bridged ports *violation*'s edges lead into, when every edge does.

    Empty otherwise.  A violation naming no edge is never on the bridge: it
    cannot be pinned to the best-effort lead-in, so it keeps its hard abort.
    """
    targets = {target for _source, target in _violation_edges(violation)}
    return targets if targets and targets <= bridged_ports else set()


def _check_spec(
    fn: Callable[..., Any],
    tier: str,
    *,
    issue_pin: tuple[str, ...] = (),
    narrow_reason: str | None = None,
) -> GuardSpec:
    """Build a :class:`GuardSpec` for a routing ``check_*`` invariant.

    ``needs`` is read from the function signature, so the classification stays
    correct if a check gains or drops an input.  Unlike a guard -- which always
    takes ``(graph, phase)`` positionally and lists only the *extra* keyword
    inputs in ``needs`` -- a check has no universal first argument, so ``needs``
    is the subset of ``graph`` / ``routes`` / ``offsets`` it takes.  A check
    that requires nothing else is dispatched by passing every ``needs`` entry
    as a keyword (see ``scripts/guard_cost_audit.py``); the render plan's
    checks also require the drawn geometry, which only the render plan holds.
    """
    params = set(inspect.signature(fn).parameters)
    return GuardSpec(
        fn=fn,
        tier=tier,
        needs=frozenset(params & {"graph", "routes", "offsets"}),
        issue_pin=issue_pin,
        narrow_reason=narrow_reason,
    )


# The routing invariants, classified with the same schema as the guard
# registry (``phases/guards.py``).  Unlike ``_guard_*`` these return violation
# lists rather than raising, so this is a *classification* registry, not a
# routing pipeline; the runtime chokepoint is :func:`assert_render_curve_invariants`.
#
# Tier A == always-on: run on every render, through that chokepoint or through
# a render-plan guard on the drawn geometry (``render/svg.py``), which holds
# the drawn polylines, corner radii and header keepouts the chokepoint lacks.
# Tier B == validate-only: invoked by a ``_guard_*`` wrapper, so they reach
# the canvas only under ``compute_layout(validate=True)``.  See
# ``docs/dev/guard_tiers.md``.
CHECK_REGISTRY: tuple[GuardSpec, ...] = (
    # --- Tier A: the always-on render chokepoint set (in chokepoint order) ---
    _check_spec(check_bundle_order_preserved, "A"),
    _check_spec(check_concentric_bundle_corners, "A"),
    _check_spec(check_standard_source_bundle_corner_inputs, "A"),
    _check_spec(check_coincident_corner_radii, "A"),
    _check_spec(check_collinear_distinct_lines, "A"),
    _check_spec(check_no_same_line_parallel_descents, "A"),
    _check_spec(
        check_no_fused_cotravelling_lines,
        "A",
        issue_pin=("#1660",),
        narrow_reason=(
            "Reported only where at least one of the two tracks can be "
            "re-seated. Two plan-owned tracks hold the coordinate their plans "
            "state, which nothing on the render path may move, so reporting "
            "them would abort every render carrying a defect this chokepoint "
            "cannot get repaired -- that belongs to the plan, not here."
        ),
    ),
    _check_spec(check_packed_cell_same_line_handoff, "A"),
    _check_spec(check_no_riser_hugs_section_edge, "A"),
    _check_spec(check_stacked_right_ports_bow_out, "A"),
    _check_spec(check_merge_branches_meet_trunk, "A"),
    _check_spec(check_no_hanging_routes, "A"),
    _check_spec(check_deferred_offsets_apply_laterally, "A"),
    _check_spec(check_bottom_row_climb_stays_at_row_level, "A"),
    _check_spec(check_bottom_row_climb_run_on_source_track, "A"),
    _check_spec(check_exit_row_bypass_no_early_upstep, "A"),
    _check_spec(check_gap_channels_materialized, "A"),
    _check_spec(check_opposing_gap_channel_clearance, "A"),
    _check_spec(check_trunks_declared, "A"),
    _check_spec(check_peeloff_concentric, "A"),
    _check_spec(check_opposing_entry_confluence_order, "A"),
    _check_spec(
        check_same_destination_approach_bundle,
        "A",
        issue_pin=("#1746",),
        narrow_reason=(
            "Restricted to complete side-entry groups with one route per line, "
            "one direction triple, a common destination suffix and vertical "
            "run, and nearby channels in one column gap. Planned, obstructed, "
            "rail, partial and counter-running groups remain outside the guard."
        ),
    ),
    _check_spec(check_fan_opening_geometry, "A"),
    _check_spec(check_planned_fan_landing_radius, "A"),
    _check_spec(check_orthogonal_turns_form_curves, "A"),
    _check_spec(check_merge_fanout_pivots_shared, "A"),
    _check_spec(check_port_corner_within_bbox, "A"),
    # --- Tier A: the render plan's guards on the drawn geometry ---
    _check_spec(check_record_run_clearance, "A"),
    _check_spec(check_record_corner_concentricity, "A"),
    # --- Tier B: invoked only by a validate-path ``_guard_*`` wrapper ---
    _check_spec(check_tb_exit_corner_preserves_column_order, "B"),
    _check_spec(
        check_stacked_split_no_line_recrossing,
        "B",
        issue_pin=("#1720",),
        narrow_reason=(
            "Scoped to repeated crossings by a distinct-line pair inside a "
            "horizontal split consumer fed by one direct stacked same-side "
            "half-turn. A single weave can be required elsewhere, but the "
            "second crossing in this topology only restores the original order."
        ),
    ),
    _check_spec(check_fan_merge_no_partition_crossing, "B"),
    _check_spec(check_fanout_tail_join, "B"),
    _check_spec(check_fanout_lane_continuity, "B"),
    _check_spec(check_merge_port_approach_side, "B"),
    _check_spec(check_convergence_shallow_feeder_concentric, "B"),
    _check_spec(
        check_station_bundle_contiguous_at_fan_port,
        "B",
        issue_pin=("#1476", "#1480"),
        narrow_reason=(
            "Restricted to a multi-line station sharing its base Y with a "
            "strictly-wider fan-in/fan-out port it borders -- the only place "
            "the port's spread slots can leak into a station's bundle. A "
            "single-line station stays contiguous at any offset, and a station "
            "not on a fan port's row keeps its own bundle ordering, so neither "
            "is a false positive."
        ),
    ),
    _check_spec(check_merge_port_outgoing_side_preserved, "B"),
    _check_spec(check_exit_inherits_entry_bundle_order, "B"),
    _check_spec(check_partial_branch_offset_gaps, "B"),
    _check_spec(check_no_split_same_line_fanout_descents, "B"),
    _check_spec(check_no_distinct_line_fanout_crossing, "B"),
    _check_spec(
        check_trunk_continuation_drops_straight,
        "B",
        issue_pin=("#929",),
        narrow_reason=(
            "Scoped to TB sections, the only axis that draws its lane reversed "
            "against a per-station bundle max; LR/RL draw the lane un-reversed "
            "and keep a fan-out continuation on the trunk via base priority."
        ),
    ),
    _check_spec(check_no_dogleg_crosses_exempt_trunk, "B"),
    _check_spec(check_stacked_elbow_clearance, "B"),
    _check_spec(check_perp_entry_boundary_consistent, "B"),
    _check_spec(check_perp_exit_over_leadin_clears_only_spanned_sections, "B"),
    _check_spec(check_right_entry_drop_in_when_clear, "B"),
    _check_spec(check_right_entry_corridor_descent_no_jog, "B"),
    # --- Tier C: test-only oracles, run from the test suite, not the runtime ---
    _check_spec(check_seam_approach_equals_departure, "C"),
    _check_spec(check_seam_segments_meet_at_port, "C"),
    _check_spec(
        check_diamond_fan_in_diverges_together,
        "C",
        issue_pin=("#1596", "#1413"),
        narrow_reason=(
            "A corpus oracle over the seating rather than a render guard: it "
            "measures how *well* a fan is proportioned, not whether the geometry "
            "is drawable, so a novel map whose branches seat unevenly for a "
            "reason nothing here models would abort rather than render "
            "imperfectly. Restricted to `diamond_style: symmetric` peeled "
            "branches sharing two non-port hubs, the only set whose divergence "
            "seats are reserved in one column gap and so are comparable."
        ),
    ),
    _check_spec(
        check_shared_run_turn_preserves_bundle_order,
        "C",
        issue_pin=("#1594", "#1443"),
        narrow_reason=(
            "A corpus oracle over the turn nesting rather than a render guard: a "
            "flipped pair renders without aborting, so a novel map would fail for "
            "a crossing that is imperfect rather than undrawable -- and a divergence "
            "crossover that reads as one clean fork is accepted, so the "
            "concentric order is not unconditional. Restricted to lines sharing "
            "one source and one turn-direction pair, the set whose turns belong "
            "to a single concentric family; promoting crossings inside a formed "
            "curve to a hard error is #1443's call to make."
        ),
    ),
    _check_spec(
        check_merge_feeders_land_on_trunk,
        "C",
        issue_pin=("#1597",),
        narrow_reason=(
            "An exact-coincidence oracle over the corpus rather than a render "
            "guard: the convergence emitter establishes the property by "
            "construction for the branch-feeder family, so on the render path "
            "the check could only fire for a feeder some other handler shaped, "
            "aborting a map that is imperfect rather than broken. "
            "`check_merge_branches_meet_trunk` is the always-on Tier-A member "
            "that covers the same structure at hang scale."
        ),
    ),
    _check_spec(
        check_bundle_corner_radius_floor,
        "C",
        issue_pin=("#1958", "#1961"),
        narrow_reason=(
            "A corpus oracle over bundle radius sizing rather than a render "
            "guard: an off-floor arc renders without aborting, so a novel map "
            "whose bundle sizes tightly for a reason nothing here models would "
            "abort rather than render imperfectly. Restricted to the cross-edge "
            "fans of corners that turn together and share an arc centre -- the "
            "sets whose innermost lane must seat at the corner radius -- with "
            "runway-clamped corners excluded."
        ),
    ),
    _check_spec(
        check_merge_confluence_band_order,
        "C",
        issue_pin=("#1835",),
        narrow_reason=(
            "A corpus oracle over the confluence nesting rather than a render "
            "guard: a crossed pair renders without aborting. Restricted to "
            "distinct lines whose peel-off tails co-travel one band into one "
            "descent corridor reaching a common side entry port, resolving merge "
            "chains. A pair whose two descents are both plan-owned is excluded: "
            "nothing on the render path may move either, so the crossing belongs "
            "to the plan, exactly as `check_no_fused_cotravelling_lines` reasons."
        ),
    ),
    _check_spec(
        check_cross_edge_corners_concentric,
        "C",
        issue_pin=("#2165",),
        narrow_reason=(
            "A corpus oracle over corner nesting rather than a render guard: a "
            "non-nested pair renders without aborting, and failing repository "
            "maps are held by a ratchet, so a render guard would abort maps "
            "that are imperfect rather than undrawable. Restricted to distinct "
            "lines whose corners turn together a whole one to three lanes "
            "apart, every leg longer than that gap."
        ),
    ),
    _check_spec(
        check_bypass_is_one_whole_lane_detour,
        "C",
        issue_pin=("#2140", "#2219"),
        narrow_reason=(
            "A corpus oracle over the drawn bypass rather than a render guard: "
            "the defects it names render without aborting, so a novel map would "
            "abort for a bypass that is imperfect rather than undrawable. "
            "Reported per clause against the "
            "witness list in `tests/test_bypass_detour_oracle_2140.py`, and "
            "restricted to legs drawn inside one section, measured on the lane "
            "axis of that section."
        ),
    ),
)


__all__ = [
    "CHECK_REGISTRY",
    "GuardSpec",
    "BypassClause",
    "BypassDetourViolation",
    "BottomRowClimbDive",
    "BottomRowClimbOffTrack",
    "ExitRowEarlyUpStep",
    "RaggedFanInDivergence",
    "BundleOrderViolation",
    "SubFloorBundleCorner",
    "CoincidentCornerRadiusViolation",
    "CollinearOverlapViolation",
    "DiagonalOverlapViolation",
    "CurveInvariantError",
    "FanOpeningFailure",
    "FanOpeningGeometryViolation",
    "FanoutTailGap",
    "FanoutLaneDiscontinuity",
    "FusedCotravellingLanes",
    "HangingRoute",
    "MergeBranchHang",
    "MergeFeederOffTrunk",
    "MergePortApproachViolation",
    "NonConcentricCornerViolation",
    "NonNestedCornerPair",
    "LooseDestinationTail",
    "LooseSameDestinationFinalVertical",
    "OpposingGapChannelCrowding",
    "OpposingEntryConfluenceOrderViolation",
    "PlannedFanLandingRadiusViolation",
    "PackedCellHandoffDivergence",
    "PackedCellHandoffLeavesLate",
    "PartialBranchGapViolation",
    "PeeloffBundleCrossing",
    "PortCornerOvershoot",
    "PerpEntryBoundaryViolation",
    "PerpExitLeadInOverdip",
    "RegimeOffsetMisapplied",
    "RightEntryNeedlessDive",
    "SameLineParallelRun",
    "MergeConfluenceBandCross",
    "SeamApproachDepartureMismatch",
    "SharedRunTurnFlip",
    "SectionLineRecrossing",
    "Side",
    "StackedElbowGraze",
    "UndeclaredGapChannel",
    "UndeclaredTrunk",
    "check_bypass_is_one_whole_lane_detour",
    "check_bottom_row_climb_stays_at_row_level",
    "check_bottom_row_climb_run_on_source_track",
    "check_exit_row_bypass_no_early_upstep",
    "check_bundle_order_preserved",
    "check_gap_channels_materialized",
    "check_opposing_gap_channel_clearance",
    "check_opposing_entry_confluence_order",
    "check_same_destination_approach_bundle",
    "check_trunks_declared",
    "check_concentric_bundle_corners",
    "check_cross_edge_corners_concentric",
    "check_bundle_corner_radius_floor",
    "check_standard_source_bundle_corner_inputs",
    "check_coincident_corner_radii",
    "check_deferred_offsets_apply_laterally",
    "check_diamond_fan_in_diverges_together",
    "check_fanout_tail_join",
    "check_fanout_lane_continuity",
    "check_fan_opening_geometry",
    "check_planned_fan_landing_radius",
    "check_no_distinct_line_fanout_crossing",
    "check_stacked_split_no_line_recrossing",
    "check_merge_branches_meet_trunk",
    "check_merge_confluence_band_order",
    "check_merge_feeders_land_on_trunk",
    "check_merge_port_approach_side",
    "check_no_hanging_routes",
    "check_collinear_distinct_lines",
    "check_no_fused_cotravelling_lines",
    "check_no_same_line_parallel_descents",
    "check_packed_cell_same_line_handoff",
    "check_no_riser_hugs_section_edge",
    "check_stacked_right_ports_bow_out",
    "check_orthogonal_turns_form_curves",
    "check_peeloff_concentric",
    "check_port_corner_within_bbox",
    "check_perp_entry_boundary_consistent",
    "check_perp_exit_over_leadin_clears_only_spanned_sections",
    "check_right_entry_drop_in_when_clear",
    "check_seam_approach_equals_departure",
    "check_seam_segments_meet_at_port",
    "check_shared_run_turn_preserves_bundle_order",
    "PortLaneDiscontinuity",
    "bypass_horizontal_targets",
    "check_stacked_elbow_clearance",
    "check_partial_branch_offset_gaps",
    "classify_merge_port_feeders",
    "distinct_offset_levels",
    "fanout_junctions",
    "is_independent_fan_branch",
]
