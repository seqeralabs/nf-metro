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
:func:`seat_margin_helpers` adds it at Stage 6.18a).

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

from nf_metro.layout.constants import LINE_GAP, SAME_COORD_TOLERANCE
from nf_metro.layout.geometry import flow_port_sides, lanes_run_along_y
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
    ResolvedAuthoredEdge,
    ResolvedEdge,
    RouteResolutionTrace,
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


@dataclass(frozen=True)
class _Plan:
    """Where one request detours: its skipped columns in flow order, each
    column's anchor, the first column whose anchor its leg would strike, and
    the flow span between its ends."""

    columns: list[int]
    anchors: dict[int, str]
    first: int
    span: tuple[float, float]


@dataclass(frozen=True)
class SectionBypassHelpers:
    """The ROW helpers one section's requests resolved to.

    ``lanes`` holds those helpers and the stations whose track each helper's
    lane is offset from.
    """

    helper_ids: frozenset[str]
    lanes: frozenset[str]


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
    """

    section_id: str
    seats: Mapping[str, HelperSeat]
    loop_hops: Mapping[ResolvedEdge, tuple[ResolvedEdge, ...]]
    detours: Mapping[ResolvedEdge, tuple[ResolvedEdge, ...]]


class HelperSeatsUndecided(RuntimeError):
    """A stage read a section's helper seats before its Stage 1.1 decided them."""


class HelperSeatTaken(RuntimeError):
    """A MARGIN helper's seat holds another station of its section."""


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
    """The request helpers in *graph*: ROW, and MARGIN once Stage 6.18a seats them.

    Read it live; it grows at that stage.
    """
    return graph._bypass_request_state.helper_ids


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


def unseated_margin_loops(graph: MetroGraph, section_id: str) -> list[HelperSeat]:
    """*section_id*'s MARGIN helpers while they are not yet stations."""
    if graph._bypass_request_state.margin_seated:
        return []
    return [
        seat
        for seat in section_seats(graph, section_id).values()
        if seat.kind is SeatKind.MARGIN
    ]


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
    hop = ResolvedEdge(edge.source, edge.target, edge.line_id)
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


def margin_seated_view(graph: MetroGraph) -> MetroGraph:
    """*graph* as drawn with its MARGIN loops in their seats.

    Slots read before Stage 6.18a miss the MARGIN loops, which are no stations
    until then; this copy seats them beside their anchors as they stand.
    *graph* itself once they are seated.
    """
    state = graph._bypass_request_state
    if state.margin_seated or not any(
        seat.kind is SeatKind.MARGIN
        for record in state.seats.values()
        for seat in record.seats.values()
    ):
        return graph
    view = copy.copy(graph)
    view.stations = dict(graph.stations)
    view.sections = {
        sid: replace(section, station_ids=list(section.station_ids))
        for sid, section in graph.sections.items()
    }
    view._bypass_request_state = replace(
        state,
        helper_ids=set(state.helper_ids),
        replacements=dict(state.replacements),
    )
    _seat(view, taken_raises=False)
    return view


def seat_margin_helpers(graph: MetroGraph) -> None:
    """Add every MARGIN helper to the graph at its seat, with its hops.

    Runs once per layout pass, after the last stage that moves stations within
    a row, so the anchors a seat reads are settled.
    """
    if graph._bypass_request_state.margin_seated:
        raise RuntimeError("MARGIN request helpers are already seated this pass")
    _seat(graph, taken_raises=True)


def _seat(graph: MetroGraph, *, taken_raises: bool) -> None:
    state = graph._bypass_request_state
    state.margin_seated = True
    was_resolved = (
        state.resolved_edges is not None and graph.edges == state.resolved_edges
    )
    for record in state.seats.values():
        margin = [s for s in record.seats.values() if s.kind is SeatKind.MARGIN]
        if not margin:
            continue
        section = graph.sections[record.section_id]
        for seat in margin:
            x, y = seat_position(graph, seat)
            if taken_raises:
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
        _apply_replacements(graph, record.loop_hops, {s.helper_id for s in margin})
        state.replacements.update(record.detours)
    if was_resolved:
        state.resolved_edges = list(graph.edges)


def withdraw_bypass_requests(graph: MetroGraph) -> None:
    """Return *graph* to its authored edges: drop every request helper.

    A path through a request helper is contracted round it, in the canonical
    trace and in the edge list, so a helper another pass inserted on a
    request's leg stays on the contracted leg.
    """
    state = graph._bypass_request_state
    helpers = state.known_ids
    graph._bypass_request_state = BypassRequestState(known_ids=helpers)
    if not state.helper_ids:
        return
    trace = graph.route_resolution
    if state.resolved_edges is not None and graph.edges == state.resolved_edges:
        assert state.authored_edges is not None
        graph.replace_edges(list(state.authored_edges))
        graph.route_resolution = state.authored_trace
    else:
        graph.replace_edges(_contracted_edges(graph.edges, trace, helpers))
        if trace is not None:
            graph.route_resolution = replace(
                trace,
                authored_edges=tuple(
                    _contract_record(record, helpers) for record in trace.authored_edges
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


def _contract_path(
    path: tuple[ResolvedEdge, ...], helpers: set[str]
) -> tuple[ResolvedEdge, ...]:
    nodes = _nodes(path)
    kept = [node for node in nodes if node not in helpers]
    line_id = path[0].line_id
    return tuple(ResolvedEdge(a, b, line_id) for a, b in zip(kept, kept[1:]))


def _contract_record(
    record: ResolvedAuthoredEdge, helpers: set[str]
) -> ResolvedAuthoredEdge:
    paths: list[tuple[ResolvedEdge, ...]] = []
    for path in record.edge_paths:
        contracted = _contract_path(path, helpers)
        if contracted not in paths:
            paths.append(contracted)
    return ResolvedAuthoredEdge(record.authored_edge_id, tuple(paths))


def _contracted_edges(
    edges: list[Edge], trace: RouteResolutionTrace | None, helpers: set[str]
) -> list[Edge]:
    """*edges* with every hop through a helper in *helpers* contracted.

    Each contracted hop takes the place of the first edge that entered the
    helper chain it replaces.
    """
    bridged: dict[tuple[str, str, str], list[ResolvedEdge]] = defaultdict(list)
    if trace is not None:
        for record in trace.authored_edges:
            for path in record.edge_paths:
                nodes = _nodes(path)
                line_id = path[0].line_id
                i = 0
                while i < len(nodes) - 1:
                    if nodes[i + 1] not in helpers:
                        i += 1
                        continue
                    j = i + 1
                    while nodes[j] in helpers:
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
        if edge.source not in helpers and edge.target not in helpers:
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
    sub: MetroGraph,
    section: Section,
    anchor: str,
    columns: Collection[int],
    layers: Mapping[str, int],
    tracks: Mapping[str, float],
    helpers: Container[str],
) -> float:
    """The side a loop passes *anchor* on when no line order picks one.

    When the anchor is the outermost station of the columns the loop crosses
    on one side only, the loop skirts those columns on that side rather than
    running between their stations.  A vertical-flow section's labels stand
    beside its stations on the low-track side, so no loop skirts it there.
    """
    if not lanes_run_along_y(section.direction):
        return 1.0
    beyond = {
        sign: any(
            sign * (tracks[sid] - tracks[anchor]) > TRACK_TOLERANCE
            for sid in tracks
            if layers.get(sid) in columns
            and sid not in helpers
            and sid in sub.stations
            and not sub.stations[sid].is_port
        )
        for sign in (1.0, -1.0)
    }
    return -1.0 if beyond[1.0] and not beyond[-1.0] else 1.0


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
    rides a loop: its parser chain, or a skipped column its leg strikes.
    """

    def flow(sid: str) -> float | None:
        return _flow_position(graph, section, sid, layers)

    p_flow, t_flow = flow(request.source), flow(request.target)
    if p_flow is None or t_flow is None:
        return None
    low, high = sorted((p_flow, t_flow))
    passed = request.skipped | request.dead_ends
    by_column: dict[int, list[str]] = defaultdict(list)
    for sid in section.station_ids:
        if sid in passed and sid in layers and low < layers[sid] < high:
            by_column[layers[sid]].append(sid)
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
    return _Plan(columns, anchors, struck[0], (low, high))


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
    column, all on one lane beside the first such column's nearest station; a
    slot is opened first when a station or run holds that lane in any column
    the chain crosses.
    Requests of any line crossing a column on the same side share its helper.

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

    helper_of: dict[tuple[int, float], str] = {}
    helper_anchor: dict[str, str] = {}
    helper_lane_anchor: dict[str, str] = {}
    helper_lines: dict[str, list[str]] = defaultdict(list)
    chains: list[_Chain] = []

    def flow(sid: str) -> float | None:
        return _flow_position(graph, section, sid, layers)

    ordered = sorted(
        requests,
        key=lambda r: (flow(r.source) or 0.0, r.source, r.target, r.line_id),
    )
    detouring: dict[int, set[str]] = defaultdict(set)
    for request in ordered:
        planned = _plan_request(graph, section, request, layers, tracks)
        if planned is not None:
            for column in planned.columns:
                detouring[column].add(request.line_id)

    for request in ordered:
        planned = _plan_request(graph, section, request, layers, tracks)
        if planned is None:
            continue
        columns, first, span = planned.columns, planned.first, planned.span
        anchor = planned.anchors[first]
        side = _line_side(graph, request.line_id, anchor, lane_sign, detouring[first])
        if side is None:
            side = _skirting_side(
                sub, section, anchor, columns, layers, tracks, helper_anchor
            )
        if any(
            _crosses_loop(chain, request.line_id, columns, span, side)
            for chain in chains
        ):
            side = -side
        seated_chain = [sid for sid in request.chain if sid in tracks]
        if seated_chain:
            lane_anchor = seated_chain[0]
            lane = tracks[lane_anchor]
            side = 1.0 if lane >= tracks[anchor] else -1.0
        shared = helper_of.get((first, side))
        if seated_chain:
            pass
        elif shared is not None:
            lane = tracks[shared]
        else:
            members = [sid for sid, layer in layers.items() if layer == first]
            pitch = _column_pitch(sub, anchor, members, tracks)
            lane = tracks[anchor] + side * pitch
            if _slot_occupied(
                sub, lane, pitch, columns, layers, tracks, set(helper_anchor)
            ):
                for sid in tracks:
                    if side * (tracks[sid] - lane) >= -TRACK_TOLERANCE:
                        tracks[sid] += side * pitch
        helpers: list[str] = []
        for column in columns:
            key = (column, side)
            helper_id = helper_of.get(key)
            if helper_id is None:
                column_anchor = planned.anchors[column]
                helper_id = (
                    f"{BYPASS_V_PREFIX}{column_anchor}_{request.source}_"
                    f"{'a' if side < 0 else 'b'}{column}"
                )
                helper_of[key] = helper_id
                tracks[helper_id] = lane
                layers[helper_id] = column
                helper_anchor[helper_id] = column_anchor
                helper_lane_anchor[helper_id] = (
                    lane_anchor
                    if seated_chain
                    else anchor
                    if shared is None
                    else helper_lane_anchor[shared]
                )
            if request.line_id not in helper_lines[helper_id]:
                helper_lines[helper_id].append(request.line_id)
            helpers.append(helper_id)
        chains.append(_Chain(request, columns, helpers, side, span))

    if not chains:
        return _seat_nothing(state, section)

    content = [
        tracks[sid]
        for sid, station in sub.stations.items()
        if sid in tracks
        and sid not in helper_anchor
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
    margin = {h for h, seat in seats.items() if seat.kind is SeatKind.MARGIN}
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
    state.seats[section.id] = SectionSeats(section.id, seats, loop_hops, detours)
    state.resolved_edges = list(graph.edges)
    return SectionBypassHelpers(
        frozenset(row), frozenset(row) | {seat.lane_anchor for seat in row.values()}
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
    """The helper's signed lane count from its lane anchor: at most one slot."""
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
        hops = replacements.get(ResolvedEdge(edge.source, edge.target, edge.line_id))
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
