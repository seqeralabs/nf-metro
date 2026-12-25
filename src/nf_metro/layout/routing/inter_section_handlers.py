"""Inter-section edge routing: bypass, entry wraps, around-section,
inter-row corridors, stepped descent, and L-shape handlers.

``_route_inter_section`` selects the shape via a declarative table
(``_INTER_SECTION_RULES``): one :class:`_InterFacts` snapshot of the edge's
geometry and topology is matched against named, pairwise-disjoint rules.
The claim space is documented in ``docs/dev/inter_section_dispatch.mdx``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import Enum
from functools import cached_property
from math import inf
from types import MappingProxyType
from typing import TYPE_CHECKING, AbstractSet, NamedTuple

from nf_metro.layout.route_plan import (
    ExitTurnDisposition,
    FanPlanDisposition,
    FanRouteEmitter,
)
from nf_metro.layout.routing.families import RouteFamilyId

if TYPE_CHECKING:
    from nf_metro.layout.corridor_membership import RunLegs
    from nf_metro.layout.route_plan import RoutePlanObserver

from nf_metro.layout.constants import (
    COORD_TOLERANCE,
    COORD_TOLERANCE_FINE,
    EDGE_TO_BUNDLE_CLEARANCE,
    NEXT_ROW_HEADER_BADGE_CLEARANCE,
    SECTION_ROUTE_CLEARANCE,
)
from nf_metro.layout.corridor_plan import (
    CorridorLevel,
    CorridorPath,
    CorridorPlan,
    CorridorShape,
    corridor_path,
    decided_level,
    decided_rise_direction,
    decided_shape,
    turns_at_fan_corner,
)
from nf_metro.layout.geometry import (
    AxisFrame,
    cotravelling_lane_clearance,
    grid_spans_overlap,
    lanes_run_along_x,
    lanes_run_along_y,
    measured_distance,
    section_bbox_span,
    section_column_span,
    section_row_span,
)
from nf_metro.layout.lane_plan import (
    approach_source,
    gap_counter_runners,
    recorded_lane_plan,
)
from nf_metro.layout.pass_metrics import (
    bypass_clearance,
    graph_radius_context,
    inter_row_edge_clearance,
    inter_row_header_clearance,
    merge_route_margin,
)
from nf_metro.layout.phases._common import _content_station_ys
from nf_metro.layout.routing.bundle import build_tapered_bundle
from nf_metro.layout.routing.centrelines import (
    SeamError,
    SeatedRoute,
    _TaperedMember,
    drawn_on_record,
    fan_offsets,
    fork_departure,
    gather_member_edges,
    gather_tapered_bundle,
    loops_round_box,
    record_corner_base,
    record_runs,
    route_along,
    route_hvh_tapered,
    route_seated,
    route_straight,
    route_tapered,
    route_tapered_anchored,
    run_seats,
    seated_route,
)
from nf_metro.layout.routing.common import (
    Direction,
    RoutedPath,
    _center_inter_row_channel,
    _inter_row_band_fits,
    _sections_in_col,
    _v_segment_crosses_other_section,
    bundle_width,
    bypass_bottom_y,
    centre_inter_column_channel,
    clear_channel_of_section_edge,
    col_left_edge,
    col_right_edge,
    column_gap_edges,
    endpoint_port_xs,
    flanked_cross_row_riser_neighbour_col,
    gap_above_row,
    gap_lo_for_x,
    header_corridor_y,
    horizontal_direction,
    inter_column_channel_x,
    inter_row_channel_y,
    inter_row_gap_upper_row,
    is_trailing_exit,
    iter_horizontal_trunks,
    iter_vertical_segments,
    junction_source_ports,
    max_grid_row_with_content,
    merge_trunk_force_cross_row,
    needs_perp_approach_fan,
    packed_cell_neighbor_edges,
    reserved_row_band_between,
    resolve_section,
    right_normal_axis_sign,
    row_top_edge,
    section_header_top,
    section_ids_of_stations,
    section_lies_before,
    segment_direction,
    symmetric_bundle_midpoint,
    vertical_direction,
)
from nf_metro.layout.routing.context import (
    BypassNeed,
    HopEnd,
    _get_offset,
    _has_intervening_sections,
    _hop_needs_bypass,
    _resolve_section_col,
    _resolve_section_colrow,
    _RoutingCtx,
    _tb_x_offset,
    boxed_fanout_junction,
    build_active_routing_context,
    fan_turning_slots,
    is_near_vertical_drop,
    packed_cell_same_row_bypass,
)
from nf_metro.layout.routing.corners import (
    bypass_stagger,
    l_shape_stagger,
    outer_lane_radius,
)
from nf_metro.layout.routing.normalize import (
    _clear_channel_x_in_band,
    _gap_channel_base,
    _h_segment_crosses_other_section,
    _restack_channel,
    _VChannel,
)
from nf_metro.layout.routing.offsets import _recorded_approach as _recorded_side
from nf_metro.layout.routing.perp import (
    _perp_entry_crossing_x,
    _perp_riser_lateral,
    _planned_entry_crossing,
    node_lane,
)
from nf_metro.layout.routing.reserved_bands import (
    EdgeKey,
    ReservedBand,
    corridor_clearance_band,
    held_in_reserved_band,
    seat_bundle_in_claimed_bands,
    seat_bundle_in_corridor_clearance,
    seat_run_in_corridor_clearance,
)
from nf_metro.layout.settlement_demand import (
    BoundaryClearanceRequirement,
    SettlementAxis,
)
from nf_metro.layout.trailing_exits import stack_diverted_run
from nf_metro.parser.model import (
    Edge,
    MetroGraph,
    Port,
    PortSide,
    Section,
    Station,
)
from nf_metro.parser.route_topology import resolved_edge_of


def _leaves_on_far_side(graph: MetroGraph, edge: Edge) -> bool:
    """Whether the lane plan sends *edge*'s connector off its exit's band on
    the far side (:attr:`~nf_metro.layout.lane_plan.LanePlan.far_sides`)."""
    plan = recorded_lane_plan(graph)
    assert plan is not None
    source = approach_source(graph, edge.source, edge.line_id)
    return (edge.target, source, edge.line_id) in plan.far_sides


def _bundle_runs_straight(f: _InterFacts, axis: str) -> bool:
    """Whether every line *f*'s edge carries crosses its two ends on one
    *axis* coordinate: the bundle's drawn lanes do not step, so a member
    runs straight even where the port centres differ."""
    lines = {
        e.line_id
        for e in f.graph.edges_from(f.edge.source)
        if e.target == f.edge.target
    }
    for line_id in lines:
        a = node_lane(f.ctx, f.edge.source, line_id, axis)
        b = node_lane(f.ctx, f.edge.target, line_id, axis)
        if a is None or b is None or abs(a - b) >= COORD_TOLERANCE_FINE:
            return False
    return bool(lines)


@dataclass(frozen=True)
class _InterFacts:
    """Geometry and topology of one inter-section edge, computed once.

    The shared snapshot every dispatch rule reads.  Coordinates and grid
    columns/rows are resolved up front; the booleans the rules key on are
    derived properties so each rule predicate stays a one-line read.
    """

    edge: Edge
    src: Station
    tgt: Station
    ctx: _RoutingCtx
    sx: float
    sy: float
    tx: float
    ty: float
    i: int
    n: int
    src_port: Port | None
    tgt_port: Port | None
    src_col: int | None
    src_row: int | None
    tgt_col: int | None
    tgt_row: int | None
    needs_bypass: bool
    cellmate_blocks_source_row: bool
    cellmate_blocks_target_row: bool
    merge_ep: Station | None

    @property
    def graph(self) -> MetroGraph:
        return self.ctx.graph

    @cached_property
    def bypass_route(self) -> _BypassRoute:
        return _bypass_route_kind(self)

    @cached_property
    def bottom_exit_junction_route(self) -> _BottomExitJunctionRoute:
        return _bottom_exit_junction_route_kind(self)

    @cached_property
    def merge_entry_route(self) -> _MergeEntryRoute:
        return _merge_entry_route_kind(self)

    @cached_property
    def merge_landing_room(self) -> tuple[BoundaryClearanceRequirement, ...]:
        return _merge_landing_room(self)

    @cached_property
    def merge_trunk_shape(self) -> _MergeTrunkShape:
        return _merge_trunk_shape(self)

    @property
    def dx(self) -> float:
        return self.tx - self.sx

    @property
    def dy(self) -> float:
        return self.ty - self.sy

    @property
    def horizontal(self) -> Direction:
        return horizontal_direction(self.dx)

    @property
    def same_y(self) -> bool:
        return abs(self.dy) < COORD_TOLERANCE_FINE or _bundle_runs_straight(self, "y")

    @property
    def same_x(self) -> bool:
        return abs(self.dx) < COORD_TOLERANCE or _bundle_runs_straight(self, "x")

    @property
    def cross_row(self) -> bool:
        return (
            self.src_row is not None
            and self.tgt_row is not None
            and self.src_row != self.tgt_row
        )

    @property
    def same_col(self) -> bool:
        return (
            self.src_col is not None
            and self.tgt_col is not None
            and self.src_col == self.tgt_col
        )

    @property
    def stacked(self) -> int:
        """The screen sign from the source's section to the target's where the
        two share a column on separate rows, else 0.  The grid states it: a
        placement the corridor stage reads may hold the two boxes overlapping
        until that stage has widened the gap between their rows."""
        src = resolve_section(self.graph, self.src)
        tgt = resolve_section(self.graph, self.tgt)
        if src is None or tgt is None:
            return 0
        if not grid_spans_overlap(section_column_span(src), section_column_span(tgt)):
            return 0
        leaves, enters = section_row_span(src), section_row_span(tgt)
        return (enters[0] > leaves[1]) - (enters[1] < leaves[0])

    def section_colrow(self, station: Station) -> tuple[int | None, int | None]:
        cached = {
            self.src.id: (self.src_col, self.src_row),
            self.tgt.id: (self.tgt_col, self.tgt_row),
        }.get(station.id)
        return cached or _resolve_section_colrow(self.graph, station)

    def h_segment_crosses_other_section(
        self,
        x1: float,
        x2: float,
        y: float,
        exclude: AbstractSet[str] | None = None,
        margin: float = 0.0,
    ) -> bool:
        return _h_segment_crosses_other_section(
            self.graph,
            x1,
            x2,
            y,
            self.endpoint_section_ids if exclude is None else exclude,
            margin,
        )

    def v_segment_crosses_other_section(
        self,
        x: float,
        y1: float,
        y2: float,
        exclude: AbstractSet[str] | None = None,
        margin: float = 0.0,
    ) -> bool:
        return _v_segment_crosses_other_section(
            self.graph,
            x,
            y1,
            y2,
            self.endpoint_section_ids if exclude is None else exclude,
            margin,
        )

    @cached_property
    def endpoint_section_ids(self) -> frozenset[str]:
        return frozenset(section_ids_of_stations(self.graph, self.src, self.tgt))

    @cached_property
    def canonical_family_id(self) -> RouteFamilyId | None:
        return next(
            (claim.family_id for claim in _INTER_SECTION_CLAIMS if claim.when(self)),
            None,
        )

    @property
    def entry_side(self) -> PortSide | None:
        """The target entry port's side, or ``None`` when the target is not one."""
        if self.tgt_port is not None and self.tgt_port.is_entry:
            return self.tgt_port.side
        return None

    @property
    def effective_entry_side(self) -> PortSide | None:
        """Side of the entry port the hop ultimately lands on.

        A merge junction is a virtual target standing in front of a real entry
        port, so a hop into one lands on that port's side; a hop into a real
        entry port lands on its own.  ``None`` when the target carries no side.
        """
        if self.merge_ep is not None:
            return self.graph.ports[self.merge_ep.id].side
        return self.entry_side

    @cached_property
    def entry_facts(self) -> _InterFacts:
        """These facts read against the entry port the hop lands on.

        A merge junction stands in front of its entry port, so a builder that
        draws the hop into the port itself needs the port as its target.
        """
        ep = self.merge_ep
        if ep is None:
            return self
        tgt_col, tgt_row = self.section_colrow(ep)
        return replace(
            self,
            tgt=ep,
            tx=ep.x,
            ty=ep.y,
            tgt_port=self.graph.ports.get(ep.id),
            tgt_col=tgt_col,
            tgt_row=tgt_row,
        )

    @property
    def is_perp_exit(self) -> bool:
        """Source is a TOP/BOTTOM exit on a horizontal-flow section."""
        return (
            self.src_port is not None
            and not self.src_port.is_entry
            and self.src_port.side in (PortSide.TOP, PortSide.BOTTOM)
            and self.src.section_id not in self.ctx.tb_sections
        )

    @property
    def is_tb_bottom_exit(self) -> bool:
        """Source is the trailing perp exit on a vertical-flow (TB/BT) section.

        The trunk continues out the section's trailing TOP/BOTTOM edge -- BOTTOM
        for a downward (TB) flow, TOP for its upward (BT) image -- so the drop
        rides the section's own rotation lane out of that port.
        """
        return bool(self.ctx.station_offsets) and is_trailing_exit(
            self.graph, self.src_port
        )

    @property
    def tb_bottom_exit_drops_through_stack(self) -> bool:
        """A TB/BT trailing-exit straight run would plough an intervening section.

        The flow-direction drop (:func:`_route_tb_bottom_exit`) descends the
        exit column straight to the target.  When other sections stand in a grid
        row between the source and the target -- a convergence sink folded
        below its branches, fed through a TOP entry -- the drop crosses their
        boxes away from any port.  Such a feeder diverts through a clear
        inter-column gap instead (the around-stack route): the U-bypass a
        multi-column row hop takes round an intervening section, read down the
        exit's own column, the one the drop descends, into a facing entry
        (:func:`stack_diverted_run`).

        A junction branch carrying such an exit on down its column diverts the
        same way exactly when it is its junction's stack-diverted branch
        (:attr:`_RoutingCtx.stack_diverted_branches`).
        """
        if self.is_tb_bottom_exit:
            return stack_diverted_run(self.graph, self.src_port, self.tgt_port)
        return bool(self.ctx.station_offsets) and self.is_stack_diverted_branch

    @property
    def is_stack_diverted_branch(self) -> bool:
        """Whether the edge is its junction's stack-diverted branch
        (:attr:`_RoutingCtx.stack_diverted_branches`)."""
        return self.ctx.stack_diverted_branches.get(self.edge.source) == self.edge

    @property
    def is_tb_perp_exit_against_flow(self) -> bool:
        """A trailing perp exit on a vertical-flow section feeding an entry the
        flow-direction drop can't reach.

        The exit port sits on the section's trailing edge (BOTTOM for a downward
        TB flow, TOP for its upward BT image), so the line leaves along the flow.
        Any entry sitting *against* the flow from the port -- at or above a
        downward exit, at or below an upward one -- cannot be reached by that
        drop: a straight or shallow run grazes the trailing edge and exits
        through the corner, and a side or perpendicular entry on the far side of
        the target would be reached only by clawing back up through the box.
        Such an edge takes the up/down-and-over corridor route instead (see
        _route_perp_exit_over, whose ``crosses_box`` branch crosses to the
        inter-column gap and approaches the port from outside), mirroring how
        :attr:`is_perp_exit` intercepts horizontal-flow perpendicular exits
        before the same-Y shortcut.
        """
        if self.entry_side is None or not is_trailing_exit(self.graph, self.src_port):
            return False
        assert self.src_port is not None
        flow = 1 if self.src_port.side == PortSide.BOTTOM else -1
        if self.stacked:
            return self.stacked != flow
        if flow > 0:
            return self.ty <= self.sy + COORD_TOLERANCE
        return self.ty >= self.sy - COORD_TOLERANCE

    @property
    def right_entry_from_left(self) -> bool:
        """Target is a RIGHT entry port whose source sits to its left.

        A straight or interior-cutting approach would plough through the box to
        reach the far-edge port, so such an edge wraps in from the port's own
        outward side instead.
        """
        return self.entry_side is PortSide.RIGHT and self.sx < self.tx - COORD_TOLERANCE

    @property
    def left_entry_from_right(self) -> bool:
        """Target is a LEFT entry port whose source sits to its right.

        The mirror of :attr:`right_entry_from_left`.  A U-shaped bypass would
        rise in the gap to the RIGHT of the target and run its final horizontal
        LEFTWARD across the section interior to reach the far-edge (left) port;
        instead such an edge wraps around below to enter from the port's own
        outward side.
        """
        return self.entry_side is PortSide.LEFT and self.sx > self.tx + COORD_TOLERANCE

    @property
    def is_perp_exit_farside_entry_wrap(self) -> bool:
        """A trailing perp (BOTTOM/TOP) exit feeding a LEFT/RIGHT entry on the
        target's *far* side, reached by wrapping through the inter-row gap.

        The source leaves through a TOP/BOTTOM edge: perpendicular to a
        horizontal flow, or along the trailing edge of a vertical flow. The
        consumer is a LEFT/RIGHT entry whose port faces away from the source
        (:attr:`left_entry_from_right` / its right-side mirror). The ordinary
        perpendicular-exit route would descend on the target's near side and
        cross its interior to reach the far-edge port; the clean shape continues
        through the gap, then wraps around the target to approach the port from
        its outward side.

        Unlike :attr:`is_tb_bottom_exit` this is offset-independent, so the
        validate and render routing paths dispatch it identically.
        """
        if self.src.section_id not in self.graph.sections:
            return False
        leaves_through_perp_edge = self.is_perp_exit or is_trailing_exit(
            self.graph, self.src_port
        )
        return (
            self.cross_row
            and (self.left_entry_from_right or self.right_entry_from_left)
            and leaves_through_perp_edge
        )

    @property
    def is_merge_trunk(self) -> bool:
        """Source carries the full bypass trunk of its merge junction."""
        return self.ctx.merge.trunk_source.get(self.edge.target) == self.edge.source

    @property
    def is_merge_branch(self) -> bool:
        """Source is a feeder classified onto its merge trunk's bypass channel.

        Only the trunk carries the full route to the entry port; a branch stops
        on the trunk's channel so the converging line stays a single stroke.
        ``_classify_merge_edges`` owns the choice, since the merge -> entry hop
        it keeps or drops has to agree with which feeders end short.
        """
        return (
            self.edge.source,
            self.edge.target,
            self.edge.line_id,
        ) in self.ctx.merge.branch_edges

    @property
    def is_near_vertical_same_col_junction(self) -> bool:
        """Junction dropping almost straight into a same-column entry."""
        return (
            self.edge.source in self.ctx.junction_ids
            and is_near_vertical_drop(self.dx, self.dy)
            and self.same_col
        )

    @property
    def takes_near_vertical_junction_drop(self) -> bool:
        """A near-vertical junction drop the straight-drop handler can nest.

        The drop leads its channel out to the junction's outward side; a RIGHT
        entry must be reached from ITS outward side, so a multi-line bundle would
        hook back through opposite-handed corners it cannot nest.  Such a target
        cedes to the cross-row wrap rule, which drops down the port's outward side
        and turns in once; everything else drops straight.
        """
        return self.is_near_vertical_same_col_junction and not (
            self.entry_side is PortSide.RIGHT and self.n >= 2
        )

    @property
    def is_left_exit(self) -> bool:
        """Source is a LEFT-side exit port (not an entry)."""
        return (
            self.src_port is not None
            and not self.src_port.is_entry
            and self.src_port.side is PortSide.LEFT
        )

    @property
    def is_left_fed(self) -> bool:
        """Source leaves on the LEFT: a LEFT exit, or a fan-out junction fed by
        one, whose branches leave on their feeding exit's side."""
        return self.is_left_exit or (
            self.edge.source in self.graph.junction_ids
            and any(
                not port.is_entry and port.side is PortSide.LEFT
                for port in junction_source_ports(self.graph, self.edge.source)
            )
        )

    @property
    def is_left_fed_junction(self) -> bool:
        """A fan-out junction whose branches leave on its feeding LEFT exit's
        side.

        Every LEFT-entry-family leaf but the LEFT-exit drop leads out
        rightward, so such a branch reaching a LEFT entry to its west would run
        back through the section its exit leaves.
        """
        return self.is_left_fed and not self.is_left_exit

    @property
    def is_left_entry_family_feed(self) -> bool:
        """A cross-row feed into a LEFT entry to its west that the LEFT-entry
        family can draw."""
        return (
            self.entry_side is PortSide.LEFT
            and self.dx < 0
            and self.cross_row
            and not self.is_left_fed_junction
        )

    @property
    def is_serpentine_left_exit_left_entry(self) -> bool:
        """LEFT exit dropping into a LEFT entry stacked in the same column."""
        return (
            self.is_left_exit
            and self.entry_side is PortSide.LEFT
            and self.same_col
            and self.cross_row
        )

    @property
    def is_right_exit(self) -> bool:
        """Source is a RIGHT-side exit port (not an entry)."""
        return (
            self.src_port is not None
            and not self.src_port.is_entry
            and self.src_port.side is PortSide.RIGHT
        )

    @property
    def is_stacked_right_exit_right_entry(self) -> bool:
        """RIGHT exit dropping into a RIGHT entry stacked in the same column.

        Both ports pin to the column's shared right edge, so they land at the
        same X.  The RIGHT-side reflection of
        :attr:`is_serpentine_left_exit_left_entry`, routed through the
        ``RIGHT entry wrap`` rule so the drop bows out past the port's outward
        edge (see that rule and ``check_stacked_right_ports_bow_out``).
        """
        return (
            self.is_right_exit
            and self.entry_side is PortSide.RIGHT
            and self.same_col
            and self.cross_row
        )


def _build_inter_facts(
    edge: Edge, src: Station, tgt: Station, ctx: _RoutingCtx
) -> _InterFacts:
    graph = ctx.graph
    src_col, src_row = _resolve_section_colrow(graph, src)
    tgt_col, tgt_row = _resolve_section_colrow(graph, tgt)
    bypass = _hop_needs_bypass(
        graph, HopEnd(src, src_col, src_row), HopEnd(tgt, tgt_col, tgt_row)
    )
    ep_id = ctx.merge.entry_port_for.get(edge.target)
    i, n = ctx.bundle_info.get((edge.source, edge.target, edge.line_id), (0, 1))
    return _InterFacts(
        edge=edge,
        src=src,
        tgt=tgt,
        ctx=ctx,
        sx=src.x,
        sy=src.y,
        tx=tgt.x,
        ty=tgt.y,
        i=i,
        n=n,
        src_port=graph.ports.get(edge.source),
        tgt_port=graph.ports.get(edge.target),
        src_col=src_col,
        src_row=src_row,
        tgt_col=tgt_col,
        tgt_row=tgt_row,
        needs_bypass=bypass.needed,
        cellmate_blocks_source_row=bypass.cellmate_blocks_source_row,
        cellmate_blocks_target_row=bypass.cellmate_blocks_target_row,
        merge_ep=graph.stations.get(ep_id) if ep_id else None,
    )


def _route_planned_lane_transition(
    edge: Edge,
    ctx: _RoutingCtx,
    *,
    is_inter_section: bool,
) -> RoutedPath | None:
    from nf_metro.layout.routing.exit_turns import route_planned_lane_transition

    return route_planned_lane_transition(
        edge,
        ctx,
        is_inter_section=is_inter_section,
    )


def _route_straight_connector(f: _InterFacts) -> RoutedPath | None:
    """Straight horizontal (same Y) or vertical (same X) connector, drawn
    between the points its line departs from its two nodes at
    (:func:`fork_departure`)."""
    planned_transition = _route_planned_lane_transition(
        f.edge,
        f.ctx,
        is_inter_section=True,
    )
    if planned_transition is not None:
        return planned_transition
    return route_straight(
        f.edge,
        f.ctx,
        fork_departure(f.ctx, f.edge.line_id, f.src),
        fork_departure(f.ctx, f.edge.line_id, f.tgt),
        base_radius=f.ctx.curve_radius,
    )


def _route_merge_trunk_feeder(f: _InterFacts) -> RoutedPath | None:
    """Dispatch wrapper: the trunk feeder's full bypass to the entry port."""
    if drawn_on_record(f.ctx, (f.edge.source, f.edge.target, f.edge.line_id)):
        return _route_on_record(f.edge, f.src, f.tgt, f.ctx)
    return _drawn_on_record_only(f)


def _route_merge_branch_feeder(f: _InterFacts) -> RoutedPath | None:
    """Dispatch wrapper: a non-trunk feeder's descent onto the trunk channel."""
    if drawn_on_record(f.ctx, (f.edge.source, f.edge.target, f.edge.line_id)):
        return _route_on_record(f.edge, f.src, f.tgt, f.ctx)
    return _drawn_on_record_only(f)


class _BypassRoute(Enum):
    """Leaf selected for a multi-column bypass hop."""

    L_SHAPE = "l_shape"
    CELLMATE_GAP_DROP = "cellmate_gap_drop"
    LEFT_ENTRY_FAMILY = "left_entry_family"
    RIGHT_ENTRY_CROSS_ROW = "right_entry_cross_row"
    LEFT_EXIT_AROUND_BELOW = "left_exit_around_below"
    PACKED_CELL_SAME_ROW = "packed_cell_same_row"
    U_BYPASS = "u_bypass"


class _BottomExitJunctionRoute(Enum):
    """The named shape emitted from a bottom-exit junction."""

    FAN_LANDINGS = "fan_landings"
    VIA_GAP = "via_gap"
    PLAIN = "plain"
    NONE = "none"


def _bypass_route_kind(f: _InterFacts) -> _BypassRoute:
    """Classify a multi-column hop past intervening sections (``needs_bypass``).

    A LEFT entry one row directly below drops straight in when the entry-Y
    horizontal is clear (no canvas-bottom loop); a RIGHT entry fed from the left
    wraps around its outward side (via the inter-row gap above when clear, else
    the around-below loop); a far-side LEFT entry fed from a LEFT exit to its
    right wraps around below into the port's outward side; everything else takes
    the U-shaped bypass.

    ``CELLMATE_GAP_DROP`` and ``PACKED_CELL_SAME_ROW`` name the two arrangements
    whose corridor is a choice of its own: they choose it separately
    (:func:`_cellmate_gap_shape`, :func:`_packed_cell_same_row_shape`).

    ``held_back_by_boxed_fanout`` qualifies on the source row because the
    band-hop it defers to leads out along that row: the band-hop has nothing
    to offer a hop whose own Y already clears the cell-mate.
    """
    if (
        f.entry_side is PortSide.LEFT
        and f.src_row is not None
        and f.tgt_row is not None
        and f.tgt_row == f.src_row + 1
    ):
        exclude = f.endpoint_section_ids
        if f.cellmate_blocks_source_row and not f.left_entry_from_right:
            # The gap-centred L-shape channel lands past the blocking cell-mate,
            # so test the plain L-shape against its actual vertical channel (both
            # legs) rather than the raw endpoint-to-endpoint span -- a same-column
            # packed-to-packed drop balances its channel in the gap between the
            # two cell-mates and stays clear.
            mid_x = _l_shape_mid_x(f.edge, f.src, f.tgt, f.n, f.ctx)
            if not f.h_segment_crosses_other_section(
                f.sx, mid_x, f.sy, exclude
            ) and not f.h_segment_crosses_other_section(mid_x, f.tx, f.ty, exclude):
                return _BypassRoute.L_SHAPE
            return _BypassRoute.CELLMATE_GAP_DROP
        if not f.left_entry_from_right and not f.h_segment_crosses_other_section(
            f.sx, f.tx, f.ty, exclude
        ):
            return _BypassRoute.L_SHAPE
        if f.left_entry_from_right and not f.is_left_fed_junction:
            # Entry-Y blocked: return through the clear inter-row gap as a
            # concentric serpentine wrap.  The below-row U dive cannot fan a
            # bundle leaving a shared exit port (collinear lead-out) and
            # collapses its lines onto one channel.
            return _BypassRoute.LEFT_ENTRY_FAMILY
    if f.right_entry_from_left:
        return _BypassRoute.RIGHT_ENTRY_CROSS_ROW
    if f.left_entry_from_right and f.is_left_fed:
        return _BypassRoute.LEFT_EXIT_AROUND_BELOW
    if packed_cell_same_row_bypass(
        f.entry_side,
        BypassNeed(
            f.needs_bypass, f.cellmate_blocks_source_row, f.cellmate_blocks_target_row
        ),
        (f.src_row, f.tgt_row),
        _source_is_boxed_fanout_junction(f),
    ):
        return _BypassRoute.PACKED_CELL_SAME_ROW
    if f.left_entry_from_right:
        return _BypassRoute.LEFT_ENTRY_FAMILY
    return _BypassRoute.U_BYPASS


def _cellmate_gap_shape(f: _InterFacts) -> CorridorShape:
    """Whether a hop boxed in by a cell-mate descends the cell-mate gap: it
    does when that gap exists and none of the drop's three legs is
    obstructed."""
    mid_x = _cellmate_gap_column(f)
    exclude = f.endpoint_section_ids
    if mid_x is None or (
        f.h_segment_crosses_other_section(f.sx, mid_x, f.sy, exclude)
        or f.v_segment_crosses_other_section(mid_x, f.sy, f.ty, exclude)
        or f.h_segment_crosses_other_section(mid_x, f.tx, f.ty, exclude)
    ):
        return CorridorShape.U_BYPASS
    return CorridorShape.CELLMATE_GAP


def _packed_cell_same_row_shape(f: _InterFacts) -> CorridorShape:
    """The first corridor that reaches a packed same-row LEFT entry: the
    hand-over on a packed sibling's descent, the row-top corridor, else the
    LEFT-entry family's."""
    carrier = _packed_cell_handoff_carrier(f)
    plan = (
        None
        if carrier is None
        else _packed_cell_handoff_plan(f, carrier, _bypass_level(carrier[0]))
    )
    if plan is not None and _packed_cell_handoff_is_clear(f, plan):
        return CorridorShape.HANDOFF
    if _left_entry_over_top_is_clear(f):
        return CorridorShape.OVER_TOP
    return _left_entry_shape(f)


def _cellmate_gap_column(f: _InterFacts) -> float | None:
    """The middle of the gap between the source section and the cell-mate
    packed on its travel side, ``None`` where it has none."""
    src_sec = resolve_section(f.graph, f.src, prefer_upstream=False)
    if src_sec is None:
        return None
    side = PortSide.RIGHT if f.horizontal is Direction.R else PortSide.LEFT
    edges = packed_cell_neighbor_edges(f.graph, src_sec.id, side)
    if edges is None:
        return None
    return (edges[0] + edges[1]) / 2


def _section_right_edge(graph: MetroGraph, station: Station) -> float:
    """The right edge X of *station*'s section, falling back to its own X."""
    section = graph.sections.get(station.section_id) if station.section_id else None
    if section and section.bbox_w > 0:
        return section.bbox_x + section.bbox_w
    return station.x


def _section_left_edge(graph: MetroGraph, station: Station) -> float:
    """The left edge X of *station*'s section, falling back to its own X."""
    section = graph.sections.get(station.section_id) if station.section_id else None
    if section and section.bbox_w > 0:
        return section.bbox_x
    return station.x


def _right_entry_drop_in_is_clear(
    graph: MetroGraph,
    src: Station,
    entry_port: Station,
    corner_x: float,
) -> bool:
    """Whether a RIGHT entry can be reached by a straight drop down *corner_x*.

    Viable only when the source already sits past the target's right edge, so
    the descent channel ``corner_x`` lands on the port's outward side: a single
    drop from the source Y to the entry Y, then a leftward turn into the port,
    crossing no section interior.  Both legs are checked against every other
    section so an intervening box in the descent column (or under the inward
    turn) defers to the gap-above / around-below loops instead.
    """
    ex, ey = entry_port.x, entry_port.y
    if corner_x < _section_right_edge(graph, entry_port) - COORD_TOLERANCE:
        return False
    exclude = {
        sid for sid in (src.section_id, entry_port.section_id) if sid is not None
    }
    if _v_segment_crosses_other_section(graph, corner_x, src.y, ey, exclude):
        return False
    return not _h_segment_crosses_other_section(graph, corner_x, ex, ey, exclude)


def _right_entry_corridor_drop_in_is_clear(
    graph: MetroGraph, src: Station, entry_port: Station, descent_x: float
) -> bool:
    """Whether a source LEFT of a RIGHT entry can drop straight down *descent_x*.

    The wrap variant of :func:`_right_entry_drop_in_is_clear`: here the source
    sits to the LEFT of the port, so reaching the corridor (right of the
    target's edge) means a rightward lead-in across to ``descent_x`` before the
    drop.  On top of the straight-descent and inward-turn clearances, that
    lead-in horizontal at the source Y must clear every other section too.  When
    all three hold the wrap's inter-row staging channel is redundant and the
    descent reads as one straight run from the top corner.
    """
    exclude = {
        sid for sid in (src.section_id, entry_port.section_id) if sid is not None
    }
    return _right_entry_drop_in_is_clear(
        graph, src, entry_port, descent_x
    ) and not _h_segment_crosses_other_section(graph, src.x, descent_x, src.y, exclude)


def _left_exit_step_offsets(
    graph: MetroGraph, edge: Edge, src: Station, ctx: _RoutingCtx
) -> tuple[list[str], dict[str, float], dict[str, float], float]:
    """Shared geometry of a LEFT-exit -> RIGHT-entry staircase.

    Returns the bundle's line ids, each line's source and target station offset,
    and the descent channel X.  Each line drops at ``cx + exit_off`` -- the same
    scalar that orders the port fan -- so the westmost leg carries the topmost
    line.  ``cx`` is one column for every line descending from *src*, so a
    junction fan's branches, each routed alone, step down as one bundle: its
    eastmost leg lands ``curve_radius`` clear of the source, or one offset step
    outside a stacked LEFT wrap the branches pass
    (:func:`_stacked_wrap_clearance_x`).
    """
    _members, line_ids, _edge_by_line = gather_member_edges(graph, edge)
    exit_offs = {lid: _get_offset(ctx, edge.source, lid) for lid in line_ids}
    entry_offs = {lid: _get_offset(ctx, edge.target, lid) for lid in line_ids}
    fan_max = max(
        (
            _get_offset(ctx, src.id, branch.line_id)
            for branch in graph.edges_from(src.id)
            if graph.station_for_edge_target(branch).y > src.y
        ),
        default=max(exit_offs.values()),
    )
    cx = src.x - ctx.curve_radius - fan_max
    wrap_clear = _stacked_wrap_clearance_x(ctx, src, PortSide.LEFT)
    if wrap_clear is not None:
        cx = min(cx, wrap_clear - fan_max)
    return line_ids, exit_offs, entry_offs, cx


def _left_exit_right_entry_step_is_clear(
    graph: MetroGraph, edge: Edge, src: Station, tgt: Station, ctx: _RoutingCtx
) -> bool:
    """Whether the LEFT-exit staircase descent reaches the RIGHT entry cleanly.

    Every descent leg and the inward turn at the entry Y must clear all other
    sections, and the whole fan must sit on the port's outward side (past the
    target section's right edge), so a blocked descent defers to the wrap /
    around-below fallbacks instead.
    """
    line_ids, exit_offs, _entry_offs, cx = _left_exit_step_offsets(
        graph, edge, src, ctx
    )
    exclude = {sid for sid in (src.section_id, tgt.section_id) if sid is not None}
    drop_xs = [cx + exit_offs[lid] for lid in line_ids]
    if min(drop_xs) < _section_right_edge(graph, tgt) - COORD_TOLERANCE:
        return False
    for dx in (min(drop_xs), max(drop_xs)):
        if _v_segment_crosses_other_section(graph, dx, src.y, tgt.y, exclude):
            return False
    return not _h_segment_crosses_other_section(
        graph, min(drop_xs), tgt.x, tgt.y, exclude
    )


@dataclass(frozen=True, slots=True)
class _SourceSeam:
    """Where a resolved centreline opens: its first run, and the turn off it.

    Every shape a family draws states the same four things about its own start
    -- the direction the member leaves the source on, the direction it turns to,
    the coordinate the run launches from, and the one the turn lands on -- and
    the exit-turn planner reads only those.  A shape whose centreline never
    turns leaves everything but ``run_direction`` unstated.
    """

    run_direction: Direction | None
    turn_direction: Direction | None
    launch_coordinate: float | None
    axis_coordinate: float | None

    @property
    def minimum_runway(self) -> float | None:
        """How far the run travels before the turn, where both are stated."""
        if self.launch_coordinate is None or self.axis_coordinate is None:
            return None
        return abs(self.axis_coordinate - self.launch_coordinate)


def _right_entry_cross_row_fan(
    f: _InterFacts,
) -> tuple[tuple[int, int] | None, int, float, float]:
    """The wrap fan a RIGHT entry fed from a row above leads out on."""
    return _wrap_fan_geometry(
        f.ctx, f.edge, f.src, f.i, f.n, vertical_direction(f.tgt.y - f.src.y)
    )


def _right_entry_cross_row_shape(f: _InterFacts) -> CorridorShape:
    """The corridor a RIGHT entry fed from a row above takes (see
    the right-entry cross-row route)."""
    edge, src, tgt, ctx, graph = f.edge, f.src, f.tgt, f.ctx, f.graph
    if f.is_left_fed and _left_exit_right_entry_step_is_clear(
        graph, edge, src, tgt, ctx
    ):
        return CorridorShape.LEFT_EXIT_STEP
    _fan, _pos_n, _delta, corner_x = _right_entry_cross_row_fan(f)
    if _right_entry_drop_in_is_clear(graph, src, tgt, corner_x):
        return CorridorShape.DROP_IN
    if f.tgt_row is not None and _right_entry_gap_above_is_clear(f):
        return CorridorShape.GAP_ABOVE
    return CorridorShape.AROUND_BELOW


def _right_entry_wrap_shape(f: _InterFacts) -> CorridorShape | None:
    """The corridor a cross-row RIGHT entry wrap descends: a same-column
    source stacked directly above drops straight down the corridor when it is
    clear, leading to it at the top corner, rather than down the wrap's
    inter-row staging channel; an adjacent-column source keeps the wrap so its
    band traverse runs through the inter-row channel between the boxes.
    ``None`` for a source that is no resolved cross-row one, which loops round
    the target instead."""
    if not (f.cross_row and f.src_col is not None and f.tgt_col is not None):
        return None
    _fan, pos_n, _delta, _corner_x = _right_entry_cross_row_fan(f)
    if f.src_col == f.tgt_col and _right_entry_corridor_drop_in_is_clear(
        f.graph, f.src, f.tgt, _right_entry_descent_x(f.ctx, f.tx, pos_n)
    ):
        return CorridorShape.DROP_IN
    return CorridorShape.STAGED_WRAP


BELOW_SHAPES = frozenset({CorridorShape.BELOW, CorridorShape.BELOW_PAST_STACK})
"""The corridors a loop below the target row takes."""


def _left_entry_shape(f: _InterFacts) -> CorridorShape:
    """The corridor a cross-row LEFT-entry feed takes: one of
    :func:`_left_entry_kind`'s, else a loop below the whole target row
    (:func:`_below_shape`)."""
    kind = _left_entry_kind(f)
    if kind is not None:
        return kind
    return _below_shape(f.ctx, f.edge, f.src, f.tgt, f.i, f.n)


def _left_entry_kind(f: _InterFacts) -> CorridorShape | None:
    """The corridor a cross-row LEFT-entry feed takes short of the loop below
    its target row, ``None`` for that loop.

    A LEFT-side exit already faces outward toward the LEFT entry, so it takes
    the ``LEFT_EXIT_DROP`` straight down a channel clear of both boxes; the
    rightward-lead-out ``WRAP`` would claw its leftward channel run back across
    a tall source box (a folded TB bridge feeding a sink below and to the left).

    Everything else wraps leftward through a row gap (``WRAP``).  A feed that
    passes a whole row on its way down traverses the gap under its own
    source's row wherever that wrap crosses no other section
    (:func:`_left_entry_source_gap_fits`): the one gap every such branch of
    its source passes, so the branches of one line, and the lines of one
    bundle, share one path down to the row each peels off at.  A feed into
    the next row has the one gap between the two.  When the wrap is blocked,
    the feed descends the clear ``CORRIDOR`` if one exists.  Failing that, a
    source a row (or more) ABOVE the target reaches its port through the clear
    band abutting the target row (``GAP_ABOVE``), or peels off through a clear
    descent column between the two bands (``BAND_HOP``).  The remaining feeds
    dive below the whole target row and run the full width back.
    """
    src, tgt, ctx, graph = f.src, f.tgt, f.ctx, f.graph
    if f.is_left_exit:
        return CorridorShape.LEFT_EXIT_DROP
    wrap_hy = inter_row_channel_y(
        graph,
        src,
        tgt,
        f.sy,
        f.ty,
        f.dy,
        ctx.curve_radius,
        reserved=ctx.reserved_bands.rows,
    )
    exclude = {src.section_id} if src.section_id else set[str]()
    source_gap_row = _left_entry_source_gap_row(f)
    if source_gap_row is not None:
        if _left_entry_source_gap_fits(f, source_gap_row):
            return CorridorShape.WRAP
    elif not f.h_segment_crosses_other_section(f.sx, f.tx, wrap_hy, exclude):
        return CorridorShape.WRAP
    if _corridor_is_viable(ctx, src, tgt):
        return CorridorShape.CORRIDOR
    if f.src_row is not None and f.tgt_row is not None and f.src_row < f.tgt_row:
        if _left_entry_gap_above_is_clear(f):
            return CorridorShape.GAP_ABOVE
        if _left_entry_band_hop_is_clear(f):
            return CorridorShape.BAND_HOP
    return None


def _left_entry_source_gap_row(f: _InterFacts) -> int | None:
    """The row under the row gap a LEFT-entry feed from above meets first on
    leaving its source's row, where that is not its target's own row: the
    feed then passes a whole row of sections on its way down, and more than
    one row gap could hold its traverse.  ``None`` otherwise."""
    if f.src_row is None or f.tgt_row is None:
        return None
    between = [
        section_row_span(section)[0]
        for section in f.graph.sections.values()
        if section.bbox_h > 0 and f.src_row < section_row_span(section)[0] < f.tgt_row
    ]
    return min(between, default=None)


def _left_entry_source_gap_fits(f: _InterFacts, gap_row: int) -> bool:
    """Whether a LEFT-entry feed from above fits the wrap whose traverse runs
    in the row gap under its own source's row, the band above *gap_row*.

    Every branch leaving the source's row for an entry to its west and below
    passes that gap, so a feed that traverses it stays with the bundle it
    leaves in, and with its own line's other branches, down to the row each
    one peels off at.  The gap must hold the run, and none of the three
    moving legs may cross another section: the turn beside the source, the
    traverse, and the descent down the target column's outward side past
    every row between.
    """
    graph, src, tgt, ctx = f.graph, f.src, f.tgt, f.ctx
    if not _gap_above_holds_run(graph, gap_row):
        return False
    gy = _gap_above_channel_y(ctx, gap_row)
    _fan, pos_n, _delta, corner_x = _wrap_fan_geometry(
        ctx, f.edge, src, f.i, f.n, Direction.D
    )
    vx = _left_entry_descent_x(ctx, tgt.x, pos_n)
    if f.v_segment_crosses_other_section(corner_x, src.y, gy):
        return False
    if f.v_segment_crosses_other_section(vx, gy, tgt.y):
        return False
    return not f.h_segment_crosses_other_section(vx, src.x, gy)


def _takes_left_entry_corridor(f: _InterFacts) -> bool:
    """Whether the route reaches the corridor leaf of the LEFT-entry family."""
    direct = f.is_left_entry_family_feed
    bypass = f.needs_bypass and f.bypass_route is _BypassRoute.LEFT_ENTRY_FAMILY
    return (direct or bypass) and _left_entry_kind(f) is CorridorShape.CORRIDOR


def _packed_cell_target_sibling(f: _InterFacts) -> tuple[Edge, Station, Section] | None:
    """A nearer same-line target packed immediately before this target."""
    target_port = f.graph.ports.get(f.edge.target)
    if target_port is None:
        return None
    target_section = f.graph.section_for_port(target_port)
    pack = next(
        (
            members
            for members in f.graph.cell_packs.values()
            if target_section.id in members
        ),
        None,
    )
    if pack is None:
        return None

    candidates: list[tuple[Edge, Station, Section]] = []
    for edge in f.graph.edges_from(f.edge.source):
        if edge is f.edge or edge.line_id != f.edge.line_id:
            continue
        sibling_port = f.graph.ports.get(edge.target)
        if sibling_port is None or not sibling_port.is_entry:
            continue
        sibling_section = f.graph.section_for_port(sibling_port)
        sibling_station = f.graph.stations[edge.target]
        if (
            sibling_section.id not in pack
            or sibling_section.id == target_section.id
            or sibling_port.side is not target_port.side
            or sibling_section.bbox_x + sibling_section.bbox_w
            > target_section.bbox_x + COORD_TOLERANCE
            or sibling_station.x <= f.src.x + COORD_TOLERANCE
        ):
            continue
        candidates.append((edge, sibling_station, sibling_section))
    if not candidates:
        return None
    return max(candidates, key=lambda candidate: candidate[2].bbox_x)


@dataclass(frozen=True)
class _PackedCellHandoff:
    """A hop leaving the source on a packed sibling's descent, then splitting off.

    ``carrier`` is the sibling whose U-shaped bypass draws the shared opening,
    ``descent`` that bypass's geometry, and ``centreline`` the whole hop: the
    carrier's first four points, then the legs under the sibling's box.
    """

    carrier: Edge
    descent: _BypassGeometry
    centreline: list[tuple[float, float]]


def _packed_cell_handoff_carrier(f: _InterFacts) -> tuple[_InterFacts, Section] | None:
    """The packed sibling whose plain multi-column U a hand-over shares: its
    facts and its section.  ``None`` where no sibling carries one."""
    sibling = _packed_cell_target_sibling(f)
    if sibling is None:
        return None
    sibling_edge, sibling_target, sibling_section = sibling
    sibling_facts = _build_inter_facts(sibling_edge, f.src, sibling_target, f.ctx)
    if (
        not sibling_facts.needs_bypass
        or sibling_facts.src_col is None
        or sibling_facts.tgt_col is None
        or sibling_facts.cellmate_blocks_source_row
    ):
        return None
    return sibling_facts, sibling_section


def _packed_cell_handoff_plan(
    f: _InterFacts, carrier: tuple[_InterFacts, Section], level: CorridorLevel | None
) -> _PackedCellHandoff | None:
    """The hand-over of *f* onto *carrier*'s U leaving its source on *level*,
    with the centreline it then draws.  ``None`` where that U draws no
    descent to share."""
    sibling_facts, sibling_section = carrier
    sibling_edge = sibling_facts.edge
    sibling_descent = _bypass_geometry_at(sibling_facts, None, level)
    sibling_route = _route_bypass(sibling_facts, sibling_descent)
    if sibling_route is None or len(sibling_route.points) < 6:
        return None

    prefix = sibling_route.points[:4]
    split_x, split_y = prefix[-1]
    _fan, pos_n, _delta, _corner_x = _wrap_fan_geometry(
        f.ctx, f.edge, f.src, f.i, f.n, Direction.D
    )
    descent_x = _left_entry_descent_x(f.ctx, f.tgt.x, pos_n)
    under_y = sibling_section.bbox_y + sibling_section.bbox_h + bypass_clearance()
    target_y = f.tgt.y + _get_offset(f.ctx, f.edge.target, f.edge.line_id)
    return _PackedCellHandoff(
        sibling_edge,
        sibling_descent,
        [
            *prefix,
            (split_x, under_y),
            (descent_x, under_y),
            (descent_x, target_y),
            (f.tgt.x, target_y),
        ],
    )


def _packed_cell_handoff_is_clear(f: _InterFacts, plan: _PackedCellHandoff) -> bool:
    """Whether every leg of the split-off below the sibling's box clears every
    section but the hop's ends."""
    (split_x, split_y), (_, under_y), (descent_x, _), (_, target_y) = plan.centreline[
        3:7
    ]
    exclude = f.endpoint_section_ids
    return not (
        f.v_segment_crosses_other_section(split_x, split_y, under_y, exclude)
        or f.h_segment_crosses_other_section(split_x, descent_x, under_y, exclude)
        or f.v_segment_crosses_other_section(descent_x, under_y, target_y, exclude)
    )


def _left_entry_over_top_legs(
    f: _InterFacts,
) -> tuple[int, float, float, float, float]:
    """The fan size, member delta, rise X, descent X and channel Y of a
    same-row packed-cell bypass over the row top."""
    assert f.tgt_row is not None
    _fan, pos_n, delta, corner_x = _wrap_fan_geometry(
        f.ctx, f.edge, f.src, f.i, f.n, Direction.U
    )
    descent_x = _left_entry_descent_x(f.ctx, f.tgt.x, pos_n)
    channel_y = header_corridor_y(
        f.graph,
        f.tgt_row,
        below=False,
        base_radius=f.ctx.curve_radius,
        default=f.tgt.y,
    )
    return pos_n, delta, corner_x, descent_x, channel_y


def _left_entry_over_top_is_clear(f: _InterFacts) -> bool:
    """Whether a same-row packed-cell bypass reaches its LEFT entry over the
    row top: not where the lane plan's approach record sends the connector
    below its band, nor where a leg crosses another section."""
    assert f.tgt_row is not None
    if _recorded_side(f.graph, f.edge) == "below":
        return False
    _pos_n, _delta, corner_x, descent_x, channel_y = _left_entry_over_top_legs(f)
    return not (
        f.v_segment_crosses_other_section(corner_x, f.src.y, channel_y)
        or f.h_segment_crosses_other_section(corner_x, descent_x, channel_y)
        or f.v_segment_crosses_other_section(descent_x, channel_y, f.tgt.y)
    )


class _MergeEntryRoute(Enum):
    """Leaf selected for a merge feeder by the dispatch table."""

    STRAIGHT = "straight"
    CORRIDOR = "corridor"
    AROUND_BELOW = "around_below"
    PERPENDICULAR_ENTRY = "perpendicular_entry"
    L_SHAPE = "l_shape"
    RIGHT_ENTRY_CROSS_ROW_WRAP = "right_entry_cross_row_wrap"


def _merge_entry_route_kind(f: _InterFacts) -> _MergeEntryRoute:
    """Classify a non-bypass merge-junction feed without building the route.

    A near-collinear feed connects ``STRAIGHT`` to avoid a cramped curve.  A
    LEFT entry whose L-shape horizontal would cross a foreign section descends
    the clear ``CORRIDOR`` if one exists, else loops ``AROUND_BELOW``; a box
    the horizontal passes beneath (:func:`_merge_landing_room`) is not
    crossed, since the ``L_SHAPE`` asks settlement for room under it.  A
    TOP/BOTTOM entry is approached down its own column, so its feeders take the
    ``PERPENDICULAR_ENTRY`` staircase whose horizontal leg runs in the inter-row
    gap; the ``L_SHAPE`` would instead turn onto the port's own Y, which for a
    perpendicular port is the section's own top or bottom edge.  A RIGHT entry
    fed leftward from a row above takes the ``RIGHT_ENTRY_CROSS_ROW_WRAP`` its
    unmerged siblings take, which no merge-entry rule claims.
    """
    src, ctx, graph = f.src, f.ctx, f.graph
    ep = f.merge_ep
    assert ep is not None
    if abs(ep.y - f.sy) < ctx.curve_radius:
        return _MergeEntryRoute.STRAIGHT
    ep_port = graph.ports.get(ep.id)
    if ep_port and ep_port.side in (PortSide.TOP, PortSide.BOTTOM):
        return _MergeEntryRoute.PERPENDICULAR_ENTRY
    if _takes_right_entry_cross_row_wrap(f) and not _right_entry_plough_needs_bypass(
        f.entry_facts
    ):
        return _MergeEntryRoute.RIGHT_ENTRY_CROSS_ROW_WRAP
    if ep_port and ep_port.side == PortSide.LEFT:
        exclude = {src.section_id} if src.section_id else set[str]()
        exclude.update(
            box_id
            for requirement in f.merge_landing_room
            for box_id in requirement.negative_section_ids
        )
        if f.h_segment_crosses_other_section(f.sx, ep.x, ep.y, exclude):
            if _corridor_is_viable(ctx, src, ep):
                return _MergeEntryRoute.CORRIDOR
            return _MergeEntryRoute.AROUND_BELOW
    return _MergeEntryRoute.L_SHAPE


def _merge_landing_room(f: _InterFacts) -> tuple[BoundaryClearanceRequirement, ...]:
    """Room the L-shape's landing run, from the feeder's own X, is owed."""
    assert f.merge_ep is not None
    lo_x, hi_x = sorted((f.sx, f.merge_ep.x))
    return merge_landing_room(f.graph, f.merge_ep, lo_x, hi_x, f.endpoint_section_ids)


def merge_landing_room(
    graph: MetroGraph,
    ep: Station,
    lo_x: float,
    hi_x: float,
    endpoint_section_ids: frozenset[str],
) -> tuple[BoundaryClearanceRequirement, ...]:
    """Room a merge feeder's landing run over ``lo_x``-``hi_x`` is owed
    beneath the boxes over it.

    The run lands along a side entry port's Y.  A box from an earlier grid row
    than the entry's section, over the run's span, with every marker and side
    port above the run, is one the run passes beneath: widening the boundary
    the entry's section starts at lowers the run and leaves the box in place,
    so the run keeps its straight shape and is owed the inter-row edge
    clearance below the box's bottom edge, padding included.  One requirement
    per box short of it, measured from the entry port.
    """
    port = graph.ports.get(ep.id)
    if port is None or port.side not in (PortSide.LEFT, PortSide.RIGHT):
        return ()
    target = graph.section_for_port(port)
    required = inter_row_edge_clearance()
    room: list[BoundaryClearanceRequirement] = []
    for box in graph.sections.values():
        if (
            box.id in endpoint_section_ids
            or box.grid_row >= target.grid_row
            or box.bbox_h <= 0
            or box.bbox_x >= hi_x
            or box.bbox_x + box.bbox_w <= lo_x
            or measured_distance(box.bbox_y + box.bbox_h, ep.y)
            >= required - COORD_TOLERANCE
        ):
            continue
        markers = _content_station_ys(graph, box) + [
            graph.stations[pid].y
            for pid in (*box.entry_ports, *box.exit_ports)
            if graph.ports[pid].side in (PortSide.LEFT, PortSide.RIGHT)
        ]
        if markers and max(markers) < ep.y:
            room.append(
                BoundaryClearanceRequirement(
                    SettlementAxis.ROW,
                    target.grid_row,
                    ep.id,
                    required,
                    (box.id,),
                    (target.id,),
                    f"the merge landing run into {ep.id} beneath {box.id}",
                    positive_anchor_id=ep.id,
                )
            )
    return tuple(room)


def _route_perpendicular_entry_stair(
    edge: Edge, src: Station, entry_port: Station, n: int, ctx: _RoutingCtx
) -> RoutedPath | None:
    """Feed a merge whose entry port sits on a TOP or BOTTOM section edge.

    The same staircase the direct feeders of that port take, so a merged feeder
    and an unmerged one reach the port down one column through one inter-row
    channel rather than along two different shapes.

    The channel is pinned to the gap touching the port's own edge.  A merge
    feeder starts at a junction, which stands off the section grid and so names
    no row of its own; left to derive the channel from its source the staircase
    would traverse the gap under the feeder's origin and then run the shared
    column the whole way down, through every box between.
    """
    channel = _perpendicular_entry_stair_channel(ctx, entry_port)
    if channel is None:
        return None
    side, channel_y = channel
    return _route_entry_l_shape(edge, src, entry_port, n, ctx, side, channel_y)


def _perpendicular_entry_stair_channel(
    ctx: _RoutingCtx, entry_port: Station
) -> tuple[PortSide, float] | None:
    """The side of a merge's TOP or BOTTOM entry port and the channel its
    staircase is pinned to (:func:`_route_perpendicular_entry_stair`)."""
    port = ctx.graph.ports.get(entry_port.id)
    assert port is not None and port.side in (PortSide.TOP, PortSide.BOTTOM)
    tgt_sec = resolve_section(ctx.graph, entry_port)
    if tgt_sec is None:
        return None
    if port.side is PortSide.TOP:
        return PortSide.TOP, held_in_reserved_band(
            _top_entry_above_channel_y(ctx, tgt_sec),
            ctx.reserved_bands.rows.at(tgt_sec.grid_row),
        )
    return PortSide.BOTTOM, held_in_reserved_band(
        _bottom_entry_below_channel_y(ctx, tgt_sec),
        ctx.reserved_bands.rows.at(tgt_sec.grid_row + 1),
    )


def _perpendicular_entry_stair_level(
    f: _InterFacts, entry_port: Station, path: CorridorPath
) -> CorridorLevel | None:
    """The level a merge's staircase into *entry_port* leaves its source on."""
    channel = _perpendicular_entry_stair_channel(f.ctx, entry_port)
    if channel is None:
        return None
    side, channel_y = channel
    return _perp_entry_level(f, entry_port, side, path, channel_y)


def _takes_merge_entry_kind(f: _InterFacts, kind: _MergeEntryRoute) -> bool:
    return f.merge_ep is not None and f.merge_entry_route is kind


def _right_entry_plough_needs_bypass(f: _InterFacts) -> bool:
    """A same-row-section L-shape to a RIGHT entry from above would plough through."""
    if not (
        f.entry_side is PortSide.RIGHT
        and f.src_row is not None
        and f.tgt_row is not None
        and f.tgt_row > f.src_row
        and f.src_col is not None
        and f.tgt_col is not None
    ):
        return False
    return f.h_segment_crosses_other_section(f.sx, f.tx, f.ty)


def _takes_right_entry_cross_row_wrap(f: _InterFacts) -> bool:
    """A feed travelling left from a row above into a RIGHT entry."""
    landing = f.entry_facts
    return (
        f.effective_entry_side is PortSide.RIGHT
        and landing.horizontal is Direction.L
        and landing.src_row is not None
        and landing.tgt_row is not None
        and landing.src_row < landing.tgt_row
    )


@dataclass(frozen=True)
class _Rule:
    """One row of the dispatch table: a named predicate and its route builder."""

    family_id: RouteFamilyId
    name: str
    when: Callable[[_InterFacts], bool]
    route: Callable[[_InterFacts], RoutedPath | None]


def _drawn_on_record_only(f: _InterFacts) -> RoutedPath | None:
    """A family that turns is drawn on its corridor record; reaching here
    means the record states one run for a connection whose family turns."""
    raise SeamError(
        f"{(f.edge.source, f.edge.target, f.edge.line_id)}: its family turns "
        "but its record states one run"
    )


def _make_disjoint_rules(claims: Sequence[_Rule]) -> list[_Rule]:
    """Partition canonical claims into pairwise-disjoint residual predicates."""

    def make_rule(claim: _Rule) -> _Rule:
        def owns_residual(
            facts: _InterFacts,
            *,
            family_id: RouteFamilyId = claim.family_id,
        ) -> bool:
            return facts.canonical_family_id is family_id

        def route(
            facts: _InterFacts,
            *,
            build: Callable[[_InterFacts], RoutedPath | None] = claim.route,
        ) -> RoutedPath | None:
            edge = facts.edge
            if drawn_on_record(facts.ctx, (edge.source, edge.target, edge.line_id)):
                return _route_on_record(facts.edge, facts.src, facts.tgt, facts.ctx)
            return build(facts)

        return _Rule(claim.family_id, claim.name, owns_residual, route)

    return [make_rule(claim) for claim in claims]


_INTER_SECTION_CLAIMS: tuple[_Rule, ...] = (
    # A TOP/BOTTOM exit feeding a LEFT/RIGHT entry on the target's far side
    # wraps around the target before the generic perpendicular-exit handlers
    # can descend on its near side and cross the box to reach the port.
    _Rule(
        RouteFamilyId.PERP_EXIT_FAR_SIDE_WRAP,
        "perp-exit -> far-side entry wrap",
        lambda f: f.is_perp_exit_farside_entry_wrap,
        _drawn_on_record_only,
    ),
    # A perpendicular (TOP/BOTTOM) exit leaves vertically: route it before the
    # same-Y shortcut, which would graze both boxes when exit and entry share an
    # edge Y.
    _Rule(
        RouteFamilyId.PERP_EXIT,
        "perp-exit",
        lambda f: f.is_perp_exit,
        lambda f: _route_perp_exit(f),
    ),
    # A TB/BT trailing perp exit feeding an entry against the flow (a side entry
    # at/above a downward exit, or a perpendicular entry on the target's far
    # side) cannot be reached by the flow-direction drop without grazing the
    # exit edge or clawing back through the box, so it takes the up/down-and-over
    # corridor shape before the same-Y shortcut and the TB bottom-exit drop below
    # claim it.
    _Rule(
        RouteFamilyId.TB_PERP_EXIT_OVER,
        "TB perp-exit over",
        lambda f: f.is_tb_perp_exit_against_flow,
        _drawn_on_record_only,
    ),
    # Same Y, no obstacle, neither a right- nor a left-entry far-side plough: a
    # straight horizontal run.  A far-side entry (source past the port's outward
    # edge) would cut through the target interior to reach the port, so it cedes
    # to the wrap families below.
    _Rule(
        RouteFamilyId.SAME_Y_STRAIGHT,
        "same-Y straight",
        lambda f: (
            f.same_y
            and not f.needs_bypass
            and not f.right_entry_from_left
            and not f.left_entry_from_right
        ),
        _route_straight_connector,
    ),
    # A TB bottom-exit drop whose column has sections stacked between the source
    # and the (folded-below) target diverts around them through a clear gap; the
    # plain straight drop below would plough those boxes.  Checked first so only
    # the obstructed feeders divert and adjacent ones keep the straight drop.
    _Rule(
        RouteFamilyId.TB_BOTTOM_EXIT_AROUND_STACK,
        "TB bottom exit around stack",
        lambda f: f.tb_bottom_exit_drops_through_stack,
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.TB_BOTTOM_EXIT,
        "TB bottom exit",
        lambda f: f.is_tb_bottom_exit,
        lambda f: _route_tb_bottom_exit(f.edge, f.src, f.tgt, f.ctx),
    ),
    # TOP entry needs an L-shape lead-in; checked before the same-X shortcut,
    # which would drop straight in with no horizontal approach.
    _Rule(
        RouteFamilyId.TOP_ENTRY_L_SHAPE,
        "TOP entry L-shape",
        lambda f: f.entry_side is PortSide.TOP,
        lambda f: _route_entry_l_shape(f.edge, f.src, f.tgt, f.n, f.ctx, PortSide.TOP),
    ),
    # BOTTOM entry needs the mirror-image L-shape lead-in, for the same reason.
    _Rule(
        RouteFamilyId.BOTTOM_ENTRY_L_SHAPE,
        "BOTTOM entry L-shape",
        lambda f: f.entry_side is PortSide.BOTTOM,
        lambda f: _route_entry_l_shape(
            f.edge, f.src, f.tgt, f.n, f.ctx, PortSide.BOTTOM
        ),
    ),
    # Same X, but NOT a stacked LEFT-exit -> LEFT-entry (shares the column's
    # left-edge X: a straight drop would run down the source box; the serpentine
    # rule below leads it out into a clear left-of-column channel) nor a stacked
    # RIGHT-exit -> RIGHT-entry (shares the right-edge X: the RIGHT-entry wrap
    # bows it out past the port's outward edge so both ports curve and a
    # co-terminating feed shares the descent channel).
    _Rule(
        RouteFamilyId.SAME_X_VERTICAL_DROP,
        "same-X vertical drop",
        lambda f: (
            f.same_x
            and not f.is_serpentine_left_exit_left_entry
            and not f.is_stacked_right_exit_right_entry
        ),
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.BOTTOM_EXIT_JUNCTION_RIGHT_LANDINGS,
        "bottom-exit junction right landings",
        lambda f: (
            f.edge.source in f.ctx.bottom_exit_junctions
            and not f.is_merge_trunk
            and f.bottom_exit_junction_route is _BottomExitJunctionRoute.FAN_LANDINGS
        ),
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.BOTTOM_EXIT_JUNCTION_VIA_GAP,
        "bottom-exit junction via gap",
        lambda f: (
            f.edge.source in f.ctx.bottom_exit_junctions
            and not f.is_merge_trunk
            and f.bottom_exit_junction_route is _BottomExitJunctionRoute.VIA_GAP
        ),
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.BOTTOM_EXIT_JUNCTION,
        "bottom-exit junction",
        lambda f: (
            f.edge.source in f.ctx.bottom_exit_junctions
            and not f.is_merge_trunk
            and f.bottom_exit_junction_route is _BottomExitJunctionRoute.PLAIN
        ),
        _drawn_on_record_only,
    ),
    # Every feeder of a merge that has a trunk routes through the merge
    # handlers so the converging line is a single stroke: the trunk carries the
    # full bypass to the entry port, every other feeder descends onto the
    # trunk's channel.  These precede the bypass / merge-entry rules, which
    # would otherwise route a non-bypass feeder straight into the entry on its
    # own lateral slot (a second parallel stroke).
    _Rule(
        RouteFamilyId.MERGE_TRUNK_AROUND_BELOW,
        "merge trunk around below",
        lambda f: f.is_merge_trunk and _merge_trunk_lacks_left_channel(f),
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.MERGE_TRUNK,
        "merge trunk",
        lambda f: f.is_merge_trunk and not _merge_trunk_lacks_left_channel(f),
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.MERGE_BRANCH,
        "merge branch",
        lambda f: f.is_merge_branch,
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.LEFT_ENTRY_CORRIDOR,
        "LEFT entry corridor",
        _takes_left_entry_corridor,
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.BYPASS_L_SHAPE,
        "bypass L-shape",
        lambda f: f.needs_bypass and f.bypass_route is _BypassRoute.L_SHAPE,
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.BYPASS_CELLMATE_GAP_DROP,
        "bypass cell-mate gap drop",
        lambda f: f.needs_bypass and f.bypass_route is _BypassRoute.CELLMATE_GAP_DROP,
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.BYPASS_PACKED_CELL_SAME_ROW,
        "bypass packed-cell same row",
        lambda f: (
            f.needs_bypass and f.bypass_route is _BypassRoute.PACKED_CELL_SAME_ROW
        ),
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.BYPASS_RIGHT_ENTRY_CROSS_ROW,
        "bypass RIGHT entry cross-row",
        lambda f: (
            f.needs_bypass and f.bypass_route is _BypassRoute.RIGHT_ENTRY_CROSS_ROW
        ),
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.BYPASS_LEFT_ENTRY,
        "bypass LEFT entry",
        lambda f: f.needs_bypass and f.bypass_route is _BypassRoute.LEFT_ENTRY_FAMILY,
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.BYPASS_LEFT_EXIT_AROUND_BELOW,
        "bypass LEFT exit around below",
        lambda f: (
            f.needs_bypass and f.bypass_route is _BypassRoute.LEFT_EXIT_AROUND_BELOW
        ),
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.BYPASS_FAMILY,
        "bypass family",
        lambda f: f.needs_bypass and f.bypass_route is _BypassRoute.U_BYPASS,
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.NEAR_VERTICAL_JUNCTION,
        "near-vertical same-col junction",
        lambda f: f.takes_near_vertical_junction_drop,
        _drawn_on_record_only,
    ),
    # RIGHT entry fed from the left: wrap around the right side (over the top for
    # a same-row source, below the source row for a cross-row one) rather than
    # cut through the interior.
    _Rule(
        RouteFamilyId.RIGHT_ENTRY_WRAP,
        "RIGHT entry wrap",
        lambda f: (
            (f.entry_side is PortSide.RIGHT and f.horizontal is Direction.R)
            or f.is_stacked_right_exit_right_entry
        ),
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.LEFT_ENTRY_WRAP,
        "LEFT entry wrap family",
        lambda f: (
            f.is_left_entry_family_feed and not f.is_serpentine_left_exit_left_entry
        ),
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.SERPENTINE_LEFT,
        "serpentine LEFT exit -> LEFT entry",
        lambda f: f.is_serpentine_left_exit_left_entry,
        _drawn_on_record_only,
    ),
    # A LEFT exit (or a junction one feeds) reaching a far-side LEFT entry to
    # its left with no intervening section to hop (adjacent or same-row
    # columns, so ``needs_bypass`` is False and the bypass family never claims
    # it): a straight L-shape ploughs the target box to reach its far-edge port.
    # Wrap around below into the port's own outward side, the same shape the
    # bypass family uses for the multi-hop case.
    _Rule(
        RouteFamilyId.LEFT_EXIT_FAR_SIDE_WRAP,
        "LEFT exit -> far-side LEFT entry wrap",
        lambda f: f.left_entry_from_right and f.is_left_fed,
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.MERGE_ENTRY_STRAIGHT,
        "merge entry straight",
        lambda f: _takes_merge_entry_kind(f, _MergeEntryRoute.STRAIGHT),
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.MERGE_ENTRY_CORRIDOR,
        "merge entry corridor",
        lambda f: _takes_merge_entry_kind(f, _MergeEntryRoute.CORRIDOR),
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.MERGE_ENTRY_AROUND_BELOW,
        "merge entry around below",
        lambda f: _takes_merge_entry_kind(f, _MergeEntryRoute.AROUND_BELOW),
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.MERGE_ENTRY_PERPENDICULAR,
        "merge entry perpendicular",
        lambda f: _takes_merge_entry_kind(f, _MergeEntryRoute.PERPENDICULAR_ENTRY),
        _drawn_on_record_only,
    ),
    _Rule(
        RouteFamilyId.MERGE_ENTRY,
        "merge entry family",
        lambda f: _takes_merge_entry_kind(f, _MergeEntryRoute.L_SHAPE),
        _drawn_on_record_only,
    ),
    # A higher-row L-shape to a RIGHT entry that would plough an intervening
    # same-row section deflects through the bypass instead.
    _Rule(
        RouteFamilyId.RIGHT_ENTRY_PLOUGH_BYPASS,
        "RIGHT entry plough -> bypass",
        _right_entry_plough_needs_bypass,
        _drawn_on_record_only,
    ),
    # A feed from a row ABOVE into a RIGHT entry one or more rows down, from a
    # source on the port's RIGHT (travelling left) with no intervening section to
    # bypass: the standard L-shape drops its vertical channel across the source
    # box to reach the far-edge port.  Run the long horizontal in the band above
    # the target (or around below it) so the port is entered from its outward
    # side.  This rule carries no obstacle test, so the plough rule (earlier)
    # claims the with-obstacle cases and this is the obstacle-free remainder.
    _Rule(
        RouteFamilyId.RIGHT_ENTRY_CROSS_ROW_WRAP,
        "RIGHT entry cross-row wrap",
        _takes_right_entry_cross_row_wrap,
        _drawn_on_record_only,
    ),
)

_INTER_SECTION_RULES: list[_Rule] = _make_disjoint_rules(_INTER_SECTION_CLAIMS)

_INDEXED_INTER_SECTION_RULES = _INTER_SECTION_RULES
_INTER_SECTION_RULE_BY_FAMILY = MappingProxyType(
    {rule.family_id: rule for rule in _INDEXED_INTER_SECTION_RULES}
)

CLASSIFIABLE_INTER_SECTION_FAMILIES = frozenset(_INTER_SECTION_RULE_BY_FAMILY) | {
    RouteFamilyId.STANDARD_L_SHAPE
}
"""Every family :func:`classify_inter_section_family` can name before emission.

A rule's own family, or the standard L-shape the classifier falls to when no
rule claims the edge. Local fallback handlers and rail mode fix their families
outside the inter-section classifier, so neither is a family this classifier
can return.
"""
if len(_INTER_SECTION_RULE_BY_FAMILY) != len(_INDEXED_INTER_SECTION_RULES):
    raise RuntimeError("inter-section route families are not unique")


def _inter_section_rule_for_family(family_id: RouteFamilyId) -> _Rule | None:
    """Resolve a frozen family without re-running dispatch predicates."""
    if _INTER_SECTION_RULES is _INDEXED_INTER_SECTION_RULES:
        return _INTER_SECTION_RULE_BY_FAMILY.get(family_id)
    return next(
        (rule for rule in _INTER_SECTION_RULES if rule.family_id is family_id),
        None,
    )


def _route_inter_section(
    edge: Edge,
    src: Station,
    tgt: Station,
    ctx: _RoutingCtx,
    *,
    planned_family_id: RouteFamilyId,
    observer: RoutePlanObserver | None = None,
) -> RoutedPath | None:
    """Build an inter-section edge from its frozen family.

    Returns ``None`` when the edge is not inter-section (both endpoints must be
    a port or junction) or when the frozen family declines its member.
    """
    if not is_inter_section_edge(edge, src, tgt, ctx):
        return None

    f = _build_inter_facts(edge, src, tgt, ctx)
    rule = _inter_section_rule_for_family(planned_family_id)
    if rule is not None:
        family_id = rule.family_id
        route = rule.route(f)
    else:
        # Standard L-shape: the default when no rule above claims the edge.
        family_id = planned_family_id
        if family_id is not RouteFamilyId.STANDARD_L_SHAPE:
            raise RuntimeError(f"planned route family {family_id.value!r} is unknown")
        route = _route_l_shape(edge, src, tgt, f.i, f.n, ctx)
    from nf_metro.layout.route_plan import ExitTurnDisposition
    from nf_metro.layout.routing.exit_turns import (
        ExitTurnInvariantError,
        consume_exit_turn_route,
        exit_turn_failure,
    )

    membership = (
        ctx.exit_turns.membership_for_edge(edge) if ctx.exit_turns is not None else None
    )
    if (
        route is None
        and membership is not None
        and membership.assignment is not None
        and membership.plan.disposition is ExitTurnDisposition.PLANNED
    ):
        raise ExitTurnInvariantError(
            exit_turn_failure(
                membership.plan,
                f"member {membership.member_id} declined its {family_id.value} emitter",
            )
        )
    if route is not None:
        consume_exit_turn_route(route, family_id, ctx)
        from nf_metro.layout.routing.convergences import consume_convergence_route

        consume_convergence_route(route, ctx)
    if observer is not None and route is not None:
        observer.record_dispatch((edge.source, edge.target, edge.line_id), family_id)
    _declare_trunk(route, ctx)
    return route


def is_inter_section_edge(
    edge: Edge, src: Station, tgt: Station, ctx: _RoutingCtx
) -> bool:
    """Whether both ends of *edge* are boundary ports or junctions."""
    return (src.is_port or edge.source in ctx.junction_ids) and (
        tgt.is_port or edge.target in ctx.junction_ids
    )


def classify_inter_section_family(
    edge: Edge,
    src: Station,
    tgt: Station,
    ctx: _RoutingCtx,
) -> RouteFamilyId | None:
    """The family the corridor stage decided for inter-section *edge*."""
    if not is_inter_section_edge(edge, src, tgt, ctx):
        return None
    return corridor_path(ctx.graph, edge).family


def decide_corridor_paths(graph: MetroGraph) -> None:
    """Decide every inter-section connection's corridor path, once per pass.

    Runs at the corridor stage that closes the positioning pass, from its
    placement, its lane plan and its fan plans, which the decisions read and
    never write.  The routing context is the one routing builds with no
    reservations and before any exit-turn or convergence planning, so a
    reserved band feeds seats only, never a choice.  The stage then widens
    each gap by what the record's seat groups are short of in it
    (:func:`~nf_metro.layout.envelope_settlement.widen_gaps_for_seats`),
    its one write to the placement, so every later reader places the record
    in gaps that hold it.
    """
    from nf_metro.layout.corridor_order import corridor_record
    from nf_metro.layout.envelope_settlement import widen_gaps_for_seats
    from nf_metro.layout.routing.offsets import compute_station_offsets

    with graph_radius_context(graph):
        ctx = build_active_routing_context(graph, compute_station_offsets(graph))
        paths = corridor_paths(ctx)
        graph._corridor_plan = CorridorPlan(paths, corridor_record(ctx, paths))
    widen_gaps_for_seats(graph)


def corridor_paths(ctx: _RoutingCtx) -> dict[EdgeKey, CorridorPath]:
    """Each inter-section connection's path in *ctx*: its family through
    :data:`_INTER_SECTION_RULES` and, where its family's handler reaches the
    entry through more than one corridor, which one
    (:data:`_CORRIDOR_CHOOSERS`), plus a junction fan branch's turn column and
    the level a family leaves its source on (:data:`_LEVEL_CHOOSERS`)."""
    graph = ctx.graph
    fan_corner: dict[tuple[str, Direction], bool] = {}

    def fan_turns(src: Station) -> Mapping[Direction, CorridorShape]:
        turns = {}
        for travel in (Direction.L, Direction.R):
            if (src.id, travel) not in fan_corner:
                fan_corner[src.id, travel] = _fan_column_is_shared(ctx, src, travel)
            turns[travel] = (
                CorridorShape.FAN_CORNER
                if fan_corner[src.id, travel]
                else CorridorShape.BESIDE_SOURCE
            )
        return MappingProxyType(turns)

    paths: dict[EdgeKey, CorridorPath] = {}
    for edge in graph.edges:
        src, tgt = graph.edge_endpoints(edge)
        if not is_inter_section_edge(edge, src, tgt, ctx):
            continue
        key = (edge.source, edge.target, edge.line_id)
        facts = _build_inter_facts(edge, src, tgt, ctx)
        rule = _match_inter_section_rule(facts)
        family = rule.family_id if rule is not None else RouteFamilyId.STANDARD_L_SHAPE
        chooser = _CORRIDOR_CHOOSERS.get(family)
        shape = None if chooser is None else chooser(facts)
        level_chooser = _LEVEL_CHOOSERS.get(family)
        path = CorridorPath(
            family,
            shape,
            fan_turns(src) if key in ctx.junction_fan_info else None,
        )
        if level_chooser is not None:
            path = replace(path, level=level_chooser(facts, path))
        paths[key] = path
    return paths


def _merge_entry_riser_shape(f: _InterFacts) -> CorridorShape:
    ep = f.merge_ep
    assert ep is not None
    return _perp_entry_riser_shape(f.edge, f.src, ep, f.ctx, f.graph.ports[ep.id].side)


def _merge_below_shape(f: _InterFacts, *, trunk: bool) -> CorridorShape:
    ep = f.merge_ep
    assert ep is not None
    channel_y = f.ctx.merge.trunk_by.get(f.edge.target) if trunk else None
    return _below_shape(f.ctx, f.edge, f.src, ep, f.i, f.n, channel_y)


def _perp_entry_riser_chooser(side: PortSide) -> _Chooser:
    def choose_riser(f: _InterFacts) -> CorridorShape:
        return _perp_entry_riser_shape(f.edge, f.src, f.tgt, f.ctx, side)

    return choose_riser


_Chooser = Callable[[_InterFacts], CorridorShape | None]
_CORRIDOR_CHOOSERS: Mapping[RouteFamilyId, _Chooser] = MappingProxyType(
    {
        RouteFamilyId.BYPASS_RIGHT_ENTRY_CROSS_ROW: _right_entry_cross_row_shape,
        RouteFamilyId.RIGHT_ENTRY_CROSS_ROW_WRAP: (
            lambda f: _right_entry_cross_row_shape(f.entry_facts)
        ),
        RouteFamilyId.LEFT_ENTRY_WRAP: _left_entry_shape,
        RouteFamilyId.BYPASS_LEFT_ENTRY: _left_entry_shape,
        RouteFamilyId.BYPASS_PACKED_CELL_SAME_ROW: _packed_cell_same_row_shape,
        RouteFamilyId.BYPASS_CELLMATE_GAP_DROP: _cellmate_gap_shape,
        RouteFamilyId.RIGHT_ENTRY_WRAP: _right_entry_wrap_shape,
        RouteFamilyId.PERP_EXIT: lambda f: (
            CorridorShape.ALIGNED_DROP
            if _perp_exit_drops_aligned(f)
            else _perp_exit_over_shape(f.edge, f.src, f.tgt, f.ctx)
        ),
        RouteFamilyId.TB_PERP_EXIT_OVER: lambda f: _perp_exit_over_shape(
            f.edge, f.src, f.tgt, f.ctx
        ),
        RouteFamilyId.TOP_ENTRY_L_SHAPE: _perp_entry_riser_chooser(PortSide.TOP),
        RouteFamilyId.BOTTOM_ENTRY_L_SHAPE: _perp_entry_riser_chooser(PortSide.BOTTOM),
        RouteFamilyId.MERGE_ENTRY_PERPENDICULAR: _merge_entry_riser_shape,
        RouteFamilyId.MERGE_TRUNK: lambda f: (
            _merge_entry_riser_shape(f)
            if _merge_trunk_enters_perpendicular(f.ctx, f.edge)
            else None
        ),
        RouteFamilyId.MERGE_ENTRY_AROUND_BELOW: (
            lambda f: _merge_below_shape(f, trunk=False)
        ),
        RouteFamilyId.MERGE_TRUNK_AROUND_BELOW: (
            lambda f: _merge_below_shape(f, trunk=True)
        ),
    }
)
"""Per family whose handler reaches its entry through more than one
corridor, the choice the corridor stage settles for it (see
:class:`~nf_metro.layout.corridor_plan.CorridorShape`)."""


def _merge_trunk_level(f: _InterFacts, path: CorridorPath) -> CorridorLevel | None:
    shape = _merge_trunk_u_shape(f)
    if _merge_trunk_enters_perpendicular(f.ctx, f.edge):
        assert shape.entry_port is not None
        return _perpendicular_entry_stair_level(f, shape.entry_port, path)
    return _bypass_level(f, shape)


def _merge_entry_perpendicular_level(
    f: _InterFacts, path: CorridorPath
) -> CorridorLevel | None:
    assert f.merge_ep is not None
    return _perpendicular_entry_stair_level(f, f.merge_ep, path)


def _merge_branch_level(f: _InterFacts) -> CorridorLevel | None:
    """A merge feeder rises to the trunk's channel where the channel stands
    level with or above it, else descends."""
    trunk_by = f.ctx.merge.trunk_by.get(f.edge.target, f.src.y)
    if vertical_direction(trunk_by - f.src.y) is Direction.U:
        return CorridorLevel.RISE
    return None


_LevelChooser = Callable[[_InterFacts, CorridorPath], CorridorLevel | None]


def _u_level(f: _InterFacts, _path: CorridorPath) -> CorridorLevel | None:
    return _bypass_level(f)


def _perp_entry_level_chooser(side: PortSide) -> _LevelChooser:
    def choose_level(f: _InterFacts, path: CorridorPath) -> CorridorLevel | None:
        return _perp_entry_level(f, f.tgt, side, path)

    return choose_level


_LEVEL_CHOOSERS: Mapping[RouteFamilyId, _LevelChooser] = MappingProxyType(
    {
        RouteFamilyId.BYPASS_FAMILY: _u_level,
        RouteFamilyId.BYPASS_CELLMATE_GAP_DROP: lambda f, path: (
            _bypass_level(f) if path.shape is CorridorShape.U_BYPASS else None
        ),
        RouteFamilyId.RIGHT_ENTRY_PLOUGH_BYPASS: _u_level,
        RouteFamilyId.MERGE_TRUNK: _merge_trunk_level,
        RouteFamilyId.MERGE_BRANCH: lambda f, _path: _merge_branch_level(f),
        RouteFamilyId.TOP_ENTRY_L_SHAPE: _perp_entry_level_chooser(PortSide.TOP),
        RouteFamilyId.BOTTOM_ENTRY_L_SHAPE: _perp_entry_level_chooser(PortSide.BOTTOM),
        RouteFamilyId.MERGE_ENTRY_PERPENDICULAR: _merge_entry_perpendicular_level,
    }
)
"""Per family that leaves its source on a level against a channel, the level
the corridor stage settles for it (``None`` for the descent): see
:attr:`~nf_metro.layout.corridor_plan.CorridorPath.level`."""


def _match_inter_section_rule(f: _InterFacts) -> _Rule | None:
    """The dispatch rule whose predicate claims *f*, or ``None``.

    The selection seam: ``_route_inter_section`` routes through the matched
    rule, and the dispatch-table tests assert which rule claims each edge so a
    predicate edit that silently steals an edge class from a neighbouring rule
    is caught.
    """
    for rule in _INTER_SECTION_RULES:
        if rule.when(f):
            return rule
    return None


@dataclass(frozen=True, slots=True)
class _TbBottomExitGeometry:
    points: tuple[tuple[float, float], ...]
    lane_offset: float
    bundle_offsets: tuple[float, ...] | None
    seam: _SourceSeam


def _tb_bottom_exit_geometry(
    edge: Edge, src: Station, tgt: Station, ctx: _RoutingCtx
) -> _TbBottomExitGeometry:
    """Resolve the source seam shared by TB bottom-exit planning and emission."""
    run_direction = vertical_direction(tgt.y - src.y)
    if needs_perp_approach_fan(ctx.graph, edge.target):
        land_x = _planned_entry_crossing(ctx, edge.target, edge.line_id, tgt.x)
        channel_y = inter_row_channel_y(
            ctx.graph,
            src,
            tgt,
            src.y,
            tgt.y,
            tgt.y - src.y,
            ctx.curve_radius,
            reserved=ctx.reserved_bands.rows,
        )
        lo, hi = sorted((src.y, tgt.y))
        channel_y = min(max(channel_y, lo + ctx.curve_radius), hi - ctx.curve_radius)
        turn_direction = horizontal_direction(land_x - src.x)
        return _TbBottomExitGeometry(
            ((src.x, src.y), (src.x, channel_y), (land_x, channel_y), (land_x, tgt.y)),
            0.0,
            None,
            _SourceSeam(run_direction, turn_direction, src.y, channel_y),
        )

    x_offset = _tb_x_offset(ctx, edge.source, edge.line_id, src.section_id)
    source_x = src.x + x_offset
    target_x = tgt.x + x_offset
    if abs(target_x - source_x) <= COORD_TOLERANCE:
        return _TbBottomExitGeometry(
            ((source_x, src.y), (target_x, tgt.y)),
            0.0,
            None,
            _SourceSeam(run_direction, None, None, None),
        )

    channel_y = inter_row_channel_y(
        ctx.graph,
        src,
        tgt,
        src.y,
        tgt.y,
        tgt.y - src.y,
        ctx.curve_radius,
        reserved=ctx.reserved_bands.rows,
    )
    _members, line_ids, _edge_by_line = gather_member_edges(ctx.graph, edge)
    riser_sign = -run_direction.sign

    def lane_offset(line_id: str) -> float:
        return riser_sign * _tb_x_offset(ctx, edge.source, line_id, src.section_id)

    fan_clearance = inter_row_edge_clearance() + (len(line_ids) - 1) * ctx.offset_step
    channel_y = src.y + run_direction.sign * max(
        (channel_y - src.y) * run_direction.sign,
        fan_clearance,
    )
    lo, hi = sorted((src.y, tgt.y))
    channel_y = min(max(channel_y, lo + ctx.curve_radius), hi - ctx.curve_radius)
    turn_direction = horizontal_direction(tgt.x - src.x)
    own_offset = lane_offset(edge.line_id)
    axis_coordinate = channel_y + own_offset * turn_direction.sign
    return _TbBottomExitGeometry(
        (
            (src.x, src.y),
            (src.x, channel_y),
            (tgt.x, channel_y),
            (tgt.x, tgt.y),
        ),
        own_offset,
        tuple(lane_offset(line_id) for line_id in line_ids),
        _SourceSeam(run_direction, turn_direction, src.y, axis_coordinate),
    )


def _route_tb_bottom_exit(
    edge: Edge, src: Station, tgt: Station, ctx: _RoutingCtx
) -> RoutedPath | None:
    """Vertical drop from TB BOTTOM exit with X offsets.

    When the target sits directly below the exit the route is a clean
    vertical drop.  When the target X is offset (e.g. a TOP entry port a
    few px inward of the bottom exit), a straight 2-point connector would
    be a raw diagonal between two perpendicular ports.  Emit an orthogonal
    drop / jog / drop with curved corners instead: down out of the BOTTOM
    port, across the inter-row gap, then down into the target.
    """
    planned_transition = _route_planned_lane_transition(
        edge,
        ctx,
        is_inter_section=True,
    )
    if planned_transition is not None:
        return planned_transition
    geometry = _tb_bottom_exit_geometry(edge, src, tgt, ctx)
    return route_along(
        edge,
        [(edge, edge.line_id, geometry.lane_offset)],
        list(geometry.points),
        base_radius=ctx.curve_radius,
        bundle_offsets=list(geometry.bundle_offsets)
        if geometry.bundle_offsets is not None
        else None,
        normalize_exempt=False if geometry.seam.turn_direction is None else True,
    )


def _around_stack_channel_x(f: _InterFacts) -> float:
    """X of the channel just beside the feeder's stacked column.

    The channel is seated a corner-and-step out from the column's edge on the
    side the run's approach record states
    (:attr:`~nf_metro.layout.port_order_plan.SideRule.STACK_DETOUR`).
    """
    assert f.src_col is not None
    recorded = _recorded_side(f.graph, f.edge)
    assert recorded != "flat", f.edge
    step = f.ctx.curve_radius + f.ctx.offset_step
    # "below" is the screen-positive lateral side: +x at a TOP/BOTTOM entry.
    if recorded == "above":
        return col_left_edge(f.graph, f.src_col, default=f.sx) - step
    return col_right_edge(f.graph, f.src_col, default=f.sx) + step


@dataclass(frozen=True, slots=True)
class _AroundStackGeometry:
    points: tuple[tuple[float, float], ...]
    lane_offset: float
    bundle_offsets: tuple[float, ...]
    channel_x: float
    channel_y_lo: float
    channel_y_hi: float
    seam: _SourceSeam
    cross_lo: float
    cross_hi: float
    channel_direction: Direction


def _around_stack_geometry(
    f: _InterFacts,
) -> _AroundStackGeometry:
    """Resolve the stack-bypass channel shared by planning and emission.

    The flow-direction run would plough the boxes stacked between this feeder
    and a target further along the same column (a convergence sink folded onto
    a later row, or a junction branch bound past a nearer sibling).  Divert
    through the clear inter-column gap beside the column instead; for a
    downward (TB) feeder::

        (sx, sy)             leave the trailing exit
        (sx, cy_out)         run into the gap past the source row
        (vx, cy_out)         jog out to the clear gap channel
        (vx, cy_entry)       run past every intervening box
        (tx, cy_entry)       jog back over the target in the gap before it
        (tx, ty)             enter the facing port

    An upward (BT) feeder is the same shape reflected across the rows: it
    leaves through its TOP edge, clears the source row's header band, and
    comes back under the target into its BOTTOM entry.

    Each co-travelling line rides the source section's rotation lane, fanned off
    one centreline so the final run lands on the same per-line X as the
    adjacent straight feeders converging on the shared port.  Where distinct
    lines share the entry (:func:`needs_perp_approach_fan`) that shared X is the
    lane plan's crossing (:func:`perp._planned_entry_crossing`) instead of the
    feeder lane, since every feeder sits on one column trunk.
    """
    edge, src, tgt, ctx, graph = f.edge, f.src, f.tgt, f.ctx, f.graph
    sx, sy, tx, ty = f.sx, f.sy, f.tx, f.ty
    src_sec = resolve_section(graph, src)
    tgt_sec = resolve_section(graph, tgt)
    assert src_sec is not None and tgt_sec is not None and f.src_col is not None
    flow_sign = AxisFrame.flow_sign(src_sec.direction)
    flows_down = flow_sign > 0

    _members, line_ids, _edge_by_line = gather_member_edges(graph, edge)

    fans_distinct = needs_perp_approach_fan(graph, edge.target)
    if fans_distinct:
        tx = _planned_entry_crossing(ctx, edge.target, edge.line_id, tgt.x)

    def lane_offset(line_id: str) -> float:
        # Signed so each run's right-hand normal lands it on its own trunk X:
        # that normal points to -x down a TB column and to +x up a BT one.
        # Where distinct lines fan, the per-line channel is baked into ``tx``
        # (each feeder carries one line), so the lane fan is zero.
        if fans_distinct:
            return 0.0
        return -flow_sign * _tb_x_offset(ctx, edge.source, line_id, src_sec.id)

    # The bundle fan lifts the jog's innermost line toward the source box, so
    # seat the corridor a fan width past the clearance that innermost lane owes
    # the trailing edge.  That clearance is the one the row-gap reservation is
    # measured against, and a planned turn axis is frozen against the settlement
    # that would otherwise push the ladder onto it, so it is stated here.  An
    # upward feeder's trailing edge carries its header badge, so it owes the full
    # header band: ``header_corridor_y`` adds a radius the reservation does not
    # hold and, in the top row, relaxes onto the badge.
    fan_width = max(
        (len(line_ids) - 1) * ctx.offset_step,
        *(abs(lane_offset(line_id)) for line_id in line_ids),
    )
    if flows_down:
        cy_out = max(
            header_corridor_y(
                graph,
                src_sec.grid_row,
                below=True,
                base_radius=ctx.curve_radius,
                default=sy,
                col=f.src_col,
            ),
            src_sec.bbox_y + src_sec.bbox_h + inter_row_edge_clearance() + fan_width,
        )
    else:
        cy_out = src_sec.bbox_y - inter_row_header_clearance() - fan_width
    cy_entry = header_corridor_y(
        graph,
        tgt_sec.grid_row,
        below=not flows_down,
        base_radius=ctx.curve_radius,
        default=ty,
    )
    vx = _around_stack_channel_x(f)

    own_offset = lane_offset(edge.line_id)
    if not fans_distinct:
        # The detour rides the source lane, but its final run lands where the
        # entry itself crosses the line.
        landing = _perp_entry_landing_x(ctx, edge, tgt_sec, tgt.x, edge.line_id)
        if landing is not None:
            tx = landing + flow_sign * own_offset
    points = (
        (sx, sy),
        (sx, cy_out),
        (vx, cy_out),
        (vx, cy_entry),
        (tx, cy_entry),
        (tx, ty),
    )

    def leg_direction(leg: int) -> Direction:
        direction = segment_direction(points[leg], points[leg + 1])
        if direction is None:
            from nf_metro.layout.routing.exit_turns import ExitTurnInvariantError

            raise ExitTurnInvariantError(
                f"around-stack detour for {edge!r} collapses leg {leg}: {points}"
            )
        return direction

    run_direction, turn_direction, channel_direction, return_direction = (
        leg_direction(leg) for leg in range(4)
    )
    # Every leg takes its shift from the same right-hand normal
    # (``bundle._right_normal``): a vertical leg shifts in X by the heading's
    # ``-sign`` and a horizontal one in Y by its ``+sign``.
    source_x = sx - run_direction.sign * own_offset
    channel_x = vx - channel_direction.sign * own_offset
    channel_y_start = cy_out + turn_direction.sign * own_offset
    channel_y_end = cy_entry + return_direction.sign * own_offset
    return _AroundStackGeometry(
        points,
        own_offset,
        tuple(lane_offset(line_id) for line_id in line_ids),
        channel_x,
        min(channel_y_start, channel_y_end),
        max(channel_y_start, channel_y_end),
        _SourceSeam(run_direction, turn_direction, sy, channel_y_start),
        min(source_x, channel_x),
        max(source_x, channel_x),
        channel_direction,
    )


@dataclass(frozen=True, slots=True)
class _BottomExitJunctionGeometry:
    """The plain vertical-drop-then-turn seam shared by planning and emission.

    Only describes the shape the bottom-exit junction route draws when
    neither the right-landings fan plan nor the inter-section-crossing detour
    claims the edge -- both draw a different shape this record does not
    state.
    """

    vx: float
    hy: float
    lane_offset: float
    seam: _SourceSeam


def _bottom_exit_junction_exit_port(
    ctx: _RoutingCtx, source_id: str
) -> tuple[str, str]:
    """The (exit port id, its section id) a bottom-exit junction descends from."""
    exit_pid = ctx.bottom_exit_junction_ports[source_id]
    exit_station = ctx.graph.stations.get(exit_pid)
    exit_sec = exit_station.section_id if exit_station else None
    return exit_pid, exit_sec or ""


def _junction_exit_lane_x(
    ctx: _RoutingCtx, exit_pid: str, line_id: str, exit_sec: str | None
) -> float:
    """*line_id*'s X offset at the perpendicular exit feeding a fork junction."""
    if exit_sec in ctx.tb_sections:
        return _tb_x_offset(ctx, exit_pid, line_id, exit_sec)
    return _perp_riser_lateral(ctx, exit_pid, line_id, ctx.graph.ports[exit_pid].side)


def _bottom_exit_junction_geometry(
    edge: Edge,
    src: Station,
    tgt: Station,
    exit_x_offset: Callable[[str], float],
    members: list[_TaperedMember],
    tgt_center: float,
) -> _BottomExitJunctionGeometry:
    """Resolve the plain bottom-exit-junction seam for *edge*.

    ``lane_offset`` is the rigid perpendicular offset *edge* keeps on both
    legs (its own displacement from the bundle's exit mean); projecting it
    through the turn onto the horizontal leg is what makes ``axis_coordinate``
    the row this line actually turns on.
    """
    exit_offs = [exit_x_offset(line_id) for _e, line_id, _s, _t in members]
    vx = src.x + sum(exit_offs) / len(exit_offs)
    hy = tgt.y + tgt_center
    lane_offset = next(s for _e, lid, s, _t in members if lid == edge.line_id)
    turn_direction = segment_direction((vx, hy), (tgt.x, hy))
    run_direction = segment_direction((vx, src.y), (vx, hy))
    assert turn_direction is not None and run_direction is not None
    return _BottomExitJunctionGeometry(
        vx,
        hy,
        lane_offset,
        _SourceSeam(
            run_direction, turn_direction, src.y, hy + lane_offset * turn_direction.sign
        ),
    )


def _bottom_exit_junction_is_right_landings(edge: Edge, ctx: _RoutingCtx) -> bool:
    """Whether a fan plan's right-landings emitter, not the plain L, draws *edge*."""
    query = ctx.graph.fan_plan_query
    if query is None:
        return False
    binding = query.route_emission_for_resolved_edge(resolved_edge_of(edge))
    return (
        binding is not None
        and binding[0].disposition is FanPlanDisposition.PLANNED
        and binding[2].emitter is FanRouteEmitter.BOTTOM_EXIT_RIGHT_LANDINGS
    )


def _bottom_exit_junction_parts(
    f: _InterFacts,
) -> tuple[
    _BottomExitJunctionGeometry,
    list[_TaperedMember],
    list[_TaperedMember],
    Callable[[str], float],
]:
    """Resolve the geometry and members shared by all junction leaves."""
    edge, src, tgt, ctx = f.edge, f.src, f.tgt, f.ctx
    exit_pid, exit_sec = _bottom_exit_junction_exit_port(ctx, edge.source)

    def exit_x_offset(line_id: str) -> float:
        if ctx.station_offsets:
            return _junction_exit_lane_x(ctx, exit_pid, line_id, exit_sec)
        bi, bn = ctx.bundle_info.get((edge.source, edge.target, line_id), (f.i, f.n))
        return l_shape_stagger(bi, bn, Direction.D, ctx.offset_step)

    members, _, tgt_center = gather_tapered_bundle(ctx, edge)
    geometry = _bottom_exit_junction_geometry(
        edge, src, tgt, exit_x_offset, members, tgt_center
    )
    rigid = [(e, line_id, src_off, src_off) for e, line_id, src_off, _tgt in members]
    return geometry, members, rigid, exit_x_offset


def _bottom_exit_junction_route_kind(f: _InterFacts) -> _BottomExitJunctionRoute:
    """Name the bottom-exit-junction geometry production will emit."""
    if _bottom_exit_junction_is_right_landings(f.edge, f.ctx):
        return _BottomExitJunctionRoute.FAN_LANDINGS
    geometry, _members, rigid, _offset = _bottom_exit_junction_parts(f)
    if (
        f.h_segment_crosses_other_section(geometry.vx, f.tgt.x, geometry.hy)
        and _route_bottom_exit_junction_via_gap(f, geometry) is not None
    ):
        return _BottomExitJunctionRoute.VIA_GAP
    if f.v_segment_crosses_other_section(geometry.vx, f.sy, geometry.hy):
        # The leg would run back through the exit's section and no gap leads
        # round it: no junction shape reaches the target.
        return _BottomExitJunctionRoute.NONE
    return _BottomExitJunctionRoute.PLAIN


def _route_bottom_exit_junction_via_gap(
    f: _InterFacts,
    geometry: _BottomExitJunctionGeometry,
) -> RoutedPath | None:
    """Detour a bottom-exit-junction feed whose horizontal leg crosses a box.

    The junction already sits in the inter-row gap below its source section, so
    the bundle drops straight down its exit channel to the header-clear gap Y,
    traverses that gap to the clear inter-column channel just left of the target
    column (above the crossed box, whose row starts below the gap), then drops
    into the target's LEFT entry on the bundle's planned lanes there
    (``geometry.hy``, the entry's mean lane, as the plain L lands)::

        (vx, jy) -> (vx, gy) -> (corner_x, gy) -> (corner_x, hy) -> (tx, hy)

    Returns ``None`` for a target this shape does not cover (a non-LEFT entry,
    or one with no clear inter-column channel to its left), so the caller falls
    back to the plain L.
    """
    edge, src, tgt, ctx = f.edge, f.src, f.tgt, f.ctx
    entry = f.merge_ep or tgt
    tgt_port = ctx.graph.ports.get(entry.id)
    if not _merge_trunk_enters_perpendicular(ctx, edge) and (
        tgt_port is None or tgt_port.side != PortSide.LEFT
    ):
        return None
    ep_col, ep_row = f.section_colrow(entry)
    if ep_col is None or ep_row is None:
        return None
    corner_x = _corridor_descent_x(ctx, ep_col, ep_row, 0.0)
    if corner_x is None:
        return None
    vx, hy = geometry.vx, geometry.hy
    exit_pid, _exit_sec = _bottom_exit_junction_exit_port(ctx, edge.source)
    exit_side, exit_y = ctx.graph.ports[exit_pid].side, ctx.graph.stations[exit_pid].y
    exit_col, exit_row = f.section_colrow(ctx.graph.stations[exit_pid])
    detour: list[tuple[float, float]] = []
    if (hy - src.y) * (src.y - exit_y) < 0 and exit_row is not None:
        # The target lies back across the exit's own row: the traverse runs in
        # the channel on the exit's side of that row, clear of its header badges.
        bottom = exit_side is PortSide.BOTTOM
        gy = (
            header_corridor_y(
                ctx.graph, exit_row, below=True, base_radius=ctx.curve_radius
            )
            if bottom
            else row_top_edge(ctx.graph, exit_row)
            - inter_row_header_clearance()
            - ctx.curve_radius
        )
        # A branch the record sends round the far side drops past the section
        # and hugs the far edges of the sections between it and the target.
        if _recorded_side(ctx.graph, edge) == ("above" if bottom else "below"):
            assert exit_col is not None
            drop_x = _corridor_descent_x(ctx, exit_col + 1, ep_row, 0.0)
            assert drop_x is not None
            far_y = (min if bottom else max)(
                header_corridor_y(
                    ctx.graph,
                    exit_row,
                    below=not bottom,
                    base_radius=ctx.curve_radius,
                    col=c,
                    default=inf if bottom else 0.0,
                )
                for c in range(exit_col + 1, ep_col)
            )
            detour = [(drop_x, gy), (drop_x, far_y)]
    else:
        gy = inter_row_channel_y(
            ctx.graph,
            src,
            tgt,
            src.y,
            tgt.y,
            tgt.y - src.y,
            ctx.curve_radius,
            reserved=ctx.reserved_bands.rows,
        )
    run_y = detour[-1][1] if detour else gy
    tail = [(corner_x, run_y), (corner_x, hy), (tgt.x, hy)]
    route = route_tapered(
        edge,
        gather_tapered_bundle(ctx, edge)[0],
        [(vx, src.y), (vx, gy), *detour, *tail],
        transition_leg=3 + len(detour),
        base_radius=ctx.curve_radius,
    )
    channels = [(corner_x, run_y, hy), *((x, gy, run_y) for x, _y in detour[:1])]
    for x, y0, y1 in channels:
        _declare_channel(route, ctx, x, vertical_direction(y1 - y0))
    return route


def _merge_branch_lead_x(
    src: Station, ctx: _RoutingCtx, src_col: int, edge: Edge
) -> float:
    """Return the riser column a merge feeder *edge* leaving *src* descends in.

    A feeder sharing its source column and line with the merge trunk descends in
    the trunk's own gap channel, so the two same-line descents are one run rather
    than two a few pixels apart.  Otherwise the column sits past the feeder's
    section edge, one offset step further out for every other line at *src*
    that turns the same way and lies inside *edge*'s line by the planned
    offsets, so the branch's corner nests outside theirs at full radius.
    """
    trunk_x = _merge_trunk_descent_x(ctx, edge, src_col)
    if trunk_x is not None:
        return trunk_x
    graph = ctx.graph
    left_edge = col_left_edge(graph, src_col)
    right_edge = col_right_edge(graph, src_col)
    if src.x >= (left_edge + right_edge) / 2:
        sign, x = 1.0, max(right_edge + merge_route_margin(), src.x + ctx.curve_radius)
    else:
        sign, x = -1.0, min(left_edge - merge_route_margin(), src.x - ctx.curve_radius)
    offsets = ctx.station_offsets or {}
    mine = offsets.get((src.id, edge.line_id))
    if mine is None:
        return x
    turn = -1.0 if decided_rise_direction(graph, edge) is Direction.U else 1.0
    inner = {
        other.line_id
        for other in graph.edges_from(src.id)
        if other.line_id != edge.line_id
        and (graph.stations[other.target].y - src.y) * turn > 0
        and (offsets.get((src.id, other.line_id), mine) - mine) * turn > 0
    }
    return x + sign * len(inner) * ctx.offset_step


def _merge_trunk_descent_x(ctx: _RoutingCtx, edge: Edge, src_col: int) -> float | None:
    """The gap channel the merge trunk into *edge*'s target descends in, when
    the trunk leaves the same source column: the channel its bypass drops
    through, or the descent of the loop it wraps under the target with.

    The trunk is read on *edge*'s own line when it carries it, else on the
    first line it does carry: every line of the trunk descends in one channel.
    """
    trunk_source = ctx.merge.trunk_source.get(edge.target)
    if trunk_source is None:
        return None
    trunk_edge = next(
        (
            found
            for line_id in (edge.line_id, *ctx.graph.lines)
            if (found := ctx.edge_by_key.get((trunk_source, edge.target, line_id)))
            is not None
        ),
        None,
    )
    if trunk_edge is None:
        return None
    trunk_src, trunk_tgt = ctx.graph.edge_endpoints(trunk_edge)
    facts = _build_inter_facts(trunk_edge, trunk_src, trunk_tgt, ctx)
    if facts.src_col != src_col or not facts.is_merge_trunk:
        return None
    shape = facts.merge_trunk_shape
    if shape.around_below:
        return _merge_trunk_around_below_geometry(facts, shape).descent_x
    return _bypass_geometry(facts, shape).gap1_x


def _would_route_around_section_below(edge: Edge, ctx: _RoutingCtx) -> bool:
    """Whether *edge* dispatches to the around-section-below route.

    A merge-junction feeder reaches the around-below loop only through the
    merge-entry family, so this reads the family its corridor path holds.
    """
    src, tgt = ctx.graph.edge_endpoints(edge)
    return (
        classify_inter_section_family(edge, src, tgt, ctx)
        is RouteFamilyId.MERGE_ENTRY_AROUND_BELOW
    )


def _has_around_section_sibling(
    edge: Edge, ep_port: Port | None, ctx: _RoutingCtx
) -> bool:
    """Detect whether another edge to the same entry port will route via
    the around-section-below route.

    The around-section route hugs the target section's left edge with its
    V_up channel at ``section_left - base_gap - extra_clearance - delta``.
    When a merge trunk's bypass also lands in the same inter-column gap,
    the two bundles overlap visually.  Trunks that detect a competing
    around-section sibling can pull their V_up away from the target edge
    (see ``trunk_v_up_pull_away`` in :func:`_bypass_geometry`).

    A sibling competes only when its corridor path routes it round the section
    below (:func:`_would_route_around_section_below`).  Merge-branch and trunk
    siblings do not share the channel, so pulling the trunk away for them
    would unbundle it.
    """
    if ep_port is None or ep_port.side != PortSide.LEFT:
        return False
    for other in ctx.graph.edges_to(edge.target):
        if other.source == edge.source:
            continue
        if _would_route_around_section_below(other, ctx):
            return True
    return False


class _MergeTrunkShape(NamedTuple):
    """How a merge trunk reaches the entry port standing behind its junction.

    ``around_below`` marks the loop under the target; every other field is a
    :func:`_bypass_geometry` input for the U-shape drawn otherwise.  Stated
    apart from the builder so the plan naming the trunk's turn and the emission
    drawing it read one description of the shape.
    """

    around_below: bool
    entry_port: Station | None
    effective_tx: float
    effective_ty: float
    force_cross_row: bool
    around_below_channel_y: float | None


def _merge_trunk_lacks_left_channel(f: _InterFacts) -> bool:
    """Whether a merge trunk's LEFT entry port has no clear inter-column
    channel to its left, so the trunk goes around below the target
    (:func:`_merge_trunk_shape`)."""
    assert f.src_col is not None and f.tgt_col is not None
    ep_id = f.ctx.merge.entry_port_for.get(f.edge.target)
    ep = f.graph.stations.get(ep_id) if ep_id else None
    ep_port = f.graph.ports.get(ep_id) if ep_id else None
    if ep is None or ep_port is None or ep_port.side != PortSide.LEFT:
        return False
    ep_col, ep_row = f.section_colrow(ep)
    return (
        ep_col is None
        or ep_row is None
        or _corridor_descent_x(f.ctx, ep_col, ep_row, 0.0) is None
    )


def _merge_trunk_shape(f: _InterFacts) -> _MergeTrunkShape:
    """The shape the trunk carrier draws from its source to the entry port.

    Both X and Y of the entry port override the target coordinates because the
    merge junction is virtual and lives inside the target section at a
    different Y from the actual entry port; without the Y override the bypass
    terminates at the merge junction's Y and leaves a visible "hanging" curve
    disconnected from the entry port.

    A LEFT entry port with no clear inter-column channel to its left (the
    target sits in the leftmost column, fed from its right) has no gap for the
    bypass to rise in on the port's own side; the U-shape's gap2 lands to the
    RIGHT of the box and its final port-approach leg ploughs leftward through
    the target interior.  Such a trunk goes around below the target instead,
    rising on the far (left) side and entering the LEFT port from outside.  The
    around-below traverse runs at the trunk's ``bypass_bottom_y`` channel, the
    same Y the branch feeders drop onto, so the converging lines overlay as one
    stroke.

    When the trunk and entry are in the same grid row but separated by
    intervening row-mates, the standard above-row bypass channel sits in the
    inter-row gap that also holds the target row's section titles.
    ``force_cross_row`` runs the channel BELOW all sections in the column
    range instead, mirroring the around-section-below route and avoiding
    overlap with the title text.

    When a sibling edge to the same merge junction routes via
    the around-section-below route, both routes would place their V_up
    channels in the inter-column gap just left of the target section,
    producing overlapping bundles in the same x range: :func:`_bypass_geometry`
    pulls the trunk's V_up channel further from the target edge (towards the
    previous column) so the two bundles occupy distinct columns within the gap.
    """
    edge, tgt, ctx = f.edge, f.tgt, f.ctx
    assert f.src_col is not None and f.tgt_col is not None
    ep_id = ctx.merge.entry_port_for.get(edge.target)
    ep = ctx.graph.stations.get(ep_id) if ep_id else None
    effective_tx = ep.x if ep else tgt.x
    effective_ty = ep.y if ep else tgt.y

    if corridor_path(ctx.graph, edge).family is RouteFamilyId.MERGE_TRUNK_AROUND_BELOW:
        return _MergeTrunkShape(
            True,
            ep,
            effective_tx,
            effective_ty,
            False,
            ctx.merge.trunk_by.get(edge.target),
        )
    return _merge_trunk_u_shape(f)


def _merge_trunk_u_shape(f: _InterFacts) -> _MergeTrunkShape:
    """The U-shaped trunk's reading of :func:`_merge_trunk_shape`."""
    edge, tgt, ctx = f.edge, f.tgt, f.ctx
    assert f.src_col is not None and f.tgt_col is not None
    ep_id = ctx.merge.entry_port_for.get(edge.target)
    ep = ctx.graph.stations.get(ep_id) if ep_id else None
    return _MergeTrunkShape(
        False,
        ep,
        ep.x if ep else tgt.x,
        ep.y if ep else tgt.y,
        merge_trunk_force_cross_row(
            ctx.graph,
            f.src_col,
            f.tgt_col,
            f.src_row,
            f.tgt_row,
        ),
        None,
    )


def _route_merge_trunk(
    f: _InterFacts, shape: _MergeTrunkShape | None = None
) -> RoutedPath:
    """Full U-shape bypass for the trunk carrier, ending at the entry port."""
    shape = shape or f.merge_trunk_shape
    assert not shape.around_below
    if _merge_trunk_enters_perpendicular(f.ctx, f.edge):
        assert shape.entry_port is not None
        stair = _route_perpendicular_entry_stair(
            f.edge, f.src, shape.entry_port, f.n, f.ctx
        )
        assert stair is not None
        return stair
    return _route_bypass(f, _bypass_geometry(f, shape))


def _merge_trunk_enters_perpendicular(ctx: _RoutingCtx, edge: Edge) -> bool:
    """Whether merge trunk *edge* lands on a TOP/BOTTOM entry port, so takes
    the port's feeders' staircase along the gap on the port's side (a U-shaped
    bypass would reach the port from beyond the section and run back)."""
    port = ctx.graph.ports.get(ctx.merge.entry_port_for.get(edge.target, ""))
    return port is not None and port.side in (PortSide.TOP, PortSide.BOTTOM)


def _merge_trunk_around_below_geometry(
    f: _InterFacts, shape: _MergeTrunkShape
) -> _EntryWrapGeometry:
    """Resolve the around-below seam shared by trunk planning and emission."""
    assert shape.around_below and shape.entry_port is not None
    geometry = _around_section_below_geometry(
        f.ctx,
        f.edge,
        f.src,
        shape.entry_port,
        f.i,
        f.n,
        shape.around_below_channel_y,
    )
    sibling_flanks: list[float] = []
    for sibling in f.ctx.graph.edges_from(f.edge.source):
        if sibling.target == f.edge.target or sibling.line_id != f.edge.line_id:
            continue
        trunk_source = f.ctx.merge.trunk_source.get(sibling.target)
        trunk_edge = f.ctx.edge_by_key.get(
            (trunk_source or "", sibling.target, sibling.line_id)
        )
        if trunk_edge is None:
            continue
        trunk_src, trunk_tgt = f.ctx.graph.edge_endpoints(trunk_edge)
        trunk_facts = _build_inter_facts(trunk_edge, trunk_src, trunk_tgt, f.ctx)
        trunk_shape = trunk_facts.merge_trunk_shape
        if trunk_shape.around_below:
            continue
        trunk_route = _route_merge_trunk(trunk_facts, trunk_shape)
        flank_xs = tuple(
            start[0]
            for start, end in zip(trunk_route.points, trunk_route.points[1:])
            if abs(start[0] - end[0]) <= COORD_TOLERANCE
            and abs(start[1] - end[1]) > COORD_TOLERANCE
        )
        if flank_xs:
            target_x = f.ctx.graph.stations[sibling.target].x
            sibling_flanks.append(min(flank_xs, key=lambda x: abs(x - target_x)))
    descent_x = _merge_trunk_rise_on_feeder(f, geometry, shape.entry_port)
    if not sibling_flanks and descent_x == geometry.descent_x:
        return geometry
    corner_x = max(
        geometry.corner_x,
        max(sibling_flanks, default=-inf)
        + cotravelling_lane_clearance(
            same_line=True,
            counter_running=True,
            curve_radius=f.ctx.curve_radius,
        ),
    )
    return _entry_wrap_record(
        f.ctx,
        f.edge,
        f.src,
        pos_n=geometry.pos_n,
        delta=geometry.delta,
        corner_x=corner_x,
        channel_y=geometry.channel_y,
        descent_x=descent_x,
    )


def _merge_trunk_rise_on_feeder(
    f: _InterFacts, geometry: _EntryWrapGeometry, entry: Station
) -> float:
    """Centreline column of the trunk's rise into *entry*.

    A branch feeder of the same merge whose descent stands within a radius of
    the trunk's rise converges on the trunk's corner.  The feeder's column is
    fixed by its own exit turn, so the trunk rises on it and the two lines read
    as one stroke.
    """
    ctx = f.ctx
    shift = geometry.delta * right_normal_axis_sign(
        vertical_direction(entry.y - geometry.channel_y)
    )
    drawn = geometry.descent_x - shift
    for feeder in ctx.graph.edges_to(f.edge.target):
        source = ctx.graph.stations[feeder.source]
        column = f.section_colrow(source)[0]
        key = (feeder.source, feeder.target, feeder.line_id)
        if feeder.line_id != f.edge.line_id or key not in ctx.merge.branch_edges:
            continue
        assert column is not None
        lead_x = _merge_branch_lead_x(source, ctx, column, feeder)
        lead_x += _get_offset(ctx, feeder.target, feeder.line_id)
        if abs(drawn - lead_x) < ctx.curve_radius:
            return lead_x + shift
    return geometry.descent_x


def _bottom_row_climb_corridor_clear(
    graph: MetroGraph,
    src_row: int,
    tgt_row: int,
    src_col: int,
    tgt_col: int,
    *,
    max_content_row: int | None = None,
) -> bool:
    """Whether a bottommost-row source can climb to a higher-row target by
    running along its own row level instead of diving below it.

    True when the source sits in the bottommost content row, the target is in a
    higher row, and no same-row section occupies the columns the rightward run
    would cross.  In that case the intervening sections that classified the edge
    as a bypass are all in higher rows (above a run at the source's Y), so the
    canyon below the source row is clear and the dive is gratuitous.

    *max_content_row* lets a per-edge caller pass a single
    ``max_grid_row_with_content`` result rather than recomputing it each edge.
    """
    if max_content_row is None:
        max_content_row = max_grid_row_with_content(graph)
    if tgt_row >= src_row or src_row != max_content_row:
        return False
    return not _has_intervening_sections(graph, src_col, tgt_col, src_row)


def _is_row_level_bottom_row_climb(
    graph: MetroGraph,
    edge: Edge,
    src_row: int | None,
    tgt_row: int | None,
    src_col: int | None,
    tgt_col: int | None,
    *,
    max_content_row: int | None = None,
) -> bool:
    """Whether *edge* is a bottommost-row branch climbing to a higher-row entry
    port along a clear row-level corridor.

    True only when the edge lands on a real section entry port -- a merge/fan
    junction target collects feeders onto a shared trunk below the row instead --
    and :func:`_bottom_row_climb_corridor_clear` holds.  Such a branch keeps its
    traverse at the source's own Y rather than diving below it; bypass emission,
    the fan bypass band, and the row-level climb guards must all agree on which
    edges qualify, so they share this predicate.

    *max_content_row* is threaded through to
    :func:`_bottom_row_climb_corridor_clear` so a per-edge caller can reuse one
    ``max_grid_row_with_content`` result.

    A connector the lane plan leaves its exit's band on the far side
    (:attr:`~nf_metro.layout.lane_plan.LanePlan.far_sides`) does not run at
    the source's own Y.
    """
    if src_row is None or tgt_row is None or src_col is None or tgt_col is None:
        return False
    tgt_port = graph.ports.get(edge.target)
    if tgt_port is None or not tgt_port.is_entry:
        return False
    if _leaves_on_far_side(graph, edge):
        return False
    src_port = graph.ports.get(edge.source)
    exit_faces_away = (
        src_port is not None
        and src_port.side in (PortSide.LEFT, PortSide.RIGHT)
        and tgt_col != src_col
        and (src_port.side is PortSide.LEFT) == (tgt_col > src_col)
    )
    exit_port = _source_exit_port(graph, graph.stations[edge.source])
    exit_drops_out = exit_port is not None and exit_port.side is PortSide.BOTTOM
    if exit_faces_away or exit_drops_out:
        # A run at the source's own Y would lead back across the source box.
        return False
    return _bottom_row_climb_corridor_clear(
        graph, src_row, tgt_row, src_col, tgt_col, max_content_row=max_content_row
    )


@dataclass(frozen=True, slots=True)
class _BypassGeometry:
    """The U-shaped bypass centreline plus the source seam it opens on."""

    centreline: tuple[tuple[float, float], ...]
    sigma1: float
    sigma2: float
    src_bundle_offsets: tuple[float, ...]
    tgt_bundle_offsets: tuple[float, ...]
    gap1_x: float
    gap2_x: float
    gap1_vertical: Direction
    gap2_vertical: Direction
    g1_j: int
    g1_n: int
    g2_j: int
    g2_n: int
    seam: _SourceSeam


def _bypass_geometry(
    f: _InterFacts,
    shape: _MergeTrunkShape | None = None,
) -> _BypassGeometry:
    """The U-shaped bypass centreline of *f*'s decided path: see
    :func:`_bypass_geometry_at`."""
    return _bypass_geometry_at(f, shape, decided_level(f.graph, f.edge))


def _bypass_trunk_base_y(
    f: _InterFacts, shape: _MergeTrunkShape | None
) -> tuple[float, bool]:
    """The bypass trunk's Y below the sections in its column range, before
    any per-line nesting, and whether the hop crosses rows."""
    force_cross_row = shape is not None and shape.force_cross_row
    cross_row = force_cross_row or (
        f.src_row is not None and f.tgt_row is not None and f.src_row != f.tgt_row
    )
    assert f.src_col is not None and f.tgt_col is not None
    base_y = bypass_bottom_y(
        f.graph,
        f.src_col,
        f.tgt_col,
        bypass_clearance(),
        src_row=f.src_row,
        cross_row=cross_row,
        tgt_row=f.tgt_row,
        reserved=f.ctx.reserved_bands.rows,
    )
    return base_y, cross_row


def _bypass_runs_on_own_track(f: _InterFacts, shape: _MergeTrunkShape | None) -> bool:
    """Whether the U-shaped hop runs its trunk on the source's own track
    rather than in the channel below the row.

    Across rows: a bottommost-row source climbing to a higher-row target whose
    row level is clear (:func:`_is_row_level_bottom_row_climb`).  Within a row:
    a source standing below its channel whose own level threads clear to a
    section entry port; a junction target collects its feeders on a shared
    trunk below the row instead.
    """
    edge, src = f.edge, f.src
    base_y, cross_row = _bypass_trunk_base_y(f, shape)
    assert f.src_col is not None and f.tgt_col is not None
    if cross_row:
        return _is_row_level_bottom_row_climb(
            f.graph, edge, f.src_row, f.tgt_row, f.src_col, f.tgt_col
        )
    effective_tx = (
        shape.effective_tx
        if shape is not None and shape.effective_tx is not None
        else f.tgt.x
    )
    tgt_entry = f.graph.ports.get(edge.target)
    return (
        f.src_row is not None
        and f.tgt_row is not None
        and f.src_row == f.tgt_row
        and tgt_entry is not None
        and tgt_entry.is_entry
        and base_y < src.y - COORD_TOLERANCE
        and not f.h_segment_crosses_other_section(
            src.x,
            effective_tx,
            src.y,
            f.endpoint_section_ids,
            margin=bypass_clearance(),
        )
    )


class _BypassTrunk(NamedTuple):
    """A U-shaped hop's trunk: its Y before the per-line ``nest_offset``,
    whether the hop crosses rows, and the Y its source leg leaves on."""

    base_y: float
    nest_offset: float
    cross_row: bool
    src_leg_y: float


def _bypass_trunk_y(
    f: _InterFacts, shape: _MergeTrunkShape | None, *, own_track: bool
) -> _BypassTrunk:
    """The trunk a U-shaped hop runs on, on its source's own track or off it."""
    edge, src, ctx = f.edge, f.src, f.ctx
    sy = src.y
    ekey = (edge.source, edge.target, edge.line_id)
    _g1_j, _g1_n, g2_j, _g2_n = ctx.bypass_gap_idx.get(ekey, (0, 1, 0, 1))
    fan = ctx.junction_fan_info.get(ekey)

    # Per-line trunk Y keeps lines visually separate on the horizontal.
    if fan is not None:
        nest_offset = g2_j * ctx.offset_step
    else:
        nest_offset = max(f.i, g2_j) * ctx.offset_step
    base_y, cross_row = _bypass_trunk_base_y(f, shape)

    src_off = _get_offset(ctx, edge.source, edge.line_id)
    if own_track:
        # Keep the run on the line's in-section track (its per-line offset), not
        # the bare port-marker row, so it leaves the exit corner straight rather
        # than stepping off by ``src_off``. The source offsets already separate
        # co-travelling lines, so the below-row traverse's nest separation would
        # double up here.
        base_y = sy + src_off
        nest_offset = 0.0

    # A bypass branch of a junction fan traverses the fan's one shared below-row
    # band (the deepest sibling's ``bypass_bottom_y``), so its trunk coincides
    # with its bypass siblings' by construction.  Only ever lowers a shallower
    # branch onto the shared band -- never lifts one above a section it must
    # clear -- nor moves a trunk level with or above its source.  A feed into a merge
    # junction is excluded: its convergence shares the merge's own ``trunk_by``
    # drop level, which a fan band would desync it from.
    if (
        fan is not None
        and base_y > sy + COORD_TOLERANCE
        and edge.target not in ctx.merge.junctions
    ):
        corridor = ctx.fan_corridors.get(edge.source)
        if (
            corridor is not None
            and corridor.bypass_band_y is not None
            and corridor.bypass_band_y >= base_y - COORD_TOLERANCE
        ):
            base_y = corridor.bypass_band_y

    # The step off the source leg down onto the trunk is two formed corners
    # with a vertical run between them, so it needs a full radius of runway at
    # each end.  A trunk that steps down off the leg by less than that, or that
    # runs below the source port yet a wide lane offset leaves level with the
    # leg or above it, is deepened to exactly ``2 * curve_radius`` below the
    # leg: the shallowest step the corners can be drawn at without the bundle
    # builder halving their radius.  Only the source-track cases run on the leg.
    src_leg_y = sy + src_off
    step_runway = 2 * ctx.curve_radius
    step = base_y + nest_offset - src_leg_y
    if (
        not own_track
        and step < step_runway - COORD_TOLERANCE
        and (step > COORD_TOLERANCE or base_y > sy + COORD_TOLERANCE)
    ):
        base_y = src_leg_y + step_runway - nest_offset
    return _BypassTrunk(base_y, nest_offset, cross_row, src_leg_y)


def _bypass_level(
    f: _InterFacts, shape: _MergeTrunkShape | None = None
) -> CorridorLevel | None:
    """The level a U-shaped hop leaves its source on against its trunk: its
    own track, a rise to a trunk above it (a tall source beside a taller
    channel floor), else the descent.

    A hop from a section ending above its target's row runs its trunk below
    that section, so it descends, wherever a junction hanging off the
    section's bottom exit stands in the gap the trunk runs in."""
    if _bypass_runs_on_own_track(f, shape):
        return CorridorLevel.OWN_TRACK
    source = resolve_section(f.graph, f.src)
    if (
        source is not None
        and f.src_row is not None
        and f.tgt_row is not None
        and f.src_row < f.tgt_row
        and source.bbox_y + source.bbox_h <= row_top_edge(f.graph, f.tgt_row)
    ):
        return None
    trunk = _bypass_trunk_y(f, shape, own_track=False)
    if vertical_direction(trunk.base_y - f.src.y) is Direction.U:
        return CorridorLevel.RISE
    return None


def _bypass_geometry_at(
    f: _InterFacts,
    shape: _MergeTrunkShape | None,
    level: CorridorLevel | None,
) -> _BypassGeometry:
    """Resolve the U-shaped bypass centreline around intervening sections.

    *shape* is the merge trunk's reading of the same U, which overrides the
    target coordinates for gap2 placement (the merge junction is virtual and
    sits at a different Y inside the section from the entry port the trunk
    actually reaches), asks ``bypass_bottom_y`` to route below ALL sections in
    the column range whatever rows the endpoints are in, and can pull gap2_x
    into the half of the inter-column gap AWAY from the target's edge so it
    does not overlap a sibling around-section route hugging that edge.  The
    pull-away is only honoured while it keeps gap2_x at least
    SECTION_ROUTE_CLEARANCE from the neighbouring section; otherwise the
    standard placement is used (the bundles will overlap, but the alternative
    is to put gap2_x INSIDE the neighbouring section bbox, which is worse).
    """
    edge, src, tgt, ctx = f.edge, f.src, f.tgt, f.ctx
    src_row = f.src_row
    assert f.src_col is not None and f.tgt_col is not None
    src_col, tgt_col = f.src_col, f.tgt_col
    effective_entry_side = f.effective_entry_side
    effective_tx = shape.effective_tx if shape is not None else None
    effective_ty = shape.effective_ty if shape is not None else None
    trunk_v_up_pull_away = (
        shape is not None
        and shape.entry_port is not None
        and _has_around_section_sibling(
            edge, ctx.graph.ports.get(shape.entry_port.id), ctx
        )
    )
    sx, sy = src.x, src.y
    tx, ty = tgt.x, tgt.y
    if effective_tx is None:
        effective_tx = tx
    if effective_ty is not None:
        ty = effective_ty
    dx = tx - sx
    horizontal = horizontal_direction(dx)
    graph = ctx.graph
    src_sec = resolve_section(graph, src, prefer_upstream=False)
    tgt_sec = resolve_section(graph, tgt, prefer_upstream=False)
    src_sec_id = src_sec.id if src_sec is not None else None
    tgt_sec_id = tgt_sec.id if tgt_sec is not None else None

    ekey = (edge.source, edge.target, edge.line_id)
    g1_j, g1_n, g2_j, g2_n = ctx.bypass_gap_idx.get(ekey, (0, 1, 0, 1))

    fan = ctx.junction_fan_info.get(ekey)
    on_leg = level is CorridorLevel.OWN_TRACK
    base_y, nest_offset, cross_row, src_leg_y = _bypass_trunk_y(
        f, shape, own_track=on_leg
    )
    tgt_row = f.tgt_row

    # Gap1 goes from source Y to trunk Y; gap2 from trunk Y to target Y.
    # Normally gap1 goes down and gap2 goes up; a source below its trunk (the
    # bottom of a tall section bypassing a shorter neighbour) rises to it.
    if level is CorridorLevel.RISE:
        gap1_vertical = Direction.U
    elif on_leg:
        gap1_vertical = vertical_direction(base_y - sy)
    else:
        gap1_vertical = Direction.D
    gap2_vertical = vertical_direction(ty - base_y)

    # Per-line lateral deltas at each gap's vertical channel; the centreline +
    # build_tapered_bundle below derive every corner radius from the geometry.
    delta1, delta2 = bypass_stagger(
        g1_j,
        g1_n,
        g2_j,
        g2_n,
        horizontal=horizontal,
        offset_step=ctx.offset_step,
        gap1_vertical=gap1_vertical,
        gap2_vertical=gap2_vertical,
    )
    by = base_y + nest_offset

    # Gap-channel centres and per-line positions: each leg centred in its
    # (row-aware) gap via _gap_channel_base.
    half_g1 = (g1_n - 1) * ctx.offset_step / 2
    half_g2 = (g2_n - 1) * ctx.offset_step / 2

    # A fan branch running straight on along its own track never turns through
    # the fan's shared corner, so it takes no slot stagger there.
    fan_delta = 0.0
    if fan is not None and abs(by - src_leg_y) > COORD_TOLERANCE:
        fan_delta = l_shape_stagger(*fan, gap1_vertical, ctx.offset_step)

    if horizontal is Direction.R:
        if fan is not None:
            fan_mid_x = _fan_corner_x(ctx, src, fan[1], horizontal, facts=f)
            off1 = fan_delta
            gap1_x = fan_mid_x + fan_delta
        else:
            gap1_base = _gap_channel_base(
                graph,
                src_col,
                src_row,
                g1_n,
                ctx.offset_step,
                anchor_section_id=src_sec_id,
                anchor_side=PortSide.RIGHT,
                split_face=_gap1_split_face(f, horizontal),
            )
            gap1_limit = sx + ctx.curve_radius
            if gap1_base - (g1_n - 1) * ctx.offset_step < gap1_limit:
                gap1_mid = gap1_limit + half_g1
            else:
                gap1_mid = gap1_base - half_g1
            off1 = delta1
            gap1_x = gap1_mid + delta1
    else:
        if fan is not None:
            # Wrap-style routes whose source-side curve is on the RIGHT
            # regardless of dx (left-entry wrap, around-section-below) are
            # dispatched through their own handlers, not here.
            fan_mid_x = _fan_corner_x(ctx, src, fan[1], horizontal, facts=f)
            off1 = fan_delta
            gap1_x = fan_mid_x + fan_delta
        else:
            gap1_base = _gap_channel_base(
                graph,
                src_col - 1,
                src_row,
                g1_n,
                ctx.offset_step,
                anchor_section_id=src_sec_id,
                anchor_side=PortSide.LEFT,
                split_face=_gap1_split_face(f, horizontal),
            )
            gap1_limit = sx - ctx.curve_radius
            if gap1_base + (g1_n - 1) * ctx.offset_step > gap1_limit:
                gap1_mid = gap1_limit - half_g1
            else:
                gap1_mid = gap1_base + half_g1
            off1 = delta1
            gap1_x = gap1_mid + delta1

    # gap2 descends on the entry's outward side: a LEFT entry is reached in the
    # gap left of the target, a RIGHT entry in the gap right of it, whichever way
    # the U travelled to get there.  A merge junction stands in front of a real
    # entry port, so it descends on that port's side too -- its own x sits inside
    # the target box, where a same-travel-direction descent would land the port
    # approach crossing the interior.  A source facing the wrong side of a plain
    # LEFT/RIGHT port is diverted to the wrap handlers before the U, so a direct
    # port's outward side matches the travel direction by construction here.
    gap2_left = effective_entry_side is PortSide.LEFT

    if gap2_left:
        gap2_base = _gap_channel_base(
            graph,
            tgt_col - 1,
            tgt_row,
            g2_n,
            ctx.offset_step,
            anchor_section_id=tgt_sec_id,
            anchor_side=PortSide.LEFT,
        )
        gap2_limit = effective_tx - ctx.curve_radius
        if gap2_base + (g2_n - 1) * ctx.offset_step > gap2_limit:
            gap2_mid = gap2_limit - half_g2
        else:
            gap2_mid = gap2_base + half_g2
        if trunk_v_up_pull_away:
            # Two bundles share the gap between (tgt_col - 1) and tgt_col:
            # this bypass (gap2) bundle on the LEFT, paired with an
            # around-section bundle on the RIGHT (placed by
            # the around-section-below route), positioned symmetrically via
            # symmetric_bundle_midpoint.  When the gap is too narrow to
            # fit both bundles with clearance, fall back to the standard
            # (single-bundle) placement; overlap is the lesser evil
            # compared to a route entering the neighbouring section's bbox.
            gap_left, gap_right = column_gap_edges(
                graph, tgt_col - 1, tgt_col, row=tgt_row
            )
            this_width = bundle_width(g2_n, ctx.offset_step)
            # The around-route bundle's line count equals the merge
            # trunk's effective line count, which today matches g2_n
            # (one around-route line per fan_in line).  Use g2_n as a
            # conservative width estimate.
            around_width = this_width
            pulled_mid_candidate = symmetric_bundle_midpoint(
                gap_left,
                gap_right,
                [this_width, around_width],
                bundle_index=0,
            )
            # Sanity: only honour the symmetric placement when both
            # bundles can fit with at least A clearance from each edge
            # and B inter-bundle separation.  Otherwise the gap was
            # never widened (e.g. layout disabled or pull-away
            # triggered without _enforce_min_column_gaps participating),
            # so fall back to the standard placement.
            this_xmin = pulled_mid_candidate - this_width / 2
            around_mid = symmetric_bundle_midpoint(
                gap_left,
                gap_right,
                [this_width, around_width],
                bundle_index=1,
            )
            around_xmax = around_mid + around_width / 2
            if (
                this_xmin - gap_left >= SECTION_ROUTE_CLEARANCE
                and gap_right - around_xmax >= SECTION_ROUTE_CLEARANCE
            ):
                gap2_mid = pulled_mid_candidate
    else:
        gap2_base = _gap_channel_base(
            graph,
            tgt_col,
            tgt_row,
            g2_n,
            ctx.offset_step,
            anchor_section_id=tgt_sec_id,
            anchor_side=PortSide.RIGHT,
        )
        gap2_limit = effective_tx + ctx.curve_radius
        if gap2_base - (g2_n - 1) * ctx.offset_step < gap2_limit:
            gap2_mid = gap2_limit + half_g2
        else:
            gap2_mid = gap2_base - half_g2
    gap2_x = gap2_mid + delta2

    # When the descent crosses other grid rows, the source/target-row gap
    # channel can still pierce an oversized section stacked in a crossed row
    # (its bbox extends into the gap).  Nudge each vertical leg clear of any
    # box its Y-span pierces, bounded to the inter-column gap so the channel
    # stays in clear space.
    exclude = {sid for sid in (src.section_id, tgt.section_id) if sid is not None}
    if cross_row:
        if horizontal is Direction.R:
            g1_lo, g1_hi = column_gap_edges(graph, src_col, src_col + 1)
        else:
            g1_lo, g1_hi = column_gap_edges(graph, src_col - 1, src_col)
        if gap2_left:
            g2_lo, g2_hi = column_gap_edges(graph, tgt_col - 1, tgt_col)
        else:
            g2_lo, g2_hi = column_gap_edges(graph, tgt_col, tgt_col + 1)
        gap1_x = _clear_channel_x_in_band(
            graph, gap1_x, sy, by, SECTION_ROUTE_CLEARANCE, exclude, g1_lo, g1_hi
        )
        gap2_x = _clear_channel_x_in_band(
            graph, gap2_x, by, ty, SECTION_ROUTE_CLEARANCE, exclude, g2_lo, g2_hi
        )
        # When the source is a junction sitting at/beyond its source
        # section's right edge and the route runs leftward, the gap1
        # lead-in at the source Y would plough back across the source box
        # to reach a left-side descent channel.  Drop the descent on the
        # RIGHT of the source instead (straight down out of the junction),
        # so the long leftward traverse happens below the row at ``by``.
        if horizontal is Direction.L:
            src_sec = resolve_section(graph, src)
            if src_sec is not None and src_sec.bbox_w > 0:
                src_right = src_sec.bbox_x + src_sec.bbox_w
                if sx >= src_right - COORD_TOLERANCE and gap1_x < src_right:
                    gap1_x = max(
                        sx + ctx.curve_radius, src_right + SECTION_ROUTE_CLEARANCE
                    )
                    gap1_x = _clear_channel_x_in_band(
                        graph,
                        gap1_x,
                        sy,
                        by,
                        SECTION_ROUTE_CLEARANCE,
                        exclude,
                        bound_left=gap1_x,
                    )
    else:
        # Same-row bypass past an intervening section whose box is wider than
        # its grid cell: a channel placed from the grid columns can land inside
        # that box where a neighbour cell sits empty.  Push gap1 toward the
        # source end of the route and gap2 toward the target end, so the long
        # below-row traverse, not the descent, passes the box.  The current leg
        # X seeds the bound that pins each push.
        if horizontal is Direction.L:
            g1_left, g1_right, g2_left, g2_right = gap1_x, None, None, gap2_x
        else:
            g1_left, g1_right, g2_left, g2_right = None, gap1_x, gap2_x, None
        gap1_x = _clear_channel_x_in_band(
            graph, gap1_x, sy, by, SECTION_ROUTE_CLEARANCE, exclude, g1_left, g1_right
        )
        gap2_x = _clear_channel_x_in_band(
            graph, gap2_x, by, ty, SECTION_ROUTE_CLEARANCE, exclude, g2_left, g2_right
        )

    # Describe the U as a centreline through the two gap channels plus a
    # per-line offset on each, and let build_tapered_bundle derive every
    # corner concentrically.  The source-side legs (source lead-in, gap1
    # descent, the below-row traverse) fan by gap1's offset; the target-side
    # legs (gap2 rise, port approach) fan by gap2's, so the bundle tapers when
    # the two gaps carry different line counts and is rigid when they match.
    #
    # The two gaps' channel centres are recovered by subtracting each line's
    # lateral offset.  The vertical legs' perpendicular offsets (sigma1,
    # sigma2) are signed so the descent/rise lands at ``gap*_x``; the
    # horizontal legs would also pick up that offset as a Y shift, so the
    # centreline's horizontal Ys pre-subtract it, leaving each port at its
    # station offset and the traverse at ``by``.  Each horizontal leg's normal
    # follows its own travel direction: the source lead-in, the below-row
    # traverse, and the port approach can each run either way (a leftward
    # bypass out of a right-edge junction leads in rightward), so a single
    # direction would mis-sign the compensation.
    tgt_off = _get_offset(ctx, edge.target, edge.line_id)
    gap1_mid = gap1_x - off1
    gap2_mid = gap2_x - delta2
    n0y = 1.0 if gap1_mid >= sx else -1.0
    n2y = 1.0 if gap2_mid >= gap1_mid else -1.0
    n4y = 1.0 if effective_tx >= gap2_mid else -1.0
    n1x = -1.0 if gap1_vertical is Direction.D else 1.0
    n3x = 1.0 if gap2_vertical is Direction.U else -1.0
    sigma1 = off1 * n1x
    sigma2 = delta2 * n3x
    src_y = src_leg_y - sigma1 * n0y
    by_y = by - sigma1 * n2y
    tgt_y = ty + tgt_off - sigma2 * n4y
    centerline = [
        (sx, src_y),
        (gap1_mid, src_y),
        (gap1_mid, by_y),
        (gap2_mid, by_y),
        (gap2_mid, tgt_y),
        (effective_tx, tgt_y),
    ]

    # Declare each gap's CHANNEL bundle so the builder anchors its corners on
    # the innermost line that actually co-travels the descent/rise -- the
    # ``g*_n`` lines sharing the channel, not the wider junction fan that only
    # shares the lead-in pivot.  A line that peels off and descends alone
    # (``g1_n == 1``) then turns at the floor with a single-line radius rather
    # than the fan's wide sweep.  Each fan is built relative to this line at its
    # own ``g*_j`` rank, so the member is always included whatever the lead-in
    # position placed its offset at.
    def channel_fan(member_off: float, rank: int, n: int, sign: float) -> list[float]:
        return [member_off + (rank - i) * ctx.offset_step * sign for i in range(n)]

    src_anchor = channel_fan(sigma1, g1_j, g1_n, n1x)
    # Gap-slot ranks follow channel travel, while the target rise's right-hand
    # normal points against that ordering.
    tgt_anchor = channel_fan(sigma2, g2_j, g2_n, -n3x)
    # The member's own lead-in and descent, not the centreline's: the emitted
    # leg leaves the source at its station lateral and drops in the channel
    # ``gap1_x`` names, which is where its opening corner stands.
    emitted_source_y = src_leg_y
    return _BypassGeometry(
        tuple(centerline),
        sigma1,
        sigma2,
        tuple(src_anchor),
        tuple(tgt_anchor),
        gap1_x,
        gap2_x,
        gap1_vertical,
        gap2_vertical,
        g1_j,
        g1_n,
        g2_j,
        g2_n,
        _SourceSeam(
            segment_direction((sx, emitted_source_y), (gap1_x, emitted_source_y)),
            segment_direction((gap1_x, emitted_source_y), (gap1_x, by)),
            sx,
            gap1_x,
        ),
    )


# The U-bypass leaves its source on the lead-in and turns down on the segment
# after it, which is the rank the reservation ledger and the opening-turn read.
BYPASS_DESCENT_RANK = 1


@dataclass
class _DescentMemo:
    """Resolved U-bypass readings, held for as long as they can be re-read.

    One reading is a full classify-and-place of the member's own shape, and the
    seating questions ask for every co-traveller's reading once per
    co-traveller, from the planner and again from the emitter. The reading
    depends on active plan queries and the routes constructed so far, so the
    memo is dropped when any of that state moves.
    """

    ctx: _RoutingCtx
    exit_turns: object
    convergences: object
    built_route_count: int
    by_edge: dict[EdgeKey, _BypassGeometry | None]

    def is_current_for(self, ctx: _RoutingCtx) -> bool:
        return (
            self.ctx is ctx
            and self.exit_turns is ctx.exit_turns
            and self.convergences is ctx.convergences
            and self.built_route_count == len(ctx.built_routes)
        )


_DESCENT_MEMO: _DescentMemo | None = None


def u_bypass_descent_geometry(edge: Edge, ctx: _RoutingCtx) -> _BypassGeometry | None:
    """The U-shaped bypass *edge*'s own handler builds, when it draws one."""
    global _DESCENT_MEMO
    memo = _DESCENT_MEMO
    if memo is None or not memo.is_current_for(ctx):
        memo = _DESCENT_MEMO = _DescentMemo(
            ctx,
            ctx.exit_turns,
            ctx.convergences,
            len(ctx.built_routes),
            {},
        )
    key = (edge.source, edge.target, edge.line_id)
    if key not in memo.by_edge:
        memo.by_edge[key] = _resolve_u_bypass_descent_geometry(edge, ctx)
    return memo.by_edge[key]


def _resolve_u_bypass_descent_geometry(
    edge: Edge, ctx: _RoutingCtx
) -> _BypassGeometry | None:
    """The U-shaped bypass *edge*'s own handler builds, when it draws one.

    Two families open on that U: the bypass family, and a merge trunk drawing
    it to the entry port standing behind its junction instead of to the
    junction itself.  They share the gap-1 channel a bundle is seated in, so
    one reading of the shape has to serve both -- and it has to be the reading
    the classified family's own reading gives, since a member claimed by an earlier
    rule claims draws no U at all.

    ``None`` where the member draws something else.
    """
    src, tgt = ctx.graph.edge_endpoints(edge)
    facts = _build_inter_facts(edge, src, tgt, ctx)
    if facts.src_col is None or facts.tgt_col is None:
        return None
    family = classify_inter_section_family(edge, src, tgt, ctx)
    if family is RouteFamilyId.MERGE_TRUNK:
        shape = _merge_trunk_shape(facts)
        if shape.around_below:
            return None
        return _bypass_geometry(facts, shape)
    if family is not RouteFamilyId.BYPASS_FAMILY:
        return None
    return _bypass_geometry(facts)


def _bypass_descent_lanes(
    edge: Edge, ctx: _RoutingCtx
) -> list[tuple[EdgeKey, float]] | None:
    """Every co-travelling descent the reservation seats with this one.

    The seating pass translates a claimed group as a whole, so the group -- not
    the member -- names the column any one of its members lands on.  A member
    with no claim contributes no bound, which is how the first routing pass
    reads: it is the pass that publishes the ledger, so it has none to consult.

    ``None`` where a co-traveller does not resolve to a U-bypass descent at all:
    the group is then not this bundle, and no member's column follows from the
    bundle's own claims.
    """
    lanes: list[tuple[EdgeKey, float]] = []
    for member in ctx.graph.edges_from(edge.source):
        if member.target != edge.target:
            continue
        descent = u_bypass_descent_geometry(member, ctx)
        if descent is None:
            return None
        lanes.append(((member.source, member.target, member.line_id), descent.gap1_x))
    return lanes or None


class SeatedDescent(NamedTuple):
    """A U-bypass descent's seated column with its place in the seating group."""

    column: float
    rank: int
    width: int


def seated_bypass_descent(
    edge: Edge, geometry: _BypassGeometry, ctx: _RoutingCtx
) -> SeatedDescent | None:
    """This descent's seated column with its rank and width in the bundle.

    The handler places the descent from the grid edges it has to hand, and the
    member-geometry freeze then translates the whole claimed bundle into its
    reserved band.  Reading the same displacement here is what lets the emitted
    turn and the plan that names it stand on one column; ``None`` where the
    bundle's own claims do not name it.
    """
    lanes = _bypass_descent_lanes(edge, ctx)
    if lanes is None:
        return None
    columns = sorted({column for _key, column in lanes})
    travel = seat_bundle_in_claimed_bands(
        ctx.reserved_bands, lanes, rank=BYPASS_DESCENT_RANK
    )
    return SeatedDescent(
        geometry.gap1_x + travel, columns.index(geometry.gap1_x), len(columns)
    )


def _seat_bypass_descent(
    route: RoutedPath, edge: Edge, geometry: _BypassGeometry, ctx: _RoutingCtx
) -> None:
    """Stack the built descent at its rank in the gap-1 bundle.

    The bundle's own rank is what makes the two corners flanking the descent
    concentric with their siblings', and the reserved band is where the freeze
    will seat it: a planned member has no later pass to discover either, since
    the plan owns the segment from the moment it is bound.  A member with no
    plan keeps the gap-edge derivation.
    """
    if ctx.exit_turns is None:
        return
    membership = ctx.exit_turns.membership_for_edge(edge)
    if (
        membership is None
        or membership.plan.disposition is not ExitTurnDisposition.PLANNED
    ):
        return
    seated = seated_bypass_descent(edge, geometry, ctx)
    if seated is None:
        return
    start, end = route.points[BYPASS_DESCENT_RANK : BYPASS_DESCENT_RANK + 2]
    if abs(start[0] - end[0]) > COORD_TOLERANCE:
        return
    _restack_channel(
        _VChannel(
            route,
            BYPASS_DESCENT_RANK,
            start[0],
            min(start[1], end[1]),
            max(start[1], end[1]),
            end[1] > start[1],
        ),
        seated.column,
        seated.rank,
        seated.width,
        ctx.offset_step,
        ctx.curve_radius,
    )


def _route_bypass(f: _InterFacts, geometry: _BypassGeometry) -> RoutedPath:
    """Build the U-shaped bypass its resolved geometry describes."""
    edge, ctx = f.edge, f.ctx
    route = route_tapered_anchored(
        (edge, edge.line_id, geometry.sigma1, geometry.sigma2),
        list(geometry.centreline),
        transition_leg=3,
        base_radius=ctx.curve_radius,
        src_bundle_offsets=list(geometry.src_bundle_offsets),
        tgt_bundle_offsets=list(geometry.tgt_bundle_offsets),
        normalize_exempt=False,
    )
    _declare_channel(
        route,
        ctx,
        geometry.gap1_x,
        geometry.gap1_vertical,
        geometry.g1_j,
        geometry.g1_n,
    )
    if route is not None:
        _seat_bypass_descent(route, edge, geometry, ctx)
    _declare_channel(
        route,
        ctx,
        geometry.gap2_x,
        geometry.gap2_vertical,
        geometry.g2_j,
        geometry.g2_n,
    )
    # The two gap columns can resolve onto one leg when the U's mid jog runs the
    # same way as a gap channel, which leaves the other leg holding a gap it
    # never declared.
    _declare_placed_channels(route, ctx, geometry.g2_j, geometry.g2_n)
    return route


def _declare_trunk(route: RoutedPath | None, ctx: _RoutingCtx) -> None:
    """Declare the inter-row gap an inter-section route's horizontal trunk runs in.

    Called once per inter-section route from :func:`_route_inter_section`; a
    no-op for routes with no interior horizontal trunk.  Read from the built
    geometry like :func:`_declare_channel`: the trunk leg's actual Y names its
    gap via :func:`inter_row_gap_upper_row`.  A deep dive that clears every row
    falls in no gap and declares ``gap_upper_row=None``.
    """
    if route is None:
        return
    trunk = next(iter(iter_horizontal_trunks(route)), None)
    if trunk is None:
        return
    _k, seg = trunk
    route.declare_trunk_slot(gap_upper_row=inter_row_gap_upper_row(ctx.graph, seg.y))


def _declare_channel(
    route: RoutedPath | None,
    ctx: _RoutingCtx,
    x: float,
    direction: Direction,
    slot_index: int = 0,
    n_slots: int = 1,
) -> None:
    """Declare the gap channel a handler just placed at *x* on *route*.

    The handler knows the channel's final X, so the gap it occupies is named by
    :func:`gap_lo_for_x` from the leg's ACTUAL geometry on the built route (the
    segment travelling *direction* nearest *x* -- a per-line offset or clearance
    nudge can carry it into the adjacent gap).  ``slot_index`` / ``n_slots`` are
    the line's rank among the siblings the handler sees.  A channel that lands
    outside every inter-column gap (hugging a section edge) declares nothing.
    """
    if route is None:
        return
    down = direction is Direction.D
    best = None
    best_d = None
    for _k, sx, y_lo, y_hi, seg_down in iter_vertical_segments(route):
        if seg_down is not down:
            continue
        d = abs(sx - x)
        if best_d is None or d < best_d:
            best_d, best = d, (sx, y_lo, y_hi)
    if best is None:
        return
    match = gap_lo_for_x(ctx.graph, best[0], best[1], best[2])
    if match is None:
        return
    lo, matched_row = match
    route.declare_gap_slot(
        lo_col=lo,
        hi_col=lo + 1,
        row=matched_row,
        direction=direction,
        slot_index=slot_index,
        n_slots=n_slots,
    )


def _declare_placed_channels(
    route: RoutedPath | None,
    ctx: _RoutingCtx,
    slot_index: int = 0,
    n_slots: int = 1,
) -> None:
    """Declare every inter-column gap the built route's vertical legs occupy.

    :func:`_declare_channel` names the one leg a handler can point at by X and
    intended direction.  A handler that emits a whole frozen frame in one go has
    no such single leg: which of its legs land in a gap, and which way each
    runs, are properties of the geometry it just built.  Reading them back leg
    by leg is what lets that frame state its occupancy the way every other
    handler does.  A leg outside every gap declares nothing, and a gap
    already declared for this direction is not declared twice, since one slot
    stands for the whole column -- including a slot a targeted
    :func:`_declare_channel` already put there, so the two can be combined to
    name the legs a handler points at and sweep up whatever else it built.
    """
    if route is None:
        return
    declared: set[tuple[int, int | None, Direction]] = {
        (slot.gap_lo_col, slot.row, slot.direction) for slot in route.gap_slots
    }
    for (x0, y0), (x1, y1) in zip(route.points, route.points[1:]):
        if abs(x1 - x0) > COORD_TOLERANCE or abs(y1 - y0) <= COORD_TOLERANCE:
            continue
        x, y_lo, y_hi = x0, min(y0, y1), max(y0, y1)
        match = gap_lo_for_x(ctx.graph, x, y_lo, y_hi)
        if match is None:
            continue
        lo, matched_row = match
        direction = Direction.D if y1 > y0 else Direction.U
        if (lo, matched_row, direction) in declared:
            continue
        declared.add((lo, matched_row, direction))
        route.declare_gap_slot(
            lo_col=lo,
            hi_col=lo + 1,
            row=matched_row,
            direction=direction,
            slot_index=slot_index,
            n_slots=n_slots,
        )


def _route_tapered_l_shape_or_fan(
    edge: Edge, src: Station, ep: Station, n: int, ctx: _RoutingCtx
) -> RoutedPath | None:
    """An L-shape onto *ep* whose channel its merge or convergence plan
    places rather than the record: a merge entry's onto its entry port, a
    convergence member's onto its target."""
    fan = ctx.junction_fan_info.get((edge.source, edge.target, edge.line_id))
    if fan is None:
        return _route_tapered_l_shape(edge, src, ep, n, ctx)
    return _route_l_shape_fan(edge, src, ep, fan, ctx)


def _route_l_shape(
    edge: Edge, src: Station, tgt: Station, i: int, n: int, ctx: _RoutingCtx
) -> RoutedPath | None:
    """Standard L-shape inter-section route with concentric arcs."""
    if not drawn_on_record(ctx, (edge.source, edge.target, edge.line_id)):
        raise SeamError(
            f"{(edge.source, edge.target, edge.line_id)}: an L-shape turns but "
            "its record states one run"
        )
    return _route_on_record(edge, src, tgt, ctx)


def _l_shape_mid_x(
    edge: Edge, src: Station, tgt: Station, n: int, ctx: _RoutingCtx
) -> float:
    """The vertical channel X the plain L-shape would use for this edge.

    Read by callers that need to know where that channel lands before
    committing to the L-shape at all.
    """
    sx, sy = src.x, src.y
    tx, ty = tgt.x, tgt.y
    dx = tx - sx

    max_r = outer_lane_radius(n, ctx.curve_radius, ctx.offset_step)
    mid_x = inter_column_channel_x(
        ctx.graph,
        src,
        tgt,
        sx,
        dx,
        max_r,
        ctx.offset_step,
        ctx.reserved_bands.columns,
    )
    half_width = bundle_width(n, ctx.offset_step) / 2
    return clear_channel_of_section_edge(
        ctx.graph,
        mid_x,
        half_width,
        min(sy, ty),
        max(sy, ty),
        endpoint_port_xs(ctx.graph, edge),
        target_x=tx,
    )


def _route_on_record(
    edge: Edge, src: Station, tgt: Station, ctx: _RoutingCtx
) -> RoutedPath | None:
    """*edge*'s route on its record's runs (:func:`seated_route`).  A run
    shorter than its two corners between pinned laterals is an offset the
    record states, drawn as the tapered builders draw a short channel leg:
    the base radius fits it.  A short run with a free neighbour keeps the
    full radius; the draw-time seat check rejects it."""
    mine = seated_route(ctx, edge, src, tgt)
    key = (edge.source, edge.target, edge.line_id)
    runs = record_runs(ctx, key)
    route = route_seated(
        ctx,
        edge,
        src,
        tgt,
        base_radius=record_corner_base(ctx, edge, src, tgt),
        min_radius=COORD_TOLERANCE,
        normalize_exempt=loops_round_box(runs),
    )
    if route is None:
        return None
    query = ctx.graph.fan_plan_query
    binding = (
        query.route_emission_for_resolved_edge(resolved_edge_of(edge))
        if query is not None
        else None
    )
    if binding is not None:
        route.fan_plan_id = binding[0].id
        route.fan_route_emitter = binding[2].emitter.value
    _file_record_landing_room(ctx, edge, src, tgt, runs, mine)
    for i, (run, seat) in enumerate(zip(runs, run_seats(ctx, key), strict=True)):
        if run.axis != "x" or seat is None:
            continue
        gap = _record_gap(ctx, run)
        if gap is not None:
            route.declare_gap_slot(
                lo_col=gap[0],
                hi_col=gap[0] + 1,
                row=gap[1],
                direction=vertical_direction(run.sign),
                slot_index=0,
                n_slots=1,
                segment=i,
            )
    return route


def _file_record_landing_room(
    ctx: _RoutingCtx,
    edge: Edge,
    src: Station,
    tgt: Station,
    runs: Sequence[RunLegs],
    mine: SeatedRoute,
) -> None:
    """File the room a merge feeder's record owes its landing run: the last
    run, level on the merge's side entry port, from the riser before it to
    the port (:func:`merge_landing_room`)."""
    port_id = ctx.merge.entry_port_for.get(edge.target)
    if port_id is None or runs[-1].stop or len(runs) < 2 or mine.axes[-1] != "y":
        return
    ep = ctx.graph.stations[port_id]
    lo_x, hi_x = sorted((mine.laterals[-2], ep.x))
    endpoints = frozenset(section_ids_of_stations(ctx.graph, src, tgt))
    for requirement in merge_landing_room(ctx.graph, ep, lo_x, hi_x, endpoints):
        if requirement not in ctx.boundary_clearance_requirements:
            ctx.boundary_clearance_requirements.append(requirement)


def _record_gap(ctx: _RoutingCtx, run: RunLegs) -> tuple[int, int] | None:
    """The ``(lower index, band)`` of the gap between adjacent grid columns
    (rows) *run* holds, from its record: the gap its lateral position names,
    in the topmost (leftmost) band where a section bounds its strip.  A run
    level with a column (row), between packed mates, or outside the outermost
    ones holds none."""
    from nf_metro.layout.corridor_membership import grid_of

    across, along = ("col", "row") if run.axis == "x" else ("row", "col")
    indices = grid_of(ctx.graph).indices
    for leg in sorted(run.legs, key=lambda leg: min(leg.span)):
        if leg.key is None or not (leg.key.low or leg.key.high):
            continue
        band = min(leg.span)
        position = run.lateral
        if position[0] == "split":
            _, first, rest, lo, hi = position
            position = first if lo <= band <= hi else rest
        if position[0] != "gap" or not 0 < position[1] < len(indices[across]):
            continue
        low, high = indices[across][position[1] - 1 : position[1] + 1]
        if high == low + 1:
            return low, indices[along][band]
    return None


def _route_tapered_l_shape(
    edge: Edge,
    src: Station,
    tgt: Station,
    n: int,
    ctx: _RoutingCtx,
    mid_x: float | None = None,
) -> RoutedPath | None:
    """L-shape on a planner-placed channel: centreline + tapering fan.

    One H -> V -> H centreline.  The source fan (an exit port / merge junction)
    and the target entry trunk can have different spreads, so the bundle tapers
    (each line lands on its own offset at both ends).  A vertical leg shorter
    than its two corners shrinks the base radius to fit.

    *mid_x* pins the vertical channel; when omitted it falls to the
    gap-centred default (:func:`_l_shape_mid_x`).
    """
    sy, ty = src.y, tgt.y
    if mid_x is None:
        mid_x = _l_shape_mid_x(edge, src, tgt, n, ctx)

    route = route_hvh_tapered(
        ctx,
        edge,
        src,
        tgt,
        mid_x,
        base_radius=ctx.curve_radius,
        min_radius=COORD_TOLERANCE,
        fit_segment=True,
    )
    _declare_channel(route, ctx, mid_x, vertical_direction(ty - sy))
    return route


def _route_l_shape_fan(
    edge: Edge,
    src: Station,
    tgt: Station,
    fan: tuple[int, int],
    ctx: _RoutingCtx,
) -> RoutedPath:
    """L-shape whose first corner is shared with bypass siblings.

    The source-side curve is shared with bypass siblings that pivot through the
    same channel but continue past instead of turning, so the channel is placed
    and fanned on the combined junction fan-out (``fan``), like the entry-wrap
    handlers.  A short horizontal lead-in lets the upstream exit -> junction
    segment curve into the descent::

        (lead_x, sy) -> (vx, sy) -> (vx, ty) -> (tx, ty)

    This is the bundle's centreline; the lone member sits ``delta`` off it and
    its fan-mates sit at their own ranks against the same centreline, so
    :func:`build_concentric_bundle` derives every corner radius from the turn
    geometry and the bundle cannot flip or pinch.
    """
    sy = src.y
    tx, ty = tgt.x, tgt.y
    geometry = _l_shape_fan_source_turn(edge, src, tgt, fan, ctx)
    ui, un = fan
    delta = l_shape_stagger(ui, un, geometry.turn_direction, ctx.offset_step)
    src_off = _get_offset(ctx, edge.source, edge.line_id)
    tgt_off = _get_offset(ctx, edge.target, edge.line_id)
    lift = delta * right_normal_axis_sign(geometry.run_direction)
    centerline = [
        (geometry.launch_x, sy + src_off + lift),
        (geometry.axis_x, sy + src_off + lift),
        (geometry.axis_x, ty + tgt_off + lift),
        (tx, ty + tgt_off + lift),
    ]
    route = route_along(
        edge,
        [(edge, edge.line_id, -delta)],
        centerline,
        base_radius=ctx.curve_radius,
        bundle_offsets=fan_corner_offsets(ctx, edge, un, centerline[1:3]),
        normalize_exempt=False,
    )
    assert route is not None  # the lone member is always in its own bundle
    _declare_channel(
        route,
        ctx,
        geometry.axis_x,
        geometry.turn_direction,
        ui,
        un,
    )
    return route


@dataclass(frozen=True, slots=True)
class _LShapeFanSourceTurn:
    """Source-side geometry shared by L-shape planning and emission."""

    launch_x: float
    axis_x: float
    run_direction: Direction
    turn_direction: Direction


def _l_shape_fan_source_turn(
    edge: Edge,
    src: Station,
    tgt: Station,
    fan: tuple[int, int],
    ctx: _RoutingCtx,
) -> _LShapeFanSourceTurn:
    """Resolve the fixed launch and turn column of a junction-fan L-shape."""
    sx, sy = src.x, src.y
    tx, ty = tgt.x, tgt.y
    run_direction = horizontal_direction(tx - sx)
    turn_direction = vertical_direction(ty - sy)
    _rank, size = fan
    half_width = (size - 1) * ctx.offset_step / 2
    if turns_at_fan_corner(ctx.graph, edge, run_direction):
        axis_x = _fan_corner_x(ctx, src, size, run_direction)
    else:
        axis_x = sx + run_direction.sign * (ctx.curve_radius + half_width)
    axis_x = clear_channel_of_section_edge(
        ctx.graph,
        axis_x,
        half_width,
        min(sy, ty),
        max(sy, ty),
        endpoint_port_xs(ctx.graph, edge),
        target_x=tx,
    )
    lead_length = ctx.curve_radius + 2 * half_width
    launch_x = axis_x - run_direction.sign * lead_length
    launch_x = min(launch_x, sx) if run_direction is Direction.R else max(launch_x, sx)
    # The lead-in overlaps the same lines' upstream tail, but never past the
    # exit port onto the section the fan leaves: a fan wider than its
    # junction's margin from the wall would otherwise launch inside the box.
    exit_port = _source_exit_port(ctx.graph, src)
    if exit_port is not None and _port_run_direction(exit_port) is run_direction:
        launch_x = (
            max(launch_x, exit_port.x)
            if run_direction is Direction.R
            else min(launch_x, exit_port.x)
        )
    return _LShapeFanSourceTurn(
        launch_x,
        axis_x,
        run_direction,
        turn_direction,
    )


def _source_exit_port(graph: MetroGraph, src: Station) -> Port | None:
    """The exit port a route leaves its source section through, if any.

    *src* itself when it is an exit port, else the one feeding the junction
    *src* (directly or through a chain of junctions); ``None`` otherwise.
    """
    seen: set[str] = set()
    cur: str | None = src.id
    while cur is not None and cur not in seen:
        seen.add(cur)
        port = graph.ports.get(cur)
        if port is not None and not port.is_entry:
            return port
        if cur in graph.junctions:
            cur = next(
                (e.source for e in graph.edges if e.target == cur),
                None,
            )
            continue
        return None
    return None


def _port_run_direction(port: Port) -> Direction | None:
    """Horizontal direction a LEFT/RIGHT port faces; ``None`` for TOP/BOTTOM."""
    if port.side == PortSide.RIGHT:
        return Direction.R
    if port.side == PortSide.LEFT:
        return Direction.L
    return None


def _source_exit_side(graph: MetroGraph, src: Station) -> Direction | None:
    """Horizontal side a route leaves its source section from, if any.

    Returns ``Direction.L`` / ``Direction.R`` when the source is a left/right
    exit port, or a junction fed (directly or transitively) by one; ``None``
    when the source has no horizontal exit side (e.g. a TOP/BOTTOM port).
    """
    port = _source_exit_port(graph, src)
    return None if port is None else _port_run_direction(port)


@dataclass(frozen=True, slots=True)
class _PerpExitGeometry:
    points: tuple[tuple[float, float], ...]
    member_offset: float
    bundle_offsets: tuple[float, ...]
    target_offsets: tuple[float, ...] | None
    member_target_offset: float | None
    transition_leg: int | None
    aligned_drop: bool
    seam: _SourceSeam
    cross_lo: float
    cross_hi: float


def _perp_exit_record(
    points: tuple[tuple[float, float], ...],
    member_offset: float,
    bundle_offsets: tuple[float, ...],
    target_offsets: tuple[float, ...] | None,
    transition_leg: int | None,
    *,
    aligned_drop: bool,
    member_target_offset: float | None = None,
) -> _PerpExitGeometry:
    """Complete a perpendicular-exit record from its centreline.

    The route leaves the port along its first leg and, where the centreline
    turns, runs the second leg across at ``axis_coordinate``.  A centreline
    whose turn leg has collapsed to a point states no turn: the emitted member
    is one straight vertical.
    """
    run_direction = segment_direction(points[0], points[1])
    assert run_direction is not None
    turn_direction = (
        segment_direction(points[1], points[2]) if len(points) >= 4 else None
    )
    if len(points) < 4:
        cross_lo = cross_hi = points[0][0]
    else:
        # The turn leg is horizontal, so each of its ends takes its X shift from
        # the vertical leg that meets it there (``bundle._right_normal``).
        second_run = segment_direction(points[2], points[3])
        assert second_run is not None
        cross_lo, cross_hi = sorted(
            (
                points[1][0] - member_offset * run_direction.sign,
                points[2][0] - member_offset * second_run.sign,
            )
        )
    return _PerpExitGeometry(
        points,
        member_offset,
        bundle_offsets,
        target_offsets,
        member_target_offset,
        transition_leg,
        aligned_drop,
        _SourceSeam(
            run_direction,
            turn_direction,
            None if aligned_drop else points[0][1],
            None
            if turn_direction is None
            else points[1][1] + member_offset * turn_direction.sign,
        ),
        cross_lo,
        cross_hi,
    )


def _perp_exit_drops_aligned(f: _InterFacts) -> bool:
    """Whether a perpendicular exit drops straight into a column-aligned TB/BT
    trunk, or into the fork junction standing on its own column."""
    tgt_port = f.tgt_port
    return f.ctx.bottom_exit_junction_ports.get(f.edge.target) == f.edge.source or (
        tgt_port is not None
        and tgt_port.is_entry
        and tgt_port.side in (PortSide.TOP, PortSide.BOTTOM)
        and f.tgt.section_id in f.ctx.tb_sections
        and f.src_col == f.tgt_col
    )


def _perp_exit_geometry(f: _InterFacts) -> _PerpExitGeometry | None:
    """Resolve the source seam shared by perpendicular-exit planning and emission.

    A TOP/BOTTOM exit on a horizontal-flow section either drops straight into a
    column-aligned TB/BT trunk (``aligned_drop``) or goes up and over the source
    section (:func:`_perp_exit_over_geometry`).  Returns ``None`` when *src* is
    not such an exit.
    """
    edge, src, tgt, ctx = f.edge, f.src, f.tgt, f.ctx
    src_port = f.src_port
    if (
        src_port is None
        or src_port.is_entry
        or src_port.side not in (PortSide.TOP, PortSide.BOTTOM)
        or src.section_id in ctx.tb_sections
    ):
        return None
    fork_junction = ctx.bottom_exit_junction_ports.get(edge.target) == edge.source
    if corridor_path(f.graph, edge).shape is not CorridorShape.ALIGNED_DROP:
        return _perp_exit_over_geometry(edge, src, tgt, ctx)
    # The exit and the trunk below it share an X (``_align_drop_target_trunk``),
    # so the leg is one straight segment.  Each line drops at the target trunk's
    # per-line X offset, keeping a co-travelling bundle parallel down to the
    # port and on into the trunk, merging only at the first station inside it.
    # A fork junction stands on the exit's own column, so the leg keeps the
    # exit's lanes, the lanes the junction's branches leave on.
    drop_x = (
        src.x + _junction_exit_lane_x(ctx, edge.source, edge.line_id, src.section_id)
        if fork_junction
        else tgt.x + _tb_x_offset(ctx, edge.target, edge.line_id, tgt.section_id)
    )
    return _perp_exit_record(
        ((drop_x, src.y), (drop_x, tgt.y)),
        0.0,
        (),
        None,
        None,
        aligned_drop=True,
    )


def _perp_exit_over_corridor(
    edge: Edge, src: Station, ctx: _RoutingCtx
) -> tuple[list[str], dict[str, float], float]:
    """The lines a perpendicular exit lifts over its section together, each
    one's source-side lateral, and the corridor Y they rise into."""
    graph = ctx.graph
    sx, sy = src.x, src.y
    src_sec = resolve_section(graph, src)
    base = ctx.curve_radius
    is_top = graph.ports[edge.source].side == PortSide.TOP
    row = src_sec.grid_row if src_sec is not None else None

    # The co-travelling bundle: every line leaving this perpendicular exit for
    # the same target rises into the corridor together.  Each contributes its
    # source-side lateral so the builder anchors every corner on the bundle's
    # innermost-of-turn line.
    _member_edges, line_ids, _edge_by_line = gather_member_edges(graph, edge)

    def source_lateral(line_id: str) -> float:
        """The centreline's source-side perpendicular offset for *line_id*.

        The line leaves where the exit's own lane accessor seats it
        (:func:`~nf_metro.layout.routing.perp.node_lane`); the right-hand
        normal on the centreline's vertical legs points the other way on a
        BOTTOM leave, so it is negated there.
        """
        lane = node_lane(ctx, edge.source, line_id, "x")
        assert lane is not None
        return lane - sx if is_top else sx - lane

    src_offs = {lid: source_lateral(lid) for lid in line_ids}

    # Corridor Y: the header band is the clearance the lane nearest the section
    # owes its edge, and the bundle stacks from the centreline toward that edge,
    # so the whole ladder seats one bundle depth further out.  A run settled
    # after the fact would be pushed here anyway; a planned turn axis is frozen
    # against that settlement and so has to state it.
    toward_content = 1.0 if is_top else -1.0
    bundle_depth = max(
        (offset * toward_content for offset in src_offs.values()), default=0.0
    )
    cy_base = (
        header_corridor_y(graph, row, below=not is_top, base_radius=base, default=sy)
        if row is not None
        else sy - base
        if is_top
        else sy + base
    ) - toward_content * max(bundle_depth, 0.0)
    return line_ids, src_offs, cy_base


_PERP_EXIT_OVER_SHAPES = frozenset(
    {CorridorShape.ENTRY_SIDE_CROSSING, CorridorShape.STRAIGHT_IN}
)


def _is_perp_entry_port(port: Port) -> bool:
    return port.is_entry and port.side in (PortSide.TOP, PortSide.BOTTOM)


def _perp_exit_over_shape(
    edge: Edge, src: Station, tgt: Station, ctx: _RoutingCtx
) -> CorridorShape | None:
    """Whether a perpendicular exit going up and over into a TOP/BOTTOM entry
    crosses to the entry-side corridor, where its own corridor lies beyond the
    target's far edge from the port; ``None`` for a side entry."""
    tgt_port = ctx.graph.ports.get(edge.target)
    if tgt_port is None or not _is_perp_entry_port(tgt_port):
        return None
    _line_ids, _src_offs, cy_base = _perp_exit_over_corridor(edge, src, ctx)
    if (cy_base > tgt.y) if tgt_port.side == PortSide.TOP else (cy_base < tgt.y):
        return CorridorShape.ENTRY_SIDE_CROSSING
    return CorridorShape.STRAIGHT_IN


def _perp_exit_over_geometry(
    edge: Edge, src: Station, tgt: Station, ctx: _RoutingCtx
) -> _PerpExitGeometry:
    """Resolve the up-and-over centreline a perpendicular exit leaves on.

    ``member_offset`` is *edge*'s own lateral on the centreline's vertical legs;
    ``cross_lo``/``cross_hi`` bound the X the emitted turn leg spans once that
    lateral is applied.  See :func:`_route_perp_exit_over` for the shape.
    """
    graph = ctx.graph
    sx, sy = src.x, src.y
    tx, ty = tgt.x, tgt.y
    tgt_port = graph.ports.get(edge.target)
    src_sec = resolve_section(graph, src)
    tgt_sec = resolve_section(graph, tgt)
    base = ctx.curve_radius
    is_top = graph.ports[edge.source].side == PortSide.TOP
    row = src_sec.grid_row if src_sec is not None else None
    line_ids, src_offs, cy_base = _perp_exit_over_corridor(edge, src, ctx)

    def inter_col_gap_x() -> float:
        """X of the gap between the source and target columns."""
        src_col = src_sec.grid_col if src_sec is not None else 0
        tgt_col = tgt_sec.grid_col if tgt_sec is not None else src_col
        return centre_inter_column_channel(
            graph, src_col, tgt_col, row, reserved=ctx.reserved_bands.columns
        )

    perp_entry = tgt_port is not None and _is_perp_entry_port(tgt_port)
    if not perp_entry:
        # Side entry: descend in the inter-column gap to the consumer's row and
        # turn straight in, holding each line on the target section's per-line Y
        # so the bundle stays stacked into the station marker rather than
        # collapsing onto the entry-port Y (which would hide all but one line).
        gap_x = inter_col_gap_x()
        centreline: tuple[tuple[float, float], ...] = (
            (sx, sy),
            (sx, cy_base),
            (gap_x, cy_base),
            (gap_x, ty),
            (tx, ty),
        )
        assert tgt_sec is not None and src_sec is not None
        centreline, land = _perp_exit_outward_loop(
            ctx, edge, src_sec, tgt_sec, src_offs, centreline
        )
        return _perp_exit_record(
            centreline,
            src_offs[edge.line_id],
            tuple(src_offs[lid] for lid in line_ids),
            tuple(land * _get_offset(ctx, edge.target, lid) for lid in line_ids),
            3,
            aligned_drop=False,
            member_target_offset=land * _get_offset(ctx, edge.target, edge.line_id),
        )

    assert tgt_port is not None
    entry_above = tgt_port.side == PortSide.TOP
    if (
        decided_shape(graph, edge, _PERP_EXIT_OVER_SHAPES)
        is CorridorShape.ENTRY_SIDE_CROSSING
    ):
        # The exit-side corridor sits on the far side of the target from its
        # entry port, so a straight descent on the trunk X would run up through
        # the target's stations.  Cross to the inter-column gap, switch to the
        # entry-side corridor outside the target box, then turn the final
        # perpendicular leg in from the port's own side.
        gap_x = inter_col_gap_x()
        # The exit-side down-leg drops at the exit X and runs across only to the
        # inter-column gap, so it need clear just the source column's sections,
        # not the row's deepest section in a far column (which would loop the leg
        # to the canvas bottom around a box it never passes under).
        cy_down = (
            header_corridor_y(
                graph,
                row,
                below=not is_top,
                base_radius=base,
                default=sy,
                col=src_sec.grid_col if src_sec is not None else None,
            )
            if row is not None
            else cy_base
        )
        cy_entry = (
            header_corridor_y(
                graph,
                tgt_sec.grid_row,
                below=not entry_above,
                base_radius=base,
                default=ty,
            )
            if tgt_sec is not None
            else (ty - base if entry_above else ty + base)
        )
        points: tuple[tuple[float, float], ...] = (
            (sx, sy),
            (sx, cy_down),
            (gap_x, cy_down),
            (gap_x, cy_entry),
            (tx, cy_entry),
            (tx, ty),
        )
    else:
        # Perpendicular entry: descend straight on the target trunk's per-line X
        # and stop there.  The matching entry drop continues from that same X, so
        # ending the corridor short of the port centre keeps the two legs one
        # continuous line instead of jogging onto the port marker.
        points = ((sx, sy), (sx, cy_base), (tx, cy_base), (tx, ty))
    landing = _perp_exit_landing_offsets(ctx, edge, tgt_sec, line_ids, src_offs)
    return _perp_exit_record(
        points,
        src_offs[edge.line_id],
        tuple(src_offs[lid] for lid in line_ids),
        None if landing is None else tuple(landing[lid] for lid in line_ids),
        None if landing is None else len(points) - 2,
        aligned_drop=False,
        member_target_offset=None if landing is None else landing[edge.line_id],
    )


def _perp_exit_outward_loop(
    ctx: _RoutingCtx,
    edge: Edge,
    src_sec: Section,
    tgt_sec: Section,
    src_offs: Mapping[str, float],
    points: tuple[tuple[float, float], ...],
) -> tuple[tuple[tuple[float, float], ...], float]:
    """The centreline and landing sign of a perpendicular exit into a side
    port facing away from the gap *points* descends in.

    The loop runs in the band beyond the row on the side the exit faces, comes
    down outside the target's far edge and turns in on the port's planned
    lanes, never crossing the target.  A port facing the gap keeps *points*.
    """
    graph, port_id = ctx.graph, edge.target
    outward = 1.0 if graph.ports[port_id].side is PortSide.RIGHT else -1.0
    (sx, sy), (tx, ty) = points[0], points[-1]
    if (tx - points[2][0]) * outward <= 0:
        return points, 1.0
    is_top = graph.ports[edge.source].side is PortSide.TOP
    band = (
        _gap_above_channel_y(ctx, tgt_sec.grid_row)
        if is_top
        else bypass_bottom_y(
            graph,
            src_sec.grid_col,
            tgt_sec.grid_col,
            bypass_clearance(),
            src_row=tgt_sec.grid_row,
        )
    )
    inner = _outward_loop_inner_lanes(ctx, port_id, {edge.line_id}, is_top)
    outer = (
        len(_looping_lanes(ctx, port_id))
        - 1
        - _outward_loop_inner_lanes(
            ctx, port_id, {edge.line_id}, is_top, lanes_only=True
        )
    )
    edge_x = tgt_sec.bbox_x + (tgt_sec.bbox_w if outward > 0 else 0.0)
    descent_x = edge_x + outward * (
        max(ctx.curve_radius + ctx.offset_step, SECTION_ROUTE_CLEARANCE)
        + ctx.offset_step * inner
    )
    run_y = band + (1.0 if is_top else -1.0) * ctx.offset_step * outer
    lateral = src_offs[edge.line_id]
    turn = (descent_x, run_y)
    cy = run_y - right_normal_axis_sign(_leg_direction((sx, run_y), turn)) * lateral
    cx = (
        descent_x
        - right_normal_axis_sign(_leg_direction(turn, (descent_x, ty))) * lateral
    )
    return ((sx, sy), (sx, cy), (cx, cy), (cx, ty), (tx, ty)), -outward


def _looping_lanes(ctx: _RoutingCtx, port_id: str) -> dict[str, float]:
    """Lanes at side port *port_id* of the lines fed from behind it, which
    must loop round the port's section to land."""
    graph = ctx.graph
    side = graph.ports[port_id].side if port_id in graph.ports else None
    if side not in (PortSide.LEFT, PortSide.RIGHT):
        return {}
    outward = 1.0 if side is PortSide.RIGHT else -1.0
    return {
        e.line_id: _get_offset(ctx, port_id, e.line_id)
        for e in graph.edges_to(port_id)
        if (graph.stations[e.source].x - graph.stations[port_id].x) * outward < 0
    }


def _outward_loop_inner_lanes(
    ctx: _RoutingCtx,
    port_id: str,
    lines: AbstractSet[str],
    from_above: bool,
    lanes_only: bool = False,
) -> float:
    """Looping lanes of other lines at *port_id* nested inside the loop that
    lands *lines* there from above (or below): the loop descends one lane
    outside each of them, every loop into the port sharing one base.  A line
    holds one lane in a gap, so its leg leaving through the gap the other way
    rides its loop's lane, and the loop steps a counter-running clearance past
    that lane (counted in lanes unless *lanes_only*)."""
    sign = 1.0 if from_above else -1.0
    edge = min(_get_offset(ctx, port_id, lid) * sign for lid in lines)
    past = cotravelling_lane_clearance(
        same_line=False, counter_running=True, curve_radius=ctx.curve_radius
    )
    return sum(
        past / ctx.offset_step
        if not lanes_only
        and any(
            lid in g.lines
            for g in (gap_counter_runners(ctx.graph, port_id, lid) or (0, []))[1]
        )
        else 1.0
        for lid, off in _looping_lanes(ctx, port_id).items()
        if lid not in lines and edge - off * sign > COORD_TOLERANCE_FINE
    )


def _perp_exit_landing_offsets(
    ctx: _RoutingCtx,
    edge: Edge,
    tgt_sec: Section | None,
    line_ids: list[str],
    src_offs: Mapping[str, float],
) -> dict[str, float] | None:
    """Right-hand laterals landing an up-and-over bundle on its port crossing.

    The final leg descends into a horizontal-flow section's perpendicular entry
    on the X each line's in-section drop departs from
    (:func:`_perp_entry_landing_x`), so the two legs meet as one stroke.  That leg
    descends into a TOP port and ascends into a BOTTOM one, so one crossing X
    reads as opposite laterals on the two sides.

    A TOP or BOTTOM entry is crossed where the lane plan puts each line
    (:func:`perp._planned_entry_crossing`).  ``None`` keeps the bundle on its
    riser laterals all the way down: where the crossing is undefined, and where
    the crossing orders the lines unlike the risers, so the bundle could only
    land by crossing its own lines.
    """
    tgt_port = ctx.graph.ports[edge.target]
    if tgt_sec is None or not lanes_run_along_y(tgt_sec.direction):
        return None
    tx = ctx.graph.stations[edge.target].x
    landing_sign = -1.0 if tgt_port.side is PortSide.TOP else 1.0
    landing: dict[str, float] = {}
    for lid in line_ids:
        crossing = _perp_entry_landing_x(ctx, edge, tgt_sec, tx, lid)
        if crossing is None:
            return None
        landing[lid] = landing_sign * (crossing - tx)
    risers = {lid: src_offs[lid] for lid in line_ids}
    for laterals in (landing, risers):
        if len(set(laterals.values())) != len(laterals):
            return None
    if sorted(line_ids, key=landing.__getitem__) != sorted(
        line_ids, key=risers.__getitem__
    ):
        return None
    return landing


def _route_perp_exit(f: _InterFacts) -> RoutedPath | None:
    """Route a perpendicular (TOP/BOTTOM) exit on a horizontal-flow section.

    A column-aligned drop into a TB/BT trunk is a straight vertical; a side
    entry or a cross-column perpendicular entry goes up and over the source
    section.  Returns ``None`` when *src* is not such an exit.
    """
    edge, ctx = f.edge, f.ctx
    geometry = _perp_exit_geometry(f)
    if geometry is None:
        return None
    if geometry.aligned_drop:
        return _route_perp_exit_drop(edge, geometry, ctx)
    return _route_perp_exit_over(edge, geometry, ctx)


def _route_perp_exit_drop(
    edge: Edge, geometry: _PerpExitGeometry, ctx: _RoutingCtx
) -> RoutedPath | None:
    """Straight vertical drop from a perpendicular exit into an aligned entry.

    A TOP/BOTTOM exit on a horizontal-flow section and the TOP/BOTTOM entry it
    feeds share an X (the target trunk is aligned to the exit), so the
    inter-section leg is a single straight segment.
    """
    return route_along(
        edge,
        [(edge, edge.line_id, geometry.member_offset)],
        list(geometry.points),
        base_radius=ctx.curve_radius,
    )


def _route_perp_exit_over(
    edge: Edge, geometry: _PerpExitGeometry, ctx: _RoutingCtx
) -> RoutedPath:
    """Up-and-over route from a perpendicular exit that does not drop straight.

    A TOP/BOTTOM exit on a horizontal-flow section whose target is not a
    column-aligned vertical drop (a side entry, or a perpendicular entry in
    another column) leaves the section vertically, rises (TOP) or descends
    (BOTTOM) into the inter-row header band that clears the source section,
    runs across, then descends to the target's own row and turns straight in::

        (lift)     (corridor)      (descent)      (into target)
        port -> up -> over -> down to station Y -> straight into entry

    The polyline above is the bundle's centreline; every co-travelling line is
    fanned as a perpendicular offset of it by the bundle builder, which anchors
    each corner on the bundle's innermost-of-turn line so no arc pinches below
    the floor radius.  The vertical legs carry the source-side riser lateral and
    the final turn-in carries the target's per-line Y, so a side entry tapers
    between the two while a perp-entry trunk drop stays rigid.

    When a perpendicular entry sits on the far side of the target from the
    exit-side corridor (a BOTTOM exit feeding a TOP entry, or the mirror), a
    straight descent on the trunk X would run through the target's stations.
    Such a route crosses to the inter-column gap, rises/descends there to the
    entry-side corridor outside the box, and turns the final leg into the port
    from the port's own side.

    This is the exit end of the up-and-over shape whose entry end is
    ``tb_handlers._route_perp_entry_from_corridor``; both seat their bundle on
    the per-line lateral from ``perp._perp_riser_lateral`` (see that module for
    the TOP vs BOTTOM sign convention) so the two legs stay parallel across the
    shared port.
    """
    if geometry.target_offsets is None:
        route = route_along(
            edge,
            [(edge, edge.line_id, geometry.member_offset)],
            list(geometry.points),
            base_radius=ctx.curve_radius,
            bundle_offsets=list(geometry.bundle_offsets),
        )
    else:
        assert geometry.transition_leg is not None
        assert geometry.member_target_offset is not None
        routes = build_tapered_bundle(
            [
                (
                    edge,
                    edge.line_id,
                    geometry.member_offset,
                    geometry.member_target_offset,
                )
            ],
            list(geometry.points),
            transition_leg=geometry.transition_leg,
            base_radius=ctx.curve_radius,
            bundle_offsets=list(
                zip(geometry.bundle_offsets, geometry.target_offsets, strict=True)
            ),
        )
        route = next((r for r in routes if r.line_id == edge.line_id), None)

    assert route is not None
    return route


def _top_entry_side_fan_traverse_is_clear(
    edge: Edge, src: Station, tgt: Station, final_x: float, ctx: _RoutingCtx
) -> bool:
    """Whether a below-side fan branch can traverse at the source Y then drop.

    When a junction fans one line to two TOP entries -- one directly below it,
    one below-and-to-the-side -- a drop-first route into the side entry descends
    in a fan lane beside the aligned sibling's straight drop: two same-line
    verticals a bundle-width apart, which trips the parallel-descent guard.
    Traversing at the source Y to the port column and dropping straight in
    removes the shared descent, provided both legs clear every other section.
    """
    graph = ctx.graph
    if edge.source not in graph.junction_ids:
        return False
    if abs(tgt.x - src.x) <= ctx.curve_radius:
        return False  # this branch is itself the aligned drop
    aligned_sibling = any(
        sib.line_id == edge.line_id
        and sib.target != edge.target
        and (sib_port := graph.ports.get(sib.target)) is not None
        and sib_port.side in (PortSide.TOP, PortSide.BOTTOM)
        and abs(graph.station_for_edge_target(sib).x - src.x) <= ctx.curve_radius
        for sib in graph.edges_from(edge.source)
    )
    return aligned_sibling and _traverse_then_turn_is_clear(graph, src, tgt, final_x)


def _traverse_then_turn_is_clear(
    graph: MetroGraph, src: Station, tgt: Station, final_x: float
) -> bool:
    """Whether running along the source's Y to *final_x*, then along *final_x*
    to the target's Y, clears every section but the two the run joins."""
    exclude = {sid for sid in (src.section_id, tgt.section_id) if sid is not None}
    return not _h_segment_crosses_other_section(
        graph, src.x, final_x, src.y, exclude
    ) and not _v_segment_crosses_other_section(graph, final_x, src.y, tgt.y, exclude)


def _perp_entry_source_beyond_channel(
    src: Station,
    tgt: Station,
    tgt_sec: Section | None,
    final_x: float,
    channel_y: float,
    lead: Direction,
    n: int,
    ctx: _RoutingCtx,
    *,
    is_top: bool,
) -> bool:
    """Whether a perpendicular entry's source already stands past its channel.

    The staircase climbs from the source to the channel outside the port's box
    edge and turns twice on that riser, so the riser needs a full outer-lane
    radius for each turn.  A source standing outside that edge at or beyond the
    channel leaves the riser shorter than that, and its corners clamp.  Such a
    source can traverse on its own Y to the landing column and turn once into
    the port, provided that turn fits outside the box and both legs clear every
    other section.
    """
    runway = outer_lane_radius(n, ctx.curve_radius, ctx.offset_step)
    two_turn_riser = 2 * runway
    travel = 1.0 if is_top else -1.0
    return (
        tgt_sec is not None
        and (channel_y - src.y) * travel < two_turn_riser
        and (final_x - src.x) * lead.sign >= runway
        and (section_bbox_span(tgt_sec, "y")[0 if is_top else 1] - src.y) * travel
        >= runway
        and _traverse_then_turn_is_clear(ctx.graph, src, tgt, final_x)
    )


def _corridor_riser_x(
    ctx: _RoutingCtx, src_sec: Section | None, tgt_sec: Section | None
) -> float | None:
    """X mid-way in the clear inter-column gap between two same-row sections.

    A TOP-entry lead-in from a same-row horizontal exit rises through the gap
    between the source and target boxes.  The minimal lead-in (one curve radius
    off the exit port) seats that riser hard against the source box's exit edge;
    centring it in the gap keeps it clear of both walls.  Returns ``None`` when
    the two sections are not a same-row pair, so the caller keeps the lead-in.
    """
    if src_sec is None or tgt_sec is None or src_sec.grid_row != tgt_sec.grid_row:
        return None
    return centre_inter_column_channel(
        ctx.graph,
        src_sec.grid_col,
        tgt_sec.grid_col,
        row=src_sec.grid_row,
        reserved=ctx.reserved_bands.columns,
    )


def _flanked_cross_row_riser_seat_x(
    ctx: _RoutingCtx,
    src: Station,
    tgt: Station,
    src_sec: Section | None,
    tgt_sec: Section | None,
    exit_side: Direction,
    run_start: float,
    run_end: float,
) -> float | None:
    """Riser X for a same-column cross-row perpendicular entry flanked on its exit side.

    A LEFT/RIGHT exit dropping into a TOP/BOTTOM entry stacked in its own grid
    column runs its riser in the inter-column gap on the exit side.  When a
    section occupies that neighbouring column at the source's own row the gap is
    walled on both sides, so the minimal lead-in -- a curve radius off the source
    box -- climbs the outside of that box.  Seat the riser
    :data:`EDGE_TO_BUNDLE_CLEARANCE` off the wall it exits instead, held inside
    the clearance its corridor owes over the whole descent, which leaves the rest
    of the (widened) gap for the counter-running bundles that share it.

    Returns ``None`` when the two boxes are not a same-column cross-row pair or
    the neighbouring column is open at the source row (the unflanked riser keeps
    its minimal off-wall lead-in).
    """
    if src_sec is None or tgt_sec is None:
        return None
    neighbour = flanked_cross_row_riser_neighbour_col(
        src_sec.grid_col,
        src_sec.grid_row,
        tgt_sec.grid_col,
        tgt_sec.grid_row,
        exit_is_right=exit_side is Direction.R,
    )
    if neighbour is None:
        return None
    if not any(
        other.grid_col == neighbour and other.grid_row == src_sec.grid_row
        for other in ctx.graph.sections.values()
    ):
        return None
    left, right = column_gap_edges(
        ctx.graph, src_sec.grid_col, neighbour, row=src_sec.grid_row
    )
    seat = (
        left + EDGE_TO_BUNDLE_CLEARANCE
        if exit_side is Direction.R
        else right - EDGE_TO_BUNDLE_CLEARANCE
    )
    return seat_run_in_corridor_clearance(
        ctx.graph,
        axis=0,
        section_ids=section_ids_of_stations(ctx.graph, src, tgt),
        coordinate=seat,
        run_start=run_start,
        run_end=run_end,
    )


def _top_entry_above_channel_y(ctx: _RoutingCtx, tgt_sec: Section) -> float:
    """Y of the routing channel just above a TOP-entry target's header band.

    A TOP entry is reached from above, so the drop into the port departs from a
    channel that clears the target row's header band (and, for the topmost row,
    the canvas title band).  When that band over-reserves -- a section merely
    exists somewhere in the row above so the full inter-row clearance applies
    even though nothing sits over the target's own column -- the channel is
    pulled down to just clear the target's own header badge, so the approach
    doesn't overshoot far past the port before turning back down.
    """
    corridor_y = header_corridor_y(
        ctx.graph,
        tgt_sec.grid_row,
        below=False,
        base_radius=ctx.curve_radius,
        default=tgt_sec.bbox_y,
    )
    badge_clear_y = (
        section_header_top(ctx.graph, tgt_sec)
        - NEXT_ROW_HEADER_BADGE_CLEARANCE
        - ctx.curve_radius
    )
    return max(corridor_y, badge_clear_y)


PERP_ENTRY_SHAPES = frozenset(
    {
        CorridorShape.RISER_RIGHT,
        CorridorShape.RISER_LEFT,
        CorridorShape.SIDE_FAN_TRAVERSE,
        CorridorShape.NO_RISER,
    }
)
"""The corridors :func:`_perp_entry_l_geometry` reaches a TOP/BOTTOM entry by,
short of the staircase's own seat."""


def _entry_wrap_risers(
    src: Station, tgt: Station, side: PortSide, ctx: _RoutingCtx
) -> list[tuple[float, CorridorShape]]:
    """The riser X on each side of the target box a feeder from beyond its far
    side can rise past, the side away from the feeder's approach first; none
    when the feeder is level with the target or on the port's side of it.

    A TOP entry port sits on the target's top edge, so it must be entered from
    above; a BOTTOM one from below.  When the feeder's source section lies in a
    grid row on the other side of the target (lower for TOP, higher for
    BOTTOM), the inter-row channel lies on the wrong side of the target, and a
    straight run into the port would plough through the box interior, striking
    the interior station and its label.  The leg instead carries past
    one vertical side of the box, crosses to the channel beyond the port's own
    edge, then comes back into the port.  Preferring the side away from the
    feeder's approach carries the leg past the box and returns it over the
    port's edge rather than re-crossing a near-side approach.
    """
    graph = ctx.graph
    src_sec = resolve_section(graph, src)
    tgt_sec = resolve_section(graph, tgt)
    if (
        src_sec is None
        or tgt_sec is None
        or (
            src_sec.grid_row <= tgt_sec.grid_row
            if side is PortSide.TOP
            else src_sec.grid_row >= tgt_sec.grid_row
        )
    ):
        return []
    clearance = ctx.curve_radius + SECTION_ROUTE_CLEARANCE
    box_left = tgt_sec.bbox_x
    box_right = tgt_sec.bbox_x + tgt_sec.bbox_w
    right_x = col_right_edge(graph, tgt_sec.grid_col, default=box_right) + clearance
    left_x = col_left_edge(graph, tgt_sec.grid_col, default=box_left) - clearance
    risers = [(right_x, CorridorShape.RISER_RIGHT), (left_x, CorridorShape.RISER_LEFT)]
    return risers if src.x <= (box_left + box_right) / 2 else risers[::-1]


def _entry_wrap_riser_shape(
    src: Station,
    tgt: Station,
    final_x: float,
    channel_y: float,
    side: PortSide,
    ctx: _RoutingCtx,
) -> CorridorShape:
    """Which side of the target box a feeder from beyond its far side rises
    past into its TOP or BOTTOM (*side*) port (:func:`_entry_wrap_risers`):
    the first whose legs, crossing to the channel at *channel_y*, clear every
    other section.  ``NO_RISER`` where it needs none, or neither side is clear
    (the fall-through route then handles it and the runtime guard stays the
    backstop).
    """
    graph = ctx.graph
    exclude = {sid for sid in (src.section_id, tgt.section_id) if sid is not None}

    def is_clear(rx: float) -> bool:
        return not (
            _h_segment_crosses_other_section(
                graph, src.x, rx, src.y, exclude - {src.section_id}
            )
            or _v_segment_crosses_other_section(graph, rx, src.y, channel_y, exclude)
            or _h_segment_crosses_other_section(graph, rx, final_x, channel_y, exclude)
        )

    risers = _entry_wrap_risers(src, tgt, side, ctx)
    return next((shape for rx, shape in risers if is_clear(rx)), CorridorShape.NO_RISER)


def _perp_entry_junction_straight_drop(
    edge: Edge, src: Station, tgt: Station, ctx: _RoutingCtx
) -> RoutedPath | None:
    """A junction feeding a perpendicular (TOP/BOTTOM) entry directly in line
    with it (shared X) travels straight into the port with no fan.

    The junction stands off-box in the inter-section gap; when its target
    port sits directly above or below it, the line travels that column with
    no fan -- a 2-point vertical.  This avoids the lead-out-and-jog the offset
    machinery otherwise stitches when the landing column coincides with the
    lead-in: a lateral out-and-back straddling the boundary.  Running a curve
    radius outside a flanking box wall is adequate clearance, not a reason to
    keep the jog; ``check_no_riser_hugs_section_edge`` exempts this
    junction-fed leg so the near-wall run is not rejected as a wall-hug.

    The column is the port's own per-line crossing
    (:func:`_perp_entry_landing_x`) and the drop ends on the port's edge, which
    is where every sibling feeding that port lands and where its intra-section
    departure leaves from.  Carrying a lane offset along the axis the drop
    travels instead would run this line past the boundary it is crossing, on a
    column none of its siblings stand in.

    A junction fed along a row holds each line's lane on Y, so the drop turns
    down from that lane; one fed through a vertical-flow section's trailing
    exit holds it on X, so the drop leaves the fork's own Y.

    Returns ``None`` when this shortcut doesn't apply, so the caller
    continues with the ordinary lead-in.
    """
    if abs(tgt.x - src.x) > COORD_TOLERANCE or src.id not in ctx.graph.junctions:
        return None
    sy = src.y
    tx, ty = tgt.x, tgt.y
    src_off = _get_offset(ctx, edge.source, edge.line_id)
    crossing_x = _perp_entry_landing_x(
        ctx, edge, resolve_section(ctx.graph, tgt), tx, edge.line_id
    )
    column = tx if crossing_x is None else crossing_x
    fed_down_the_column = is_trailing_exit(
        ctx.graph, ctx.graph.ports.get(ctx.divergence_exit_ports.get(src.id, ""))
    )
    launch_y = sy if fed_down_the_column else sy + src_off
    drop = route_along(
        edge,
        [(edge, edge.line_id, 0.0)],
        [(column, launch_y), (column, ty)],
        base_radius=ctx.curve_radius,
        normalize_exempt=True,
    )
    assert drop is not None
    membership = (
        ctx.exit_turns.membership_for_edge(edge) if ctx.exit_turns is not None else None
    )
    if membership is not None and membership.axis is not None:
        feeders = (
            ctx.graph.station_for_edge_source(item)
            for item in ctx.graph.edges_to(src.id)
        )
        feeder = min(
            (
                station
                for station in feeders
                if abs(station.y - src.y) <= COORD_TOLERANCE
                and abs(station.x - src.x) > COORD_TOLERANCE
            ),
            key=lambda station: abs(station.x - src.x),
            default=None,
        )
        if feeder is not None:
            x0, y0 = drop.points[0]
            side = -1.0 if feeder.x < src.x else 1.0
            lead = min(ctx.curve_radius, abs(feeder.x - src.x))
            drop.points = [(x0 + side * lead, y0), *drop.points]
    return drop


def _perp_entry_finish_route(
    edge: Edge,
    geometry: _PerpEntryLGeometry,
    ctx: _RoutingCtx,
) -> RoutedPath:
    """Fan a perpendicular-entry centreline into the route for *edge*'s line."""
    centerline = list(geometry.points)
    members = list(geometry.members)
    if geometry.fan_source_offsets is not None:
        # Anchor the source-region legs on the branch's own station offset -- the
        # lane it rides down the shared junction trunk -- so the lead-in leaves
        # the junction collinear with that trunk (no peel-off stub), and anchor
        # the concentric first corner against the whole fan's offsets so the
        # branch nests with its off-edge siblings.  Symmetric fan_offsets would
        # re-centre the branch on the fan's mean, parting it from its trunk lane
        # by half a step at the junction.
        member = members[0]
        route = route_tapered_anchored(
            member,
            centerline,
            transition_leg=geometry.transition_leg,
            base_radius=ctx.curve_radius,
            src_bundle_offsets=list(geometry.fan_source_offsets),
            tgt_bundle_offsets=[member[3], *geometry.landing_anchors],
            normalize_exempt=True,
        )
        if geometry.seated_in_gap:
            _declare_placed_channels(route, ctx)
        return route

    routes = build_tapered_bundle(
        members,
        centerline,
        geometry.transition_leg,
        base_radius=ctx.curve_radius,
        bundle_offsets=[(s, t) for _e, _l, s, t in members]
        + [(members[0][2], t) for t in geometry.landing_anchors],
        normalize_exempt=True,
    )
    route = next(r for r in routes if r.line_id == edge.line_id)
    if geometry.seated_in_gap:
        # The riser stands in an inter-column gap other bundles also use.
        # Declaring its channel registers its gap slot, so the gap passes seat
        # those movable bundles clear of it.
        _declare_placed_channels(route, ctx)
    return route


def _perp_entry_lands_on_its_own_lane(tgt_sec: Section) -> bool:
    """Whether a perpendicular entry lands each line on its own trunk lane.

    A section stacking its lines along X separates them across the very axis a
    TOP/BOTTOM port is approached along, so an arriving line meets the port
    already on the lane it will travel and flows straight on.  A section stacking
    along Y separates them across the port's own axis instead: every line
    converges on the shared port and the fan is re-formed behind it.

    Both the landing coordinate and the bundle's centreline turn on this, so they
    ask it here rather than each deciding for itself; a bundle centred on a lane
    the landing does not use draws the boundary jitter it exists to remove.
    """
    return lanes_run_along_x(tgt_sec.direction)


def _perp_entry_landing_x(
    ctx: _RoutingCtx,
    edge: Edge,
    tgt_sec: Section | None,
    tx: float,
    line_id: str,
) -> float | None:
    """The X at which *line_id* crosses *edge*'s perpendicular (TOP/BOTTOM) entry.

    Into a section that lands the line on its own trunk lane
    (:func:`_perp_entry_lands_on_its_own_lane`) that lane is the crossing.
    Otherwise it is the port-crossing X the intra-section drop departs from
    (:func:`_perp_entry_crossing_x`).  ``None`` where no bundled feeder reaches
    the port and the crossing is undefined.

    A merge feeder's boundary is the port the merge feeds, not the merge station
    standing on that port's lead-in.
    """
    if tgt_sec is not None and _perp_entry_lands_on_its_own_lane(tgt_sec):
        return tx + _tb_x_offset(ctx, edge.target, line_id, tgt_sec.id)
    entry_port_id = ctx.merge.entry_port_for.get(edge.target, edge.target)
    return _perp_entry_crossing_x(ctx, entry_port_id, line_id, tx)


def _perp_entry_bundle_members(
    edge: Edge,
    tgt_sec: Section | None,
    tx: float,
    final_x: float,
    line_ids: list[str],
    edge_by_line: dict[str, Edge],
    *,
    src_geom: Callable[[str], float],
    ctx: _RoutingCtx,
    side: PortSide,
) -> list[tuple[Edge, str, float, float]]:
    """Per-line bundle members for a perpendicular (TOP or BOTTOM) entry port
    whose centreline lands on *final_x*, shared
    by :func:`_route_entry_l_shape`.

    Every line lands on the X :func:`_perp_entry_landing_x` states for it, and
    the members carry that X as the lateral the bundle builder needs, so the
    approach and the departure meet as one stroke at the boundary however many
    lines share the bundle.  Landing on the arriving fan instead bakes each
    line's inbound offset into its lane, which for a line the section draws on
    the other side of the port is the boundary jitter: the stroke steps sideways
    as it crosses the section edge.  The source offset stands only where the
    crossing is undefined.
    """
    # The bundle builder fans a leg along its own right-hand normal, and the
    # landing leg descends into a TOP port but ascends into a BOTTOM one, so
    # one landing X reads as opposite laterals on the two sides.
    landing_normal_x = -1.0 if side is PortSide.TOP else 1.0

    def landing_x(line_id: str) -> float | None:
        return _perp_entry_landing_x(ctx, edge, tgt_sec, tx, line_id)

    def tgt_offset(line_id: str) -> float:
        lx = landing_x(line_id)
        return src_geom(line_id) if lx is None else landing_normal_x * (lx - final_x)

    return [
        (edge_by_line[lid], lid, src_geom(lid), tgt_offset(lid)) for lid in line_ids
    ]


@dataclass(frozen=True, slots=True)
class _PerpEntryLGeometry:
    points: tuple[tuple[float, float], ...]
    members: tuple[tuple[Edge, str, float, float], ...]
    transition_leg: int
    fan_source_offsets: tuple[float, ...] | None
    seam: _SourceSeam
    seated_in_gap: bool = False
    landing_anchors: tuple[float, ...] = ()


def _leg_direction(start: tuple[float, float], end: tuple[float, float]) -> Direction:
    """The heading of an axis-aligned leg, read from its own two endpoints.

    A caller that can legitimately reach coincident endpoints resolves the
    degenerate leg itself (a turn-less seam, say) before asking here; reaching
    this with a zero-length leg is an unmodelled geometry, so it fails loud with
    the endpoints named.
    """
    direction = segment_direction(start, end)
    if direction is None:
        from nf_metro.layout.routing.exit_turns import ExitTurnInvariantError

        raise ExitTurnInvariantError(
            f"zero-length route leg {start} -> {end}: cannot read a heading from "
            "coincident endpoints"
        )
    return direction


def _perp_entry_l_record(
    points: tuple[tuple[float, float], ...],
    members: tuple[tuple[Edge, str, float, float], ...],
    transition_leg: int,
    line_id: str,
    fan_source_offsets: tuple[float, ...] | None,
) -> _PerpEntryLGeometry:
    """Complete a perpendicular-entry record from its centreline.

    The route leads out horizontally and turns onto the landing column at
    ``axis_coordinate``.  A centreline that reaches that column with no lead-in
    states no turn: the emitted member is one straight vertical, and its run is
    the drop itself.

    The turn leg is vertical, so it takes its X shift from the offset the
    bundle builder fans it by -- the source offset while the taper lies ahead
    of it, the target offset once it is the transition leg itself.
    """
    if len(points) < 3:
        return _PerpEntryLGeometry(
            points,
            members,
            transition_leg,
            fan_source_offsets,
            _SourceSeam(_leg_direction(points[0], points[-1]), None, None, None),
        )
    source_offset, target_offset = next(
        (source, target)
        for _member_edge, member_line, source, target in members
        if member_line == line_id
    )
    member_offset = source_offset if transition_leg > 1 else target_offset
    turn_direction = _leg_direction(points[1], points[2])
    return _PerpEntryLGeometry(
        points,
        members,
        transition_leg,
        fan_source_offsets,
        _SourceSeam(
            _leg_direction(points[0], points[1]),
            turn_direction,
            points[0][0],
            points[1][0] + right_normal_axis_sign(turn_direction) * member_offset,
        ),
    )


def _perp_entry_seated_corridor(
    ctx: _RoutingCtx,
    src: Station,
    tgt: Station,
    coordinate: float,
    lane_offsets: tuple[float, ...],
    *,
    axis: int,
    run_start: float,
    run_end: float,
) -> float:
    """*coordinate* moved the least distance that seats every lane in its clearance.

    A planned turn axis is frozen against the settlement that holds a drawn run
    inside the clearance its corridor owes, so the centreline has to state that
    seat itself.  The clearance is owed per lane and the bundle fans about the
    centreline, so the seat is the least shift lying inside every lane's own
    band.  Returns *coordinate* where a lane names no corridor, or where no one
    shift satisfies them all: the corridor is then narrower than its lanes ask
    of it, which is the closing guard's to report rather than this to pick a
    side of.
    """
    section_ids = section_ids_of_stations(ctx.graph, src, tgt)
    if not section_ids:
        return coordinate
    lower: float | None = None
    upper: float | None = None
    for offset in lane_offsets:
        band = corridor_clearance_band(
            ctx.graph,
            axis=axis,
            section_ids=section_ids,
            coordinate=coordinate + offset,
            run_start=run_start,
            run_end=run_end,
        )
        if band is None:
            return coordinate
        lane_lower = band.lo - coordinate - offset
        lane_upper = band.hi - coordinate - offset
        lower = lane_lower if lower is None else max(lower, lane_lower)
        upper = lane_upper if upper is None else min(upper, lane_upper)
    if lower is None or upper is None or lower > upper + COORD_TOLERANCE_FINE:
        return coordinate
    return coordinate + (lower if lower > 0 else min(upper, 0.0))


def _perp_entry_channel_y(ctx: _RoutingCtx, tgt_sec: Section, side: PortSide) -> float:
    """Y of the routing channel outside the box edge a perpendicular entry sits on."""
    if side is PortSide.TOP:
        return _top_entry_above_channel_y(ctx, tgt_sec)
    return _bottom_entry_below_channel_y(ctx, tgt_sec)


def _perp_entry_lead(
    ctx: _RoutingCtx, src: Station, exit_side: Direction | None, dx: float
) -> tuple[Direction, bool]:
    """The way a perpendicular-entry staircase leads out of *src*, and whether
    it drops straight in its source's column with no lead-in at all."""
    if exit_side is not None:
        return exit_side, False
    if abs(dx) > ctx.curve_radius:
        return horizontal_direction(dx), False
    if src.id in ctx.graph.junctions:
        for je in ctx.graph.edges_to(src.id):
            js = ctx.graph.station_for_edge_source(je)
            if js.is_port:
                if abs(js.x - src.x) <= COORD_TOLERANCE:
                    return Direction.R, True
                return (Direction.R if js.x < src.x else Direction.L), False
    return Direction.R, False


def _perp_entry_landing_column(
    ctx: _RoutingCtx,
    edge: Edge,
    tgt: Station,
    tgt_sec: Section | None,
    ref_lid: str,
) -> float:
    """The X a perpendicular entry's centreline lands on: the reference
    line's lane where the entry lands each line on its own, else the port."""
    if tgt_sec is None or not _perp_entry_lands_on_its_own_lane(tgt_sec):
        return tgt.x
    ref_landing_x = _perp_entry_landing_x(ctx, edge, tgt_sec, tgt.x, ref_lid)
    assert ref_landing_x is not None
    return ref_landing_x


def _perp_entry_riser_shape(
    edge: Edge, src: Station, tgt: Station, ctx: _RoutingCtx, side: PortSide
) -> CorridorShape:
    """The corridor a perpendicular entry's staircase takes short of its seat
    (see :func:`_perp_entry_l_geometry`): rising past its target box from
    beyond the box's far side, else traversing a junction fan branch's source
    Y beside an aligned sibling's drop.  A junction in the port's own column
    takes none."""
    if abs(tgt.x - src.x) <= COORD_TOLERANCE and src.id in ctx.graph.junctions:
        return CorridorShape.NO_RISER
    exit_side = _source_exit_side(ctx.graph, src)
    _lead, straight_drop = _perp_entry_lead(ctx, src, exit_side, tgt.x - src.x)
    _member_edges, line_ids, _edge_by_line = gather_member_edges(ctx.graph, edge)
    ref_lid = min(line_ids, key=lambda lid: _get_offset(ctx, edge.source, lid))
    tgt_sec = resolve_section(ctx.graph, tgt)
    final_x = _perp_entry_landing_column(ctx, edge, tgt, tgt_sec, ref_lid)
    if not straight_drop:
        boundary_y = (
            _perp_entry_channel_y(ctx, tgt_sec, side) if tgt_sec is not None else tgt.y
        )
        riser = _entry_wrap_riser_shape(src, tgt, final_x, boundary_y, side, ctx)
        if riser is not CorridorShape.NO_RISER:
            return riser
    if _top_entry_side_fan_traverse_is_clear(edge, src, tgt, final_x, ctx):
        return CorridorShape.SIDE_FAN_TRAVERSE
    return CorridorShape.NO_RISER


@dataclass(frozen=True)
class _PerpEntryFrame:
    """A perpendicular entry's staircase before any fan seats it: the trunk
    channel ``mid_y``, the lead-in column ``lx0`` and the landing column."""

    is_top: bool
    mid_y: float
    tgt_sec: Section | None
    exit_side: Direction | None
    lead: Direction
    straight_drop: bool
    lx0: float
    seated_in_gap: bool
    line_ids: list[str]
    edge_by_line: dict[str, Edge]
    final_x: float


def _perp_entry_frame(
    edge: Edge,
    src: Station,
    tgt: Station,
    n: int,
    ctx: _RoutingCtx,
    side: PortSide,
    channel_y: float | None,
) -> _PerpEntryFrame:
    """The frame :func:`_perp_entry_l_geometry` fans its staircase in."""
    is_top = side is PortSide.TOP
    sx, sy = src.x, src.y
    tx, ty = tgt.x, tgt.y
    dx = tx - sx
    dy = ty - sy

    # Y for the horizontal trunk channel in the inter-row gap.
    mid_y = channel_y
    if mid_y is None:
        mid_y = inter_row_channel_y(
            ctx.graph,
            src,
            tgt,
            sy,
            ty,
            dy,
            ctx.curve_radius,
            reserved=ctx.reserved_bands.rows,
        )

    # For a same-row cross-column producer the generic fallback in
    # inter_row_channel_y places the channel inside the section bbox, on the
    # wrong side of the boundary for a port that must be approached from
    # outside it; :func:`_perp_entry_channel_y` gives the safe channel beyond
    # the target's own edge.
    src_sec = resolve_section(ctx.graph, src)
    tgt_sec = resolve_section(ctx.graph, tgt)
    if (
        channel_y is None
        and src_sec is not None
        and tgt_sec is not None
        and src_sec.grid_row == tgt_sec.grid_row
        and ((mid_y > ty) if is_top else (mid_y < ty))
    ):
        mid_y = _perp_entry_channel_y(ctx, tgt_sec, side)

    # A multi-line bundle fans the channel toward the source box (the line
    # nearest it sits a bundle-width off the centre); keep the centre far enough
    # away that even that line clears the source section's facing edge.
    if (
        channel_y is None
        and n > 1
        and src_sec is not None
        and tgt_sec is not None
        and src_sec.grid_row != tgt_sec.grid_row
    ):
        max_off = (n - 1) * ctx.offset_step
        clear_of_source = (
            src_sec.bbox_y + src_sec.bbox_h + inter_row_edge_clearance() + max_off
            if is_top
            else src_sec.bbox_y - inter_row_edge_clearance() - max_off
        )
        mid_y = held_in_reserved_band(
            max(mid_y, clear_of_source) if is_top else min(mid_y, clear_of_source),
            reserved_row_band_between(
                ctx.reserved_bands.rows, src_sec.grid_row, tgt_sec.grid_row
            ),
        )

    # Horizontal lead-in: a short run so the corner from horizontal to
    # vertical gets a proper curve.  The line leaves the source on the side
    # it physically exits from (a right/left exit port, or a junction fed by
    # one): a right exit whose target trunk sits to its LEFT must clear the
    # source section on the right and double back over the inter-row gap (a
    # right-down-left-down shape), so following dx would turn the line back
    # across the source box.  Falls back to dx for sources with no horizontal
    # exit side, and to the upstream-feeder direction for near-vertical
    # junction sources.  A junction fed straight from directly in line carries
    # no horizontal travel, so its drop stays in the column with no lead-in: a
    # jog there would reverse lateral direction at the entry boundary.
    exit_side = _source_exit_side(ctx.graph, src)
    lead, straight_drop = _perp_entry_lead(ctx, src, exit_side, dx)

    # The lead-in run covers the widest lane's arc, not just the base radius:
    # every lane of the bundle turns down through this corner, and a run sized to
    # the base radius clamps all of them to it.
    lead_run = outer_lane_radius(n, ctx.curve_radius, ctx.offset_step)
    lx0 = sx if straight_drop else sx + lead.sign * lead_run

    # A horizontal exit whose minimal lead-in would seat the vertical trunk hard
    # against the source box's exit edge runs the riser up that edge.  A same-row
    # pair centres the riser in the clear inter-column corridor; a same-column
    # cross-row pair flanked on its exit side seats it a clearance off the exit
    # wall, leaving the widened gap for the bundles it counter-runs.
    seated_in_gap = False
    if exit_side is not None and not straight_drop:
        corridor_x = _corridor_riser_x(ctx, src_sec, tgt_sec)
        if corridor_x is None:
            corridor_x = _flanked_cross_row_riser_seat_x(
                ctx, src, tgt, src_sec, tgt_sec, exit_side, sy, mid_y
            )
        if corridor_x is not None:
            lx0 = corridor_x
            seated_in_gap = True

    _member_edges, line_ids, edge_by_line = gather_member_edges(ctx.graph, edge)
    # Where the entry lands each line on its own lane, the centreline lands on
    # the reference line's, so the bundle tapers to the section's spread.
    ref_lid = min(line_ids, key=lambda lid: _get_offset(ctx, edge.source, lid))
    final_x = _perp_entry_landing_column(ctx, edge, tgt, tgt_sec, ref_lid)
    return _PerpEntryFrame(
        is_top,
        mid_y,
        tgt_sec,
        exit_side,
        lead,
        straight_drop,
        lx0,
        seated_in_gap,
        line_ids,
        edge_by_line,
        final_x,
    )


def _perp_entry_source_lanes(
    ctx: _RoutingCtx,
    edge: Edge,
    src: Station,
    frame: _PerpEntryFrame,
    toward_x: float,
) -> Callable[[str], float]:
    """Each line's source lane offset for a centreline whose first leg leaves
    toward *toward_x*.

    The bundle builder fans each source-region leg by the right-hand normal of
    its travel, so an exit port's lanes are drawn where its section draws them
    only when signed by the way the centreline's first leg actually leaves:
    leftward for a LEFT exit, and for a RIGHT exit wrapping past the target or
    rising on the far side of its own box.  A junction source keeps the raw
    offset: its off-box point has no intra trunk to meet.
    """
    departure = segment_direction((src.x, src.y), (toward_x, src.y)) or frame.lead
    sign = departure.sign if frame.exit_side is not None and src.is_port else 1.0
    return lambda line_id: sign * _get_offset(ctx, edge.source, line_id)


@dataclass(frozen=True)
class _PerpEntryFanLead:
    """A junction fan branch's staircase frame: the channel, the lead-in
    column, the fan's source lane offsets and the riser's stand-off."""

    mid_y: float
    lx0: float
    source_offsets: tuple[float, ...]
    stand_off: float | None


def _perp_entry_fan_lead(
    edge: Edge,
    src: Station,
    tgt: Station,
    ctx: _RoutingCtx,
    frame: _PerpEntryFrame,
    channel_y: float | None,
    turns_at_corner: Callable[[Direction], bool],
) -> _PerpEntryFanLead | None:
    """The frame a single-line junction fan branch seats its staircase in, or
    ``None`` for any other perpendicular entry.

    A branch of a junction fan consumes the fan's shared per-line rank so its
    source-side first corner coincides with the bypass/wrap siblings' rather
    than seating an independent lead-in column that the normalize stack then
    has to reconcile.  Scoped to a single-line fan edge (the branch peels its
    own line to its own target); a multi-line perpendicular entry keeps the
    co-travelling bundle build (its fan is the edge's own lines, not the
    junction's).  *turns_at_corner* says, per horizontal travel, whether the
    branch turns through the fan's shared corner column.
    """
    fan = ctx.junction_fan_info.get((edge.source, edge.target, edge.line_id))
    if fan is None or len(frame.line_ids) != 1:
        return None
    sx, sy = src.x, src.y
    lead, lx0, mid_y = frame.lead, frame.lx0, frame.mid_y
    pos_i, pos_n = fan
    stand_off: float | None = None
    corridor = ctx.fan_corridors.get(edge.source)
    if (
        channel_y is None
        and corridor is not None
        and corridor.band_y is not None
        and ((corridor.band_y < tgt.y) if frame.is_top else (corridor.band_y > tgt.y))
    ):
        # Drop into the fan's shared traverse band, so this branch and its
        # wrap siblings turn at one Y rather than a few px apart; a band on
        # the target box's side of its port lies inside the box.
        mid_y = corridor.band_y
    leaving = _perp_entry_source_lanes(ctx, edge, src, frame, sx + lead.sign)
    source_offsets = tuple(
        sorted(leaving(lid) for lid in ctx.graph.station_lines(edge.source))
    )
    if not frame.straight_drop:
        riser = segment_direction((sx, sy), (sx, mid_y)) or lead
        if turns_at_corner(lead):
            # The member draws its riser off the centreline by its source
            # offset, so the centreline sits that far back from the lane
            # the fan's shared column gives this branch.
            lx0 = (
                _fan_corner_x(ctx, src, pos_n, lead)
                + l_shape_stagger(pos_i, pos_n, riser, ctx.offset_step)
                - right_normal_axis_sign(riser) * leaving(edge.line_id)
            )
        else:
            lx0 = sx + lead.sign * outer_lane_radius(
                pos_i + 1, ctx.curve_radius, ctx.offset_step
            )
            if lead is Direction.R:
                lx0 = _v1_corner_x(ctx, src, sx, lx0)
        # The riser's lanes take radii growing from the innermost lane of
        # the turn at the base radius, so every corner rounds in full once
        # that lane stands a base radius clear of the junction.
        inward = -lead.sign * right_normal_axis_sign(riser)
        stand_off = ctx.curve_radius + max(inward * a for a in source_offsets)
    return _PerpEntryFanLead(mid_y, lx0, source_offsets, stand_off)


def _perp_entry_level(
    f: _InterFacts,
    tgt: Station,
    side: PortSide,
    path: CorridorPath,
    channel_y: float | None = None,
) -> CorridorLevel | None:
    """The level a perpendicular entry leaves its source on, where no wrap or
    side-fan traverse takes it.

    Where its lead-in already reaches the landing column, the channel leg
    between them is too short to turn through and it drops straight in
    (:attr:`CorridorLevel.STRAIGHT_DROP`).  Otherwise it runs on its source's
    own level and turns once into the port (:attr:`CorridorLevel.OWN_TRACK`)
    where the source already stands past the channel
    (:func:`_perp_entry_source_beyond_channel`); a fan branch nests its
    staircase with its siblings', so it keeps it."""
    edge, src, n, ctx = f.edge, f.src, f.n, f.ctx
    approach = path.shape
    if abs(tgt.x - src.x) <= COORD_TOLERANCE and src.id in ctx.graph.junctions:
        return None
    if approach is CorridorShape.SIDE_FAN_TRAVERSE:
        return None
    if any(riser is approach for _rx, riser in _entry_wrap_risers(src, tgt, side, ctx)):
        return None
    frame = _perp_entry_frame(edge, src, tgt, n, ctx, side, channel_y)
    fan_lead = _perp_entry_fan_lead(
        edge,
        src,
        tgt,
        ctx,
        frame,
        channel_y,
        lambda travel: (
            path.fan_turns is not None
            and path.fan_turns[travel] is CorridorShape.FAN_CORNER
        ),
    )
    lx0 = frame.lx0 if fan_lead is None else fan_lead.lx0
    if abs(lx0 - frame.final_x) <= ctx.curve_radius:
        return CorridorLevel.STRAIGHT_DROP
    if fan_lead is not None:
        return None
    if _perp_entry_source_beyond_channel(
        src,
        tgt,
        frame.tgt_sec,
        frame.final_x,
        frame.mid_y,
        frame.lead,
        n,
        ctx,
        is_top=frame.is_top,
    ):
        return CorridorLevel.OWN_TRACK
    return None


def _perp_entry_l_geometry(
    edge: Edge,
    src: Station,
    tgt: Station,
    n: int,
    ctx: _RoutingCtx,
    side: PortSide,
    channel_y: float | None = None,
    *,
    planned: bool = False,
) -> _PerpEntryLGeometry | None:
    """Resolve the centreline shared by perpendicular-entry planning and emission.

    A short horizontal lead-in lets the transition from any preceding horizontal
    edge (e.g. exit -> junction) curve smoothly into a vertical drop, then a
    trunk run in the inter-row gap outside the target section turns cleanly into
    the port::

        (sx,sy) -> (lx, sy) -> (lx, hy) -> (tx, hy) -> (tx, ty)

    That is the bundle's reference centreline; every co-travelling line is fanned
    as a per-leg offset of it (rigid for an LR/RL drop, tapering into a TB/BT
    trunk), mirroring how LEFT entry ports receive a vertical run in the
    inter-column gap.

    The shape is chosen from, in order: wrapping past the box when the feeder
    approaches from the entry's far side, a direct traverse-then-turn when a
    junction fan branch can clear every other section, a collapsed drop when the
    lead-in already reaches the landing column, else the full staircase.

    *channel_y* pins ``hy``; without it the channel is derived from the gap the
    source's own row names, which a source standing off the section grid does
    not have.  Returns ``None`` for a junction standing in the port's own
    column, whose straight drop (:func:`_perp_entry_junction_straight_drop`)
    carries no fan to lay a centreline for.

    *planned* says an exit-turn plan owns the source turn, which is what
    decides whether the corridors are settled after the fact or stated here.
    """
    if abs(tgt.x - src.x) <= COORD_TOLERANCE and src.id in ctx.graph.junctions:
        return None
    frame = _perp_entry_frame(edge, src, tgt, n, ctx, side, channel_y)
    is_top, mid_y, lx0 = frame.is_top, frame.mid_y, frame.lx0
    sx, sy = src.x, src.y
    tx, ty = tgt.x, tgt.y
    tgt_sec, lead, seated_in_gap = frame.tgt_sec, frame.lead, frame.seated_in_gap
    line_ids, edge_by_line = frame.line_ids, frame.edge_by_line

    # Anchor the centreline on the bundle's reference line (source offset 0) and
    # fan every co-travelling line as a per-leg offset of it, so each corner
    # radius is derived from the turn geometry rather than hand-signed.  The
    # source-side legs carry the source fan offset and the final drop the target
    # offset (transition_leg below), so the bundle tapers when they differ.
    def src_geom_leaving(toward_x: float) -> Callable[[str], float]:
        return _perp_entry_source_lanes(ctx, edge, src, frame, toward_x)

    fan_lead = _perp_entry_fan_lead(
        edge,
        src,
        tgt,
        ctx,
        frame,
        channel_y,
        lambda travel: turns_at_fan_corner(ctx.graph, edge, travel),
    )
    fan_source_offsets: tuple[float, ...] | None = None
    stand_off: float | None = None
    if fan_lead is not None:
        mid_y, lx0 = fan_lead.mid_y, fan_lead.lx0
        fan_source_offsets, stand_off = fan_lead.source_offsets, fan_lead.stand_off

    final_x = frame.final_x

    # A feeder standing on the far side of the target from its port cannot turn
    # straight in without ploughing through the box; carry past one side, cross
    # to the channel beyond the port's own edge, and come back in over it.
    boundary_y = (
        _perp_entry_channel_y(ctx, tgt_sec, side) if tgt_sec is not None else ty
    )
    approach = decided_shape(ctx.graph, edge, PERP_ENTRY_SHAPES)
    level = decided_level(ctx.graph, edge)
    wrap_x = next(
        (
            rx
            for rx, riser_side in _entry_wrap_risers(src, tgt, side, ctx)
            if riser_side is approach
        ),
        None,
    )

    points: tuple[tuple[float, float], ...]
    if wrap_x is not None:
        points = (
            (sx, sy),
            (wrap_x, sy),
            (wrap_x, boundary_y),
            (final_x, boundary_y),
            (final_x, ty),
        )
        transition_leg = 3
    elif approach is CorridorShape.SIDE_FAN_TRAVERSE:
        points = ((sx, sy), (final_x, sy), (final_x, ty))
        transition_leg = 1
    # A source standing in the landing column has no lead-in, only the drop.
    elif level is CorridorLevel.STRAIGHT_DROP:
        lead_in = () if abs(final_x - sx) <= COORD_TOLERANCE else ((final_x, sy),)
        points = ((sx, sy), *lead_in, (final_x, ty))
        transition_leg = len(lead_in)
    else:
        if planned:
            # A planned turn axis, and the channel leg hanging off it, are
            # frozen against the settlement that holds a drawn run inside its
            # corridor's clearance, so the centreline states that seat itself.
            lane_offsets = tuple(src_geom_leaving(lx0)(lid) for lid in line_ids)
            riser_sign = right_normal_axis_sign(_leg_direction((sx, sy), (sx, mid_y)))
            lx0 = _perp_entry_seated_corridor(
                ctx,
                src,
                tgt,
                lx0,
                tuple(riser_sign * offset for offset in lane_offsets),
                axis=0,
                run_start=sy,
                run_end=mid_y,
            )
            channel_direction = segment_direction((lx0, mid_y), (final_x, mid_y))
            assert channel_direction is not None
            channel_sign = right_normal_axis_sign(channel_direction)
            # A line fed into the port from more than one source runs each lone
            # feed's leg on the lane it holds at the port: the feeds share it.
            feeds = [
                e for e in ctx.graph.edges_to(edge.target) if e.line_id in line_ids
            ]
            if len(line_ids) == 1 and len(feeds) > 1:
                mid_y += channel_sign * (
                    _get_offset(ctx, edge.target, line_ids[0]) - lane_offsets[0]
                )
            mid_y = _perp_entry_seated_corridor(
                ctx,
                src,
                tgt,
                mid_y,
                tuple(channel_sign * offset for offset in lane_offsets),
                axis=1,
                run_start=lx0,
                run_end=final_x,
            )
        if stand_off is not None:
            lx0 = sx + lead.sign * max(lead.sign * (lx0 - sx), stand_off)
        if level is CorridorLevel.OWN_TRACK:
            points = ((sx, sy), (final_x, sy), (final_x, ty))
            transition_leg = 1
        else:
            points = (
                (sx, sy),
                (lx0, sy),
                (lx0, mid_y),
                (final_x, mid_y),
                (final_x, ty),
            )
            transition_leg = 3
    first_leg_end = points[1] if abs(points[1][1] - sy) <= COORD_TOLERANCE else (sx, sy)
    members = _perp_entry_bundle_members(
        edge,
        tgt_sec,
        tx,
        final_x,
        line_ids,
        edge_by_line,
        src_geom=src_geom_leaving(first_leg_end[0]),
        ctx=ctx,
        side=side,
    )
    record = _perp_entry_l_record(
        points,
        tuple(members),
        transition_leg,
        edge.line_id,
        fan_source_offsets,
    )
    return replace(
        record,
        seated_in_gap=seated_in_gap,
        landing_anchors=_perp_entry_turn_anchors(
            ctx, edge, tgt, tgt_sec, points, is_top
        ),
    )


def _perp_entry_turn_anchors(
    ctx: _RoutingCtx,
    edge: Edge,
    tgt: Station,
    tgt_sec: Section | None,
    points: tuple[tuple[float, float], ...],
    is_top: bool,
) -> tuple[float, ...]:
    """Landing offsets the final corner into TOP/BOTTOM entry *tgt* anchors on.

    The corner's lane takes its radius among every line of the port turning
    into it the same way: those whose sources (a merge's feeders) lie behind
    their own landing lanes along the corner's approach.
    """
    if len(points) < 3:
        return ()
    heading = segment_direction(points[-3], points[-2])
    final_x = points[-1][0]
    graph = ctx.graph
    feeds = list(graph.edges_to(tgt.id))
    feeds += [
        e
        for f in feeds
        if f.source in ctx.merge.entry_port_for
        for e in graph.edges_to(f.source)
        if e.line_id == f.line_id
    ]
    anchors = []
    for lid in dict.fromkeys(f.line_id for f in feeds):
        landing = _perp_entry_landing_x(ctx, edge, tgt_sec, tgt.x, lid)
        if landing is not None and any(
            f.line_id == lid
            and segment_direction((graph.stations[f.source].x, 0.0), (landing, 0.0))
            is heading
            for f in feeds
        ):
            anchors.append((-1.0 if is_top else 1.0) * (landing - final_x))
    return tuple(anchors)


def _perp_entry_turn_is_planned(
    edge: Edge, family_id: RouteFamilyId, ctx: _RoutingCtx
) -> bool:
    """Whether an exit-turn plan owns *edge*'s turn as *family_id*."""
    if ctx.exit_turns is None:
        return False
    membership = ctx.exit_turns.membership_for_edge(edge)
    return (
        membership is not None
        and membership.axis is not None
        and membership.assignment is not None
        and membership.assignment.planned_family_id is family_id
    )


def _route_entry_l_shape(
    edge: Edge,
    src: Station,
    tgt: Station,
    n: int,
    ctx: _RoutingCtx,
    side: PortSide,
    channel_y: float | None = None,
) -> RoutedPath:
    """Staircase route into a TOP or BOTTOM (*side*) entry port, fanned along
    one centreline: the trunk run in the inter-row gap beyond the port's edge
    turns into the port.

    The shape is :func:`_perp_entry_l_geometry`; a junction standing in the
    port's own column travels that column instead, with no fan.
    """
    family_id = (
        RouteFamilyId.TOP_ENTRY_L_SHAPE
        if side is PortSide.TOP
        else RouteFamilyId.BOTTOM_ENTRY_L_SHAPE
    )
    geometry = _perp_entry_l_geometry(
        edge,
        src,
        tgt,
        n,
        ctx,
        side,
        channel_y,
        planned=_perp_entry_turn_is_planned(edge, family_id, ctx),
    )
    if geometry is None:
        straight_drop_route = _perp_entry_junction_straight_drop(edge, src, tgt, ctx)
        assert straight_drop_route is not None
        return straight_drop_route
    return _perp_entry_finish_route(edge, geometry, ctx)


def _bottom_entry_below_channel_y(ctx: _RoutingCtx, tgt_sec: Section) -> float:
    """Y of the routing channel just below a BOTTOM-entry target's box.

    A BOTTOM entry is reached from below, so the rise into the port departs
    from a channel that clears the target section's own bottom edge.  Unlike
    the TOP-entry channel there is no header badge to clear on this side, so
    the plain route-clearance offset is enough.
    """
    return header_corridor_y(
        ctx.graph,
        tgt_sec.grid_row,
        below=True,
        base_radius=ctx.curve_radius,
        default=tgt_sec.bbox_y + tgt_sec.bbox_h,
    )


def _left_exit_left_entry_drop_column(
    edge: Edge, src: Station, tgt: Station, ctx: _RoutingCtx
) -> tuple[float, list[float]]:
    """The descent column a LEFT-exit-to-LEFT-entry drop finally stands on, and
    the lane each of its lines takes down it.

    The column is derived from the leftmost of the two boxes' left edges, which
    over-states what the corridor crossing that margin actually charges, so the
    bundle is seated in its corridor clearance
    (:func:`seat_bundle_in_corridor_clearance`).  Seating it here lets a plan
    naming this axis and the drawn descent stand on one column, the way the
    far-side wrap's seated descent does for the far-side loop.
    """
    src_col = _resolve_section_col(ctx.graph, src)
    tgt_col = _resolve_section_col(ctx.graph, tgt)
    left_edge = min(
        col_left_edge(ctx.graph, src_col, default=src.x),
        col_left_edge(ctx.graph, tgt_col, default=tgt.x),
    )
    channel_x = min(left_edge, src.x, tgt.x) - ctx.curve_radius - ctx.offset_step
    members, _src_center, _tgt_center = gather_tapered_bundle(ctx, edge)
    sign = right_normal_axis_sign(Direction.D if tgt.y > src.y else Direction.U)
    lanes = [channel_x + offset * sign for _e, _lid, _so, offset in members]
    seat = seat_bundle_in_corridor_clearance(
        ctx.graph,
        axis=0,
        section_ids=section_ids_of_stations(ctx.graph, src, tgt),
        lanes=lanes,
        run_start=min(src.y, tgt.y),
        run_end=max(src.y, tgt.y),
    )
    return channel_x + seat, [lane + seat for lane in lanes]


def _left_entry_descent_x(
    ctx: _RoutingCtx, anchor_x: float, n_outer: int, signed_delta: float = 0.0
) -> float:
    """Descent-channel X for a LEFT-entry bundle, left of *anchor_x*.

    Places the bundle ``base_gap`` (curve radius + one offset step) left of
    *anchor_x*, bumping further when that gap would bring the bundle's
    innermost line within ``SECTION_ROUTE_CLEARANCE`` of the edge.  Callers
    pass the per-line stagger as *signed_delta* (``+delta`` when the channel
    sits on the bundle's right, ``-delta`` when on its left) to keep the
    concentric-corner handedness local to each handler.
    """
    return _left_descent_x(
        ctx.curve_radius, ctx.offset_step, anchor_x, n_outer, signed_delta
    )


def _left_descent_x(
    curve_radius: float,
    offset_step: float,
    anchor_x: float,
    n_outer: int,
    signed_delta: float = 0.0,
) -> float:
    base_gap = curve_radius + offset_step
    max_delta = (n_outer - 1) * offset_step / 2
    extra_clearance = max(0.0, SECTION_ROUTE_CLEARANCE - (base_gap - max_delta))
    return anchor_x - base_gap - extra_clearance + signed_delta


def _right_entry_descent_x(
    ctx: _RoutingCtx, anchor_x: float, n_outer: int, signed_delta: float = 0.0
) -> float:
    """Descent-channel X for a RIGHT-entry bundle, right of *anchor_x*.

    The mirror of :func:`_left_entry_descent_x`: places the bundle ``base_gap``
    right of *anchor_x*, bumping further when that gap would bring the bundle's
    innermost line within ``SECTION_ROUTE_CLEARANCE`` of the edge.
    """
    base_gap = ctx.curve_radius + ctx.offset_step
    max_delta = (n_outer - 1) * ctx.offset_step / 2
    extra_clearance = max(0.0, SECTION_ROUTE_CLEARANCE - (base_gap - max_delta))
    return anchor_x + base_gap + extra_clearance + signed_delta


def _v1_corner_x(ctx: _RoutingCtx, src: Station, sx: float, corner_x: float) -> float:
    """Push *corner_x* right so the source-side V1 channel keeps
    ``SECTION_ROUTE_CLEARANCE`` from the source section's right edge.

    When the source station sits at its section's right edge (e.g. a
    right-side exit port), the default lead-in lands the closest line only
    ~curve_radius past the edge, which reads as flush.  A junction source
    already offset past the edge yields a zero bump.
    """
    src_section = ctx.graph.sections.get(src.section_id) if src.section_id else None
    if src_section and src_section.bbox_w > 0:
        section_right = src_section.bbox_x + src_section.bbox_w
    else:
        section_right = sx
    current_gap = sx + ctx.curve_radius - section_right
    return corner_x + max(0.0, SECTION_ROUTE_CLEARANCE - current_gap)


def _fan_corner_run(ctx: _RoutingCtx, pos_n: int) -> float:
    """Run from a fan's source to the centreline of its first corner column.

    A fan lays its centreline down the middle of the bundle, so its lanes sit
    half a bundle width either side.  Standing the centreline off by the base
    radius plus that half width puts the nearest lane a full base radius clear of
    the source, which is what every lane's arc is anchored on.
    """
    return ctx.curve_radius + bundle_width(pos_n, ctx.offset_step) / 2


def _fan_stand_off_x(
    ctx: _RoutingCtx, src: Station, pos_n: int, horizontal: Direction
) -> float:
    """Nearest column a bundle of *pos_n* lines may turn in leaving *src*.

    The base radius plus half the bundle width puts the nearest lane's arc a
    full radius clear of the source; a source sitting on its section's own edge
    is stood off further so the channel does not read as flush against the box.
    """
    sign = 1.0 if horizontal is Direction.R else -1.0
    near = _section_right_edge if sign > 0 else _section_left_edge
    near_edge = near(ctx.graph, src)
    edge_gap = sign * (src.x + sign * ctx.curve_radius - near_edge)
    return (
        src.x
        + sign * _fan_corner_run(ctx, pos_n)
        + sign * max(0.0, SECTION_ROUTE_CLEARANCE - edge_gap)
    )


def _fan_corner_x(
    ctx: _RoutingCtx,
    src: Station,
    pos_n: int,
    horizontal: Direction,
    *,
    facts: _InterFacts | None = None,
) -> float:
    """The column every branch of one junction fan turns through.

    Each branch's channel is a signed rank offset from this single column
    (:func:`l_shape_stagger`), so the descent-X order across the fan is in phase
    with the lead-in Y order only while every branch resolves the column
    identically -- and one fan's branches are claimed by different handler
    families (U-bypass, entry wrap), which is why the column is resolved here
    rather than per family.  Centred on the inter-column gap the branches
    descend in, but never nearer the source than its own stand-off, and for a
    rightward fan outside every stacked RIGHT wrap the branches pass
    (:func:`_stacked_wrap_clearance_x`).
    """
    if facts is not None:
        ctx, src = facts.ctx, facts.src
    stand_off = _fan_stand_off_x(ctx, src, pos_n, horizontal)
    src_col, src_row = (
        facts.section_colrow(src)
        if facts is not None
        else _resolve_section_colrow(ctx.graph, src)
    )
    if src_col is None:
        return stand_off
    rightward = horizontal is Direction.R
    if rightward:
        wrap_clear = _stacked_wrap_clearance_x(ctx, src, PortSide.RIGHT)
        if wrap_clear is not None:
            stand_off = max(stand_off, wrap_clear + (pos_n - 1) * ctx.offset_step / 2)
    src_sec = resolve_section(ctx.graph, src, prefer_upstream=False)
    slot = _gap_channel_base(
        ctx.graph,
        src_col if rightward else src_col - 1,
        src_row,
        pos_n,
        ctx.offset_step,
        anchor_section_id=src_sec.id if src_sec is not None else None,
        anchor_side=PortSide.RIGHT if rightward else PortSide.LEFT,
        split_face=_fan_split_face(ctx, src, horizontal),
    )
    return max(stand_off, slot) if rightward else min(stand_off, slot)


def _gridded_cell(graph: MetroGraph, station: Station) -> tuple[int, int]:
    """*station*'s grid ``(col, row)``, for a port or junction of a placed section."""
    col, row = _resolve_section_colrow(graph, station)
    assert col is not None and row is not None, station.id
    return col, row


def _stacked_wrap_clearance_x(
    ctx: _RoutingCtx,
    src: Station,
    side: PortSide,
) -> float | None:
    """The X one offset step outside the stacked *side*-exit-to-*side*-entry
    wraps of *src*'s column that the branches leaving *src* pass, or ``None``.

    Such a wrap bows out past the column's *side* face on its own descent, on
    the lanes nearest the boxes that branches leaving the column on that side
    would also take.  The branches pass it when the wrap's span between its
    ports meets the span from *src* to its branches' targets, read from the
    placed stations: a column stacks its own sections, so grid rows in
    different columns need not share a Y and cannot tell this.  They then nest
    outside the wrap's bundle, so they neither share a lane with it nor cross
    the wrap's lead-out and lead-in runs.  A RIGHT wrap's outermost lane comes
    from its descent (:func:`_right_entry_descent_x`), a LEFT one's from the
    column its drop stands on (:func:`_left_exit_left_entry_drop_column`).  A
    source with no grid column stacks with no wrap.
    """
    graph = ctx.graph
    src_col, _src_row = _resolve_section_colrow(graph, src)
    target_ys = [
        graph.station_for_edge_target(edge).y for edge in graph.edges_from(src.id)
    ]
    reach_lo, reach_hi = min(src.y, *target_ys), max(src.y, *target_ys)
    step = ctx.offset_step
    outward = 1.0 if side is PortSide.RIGHT else -1.0
    outer: list[float] = []
    seen: set[tuple[str, str]] = set()
    for edge in graph.edges:
        if (edge.source, edge.target) in seen:
            continue
        seen.add((edge.source, edge.target))
        exit_port = graph.ports.get(edge.source)
        entry_port = graph.ports.get(edge.target)
        if (
            exit_port is None
            or entry_port is None
            or exit_port.is_entry
            or not entry_port.is_entry
            or exit_port.side is not side
            or entry_port.side is not side
        ):
            continue
        wrap_src, wrap_tgt = graph.edge_endpoints(edge)
        exit_col, exit_row = _gridded_cell(graph, wrap_src)
        entry_col, entry_row = _gridded_cell(graph, wrap_tgt)
        if (
            exit_row == entry_row
            or exit_col != src_col
            or entry_col != src_col
            or max(wrap_src.y, wrap_tgt.y) < reach_lo
            or min(wrap_src.y, wrap_tgt.y) > reach_hi
        ):
            continue
        if side is PortSide.RIGHT:
            _i, n = ctx.bundle_info.get(
                (edge.source, edge.target, edge.line_id), (0, 1)
            )
            lane = _right_entry_descent_x(ctx, wrap_tgt.x, n) + (n - 1) * step / 2
        else:
            _x, lanes = _left_exit_left_entry_drop_column(edge, wrap_src, wrap_tgt, ctx)
            lane = min(lanes)
        outer.append(outward * lane)
    if not outer:
        return None
    return outward * (max(outer) + step)


def _bypass_split_face(
    graph: MetroGraph,
    branches: Iterable[tuple[Station, Station]],
    col: int | None,
    row: int | None,
    travel: Direction,
) -> float | None:
    """Near face of the section a bundle leaving grid cell (*col*, *row*)
    along *travel* stays in its row up to, or ``None``.

    An occupied next column bounds an ordinary two-sided gap the bundle centres
    in, so only an empty one gives a face.  The *branches* turn as one bundle,
    so the face is the nearest across all of them, and a branch whose target
    lies short of the bypassed section holds the bundle back to that target.
    """
    sign = travel.sign
    if col is None or row is None or _sections_in_col(graph, col + int(sign), row):
        return None

    def faces(sec: Section) -> tuple[float, float]:
        """*sec*'s near and far faces along *travel*."""
        lo, hi = section_bbox_span(sec, "x")
        return (lo, hi) if sign > 0 else (hi, lo)

    starts: list[float] = []
    targets: list[float] = []
    obstacles: list[float] = []
    for src, tgt in branches:
        src_sec = resolve_section(graph, src, prefer_upstream=False)
        tgt_sec = resolve_section(graph, tgt, prefer_upstream=False)
        if src_sec is None or tgt_sec is None:
            return None
        start = faces(src_sec)[1]
        starts.append(start)
        targets.append(faces(tgt_sec)[0])
        obstacles += [
            near
            for sec in graph.sections.values()
            for near, far in [faces(sec)]
            if sign * (far - near) > 0
            and sec is not src_sec
            and sec is not tgt_sec
            and grid_spans_overlap(section_row_span(sec), (row, row))
            and sign * (far - start) > 0
            and sign * (tgt.x - near) > 0
        ]
    if not obstacles:
        return None
    face = min([*obstacles, *targets], key=lambda x: sign * x)
    if any(sign * (face - start) <= 0 for start in starts):
        return None
    return face


def _fan_column_is_shared(ctx: _RoutingCtx, src: Station, travel: Direction) -> bool:
    """Whether junction *src*'s fan turns through :func:`_fan_corner_x` rather
    than beside its source.

    Every branch of one fan has to resolve the same column, and a stacked RIGHT
    wrap the fan passes forces that column even where no split face does.
    """
    return _fan_split_face(ctx, src, travel) is not None or (
        travel is Direction.R
        and _stacked_wrap_clearance_x(ctx, src, PortSide.RIGHT) is not None
    )


def _fan_split_face(ctx: _RoutingCtx, src: Station, travel: Direction) -> float | None:
    """:func:`_bypass_split_face` of every branch of junction *src*'s fan."""
    graph = ctx.graph
    branches = (
        (src, graph.station_for_edge_target(ctx.edge_by_key[key]))
        for key in ctx.junction_fan_info
        if key[0] == src.id
    )
    return _bypass_split_face(
        graph, branches, *_resolve_section_colrow(graph, src), travel
    )


def _gap1_split_face(f: _InterFacts, travel: Direction) -> float | None:
    """:func:`_bypass_split_face` of the bypasses sharing *f*'s source-side
    channel: those leaving the same column and row the same way, which
    :func:`_compute_bypass_gap_indices` stacks around one base."""
    ctx, graph = f.ctx, f.graph
    branches = (
        (src, tgt)
        for key in ctx.bypass_gap_idx
        for src, tgt in [graph.edge_endpoints(ctx.edge_by_key[key])]
        if _resolve_section_colrow(graph, src) == (f.src_col, f.src_row)
        and (tgt.x - src.x > 0) == (travel.sign > 0)
    )
    return _bypass_split_face(graph, branches, f.src_col, f.src_row, travel)


def fan_corner_offsets(
    ctx: _RoutingCtx,
    edge: Edge,
    n: int,
    first_turn: Sequence[tuple[float, float]],
) -> list[float]:
    """The signed offsets of the *n*-line fan slots that turn with *edge*, in
    the frame of the centreline leg *first_turn*: a slot held by a line running
    straight on through the junction sizes no corner.  A branch outside any
    junction fan anchors on its whole *n*-line bundle.
    """
    fan = ctx.junction_fan_info.get((edge.source, edge.target, edge.line_id))
    turn = segment_direction(*first_turn)
    if fan is None or turn is None:
        return fan_offsets(n, ctx.offset_step)
    slots = fan_turning_slots(ctx, edge.source) | {fan[0]}
    return [-l_shape_stagger(j, n, turn, ctx.offset_step) for j in sorted(slots)]


def _wrap_fan_geometry(
    ctx: _RoutingCtx,
    edge: Edge,
    src: Station,
    i: int,
    n: int,
    vertical: Direction,
    *,
    include_fan: bool = True,
) -> tuple[tuple[int, int] | None, int, float, float]:
    """Resolve an entry-wrap's bundle stagger and source-side first corner.

    Unifies the junction fan and the edge's own ``(i, n)`` sub-bundle into one
    stagger: a fanned wrap takes its rank from the shared junction fan (so its
    V1 downturn stays bundled with the junction's other downturning siblings),
    an un-fanned one from its own sub-bundle.  Returns ``(fan, pos_n, delta,
    corner_x)`` -- the fan tuple (or ``None``), the bundle size, this line's
    lateral offset, and the first-corner X (lead-in right of the source, clear
    of its edge).
    """
    fan = (
        ctx.junction_fan_info.get((edge.source, edge.target, edge.line_id))
        if include_fan
        else None
    )
    pos_i, pos_n = fan if fan is not None else (i, n)
    delta = l_shape_stagger(pos_i, pos_n, vertical, ctx.offset_step)
    resolve = _fan_corner_x if fan is not None else _fan_stand_off_x
    corner_x = resolve(ctx, src, pos_n, Direction.R)
    return fan, pos_n, delta, corner_x


def _entry_wrap_run_displacement(
    delta: float, corner_x: float, descent_x: float
) -> float:
    """Signed Y an entry-wrap member sits off its centreline along the
    horizontal channel run.

    The loop's member carries ``-delta`` on the bundle's right-hand normal, so
    which side of the centreline it draws on depends on which way the traverse
    travels.
    """
    run = Direction.R if descent_x >= corner_x else Direction.L
    return -delta * right_normal_axis_sign(run)


@dataclass(frozen=True, slots=True)
class _EntryWrapGeometry:
    pos_n: int
    delta: float
    corner_x: float
    channel_y: float
    descent_x: float
    seam: _SourceSeam


def _entry_wrap_record(
    ctx: _RoutingCtx,
    edge: Edge,
    src: Station,
    *,
    pos_n: int,
    delta: float,
    corner_x: float,
    channel_y: float,
    descent_x: float,
) -> _EntryWrapGeometry:
    """Complete an entry-wrap record from the channels its leaf resolved.

    The loop leaves the source horizontally at the line's own station lateral
    and turns into the corner column, so ``launch_coordinate`` is the source X.
    ``corner_x`` places the bundle's centreline; the member draws its turn one
    stagger off that on the turn leg's normal, which is the column
    ``axis_coordinate`` names.
    """
    from nf_metro.layout.routing.exit_turns import ExitTurnInvariantError

    src_off = _get_offset(ctx, edge.source, edge.line_id)
    try:
        turn_direction = _leg_direction(
            (src.x, src.y + src_off + delta), (src.x, channel_y)
        )
    except ExitTurnInvariantError as e:
        raise ExitTurnInvariantError(
            f"{e} [entry-wrap drop for source {edge.source!r} line {edge.line_id!r}]"
        ) from e
    run_direction = segment_direction((src.x, src.y), (corner_x, src.y))
    if run_direction is None:
        # The corner sits on the source's own column, so there is no lead-out
        # run before the turn: the branch drops straight down the junction
        # column.  A centreline that never turns states only the drop it opens
        # on (the coincident-column bottom-exit seam does the same).
        seam = _SourceSeam(turn_direction, None, None, None)
    else:
        seam = _SourceSeam(
            run_direction,
            turn_direction,
            src.x,
            corner_x - delta * right_normal_axis_sign(turn_direction),
        )
    return _EntryWrapGeometry(pos_n, delta, corner_x, channel_y, descent_x, seam)


def _has_bypass_sibling_to_same_entry(
    edge: Edge,
    entry_port: Station,
    ctx: _RoutingCtx,
) -> bool:
    """Detect whether a sibling merge trunk's bypass shares the V_up gap.

    Mirrors :func:`_has_around_section_sibling` (which lives on the
    trunk side and answers "is there an around-route sharing my gap?").
    Used by the around-section-below route to decide whether the
    V_up channel shares its gap with a bypass bundle (in which case
    the around-route is bundle index 1 in the symmetric layout) or
    has the gap to itself (bundle index 0 of 1).
    """
    if entry_port is None:
        return False
    ep_id = entry_port.id
    # Walk back from the entry port through the merge-junction graph
    # to find the merge junction this entry_port serves.
    for mj_id, mapped_ep in ctx.merge.entry_port_for.items():
        if mapped_ep != ep_id:
            continue
        # mj_id is a merge junction whose entry_port is ours.  Check
        # whether the trunk source feeding it routes via bypass.
        trunk_src = ctx.merge.trunk_source.get(mj_id)
        if trunk_src is None or trunk_src == edge.source:
            continue
        return True
    return False


def _corridor_descent_x(
    ctx: _RoutingCtx, ep_col: int, ep_row: int, delta: float
) -> float | None:
    """X of the inter-column channel just LEFT of the target column.

    The corridor descends the clear gap between ``ep_col - 1`` and
    ``ep_col`` measured at the *target* row, so a wide row-span section in a
    different row does not collapse the gap.  Returns ``None`` when there is no
    column to the left (degenerate; caller falls back to the around-below loop).
    """
    if ep_col <= 0:
        return None
    gap_left, gap_right = column_gap_edges(ctx.graph, ep_col - 1, ep_col, row=ep_row)
    if gap_right <= gap_left:
        return None
    # +delta (not -delta): the L->D corner into this channel is concentric
    # only when vx + r is constant across the bundle.  r_inner shrinks for
    # the +delta (rightmost) line, so that line must sit at the LARGER vx;
    # the opposite sign delaminates the descent corner.
    return centre_inter_column_channel(
        ctx.graph,
        ep_col - 1,
        ep_col,
        row=ep_row,
        offset=delta,
        reserved=ctx.reserved_bands.columns,
    )


def _corridor_is_viable(ctx: _RoutingCtx, src: Station, entry_port: Station) -> bool:
    """Whether the inter-row-gap + inter-column-channel corridor exists.

    Used to route a downward cross-row merge feeder through the clear
    corridor instead of the canvas-bottom loop
    (the around-section-below route).  Requires:

    * a LEFT entry port (the corridor descends just left of the target);
    * the target section sits in a row strictly *below* the source's row
      (a downward cross-row feeder; same-row fan-ins U-route in the gap
      below the row and use their dedicated handler);
    * a clear inter-column channel exists left of the target column.
    """
    if entry_port is None:
        return False
    ep_port = ctx.graph.ports.get(entry_port.id)
    if ep_port is None or ep_port.side != PortSide.LEFT:
        return False
    src_col, src_row = _resolve_section_colrow(ctx.graph, src)
    ep_col, ep_row = _resolve_section_colrow(ctx.graph, entry_port)
    if src_row is None or ep_row is None or src_col is None or ep_col is None:
        return False
    if ep_row <= src_row:
        return False
    return _corridor_descent_x(ctx, ep_col, ep_row, 0.0) is not None


def _descent_rightward_clearable_pierce(
    ctx: _RoutingCtx, x: float, y_lo: float, y_hi: float, exclude: set[str]
) -> bool:
    """True if a vertical channel at *x* over ``[y_lo, y_hi]`` cuts through a
    section interior and can be cleared to its right.

    A zero-margin clear pinned to ``bound_left=x`` only moves the channel when
    it sits strictly inside a box (so a non-trivial rightward shift is exactly
    a pierce); a channel that merely runs near a box edge is not flagged.  This
    mirrors the band the actual divert below uses, so detection and clearing
    agree.
    """
    return (
        _clear_channel_x_in_band(ctx.graph, x, y_lo, y_hi, 0.0, exclude, bound_left=x)
        > x + COORD_TOLERANCE
    )


def _around_below_descent(
    ctx: _RoutingCtx,
    edge: Edge,
    src: Station,
    entry_port: Station,
    i: int,
    n: int,
    channel_y: float | None,
    *,
    include_fan: bool = True,
) -> tuple[int, float, float, float, int | None]:
    """The fan size, member delta, V1 descent X and traverse Y of a loop
    below the target row (:func:`_around_section_below_geometry`), with the
    entry's grid column."""
    # The route shares its first corner with any sibling routes from the same
    # junction (junction_fan_info pivots all outgoing edges through one shared
    # corner; merge-branch edges are excluded, so for the merge case the fan is
    # typically absent and the edge's own bundle position is used).
    _fan, pos_n, delta, corner_x = _wrap_fan_geometry(
        ctx,
        edge,
        src,
        i,
        n,
        Direction.D,
        include_fan=include_fan,
    )

    # Bypass Y below all sections in the column range so the route
    # clears every intervening section (cross_row=True).
    src_col, src_row = _resolve_section_colrow(ctx.graph, src)
    ep_col = _resolve_section_col(ctx.graph, entry_port)
    # Fallbacks if a column can't be resolved (degenerate cases).
    bc_src_col = src_col if src_col is not None else 0
    bc_tgt_col = ep_col if ep_col is not None else bc_src_col
    if channel_y is not None:
        by = channel_y
    else:
        # The bypass bottom is the clearance the lane nearest the boxes above it
        # owes them, and the bundle stacks from its centreline toward that edge,
        # so the whole ladder seats one half-width deeper.  A run settled after
        # the fact would be pushed here anyway; a planned turn leg is frozen
        # against that settlement and so has to state it.
        by = (
            bypass_bottom_y(
                ctx.graph,
                bc_src_col,
                bc_tgt_col,
                bypass_clearance(),
                src_row=src_row,
                cross_row=True,
            )
            + bundle_width(pos_n, ctx.offset_step) / 2
        )
    return pos_n, delta, corner_x, by, ep_col


def _below_shape(
    ctx: _RoutingCtx,
    edge: Edge,
    src: Station,
    entry_port: Station,
    i: int,
    n: int,
    channel_y: float | None = None,
) -> CorridorShape:
    """Whether a loop below the target row descends beside its source, or
    past a box stacked below the source that its V1 channel would cut."""
    _pos_n, _delta, corner_x, by, _ep_col = _around_below_descent(
        ctx, edge, src, entry_port, i, n, channel_y
    )
    exclude = {src.section_id} if src.section_id else set[str]()
    if _descent_rightward_clearable_pierce(ctx, corner_x, src.y, by, exclude):
        return CorridorShape.BELOW_PAST_STACK
    return CorridorShape.BELOW


def _around_section_below_geometry(
    ctx: _RoutingCtx,
    edge: Edge,
    src: Station,
    entry_port: Station,
    i: int,
    n: int,
    channel_y: float | None = None,
    *,
    include_fan: bool = True,
) -> _EntryWrapGeometry:
    """Resolve the seam shared by around-below planning and emission.

    See the around-section-below route for the shape this describes and
    for what *channel_y* overrides.
    """
    sy = src.y
    ex = entry_port.x
    pos_n, delta, corner_x, by, ep_col = _around_below_descent(
        ctx, edge, src, entry_port, i, n, channel_y, include_fan=include_fan
    )

    # Vertical V_up channel sits just left of the target section's bbox.
    ep_section = (
        ctx.graph.sections.get(entry_port.section_id) if entry_port.section_id else None
    )
    if ep_section and ep_section.bbox_w > 0:
        section_left = ep_section.bbox_x
    else:
        section_left = ex

    # V_up X: position the bundle centre within the inter-column gap just
    # left of the target section, using the principled symmetric placement.
    # When a sibling merge-trunk bypass shares this gap, we're bundle 1
    # (rightmost); else we're the sole bundle.
    paired_with_bypass = _has_bypass_sibling_to_same_entry(edge, entry_port, ctx)
    if ep_col is not None and ep_col > 0:
        gap_left, gap_right = column_gap_edges(ctx.graph, ep_col - 1, ep_col)
        bw = bundle_width(pos_n, ctx.offset_step)
        widths = [bw, bw] if paired_with_bypass else [bw]
        bundle_idx = 1 if paired_with_bypass else 0
        vx = symmetric_bundle_midpoint(gap_left, gap_right, widths, bundle_idx)
        # Sanity floor: keep the V_up clear of the target section's left
        # edge when the gap is too narrow for full symmetric placement.
        vx = min(vx, _left_entry_descent_x(ctx, section_left, pos_n))
    else:
        # Fallback for degenerate cases without column info: anchored to the
        # target section's left edge.
        vx = _left_entry_descent_x(ctx, section_left, pos_n)

    # The V1 channel descends from the source row to the bypass bottom.  When
    # it would cut THROUGH a section stacked below the source (one wider than
    # the source, so its box spans the channel), divert the bundle's channel
    # clear of it.  A channel that merely runs near a box edge is left
    # untouched.  The clearance steps past the box far enough to also miss any
    # LEFT-entry wrap hugging that section's right edge (box_right +
    # curve_radius), so a line the descent shares with such a wrap reads as a
    # distinct corridor, not two near-parallel tracks.
    exclude = {src.section_id} if src.section_id else set[str]()
    if decided_shape(ctx.graph, edge, BELOW_SHAPES) is CorridorShape.BELOW_PAST_STACK:
        clearance = (
            SECTION_ROUTE_CLEARANCE + ctx.curve_radius + EDGE_TO_BUNDLE_CLEARANCE
        )
        corner_x = _clear_channel_x_in_band(
            ctx.graph, corner_x, sy, by, clearance, exclude, bound_left=corner_x
        )

    if channel_y is not None:
        # ``by`` holds the level the branch feeders drop onto and the gap was
        # reserved to hold, but the wrap's channel Y is the bundle centreline,
        # which this member draws ``delta`` off.  Seat the
        # centreline the other way so the trunk's own track lands on that level.
        by -= _entry_wrap_run_displacement(delta, corner_x, vx)

    return _entry_wrap_record(
        ctx,
        edge,
        src,
        pos_n=pos_n,
        delta=delta,
        corner_x=corner_x,
        channel_y=by,
        descent_x=vx,
    )


def _gap_above_channel_y(ctx: _RoutingCtx, tgt_row: int) -> float:
    """Y of the traverse a route runs in the band ABOVE *tgt_row*.

    Below another row the traverse centres in the inter-row gap.  The topmost
    row has no gap above it, only canvas headroom, which the canvas grows to
    fit once everything is drawn (``_canvas_placement``); there the traverse
    runs clear of every header badge in the row (:func:`gap_above_channel_y`).
    """
    return gap_above_channel_y(
        ctx.graph, tgt_row, ctx.curve_radius, ctx.reserved_bands.rows.at(tgt_row)
    )


def gap_above_channel_y(
    graph: MetroGraph,
    tgt_row: int,
    curve_radius: float,
    reserved: ReservedBand | None,
) -> float:
    """:func:`_gap_above_channel_y` from placement, the band holding
    *reserved* corridors."""
    gap_top, gap_bottom = gap_above_row(graph, tgt_row)
    if not section_lies_before(graph, "y", tgt_row):
        return gap_bottom - inter_row_header_clearance(curve_radius) - curve_radius
    return _center_inter_row_channel(gap_top, gap_bottom, reserved=reserved)


def _gap_above_band_fits(graph: MetroGraph, tgt_row: int) -> bool:
    """Whether the band above *tgt_row* is an inter-row gap a route may traverse.

    The gap holds a run only when it clears both the upper row's bottom edge and
    the target row's header badge (:func:`_inter_row_band_fits`); otherwise a
    centred run grazes one of them.  Above the topmost row there is no gap, only
    canvas headroom over the whole map, so this is False there.
    """
    return section_lies_before(graph, "y", tgt_row) and _inter_row_band_fits(
        *gap_above_row(graph, tgt_row)
    )


def _gap_above_holds_run(graph: MetroGraph, tgt_row: int) -> bool:
    """Whether a run may take the band above *tgt_row* by its width: an
    inter-row gap that fits it (:func:`_gap_above_band_fits`), or the canvas
    headroom above the topmost row, which grows to fit."""
    return not section_lies_before(graph, "y", tgt_row) or _gap_above_band_fits(
        graph, tgt_row
    )


def _takes_gap_above(f: _InterFacts, fits: Callable[[_InterFacts], bool]) -> bool:
    """Whether a wrap into *f*'s entry traverses the band above the target row:
    as the approach record says, else where the leaf *fits* it.  Above the
    topmost row the headroom is no band of its own, so an unrecorded connector
    takes it only to join another connector into its entry recorded above.

    Raises:
        RuntimeError: a connector recorded round above whose leaf does not
            fit the band.
    """
    side = _recorded_side(f.graph, f.edge)
    if side == "above":
        if not fits(f):
            raise RuntimeError(
                f"{f.edge.source}->{f.edge.target} ({f.edge.line_id}) is planned "
                "round above its entry's band, which its wrap cannot traverse"
            )
        return True
    if side == "below":
        return False
    assert f.tgt_row is not None
    if not section_lies_before(f.graph, "y", f.tgt_row):
        return any(
            (other.source, other.target) != (f.edge.source, f.edge.target)
            and _recorded_side(f.graph, other) == "above"
            for other in f.graph.edges_to(f.edge.target)
        )
    return fits(f)


def _right_entry_gap_above_is_clear(f: _InterFacts) -> bool:
    """Whether a RIGHT-entry feed from above uses the band above the target
    row (:func:`_takes_gap_above`, :func:`_right_entry_gap_above_fits`)."""
    return _takes_gap_above(f, _right_entry_gap_above_fits)


def _right_entry_gap_above_fits(f: _InterFacts) -> bool:
    """Whether a RIGHT-entry feed fits the band above the target row.

    The route runs its long horizontal in that band, then drops straight down
    the RIGHT side of the target column into the port.  The band must hold the
    run (:func:`_gap_above_holds_run`), and the horizontal must cross no
    section interior between the source and the target's right edge.
    """
    graph, src, entry_port, tgt_row = f.graph, f.src, f.tgt, f.tgt_row
    assert tgt_row is not None
    if not _gap_above_holds_run(graph, tgt_row):
        return False
    gy = _gap_above_channel_y(f.ctx, tgt_row)

    ep_section = (
        graph.sections.get(entry_port.section_id) if entry_port.section_id else None
    )
    section_right = (
        ep_section.bbox_x + ep_section.bbox_w
        if ep_section and ep_section.bbox_w > 0
        else entry_port.x
    )
    # Horizontal run spans the source X out to just past the target's right
    # edge (where the descent channel sits).  Exclude the source and target
    # sections themselves.
    return not f.h_segment_crosses_other_section(src.x, section_right, gy)


def _left_entry_gap_above_is_clear(f: _InterFacts) -> bool:
    """Whether a LEFT-entry feed from above uses the band above the target
    row (:func:`_takes_gap_above`, :func:`_left_entry_gap_above_fits`)."""
    return _takes_gap_above(f, _left_entry_gap_above_fits)


def _left_entry_gap_above_fits(f: _InterFacts) -> bool:
    """Whether a LEFT-entry feed fits the band above the target row.

    The mirror of :func:`_right_entry_gap_above_fits`.  The route leads out
    right of the source, drops into the band just above the target row, runs
    LEFTWARD along it, then drops down the LEFT (outward) side of the target
    column into the port.  The band must hold the run
    (:func:`_gap_above_holds_run`), and none of the three moving legs may cross
    another section interior: the source-side descent (a source stacked above a
    *wider* neighbour would drop into it), the band traverse, and the
    target-side descent.
    """
    graph, src, tgt, ctx = f.graph, f.src, f.tgt, f.ctx
    assert f.tgt_row is not None
    if not _gap_above_holds_run(graph, f.tgt_row):
        return False
    gy = _gap_above_channel_y(ctx, f.tgt_row)
    _fan, pos_n, _delta, corner_x = _wrap_fan_geometry(
        ctx, f.edge, src, f.i, f.n, Direction.D
    )
    vx = _left_entry_descent_x(ctx, tgt.x, pos_n)
    if f.v_segment_crosses_other_section(corner_x, src.y, gy):
        return False
    if f.v_segment_crosses_other_section(vx, gy, tgt.y):
        return False
    return not f.h_segment_crosses_other_section(vx, src.x, gy)


def _source_is_boxed_fanout_junction(f: _InterFacts) -> bool:
    """Whether the edge's source is a fan-out junction boxed by a packed cell-mate.

    The band-hop only rescues a straddling fan-out whose exit-side cell-mate
    traps it; a plain fan-out (no pack) reaches its clear column via the
    gap-above path or the around-below dive.  The fan-out fact is the graph's
    own (:meth:`MetroGraph.is_fanout_junction`), the one the lane plan's
    approach record reads for the same hop.
    """
    return boxed_fanout_junction(
        f.graph, f.edge.source, f.graph.is_fanout_junction(f.edge.source)
    )


def _exit_side_pack_gap_midpoint(f: _InterFacts) -> float | None:
    """Midpoint of the gap between the source section and its exit-side cell-mate.

    The band-hop leads horizontally out of the junction into this gap before
    turning down, so the departure curves in the clear inter-cell gap rather
    than kinking at a right angle against the source section's edge.  Returns
    ``None`` when the source section or its exit-side cell-mate is unresolvable.
    """
    graph, src = f.graph, f.src
    source = resolve_section(graph, src)
    if source is None or source.bbox_w <= 0:
        return None
    source_right = source.bbox_x + source.bbox_w
    cellmate_left: float | None = None
    for members in graph.cell_packs.values():
        if source.id not in members:
            continue
        for other_id in members:
            other = graph.sections.get(other_id)
            if other is None or other.bbox_w <= 0 or other.id == source.id:
                continue
            if other.bbox_x <= source_right + COORD_TOLERANCE:
                continue  # cell-mate is not on the exit (right) side
            if cellmate_left is None or other.bbox_x < cellmate_left:
                cellmate_left = other.bbox_x
    if cellmate_left is None:
        return None
    return (source_right + cellmate_left) / 2


class _BandHopGeometry(NamedTuple):
    """A LEFT-entry band-hop's two channel Ys, three column Xs, and fan stagger.

    ``band0_y``/``band1_y`` are the bands just below the source row and just
    above the target row; ``lead_x`` is where the branch turns down into band0
    after leading out of the junction; ``corner_x`` is the descent column clear
    through the rows between the bands; ``vx`` is the target-side descent X;
    ``pos_n``/``delta`` are the source fan's bundle size and this line's offset.
    """

    band0_y: float
    band1_y: float
    lead_x: float
    corner_x: float
    vx: float
    pos_n: int
    delta: float


def _band_hop_geometry(f: _InterFacts) -> _BandHopGeometry | None:
    """Resolve a LEFT-entry band-hop's channels, columns, and fan.

    Returns ``None`` when either band is missing/too narrow, the two bands are
    not separated by an intervening row, or no clear descent column exists left
    of the source within the trap.
    """
    graph, src, tgt, ctx = f.graph, f.src, f.tgt, f.ctx
    assert f.src_row is not None and f.tgt_row is not None
    band0_top, band0_bottom = gap_above_row(graph, f.src_row + 1)
    band1_top, band1_bottom = gap_above_row(graph, f.tgt_row)
    # Both bands must clear the edge above and the next row's header badge below:
    # the band0 traverse runs above the intervening row, whose header can protrude
    # up into the gap, and band1 is where the branch descends past the target.
    if band0_bottom <= band0_top or not _inter_row_band_fits(band0_top, band0_bottom):
        return None
    if band1_bottom <= band1_top or not _inter_row_band_fits(band1_top, band1_bottom):
        return None
    if band1_top <= band0_bottom + COORD_TOLERANCE:
        return None  # the hop needs a row between the two bands
    band0_y = _center_inter_row_channel(
        band0_top, band0_bottom, reserved=ctx.reserved_bands.rows.at(f.src_row + 1)
    )
    band1_y = _center_inter_row_channel(
        band1_top, band1_bottom, reserved=ctx.reserved_bands.rows.at(f.tgt_row)
    )
    exclude = {sid for sid in (src.section_id, tgt.section_id) if sid is not None}
    clearance = SECTION_ROUTE_CLEARANCE + ctx.curve_radius + EDGE_TO_BUNDLE_CLEARANCE
    # The descent column is nudged clear of every section its full band0->band1
    # span pierces, forced left of the source (bound_right) so the branch peels
    # off toward its down-and-left target rather than escaping right.
    corner_x = _clear_channel_x_in_band(
        graph, src.x, band0_y, band1_y, clearance, exclude, bound_right=src.x
    )
    if f.v_segment_crosses_other_section(corner_x, band0_y, band1_y, exclude):
        return None
    _fan, pos_n, delta, _cx = _wrap_fan_geometry(
        ctx, f.edge, src, f.i, f.n, Direction.D
    )
    vx = _left_entry_descent_x(ctx, tgt.x, pos_n)
    # Lead out into the inter-cell gap (right of the junction) so the turn down
    # curves clear of the source section edge; fall back to dropping at the
    # junction column when no cell-mate gap resolves.
    gap_mid = _exit_side_pack_gap_midpoint(f)
    lead_x = gap_mid if gap_mid is not None and gap_mid > src.x else src.x
    return _BandHopGeometry(band0_y, band1_y, lead_x, corner_x, vx, pos_n, delta)


def _left_entry_band_hop_is_clear(f: _InterFacts) -> bool:
    """Whether a LEFT-entry feed from a boxed-in fan junction can hop two bands.

    Used when the source -- a straddling fan-out junction seated between its own
    section and a packed cell-mate -- has its natural source-side descent column
    blocked (so :func:`_left_entry_gap_above_is_clear` defers) and the
    around-below loop would dive to the canvas bottom.  The branch instead drops
    into the band just below the source row, traverses to a clear inter-column
    gap, descends there into the band above the target row, then drops down the
    target's left side into the port.

    Viable only when the source is a fan-out junction boxed in by a packed
    cell-mate (a plain cross-row fan reaches its clear column via the gap-above
    path or the around-below dive instead), :func:`_band_hop_geometry` resolves,
    and none of the moving legs -- the source drop into band0, the band0
    traverse, the clear-column descent, the band1 traverse, the target-side
    descent -- crosses a section.
    """
    if not _source_is_boxed_fanout_junction(f):
        return False
    geom = _band_hop_geometry(f)
    if geom is None:
        return False
    src, tgt = f.src, f.tgt
    if f.v_segment_crosses_other_section(geom.lead_x, src.y, geom.band0_y):
        return False
    if f.h_segment_crosses_other_section(geom.lead_x, geom.corner_x, geom.band0_y):
        return False
    if f.h_segment_crosses_other_section(geom.corner_x, geom.vx, geom.band1_y):
        return False
    return not f.v_segment_crosses_other_section(geom.vx, geom.band1_y, tgt.y)
