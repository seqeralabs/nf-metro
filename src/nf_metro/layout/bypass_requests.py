"""Resolve same-line bypass requests on a section's seated tracks.

The parser records an edge that skips stations its own line runs through as a
:class:`~nf_metro.parser.model.BypassRequest` and leaves the edge direct.  Once
:func:`~nf_metro.layout.ordering.assign_tracks` has seated the section's
stations, :func:`resolve_section_bypass_requests` decides each request from
those tracks and, where the direct leg would run along a skipped station's
track, routes it through one chain of hidden helpers, one per skipped column,
all on one lane one column slot off the skipped stations.

A helper's seat is an immutable :class:`HelperSeat` of kind ROW (its lane lies
between the section's real stations, so it is an ordinary station from Stage
1.1 on) or MARGIN (its lane lies beyond them, so it is no station during
layout: the stages that need the loop read its seat, and
:func:`seat_margin_helpers` adds it at the close of Stage 6.12).

Seats and helpers are per-pass state; :func:`withdraw_bypass_requests` clears
them before every pass, so no reader before track assignment sees a helper.
"""

from __future__ import annotations

import copy
from collections import defaultdict
from collections.abc import Collection, Container, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from enum import Enum

from nf_metro.layout.constants import (
    LINE_GAP,
    SAME_COORD_TOLERANCE,
    TB_PILL_EDGE_OFFSET,
)
from nf_metro.layout.geometry import flow_port_sides, lanes_run_along_y
from nf_metro.layout.level_runs import level_runs
from nf_metro.parser.model import (
    BYPASS_V_PREFIX,
    BypassRequest,
    BypassRequestState,
    Edge,
    MetroGraph,
    Section,
    Station,
)
from nf_metro.parser.route_topology import (
    ResolvedEdge,
    RouteResolutionTrace,
    fold_request_helpers,
    resolved_edge_of,
)

TRACK_TOLERANCE = 1e-6


@dataclass
class _Chain:
    """One request's helper chain across the columns it skips."""

    request: BypassRequest
    columns: list[int]
    helpers: list[str]
    side: float
    span: tuple[float, float]
    run: str


# A request loop's column, side and source run: requests share a lane and a
# helper only under one key, since the lane plan seats each loop on the run its
# source lies on.
_LaneKey = tuple[int, float, str]


@dataclass(frozen=True)
class _Plan:
    """Where one request detours: its skipped columns in flow order, each
    column's anchor, the first column whose anchor its leg would strike, the
    flow span between its ends, and the columns its lane must be free in."""

    columns: list[int]
    anchors: dict[int, str]
    first: int
    span: tuple[float, float]
    crossed: frozenset[int]


@dataclass(frozen=True)
class SectionBypassHelpers:
    """The ROW helpers one section's requests resolved to.

    ``lanes`` holds those helpers and the stations whose track each helper's
    lane is offset from; ``chain_ids`` the parser chain helpers a request
    rides, whose seats Stage 1.1 decided with its lane.
    """

    helper_ids: frozenset[str]
    lanes: frozenset[str]
    chain_ids: frozenset[str] = frozenset()


class SeatKind(Enum):
    """What a request helper is to the stages after Stage 1.1."""

    ROW = "row"
    MARGIN = "margin"


@dataclass(frozen=True)
class HelperSeat:
    """Where one request helper sits, decided once at Stage 1.1 on tracks.

    Along the flow the helper sits in its ``column_anchor``'s column; across
    it, ``slots`` lanes from its ``lane_anchor`` (signed, at most one; see
    :func:`seat_position`); ``lane_step`` is the section's Stage 1.1 lane
    pitch.  ``lines`` are the lines whose loops ride it.
    """

    helper_id: str
    section_id: str
    column_anchor: str
    lane_anchor: str
    slots: float
    lane_step: float
    kind: SeatKind
    layer: int
    track: float
    lines: tuple[str, ...]
    flow_on_x: bool


@dataclass(frozen=True)
class SectionSeats:
    """One section's request-helper seats, decided once at its Stage 1.1.

    ``loop_hops`` maps each edge of the layout graph that stands for a run
    through MARGIN helpers to the hops through them, and ``detours`` each
    authored hop such a run belongs to its hops once they are seated.
    ``chain_ids`` are the parser chain helpers the resolver moved off their
    assigned seat or spliced another line onto.
    """

    section_id: str
    seats: Mapping[str, HelperSeat]
    loop_hops: Mapping[ResolvedEdge, tuple[ResolvedEdge, ...]]
    detours: Mapping[ResolvedEdge, tuple[ResolvedEdge, ...]]
    chain_ids: frozenset[str] = frozenset()


class HelperSeatsUndecided(RuntimeError):
    """A stage read a section's helper seats before its Stage 1.1 decided them."""


class HelperSeatTaken(RuntimeError):
    """A MARGIN helper's seat holds another station of its section."""


class ChainColumnSkipped(RuntimeError):
    """A request skips a station in a column its own parser chain passes.

    The parser leaves every column the chain serves out of the request's
    skipped stations, so such a station on the section's layers means the
    layers do not match the columns the chain was built on.
    """


def section_seats(graph: MetroGraph, section_id: str) -> Mapping[str, HelperSeat]:
    """The request-helper seats Stage 1.1 decided for *section_id* this pass.

    A section with no bypass request has none to decide.
    """
    record = graph._bypass_request_state.seats.get(section_id)
    if record is not None:
        return record.seats
    if any(request.section_id == section_id for request in graph.bypass_requests):
        raise HelperSeatsUndecided(
            f"section {section_id!r} has no helper seats: its Stage 1.1 has not "
            "run in this layout pass"
        )
    return {}


def request_helper_ids(graph: MetroGraph) -> AbstractSet[str]:
    """The request helpers in *graph*: ROW, and MARGIN once Stage 6.12 seats them.

    Read it live; it grows at that stage.
    """
    return graph._bypass_request_state.helper_ids


def request_seat_anchors(graph: MetroGraph) -> set[str]:
    """Every station whose flow coordinate places a request helper's seat."""
    return {
        seat.column_anchor
        for record in graph._bypass_request_state.seats.values()
        for seat in record.seats.values()
    }


def request_lane_helpers(graph: MetroGraph) -> set[str]:
    """Every request helper, with each parser chain helper Stage 1.1 re-seated
    or spliced another line onto."""
    state = graph._bypass_request_state
    return set(state.helper_ids).union(
        *(record.chain_ids for record in state.seats.values())
    )


def row_helpers(graph: MetroGraph) -> set[str]:
    """Every ROW request helper decided this pass."""
    return {
        helper_id
        for record in graph._bypass_request_state.seats.values()
        for helper_id, seat in record.seats.items()
        if seat.kind is SeatKind.ROW
    }


def lane_changing_helpers(graph: MetroGraph, section_id: str) -> set[str]:
    """*section_id*'s request helpers seated off their lane anchor's lane."""
    return {
        helper_id
        for helper_id, seat in section_seats(graph, section_id).items()
        if seat.slots
    }


def loop_departures(graph: MetroGraph, section_id: str) -> dict[str, list[str]]:
    """Each station a *section_id* request loop leaves its lane from.

    Maps it to the column anchor of each lane-changing helper its loops reach
    first: the station the loop turns off the lane to pass.
    """
    state = graph._bypass_request_state
    record = state.seats.get(section_id)
    if record is None:
        return {}
    departures: dict[str, list[str]] = defaultdict(list)
    for authored, hops in {**state.replacements, **record.detours}.items():
        seat = record.seats.get(hops[0].target)
        if seat is not None and seat.slots:
            departures[authored.source].append(seat.column_anchor)
    return dict(departures)


def margin_seats(seats: Mapping[str, HelperSeat]) -> dict[str, HelperSeat]:
    """The MARGIN seats among *seats*, by helper id."""
    return {
        helper_id: seat
        for helper_id, seat in seats.items()
        if seat.kind is SeatKind.MARGIN
    }


def unseated_margin_loops(graph: MetroGraph, section_id: str) -> list[HelperSeat]:
    """*section_id*'s MARGIN helpers while they are not yet stations."""
    if graph._bypass_request_state.margin_seated:
        return []
    return list(margin_seats(section_seats(graph, section_id)).values())


def _skirted_sides(
    graph: MetroGraph, section_id: str, stations: Mapping[str, Station]
) -> dict[str, float]:
    """The side along X a vertical-flow request helper skirts each station on.

    Read from the positions *stations* hold.  Where several helpers skirt one
    station, the first by helper id that sits off its X decides.
    """
    skirted: dict[str, float] = {}
    for _helper_id, seat in sorted(section_seats(graph, section_id).items()):
        if (
            seat.flow_on_x
            or seat.column_anchor in skirted
            or not {seat.column_anchor, seat.lane_anchor} <= stations.keys()
        ):
            continue
        delta = seat_position(graph, seat, stations)[0] - stations[seat.column_anchor].x
        if abs(delta) > SAME_COORD_TOLERANCE:
            skirted[seat.column_anchor] = 1.0 if delta > 0 else -1.0
    return skirted


def skirted_stations(
    graph: MetroGraph, section_id: str, stations: Mapping[str, Station]
) -> set[str]:
    """The stations of *section_id* a vertical-flow request helper skirts."""
    return set(_skirted_sides(graph, section_id, stations))


def _helper_lane_boxes(
    graph: MetroGraph, section_id: str, stations: Mapping[str, Station]
) -> list[tuple[float, float, float, float]]:
    """Each vertical-flow request helper's lane at its seat, as a box.

    The lane spans the minimum visible flat along the flow and every line the
    helper carries across it, at its widest stacking.
    """
    from nf_metro.layout.constants import graph_offset_step
    from nf_metro.layout.pass_metrics import (
        min_station_flat_length,
        station_stroke_approx,
    )

    step = graph_offset_step(graph)
    half_flat = min_station_flat_length() / 2
    boxes = []
    for _helper_id, seat in sorted(section_seats(graph, section_id).items()):
        if seat.flow_on_x or not {seat.column_anchor, seat.lane_anchor} <= (
            stations.keys()
        ):
            continue
        x, y = seat_position(graph, seat, stations)
        across = max(len(seat.lines) - 1, 0) * step + station_stroke_approx()
        boxes.append((x - across, y - half_flat, x + across, y + half_flat))
    return boxes


def beside_labelled_stations(stations: Mapping[str, Station]) -> list[Station]:
    """The stations among *stations* whose label hangs beside their pill, in
    label-pass order."""
    return sorted(
        (
            s
            for s in stations.values()
            if s.label.strip()
            and not s.is_port
            and not s.is_hidden
            and not s.is_terminus
        ),
        key=lambda s: (s.layer, s.track),
    )


def record_beside_label_sides(
    graph: MetroGraph, section_id: str, stations: Mapping[str, Station]
) -> None:
    """Record the side along X each vertical-flow beside-pill label takes.

    Read from the positions *stations* hold at the end of *section_id*'s
    Stage 1.1, replacing any earlier run's record for those stations.  In
    label-pass order, a label takes the side away from the request helper that
    skirts its station (:func:`_skirted_sides`), else the low-x side, and the
    other side when its label there, hung at the furthest its pill can reach
    (:func:`~nf_metro.layout.labels.beside_label_room`), would overlap a
    terminus icon, a request helper's lane or a label placed before it.
    Stage 1.1 reserves the label's room on that side and the label pass draws
    it there.
    """
    from nf_metro.layout.labels import (
        _has_collision,
        _make_obstacle_placements,
        beside_label_candidate,
    )
    from nf_metro.render.svg import _drawn_theme, _icon_obstacles_by_station
    from nf_metro.themes import resolve_theme

    sides = graph._bypass_request_state.beside_label_sides
    for sid in stations:
        sides.pop(sid, None)
    section = graph.sections[section_id]
    if lanes_run_along_y(section.direction or "LR"):
        return
    skirted = _skirted_sides(graph, section_id, stations)
    # An off-track station is seated after Stage 1.1, by a seat that reads
    # the label room, so its icon is no input here.
    icons = _icon_obstacles_by_station(
        graph,
        _drawn_theme(resolve_theme(graph), graph),
        {},
        stations=[s for _sid, s in sorted(stations.items()) if not s.off_track],
    )
    placed = _make_obstacle_placements(
        [*icons.values(), *_helper_lane_boxes(graph, section_id, stations)]
    )
    for station in beside_labelled_stations(stations):
        side = -skirted.get(station.id, 1.0)
        candidate = beside_label_candidate(graph, section, station, side)
        if _has_collision(candidate, placed):
            side = -side
            candidate = beside_label_candidate(graph, section, station, side)
        sides[station.id] = side
        placed.append(candidate)


def beside_label_side(graph: MetroGraph, station_id: str) -> float | None:
    """The side along X vertical-flow *station_id*'s label hangs on: -1.0 on
    the low-x side, +1.0 on the high-x side, ``None`` when Stage 1.1 recorded
    none."""
    return graph._bypass_request_state.beside_label_sides.get(station_id)


def seat_position(
    graph: MetroGraph, seat: HelperSeat, stations: Mapping[str, Station] | None = None
) -> tuple[float, float]:
    """The helper's position given its anchors' positions in *stations*.

    A lane is one row of the grid the section's rows are drawn on: the pitch
    its row group's Y grid takes at Stage 1.2 when the section shares one,
    else its Stage 1.1 lane pitch.  A vertical-flow section's lanes are its
    Stage 1.1 lane pitch apart.
    """
    from nf_metro.layout.phases._common import row_slot_spacing

    stations = graph.stations if stations is None else stations
    column = stations[seat.column_anchor]
    lane = stations[seat.lane_anchor]
    if seat.flow_on_x:
        pitch = row_slot_spacing(
            graph._row_y_grid_info, seat.section_id, seat.lane_step
        )
        return column.x, lane.y + seat.slots * pitch
    return lane.x + seat.slots * seat.lane_step, column.y


def margin_loop_at(graph: MetroGraph, edge: Edge, end: str) -> HelperSeat | None:
    """The unseated MARGIN helper *edge*'s loop reaches *end* through, if any.

    While MARGIN helpers are no stations, an edge stands for the run through
    them; the helper next to *end* is the one the drawn loop meets it from.
    """
    state = graph._bypass_request_state
    if state.margin_seated or not state.seats:
        return None
    hop = resolved_edge_of(edge)
    for record in state.seats.values():
        hops = record.loop_hops.get(hop)
        if hops is None:
            continue
        neighbour = hops[0].target if end == edge.source else hops[-1].source
        return record.seats[neighbour]
    return None


def feed_y(graph: MetroGraph, edge: Edge, end: str, source: Station) -> float:
    """The Y *edge* arrives at *end* from: *source*'s, or its unseated loop's lane."""
    loop = margin_loop_at(graph, edge, end)
    return source.y if loop is None else seat_position(graph, loop)[1]


def request_helper_at(graph: MetroGraph, edge: Edge, end: str) -> HelperSeat | None:
    """The request helper *edge* meets *end* from, seated or not."""
    seat = margin_loop_at(graph, edge, end)
    if seat is not None:
        return seat
    neighbour = edge.target if end == edge.source else edge.source
    if neighbour not in request_helper_ids(graph):
        return None
    station = graph.stations[neighbour]
    assert station.section_id is not None
    return section_seats(graph, station.section_id)[neighbour]


@dataclass(frozen=True)
class MarginLoopView:
    """A section's planning view at Stage 1.1 with its MARGIN loops in it.

    ``sub`` is the section subgraph with the loops' helpers and hops added,
    ``layers`` and ``tracks`` the helpers' planned column and lane, and
    ``edges`` the main graph's edges with each loop's run through its helpers;
    ``None`` when the section has no MARGIN loop.
    """

    sub: MetroGraph
    layers: Mapping[str, int]
    tracks: Mapping[str, float]
    edges: list[Edge] | None


def margin_loop_view(
    graph: MetroGraph, section_id: str, sub: MetroGraph
) -> MarginLoopView:
    """*sub* as the planner sees it with *section_id*'s MARGIN loops drawn.

    The helpers stay out of *sub* and the graph; the view is a copy.
    """
    loops = unseated_margin_loops(graph, section_id)
    if not loops:
        return MarginLoopView(sub, {}, {}, None)
    record = graph._bypass_request_state.seats[section_id]
    view = copy.copy(sub)
    view.stations = {
        **sub.stations,
        **{
            seat.helper_id: Station(id=seat.helper_id, label="", section_id=section_id)
            for seat in loops
        },
    }
    view.replace_edges(list(sub.edges))
    _add_missing_hops(view, record.detours.values())
    return MarginLoopView(
        view,
        {seat.helper_id: seat.layer for seat in loops},
        {seat.helper_id: seat.track for seat in loops},
        _replaced_edges(graph.edges, record.loop_hops),
    )


def seat_margin_helpers(graph: MetroGraph) -> None:
    """Add every MARGIN helper to the graph at its seat, with its hops.

    Runs once per layout pass, after the last stage that moves stations within
    a row, so the anchors a seat reads are settled.
    """
    state = graph._bypass_request_state
    if state.margin_seated:
        raise RuntimeError("MARGIN request helpers are already seated this pass")
    state.margin_seated = True
    was_resolved = (
        state.resolved_edges is not None and graph.edges == state.resolved_edges
    )
    for record in state.seats.values():
        margin = margin_seats(record.seats)
        if not margin:
            continue
        section = graph.sections[record.section_id]
        for seat in margin.values():
            x, y = seat_position(graph, seat)
            taken = [
                sid
                for sid in section.station_ids
                if sid in graph.stations
                and abs(graph.stations[sid].x - x) < SAME_COORD_TOLERANCE
                and abs(graph.stations[sid].y - y) < SAME_COORD_TOLERANCE
            ]
            if taken:
                raise HelperSeatTaken(
                    f"request helper {seat.helper_id!r} seats at "
                    f"({x:.1f}, {y:.1f}) in section {record.section_id!r}, "
                    f"on {taken[0]!r}"
                )
            station = _helper_station(seat)
            station.layer, station.track = seat.layer, seat.track
            station.x, station.y = x, y
            graph.register_station(station)
            state.helper_ids.add(seat.helper_id)
        _apply_replacements(graph, record.loop_hops, set(margin))
        state.replacements.update(record.detours)
    if was_resolved:
        state.resolved_edges = list(graph.edges)
    _require_helper_lanes_clear_of_label_room(graph)


def _require_helper_lanes_clear_of_label_room(graph: MetroGraph) -> None:
    """Raise if a request helper's lane runs through a beside-pill label's room.

    Stage 1.1 decided each vertical-flow label's side against the helpers'
    seats; a seat is no input to that room, so a lane in it is an invariant
    failure, not something a seat moves to clear.
    """
    from nf_metro.layout.labels import (
        _label_text_height,
        _request_helper_lanes,
        beside_label_room,
    )
    from nf_metro.layout.phases.guards import PhaseInvariantError

    lanes = _request_helper_lanes(graph, None)
    if not lanes:
        return
    for section in graph.sections.values():
        if lanes_run_along_y(section.direction or "LR"):
            continue
        for sid in section.station_ids:
            station = graph.stations.get(sid)
            side = beside_label_side(graph, sid)
            if station is None or side is None:
                continue
            reach, room = beside_label_room(graph, section, station)
            x0, x1 = sorted(
                (
                    station.x + side * (reach + TB_PILL_EDGE_OFFSET),
                    station.x + side * room,
                )
            )
            half_height = _label_text_height(station.label) / 2
            for lx0, ly0, lx1, ly1 in lanes:
                if (
                    lx0 < x1
                    and lx1 > x0
                    and ly0 < station.y + half_height
                    and ly1 > station.y - half_height
                ):
                    raise PhaseInvariantError(
                        f"a request helper's lane runs through the label room of "
                        f"{sid!r} in {section.id!r}"
                    )


def withdraw_bypass_requests(graph: MetroGraph) -> None:
    """Return *graph* to its authored edges: drop every request helper.

    A path through a request helper is contracted round it, in the canonical
    trace and in the edge list, so a helper another pass inserted on a
    request's leg stays on the contracted leg.  A parser chain helper a request
    spliced onto another line is contracted on that line only.
    """
    state = graph._bypass_request_state
    helpers, spliced = state.known_ids, state.spliced
    graph._bypass_request_state = BypassRequestState(known_ids=helpers, spliced=spliced)
    if not state.helper_ids and not spliced:
        return
    trace = graph.route_resolution
    if state.resolved_edges is not None and graph.edges == state.resolved_edges:
        assert state.authored_edges is not None
        graph.replace_edges(list(state.authored_edges))
        graph.route_resolution = state.authored_trace
    else:
        graph.replace_edges(_contracted_edges(graph.edges, trace, helpers, spliced))
        if trace is not None:
            graph.route_resolution = replace(
                trace,
                authored_edges=tuple(
                    fold_request_helpers(record, helpers, spliced)
                    for record in trace.authored_edges
                ),
                request_helper_ids=tuple(
                    sid for sid in trace.request_helper_ids if sid not in helpers
                ),
            )
    for helper_id in sorted(helpers):
        station = graph.stations.pop(helper_id, None)
        if station is None or station.section_id is None:
            continue
        section = graph.sections.get(station.section_id)
        if section is not None and helper_id in section.station_ids:
            section.station_ids.remove(helper_id)


def _contracted_edges(
    edges: list[Edge],
    trace: RouteResolutionTrace | None,
    helpers: set[str],
    spliced: AbstractSet[tuple[str, str]],
) -> list[Edge]:
    """*edges* with every hop through a helper in *helpers*, or through a
    ``(helper, line)`` of *spliced* on that line, contracted.

    Each contracted hop takes the place of the first edge that entered the
    helper chain it replaces.
    """

    def gone(node: str, line_id: str) -> bool:
        return node in helpers or (node, line_id) in spliced

    bridged: dict[tuple[str, str, str], list[ResolvedEdge]] = defaultdict(list)
    if trace is not None:
        for record in trace.authored_edges:
            for path in record.edge_paths:
                nodes = _nodes(path)
                line_id = path[0].line_id
                i = 0
                while i < len(nodes) - 1:
                    if not gone(nodes[i + 1], line_id):
                        i += 1
                        continue
                    j = i + 1
                    while gone(nodes[j], line_id):
                        j += 1
                    hop = ResolvedEdge(nodes[i], nodes[j], line_id)
                    entry = (nodes[i], nodes[i + 1], line_id)
                    if hop not in bridged[entry]:
                        bridged[entry].append(hop)
                    i = j
    out: list[Edge] = []
    seen: set[tuple[str, str, str]] = set()
    for edge in edges:
        key = (edge.source, edge.target, edge.line_id)
        if not gone(edge.source, edge.line_id) and not gone(edge.target, edge.line_id):
            out.append(edge)
            continue
        for hop in bridged.get(key, []):
            if hop not in seen:
                seen.add(hop)
                out.append(Edge(*hop))
    return out


def _path(request: BypassRequest) -> list[str]:
    """The nodes the request's edge runs through before any of its helpers."""
    return [request.source, *request.chain, request.target]


def _port_layer(
    graph: MetroGraph,
    section: Section,
    port_id: str,
    layers: Mapping[str, int],
) -> float:
    """A port's flow position against the section's station layers.

    A flow-entry-side port sits before every station and a flow-exit-side port
    after every station; a perpendicular port sits one layer outside the
    station it connects to.
    """
    entry_side, exit_side = flow_port_sides(section.direction)
    port = graph.ports.get(port_id)
    side = port.side if port is not None else None
    first, last = min(layers.values()), max(layers.values())
    if side == entry_side:
        return first - 1
    if side == exit_side:
        return last + 1
    if port_id in section.entry_ports:
        reached = [
            layers[e.target] for e in graph.edges_from(port_id) if e.target in layers
        ]
        return min(reached, default=first) - 1
    fed = [layers[e.source] for e in graph.edges_to(port_id) if e.source in layers]
    return max(fed, default=last) + 1


def _flow_position(
    graph: MetroGraph, section: Section, sid: str, layers: Mapping[str, int]
) -> float | None:
    if sid in layers:
        return float(layers[sid])
    if sid in section.entry_ports or sid in section.exit_ports:
        return _port_layer(graph, section, sid, layers)
    return None


def _near_end(
    graph: MetroGraph, request: BypassRequest, tracks: Mapping[str, float]
) -> str | None:
    """The request's in-section end nearest its skipped span, by station id.

    The source when it is a seated station; for a source that is an entry port,
    the station the port feeds on the request's line.
    """
    if request.source in tracks:
        return request.source
    for edge in graph.edges_from(request.source):
        if edge.line_id == request.line_id and edge.target in tracks:
            return edge.target
    return None


def _line_side(
    graph: MetroGraph,
    line_id: str,
    anchor: str,
    lane_sign: float,
    detouring: set[str],
) -> float | None:
    """The track-axis side of *anchor* that *line_id*'s lane stacks on.

    Lanes stack in line-priority order toward ``lane_sign``; a line ranked
    after the anchor's lines that stay on it lies on that side, one ranked
    before on the other.  Lines that all detour round the anchor leave as one
    bundle, so only the lines not in *detouring* part them.  A seam that
    delivers several lines may reorder them later, but its order is not known
    before routing, so priority is the order a helper is seated on.  ``None``
    when no line stays on the anchor to order *line_id* against.
    """
    others = [lid for lid in graph.station_lines(anchor) if lid not in detouring]
    if not others:
        return None
    rank = {lid: i for i, lid in enumerate(graph.lines)}
    gap = rank.get(line_id, len(rank)) - sum(
        rank.get(lid, len(rank)) for lid in others
    ) / len(others)
    if gap == 0.0:
        return None
    return lane_sign if gap > 0 else -lane_sign


def _skirting_side(
    passed: Iterable[str],
    anchor: str,
    tracks: Mapping[str, float],
    flow_on_x: bool,
) -> float:
    """The side a loop passes *anchor* on when no line order picks one.

    The loop passes the stations it skips (*passed*) from outside them: when
    the anchor is the outermost of them on one side only, the loop takes that
    side.  A vertical-flow section's labels stand beside its stations on the
    low-track side, so no loop skirts it there.
    """
    if not flow_on_x:
        return 1.0
    gaps = [tracks[sid] - tracks[anchor] for sid in passed if sid in tracks]
    beyond_high = any(gap > TRACK_TOLERANCE for gap in gaps)
    beyond_low = any(gap < -TRACK_TOLERANCE for gap in gaps)
    return -1.0 if beyond_high and not beyond_low else 1.0


def _column_pitch(
    sub: MetroGraph,
    anchor: str,
    column_members: list[str],
    tracks: Mapping[str, float],
) -> float:
    """The track pitch of the fan *anchor* belongs to, else one whole lane."""
    hubs = {e.source for e in sub.edges_to(anchor)} | {
        e.target for e in sub.edges_from(anchor)
    }
    gaps = [
        abs(tracks[sid] - tracks[anchor])
        for sid in column_members
        if sid != anchor
        and (
            {e.source for e in sub.edges_to(sid)}
            | {e.target for e in sub.edges_from(sid)}
        )
        & hubs
        and abs(tracks[sid] - tracks[anchor]) > TRACK_TOLERANCE
    ]
    return min(gaps, default=LINE_GAP)


def _slot_occupied(
    sub: MetroGraph,
    slot: float,
    pitch: float,
    columns: Collection[int],
    layers: Mapping[str, int],
    tracks: Mapping[str, float],
    exclude: set[str],
) -> bool:
    """Whether a station, or an edge between two stations, holds *slot* in
    any of *columns*.

    A station of a column nearer the slot than one *pitch* holds it too: the
    two would share the lane, so the helper would leave no whole slot.
    """
    if any(
        layers.get(sid) in columns and abs(track - slot) < pitch - TRACK_TOLERANCE
        for sid, track in tracks.items()
        if sid not in exclude
    ):
        return True
    on_slot = {
        sid
        for sid, track in tracks.items()
        if sid not in exclude and abs(track - slot) <= TRACK_TOLERANCE
    }
    return any(
        e.source in on_slot
        and e.target in on_slot
        and any(
            min(layers[e.source], layers[e.target])
            < column
            < max(layers[e.source], layers[e.target])
            for column in columns
        )
        for e in sub.edges
    )


def _plan_request(
    graph: MetroGraph,
    section: Section,
    request: BypassRequest,
    layers: Mapping[str, int],
    tracks: Mapping[str, float],
) -> _Plan | None:
    """Where *request* detours on the section's current tracks, if anywhere.

    A dead end the edge passes is a column of the detour only once the edge
    rides a loop: its parser chain, or a skipped column its leg strikes.  A
    request with a chain crosses every column from the first to the last its
    loop holds, so its lane must be free in each of them.  Raises
    :class:`ChainColumnSkipped` when a station it passes sits in a column one of
    its own chain helpers passes round.
    """

    def flow(sid: str) -> float | None:
        return _flow_position(graph, section, sid, layers)

    p_flow, t_flow = flow(request.source), flow(request.target)
    if p_flow is None or t_flow is None:
        return None
    low, high = sorted((p_flow, t_flow))
    passed = request.skipped | request.dead_ends
    chain = [sid for sid in request.chain if sid in layers]
    served = {
        layers[bypassed]
        for sid in chain
        if (bypassed := graph.stations[sid].bypasses_station_id) is not None
        and bypassed in layers
    }
    by_column: dict[int, list[str]] = defaultdict(list)
    for sid in section.station_ids:
        if sid in passed and sid in layers and low < layers[sid] < high:
            by_column[layers[sid]].append(sid)
    if doubled := sorted(set(by_column) & served):
        raise ChainColumnSkipped(
            f"request {request.source!r} -> {request.target!r} on "
            f"{request.line_id!r} in section {section.id!r} passes "
            f"{sorted(sid for c in doubled for sid in by_column[c])} in "
            f"column(s) {doubled}, which its parser chain already passes"
        )
    if not any(
        request.line_id in graph.station_lines(sid)
        for members in by_column.values()
        for sid in members
    ):
        return None
    columns = sorted(by_column, reverse=p_flow > t_flow)
    near = _near_end(graph, request, tracks)
    if near is None:
        return None
    known = [sid for sid in (request.source, request.target) if sid in tracks] or [near]
    near_track = tracks[near]
    anchors = {}
    for column, members in by_column.items():
        carriers = [
            sid for sid in members if request.line_id in graph.station_lines(sid)
        ]
        anchors[column] = min(
            carriers or members,
            key=lambda sid: (abs(tracks[sid] - near_track), sid),
        )
    loop_columns = (
        set(columns)
        if request.chain
        else {layers[sid] for sid in request.skipped if sid in layers}
    )
    struck = [
        column
        for column in columns
        if column in loop_columns
        and all(
            abs(tracks[end] - tracks[anchors[column]]) <= TRACK_TOLERANCE
            for end in known
        )
    ]
    if not struck:
        return None
    held = {*columns, *served}
    crossed = (
        frozenset(range(min(held), max(held) + 1)) if chain else frozenset(columns)
    )
    return _Plan(columns, anchors, struck[0], (low, high), crossed)


def _crosses_loop(
    chain: _Chain,
    line_id: str,
    columns: list[int],
    span: tuple[float, float],
    side: float,
) -> bool:
    """Whether a loop of *line_id* on *side* would cross *chain*'s loop.

    Two loops of one line that skip different columns but overlap along the
    flow leave and rejoin the line inside each other's span; on one side they
    would run in one row and cross where one rises as the other dips.
    """
    return (
        chain.request.line_id == line_id
        and chain.side == side
        and not set(chain.columns) & set(columns)
        and chain.span[0] < span[1]
        and span[0] < chain.span[1]
    )


def _source_run(
    graph: MetroGraph, section: Section, source: str, run_of: Mapping[str, str]
) -> str:
    """The level run *source* lies on, or *source* alone off every run.

    A port has no track until after the resolver.  One on a flow side lies
    level with the stations it feeds once they share one run; a perpendicular
    port sits on the section's edge, level with none.
    """
    if source in run_of:
        return run_of[source]
    port = graph.ports.get(source)
    if port is not None and port.side in flow_port_sides(section.direction):
        fed = {run_of[e.target] for e in graph.edges_from(source) if e.target in run_of}
        if len(fed) == 1:
            return fed.pop()
    return source


def _fresh_lane(
    sub: MetroGraph,
    planned: _Plan,
    side: float,
    own_chain: list[str],
    layers: Mapping[str, int],
    tracks: dict[str, float],
    lane_of: dict[_LaneKey, tuple[float, str]],
    run: str,
) -> float:
    """A lane on *side* of the anchor of *planned*'s first column.

    The lane step is that column's fan pitch, leaving out the request's own
    chain helpers.  A request with a chain steps outward to the first lane
    that no station but its own chain helpers holds in any column it crosses.
    One without, when its lane is held, opens it instead: every station and
    decided lane from it outward moves one step further out.  A lane another
    source *run* decided in a crossed column holds it like a station: its
    helper has no track until every lane is decided.
    """
    anchor = planned.anchors[planned.first]
    members = [
        sid
        for sid, layer in layers.items()
        if layer == planned.first and sid not in own_chain
    ]
    pitch = _column_pitch(sub, anchor, members, tracks)
    lane = tracks[anchor] + side * pitch

    def taken(slot: float, exclude: set[str]) -> bool:
        return _slot_occupied(
            sub, slot, pitch, planned.crossed, layers, tracks, exclude
        ) or any(
            column in planned.crossed
            and other != run
            and abs(track - slot) < pitch - TRACK_TOLERANCE
            for (column, _side, other), (track, _anchor) in lane_of.items()
        )

    if own_chain:
        while taken(lane, set(own_chain)):
            lane += side * pitch
    elif taken(lane, set()):
        for sid in tracks:
            if side * (tracks[sid] - lane) >= -TRACK_TOLERANCE:
                tracks[sid] += side * pitch
        for key, (held, held_anchor) in lane_of.items():
            if side * (held - lane) >= -TRACK_TOLERANCE:
                lane_of[key] = (held + side * pitch, held_anchor)
    return lane


def resolve_section_bypass_requests(
    graph: MetroGraph,
    section: Section,
    sub: MetroGraph,
    layers: dict[str, int],
    tracks: dict[str, float],
    lane_sign: float,
    lane_step: float,
) -> SectionBypassHelpers:
    """Seat a helper chain for every request of *section* whose leg needs one.

    A request needs a detour when the direct leg would run along the track of
    a station it skips: its seated ends share the track of the nearest
    station of a skipped column.  The chain holds one helper per skipped
    column, all on one lane, decided once per request on the tracks every
    Stage 1.1 track mover has settled:

    - the lane its own parser chain rides, once an earlier request seated it;
    - else the lane a request on the same side from the same source run holds
      at its first column;
    - else a fresh lane beside that column's nearest station
      (:func:`_fresh_lane`).

    A request with a parser chain pins its chain on its lane, each helper in
    the column of the station it passes.

    Every request is judged on the tracks as they stand before any slot is
    opened.  A column a parser chain helper passes on one side takes no other
    helper there for the chain's source run; requests of any line from one
    source run crossing a column on the same side share its helper.

    Each helper's seat is decided here, once, as the section's
    :class:`SectionSeats`; *lane_step* is the section's lane pitch along its
    track axis.  :data:`SeatKind.ROW` helpers join *sub*, *layers*, *tracks*
    and the main graph (with their edges and the canonical trace) before any
    coordinate exists; :data:`SeatKind.MARGIN` helpers stay out of all of
    them until :func:`seat_margin_helpers`.  Returns the ROW helpers.
    """
    state = graph._bypass_request_state
    candidates = [r for r in graph.bypass_requests if r.section_id == section.id]
    present = (
        {(e.source, e.target, e.line_id) for e in graph.edges} if candidates else set()
    )
    requests = [r for r in candidates if _on_graph(r, present)]
    flow_on_x = lanes_run_along_y(section.direction)
    if not requests or not tracks:
        return _seat_nothing(state, section)

    helper_of: dict[_LaneKey, str] = {}
    helper_anchor: dict[str, str] = {}
    helper_lane_anchor: dict[str, str] = {}
    helper_lines: dict[str, list[str]] = defaultdict(list)
    chains: list[_Chain] = []
    decided: list[tuple[_Chain, _Plan]] = []
    # Each (column, side, source run)'s lane and the station that lane is
    # offset from.
    lane_of: dict[_LaneKey, tuple[float, str]] = {}
    chain_at: dict[_LaneKey, str] = {}
    chain_lane_anchor: dict[str, str] = {}
    spliced_chain: set[str] = set()
    assigned = {sid: (layers.get(sid), tracks[sid]) for sid in tracks}
    run_of = level_runs(
        [sid for sid in sub.stations if sid in tracks],
        sub.edges,
        tracks.__getitem__,
        TRACK_TOLERANCE,
    ).run_of

    def flow(sid: str) -> float | None:
        return _flow_position(graph, section, sid, layers)

    ordered = sorted(
        requests,
        key=lambda r: (flow(r.source) or 0.0, r.source, r.target, r.line_id),
    )
    plans = [
        (request, planned)
        for request in ordered
        if (planned := _plan_request(graph, section, request, layers, tracks))
        is not None
    ]
    detouring: dict[int, set[str]] = defaultdict(set)
    for request, planned in plans:
        for column in planned.columns:
            detouring[column].add(request.line_id)

    for request, planned in plans:
        columns, first, span = planned.columns, planned.first, planned.span
        anchor = planned.anchors[first]
        side = _line_side(
            graph, request.line_id, anchor, lane_sign, detouring[first]
        ) or _skirting_side(
            request.skipped | request.dead_ends, anchor, tracks, flow_on_x
        )
        if any(
            _crosses_loop(chain, request.line_id, columns, span, side)
            for chain in chains
        ):
            side = -side
        own_chain = [sid for sid in request.chain if sid in tracks]
        ridden = [sid for sid in own_chain if sid in chain_lane_anchor]
        run = _source_run(graph, section, request.source, run_of)
        if ridden:
            lane_anchor = chain_lane_anchor[ridden[0]]
            lane = tracks[ridden[0]]
            side = 1.0 if lane >= tracks[anchor] else -1.0
        elif (first, side, run) in lane_of:
            lane, lane_anchor = lane_of[(first, side, run)]
        else:
            lane = _fresh_lane(
                sub, planned, side, own_chain, layers, tracks, lane_of, run
            )
            lane_anchor = own_chain[0] if own_chain else anchor
        for sid in own_chain:
            tracks[sid] = lane
            bypassed = graph.stations[sid].bypasses_station_id
            if bypassed is not None and bypassed in layers:
                layers[sid] = layers[bypassed]
            chain_lane_anchor.setdefault(sid, lane_anchor)
            chain_at.setdefault((layers[sid], side, run), sid)
        for column in {*columns, *(layers[sid] for sid in own_chain)}:
            lane_of.setdefault((column, side, run), (lane, lane_anchor))
        chain = _Chain(request, columns, [], side, span, run)
        chains.append(chain)
        decided.append((chain, planned))

    for chain, planned in decided:
        request, side = chain.request, chain.side
        for column in chain.columns:
            key = (column, side, chain.run)
            helper_id = chain_at.get(key) or helper_of.get(key)
            if helper_id is None:
                column_anchor = planned.anchors[column]
                helper_id = (
                    f"{BYPASS_V_PREFIX}{column_anchor}_{request.source}_"
                    f"{'a' if side < 0 else 'b'}{column}"
                )
                helper_of[key] = helper_id
                tracks[helper_id], helper_lane_anchor[helper_id] = lane_of[key]
                layers[helper_id] = column
                helper_anchor[helper_id] = column_anchor
            if helper_id in chain_lane_anchor:
                if helper_id not in request.chain:
                    chain.helpers.append(helper_id)
                    spliced_chain.add(helper_id)
                    state.spliced.add((helper_id, request.line_id))
                continue
            if request.line_id not in helper_lines[helper_id]:
                helper_lines[helper_id].append(request.line_id)
            chain.helpers.append(helper_id)

    if not chains:
        return _seat_nothing(state, section)

    content = [
        tracks[sid]
        for sid, station in sub.stations.items()
        if sid in tracks
        and sid not in helper_anchor
        and sid not in chain_lane_anchor
        and not station.is_port
        and not station.off_track
    ]
    seats = {
        helper_id: HelperSeat(
            helper_id=helper_id,
            section_id=section.id,
            column_anchor=column_anchor,
            lane_anchor=helper_lane_anchor[helper_id],
            slots=_lane_slots(tracks, helper_id, helper_lane_anchor),
            lane_step=lane_step,
            kind=_seat_kind(tracks[helper_id], content),
            layer=layers[helper_id],
            track=tracks[helper_id],
            lines=tuple(helper_lines[helper_id]),
            flow_on_x=flow_on_x,
        )
        for helper_id, column_anchor in helper_anchor.items()
    }
    margin = set(margin_seats(seats))
    for helper_id in margin:
        del tracks[helper_id], layers[helper_id]

    if state.authored_edges is None:
        state.authored_edges = list(graph.edges)
        state.authored_trace = graph.route_resolution
    for helper_id, seat in seats.items():
        state.known_ids.add(helper_id)
        if seat.kind is SeatKind.ROW:
            sub.add_station(Station(id=helper_id, label="", section_id=section.id))
            graph.register_station(_helper_station(seat))
            state.helper_ids.add(helper_id)

    replacements: dict[ResolvedEdge, tuple[ResolvedEdge, ...]] = {}
    for chain in chains:
        line_id = chain.request.line_id
        nodes = _path(chain.request)
        spliced = sorted(
            [*nodes[1:-1], *chain.helpers],
            key=lambda sid: seats[sid].layer if sid in seats else layers[sid],
            reverse=chain.columns[0] > chain.columns[-1],
        )
        merged = [nodes[0], *spliced, nodes[-1]]
        for a, b in zip(nodes, nodes[1:]):
            inner = merged[merged.index(a) : merged.index(b) + 1]
            if len(inner) > 2:
                replacements[ResolvedEdge(a, b, line_id)] = _hops(inner, line_id)

    row = {h: seat for h, seat in seats.items() if h not in margin}
    row_hops, loop_hops, detours = _split_at_margin(replacements, margin)
    _apply_replacements(graph, row_hops, set(row), sub)
    state.replacements.update(row_hops)
    moved = {
        sid
        for sid in chain_lane_anchor
        if assigned[sid][0] != layers[sid]
        or abs(assigned[sid][1] - tracks[sid]) > TRACK_TOLERANCE
    }
    state.seats[section.id] = SectionSeats(
        section.id, seats, loop_hops, detours, frozenset(moved | spliced_chain)
    )
    state.resolved_edges = list(graph.edges)
    return SectionBypassHelpers(
        frozenset(row),
        frozenset(row) | {seat.lane_anchor for seat in row.values()},
        frozenset(chain_lane_anchor),
    )


def _on_graph(request: BypassRequest, present: Container[tuple[str, str, str]]) -> bool:
    """Whether every hop of *request*'s path is an edge of the graph."""
    nodes = _path(request)
    return all((a, b, request.line_id) in present for a, b in zip(nodes, nodes[1:]))


def _seat_nothing(state: BypassRequestState, section: Section) -> SectionBypassHelpers:
    state.seats[section.id] = SectionSeats(section.id, {}, {}, {})
    return SectionBypassHelpers(frozenset(), frozenset())


def _seat_kind(track: float, content: list[float]) -> SeatKind:
    """ROW for a lane strictly between the tracks of the section's stations."""
    if (
        content
        and min(content) + TRACK_TOLERANCE < track < max(content) - TRACK_TOLERANCE
    ):
        return SeatKind.ROW
    return SeatKind.MARGIN


def _lane_slots(
    tracks: Mapping[str, float],
    helper_id: str,
    lane_anchors: Mapping[str, str],
) -> float:
    """The helper's signed lane count from its lane anchor: at most one slot.

    A bypass is a whole-lane detour, so the seat's lane offset is capped at one
    whole lane: :func:`_column_pitch` can return a fan pitch wider than a lane.
    """
    gap = tracks[helper_id] - tracks[lane_anchors[helper_id]]
    return (1.0 if gap >= 0 else -1.0) * min(abs(gap), LINE_GAP)


def _split_at_margin(
    replacements: Mapping[ResolvedEdge, tuple[ResolvedEdge, ...]],
    margin: set[str],
) -> tuple[
    dict[ResolvedEdge, tuple[ResolvedEdge, ...]],
    dict[ResolvedEdge, tuple[ResolvedEdge, ...]],
    dict[ResolvedEdge, tuple[ResolvedEdge, ...]],
]:
    """Split each authored hop's replacement at the MARGIN helpers on it.

    Returns the hops through ROW helpers only, each run through
    MARGIN helpers keyed by the one edge that stands for it until they are
    seated, and each authored hop such a run belongs to with its full hops.
    """
    row_hops: dict[ResolvedEdge, tuple[ResolvedEdge, ...]] = {}
    loop_hops: dict[ResolvedEdge, tuple[ResolvedEdge, ...]] = {}
    detours: dict[ResolvedEdge, tuple[ResolvedEdge, ...]] = {}
    for authored, hops in replacements.items():
        path = _nodes(hops)
        kept = [i for i, sid in enumerate(path) if sid not in margin]
        if len(kept) > 2:
            row_hops[authored] = _hops([path[i] for i in kept], authored.line_id)
        if len(kept) < len(path):
            detours[authored] = hops
            for i, j in zip(kept, kept[1:]):
                if j > i + 1:
                    run = ResolvedEdge(path[i], path[j], authored.line_id)
                    loop_hops[run] = _hops(path[i : j + 1], authored.line_id)
    return row_hops, loop_hops, detours


def _nodes(path: Sequence[ResolvedEdge]) -> list[str]:
    """The stations a hop path visits, in order."""
    return [path[0].source, *(hop.target for hop in path)]


def _hops(nodes: list[str], line_id: str) -> tuple[ResolvedEdge, ...]:
    return tuple(ResolvedEdge(u, v, line_id) for u, v in zip(nodes, nodes[1:]))


def _helper_station(seat: HelperSeat) -> Station:
    return Station(
        id=seat.helper_id,
        label="",
        section_id=seat.section_id,
        is_hidden=True,
        bypasses_station_id=seat.column_anchor,
    )


def _replaced_edges(
    edges: list[Edge],
    replacements: Mapping[ResolvedEdge, Sequence[ResolvedEdge]],
) -> list[Edge]:
    """*edges* with each replaced edge rewritten in place as its hop chain."""
    out: list[Edge] = []
    seen: set[ResolvedEdge] = set()
    for edge in edges:
        hops = replacements.get(resolved_edge_of(edge))
        if hops is None:
            out.append(edge)
            continue
        for hop in hops:
            if hop not in seen:
                seen.add(hop)
                out.append(Edge(*hop))
    return out


def _add_missing_hops(
    graph: MetroGraph, hop_runs: Iterable[Iterable[ResolvedEdge]]
) -> None:
    """Add to *graph* each hop between two of its stations that it lacks."""
    existing = {(e.source, e.target, e.line_id) for e in graph.edges}
    for hops in hop_runs:
        for hop in hops:
            if (
                hop.source in graph.stations
                and hop.target in graph.stations
                and hop not in existing
            ):
                existing.add(hop)
                graph.add_edge(Edge(*hop))


def _apply_replacements(
    graph: MetroGraph,
    replacements: Mapping[ResolvedEdge, Sequence[ResolvedEdge]],
    helper_ids: AbstractSet[str],
    sub: MetroGraph | None = None,
) -> None:
    """Rewrite each replaced edge in place as its hop chain, in graph and trace.

    *helper_ids* are the request helpers the chains pass through.
    """
    if not replacements:
        return
    graph.replace_edges(_replaced_edges(graph.edges, replacements))

    if sub is not None:
        _add_missing_hops(sub, replacements.values())

    trace = graph.route_resolution
    if trace is None:
        return
    from nf_metro.parser.resolve import _expand_resolved_authored_edges

    graph.route_resolution = replace(
        trace,
        authored_edges=_expand_resolved_authored_edges(
            trace.authored_edges,
            {edge: [tuple(hops)] for edge, hops in replacements.items()},
        ),
        request_helper_ids=tuple(sorted({*trace.request_helper_ids, *helper_ids})),
    )


def authored_hops(graph: MetroGraph, edge: ResolvedEdge) -> tuple[ResolvedEdge, ...]:
    """The hops that realise the authored hop *edge* in this pass."""
    return graph._bypass_request_state.replacements.get(edge, (edge,))


def authored_targets(graph: MetroGraph, station_id: str) -> set[str]:
    """The targets of *station_id*'s edges, read through request helpers.

    A hop into a request helper stands for the authored hop it detours, so its
    target is that hop's target, not the helper.
    """
    state = graph._bypass_request_state
    targets = {
        edge.target
        for edge in graph.edges_from(station_id)
        if edge.target not in state.helper_ids
    }
    targets.update(
        authored.target
        for authored, hops in state.replacements.items()
        if authored.source == station_id and hops[0].target in state.helper_ids
    )
    return targets
