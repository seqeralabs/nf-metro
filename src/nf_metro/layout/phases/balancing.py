"""Centre section content around the trunk; balance feeders and loop stations."""

from __future__ import annotations

from collections import defaultdict

from nf_metro.layout.bypass_requests import feed_y
from nf_metro.layout.constants import (
    COORD_GROUP_DIGITS_COARSE,
    COORD_GROUP_DIGITS_FINE,
    SAME_COORD_TOLERANCE,
)
from nf_metro.layout.geometry import quantize_coord
from nf_metro.layout.pass_metrics import (
    active_metrics,
    icon_half_height_approx,
    station_radius_approx,
)
from nf_metro.layout.phases._common import (
    _perp_fed_entry_consumer_y,
    _ref_bbox_top,
    _ref_y,
    _section_bundle_lines,
    _section_lr_port_anchor_y,
    flow_exit_carrier_anchor,
)
from nf_metro.layout.phases.bbox import (
    _lift_would_cause_uturn,
    _loop_corner_x,
)
from nf_metro.layout.phases.fan_stagger import (
    seat_within_fan_room,
    section_fan_stagger_needs,
)
from nf_metro.layout.phases.ports import _set_port_y
from nf_metro.parser.model import (
    MetroGraph,
    PortSide,
    Section,
    Station,
    is_converge_junction,
)


def _write_undecided_pair_port(graph: MetroGraph, port_id: str, y: float) -> None:
    """Level one pair entry unless Stage 4.8 decided it or its consumer anchors it.

    A port in ``graph._row_decided_port_ids`` holds the level the row alignment
    gave it.  A LEFT/RIGHT entry fed by a perpendicular exit keeps its
    consumer's Y (:func:`_perp_fed_entry_consumer_y`), so the climb into it
    stays a riser in the gap rather than a diagonal into the consumer.
    """
    if _perp_fed_entry_consumer_y(graph, port_id, graph.ports[port_id]) is not None:
        return
    if port_id in graph._row_decided_port_ids:
        return
    _set_port_y(graph, port_id, y)


def _snap_inter_section_port_pairs(graph: MetroGraph) -> None:
    """Snap exit/entry port pairs in the same row to a shared Y.

    For each LEFT/RIGHT exit port that connects (directly or via a
    junction) to a same-row LEFT/RIGHT entry port, picks the entry's Y
    as the shared anchor.  This eliminates the small Y kinks left by
    sections whose trunk Y couldn't be aligned via Stage 4.8 (e.g.
    row-spanning sections that the trunk aligner skips); the inside-
    section link from the internal source to the port may bend by a
    pixel or two but the inter-section bundle stays perfectly
    horizontal.

    Fan-in exits (two or more distinct internal source Ys) are skipped
    so the visual convergence into a single port stays meaningful.

    An entry is levelled only through :func:`_write_undecided_pair_port`, so
    an entry Stage 4.8 decided, or one fed by a perpendicular exit, keeps its Y.

    Returns True when at least one port was moved (caller may need to
    re-run junction positioning to pick up the new exit-port Y).

    Scoped to pipelines that use explicit ``%%metro grid:`` directives;
    auto-layout pipelines keep their existing inter-section routing so
    line-offset ordering tests stay stable.  The fan-in entry-port snap
    branch below runs unconditionally because it only moves the entry
    port (not the exit), preserving the auto-layout fan-in convergence.
    """
    explicit_grid = graph.layout_provenance.has_authored_grids()
    junction_ids = graph.junction_ids

    for port_id, port in graph.ports.items():
        if port.is_entry:
            continue
        if port.side not in (PortSide.LEFT, PortSide.RIGHT):
            continue
        section = graph.sections.get(port.section_id)
        if section is None or section.direction not in ("LR", "RL"):
            continue
        port_st = graph.stations.get(port_id)
        if port_st is None:
            continue

        # Find downstream entry port(s) in the same row.
        entry_ids = _downstream_same_row_entry_ports(
            graph, port_id, section, junction_ids
        )
        targets = [graph.stations[eid].y for eid in entry_ids if eid in graph.stations]
        if not targets:
            continue
        target_y = min(targets, key=lambda y: abs(y - port_st.y))
        if abs(port_st.y - target_y) < SAME_COORD_TOLERANCE:
            continue

        port_set = section.port_ids
        src_ys: set[float] = set()
        for edge in graph.edges_to(port_id):
            src = graph.station_for_edge_source(edge)
            if not src.is_port and edge.source not in port_set:
                src_y = feed_y(graph, edge, port_id, src)
                src_ys.add(quantize_coord(src_y, COORD_GROUP_DIGITS_COARSE))

        # Fan-in exits (multiple distinct internal source Ys) want to
        # keep their centred-midpoint convergence Y, so don't move the
        # exit port itself.  Instead, snap the downstream entry port
        # to the exit port's Y so the inter-section trunk stays flat.  Only an
        # entry that faces the exit across the gap can take a flat trunk; one
        # the route has to wrap round to reach keeps its consumers' row.
        if len(src_ys) >= 2:
            for eid in entry_ids:
                ep_st = graph.stations.get(eid)
                if ep_st is None or abs(ep_st.y - port_st.y) < SAME_COORD_TOLERANCE:
                    continue
                ahead = ep_st.x - port_st.x
                if graph.ports[eid].side == port.side or (
                    ahead < 0 if port.side == PortSide.RIGHT else ahead > 0
                ):
                    continue
                _write_undecided_pair_port(graph, eid, port_st.y)
            continue

        # Carriers already sitting on their shared row anchor the exit there:
        # keep it, so the level change to the downstream entry becomes a riser
        # in the inter-section gap rather than a diagonal dragging the exit off
        # its row.  Covers a single carrying station or a parallel bundle, and
        # exits feeding a fan-out junction (see ``flow_exit_carrier_anchor``).
        # Lift the entry up to meet it as well when all of the entry's own
        # consumers share that row; an entry fanning to several rows is left.
        anchor = flow_exit_carrier_anchor(graph, port_id, section, junction_ids)
        if anchor is not None and abs(port_st.y - anchor[0]) < SAME_COORD_TOLERANCE:
            carrier_y, _carrier_ids = anchor
            for eid in entry_ids:
                ep_st = graph.stations.get(eid)
                if ep_st is None or abs(ep_st.y - carrier_y) < SAME_COORD_TOLERANCE:
                    continue
                consumer_ys = _entry_consumer_ys(graph, eid)
                if consumer_ys and all(
                    abs(cy - carrier_y) < SAME_COORD_TOLERANCE for cy in consumer_ys
                ):
                    _write_undecided_pair_port(graph, eid, carrier_y)
            continue

        if not explicit_grid:
            continue
        _set_port_y(graph, port_id, target_y)


def _downstream_same_row_entry_ports(
    graph: MetroGraph,
    exit_port_id: str,
    section: Section,
    junction_ids: set[str],
) -> list[str]:
    """LEFT/RIGHT entry ports in *section*'s row reached from an exit port.

    Follows the exit's edges to entry ports directly or through a single
    fan-out / merge junction.
    """
    out: list[str] = []
    for edge in graph.edges_from(exit_port_id):
        candidates: list[str] = []
        tgt_port = graph.ports.get(edge.target)
        if tgt_port and tgt_port.is_entry:
            candidates.append(edge.target)
        elif edge.target in junction_ids:
            for e2 in graph.edges_from(edge.target):
                tp2 = graph.ports.get(e2.target)
                if tp2 and tp2.is_entry:
                    candidates.append(e2.target)
        for eid in candidates:
            ep = graph.ports.get(eid)
            if ep is None or ep.side not in (PortSide.LEFT, PortSide.RIGHT):
                continue
            ds_sec = graph.sections.get(ep.section_id)
            if ds_sec is None or ds_sec.grid_row != section.grid_row:
                continue
            if eid in graph.stations:
                out.append(eid)
    return out


def _entry_consumer_ys(graph: MetroGraph, entry_id: str) -> list[float]:
    """Ys of the internal stations an entry port feeds inside its section."""
    ep = graph.ports.get(entry_id)
    if ep is None:
        return []
    ys: list[float] = []
    for edge in graph.edges_from(entry_id):
        st = graph.station_for_edge_target(edge)
        if not st.is_port and st.section_id == ep.section_id:
            ys.append(st.y)
    return ys


def _fan_free_content_upward(
    graph: MetroGraph, section_y_padding: float, y_spacing: float
) -> None:
    """Fill empty top space by fanning trunk-candidate siblings up.

    When ``_compact_row_content_to_bbox_top`` is bounded by a row-mate
    section (e.g. one with off-track inputs), other sections in the
    group may keep visible empty space above their topmost station.
    For each LR/RL section with no off-track stations and at least one
    ``y_spacing`` slot of top slack, redistribute the section's
    trunk-candidate siblings (stations carrying the full bundle in the
    same entry column) into the empty top space.

    The topmost trunk candidate stays pinned (preserves the row trunk
    Y); the rest are stacked above it at ``y_spacing`` pitch.  Stations
    in later columns are not moved here so downstream chains keep their
    relative position to the trunk station they branch from.

    Scoped to pipelines using explicit ``%%metro grid:`` directives so
    the auto-layout path is unaffected.
    """
    if not graph.layout_provenance.has_authored_grids():
        return
    for section in graph.sections.values():
        if section.bbox_h <= 0 or section.direction not in ("LR", "RL"):
            continue
        if any(
            getattr(graph.stations.get(sid), "off_track", False)
            for sid in section.station_ids
        ):
            continue
        port_set = section.port_ids
        internal_ids = [
            sid
            for sid in section.station_ids
            if sid not in port_set
            and sid in graph.stations
            and not graph.stations[sid].is_port
        ]
        if not internal_ids:
            continue
        top_y = min(_ref_y(graph, sid) for sid in internal_ids)
        slack = top_y - _ref_bbox_top(graph, section) - section_y_padding
        if slack < y_spacing - SAME_COORD_TOLERANCE:
            continue
        slots = int(slack // y_spacing)
        if slots <= 0:
            continue

        bundle = _section_bundle_lines(graph, section)
        if not bundle:
            continue

        # Trunk candidates: stations in the entry column carrying the
        # full bundle; topmost stays pinned, others stack above it.
        xs = sorted(
            {
                quantize_coord(graph.stations[sid].x, COORD_GROUP_DIGITS_FINE)
                for sid in internal_ids
            }
        )
        if not xs:
            continue
        entry_x = xs[0] if section.direction == "LR" else xs[-1]
        trunk_candidates = [
            sid
            for sid in internal_ids
            if quantize_coord(graph.stations[sid].x, COORD_GROUP_DIGITS_FINE) == entry_x
            and set(graph.station_lines(sid)) == bundle
        ]
        if len(trunk_candidates) < 2:
            continue
        # Skip if every station in the entry column carries the full
        # bundle (no unique trunk): ``_redistribute_full_bundle_columns``
        # has already symmetrically fanned them around the section's
        # port Y and we must not collapse that into a one-sided stack.
        entry_col_all = [
            sid
            for sid in internal_ids
            if quantize_coord(graph.stations[sid].x, COORD_GROUP_DIGITS_FINE) == entry_x
        ]
        if len(trunk_candidates) == len(entry_col_all) and graph.center_ports:
            continue
        trunk_candidates.sort(key=lambda s: _ref_y(graph, s))
        pinned = trunk_candidates[0]
        anchor_y = _ref_y(graph, pinned)
        to_lift = [
            sid
            for sid in trunk_candidates[1 : 1 + slots]
            if not _lift_would_cause_uturn(graph, sid, section.id, anchor_y)
        ]
        proposed = {sid: anchor_y - i * y_spacing for i, sid in enumerate(to_lift, 1)}
        if _lift_decentres_fan_in_join(graph, section, proposed, y_spacing, anchor_y):
            continue
        for sid, new_y in proposed.items():
            graph.stations[sid].y = new_y


def _in_section_join_sources(
    graph: MetroGraph, join: str, section_id: str
) -> list[str]:
    """Distinct in-section, non-port stations feeding ``join``."""
    sources: list[str] = []
    for edge in graph.edges_to(join):
        st = graph.station_for_edge_source(edge)
        if st.is_port or st.section_id != section_id:
            continue
        if edge.source not in sources:
            sources.append(edge.source)
    return sources


def _downstream_fan_in_join(graph: MetroGraph, sid: str, section_id: str) -> str | None:
    """An in-section station downstream of ``sid`` that fans in.

    Walks the forward chain within the section until it reaches a station with
    two or more in-section sources (the reconvergence a lifted branch would
    de-centre), or exhausts the reachable in-section frontier.  First found via
    depth-first search, not necessarily the closest by hop count.
    """
    seen: set[str] = set()
    frontier = [sid]
    while frontier:
        cur = frontier.pop()
        for edge in graph.edges_from(cur):
            st = graph.station_for_edge_target(edge)
            if st.is_port or st.section_id != section_id or edge.target in seen:
                continue
            seen.add(edge.target)
            if len(_in_section_join_sources(graph, edge.target, section_id)) >= 2:
                return edge.target
            frontier.append(edge.target)
    return None


def _lift_decentres_fan_in_join(
    graph: MetroGraph,
    section: Section,
    proposed: dict[str, float],
    y_spacing: float,
    anchor_y: float,
) -> bool:
    """Whether committing ``proposed`` moves a fan-in join off the trunk grid.

    A trunk candidate lifted into empty top slack that is really one branch of
    a reconverging fan drags the join's centreline (the midpoint of its
    branches) off ``anchor_y + k * y_spacing``, leaving the section's join a
    half slot off the row trunk it should sit on (#1929).  Only a lift that
    turns an on-grid join centre into an off-grid one is blocked.
    """
    if not proposed:
        return False

    def on_grid(y: float) -> bool:
        slots = (y - anchor_y) / y_spacing
        return abs(slots - round(slots)) * y_spacing <= SAME_COORD_TOLERANCE

    checked: set[str] = set()
    for sid in proposed:
        join = _downstream_fan_in_join(graph, sid, section.id)
        if join is None or join in checked:
            continue
        checked.add(join)
        sources = _in_section_join_sources(graph, join, section.id)
        if len(sources) < 2:
            continue
        current = [graph.stations[s].y for s in sources]
        lifted = [proposed.get(s, graph.stations[s].y) for s in sources]
        before = (min(current) + max(current)) / 2
        after = (min(lifted) + max(lifted)) / 2
        if on_grid(before) and not on_grid(after):
            return True
    return False


def _shift_linear_consumer_chain(
    graph: MetroGraph,
    src: str,
    delta: float,
    internal_ids: set[str],
) -> None:
    """Walk a strictly-linear consumer chain and shift each station by *delta*.

    Each step requires the current station to have a single outbound edge,
    the next link to live inside *internal_ids* with a single inbound edge,
    and an unchanged line-set across the hop.  Stops at the first hop that
    fails any of those conditions.

    Each member's new Y is its frozen placement-reference Y plus *delta*, so
    the result is a pure function of the frozen reference (equal to the live
    shift when the reference matches the current geometry).
    """
    cur = src
    src_lines = set(graph.station_lines(src))
    while True:
        outs = {e.target for e in graph.edges_from(cur)}
        if len(outs) != 1:
            return
        nxt = next(iter(outs))
        if nxt not in internal_ids:
            return
        if len({e.source for e in graph.edges_to(nxt)}) != 1:
            return
        if set(graph.station_lines(nxt)) != src_lines:
            return
        graph.stations[nxt].y = _ref_y(graph, nxt) + delta
        cur = nxt


def _fan_source_inputs_upward(graph: MetroGraph, y_spacing: float) -> None:
    """Fill empty top space by lifting source-input chains above the trunk.

    Companion to ``_fan_free_content_upward`` for sections whose entry
    column contains a single full-bundle trunk station plus subset-bundle
    sources (file inputs with no inbound edges).  The trunk-candidate
    path skips these (it requires >=2 full-bundle candidates), leaving
    every source stacked at or below the trunk and the bbox top empty.

    For each qualifying LR/RL grid section, sort sources by current Y
    (closest to trunk first) and lift up to ``slack // y_spacing`` of
    them above the trunk at ``y_spacing`` pitch.  Each lifted source
    drags its linear consumer chain (one inbound edge, identical line
    set, strictly inside the section) so per-line tracks stay straight.

    Scoped to explicit ``%%metro grid:`` pipelines so the auto-layout
    path is unaffected.  U-turn risk is nil because sources have no
    upstream feeders by definition.
    """
    if not graph.layout_provenance.has_authored_grids():
        return

    for section in graph.sections.values():
        if section.bbox_h <= 0 or section.direction not in ("LR", "RL"):
            continue
        if any(
            getattr(graph.stations.get(sid), "off_track", False)
            for sid in section.station_ids
        ):
            continue
        port_set = section.port_ids
        internal_ids = [
            sid
            for sid in section.station_ids
            if sid not in port_set
            and sid in graph.stations
            and not graph.stations[sid].is_port
        ]
        if not internal_ids:
            continue
        bundle = _section_bundle_lines(graph, section)
        if not bundle:
            continue

        xs = sorted(
            {
                quantize_coord(graph.stations[sid].x, COORD_GROUP_DIGITS_FINE)
                for sid in internal_ids
            }
        )
        entry_x = xs[0] if section.direction == "LR" else xs[-1]
        entry_col = [
            sid
            for sid in internal_ids
            if quantize_coord(graph.stations[sid].x, COORD_GROUP_DIGITS_FINE) == entry_x
        ]
        trunks = [s for s in entry_col if set(graph.station_lines(s)) == bundle]
        if len(trunks) != 1:
            continue
        trunk_sid = trunks[0]
        anchor = _section_lr_port_anchor_y(graph, section)
        trunk_y = anchor if anchor is not None else _ref_y(graph, trunk_sid)

        # No current-Y predicate in the source set: the phase arranges this
        # fixed structural set into the canonical "n_lift above the trunk,
        # the rest below" shape regardless of incoming Y order, so
        # re-applying it is a no-op (idempotent under the anchor layer).
        sources = [
            s
            for s in entry_col
            if s != trunk_sid
            and graph.station_lines(s)
            and set(graph.station_lines(s)) < bundle
            and not graph.edges_to(s)
        ]
        if len(sources) < 2:
            continue

        # Reserve icon_half when any source renders as a file icon so the
        # icon's vertical extent stays inside the bbox.
        any_terminus = any(graph.stations[s].is_terminus for s in sources)
        icon_margin = icon_half_height_approx() if any_terminus else 0.0
        top_margin = y_spacing / 4 + icon_margin
        slack = trunk_y - _ref_bbox_top(graph, section) - top_margin
        slots = int((slack + 0.5) // y_spacing)
        if slots < 1:
            continue
        # Keep at least half the sources at or below the trunk so the
        # section stays bottom-weighted when only a couple fit above.
        n_lift = min(slots, len(sources) // 2)
        if n_lift == 0:
            continue

        # Sort by track (the structural per-line ordering), not current Y,
        # so the source->slot assignment is invariant under prior placement.
        sources.sort(key=lambda s: (graph.stations[s].track, s))
        internal_set = set(internal_ids)

        # Drag each strictly-linear consumer chain so per-line tracks stay
        # straight from icon to trunk junction.
        for i, src in enumerate(sources[:n_lift], 1):
            new_y = trunk_y - i * y_spacing
            delta = new_y - _ref_y(graph, src)
            if abs(delta) < SAME_COORD_TOLERANCE:
                continue
            graph.stations[src].y = new_y
            _shift_linear_consumer_chain(graph, src, delta, internal_set)

        # Compact the remaining below-trunk sources upward to fill the
        # rows their predecessors vacated.  Without this step, lifted
        # sources leave a multi-slot gap between the trunk and the
        # first below-trunk source (e.g. trunk -> empty -> empty -> Affy
        # row when GTF and Matrix were lifted).  Place the i-th
        # below-trunk source at ``trunk_y + i * y_spacing``.
        for i, src in enumerate(sources[n_lift:], 1):
            new_y = trunk_y + i * y_spacing
            delta = new_y - _ref_y(graph, src)
            if abs(delta) < SAME_COORD_TOLERANCE:
                continue
            graph.stations[src].y = new_y
            _shift_linear_consumer_chain(graph, src, delta, internal_set)


def _fork_join_station_sets(graph: MetroGraph) -> tuple[set[str], set[str]]:
    """Stations that fan out (>1 target) and that fan in (>1 source)."""
    fork_targets: dict[str, set[str]] = defaultdict(set)
    join_sources: dict[str, set[str]] = defaultdict(set)
    for e in graph.edges:
        fork_targets[e.source].add(e.target)
        join_sources[e.target].add(e.source)
    fork_stations = {sid for sid, t in fork_targets.items() if len(t) > 1}
    join_stations = {sid for sid, s in join_sources.items() if len(s) > 1}
    return fork_stations, join_stations


def _loop_side_endpoints(
    graph: MetroGraph,
    sid: str,
    st: Station,
) -> tuple[Station, Station, float] | None:
    """The on-trunk (source, target, trunk_y) of a clean horizontal loop side.

    A loop side station has one distinct predecessor and one distinct successor
    (possibly with several co-travelling line edges between each pair), both
    endpoints on a shared trunk Y, with the station itself off that trunk and
    strictly between the two endpoints (a real horizontal loop, not a U-turn).
    Returns ``None`` for any station that doesn't fit that shape.
    """
    ins = graph.edges_to(sid)
    outs = graph.edges_from(sid)
    source_ids = {edge.source for edge in ins}
    target_ids = {edge.target for edge in outs}
    if len(source_ids) != 1 or len(target_ids) != 1:
        return None
    src = graph.stations.get(next(iter(source_ids)))
    tgt = graph.stations.get(next(iter(target_ids)))
    if src is None or tgt is None:
        return None
    if abs(src.y - tgt.y) > SAME_COORD_TOLERANCE:
        return None
    trunk_y = src.y
    if abs(st.y - trunk_y) < SAME_COORD_TOLERANCE:
        return None
    if not ((src.x < st.x < tgt.x) or (tgt.x < st.x < src.x)):
        return None
    return src, tgt, trunk_y


def _has_off_trunk_sibling(
    graph: MetroGraph,
    section: Section,
    sid: str,
    src_id: str,
    tgt_id: str,
    trunk_y: float,
) -> bool:
    """Whether another off-trunk station shares this station's src and tgt.

    A shared off-trunk sibling is what makes the column owned by a genuine
    parallel fan-out rather than by an unrelated trunk station that merely
    shares the layer-X.  A single side branch carries no fan, and recentering
    it off the trunk station's column would visibly break the layout.
    """
    for other_sid in section.station_ids:
        if other_sid == sid:
            continue
        other = graph.stations.get(other_sid)
        if other is None or other.is_port or other.is_hidden:
            continue
        if abs(other.y - trunk_y) < SAME_COORD_TOLERANCE:
            continue
        other_srcs = {e.source for e in graph.edges_to(other_sid)}
        other_tgts = {e.target for e in graph.edges_from(other_sid)}
        if other_srcs == {src_id} and other_tgts == {tgt_id}:
            return True
    return False


def _on_trunk_siblings(
    graph: MetroGraph,
    section: Section,
    sid: str,
    src_id: str,
    tgt_id: str,
    trunk_y: float,
) -> list[str]:
    """On-trunk stations sharing this station's src and tgt.

    The counterpart to :func:`_has_off_trunk_sibling`: a fan/loop column can
    include a member that sits ON the trunk row (e.g. the middle branch of an
    odd-sized fan). It needs the same X as its recentred off-trunk siblings,
    computed here rather than through a section-wide trunk anchor, which can
    disagree with this column's own row in a section with more than one
    internal trunk-like row.
    """
    siblings = []
    for other_sid in section.station_ids:
        if other_sid == sid:
            continue
        other = graph.stations.get(other_sid)
        if other is None or other.is_port or other.is_hidden:
            continue
        if abs(other.y - trunk_y) > SAME_COORD_TOLERANCE:
            continue
        other_srcs = {e.source for e in graph.edges_to(other_sid)}
        other_tgts = {e.target for e in graph.edges_from(other_sid)}
        if other_srcs == {src_id} and other_tgts == {tgt_id}:
            siblings.append(other_sid)
    return siblings


def _recenter_section_loop_sides(
    graph: MetroGraph,
    section: Section,
    fork_stations: set[str],
    join_stations: set[str],
) -> None:
    """Re-centre off-trunk loop side stations on their diagonal midpoint.

    Skips moves below a minimum visual-benefit threshold: a small re-centre
    is not worth breaking incidental column alignment with stacked on-trunk
    co-loopers, and section-bbox-reactive invariants elsewhere (e.g. shared
    grid-column edges between row-mate sections) can be sensitive to a
    nudge of only a few pixels here.

    A station with more than one edge to its predecessor or successor (a
    multi-line co-travelling branch) was never reachable by this pass before
    ``_loop_side_endpoints`` started tolerating that shape, so main never
    exercised any position for it -- a lower threshold here is new ground,
    not a change to an existing, already-validated one. A single-edge
    station was already reachable, so it keeps the original threshold to
    avoid perturbing placements main already settled on.
    """
    port_ids = section.port_ids
    need = section_fan_stagger_needs(graph, section)
    for sid in section.station_ids:
        if sid in port_ids:
            continue
        st = graph.stations.get(sid)
        if st is None or st.is_port or st.is_hidden:
            continue
        endpoints = _loop_side_endpoints(graph, sid, st)
        if endpoints is None:
            continue
        src, tgt, trunk_y = endpoints
        if not _has_off_trunk_sibling(graph, section, sid, src.id, tgt.id, trunk_y):
            continue
        corner_left = _loop_corner_x(src, st, fork_stations, join_stations, role="src")
        corner_right = _loop_corner_x(st, tgt, fork_stations, join_stations, role="tgt")
        if corner_left is None or corner_right is None:
            continue
        midpoint = (corner_left + corner_right) / 2.0
        if not (
            min(corner_left, corner_right) <= midpoint <= max(corner_left, corner_right)
        ):
            continue
        sign = 1.0 if tgt.x > src.x else -1.0
        seated = seat_within_fan_room(
            midpoint,
            sign,
            [(src.x, need.get((src.id, st.id), 0.0))],
            [(tgt.x, need.get((st.id, tgt.id), 0.0))],
        )
        if seated is None:
            continue
        midpoint = seated
        is_multiline = len(graph.edges_to(sid)) > 1 or len(graph.edges_from(sid)) > 1
        run = active_metrics().diagonal_run
        min_recenter_delta = run / 4.0 if is_multiline else run / 3.0
        if abs(midpoint - st.x) < min_recenter_delta:
            continue
        st.x = midpoint
        for mate_id in _on_trunk_siblings(graph, section, sid, src.id, tgt.id, trunk_y):
            graph.stations[mate_id].x = midpoint


def _loop_column_key(
    graph: MetroGraph,
    section: Section,
    section_trunk_y: float,
    sid: str,
) -> tuple[float, float] | None:
    """The (pred_x, succ_x) trunk-Y extent defining a station's loop column.

    Returns ``None`` when the station has no trunk-Y neighbour on one side, or
    when any visible neighbour sits off the trunk row (an off-track input
    anchors the station elsewhere).
    """
    pred_x: float | None = None
    succ_x: float | None = None
    for e in graph.edges_to(sid):
        p = graph.station_for_edge_source(e)
        if p.is_hidden and not is_converge_junction(p.id):
            continue
        if abs(p.y - section_trunk_y) > SAME_COORD_TOLERANCE:
            return None
        if (
            pred_x is None
            or (section.direction == "LR" and p.x > pred_x)
            or (section.direction == "RL" and p.x < pred_x)
        ):
            pred_x = p.x
    for e in graph.edges_from(sid):
        t = graph.station_for_edge_target(e)
        if t.is_hidden and not is_converge_junction(t.id):
            continue
        if abs(t.y - section_trunk_y) > SAME_COORD_TOLERANCE:
            return None
        if (
            succ_x is None
            or (section.direction == "LR" and t.x < succ_x)
            or (section.direction == "RL" and t.x > succ_x)
        ):
            succ_x = t.x
    if pred_x is None or succ_x is None:
        return None
    return (
        quantize_coord(pred_x, COORD_GROUP_DIGITS_FINE),
        quantize_coord(succ_x, COORD_GROUP_DIGITS_FINE),
    )


def _build_loop_columns(
    graph: MetroGraph,
    section: Section,
    section_trunk_y: float,
) -> dict[tuple[float, float], list[str]]:
    """Group section stations by loop column, keeping those strictly between
    their trunk-Y neighbours (a meaningful horizontal extent)."""
    columns: dict[tuple[float, float], list[str]] = defaultdict(list)
    port_ids = section.port_ids
    for sid in section.station_ids:
        if sid in port_ids:
            continue
        st = graph.stations.get(sid)
        if st is None or st.is_port or st.is_hidden:
            continue
        key = _loop_column_key(graph, section, section_trunk_y, sid)
        if key is None:
            continue
        pred_x, succ_x = key
        lo, hi = min(pred_x, succ_x), max(pred_x, succ_x)
        if not (lo < st.x < hi):
            continue
        columns[key].append(sid)
    return columns


def _snap_column_to_anchors(
    graph: MetroGraph,
    section_trunk_y: float,
    members: list[str],
    key: tuple[float, float],
) -> None:
    """Snap a loop column's movers to the mean X of its clean anchors.

    Anchors are the off-trunk siblings pass 1 already placed at the loop
    midpoint (restricted to the same single-predecessor/single-successor
    filter as pass 1, which tolerates several co-travelling line edges
    between each pair). Movers are the trunk-row station plus any off-trunk
    column-mate whose extra edge (e.g. an exit-port feed alongside the trunk
    rejoin) disqualified it from pass 1 yet which belongs to the column.
    """
    movers: list[str] = []
    anchor_xs: list[float] = []
    for sid in members:
        st = graph.stations[sid]
        if abs(st.y - section_trunk_y) <= SAME_COORD_TOLERANCE:
            movers.append(sid)
            continue
        ins = [
            e
            for e in graph.edges_to(sid)
            if not graph.station_for_edge_source(e).is_hidden
            or is_converge_junction(e.source)
        ]
        outs = [
            e
            for e in graph.edges_from(sid)
            if not graph.station_for_edge_target(e).is_hidden
            or is_converge_junction(e.target)
        ]
        source_ids = {e.source for e in ins}
        target_ids = {e.target for e in outs}
        if len(source_ids) == 1 and len(target_ids) == 1:
            anchor_xs.append(st.x)
        else:
            movers.append(sid)
    if not movers or not anchor_xs:
        return
    target_x = sum(anchor_xs) / len(anchor_xs)
    pred_x, succ_x = key
    lo, hi = min(pred_x, succ_x), max(pred_x, succ_x)
    if not (lo <= target_x <= hi):
        return
    for sid in movers:
        graph.stations[sid].x = target_x


def _snap_loop_column_mates(graph: MetroGraph, section: Section) -> None:
    """Align loop-column-mate stations to the column X from pass-1 anchors."""
    section_trunk_y = _section_lr_port_anchor_y(graph, section)
    if section_trunk_y is None:
        return
    columns = _build_loop_columns(graph, section, section_trunk_y)
    for key, members in columns.items():
        if len(members) < 2:
            continue
        _snap_column_to_anchors(graph, section_trunk_y, members, key)


def _recenter_loop_side_stations(graph: MetroGraph) -> None:
    """Reposition fan-out side stations on the centre of their loop run.

    A "loop side station" is an off-trunk station fed by exactly one
    on-trunk predecessor and feeding exactly one on-trunk successor,
    forming a diamond loop with the trunk.  ``propd``, ``dream`` and
    ``DESeq2`` in the differential section are the canonical example:
    each takes the trunk bundle into limma's column, runs horizontally
    off the trunk for one slot, then rejoins limma's outgoing trunk at
    ``annotate``.

    Layer-based X placement puts these stations at ``layer * x_spacing``
    relative to the section's entry, ignoring asymmetry in the routing
    diagonals.  When the source-side diagonal is shorter than the
    target-side diagonal (e.g. wide join-station labels widen the
    target-side gap), the side station appears visibly biased toward
    the source.  Recompute its X as the midpoint of the loop's two
    diagonal corner Xs so it sits centred on the horizontal run.

    Honours the same constraints as the routing pass:
    - ``MIN_STRAIGHT_PORT`` / ``MIN_STRAIGHT_EDGE`` at endpoints.
    - Source label clearance at the fork station.
    - Target label clearance at the join station.
    - ``DIAGONAL_RUN`` length for the 45-degree transition.

    A second pass aligns trunk-Y stations that share the same
    ``(predecessor, successor)`` column with off-trunk siblings (e.g.
    ``limma`` shares its column with ``DESeq2``, ``dream`` and
    ``propd``) so column-mates land at the same X regardless of
    whether they sit on or off the trunk row.

    No-op for any station that doesn't form a clean two-edge loop, and
    skipped when shifting would leave fewer than ``DIAGONAL_RUN`` worth
    of horizontal room on either side.
    """
    fork_stations, join_stations = _fork_join_station_sets(graph)

    for section in graph.sections.values():
        if (
            section.bbox_h <= 0
            or section.direction not in ("LR", "RL")
            or graph.is_rail_section(section.id)
        ):
            continue
        _recenter_section_loop_sides(graph, section, fork_stations, join_stations)

    for section in graph.sections.values():
        if section.bbox_h <= 0 or section.direction not in ("LR", "RL"):
            continue
        _snap_loop_column_mates(graph, section)


def _inbound_bundle_spans_x(graph: MetroGraph, consumer: Station, x: float) -> bool:
    """Whether *consumer*'s inbound bundle traverses column *x*.

    The bundle runs from the consumer's inbound sources to the consumer
    along their shared row, so it crosses *x* only when *x* lies between
    the extreme inbound-source X and the consumer's own X.  A busier
    sibling whose bundle does not span *x* never crosses a sparse loop
    station sitting at *x*, so that station needs no clearing shift.
    """
    src_xs = [
        graph.stations[e.source].x
        for e in graph.edges_to(consumer.id)
        if e.source in graph.stations
    ]
    if not src_xs:
        return False
    lo = min(min(src_xs), consumer.x)
    hi = max(max(src_xs), consumer.x)
    return lo + SAME_COORD_TOLERANCE < x < hi - SAME_COORD_TOLERANCE


def _shift_sparse_loop_stations_to_clear_bundle(
    graph: MetroGraph,
    y_spacing: float,
    section_y_padding: float | None = None,
) -> None:
    """Shift single-line loop side stations onto a half-pitch Y when
    their full-row Y collides with a busier sibling's inbound bundle.

    The bypass virtual station mechanism (``_insert_bypass_stations``)
    covers the pred -> exit_port case (e.g. ``annotate`` between limma
    and the section exit).  It does not cover the case where a sparse
    consumer S sits in the same section column band as a busier
    sibling T and shares S's row Y, so the lines bound for T cross S's
    marker bbox on the way in (the ``grea`` / ``decoupler`` pattern).

    For each loop side station S in an LR/RL section -- one incoming
    edge, one outgoing edge, both endpoints on the section trunk Y --
    that:

      * consumes strictly fewer lines than at least one same-row
        sibling T in the same section, and
      * shares the same Y row as that sibling,

    shift S vertically by one full ``y_spacing`` away from the trunk
    on the side it already sits on, so its marker bbox sits clear of
    the sibling's bundle Y range.  The section bbox is grown when
    necessary; Stage 6.14 then closes the row gap that growth opened.
    """
    if section_y_padding is None:
        section_y_padding = active_metrics().section_y_padding
    if y_spacing <= 0:
        return

    def _consumed_lines(sid: str) -> set[str]:
        return {e.line_id for e in graph.edges_to(sid)}

    for section in graph.sections.values():
        if section.bbox_h <= 0 or section.direction not in ("LR", "RL"):
            continue
        port_ids = section.port_ids
        trunk_y = _section_lr_port_anchor_y(graph, section)
        if trunk_y is None:
            continue

        for sid in section.station_ids:
            if sid in port_ids:
                continue
            st = graph.stations.get(sid)
            if st is None or st.is_port or st.is_hidden or st.off_track:
                continue
            ins = graph.edges_to(sid)
            outs = graph.edges_from(sid)
            if len(ins) != 1 or len(outs) != 1:
                continue
            src = graph.stations.get(ins[0].source)
            tgt = graph.stations.get(outs[0].target)
            if src is None or tgt is None:
                continue
            if (
                abs(src.y - trunk_y) > SAME_COORD_TOLERANCE
                or abs(tgt.y - trunk_y) > SAME_COORD_TOLERANCE
            ):
                continue
            # S must sit clearly off the trunk and share its Y row
            # with a same-section sibling whose inbound bundle is
            # busier than S's.
            dy = st.y - trunk_y
            if abs(dy) < SAME_COORD_TOLERANCE:
                continue
            s_lines = _consumed_lines(sid)
            sibling: Station | None = None
            for sib_id in section.station_ids:
                if sib_id == sid or sib_id in port_ids:
                    continue
                sib = graph.stations.get(sib_id)
                if (
                    sib is None
                    or sib.is_port
                    or sib.is_hidden
                    or sib.off_track
                    or sib.is_terminus
                ):
                    continue
                if abs(sib.y - st.y) > SAME_COORD_TOLERANCE:
                    continue
                sib_lines = _consumed_lines(sib_id)
                if len(sib_lines) > len(s_lines) and _inbound_bundle_spans_x(
                    graph, sib, st.x
                ):
                    sibling = sib
                    break
            if sibling is None:
                continue
            # Shift S one full ``y_spacing`` further FROM the trunk on
            # the side S is already on.  This lifts S clear of the
            # busier sibling's bundle Y range (which is centred at
            # the row Y with up to ``max_offset`` of extra height for
            # the line stack).  A half-pitch shift would leave S on a
            # half-grid Y; the half-grid offset is reserved for the
            # 2-branch symmetric fan case, so single sparse-loop
            # stations must land on a full grid row.
            shift = y_spacing if dy > 0 else -y_spacing
            new_y = st.y + shift
            # Grow the section bbox so the standard ``section_y_padding``
            # sits between the shifted station's marker edge and the bbox
            # edge.  Budgeting only the marker radius here leaves the bbox
            # flush against the marker, breaking the visual padding
            # invariant other sections satisfy after
            # ``_shrink_bboxes_to_content_bottom``.
            edge_pad = station_radius_approx() + section_y_padding
            sec_top = section.bbox_y
            sec_bottom = section.bbox_y + section.bbox_h
            if new_y < sec_top + edge_pad:
                grow = sec_top + edge_pad - new_y
                section.bbox_y -= grow
                section.bbox_h += grow
            elif new_y > sec_bottom - edge_pad:
                grow = new_y - (sec_bottom - edge_pad)
                section.bbox_h += grow
            st.y = new_y
