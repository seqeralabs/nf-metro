"""Resolve same-line bypass requests on a section's seated tracks.

The parser records an edge that skips stations its own line runs through as a
:class:`~nf_metro.parser.model.BypassRequest` and leaves the edge direct.  Once
:func:`~nf_metro.layout.ordering.assign_tracks` has seated the section's
stations, :func:`resolve_section_bypass_requests` decides each request from
those tracks and, where the direct leg would run along a skipped station's
track, rewrites it as one chain of hidden helpers, one per skipped column, all
on one lane one column slot off the skipped stations.

The helpers are derived state of one layout pass.
:func:`withdraw_bypass_requests` returns the graph to its authored edges at the
start of every pass, so each pass decides afresh from its own tracks and no
reader that runs before track assignment ever sees a helper.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace

from nf_metro.layout.constants import LINE_GAP
from nf_metro.layout.geometry import lanes_run_along_y
from nf_metro.parser.model import (
    BYPASS_V_PREFIX,
    BypassRequest,
    BypassRequestState,
    Edge,
    MetroGraph,
    PortSide,
    Section,
    Station,
    is_bypass_v,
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
    column's anchor, and the first column whose anchor its leg would strike."""

    columns: list[int]
    anchors: dict[int, str]
    first: int


@dataclass(frozen=True)
class SectionBypassHelpers:
    """The helpers one section's requests resolved to.

    ``anchors`` names the station each helper skips, whose column it sits in;
    ``lane_anchors`` the station whose track the helper's lane is offset from.
    """

    helper_ids: frozenset[str]
    anchors: Mapping[str, str]
    lane_anchors: Mapping[str, str]
    flow_on_x: bool


def withdraw_bypass_requests(graph: MetroGraph) -> None:
    """Return *graph* to its authored edges: drop every request helper.

    A path through a request helper is contracted round it, in the canonical
    trace and in the edge list, so a helper another pass inserted on a
    request's leg stays on the contracted leg.
    """
    state = graph._bypass_request_state
    if not state.helper_ids and not state.absorbed:
        return
    helpers = state.known_ids
    trace = graph.route_resolution
    if state.resolved_edges is not None and graph.edges == state.resolved_edges:
        assert state.authored_edges is not None
        graph.replace_edges(list(state.authored_edges))
        graph.route_resolution = state.authored_trace
    else:
        if state.unabsorbed:
            trace = _unabsorb(graph, state.unabsorbed)
        graph.replace_edges(_contracted_edges(graph.edges, trace, helpers))
        if trace is not None:
            graph.route_resolution = replace(
                trace,
                authored_edges=tuple(
                    _contract_record(record, helpers) for record in trace.authored_edges
                ),
            )
    for helper_id in sorted(helpers):
        station = graph.stations.pop(helper_id, None)
        if station is None or station.section_id is None:
            continue
        section = graph.sections.get(station.section_id)
        if section is not None and helper_id in section.station_ids:
            section.station_ids.remove(helper_id)
    if state.absorbed:
        assert state.station_order is not None
        graph.stations.update(state.absorbed)
        ordered = [sid for sid in state.station_order if sid in graph.stations]
        graph.stations = {
            sid: graph.stations[sid]
            for sid in dict.fromkeys([*ordered, *graph.stations])
        }
        for section_id, station_ids in state.section_station_ids.items():
            graph.sections[section_id].station_ids = list(station_ids)
    graph._bypass_request_state = BypassRequestState(known_ids=helpers)


def _unabsorb(
    graph: MetroGraph, unabsorbed: Mapping[ResolvedEdge, list[ResolvedEdge]]
) -> RouteResolutionTrace | None:
    """Put back the hops through foreign helpers a pass folded into hosts."""
    edges: list[Edge] = []
    seen: set[ResolvedEdge] = set()
    for e in graph.edges:
        key = ResolvedEdge(e.source, e.target, e.line_id)
        for hop in unabsorbed.get(key, [key]):
            if hop not in seen:
                seen.add(hop)
                edges.append(Edge(hop.source, hop.target, hop.line_id))
    graph.replace_edges(edges)

    def restored(path: tuple[ResolvedEdge, ...]) -> tuple[ResolvedEdge, ...]:
        out: list[ResolvedEdge] = []
        node = path[0].source
        for i, hop in enumerate(path):
            options = unabsorbed.get(hop, [hop])
            if not options:
                continue
            later = path[i + 1] if i + 1 < len(path) else None
            pick = next(
                (
                    o
                    for o in options
                    if o.source == node
                    and (
                        later is None
                        or any(
                            n.source == o.target for n in unabsorbed.get(later, [later])
                        )
                    )
                ),
                options[0],
            )
            out.append(pick)
            node = pick.target
        return tuple(out)

    trace = graph.route_resolution
    if trace is not None:
        trace = replace(
            trace,
            authored_edges=tuple(
                ResolvedAuthoredEdge(
                    record.authored_edge_id,
                    tuple(dict.fromkeys(restored(p) for p in record.edge_paths)),
                )
                for record in trace.authored_edges
            ),
        )
        graph.route_resolution = trace
    return trace


def _contract_path(
    path: tuple[ResolvedEdge, ...], helpers: set[str]
) -> tuple[ResolvedEdge, ...]:
    nodes = [path[0].source, *(edge.target for edge in path)]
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
                nodes = [path[0].source, *(edge.target for edge in path)]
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
                out.append(Edge(hop.source, hop.target, hop.line_id))
    return out


def _path(request: BypassRequest) -> list[str]:
    """The nodes the request's edge runs through before any of its helpers."""
    return [request.source, *request.chain, request.target]


def _flow_sides(direction: str) -> tuple[PortSide, PortSide]:
    sides = {
        "LR": (PortSide.LEFT, PortSide.RIGHT),
        "RL": (PortSide.RIGHT, PortSide.LEFT),
        "TB": (PortSide.TOP, PortSide.BOTTOM),
        "BT": (PortSide.BOTTOM, PortSide.TOP),
    }
    return sides.get(direction, sides["LR"])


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
    entry_side, exit_side = _flow_sides(section.direction)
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


def _known_ends(
    graph: MetroGraph, request: BypassRequest, tracks: Mapping[str, float]
) -> list[str]:
    """The request's ends whose tracks are already seated."""
    ends = [request.source, request.target]
    known = [sid for sid in ends if sid in tracks]
    if not known:
        near = _near_end(graph, request, tracks)
        if near is not None:
            known = [near]
    return known


def _line_side(
    graph: MetroGraph,
    line_id: str,
    anchor: str,
    lane_sign: float,
    detouring: set[str],
) -> float:
    """The track-axis side of *anchor* that *line_id*'s lane stacks on.

    Lanes stack in line-priority order toward ``lane_sign``; a line ranked
    after the anchor's lines that stay on it lies on that side, one ranked
    before on the other.  Lines that all detour round the anchor leave as one
    bundle, so only the lines not in *detouring* part them.  A seam that
    delivers several lines may reorder them later, but its order is not known
    before routing, so priority is the order a helper is seated on.  With no
    line staying on the anchor the ``+1`` default holds.
    """
    others = [lid for lid in graph.station_lines(anchor) if lid not in detouring]
    if not others:
        return 1.0
    rank = {lid: i for i, lid in enumerate(graph.lines)}
    gap = rank.get(line_id, len(rank)) - sum(
        rank.get(lid, len(rank)) for lid in others
    ) / len(others)
    if gap == 0.0:
        return 1.0
    return lane_sign if gap > 0 else -lane_sign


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
    column: int,
    layers: Mapping[str, int],
    tracks: Mapping[str, float],
    exclude: set[str],
) -> bool:
    """Whether a station, or an edge between two stations, holds *slot* there."""
    on_slot = {
        sid
        for sid, track in tracks.items()
        if sid not in exclude and abs(track - slot) <= TRACK_TOLERANCE
    }
    if any(layers.get(sid) == column for sid in on_slot):
        return True
    return any(
        e.source in on_slot
        and e.target in on_slot
        and min(layers[e.source], layers[e.target])
        < column
        < max(layers[e.source], layers[e.target])
        for e in sub.edges
    )


def _plan_request(
    graph: MetroGraph,
    section: Section,
    request: BypassRequest,
    layers: Mapping[str, int],
    tracks: Mapping[str, float],
) -> _Plan | None:
    """Where *request* detours on the section's current tracks, if anywhere."""

    def flow(sid: str) -> float | None:
        return _flow_position(graph, section, sid, layers)

    p_flow, t_flow = flow(request.source), flow(request.target)
    if p_flow is None or t_flow is None:
        return None
    low, high = sorted((p_flow, t_flow))
    by_column: dict[int, list[str]] = defaultdict(list)
    for sid in section.station_ids:
        if sid in request.skipped and sid in layers and low < layers[sid] < high:
            by_column[layers[sid]].append(sid)
    if not any(
        request.line_id in graph.station_lines(sid)
        for members in by_column.values()
        for sid in members
    ):
        return None
    columns = sorted(by_column, reverse=p_flow > t_flow)
    known = _known_ends(graph, request, tracks)
    near = _near_end(graph, request, tracks)
    if not known or near is None:
        return None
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
    struck = [
        column
        for column in columns
        if all(
            abs(tracks[end] - tracks[anchors[column]]) <= TRACK_TOLERANCE
            for end in known
        )
    ]
    if not struck:
        return None
    return _Plan(columns, anchors, struck[0])


def _foreign_on_slot(
    graph: MetroGraph,
    foreign: list[str],
    column: int,
    anchor: str,
    lane: float,
    layers: Mapping[str, int],
    tracks: Mapping[str, float],
) -> str | None:
    """The foreign helper round *anchor* nearest it inside the slot to *lane*.

    A request whose slot already holds a loop of another line round the same
    station on the same side shares that loop rather than nesting a second
    one outside it.
    """
    reach = lane - tracks[anchor]
    within = [
        sid
        for sid in foreign
        if layers.get(sid) == column
        and graph.stations[sid].bypasses_station_id == anchor
        and 0 < (tracks[sid] - tracks[anchor]) / reach <= 1 + TRACK_TOLERANCE
    ]
    return min(
        within, key=lambda sid: (abs(tracks[sid] - tracks[anchor]), sid), default=None
    )


def _chain_ends(graph: MetroGraph, helper_id: str, line_id: str) -> tuple[str, str]:
    """The stations a helper chain of *line_id* through *helper_id* joins."""
    source = target = helper_id
    while is_bypass_v(source):
        source = next(e.source for e in graph.edges_to(source) if e.line_id == line_id)
    while is_bypass_v(target):
        target = next(
            e.target for e in graph.edges_from(target) if e.line_id == line_id
        )
    return source, target


def _side_of_row(
    graph: MetroGraph, chain: _Chain, helper_id: str, tracks: Mapping[str, float]
) -> float:
    """The side of *chain*'s near end that *helper_id* detours on."""
    near = _near_end(graph, chain.request, tracks)
    row = tracks[near] if near is not None else tracks[helper_id]
    return 1.0 if tracks[helper_id] > row else -1.0


def _foreign_hosts(
    graph: MetroGraph,
    foreign: list[str],
    hosts: Mapping[str, str],
    helper_of: Mapping[tuple[int, float], str],
    chains: list[_Chain],
    layers: Mapping[str, int],
    tracks: Mapping[str, float],
) -> dict[str, str]:
    """The request-side helper each foreign helper joins, where it joins one.

    A foreign helper on the side of its anchor that a request helper already
    loops round joins that loop: two loops never nest round one station.  A
    foreign chain between the same two stations as a request chain, detouring
    to the same side of the row it leaves, is one bundle with it, so it rides
    that chain in every column the chain loops.
    """
    joined: dict[str, str] = {}
    for sid in foreign:
        if sid in hosts:
            continue
        anchor = graph.stations[sid].bypasses_station_id
        if anchor is None or anchor not in tracks:
            continue
        column = layers[sid]
        side = 1.0 if tracks[sid] > tracks[anchor] else -1.0
        host = helper_of.get((column, side))
        if host is not None and hosts.get(host) == anchor:
            joined[sid] = host
            continue
        for line_id in sorted(graph.station_lines(sid)):
            ends = _chain_ends(graph, sid, line_id)
            host = next(
                (
                    chain.helpers[chain.columns.index(column)]
                    for chain in chains
                    if (chain.request.source, chain.request.target) == ends
                    and column in chain.columns
                    and _side_of_row(graph, chain, sid, tracks) == chain.side
                ),
                None,
            )
            if host is not None:
                joined[sid] = host
                break
    return joined


def _absorb_foreign_helpers(
    graph: MetroGraph,
    section: Section,
    sub: MetroGraph,
    layers: dict[str, int],
    tracks: dict[str, float],
    joined: Mapping[str, str],
) -> None:
    """Fold each foreign helper in *joined* into its host, for this pass."""
    if not joined:
        return
    state = graph._bypass_request_state
    if state.station_order is None:
        state.station_order = list(graph.stations)
    state.section_station_ids.setdefault(section.id, list(section.station_ids))

    def mapped(sid: str) -> str:
        return joined.get(sid, sid)

    originals: dict[ResolvedEdge, list[ResolvedEdge]] = defaultdict(list)
    for e in graph.edges:
        hop = ResolvedEdge(e.source, e.target, e.line_id)
        originals[ResolvedEdge(mapped(e.source), mapped(e.target), e.line_id)].append(
            hop
        )
    state.unabsorbed.update(
        {key: hops for key, hops in originals.items() if hops != [key]}
    )

    def rewired(edges: list[Edge]) -> list[Edge]:
        out: list[Edge] = []
        seen: set[tuple[str, str, str]] = set()
        for e in edges:
            key = (mapped(e.source), mapped(e.target), e.line_id)
            if key not in seen:
                seen.add(key)
                out.append(Edge(*key))
        return out

    graph.replace_edges(rewired(graph.edges))
    sub.replace_edges(rewired(sub.edges))
    trace = graph.route_resolution
    if trace is not None:
        graph.route_resolution = replace(
            trace,
            authored_edges=tuple(
                ResolvedAuthoredEdge(
                    record.authored_edge_id,
                    tuple(
                        dict.fromkeys(
                            tuple(
                                ResolvedEdge(
                                    mapped(e.source), mapped(e.target), e.line_id
                                )
                                for e in path
                            )
                            for path in record.edge_paths
                        )
                    ),
                )
                for record in trace.authored_edges
            ),
        )
    for sid in joined:
        state.absorbed[sid] = graph.stations.pop(sid)
        sub.stations.pop(sid, None)
        section.station_ids.remove(sid)
        tracks.pop(sid, None)
        layers.pop(sid, None)


def _flow_span(
    graph: MetroGraph,
    section: Section,
    request: BypassRequest,
    layers: Mapping[str, int],
) -> tuple[float, float]:
    ends = [
        _flow_position(graph, section, sid, layers)
        for sid in (request.source, request.target)
    ]
    low, high = sorted(e for e in ends if e is not None)
    return low, high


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
) -> SectionBypassHelpers:
    """Seat a helper chain for every request of *section* whose leg needs one.

    A request needs a detour when the direct leg would run along the track of
    a station it skips: its seated ends share the track of the nearest
    station of a skipped column.  The chain then holds one helper per skipped
    column, all on one lane: the first such column's nearest station offset by
    that column's slot, toward the side the request's line stacks on.  When a
    station or a run between two stations already holds that lane in the
    column, one whole slot is opened there for the whole section first.
    Requests of any line crossing a column on the same side share its helper.

    The helpers join *sub*, *layers* and *tracks* and the main graph (with
    their edges and the canonical trace) before any coordinate exists.
    """
    present = {(e.source, e.target, e.line_id) for e in graph.edges}
    requests = [
        r
        for r in graph.bypass_requests
        if r.section_id == section.id
        and all((a, b, r.line_id) in present for a, b in zip(_path(r), _path(r)[1:]))
    ]
    if not requests or not tracks:
        return SectionBypassHelpers(frozenset(), {}, {}, True)
    state = graph._bypass_request_state
    foreign = sorted(
        sid
        for sid in section.station_ids
        if is_bypass_v(sid) and sid in tracks and sid not in state.known_ids
    )

    helper_of: dict[tuple[int, float], str] = {}
    helper_track: dict[str, float] = {}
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
        columns, first = planned.columns, planned.first
        anchor_of = planned.anchors.__getitem__
        anchor = anchor_of(first)
        side = _line_side(graph, request.line_id, anchor, lane_sign, detouring[first])
        span = _flow_span(graph, section, request, layers)
        if any(
            _crosses_loop(chain, request.line_id, columns, span, side)
            for chain in chains
        ):
            side = -side
        carried = [sid for sid in request.chain if sid in tracks]
        if carried:
            lane_anchor = carried[0]
            lane = tracks[lane_anchor]
            side = 1.0 if lane >= tracks[anchor] else -1.0
        shared = helper_of.get((first, side))
        if carried:
            pass
        elif shared is not None:
            lane = helper_track[shared]
        else:
            members = [sid for sid, layer in layers.items() if layer == first]
            pitch = _column_pitch(sub, anchor, members, tracks)
            lane = tracks[anchor] + side * pitch
            held = _foreign_on_slot(graph, foreign, first, anchor, lane, layers, tracks)
            if held is not None:
                helper_of[(first, side)] = shared = held
                helper_track[held] = lane = tracks[held]
            elif _slot_occupied(sub, lane, first, layers, tracks, set(helper_track)):
                for sid in tracks:
                    if side * (tracks[sid] - lane) >= -TRACK_TOLERANCE:
                        tracks[sid] += side * pitch
                helper_track.update({hid: tracks[hid] for hid in helper_track})
        helpers: list[str] = []
        for column in columns:
            key = (column, side)
            helper_id = helper_of.get(key)
            if helper_id is None:
                column_anchor = anchor_of(column)
                helper_id = (
                    f"{BYPASS_V_PREFIX}{column_anchor}_{request.source}_"
                    f"{'a' if side < 0 else 'b'}{column}"
                )
                helper_of[key] = helper_id
                helper_track[helper_id] = lane
                tracks[helper_id] = lane
                layers[helper_id] = column
                helper_anchor[helper_id] = column_anchor
                helper_lane_anchor[helper_id] = (
                    lane_anchor
                    if carried
                    else helper_lane_anchor.get(shared, anchor)
                    if shared is not None
                    else anchor
                )
            if request.line_id not in helper_lines[helper_id]:
                helper_lines[helper_id].append(request.line_id)
            helpers.append(helper_id)
        chains.append(_Chain(request, columns, helpers, side, span))

    if not chains:
        return SectionBypassHelpers(frozenset(), {}, {}, True)

    if state.authored_edges is None:
        state.authored_edges = list(graph.edges)
        state.authored_trace = graph.route_resolution
    for helper_id, anchor in helper_anchor.items():
        sub.add_station(Station(id=helper_id, label="", section_id=section.id))
        graph.register_station(
            Station(
                id=helper_id,
                label="",
                section_id=section.id,
                is_hidden=True,
                bypasses_station_id=anchor,
            )
        )
        state.helper_ids.add(helper_id)
        state.known_ids.add(helper_id)

    replacements: dict[tuple[str, str, str], list[ResolvedEdge]] = {}
    for chain in chains:
        request = chain.request
        nodes = _path(request)
        spliced = sorted(
            [*nodes[1:-1], *chain.helpers],
            key=lambda sid: layers[sid],
            reverse=chain.columns[0] > chain.columns[-1],
        )
        merged = [nodes[0], *spliced, nodes[-1]]
        for a, b in zip(nodes, nodes[1:]):
            inner = merged[merged.index(a) : merged.index(b) + 1]
            if len(inner) > 2:
                replacements[(a, b, request.line_id)] = [
                    ResolvedEdge(u, v, request.line_id)
                    for u, v in zip(inner, inner[1:])
                ]
    _apply_replacements(graph, sub, replacements)
    for (a, b, line_id), hops in replacements.items():
        if any(hop.target in foreign for hop in hops[:-1]):
            state.unabsorbed[hops[0]] = [ResolvedEdge(a, b, line_id)]
            state.unabsorbed.update({hop: [] for hop in hops[1:]})
    for chain in chains:
        for sid in chain.request.chain:
            carried_anchor = (
                graph.stations[sid].bypasses_station_id if sid in tracks else None
            )
            if carried_anchor in tracks and is_bypass_v(sid):
                assert carried_anchor is not None
                side = 1.0 if tracks[sid] > tracks[carried_anchor] else -1.0
                helper_of.setdefault((layers[sid], side), sid)
    hosts = {
        **{h: a for h, a in helper_anchor.items()},
        **{
            h: graph.stations[h].bypasses_station_id or ""
            for h in helper_of.values()
            if h not in helper_anchor
        },
    }
    _absorb_foreign_helpers(
        graph,
        section,
        sub,
        layers,
        tracks,
        _foreign_hosts(graph, foreign, hosts, helper_of, chains, layers, tracks),
    )
    state.resolved_edges = list(graph.edges)
    return SectionBypassHelpers(
        frozenset(helper_anchor),
        dict(helper_anchor),
        dict(helper_lane_anchor),
        lanes_run_along_y(section.direction),
    )


def _apply_replacements(
    graph: MetroGraph,
    sub: MetroGraph,
    replacements: Mapping[tuple[str, str, str], list[ResolvedEdge]],
) -> None:
    """Rewrite each replaced edge in place as its hop chain, in graph and trace."""
    out: list[Edge] = []
    seen: set[tuple[str, str, str]] = set()
    for edge in graph.edges:
        hops = replacements.get((edge.source, edge.target, edge.line_id))
        if hops is None:
            out.append(edge)
            continue
        for hop in hops:
            if hop not in seen:
                seen.add(hop)
                out.append(Edge(hop.source, hop.target, hop.line_id))
    graph.replace_edges(out)
    graph._bypass_request_state.replacements.update(
        {ResolvedEdge(*key): tuple(hops) for key, hops in replacements.items()}
    )

    sub_ids = set(sub.stations)
    existing = {(e.source, e.target, e.line_id) for e in sub.edges}
    for hops in replacements.values():
        for hop in hops:
            if hop.source in sub_ids and hop.target in sub_ids and hop not in existing:
                existing.add(hop)
                sub.add_edge(Edge(hop.source, hop.target, hop.line_id))

    trace = graph.route_resolution
    if trace is None:
        return
    from nf_metro.parser.resolve import _expand_resolved_authored_edges

    graph.route_resolution = replace(
        trace,
        authored_edges=_expand_resolved_authored_edges(
            trace.authored_edges,
            {ResolvedEdge(*key): [tuple(hops)] for key, hops in replacements.items()},
        ),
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


def request_helper_lane_anchor(
    graph: MetroGraph, station_id: str, flow_on_x: bool
) -> str | None:
    """The station whose lane *station_id* rides, if it is a request helper."""
    state = graph._bypass_request_state
    seat = state.offsets.get(station_id)
    if station_id not in state.helper_ids or seat is None:
        return None
    return seat[2] if flow_on_x else seat[0]


def record_request_helper_seats(
    graph: MetroGraph, sub: MetroGraph, helpers: SectionBypassHelpers
) -> None:
    """Record each request helper's seat relative to the stations it follows.

    Along the flow a helper follows the column anchor it skips; across the
    flow it follows its lane anchor, so a chain keeps one lane: every helper on
    a lane takes the offset of the lane's helper in the lane anchor's own
    column.  The seat is taken once the section's tracks are seated, before
    any pass that moves single stations runs.
    """
    seats = graph._bypass_request_state.offsets
    cross = "y" if helpers.flow_on_x else "x"
    lane_offset: dict[tuple[str, float], float] = {}
    for helper_id, column_id in helpers.anchors.items():
        lane_id = helpers.lane_anchors[helper_id]
        if column_id == lane_id:
            helper = sub.stations[helper_id]
            lane_offset[(lane_id, helper.track)] = getattr(helper, cross) - getattr(
                sub.stations[lane_id], cross
            )
    for helper_id, column_id in helpers.anchors.items():
        lane_id = helpers.lane_anchors[helper_id]
        helper = sub.stations[helper_id]
        along = (
            helper.x - sub.stations[column_id].x
            if helpers.flow_on_x
            else helper.y - sub.stations[column_id].y
        )
        across = lane_offset.get(
            (lane_id, helper.track),
            getattr(helper, cross) - getattr(sub.stations[lane_id], cross),
        )
        seats[helper_id] = (
            (column_id, along, lane_id, across)
            if helpers.flow_on_x
            else (lane_id, across, column_id, along)
        )


def carry_request_helpers(
    graph: MetroGraph, stations: Mapping[str, Station] | None = None
) -> None:
    """Seat every request helper at its recorded offsets from its anchors.

    A helper belongs to its column and its lane: whatever moves the stations
    it follows moves the helper with them.  *stations* defaults to the main
    graph's.
    """
    stations = graph.stations if stations is None else stations
    for helper_id, (x_id, dx, y_id, dy) in graph._bypass_request_state.offsets.items():
        helper = stations.get(helper_id)
        x_anchor, y_anchor = stations.get(x_id), stations.get(y_id)
        if helper is None or x_anchor is None or y_anchor is None:
            continue
        helper.x, helper.y = x_anchor.x + dx, y_anchor.y + dy


def margin_request_helpers(
    stations: Mapping[str, Station],
    section_station_ids: Iterable[str],
    helper_ids: Collection[str],
) -> list[str]:
    """The request helpers of a section seated beyond its real stations' rows.

    Such a helper is margin round its column, not one of the section's rows;
    a helper between the section's top and bottom real stations is a peer of
    the stations in its column.
    """
    ids = [sid for sid in section_station_ids if sid in stations]
    real = [
        stations[sid].y
        for sid in ids
        if not is_bypass_v(sid) and not stations[sid].is_port
    ]
    if not real:
        return []
    low, high = min(real), max(real)
    return [
        sid
        for sid in ids
        if sid in helper_ids
        and not low - TRACK_TOLERANCE <= stations[sid].y <= high + TRACK_TOLERANCE
    ]


@contextmanager
def request_helpers_out_of_row_grid(
    graph: MetroGraph, section_subgraphs: Mapping[str, MetroGraph]
) -> Iterator[None]:
    """Hold request helpers beyond their section's real extent out of the grid.

    Such a helper is margin round its column, so it takes no row in the shared
    row grid; it is re-seated from its anchor once the grid is applied.  A
    helper inside the real extent is a peer of its column: it takes its row in
    the grid like its peers, and its seat is re-read from that row.
    """
    state = graph._bypass_request_state
    held: list[tuple[MetroGraph, Station, list[Edge]]] = []
    for sub in section_subgraphs.values():
        margin = margin_request_helpers(sub.stations, sub.stations, state.offsets)
        if not margin:
            continue
        edges = list(sub.edges)
        removed = [sub.stations.pop(sid) for sid in margin]
        sub.replace_edges(
            [e for e in edges if e.source in sub.stations and e.target in sub.stations]
        )
        for station in removed:
            held.append((sub, station, edges))
    try:
        yield
    finally:
        held_ids = {station.id for _sub, station, _edges in held}
        for sub in section_subgraphs.values():
            for sid, station in sub.stations.items():
                seat = state.offsets.get(sid)
                if seat is None or sid in held_ids or seat[2] not in sub.stations:
                    continue
                x_id, dx, y_id, _dy = seat
                state.offsets[sid] = (x_id, dx, y_id, station.y - sub.stations[y_id].y)
        for sub, station, edges in held:
            sub.stations[station.id] = station
            sub.replace_edges(edges)
        carry_request_helpers(
            graph,
            {
                sid: s
                for sub in section_subgraphs.values()
                for sid, s in sub.stations.items()
            },
        )
