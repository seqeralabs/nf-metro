"""Fan-junction positioning and source-section resolution."""

from __future__ import annotations

from nf_metro.layout.constants import JUNCTION_MARGIN
from nf_metro.layout.geometry import sections_share_a_column
from nf_metro.layout.pass_metrics import column_edge_clearance
from nf_metro.layout.routing.common import is_trailing_exit
from nf_metro.parser.model import LineSpread, MetroGraph, Port, PortSide, Station
from nf_metro.parser.route_topology import build_route_topology_query


def _drops_down_the_junction_column(
    graph: MetroGraph, jid: str, exit_port_id: str | None
) -> bool:
    """Whether a branch leaves *jid* as a plain vertical down the junction's X.

    A TOP/BOTTOM entry port inherits the X of the junction feeding it only when
    the two stand in one grid column, with the entry section stacked beyond the
    feeder on the port's own side (``_align_tb_entry_port``); the branch then
    travels straight into the port, and the junction's own column is that
    channel's column.  A perpendicular entry outside the feeder's column is
    reached round a corner a curve runway further on, so the channel stands in
    the corner's column and the junction merely feeds it.
    """
    if exit_port_id is None:
        return False
    exit_port = graph.stations.get(exit_port_id)
    if exit_port is None or exit_port.section_id is None:
        return False
    feeder = graph.sections.get(exit_port.section_id)
    if feeder is None:
        return False
    for edge in graph.edges_from(jid):
        port = graph.ports.get(edge.target)
        if port is None or port.side not in (PortSide.TOP, PortSide.BOTTOM):
            continue
        entry_section_id = graph.stations[edge.target].section_id
        if entry_section_id is None:
            continue
        entry = graph.sections.get(entry_section_id)
        if entry is None:
            continue
        if not sections_share_a_column(feeder, entry):
            continue
        if (
            entry.grid_row > feeder.grid_row
            if port.side is PortSide.TOP
            else entry.grid_row < feeder.grid_row
        ):
            return True
    return False


def _flow_side_junction_margin(
    graph: MetroGraph, jid: str, exit_port_id: str | None, baseline: float
) -> float:
    """Distance a junction on a LEFT/RIGHT exit keeps from the section wall.

    The exit port sits on that wall, so the margin is also the clearance the
    junction's column has from it.  Where a branch drops straight down that
    column (:func:`_drops_down_the_junction_column`) the column is a channel
    running the inter-column gap, and a channel in a gap owes
    :func:`column_edge_clearance` from the edges bounding it -- more than the
    curve runway *baseline* covers.  Every other branch turns a corner a
    runway past the junction, which leaves the channel a whole radius clear of
    the wall on the baseline; widening there would buy nothing and spend the
    gap another lane is nested in.
    """
    if not _drops_down_the_junction_column(graph, jid, exit_port_id):
        return baseline
    return max(baseline, column_edge_clearance())


def _divergence_junction_xy(
    graph: MetroGraph, jid: str, exit_port_id: str, exit_x: float, exit_y: float
) -> tuple[float, float]:
    """Where a divergence junction stands off the exit port feeding it.

    The junction sits a margin out from the port along the direction the line
    leaves it, so the feeder reaches it as one straight run on the port's own
    column (TOP/BOTTOM) or row (LEFT/RIGHT).
    """
    side = graph.ports[exit_port_id].side
    margin = JUNCTION_MARGIN
    if side in (PortSide.TOP, PortSide.BOTTOM):
        return exit_x, exit_y + (margin if side is PortSide.BOTTOM else -margin)
    direction = 1.0 if side is PortSide.RIGHT else -1.0
    return (
        exit_x
        + direction * _flow_side_junction_margin(graph, jid, exit_port_id, margin),
        exit_y,
    )


def reanchor_junctions(graph: MetroGraph) -> None:
    """Derive every junction from the section geometry it joins.

    A junction's coordinates are a function of its ports rather than independent
    data, so anything that moves a section leaves the junctions around it
    describing geometry nothing stands at, and every reader of the result -- a
    router, a planner, a guard -- is reading a map with no drawn counterpart.  A
    graph-wide rail layout anchors its junctions on per-line rail coordinates by
    a rule this placement does not reproduce, so it keeps the ones it has.
    """
    if graph.line_spread is not LineSpread.RAILS:
        _position_junctions(graph)


def derived_junction_positions(graph: MetroGraph) -> dict[str, tuple[float, float]]:
    """Where :func:`reanchor_junctions` puts each junction, without moving any.

    Empty for a graph-wide rail layout, whose junctions are not derived from
    their ports.
    """
    if graph.line_spread is LineSpread.RAILS:
        return {}
    return _junction_positions(graph)


def junction_anchor_port(graph: MetroGraph, jid: str) -> str | None:
    """The port :func:`_junction_positions` derives *jid*'s position from.

    A merge junction stands on its entry port's lead-in and a fan-out junction
    on its exit port's row; ``None`` for a junction neither describes.
    """
    topology = build_route_topology_query(graph)
    if topology is None:
        return None
    convergence = topology.convergence_for_junction(jid)
    if convergence is not None:
        entry = graph.ports.get(convergence.entry_port_id)
        if entry is not None and entry.is_entry:
            return entry.id
    divergence = topology.divergence_for_junction(jid)
    return divergence.exit_port_id if divergence is not None else None


def _position_junctions(graph: MetroGraph) -> None:
    for jid, (x, y) in _junction_positions(graph).items():
        junction = graph.stations[jid]
        junction.x, junction.y = x, y


def _junction_positions(graph: MetroGraph) -> dict[str, tuple[float, float]]:
    """Position junction stations at the midpoint of the inter-section gap.

    A junction is where bundled lines diverge to different downstream sections.
    It sits horizontally between the exit port and the entry ports, at the
    exit port's Y coordinate so lines travel straight from exit to junction.

    Merge junctions (N>1 predecessors, 1 entry port successor) are positioned by
    :func:`_merge_junction_position`, a margin back along the lead-in their entry
    port receives, so the merge point and the port are joined by a visible
    single-line segment.

    Junctions are derived in turn, so one fed by another reads its feeder where
    this derivation has already put it.
    """
    positions: dict[str, tuple[float, float]] = {}

    def at(station: Station) -> tuple[float, float]:
        return positions.get(station.id, (station.x, station.y))

    topology = build_route_topology_query(graph)
    for jid in graph.junctions:
        junction = graph.stations.get(jid)
        if not junction:
            continue

        convergence = (
            topology.convergence_for_junction(jid) if topology is not None else None
        )
        divergence = (
            topology.divergence_for_junction(jid) if topology is not None else None
        )

        # Collect predecessors and successors
        predecessors: list[Station] = []
        successor_ports: list[Station] = []
        exit_port_id: str | None = None

        for edge in graph.edges_to(jid):
            src = graph.station_for_edge_source(edge)
            predecessors.append(src)
            if src.is_port:
                exit_port_id = edge.source
        for edge in graph.edges_from(jid):
            tgt = graph.station_for_edge_target(edge)
            if tgt.is_port:
                successor_ports.append(tgt)

        # Merge junction: N>1 predecessors, 1 entry port successor
        is_legacy_merge = (
            topology is None and len(predecessors) > 1 and len(successor_ports) == 1
        )
        if convergence is not None or is_legacy_merge:
            entry_port = (
                graph.stations[convergence.entry_port_id]
                if convergence is not None
                else successor_ports[0]
            )
            entry_port_obj = graph.ports.get(entry_port.id)
            if entry_port_obj and entry_port_obj.is_entry:
                positions[jid] = _merge_junction_position(
                    graph,
                    [(pred, at(pred)[0]) for pred in predecessors],
                    entry_port,
                    entry_side=entry_port_obj.side,
                )
                continue

        # Fan-out junction: 1 exit port predecessor, N>1 entry port successors
        if topology is not None and divergence is None:
            continue
        if divergence is not None:
            exit_port_id = divergence.exit_port_id
            exit_port = graph.stations[exit_port_id]
            exit_port_x = exit_port.x
            exit_port_y = exit_port.y
            entry_port_xs = [
                graph.stations[port_id].x for port_id in divergence.entry_port_ids
            ]
        else:
            exit_port_x = None
            exit_port_y = None
            entry_port_xs = []
            for pred in predecessors:
                if pred.is_port:
                    exit_port_x = pred.x
                    exit_port_y = pred.y
            for successor in successor_ports:
                entry_port_xs.append(successor.x)

        if exit_port_x is not None and exit_port_y is not None and entry_port_xs:
            if exit_port_id is not None and exit_port_id in graph.ports:
                positions[jid] = _divergence_junction_xy(
                    graph, jid, exit_port_id, exit_port_x, exit_port_y
                )
            else:
                nearest_entry_x = min(entry_port_xs, key=lambda x: abs(x - exit_port_x))
                direction = 1.0 if nearest_entry_x > exit_port_x else -1.0
                positions[jid] = exit_port_x + direction * JUNCTION_MARGIN, exit_port_y
    return positions


def junction_carrier(graph: MetroGraph, jid: str, axis: str) -> str | None:
    """The section whose move along *axis* (``x`` or ``y``) carries junction
    *jid*, as :func:`_junction_positions` derives it: a fan-out junction
    stands off its exit port; a merge junction stands off its entry port,
    except that along ``x`` one merging past its right-most predecessor
    stands off that predecessor.  ``None`` for a junction neither describes.
    """
    topology = build_route_topology_query(graph)
    if topology is None:
        return None
    convergence = topology.convergence_for_junction(jid)
    port = graph.ports.get(convergence.entry_port_id) if convergence else None
    if port is None or not port.is_entry:
        divergence = topology.divergence_for_junction(jid)
        if divergence is None:
            return None
        return graph.stations[divergence.exit_port_id].section_id
    entry = graph.stations[port.id]
    if axis == "x":
        preds = [graph.station_for_edge_source(edge) for edge in graph.edges_to(jid)]
        past = _merges_past_predecessors(
            graph, entry, port.side, [(p, p.x) for p in preds]
        )
        if past is not None:
            last = past[0]
            if last.id in graph.junctions:
                return junction_carrier(graph, last.id, axis)
            return last.section_id
    return entry.section_id


def _merges_past_predecessors(
    graph: MetroGraph,
    entry: Station,
    entry_side: PortSide | None,
    preds: list[tuple[Station, float]],
) -> tuple[Station, float] | None:
    """The right-most predecessor a merge junction stands a margin past, with
    its x, or ``None`` when it stands a margin back from its entry port.

    Right-most and past are read in grid order
    (:func:`~nf_metro.layout.routing.grid_order.key_at`): a predecessor
    carried by a later column, or hanging off a gap's far band, lies right of
    one carried by an earlier, whatever the gap's width; pixels decide only
    within one slot.

    A TOP/BOTTOM port is approached down its own column, so its merge stands
    off the port.  A LEFT/RIGHT port merges past the predecessors on the way
    into a target to their right; a target well to their LEFT (a collector fed
    from across the map) merges local to the target, so only the feeders make
    the long approach and the merged bundle does not backtrack the full width.
    """
    from nf_metro.layout.routing.grid_order import key_at

    if entry_side in (PortSide.TOP, PortSide.BOTTOM):
        return None
    ranked = [(key_at(graph, "x", p, x), x, p) for p, x in preds]
    keys = [k for k, _x, _p in ranked if k is not None]
    if len(keys) < len(ranked):
        _k, last_x, last = max(ranked, key=lambda t: t[1])
    else:
        _k, last_x, last = max(ranked, key=lambda t: (t[0], t[1]))
        last_key = max(keys)
        entry_key = key_at(graph, "x", entry, entry.x)
        if entry_key is not None and entry_key != last_key:
            return (last, last_x) if entry_key > last_key else None
    return None if entry.x < last_x - JUNCTION_MARGIN else (last, last_x)


def _merge_junction_position(
    graph: MetroGraph,
    preds: list[tuple[Station, float]],
    entry: Station,
    entry_side: PortSide | None = None,
) -> tuple[float, float]:
    """Where a merge junction stands on the lead-in its entry port receives.

    The junction is where the converging lines become one stroke, so it has to
    stand on the segment that stroke travels: a LEFT/RIGHT port is approached
    horizontally, so the junction shares the port's Y and stands a margin back
    along X; a TOP/BOTTOM port is approached down (or up) its own column, so the
    junction shares the port's X and stands a margin back along Y.  Seating a
    merge for a perpendicular port on the horizontal instead puts the shared
    segment along the section's top or bottom edge rather than in the inter-row
    gap the feeders reserve.
    """
    margin = JUNCTION_MARGIN
    entry_x, entry_y = entry.x, entry.y
    if entry_side in (PortSide.TOP, PortSide.BOTTOM):
        return entry_x, entry_y + (-margin if entry_side is PortSide.TOP else margin)
    past = _merges_past_predecessors(graph, entry, entry_side, preds)
    if past is not None:
        return past[1] + margin, entry_y
    return entry_x - margin, entry_y


def _resolve_source_section_id(
    graph: MetroGraph, edge_source: str, junction_ids: set[str]
) -> str | None:
    """Resolve the section ID of an edge's source, tracing through junctions.

    For port stations, returns section_id directly. For junctions, follows
    edges backward to find the connected port's section.
    """
    src = graph.stations.get(edge_source)
    if not src:
        return None
    src_section_id = src.section_id
    if edge_source in junction_ids:
        for e2 in graph.edges_to(edge_source):
            s2 = graph.station_for_edge_source(e2)
            if s2.section_id:
                src_section_id = s2.section_id
                break
    return src_section_id


def _top_exit_alignment_xy(
    graph: MetroGraph, exit_port: Port, exit_station: Station
) -> tuple[float, float]:
    """The point an entry aligns to when fed through a junction off a TOP exit.

    Not the junction's own position (:func:`_divergence_junction_xy`, a margin
    above the port): a side entry levelled with the fork holds the exit port's
    row, since levelling it with the junction would lift it off its box.  A
    vertical-flow section's trailing TOP exit keeps the port's column, which a
    TOP/BOTTOM entry beyond it aligns to; any other TOP exit reads
    ``JUNCTION_MARGIN`` to the port's right.
    """
    trailing = is_trailing_exit(graph, exit_port)
    return exit_station.x + (0.0 if trailing else JUNCTION_MARGIN), exit_station.y


def _resolve_source_xy(
    graph: MetroGraph,
    edge_source: str,
    junction_ids: set[str],
    _seen: set[str] | None = None,
) -> tuple[float, float] | None:
    """Return effective (x, y) for an edge source.

    For port stations, returns coordinates directly.  For junctions,
    derives coordinates from the feeding exit port before junctions are
    positioned: the junction's own position (:func:`_divergence_junction_xy`),
    or for a TOP exit :func:`_top_exit_alignment_xy`.  Recurses through
    chained junctions (junction-to-junction edges) to find the
    underlying exit port.
    """
    src = graph.stations.get(edge_source)
    if not src:
        return None
    if edge_source not in junction_ids:
        return src.x, src.y

    if _seen is None:
        _seen = set()
    if edge_source in _seen:
        return src.x, src.y
    _seen.add(edge_source)

    # Junction: find the feeding exit port and compute placement.
    chained: list[str] = []
    for e in graph.edges_to(edge_source):
        if e.source in junction_ids:
            chained.append(e.source)
            continue
        exit_st = graph.station_for_edge_source(e)
        if not exit_st.is_port:
            continue
        exit_port_obj = graph.ports.get(e.source)
        if not exit_port_obj:
            return exit_st.x, exit_st.y
        if exit_port_obj.side is PortSide.TOP:
            return _top_exit_alignment_xy(graph, exit_port_obj, exit_st)
        return _divergence_junction_xy(
            graph, edge_source, e.source, exit_st.x, exit_st.y
        )

    # Recurse through chained junctions to find the underlying exit port.
    for js in chained:
        resolved = _resolve_source_xy(graph, js, junction_ids, _seen)
        if resolved is not None and resolved != (0.0, 0.0):
            return resolved

    # Fallback: use junction station's current coordinates.
    return src.x, src.y
