"""The window plan: each horizontal-flow station's x, decided once at placement.

Runs at the close of the lane plan's stage, after every mover of a station
within its row and before the record is sealed.  It routes each within-section
edge of a horizontal-flow section on its own (no emitted route is read),
centres each bubble station on its flat runs inside its fan room and the room
its label leaves in its box, and records:

* each diagonal's window as offsets from its source's x
  (``graph._diagonal_windows``), which routing emits as recorded;
* each co-row diagonal group, planned with the edges routing leaves to the rail
  router excluded (``graph._co_row_groups``), which routing's own groups must
  match under validate;
* each label's offset from its station (``graph.label_offsets``), from one
  route-free label pass at the decided x, which the render places labels at;
* each box's horizontal extent, grown to cover those labels;
* each station label's box relative to its station
  (``graph.label_extents``), from one label pass at the decided lanes, which
  the Stage 6.13 and 6.15a content owners keep inside its box.  A
  vertical-flow box holds its labels' x from Stage 1.1, so a label outside one
  is an invariant failure here, not a growth.

No later stage moves a station along its row, so routing returns routes only.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from nf_metro.layout.constants import COORD_TOLERANCE_FINE
from nf_metro.layout.geometry import (
    diagonal_centreline,
    lanes_run_along_x,
    section_bbox_span,
)
from nf_metro.layout.labels import (
    LABEL_BBOX_MARGIN,
    _label_bbox,
    label_text_width,
    place_labels,
    route_free_label_xs,
)
from nf_metro.layout.lane_plan import LanePlan, reading_decided_lane_plan
from nf_metro.layout.pass_metrics import (
    active_curve_radius,
    active_metrics,
    graph_radius_context,
)
from nf_metro.layout.phases.ports import (
    _EDGE_EPS,
    _box_edges,
    _set_box_edge,
    carry_ports_with_section_edges,
)
from nf_metro.layout.phases.spacing import _icon_label_obstacles
from nf_metro.layout.routing import compute_station_offsets
from nf_metro.layout.routing.co_row import (
    CoRowDiagonalGroup,
    plan_co_row_diagonal_groups,
    run_and_lateral,
)
from nf_metro.layout.routing.common import RoutedPath
from nf_metro.layout.routing.context import (
    _build_routing_context,
    _EdgeKey,
    _RoutingCtx,
)
from nf_metro.layout.routing.core import _co_row_feeder, _rail_section_edges
from nf_metro.layout.routing.inter_section_handlers import is_inter_section_edge
from nf_metro.layout.routing.intra_handlers import (
    _diagonal_direction,
    _diagonal_window,
)
from nf_metro.layout.routing.postprocess import (
    _align_uncentered_siblings,
    _apply_station_moves,
    _build_bubble_ctx,
    _collect_centering_candidates,
    _FanRoom,
)
from nf_metro.parser.model import Edge, LineSpread, MetroGraph, Section, Station


@dataclass(frozen=True, slots=True)
class CoRowWindowRecord:
    """A co-row group member's fellow members and its window, as run-axis
    offsets from its source, so the record holds wherever a later stage carries
    the section."""

    members: frozenset[_EdgeKey]
    window: tuple[float, float]


DiagonalWindows = dict[tuple[str, str, str], tuple[float, float]]
CoRowRecord = dict[_EdgeKey, CoRowWindowRecord]
LabelReach = dict[str, tuple[float, float]]

# A diagonal's centreline: its source, the window's two corners, its target.
_DIAGONAL_POINTS = 4


def place_window_stations(graph: MetroGraph, decided: LanePlan | None) -> None:
    """Decide each horizontal-flow station's x, its diagonals' windows, its
    co-row groups and its label's offset, and size each box to its labels (see
    the module docstring).

    *decided* is the lane record this stage seals; the plan reads its lane
    offsets and moves nothing the record reads.
    """
    labelled = _labelled_stations(graph)
    with reading_decided_lane_plan(graph, decided):
        windows: DiagonalWindows
        co_row: CoRowRecord
        windows, co_row = (
            ({}, {})
            if graph.line_spread is LineSpread.RAILS
            else _centre_stations(graph, labelled)
        )
        reach = _record_label_offsets(graph, labelled)
    graph._diagonal_windows = windows
    graph._co_row_groups = co_row
    _grow_to_label_extent(graph, reach)
    if decided is not None:
        with reading_decided_lane_plan(graph, decided):
            _record_label_extents(graph)


def _centre_stations(
    graph: MetroGraph, labelled: list[tuple[Section, Station]]
) -> tuple[DiagonalWindows, CoRowRecord]:
    """Centre the bubble stations; return every diagonal's window and every
    co-row group."""
    with graph_radius_context(graph):
        ctx = _build_routing_context(
            graph,
            active_metrics().diagonal_run,
            active_curve_radius(),
            compute_station_offsets(graph),
        )
        rail_internal = frozenset(
            (edge.source, edge.target, edge.line_id)
            for edge in _rail_section_edges(graph)
        )
        groups = plan_co_row_diagonal_groups(
            ctx, feeder_for=lambda edge: _co_row_feeder(edge, ctx, rail_internal)
        )
        routes = _window_routes(graph, ctx, groups)
        bubbles = _build_bubble_ctx(routes, graph)
        fan_room = _FanRoom(
            bubbles.fan_room.upstream,
            bubbles.fan_room.downstream,
            _label_room(labelled),
        )
        candidates = _collect_centering_candidates(graph, bubbles)
        moves: dict[str, float] = {}
        _apply_station_moves(graph, candidates, bubbles.original_x, moves, fan_room)
        _align_uncentered_siblings(routes, graph, bubbles.original_x, moves, fan_room)
    for sid in sorted(moves):
        graph.stations[sid].x = moves[sid]
    return _recorded_windows(graph, routes), record_co_row_groups(graph, groups)


def _recorded_windows(graph: MetroGraph, routes: list[RoutedPath]) -> DiagonalWindows:
    """Each diagonal's window as offsets from its source's x."""
    windows: DiagonalWindows = {}
    for rp in routes:
        if len(rp.points) == _DIAGONAL_POINTS:
            sx = graph.stations[rp.edge.source].x
            windows[(rp.edge.source, rp.edge.target, rp.edge.line_id)] = (
                rp.points[1][0] - sx,
                rp.points[2][0] - sx,
            )
    return windows


def record_co_row_groups(
    graph: MetroGraph, groups: Mapping[_EdgeKey, CoRowDiagonalGroup]
) -> CoRowRecord:
    """*groups* as each member's :class:`CoRowWindowRecord`."""
    record = {}
    for key, group in groups.items():
        source = graph.stations[key[0]]
        section = graph.sections.get(source.section_id or "")
        run = run_and_lateral(source, section.direction if section else "LR")[0]
        start, end = group.window_for(key)
        record[key] = CoRowWindowRecord(
            frozenset(group.members), (start - run, end - run)
        )
    return record


def require_recorded_co_row_groups(
    graph: MetroGraph,
    planned: Mapping[_EdgeKey, CoRowDiagonalGroup],
    station_offsets: Mapping[tuple[str, str], float] | None,
) -> None:
    """Under validate, raise unless routing's *planned* groups are the recorded
    ones, member for member and window for window.

    The record holds the groups of the drawn lanes, so a centreline routing (no
    *station_offsets*) is not held to it, nor is any routing before the plan
    records.
    """
    recorded = graph._co_row_groups
    if not graph._validate_active or station_offsets is None or recorded is None:
        return
    rebuilt = record_co_row_groups(graph, planned)
    differs = sorted(
        key
        for key in rebuilt.keys() | recorded.keys()
        if key not in rebuilt
        or key not in recorded
        or rebuilt[key].members != recorded[key].members
        or any(
            abs(a - b) > COORD_TOLERANCE_FINE
            for a, b in zip(rebuilt[key].window, recorded[key].window, strict=True)
        )
    )
    if differs:
        raise RuntimeError(
            f"co-row diagonal groups of {differs} differ from the ones the "
            "Stage 6.12 window plan recorded"
        )


def _window_routes(
    graph: MetroGraph,
    ctx: _RoutingCtx,
    groups: Mapping[_EdgeKey, CoRowDiagonalGroup],
) -> list[RoutedPath]:
    """Each within-section edge of a horizontal-flow section, as a centreline.

    A member of a co-row diagonal group takes the group's shared window.
    """
    routes = []
    for edge in graph.edges:
        src, tgt = graph.edge_endpoints(edge)
        if _is_window_edge(graph, edge, src, tgt, ctx):
            routes.append(
                RoutedPath(
                    edge=edge,
                    line_id=edge.line_id,
                    points=_edge_points(edge, src, tgt, ctx, groups),
                )
            )
    return routes


def _is_window_edge(
    graph: MetroGraph, edge: Edge, src: Station, tgt: Station, ctx: _RoutingCtx
) -> bool:
    """Whether *edge* runs inside one non-rail horizontal-flow section and is
    not a port-to-port or inter-section edge."""
    if src.section_id is None or src.section_id != tgt.section_id:
        return False
    sec = graph.sections.get(src.section_id)
    return not (
        sec is None
        or lanes_run_along_x(sec.direction or "LR")
        or graph.is_rail_section(sec.id)
        or (src.is_port and tgt.is_port)
        or is_inter_section_edge(edge, src, tgt, ctx)
    )


def _edge_points(
    edge: Edge,
    src: Station,
    tgt: Station,
    ctx: _RoutingCtx,
    groups: Mapping[_EdgeKey, CoRowDiagonalGroup],
) -> list[tuple[float, float]]:
    """*edge*'s centreline: a flat run, or a diagonal through its window."""
    if abs(src.y - tgt.y) < COORD_TOLERANCE_FINE:
        return [(src.x, src.y), (tgt.x, tgt.y)]
    key = (edge.source, edge.target, edge.line_id)
    group = groups.get(key)
    if group is not None:
        start, end = group.window_for(key)
    else:
        window = _diagonal_window(edge, src, tgt, ctx)
        start, end = window.start, window.end
    return diagonal_centreline(
        _diagonal_direction(src, ctx), (src.x, src.y), (tgt.x, tgt.y), start, end
    )


def _labelled_stations(graph: MetroGraph) -> list[tuple[Section, Station]]:
    """The stations whose labels a horizontal-flow box holds.

    Angled labels and vertical-flow boxes are left out: their label room is
    reserved elsewhere.  A rail panel holds its labels only in a rail-laid map.
    """
    if graph.label_angle:
        return []
    rails = graph.line_spread is LineSpread.RAILS
    stations = []
    for sec in graph.sections.values():
        if sec.bbox_w <= 0 or lanes_run_along_x(sec.direction or "LR"):
            continue
        if not rails and graph.is_rail_section(sec.id):
            continue
        for sid in sec.station_ids:
            st = graph.stations[sid]
            if st.is_port or st.is_hidden or not st.label.strip():
                continue
            stations.append((sec, st))
    return stations


def _record_label_offsets(
    graph: MetroGraph, labelled: list[tuple[Section, Station]]
) -> LabelReach:
    """Record each held label's x offset from its station; return its reach.

    The reach is how far the label, with its box margin, extends behind and
    ahead of the station's x.
    """
    offsets = compute_station_offsets(graph)
    label_x = route_free_label_xs(graph, offsets, _icon_label_obstacles(graph, offsets))
    graph.label_offsets = {}
    reach = {}
    for _, st in labelled:
        lx, text = label_x.get(st.id, (st.x, st.label))
        graph.label_offsets[st.id] = lx - st.x
        reach[st.id] = _reach(text, lx - st.x)
    return reach


def _record_label_extents(graph: MetroGraph) -> None:
    """Record each station label's box, as the label pass places it at the
    decided lanes with no route read, relative to its station."""
    offsets = compute_station_offsets(graph)
    placements = place_labels(
        graph,
        station_offsets=offsets,
        icon_obstacles=_icon_label_obstacles(graph, offsets),
        label_angle=graph.label_angle or 0.0,
        read_recorded=True,
    )
    extents: dict[str, tuple[float, float, float, float]] = {}
    for placement in placements:
        station = graph.stations.get(placement.station_id or "")
        if station is None or not station.section_id:
            continue
        x0, y0, x1, y1 = _label_bbox(placement)
        extents[station.id] = (
            x0 - station.x,
            y0 - station.y,
            x1 - station.x,
            y1 - station.y,
        )
    graph.label_extents = extents


def grow_boxes_to_recorded_labels(graph: MetroGraph) -> None:
    """Stage 6.12b entry: hold each box's x extent over its recorded labels.

    A horizontal-flow box grows to them, its edge ports riding the edges.  A
    vertical-flow box holds its labels' x from Stage 1.1, so one that would
    grow past the fine tolerance raises instead.
    """
    for section in graph.sections.values():
        reach = {
            sid: (
                graph.stations[sid].x + extent[0] - LABEL_BBOX_MARGIN,
                graph.stations[sid].x + extent[2] + LABEL_BBOX_MARGIN,
            )
            for sid in section.station_ids
            if (extent := graph.label_extents.get(sid)) is not None
        }
        if not reach or section.bbox_w <= 0:
            continue
        lo = min(x0 for x0, _ in reach.values())
        hi = max(x1 for _, x1 in reach.values())
        if lanes_run_along_x(section.direction or "LR"):
            low, high = section_bbox_span(section, "x")
            overflow, sid = max(
                (max(low - x0, x1 - high), sid) for sid, (x0, x1) in reach.items()
            )
            if overflow > COORD_TOLERANCE_FINE:
                from nf_metro.layout.phases.guards import PhaseInvariantError

                raise PhaseInvariantError(
                    f"Stage 6.12b: the label of {sid!r} overflows vertical-flow "
                    f"box {section.id!r} by {overflow:.2f}px along x; Stage 1.1 "
                    "reserves a vertical box's label room"
                )
        before = {section.id: _box_edges(section)}
        grow_box_to_extent(section, lo, hi)
        carry_ports_with_section_edges(graph, before)


def half_reach(text: str) -> float:
    """A label's half-width with its box margin."""
    return label_text_width(text) / 2 + LABEL_BBOX_MARGIN


def _reach(text: str, shift: float = 0.0) -> tuple[float, float]:
    """How far a label shifted *shift* along its row reaches behind and ahead
    of its station."""
    half = half_reach(text)
    return half - shift, half + shift


def _label_room(labelled: list[tuple[Section, Station]]) -> LabelReach:
    """The x range where each station's centred label fits its box, widened to
    take in the station's own x."""
    room = {}
    for sec, st in labelled:
        behind, ahead = _reach(st.label)
        lo, hi = section_bbox_span(sec, "x")
        room[st.id] = (min(lo + behind, st.x), max(hi - ahead, st.x))
    return room


def grow_box_to_extent(section: Section, lo: float, hi: float) -> None:
    """Widen *section*'s box so its x span covers ``[lo, hi]``."""
    edge_lo, edge_hi = section_bbox_span(section, "x")
    if lo < edge_lo:
        _set_box_edge(section, 0, lo)
    if hi > edge_hi:
        _set_box_edge(section, 2, hi)


def _grow_to_label_extent(
    graph: MetroGraph, reach: Mapping[str, tuple[float, float]]
) -> None:
    """Grow each box's x edges to its labels' reach; the edge ports ride them."""
    for sec in graph.sections.values():
        members = [sid for sid in sec.station_ids if sid in reach]
        if not members:
            continue
        lo = min(graph.stations[sid].x - reach[sid][0] for sid in members)
        hi = max(graph.stations[sid].x + reach[sid][1] for sid in members)
        edge_lo, edge_hi = section_bbox_span(sec, "x")
        if lo >= edge_lo - _EDGE_EPS and hi <= edge_hi + _EDGE_EPS:
            continue
        before = {sec.id: _box_edges(sec)}
        grow_box_to_extent(sec, lo, hi)
        carry_ports_with_section_edges(graph, before)
