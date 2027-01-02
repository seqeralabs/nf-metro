"""Routing context: _RoutingCtx, the context builder, and shared
section-geometry helpers used across the routing handlers.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal, NamedTuple

from nf_metro.layout.constants import (
    COORD_TOLERANCE,
    JUNCTION_MARGIN,
    SAME_Y_TOLERANCE,
    graph_offset_step,
)
from nf_metro.layout.corridor_plan import corridor_record_of
from nf_metro.layout.fan_ordering import fanout_divergence_peel_order
from nf_metro.layout.geometry import (
    AxisFrame,
    axis_split,
    lane_delta,
    section_lane_sign,
    station_lane_coord,
)
from nf_metro.layout.pass_metrics import (
    active_curve_radius,
    active_metrics,
    bypass_clearance,
)
from nf_metro.layout.route_topology import (
    convergence_junction_entry_ports,
    divergence_junction_exit_ports,
    divergence_junction_sources,
    fanout_junction_ids,
    fork_join_stations,
)
from nf_metro.layout.routing.common import (
    EXIT_SIDE_DIRECTION,
    Direction,
    RoutedPath,
    _h_segment_penetrates_section,
    bypass_bottom,
    compute_bundle_info,
    fan_corridor_band,
    max_grid_row_with_content,
    resolve_section,
    resolve_section_colrow,
    right_normal_axis_sign,
    row_bottom_edge,
    row_top_edge,
    section_ids_of_stations,
    vertical_flow_sections,
)
from nf_metro.layout.routing.grid_order import At, Order, Placed, Run, levelled, order
from nf_metro.layout.routing.reserved_bands import ReservedCorridors
from nf_metro.layout.routing.reversal import tb_positive_fan_sections
from nf_metro.layout.settlement_demand import BoundaryClearanceRequirement
from nf_metro.layout.trailing_exits import stack_diverted_junction_branches
from nf_metro.parser.model import (
    Edge,
    MetroGraph,
    Port,
    PortSide,
    Section,
    Station,
)
from nf_metro.parser.route_topology import (
    RouteTopologyQuery,
    build_route_topology_query,
)

if TYPE_CHECKING:
    from nf_metro.layout.corridor_order import SeatFault
    from nf_metro.layout.routing.co_row import CoRowDiagonalGroup
    from nf_metro.layout.routing.convergences import ConvergencePlanExecutionQuery
    from nf_metro.layout.routing.exit_turns import ExitTurnPlanQuery
    from nf_metro.layout.routing.system_emission import RouteSystemEmissionExecution

_EdgeKey = tuple[str, str, str]


def partial_flat_continuation_lines(
    graph: MetroGraph, port_id: str, port_lines: set[str]
) -> set[str]:
    """The largest partial bundle continuing flat into a packed cell-mate.

    A multi-line continuation through a facing entry port in the same packed
    grid cell defines a flat lane frame. Lines leaving the same exit for other
    targets are branches.
    """
    exit_port = graph.ports[port_id]
    exit_station = graph.stations[port_id]
    feeder_section = graph.section_for_port(exit_port)
    junctions = {
        edge.target
        for edge in graph.edges_from(port_id)
        if edge.target in graph.junction_ids
    }
    candidates: list[tuple[str, str, set[str]]] = []
    for junction_id in sorted(junctions):
        by_entry: dict[str, set[str]] = {}
        for edge in graph.edges_from(junction_id):
            entry_port = graph.ports.get(edge.target)
            if entry_port is None or not entry_port.is_entry:
                continue
            entry_station = graph.stations[edge.target]
            consumer = graph.section_for_port(entry_port)
            if consumer.grid_row != feeder_section.grid_row:
                continue
            members = graph.cell_packs.get(
                (feeder_section.grid_col, feeder_section.grid_row), ()
            )
            same_pack = (
                len(members) > 1
                and feeder_section.id in members
                and consumer.id in members
            )
            faces_forward = (
                exit_port.side is PortSide.RIGHT
                and entry_port.side is PortSide.LEFT
                and entry_station.x > exit_station.x + COORD_TOLERANCE
            ) or (
                exit_port.side is PortSide.LEFT
                and entry_port.side is PortSide.RIGHT
                and entry_station.x < exit_station.x - COORD_TOLERANCE
            )
            if (
                not same_pack
                or not faces_forward
                or abs(entry_station.y - exit_station.y) > SAME_Y_TOLERANCE
            ):
                continue
            by_entry.setdefault(edge.target, set()).add(edge.line_id)
        for entry_id, lines in by_entry.items():
            continuing = lines & port_lines
            if len(continuing) >= 2 and bool(port_lines - continuing):
                candidates.append((junction_id, entry_id, continuing))
    if not candidates:
        return set()
    _junction_id, _entry_id, lines = min(
        candidates,
        key=lambda candidate: (
            -len(candidate[2]),
            candidate[0],
            candidate[1],
            tuple(sorted(candidate[2])),
        ),
    )
    return lines


@dataclass
class _MergeRouting:
    """Pre-computed merge junction routing decisions.

    Consolidates trunk/branch classification, edge skipping, and
    index exclusion so routing handlers can dispatch cleanly.
    """

    junctions: set[str]
    """IDs of merge junction stations."""

    trunk_source: dict[str, str]
    """merge_id -> source station that carries the full bypass trunk."""

    trunk_by: dict[str, float]
    """merge_id -> Y of the trunk's bypass channel, the level branches drop to.

    Computed with the trunk route's own ``cross_row`` decision so the branch
    drop level matches the channel the trunk actually runs.
    """

    trunk_placed: dict[str, Placed]
    """merge_id -> where :func:`bypass_bottom` placed ``trunk_by``."""

    entry_port_for: dict[str, str]
    """merge_id -> entry port station ID (pre-resolved)."""

    branch_edges: set[_EdgeKey]
    """Feeder edges that descend onto the trunk's channel instead of the entry.

    The dispatch reads branch-ness from here, so classification and routing
    cannot disagree about which feeders end short of the entry port.
    """

    skip_edges: set[_EdgeKey]
    """Edges not routed at all (trunk covers them)."""

    index_exclude: set[_EdgeKey]
    """Edges excluded from gap/fan indexing but still routed."""


@dataclass(frozen=True)
class FanCorridor:
    """Shared traverse geometry for one fanning junction, one band per kind.

    A junction fans branches through different handlers that each traverse a
    horizontal band below the junction: the inter-row-gap branches (top-entry
    L-shape, LEFT/RIGHT entry wrap) run in the gap immediately below the
    junction's row, while a bypass branch runs lower, below the sections its
    U-shape clears.  The corridor models that band CHOICE -- it owns one band per
    kind, computed once per fanning junction and cached on the routing context,
    so every branch of a kind shares one reference instead of each sizing its own.

    ``band_y`` is the inter-row-gap band (``None`` when the in-column gap below
    the junction is too narrow to hold the fan bundle).  ``bypass_band_y`` is the
    below-row bypass band: the deepest ``bypass_bottom`` across the fan's
    bypass branches, so a shallower sibling shares the deepest one's band rather
    than running a few px above it (``None`` when the fan has no bypass branch).
    A corridor exists whenever either band is available.  Co-descending branches
    share the fan's left-entry descent column, keyed on the fan rank.
    """

    band_y: float | None = None
    bypass_band_y: float | None = None


@dataclass
class _RoutingCtx:
    """Pre-computed state shared by edge routing handlers."""

    graph: MetroGraph
    edge_by_key: dict[_EdgeKey, Edge]
    topology: RouteTopologyQuery | None
    fold_x: float
    junction_ids: set[str]
    fanout_junctions: set[str]
    bottom_exit_junction_ports: dict[str, str]
    divergence_exit_ports: dict[str, str]
    stack_diverted_branches: dict[str, Edge]
    """:func:`stack_diverted_junction_branches` of the graph."""
    offset_step: float
    fork_stations: set[str]
    join_stations: set[str]
    fork_targets: dict[str, set[str]]
    join_sources: dict[str, set[str]]
    tb_sections: set[str]
    positive_fan: set[str]
    bundle_info: dict[_EdgeKey, tuple[int, int]]
    bypass_gap_idx: dict[_EdgeKey, tuple[int, int, int, int]]
    station_offsets: dict[tuple[str, str], float] | None
    diagonal_run: float
    curve_radius: float
    reserved_bands: ReservedCorridors = field(default_factory=ReservedCorridors)
    exit_turns: ExitTurnPlanQuery | None = None
    convergences: ConvergencePlanExecutionQuery | None = None
    route_systems: RouteSystemEmissionExecution | None = None
    skip_edges: set[_EdgeKey] = field(default_factory=set)
    built_routes: list[RoutedPath] = field(default_factory=list)
    seats: Mapping[tuple[_EdgeKey, int], float] | None = None
    """Every corridor leg's seat against this pass's placement, where the
    corridor stage has decided its record."""
    co_row_diagonal_groups: Mapping[_EdgeKey, CoRowDiagonalGroup] = field(
        default_factory=dict
    )
    boundary_clearance_requirements: list[BoundaryClearanceRequirement] = field(
        default_factory=list
    )
    """Room handlers asked settlement for, published with the route plan."""
    junction_fan_info: dict[_EdgeKey, tuple[int, int]] = field(default_factory=dict)
    fan_corridors: dict[str, FanCorridor] = field(default_factory=dict)
    section_trunk_y: dict[str, float] = field(default_factory=dict)
    merge: _MergeRouting = field(
        default_factory=lambda: _MergeRouting(
            junctions=set(),
            trunk_source={},
            trunk_by={},
            trunk_placed={},
            entry_port_for={},
            branch_edges=set(),
            skip_edges=set(),
            index_exclude=set(),
        )
    )

    @property
    def bottom_exit_junctions(self) -> AbstractSet[str]:
        return self.bottom_exit_junction_ports.keys()


def _classify_merge_edges(
    graph: MetroGraph,
    junction_ids: set[str],
    topology: RouteTopologyQuery | None,
    reserved_bands: ReservedCorridors,
) -> _MergeRouting:
    """Classify merge junction edges into trunk, branch, skip, and exclude.

    A merge junction has N>1 predecessors converging on one entry port.
    The farthest bypass predecessor becomes the "trunk" (full U-shape).
    Closer bypass predecessors are "branches" (truncated descents).
    """
    entry_port_for = convergence_junction_entry_ports(graph, topology)
    junctions = set(entry_port_for)

    trunk_source: dict[str, str] = {}
    trunk_by: dict[str, float] = {}
    trunk_placed: dict[str, Placed] = {}

    for mjid in entry_port_for:
        mst = graph.stations.get(mjid)
        if not mst:
            continue
        tgt_col, tgt_row = _resolve_section_colrow(graph, mst)
        if tgt_col is None:
            continue

        # Find farthest bypass predecessor (trunk carrier).  Branches
        # must land on the trunk's own bypass_bottom -- the value the
        # trunk's route actually uses -- not the deepest across all
        # preds (which can disagree when the cap-at-midpoint guard in
        # bypass_bottom fires for the trunk's span but not a closer
        # branch's).  The branch drop level must use the trunk route's own
        # ``cross_row`` reading or it lands at a different Y from where the
        # trunk actually runs.
        farthest_source: str | None = None
        farthest_span = 0
        trunk_pred_by = 0.0
        trunk_pred_placed: Placed | None = None
        for edge in graph.edges_to(mjid):
            pred = graph.station_for_edge_source(edge)
            pred_col, pred_row = _resolve_section_colrow(graph, pred)
            if (
                pred_col is not None
                and abs(tgt_col - pred_col) > 1
                and _has_intervening_sections(graph, pred_col, tgt_col, pred_row)
            ):
                span = abs(tgt_col - pred_col)
                cross_row = (
                    pred_row is not None and tgt_row is not None and pred_row != tgt_row
                )
                by, placed = bypass_bottom(
                    graph,
                    pred_col,
                    tgt_col,
                    bypass_clearance(),
                    src_row=pred_row,
                    cross_row=cross_row,
                    tgt_row=tgt_row,
                    reserved=reserved_bands.rows,
                    claim=reserved_bands.claimed_row_band(
                        edge.source, edge.target, edge.line_id
                    ),
                )
                if span > farthest_span:
                    farthest_span = span
                    farthest_source = edge.source
                    trunk_pred_by = by
                    trunk_pred_placed = placed
        if farthest_source and trunk_pred_by > 0:
            assert trunk_pred_placed is not None
            trunk_source[mjid] = farthest_source
            trunk_by[mjid] = trunk_pred_by
            trunk_placed[mjid] = trunk_pred_placed

    # Classify edges into branch (truncated descent onto the trunk's channel),
    # skip (not routed at all) and index_exclude (routed but off the bundle)
    branch_edges: set[_EdgeKey] = set()
    skip_edges: set[_EdgeKey] = set()
    index_exclude: set[_EdgeKey] = set()

    for mjid, trunk_src in trunk_source.items():
        mst = graph.stations[mjid]
        m_col, m_row = _resolve_section_colrow(graph, mst)
        if m_col is None:
            continue
        merge_end = HopEnd(mst, m_col, m_row)

        has_adjacent_junction_pred = False
        for edge in graph.edges_to(mjid):
            # A port predecessor is redirected into the merge rather than routed
            # to it, so only junction feeders reach here as routes of their own.
            if edge.source == trunk_src or edge.source not in junction_ids:
                continue
            pred = graph.station_for_edge_source(edge)
            pred_col, pred_row = _resolve_section_colrow(graph, pred)
            if pred_col is None:
                continue
            adjacent = abs(m_col - pred_col) <= 1
            if adjacent:
                has_adjacent_junction_pred = True
                if _adjacent_feeder_reaches_merge_directly(
                    graph, HopEnd(pred, pred_col, pred_row), merge_end, trunk_by[mjid]
                ):
                    continue
            branch_edges.add((edge.source, edge.target, edge.line_id))
            if not adjacent:
                index_exclude.add((edge.source, edge.target, edge.line_id))

        # With no adjacent feeder every route into the merge is a branch ending
        # on the trunk's channel, and the trunk itself runs on into the entry
        # port, so the hop would re-draw ground the trunk already covers.
        if not has_adjacent_junction_pred:
            for edge in graph.edges_from(mjid):
                ep = graph.ports.get(edge.target)
                if ep and ep.is_entry:
                    skip_edges.add((edge.source, edge.target, edge.line_id))

    return _MergeRouting(
        junctions=junctions,
        trunk_source=trunk_source,
        trunk_by=trunk_by,
        trunk_placed=trunk_placed,
        entry_port_for=entry_port_for,
        branch_edges=branch_edges,
        skip_edges=skip_edges,
        index_exclude=index_exclude,
    )


def build_active_routing_context(
    graph: MetroGraph,
    station_offsets: dict[tuple[str, str], float] | None,
    *,
    offset_step: float | None = None,
    reserved_bands: ReservedCorridors | None = None,
) -> _RoutingCtx:
    """:func:`_build_routing_context` at the bound pass's diagonal run and
    corner radius: the one context routing and the corridor stage both build."""
    return _build_routing_context(
        graph,
        active_metrics().diagonal_run,
        active_curve_radius(),
        station_offsets,
        offset_step=offset_step,
        reserved_bands=reserved_bands,
    )


def _build_routing_context(
    graph: MetroGraph,
    diagonal_run: float,
    curve_radius: float,
    station_offsets: dict[tuple[str, str], float] | None,
    *,
    offset_step: float | None = None,
    reserved_bands: ReservedCorridors | None = None,
) -> _RoutingCtx:
    """Pre-compute all shared state for edge routing."""
    bands = ReservedCorridors() if reserved_bands is None else reserved_bands
    topology = build_route_topology_query(graph)
    junction_ids = graph.junction_ids
    divergence_sources = divergence_junction_sources(graph, topology)
    divergence_exit_ports = divergence_junction_exit_ports(graph, topology)

    # Fold edge: max X across all stations
    all_x = [s.x for s in graph.stations.values()]
    fold_x = max(all_x) if all_x else 0

    bottom_exit_junction_ports = {
        divergence_id: exit_port_id
        for divergence_id, exit_port_id in divergence_exit_ports.items()
        if graph.ports[exit_port_id].side in (PortSide.TOP, PortSide.BOTTOM)
    }

    fork_join = fork_join_stations(graph)

    tb_sections = vertical_flow_sections(graph)
    positive_fan = tb_positive_fan_sections(graph)

    # Merge routing classification
    merge = _classify_merge_edges(graph, junction_ids, topology, bands)

    # Section trunk Ys: the dominant on-track Y per LR/RL section, used
    # to detect side-branch ascents (a below-trunk station feeding the
    # trunk bundle).  Routing such edges with a late diagonal keeps the
    # side-branch line on its own track until the section boundary.
    section_trunk_y = _compute_section_trunk_ys(graph)

    # Bundle assignments and bypass gap indices
    line_priority = {lid: i for i, lid in enumerate(graph.lines.keys())}
    bundle_info = compute_bundle_info(
        graph,
        junction_ids,
        line_priority,
        bottom_exit_junction_ports.keys(),
        station_offsets,
    )
    all_exclude = merge.skip_edges | merge.index_exclude
    bypass_gap_idx = _compute_bypass_gap_indices(
        graph,
        junction_ids,
        line_priority,
        station_offsets,
        skip_edges=all_exclude,
    )
    junction_fan_info = _compute_junction_fan_info(
        graph,
        divergence_sources,
        line_priority,
        skip_edges=all_exclude,
        station_offsets=station_offsets,
        topology=topology,
    )
    resolved_offset_step = (
        offset_step if offset_step is not None else graph_offset_step(graph)
    )
    fan_corridors = _compute_fan_corridors(
        graph, junction_fan_info, resolved_offset_step, merge.junctions, bands
    )

    ctx = _RoutingCtx(
        graph=graph,
        edge_by_key={
            (edge.source, edge.target, edge.line_id): edge for edge in graph.edges
        },
        topology=topology,
        fold_x=fold_x,
        junction_ids=junction_ids,
        fanout_junctions=fanout_junction_ids(graph, topology),
        bottom_exit_junction_ports=bottom_exit_junction_ports,
        divergence_exit_ports=divergence_exit_ports,
        stack_diverted_branches=stack_diverted_junction_branches(
            graph, divergence_exit_ports
        ),
        offset_step=resolved_offset_step,
        fork_stations=fork_join.forks,
        join_stations=fork_join.joins,
        fork_targets=fork_join.targets,
        join_sources=fork_join.sources,
        tb_sections=tb_sections,
        positive_fan=positive_fan,
        bundle_info=bundle_info,
        bypass_gap_idx=bypass_gap_idx,
        station_offsets=station_offsets,
        reserved_bands=bands,
        diagonal_run=diagonal_run,
        curve_radius=curve_radius,
        junction_fan_info=junction_fan_info,
        fan_corridors=fan_corridors,
        skip_edges=merge.skip_edges,
        section_trunk_y=section_trunk_y,
        merge=merge,
    )
    ctx.seats = _placed_seats(ctx)
    return ctx


def assert_seats_hold(
    graph: MetroGraph,
    station_offsets: dict[tuple[str, str], float],
    routes: Iterable[RoutedPath],
) -> None:
    """Raise :class:`~nf_metro.layout.corridor_order.SeatError` where the
    record's seats, placed against *graph*'s drawn boxes, break a relation
    the corridor stage decided or leave their usable stretch, where a route
    drawn on its record holds a run shorter than its two corners beside a
    free lateral or enters a section holding neither of its ends, or where
    a connection of *routes* its family's builder draws holds a seated leg
    off the lateral the record seats it on.

    Every routing pass places the same record, and placing raises where no
    layout holds a group
    (:func:`~nf_metro.layout.corridor_order.place_group`): the corridor
    stage has widened each gap for its groups.  The relations and the route
    checks here are asked of the drawn boxes only; each run drawn with the
    travel its record states is checked where each route is seated.  Its
    neighbours are spaced against a builder-drawn leg's seat, so the
    builder's lane must be that seat."""
    from nf_metro.layout.corridor_order import (
        SeatError,
        SeatFault,
        seat_faults,
        seat_inputs,
    )
    from nf_metro.layout.routing.centrelines import (
        bundle_routes,
        drawn_on_record,
        section_crossed,
        short_runs,
    )

    record = corridor_record_of(graph)
    if record is None:
        return
    ctx = build_active_routing_context(graph, station_offsets)
    inputs = seat_inputs(ctx, {node for node, _, _ in record.stage.lanes})
    faults = seat_faults(record.seats, inputs.boxes, inputs.lanes)
    for edge in graph.edges:
        key = (edge.source, edge.target, edge.line_id)
        if key not in record.runs or not drawn_on_record(ctx, key):
            continue
        mates = bundle_routes(
            ctx, edge, graph.stations[edge.source], graph.stations[edge.target]
        )
        crossed = section_crossed(graph, edge, mates[edge.line_id])
        if crossed is not None:
            faults.append(
                SeatFault(
                    key,
                    f"{key} is seated through section {crossed}, which holds "
                    "neither of its ends",
                )
            )
        faults.extend(
            SeatFault(
                key, f"{key} run {i} is shorter than two corners ({stretch:.1f} px)"
            )
            for i, stretch, pinned in short_runs(
                ctx, key, mates[edge.line_id], mates.values()
            )
            if not pinned
        )
    for route in routes:
        key = (route.edge.source, route.edge.target, route.line_id)
        if key not in record.runs or drawn_on_record(ctx, key):
            continue
        faults.extend(_builder_seat_faults(ctx, key, route.points))
    if faults:
        raise SeatError(
            "; ".join(fault.text for fault in faults),
            rule="seats hold",
            subject=tuple(sorted({name for fault in faults for name in fault.subject})),
        )


def _builder_seat_faults(
    ctx: _RoutingCtx, key: _EdgeKey, points: list[tuple[float, float]]
) -> list[SeatFault]:
    """A fault for each seated leg of builder-drawn connection *key* whose
    run's lateral *points* hold on no stretch at the leg's seat."""
    from nf_metro.layout.corridor_order import SeatFault

    record = corridor_record_of(ctx.graph)
    assert record is not None and ctx.seats is not None
    found: list[SeatFault] = []
    for i, run in enumerate(record.runs[key]):
        laterals = [
            axis_split(run.axis, a)[0]
            for a, b in zip(points, points[1:])
            if abs(axis_split(run.axis, a)[0] - axis_split(run.axis, b)[0])
            <= COORD_TOLERANCE
        ]
        for n in record.run_legs(key, i):
            seat = ctx.seats.get((key, n))
            if seat is not None and not any(
                abs(lateral - seat) <= COORD_TOLERANCE for lateral in laterals
            ):
                found.append(
                    SeatFault(
                        key,
                        f"{key} run {i} leg {n} is drawn off its record seat "
                        f"{run.axis}={seat:.1f}",
                    )
                )
    return found


def _placed_seats(ctx: _RoutingCtx) -> Mapping[tuple[_EdgeKey, int], float] | None:
    """The record's seats against *ctx*'s placement, or ``None`` before the
    corridor stage decides one."""
    from nf_metro.layout.corridor_order import seat_inputs

    record = corridor_record_of(ctx.graph)
    if record is None:
        return None
    inputs = seat_inputs(ctx, {node for node, _, _ in record.stage.lanes})
    return record.place(inputs)


def compute_junction_fan_info(graph: MetroGraph) -> dict[_EdgeKey, tuple[int, int]]:
    """Unified per-edge fan positions for fan-out junctions.

    The offset-independent subset of :func:`_build_routing_context` needed by
    the fan-coincidence guard, so it need not build the full routing context
    just to read ``junction_fan_info``.
    """
    topology = build_route_topology_query(graph)
    junction_ids = divergence_junction_sources(graph, topology)
    merge = _classify_merge_edges(
        graph, graph.junction_ids, topology, ReservedCorridors()
    )
    line_priority = {lid: i for i, lid in enumerate(graph.lines.keys())}
    all_exclude = merge.skip_edges | merge.index_exclude
    return _compute_junction_fan_info(
        graph,
        junction_ids,
        line_priority,
        skip_edges=all_exclude,
        topology=topology,
    )


def _compute_section_trunk_ys(graph: MetroGraph) -> dict[str, float]:
    """Return a mapping ``section_id -> trunk_y`` for LR/RL sections.

    The trunk Y is the Y of the section's exit/entry ports, which
    coincides with the dominant on-track bundle level.  Returns an
    empty mapping for sections without horizontal ports.
    """
    result: dict[str, float] = {}
    for sec_id, section in graph.sections.items():
        if section.direction not in ("LR", "RL"):
            continue
        port_ys: list[float] = []
        for pid in list(section.entry_ports) + list(section.exit_ports):
            port = graph.ports.get(pid)
            if port is None or port.side not in (PortSide.LEFT, PortSide.RIGHT):
                continue
            port_st = graph.stations.get(pid)
            if port_st is None:
                continue
            port_ys.append(port_st.y)
        if port_ys:
            # Use the median to ignore outliers; all LR ports in a section
            # typically share the same Y after alignment.
            port_ys.sort()
            result[sec_id] = port_ys[len(port_ys) // 2]
    return result


def _get_offset(ctx: _RoutingCtx, station_id: str, line_id: str) -> float:
    """Get the station offset for a (station, line) pair, defaulting to 0."""
    if ctx.station_offsets:
        return ctx.station_offsets.get((station_id, line_id), 0.0)
    return 0.0


def _max_offset_at(ctx: _RoutingCtx, station_id: str) -> float:
    """Get the maximum offset across all lines at a station."""
    if not ctx.station_offsets:
        return 0.0
    all_offs = [
        ctx.station_offsets.get((station_id, lid), 0.0)
        for lid in ctx.graph.station_lines(station_id)
    ]
    return max(all_offs) if all_offs else 0.0


def slot_is_available(
    graph: MetroGraph,
    offsets: Mapping[tuple[str, str], float],
    station_id: str,
    line_id: str,
    desired: float,
) -> bool:
    """True when no other line at *station_id* holds a lane within tolerance of it."""
    return not any(
        other_line != line_id
        and abs(offsets.get((station_id, other_line), 0.0) - desired) <= COORD_TOLERANCE
        for other_line in graph.station_lines(station_id)
    )


def lane_is_clear_in_corridor(
    graph: MetroGraph,
    offsets: Mapping[tuple[str, str], float],
    line_id: str,
    corridor: Iterable[tuple[str, float]],
) -> bool:
    """True when *line_id*'s lane is unoccupied at every station spanning a run.

    A straight connector holds a single screen lane across the run between two
    stations whose base coordinates can differ, so that one lane is a different
    per-station offset at each end.  Each ``(station_id, offset_at_that_station)``
    pair states the held lane in that station's own offset frame; the run is
    clear only when every station in the corridor has that lane free.
    """
    return all(
        slot_is_available(graph, offsets, station_id, line_id, offset)
        for station_id, offset in corridor
    )


def _section_lane_frame(
    graph: MetroGraph, section: Section, positive_fan: set[str] | None = None
) -> AxisFrame:
    """The :class:`AxisFrame` for *section*'s flow.

    The lane accessors read only the frame's secondary (lane) axis name and its
    :attr:`~AxisFrame.secondary_sign`, never the axis step, so an unresolved
    spacing falls back to a unit step rather than failing.

    A vertical-flow section whose bundle draws on the ``+x`` (feed) side
    (:func:`tb_positive_fan_sections`) carries a ``+1`` lane sign so the lane
    accessor reports the side the section actually draws on, matching
    :func:`_tb_x_offset`.  ``positive_fan`` lets a caller in a per-element loop
    pass that set once rather than re-deriving its reversal fixed-point per call.
    """
    frame = AxisFrame.for_direction(
        section.direction, graph.x_spacing or 1.0, graph.y_spacing or 1.0
    )
    if positive_fan is not None:
        fan: set[str] = positive_fan
    elif frame.secondary.name == "x":
        fan = tb_positive_fan_sections(graph)
    else:
        # Only a vertical-flow section can be in the set.
        fan = set()
    lane_sign = section_lane_sign(section, fan)
    if lane_sign != frame.secondary_sign:
        frame = replace(frame, secondary_sign=lane_sign)
    return frame


def port_lane_coord(
    graph: MetroGraph,
    port: Station,
    line_id: str,
    station_offsets: Mapping[tuple[str, str], float],
    positive_fan: set[str] | None = None,
) -> float:
    """Screen coordinate of *line_id* along *port*'s edge -- the along-edge accessor.

    A line's position along the edge its port sits on: an X on a TOP/BOTTOM
    port, a Y on a LEFT/RIGHT port.  Built through :func:`station_lane_coord`,
    so the section's lane sign (:attr:`AxisFrame.secondary_sign`) gives a
    vertical-flow section the rotation image of a horizontal one.  Sorting a
    port's lines by this value yields their arrival order along the edge.
    """
    if port.section_id is None:
        raise ValueError(f"port {port.id!r} has no section")
    section = graph.sections[port.section_id]
    frame = _section_lane_frame(graph, section, positive_fan)
    offset = station_offsets.get((port.id, line_id), 0.0)
    return station_lane_coord(frame, port, offset)


def _entry_port_for_line(
    graph: MetroGraph, section: Section, line_id: str
) -> Station | None:
    """The entry port *line_id* crosses into *section* through, if any."""
    for pid in section.entry_ports:
        if line_id in graph.station_lines(pid):
            return graph.stations[pid]
    return None


def lane_x(
    graph: MetroGraph,
    section: Section,
    line_id: str,
    station_offsets: Mapping[tuple[str, str], float],
    positive_fan: set[str] | None = None,
) -> float:
    """The lane coordinate *line_id* draws at inside *section* (rotation-pure).

    The single source of truth for where a line rides inside a section,
    anchored at the line's **entry port** so the order lines arrive along that
    edge is the order they ride down the column and the order they leave: lane
    order in == lane order along the flow == lane order out, by construction.

    Derived purely from the section's :class:`AxisFrame` (lane axis + sign) and
    the offsets at the port -- no global flow-direction knowledge.  A horizontal
    section returns ``y + offset``; a vertical one the rotation image
    ``x - offset``, never the reflection ``x + (max - offset)``.

    The seam invariant reads it as the coordinate an inter-section approach must
    land each line on.
    """
    port = _entry_port_for_line(graph, section, line_id)
    if port is not None:
        return port_lane_coord(graph, port, line_id, station_offsets, positive_fan)
    # A line that originates inside the section crosses no seam; anchor on a
    # representative internal station so the accessor stays total.
    frame = _section_lane_frame(graph, section, positive_fan)
    for sid in section.station_ids:
        station = graph.stations[sid]
        if not station.is_port:
            offset = station_offsets.get((sid, line_id), 0.0)
            return station_lane_coord(frame, station, offset)
    raise ValueError(f"section {section.id!r} has no anchor station for {line_id!r}")


def _tb_x_offset(
    ctx: _RoutingCtx, station_id: str, line_id: str, section_id: str | None
) -> float:
    """Compute the X offset for a line at a station in a vertical-flow section.

    A vertical-flow section is the horizontal model rotated 90 degrees: where an
    LR line rides ``y + offset``, a vertical-flow line rides
    ``x + secondary_sign * offset``.  The lane sign comes from the section's
    :func:`_section_lane_frame`: a downward (TB) section rides ``-1`` (bundle
    left of the column), its upward (BT) image rides ``+1``, and either flips to
    ``+1`` for a section in :func:`tb_positive_fan_sections` whose bundle sits on
    the ``+x`` (feed) side so the seam corner nests as a rotation, not a pinching
    reflection.
    """
    section = ctx.graph.sections.get(section_id) if section_id else None
    offset = _get_offset(ctx, station_id, line_id)
    if section is None:
        return -offset
    frame = _section_lane_frame(ctx.graph, section, ctx.positive_fan)
    return lane_delta(frame, offset)


def _resolve_section_col(graph: MetroGraph, station: Station) -> int | None:
    """Resolve the grid column for a port or junction station."""
    sec = resolve_section(graph, station, prefer_upstream=False)
    if sec and sec.grid_col >= 0:
        return sec.grid_col
    return None


def _resolve_section_colrow(
    graph: MetroGraph, station: Station | None
) -> tuple[int | None, int | None]:
    """Resolve grid ``(col, row)`` for a port/junction station in one pass.

    Resolving the section is an adjacency walk, so this does it once for both
    coordinates rather than once per coordinate.
    """
    return resolve_section_colrow(graph, station)


def _has_intervening_sections(
    graph: MetroGraph,
    src_col: int,
    tgt_col: int,
    src_row: int | None = None,
    axis: Literal["x", "y"] = "x",
) -> bool:
    """Check if any same-row sections exist in columns strictly between src and tgt.

    Along ``axis="y"`` the grid is read transposed: *src_col* and *tgt_col* are
    rows and *src_row* is the column the sections must share.
    """
    lo, hi = min(src_col, tgt_col), max(src_col, tgt_col)
    for s in graph.sections.values():
        along, lane = (
            (s.grid_col, s.grid_row) if axis == "x" else (s.grid_row, s.grid_col)
        )
        if s.bbox_w > 0 and lo < along < hi:
            if src_row is None or lane == src_row:
                return True
    return False


def _intervening_section_obstructs(
    graph: MetroGraph,
    src_col: int | None,
    src_row: int | None,
    tgt_col: int | None,
    tgt_row: int | None,
    axis: Literal["x", "y"] = "x",
) -> bool:
    """Whether a multi-column hop is blocked by a section in a column it spans.

    The horizontal run blocks on the source row, or - for a cross-row L-shape,
    whose horizontal leg runs at the target entry Y - the target row, plowed
    through even when the source row is clear. Only meaningful when the columns
    are more than one apart; an adjacent hop has no column between them to
    intervene.  Along ``axis="y"`` the same test reads a vertical hop, rows and
    columns exchanged.
    """
    src, tgt, src_lane, tgt_lane = (
        (src_col, tgt_col, src_row, tgt_row)
        if axis == "x"
        else (src_row, tgt_row, src_col, tgt_col)
    )
    if src is None or tgt is None or abs(tgt - src) <= 1:
        return False
    if _has_intervening_sections(graph, src, tgt, src_lane, axis):
        return True
    return (
        src_lane is not None
        and tgt_lane is not None
        and tgt_lane != src_lane
        and _has_intervening_sections(graph, src, tgt, tgt_lane, axis)
    )


def _packed_cell_mate_obstructs(
    graph: MetroGraph,
    src: Station,
    tgt: Station,
    src_row: int | None,
    tgt_row: int | None,
) -> tuple[bool, bool]:
    """Whether a genuine packed cell-mate of *src*'s or *tgt*'s own section
    stands between the two endpoints at *src*'s Y, and at *tgt*'s Y.

    :func:`_has_intervening_sections` only sees columns strictly between the
    endpoints' grid columns. A packed cell (``%%metro grid: a, b | col,row``)
    can place more than one section in a boundary column itself, so a
    cell-mate of the route's own endpoint can sit geometrically between the
    two ports without ever showing up as an "intervening" column. Both Ys are
    answered because the default L-shape lays a full-width horizontal leg at
    each endpoint's own Y, and a mate on either one is enough to force a
    bypass.

    Scoped to actual ``graph.cell_packs`` membership (not "any section the
    segment happens to cross"): a same-row section that isn't declared
    alongside *src*'s or *tgt*'s section is someone else's problem (the
    intervening-column or entry-side handlers already cover that ground) and
    forcing it through the bypass family here would just as easily plow it
    into a *different* box on the source-row leg.
    """
    if src_row is None or tgt_row is None or not graph.cell_packs:
        return False, False
    src_sec = resolve_section(graph, src, prefer_upstream=False)
    tgt_sec = resolve_section(graph, tgt, prefer_upstream=False)
    exclude = {sec.id for sec in (src_sec, tgt_sec) if sec is not None}
    cellmates: set[str] = set()
    for sec in (src_sec, tgt_sec):
        if sec is None:
            continue
        for member_id in graph.cell_packs.get((sec.grid_col, sec.grid_row), ()):
            if member_id not in exclude:
                cellmates.add(member_id)
    lo_x, hi_x = (src.x, tgt.x) if src.x <= tgt.x else (tgt.x, src.x)
    mates = [
        mate
        for mate_id in cellmates
        if (mate := graph.sections.get(mate_id)) is not None
    ]

    def blocked_at(y: float) -> bool:
        return any(_h_segment_penetrates_section(lo_x, hi_x, y, mate) for mate in mates)

    return blocked_at(src.y), blocked_at(tgt.y)


class HopEnd(NamedTuple):
    """One end of an inter-section hop: its station and resolved grid cell."""

    station: Station
    col: int | None
    row: int | None


class BypassNeed(NamedTuple):
    """Whether a hop must leave its row, and which of its Ys a cell-mate blocks."""

    needed: bool
    cellmate_blocks_source_row: bool
    cellmate_blocks_target_row: bool


def _levelled_run_meets_a_box(graph: MetroGraph, src: Station, tgt: Station) -> bool:
    """Whether the straight run between a pair placement levelled meets a box.

    The pair shares one y (:func:`~nf_metro.layout.routing.grid_order.levelled`),
    so the connection is that one run, with no leg at either end's grid row.
    The y is carried by both ends' bands, so the run is read once from each
    end: a box whose first row is that end's is tested in pixels, any other
    box by grid order.

    The source's own box counts.  The exit stands on its box's edge, so the
    run crosses that box exactly when the target lies inward of the exit:
    the exit's side and the grid order of the two ends decide it, and a port
    rounded off its edge cannot make a run leaving through it read as
    crossing.  The target's own box is the dispatch's: an entry approached
    from its far side already cedes the straight run to the far-side wraps
    (``right_entry_from_left`` / ``left_entry_from_right``), which loop into
    the port from outside.  Where the exit faces its target, counting that
    box would send the connection to a bypass in their place.
    """
    from nf_metro.layout.routing.normalize import _h_segment_crosses_other_section

    outward = Order.BEFORE if graph.ports[src.id].side is PortSide.LEFT else Order.AFTER
    if order(graph, "x", src, tgt) is not outward:
        return True
    exclude = frozenset(section_ids_of_stations(graph, src, tgt))
    return any(
        _h_segment_crosses_other_section(
            graph, src.x, tgt.x, end.y, exclude, run=Run(At(end), At(src), At(tgt))
        )
        for end in (src, tgt)
    )


def _hop_needs_bypass(graph: MetroGraph, src: HopEnd, tgt: HopEnd) -> BypassNeed:
    """Whether a straight run from *src* to *tgt* would plough through a box.

    Two independent triggers force a bypass: a box in the way of the run, or
    a packed cell-mate of either endpoint standing on either endpoint's own Y,
    where the L-shape lays its horizontal legs.

    A multi-column hop is blocked by a section standing in a column between
    the ends on either end's row (:func:`_intervening_section_obstructs`).  A
    pair placement levelled has no L-shape: it joins by one run at its shared
    y, so only a box that run meets is in its way
    (:func:`_levelled_run_meets_a_box`).  The cell-mate trigger is independent
    of the column gap - a cell-mate can obstruct even an adjacent-column hop
    where it never registers as an intervening column, and the two endpoints
    of a hop need not share a Y, so a mate standing across the target's entry
    Y blocks a hop whose source Y runs below its box (see
    :func:`_packed_cell_mate_obstructs`).

    The merge classifier and the inter-section dispatch both decide whether a
    feeder leaves its row by this predicate, so a feeder cannot be classified as
    needing the trunk's bypass channel while the dispatch routes it straight, or
    the reverse.  The two cell-mate terms are reported alongside the verdict
    because the dispatch keys separate decisions on them and they are the costly
    half to compute.
    """
    if src.col is None or tgt.col is None:
        return BypassNeed(False, False, False)
    blocks_source_row, blocks_target_row = _packed_cell_mate_obstructs(
        graph, src.station, tgt.station, src.row, tgt.row
    )
    in_the_way = (
        _levelled_run_meets_a_box(graph, src.station, tgt.station)
        if levelled(graph, "y", src.station, tgt.station)
        else _intervening_section_obstructs(graph, src.col, src.row, tgt.col, tgt.row)
    )
    return BypassNeed(
        in_the_way or blocks_source_row or blocks_target_row,
        blocks_source_row,
        blocks_target_row,
    )


def boxed_fanout_junction(graph: MetroGraph, node_id: str, diverges: bool) -> bool:
    """Whether *node_id*, a junction that *diverges*, sits in a packed
    section, boxed in by its cell-mates."""
    if not diverges:
        return False
    home = resolve_section(graph, graph.stations[node_id])
    return home is not None and graph.is_packed_section(home.id)


def packed_cell_same_row_bypass(
    entry_side: PortSide | None,
    need: BypassNeed,
    rows: tuple[int | None, int | None],
    boxed_fanout_source: bool,
) -> bool:
    """Whether a hop into an entry on *entry_side* is a packed-cell same-row
    bypass: a LEFT entry on the hop's own grid row (*rows*: the source's,
    the target's) with a packed cell-mate standing on either endpoint's Y,
    unless the mate blocks the source row of a fan-out junction its packed
    section boxes in (the band-hop takes that one)."""
    blocks = need.cellmate_blocks_source_row or need.cellmate_blocks_target_row
    held_back = need.cellmate_blocks_source_row and boxed_fanout_source
    return (
        entry_side is PortSide.LEFT and blocks and rows[0] == rows[1] and not held_back
    )


def _adjacent_feeder_reaches_merge_directly(
    graph: MetroGraph, feeder: HopEnd, merge: HopEnd, channel_y: float
) -> bool:
    """Whether an adjacent *feeder* is better off running into the merge itself.

    Riding the trunk's bypass channel is what keeps a converging line one
    stroke, and it costs a feeder nothing while the channel already lies between
    it and the merge, or while its own run has to leave the row anyway.  It
    costs the feeder next door: one clear gap from the merge, with the channel
    sitting past the merge rather than on the way to it.  That one would travel
    away from the merge to reach the channel and climb straight back, laying its
    descent beside the trunk's ascent instead of merging with it, and ending in
    a stub where the trunk has already turned away.

    Only meaningful for a feeder one column from the merge; a feeder further out
    shares enough of the trunk's way that the channel is never a detour.
    """
    lo_y, hi_y = sorted((feeder.station.y, merge.station.y))
    if lo_y - COORD_TOLERANCE <= channel_y <= hi_y + COORD_TOLERANCE:
        return False
    return not _hop_needs_bypass(graph, feeder, merge).needed


def is_far_side_around_below_left_entry(graph: MetroGraph, port: Port) -> bool:
    """Whether *port* is a LEFT entry reached by an around-below wrap.

    A LEFT entry fed by a LEFT-exit source more than one column to its RIGHT,
    with an intervening section, is a reverse-flow bypass that leaves the source
    westward, drops below every box, and rises into the far-side port from its
    outward side -- a half-turn that transposes the bundle end-to-end.  Routed
    by the far-side LEFT entry's loop round below; the destination section takes
    the feeder's delivered order transposed once by the lane plan
    (``build_lane_plan``) and the layout reserves left clearance for the wrap.

    Pure topology (grid columns, port sides, intervening sections), so it reads
    the same before global coordinates are assigned and after.
    """
    if not (port.is_entry and port.side is PortSide.LEFT):
        return False
    psec = graph.section_for_port(port)
    for edge in graph.edges_to(port.id):
        src = graph.station_for_edge_source(edge)
        src_port = graph.ports.get(edge.source)
        if src_port is None or src_port.is_entry:
            continue
        if src_port.side is not PortSide.LEFT:
            continue
        scol, srow = _resolve_section_colrow(graph, src)
        if scol is None or scol - psec.grid_col <= 1:
            continue
        if _has_intervening_sections(
            graph, scol, psec.grid_col, srow
        ) or _has_intervening_sections(graph, scol, psec.grid_col, psec.grid_row):
            return True
    return False


def is_near_vertical_drop(dx: float, dy: float) -> bool:
    """Whether a junction-to-entry hop is the near-vertical same-column drop.

    The hop is within ``JUNCTION_MARGIN`` horizontally and far steeper than it is
    wide.
    """
    return within_junction_column(dx) and abs(dy) > abs(dx) * 3


def within_junction_column(dx: float) -> bool:
    """Whether a hop *dx* wide stays within ``JUNCTION_MARGIN`` of its column."""
    return abs(dx) <= JUNCTION_MARGIN + COORD_TOLERANCE


def _compute_bypass_gap_indices(
    graph: MetroGraph,
    junction_ids: set[str],
    line_priority: dict[str, int] | None = None,
    station_offsets: dict[tuple[str, str], float] | None = None,
    skip_edges: set[tuple[str, str, str]] | None = None,
) -> dict[tuple[str, str, str], tuple[int, int, int, int]]:
    """Assign per-gap indices for bypass routes sharing physical gaps.

    Bypass routes from different source columns can share the same
    physical gap (e.g., routes from cols 1->4 and 2->4 both use the
    gap between cols 3 and 4 for their gap2 vertical).  This function
    groups bypass routes by their gap1 and gap2 column pairs and
    assigns per-gap indices so each route gets a unique X offset.

    Edges in *skip_edges* are excluded so truncated merge branches
    don't create gaps in the bundle.  A pair placement levelled is a bypass
    route only when its one run meets a box, as the dispatch reads it
    (:func:`_levelled_run_meets_a_box`).

    Returns
    -------
    dict mapping (source_id, target_id, line_id) to
    (gap1_idx, gap1_count, gap2_idx, gap2_count).
    """
    _skip = skip_edges or set()
    offsets = station_offsets or {}
    EdgeKey = tuple[str, str, str]
    bypass_edges: list[tuple[EdgeKey, int, int, float]] = []

    for edge in graph.edges:
        ekey: EdgeKey = (edge.source, edge.target, edge.line_id)
        if ekey in _skip:
            continue

        src, tgt = graph.edge_endpoints(edge)

        is_inter = (src.is_port or edge.source in junction_ids) and (
            tgt.is_port or edge.target in junction_ids
        )
        if not is_inter:
            continue

        src_col, src_row = _resolve_section_colrow(graph, src)
        tgt_col = _resolve_section_col(graph, tgt)
        if (
            src_col is None
            or tgt_col is None
            or not (
                _levelled_run_meets_a_box(graph, src, tgt)
                if levelled(graph, "y", src, tgt)
                else abs(tgt_col - src_col) > 1
                and _has_intervening_sections(graph, src_col, tgt_col, src_row)
            )
        ):
            continue

        dx = tgt.x - src.x
        bypass_edges.append((ekey, src_col, tgt_col, dx))

    gap1_groups: dict[tuple[int, int], list[tuple[EdgeKey, int]]] = defaultdict(list)
    gap2_groups: dict[tuple[int, int], list[tuple[EdgeKey, int, str]]] = defaultdict(
        list
    )

    for ekey, src_col, tgt_col, dx in bypass_edges:
        line_id = ekey[2]
        if dx > 0:
            gap1_pair = (src_col, src_col + 1)
            gap2_pair = (tgt_col - 1, tgt_col)
        else:
            gap1_pair = (src_col - 1, src_col)
            gap2_pair = (tgt_col, tgt_col + 1)
        gap1_groups[gap1_pair].append((ekey, src_col))
        gap2_groups[gap2_pair].append((ekey, src_col, line_id))

    gap1_idx: dict[EdgeKey, tuple[int, int]] = {}
    gap2_idx: dict[EdgeKey, tuple[int, int]] = {}

    for group in gap1_groups.values():
        group.sort(
            key=lambda item: (
                item[1],
                offsets.get((item[0][0], item[0][2]), 0.0),
                (line_priority or {}).get(item[0][2], 0),
            )
        )
        n = len(group)
        for j, (ek, _) in enumerate(group):
            gap1_idx[ek] = (j, n)

    lp = line_priority or {}
    for gap2_group in gap2_groups.values():
        # Sort by line priority so the lowest-offset line (highest
        # priority) gets the outermost vertical channel.  This
        # prevents crossings when lines converge at an entry port
        # from different source columns.
        gap2_group.sort(
            key=lambda item: (
                offsets.get((item[0][1], item[2]), 0.0),
                lp.get(item[2], 0),
            )
        )
        n = len(gap2_group)
        for j, (ek, _sc, _lid) in enumerate(gap2_group):
            gap2_idx[ek] = (j, n)

    result: dict[EdgeKey, tuple[int, int, int, int]] = {}
    all_keys = set(gap1_idx) | set(gap2_idx)
    for ek in all_keys:
        g1_j, g1_n = gap1_idx.get(ek, (0, 1))
        g2_j, g2_n = gap2_idx.get(ek, (0, 1))
        result[ek] = (g1_j, g1_n, g2_j, g2_n)
    return result


def _junction_lead(graph: MetroGraph, jid: str) -> Direction:
    """Direction of the exit run fan junction *jid* continues: the side of
    the exit port feeding it."""
    return EXIT_SIDE_DIRECTION[graph.ports[graph.edges_to(jid)[0].source].side]


def fan_turning_slots(ctx: _RoutingCtx, jid: str) -> set[int]:
    """Slots of junction *jid*'s fan held by lines that turn through its corner.

    A line whose every branch reaches the same or the next grid cell along the
    junction's lead on the lane it holds at the junction runs straight on.
    """
    branches = {
        key: slot for key, slot in ctx.junction_fan_info.items() if key[0] == jid
    }
    if not ctx.station_offsets:
        return {i for i, _n in branches.values()}
    graph = ctx.graph
    across = 1 if _junction_lead(graph, jid) in (Direction.L, Direction.R) else 0
    jst = graph.stations[jid]
    cell = _resolve_section_colrow(graph, jst)[1 - across]
    turning: set[str] = set()
    for key in branches:
        edge = ctx.edge_by_key[key]
        tgt = graph.station_for_edge_target(edge)
        tgt_cell = _resolve_section_colrow(graph, tgt)[1 - across]
        lane = (jst.x, jst.y)[across] + ctx.station_offsets[(jid, edge.line_id)]
        tgt_lane = (tgt.x, tgt.y)[across] + ctx.station_offsets.get(
            (edge.target, edge.line_id), 0.0
        )
        assert cell is not None and tgt_cell is not None
        if abs(tgt_cell - cell) > 1 or abs(tgt_lane - lane) > COORD_TOLERANCE:
            turning.add(edge.line_id)
    return {i for (_s, _t, lid), (i, _n) in branches.items() if lid in turning}


def _compute_junction_fan_info(
    graph: MetroGraph,
    junction_ids: Iterable[str],
    line_priority: dict[str, int],
    skip_edges: set[tuple[str, str, str]] | None = None,
    topology: RouteTopologyQuery | None = None,
    station_offsets: Mapping[tuple[str, str], float] | None = None,
) -> dict[tuple[str, str, str], tuple[int, int]]:
    """Unified fan-out positions for junctions with mixed-direction edges.

    When a junction fans out to targets that would otherwise be routed
    by DIFFERENT inter-section handlers (L-shape, bypass, LEFT/RIGHT
    entry wrap), all edges of the SAME line share a single vertical
    channel so they travel together through the first corner and only
    diverge afterward.

    Assigns per-LINE positions (not per-edge), so test->preprocess and
    test->normalization share the same (i, n) and thus the same
    vertical channel X.

    Edges in *skip_edges* are excluded so that truncated merge branches
    don't create gaps in the bundle.
    """
    _skip = skip_edges or set()
    result: dict[tuple[str, str, str], tuple[int, int]] = {}

    for jid in junction_ids:
        jst = graph.stations.get(jid)
        if not jst:
            continue
        src_col, src_row = _resolve_section_colrow(graph, jst)
        if src_col is None:
            continue

        # Classify each outgoing edge into one of: L-shape (adjacent col,
        # no intervening sections), bypass (column gap with intervening),
        # or wrap (LEFT/RIGHT entry port reached from the opposite side,
        # going via the inter-row channel).  A junction qualifies for a
        # unified shared-first-corner fan when its outgoing edges use at
        # least two of these three handlers, since each handler would
        # otherwise pick a different source-side channel X.
        #
        # Category detection uses ALL outgoing inter-section edges
        # (including merge-branch edges that get skipped from the
        # per-line position assignment).  Otherwise a junction whose
        # bypass siblings are all routed as merge branches would lose
        # its bypass category and the wrap-only / L-only fallback would
        # leave the wrap routes free to pick a different corner X than
        # the bypass routes.
        # The cross-row bypass clause below is scoped to multi-line junctions:
        # it classifies a cross-row sibling as a bypass so distinct lines
        # peeling to different targets share one fan corner.  A single-line
        # fan-out shares one lane already, so a single-line junction keeps the
        # same-row-only classification and leaves its merge feeders alone.
        multi_line = len({e.line_id for e in graph.edges_from(jid)}) >= 2
        outgoing: list[Edge] = []
        has_lshape = False
        has_bypass = False
        has_wrap = False
        has_perp_entry = False
        # Source-side channels anchored NEAR the junction (no resolvable
        # inter-column gap to centre in) keyed by their rounded X.  Two
        # distinct lines to two distinct targets that resolve to the same
        # near-source X overlay there unless the unified fan separates them.
        near_src_channel: dict[int, set[tuple[str, str]]] = defaultdict(set)
        for edge in graph.edges_from(jid):
            tgt = graph.station_for_edge_target(edge)
            if not (tgt.is_port or edge.target in junction_ids):
                continue
            tgt_col, tgt_row = _resolve_section_colrow(graph, tgt)
            if tgt_col is None:
                continue
            tgt_port = graph.ports.get(edge.target)
            # Mirror ``_build_inter_facts.needs_bypass``: an intervening section
            # blocks the source row, or - for a cross-row hop, whose horizontal
            # leg runs at the target entry Y - the target row, plowed through
            # even when the source row is clear.  A fan-out junction sits in its
            # source row while its targets sit a row below, so the target-row
            # clause is what classifies the bypassing sibling (multi-line only).
            is_bypass = abs(tgt_col - src_col) > 1 and (
                _has_intervening_sections(graph, src_col, tgt_col, src_row)
                or (
                    multi_line
                    and src_row is not None
                    and tgt_row is not None
                    and tgt_row != src_row
                    and _has_intervening_sections(graph, src_col, tgt_col, tgt_row)
                )
            )
            towards = order(graph, "x", jst, tgt)
            is_wrap = (
                tgt_port is not None
                and tgt_port.is_entry
                and not is_bypass
                and src_row is not None
                and tgt_row is not None
                and src_row != tgt_row
                and (
                    (tgt_port.side == PortSide.RIGHT and towards is Order.AFTER)
                    or (tgt_port.side == PortSide.LEFT and towards is Order.BEFORE)
                )
            )
            # A TOP/BOTTOM entry reached from a different row travels the same
            # inter-row gap band a LEFT/RIGHT wrap does (both are the
            # gap-branches :func:`_fan_gap_branch_columns` measures together),
            # so it is its own kind here too rather than falling into the
            # generic L-shape bucket below.
            is_perp_entry = (
                tgt_port is not None
                and tgt_port.is_entry
                and not is_bypass
                and src_row is not None
                and tgt_row is not None
                and src_row != tgt_row
                and tgt_port.side in (PortSide.TOP, PortSide.BOTTOM)
            )
            if is_bypass:
                has_bypass = True
            elif is_wrap:
                has_wrap = True
            elif is_perp_entry:
                has_perp_entry = True
            else:
                has_lshape = True
            # A plain L-shape into an ADJACENT column gets a true inter-column
            # gap channel, so it is not a near-source overlay.  Every other
            # source-anchored case - a non-adjacent / same-column L-shape
            # (near-source fallback) or a wrap (source-side V1 hugging the
            # junction) - hugs the source with no gap channel.
            lshape_gap_channel = not is_wrap and abs(tgt_col - src_col) == 1
            if not is_bypass and not lshape_gap_channel:
                near_src_channel[round(jst.x)].add((edge.line_id, edge.target))
            if (edge.source, edge.target, edge.line_id) not in _skip:
                outgoing.append(edge)

        # A near-source channel shared by 2+ distinct lines headed to 2+
        # distinct targets overlays those lines (it lies outside every
        # inter-column gap); the unified fan gives each line its own slot.
        near_src_collision = any(
            len({lid for lid, _ in members}) >= 2 and len({t for _, t in members}) >= 2
            for members in near_src_channel.values()
        )

        # Unified fan-out only when source-side channels would otherwise
        # overlay distinct lines:
        #   * lshape + bypass: the legacy condition.
        #   * wrap + anything else: extends the same idea to wrap routes.
        #   * perp-entry + anything else: a TOP/BOTTOM entry shares its
        #     gap-branch band with the others, so it needs the same corner.
        #   * near_src_collision: distinct lines to distinct targets sharing
        #     one source-hugging channel outside every inter-column gap.
        # A junction whose source-side channels are all distinct (e.g. a pure
        # adjacent-column L-shape fan, each line in its own gap channel) needs
        # no shared first corner.
        needs_unified = (
            (has_lshape and has_bypass)
            or (has_wrap and (has_lshape or has_bypass))
            or (has_perp_entry and (has_lshape or has_bypass or has_wrap))
            or near_src_collision
        )
        if not outgoing or not needs_unified:
            continue

        # All edges of the same line share one position, including
        # edges previously SKIPPED for the bundle.  This makes a merge
        # branch route share the same source-side fan position as a
        # sibling wrap/L-shape route, so all of them pivot through the
        # same first corner X (their geometries diverge afterward).
        all_outgoing = [
            e
            for e in graph.edges_from(jid)
            if graph.station_for_edge_target(e).is_port or e.target in junction_ids
        ]
        # Each line's slot follows its planned lane at the junction, read
        # travel-left first, so the descent X order is in phase with the lead-in
        # it arrives on.  A rail layout plans no per-line offsets: there a clean
        # divergence (distinct lines peeling to disjoint targets) is ordered
        # outermost-to-innermost by reach and every other fan keeps declaration
        # order.
        fan_lines = {e.line_id for e in all_outgoing}
        if station_offsets:
            sign = right_normal_axis_sign(_junction_lead(graph, jid))
            line_ids = sorted(
                fan_lines,
                key=lambda lid: (
                    sign * station_offsets[(jid, lid)],
                    line_priority.get(lid, 0),
                ),
            )
        else:
            line_ids = fanout_divergence_peel_order(
                graph, jid, line_priority, topology
            ) or sorted(fan_lines, key=lambda lid: line_priority.get(lid, 0))
        line_pos = {lid: i for i, lid in enumerate(line_ids)}
        n = len(line_ids)

        for edge in all_outgoing:
            if edge.line_id in line_pos:
                result[(edge.source, edge.target, edge.line_id)] = (
                    line_pos[edge.line_id],
                    n,
                )
    return result


def _fan_gap_branch_columns(
    graph: MetroGraph,
    jid: str,
    src_col: int,
    src_row: int,
) -> set[int]:
    """Grid columns a fanning junction's inter-row-gap branches traverse.

    The branches sharing ``band_y`` (top-entry L-shape / LEFT-RIGHT wrap) run a
    horizontal leg through that band from the junction's column to their target
    column; a bypass branch drops to the lower ``bypass_band_y`` instead, so its
    columns do not constrain this band.  Return every column spanned by a
    gap-branch's horizontal leg (always including the junction's own column) so
    the band can be measured clear of the row-``src_row`` sections those legs
    actually cross -- a backward-reaching branch behind a taller row-mate
    included, an untraversed far column left out.
    """
    cols = {src_col}
    for edge in graph.edges_from(jid):
        tgt = graph.station_for_edge_target(edge)
        if not (tgt.is_port or edge.target in graph.junction_ids):
            continue
        tgt_col, tgt_row = _resolve_section_colrow(graph, tgt)
        if tgt_col is None or tgt_row is None or tgt_row == src_row:
            continue
        if _intervening_section_obstructs(graph, src_col, src_row, tgt_col, tgt_row):
            continue
        cols.update(range(min(src_col, tgt_col), max(src_col, tgt_col) + 1))
    return cols


def _compute_fan_corridors(
    graph: MetroGraph,
    junction_fan_info: dict[_EdgeKey, tuple[int, int]],
    offset_step: float,
    merge_junctions: set[str],
    reserved_bands: ReservedCorridors,
) -> dict[str, FanCorridor]:
    """Shared traverse bands per fanning junction, one per band kind.

    A junction fans branches into the row(s) below through handlers that traverse
    different bands: the inter-row-gap branches (top-entry L-shape drops into the
    gap directly beneath the junction's row and turns; LEFT/RIGHT entry wrap
    traverses it before descending) share ``band_y``, while bypass branches share
    the lower ``bypass_band_y``.  Pinning one band per kind lets those branches
    share a reference rather than each centring an independent run.  The inter-row
    gap's upper edge is measured across the columns the gap branches actually
    traverse (:func:`_fan_gap_branch_columns`), so a taller section in a crossed
    column drops the band below its box while an untraversed far column leaves it
    unconstrained; the lower edge stays in the junction's own column, matching
    the inter-row gap corridor route.  ``band_y`` is ``None`` when its row is
    bottommost, the fan is same-row or above, or the gap is too narrow for the
    bundle.  A junction with neither band gets no corridor.

    ``merge_junctions`` are excluded from the bypass band: a feed into a merge
    converges on the merge's own ``trunk_by`` drop level, not a fan band.
    """
    fan_n: dict[str, int] = {}
    for (jsrc, _tgt, _lid), (_i, n) in junction_fan_info.items():
        fan_n[jsrc] = n

    corridors: dict[str, FanCorridor] = {}
    for jid, n in fan_n.items():
        jst = graph.stations.get(jid)
        if jst is None:
            continue
        col, src_row = _resolve_section_colrow(graph, jst)
        if src_row is None or col is None:
            continue
        gap_cols = _fan_gap_branch_columns(graph, jid, col, src_row)
        upper_bottom = max(row_bottom_edge(graph, src_row, col=c) for c in gap_cols)
        lower_top = row_top_edge(graph, src_row + 1, col=col, default=upper_bottom)
        band_y = fan_corridor_band(upper_bottom, lower_top, span=(n - 1) * offset_step)
        bypass_band_y = _fan_bypass_band(
            graph, jid, col, src_row, merge_junctions, reserved_bands
        )
        if band_y is None and bypass_band_y is None:
            continue
        corridors[jid] = FanCorridor(band_y=band_y, bypass_band_y=bypass_band_y)
    return corridors


def _fan_bypass_band(
    graph: MetroGraph,
    jid: str,
    src_col: int,
    src_row: int,
    merge_junctions: set[str],
    reserved_bands: ReservedCorridors,
) -> float | None:
    """Deepest below-row bypass band across a fanning junction's bypass branches.

    Each of a fan's bypass branches sizes its own traverse via
    :func:`bypass_bottom` from the sections its U-shape clears; siblings that
    span different columns can land a few px apart.  Return the deepest so the
    shallower ones share it rather than running above it -- ``max`` guarantees no
    branch is pulled shallower than the sections it must clear.  ``None`` when the
    fan has no cross-column bypass branch.

    Whether an edge bypasses is :func:`_intervening_section_obstructs`, the same
    predicate :func:`_build_inter_facts` uses for ``needs_bypass`` -- so the band
    reflects the edges the classifier assigns to ``_route_bypass``.  A
    feed into a merge junction is skipped: it converges on the merge's own drop
    level, not this band.

    A bottommost-row branch climbing to a higher-row entry port over a clear
    corridor is excluded too: emission keeps its run at the source's own Y (see
    ``_bottom_row_climb_corridor_clear`` in ``inter_section_handlers``), so it
    never descends onto this band, and pulling the band down for it would desync
    the derived exit-turn plan from that row-level geometry.
    """
    from nf_metro.layout.routing.inter_section_handlers import (
        _is_row_level_bottom_row_climb,
    )

    max_content_row = max_grid_row_with_content(graph)
    deepest: float | None = None
    for edge in graph.edges_from(jid):
        if edge.target in merge_junctions:
            continue
        tgt = graph.station_for_edge_target(edge)
        tgt_col, tgt_row = _resolve_section_colrow(graph, tgt)
        if tgt_col is None:
            continue
        if not _intervening_section_obstructs(
            graph, src_col, src_row, tgt_col, tgt_row
        ):
            continue
        if _is_row_level_bottom_row_climb(
            graph,
            edge,
            src_row,
            tgt_row,
            src_col,
            tgt_col,
            max_content_row=max_content_row,
        ):
            continue
        by = bypass_bottom(
            graph,
            src_col,
            tgt_col,
            bypass_clearance(),
            src_row=src_row,
            cross_row=tgt_row is not None and tgt_row != src_row,
            tgt_row=tgt_row,
            reserved=reserved_bands.rows,
            claim=reserved_bands.claimed_row_band(
                edge.source, edge.target, edge.line_id
            ),
        ).value
        deepest = by if deepest is None else max(deepest, by)
    return deepest
