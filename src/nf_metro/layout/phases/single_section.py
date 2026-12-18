"""Internal layout of a single section: tracks, labels, terminus icons, RL mirroring."""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable

from nf_metro.layout.bypass_requests import (
    beside_label_side,
    lane_changing_helpers,
    loop_departures,
    margin_loop_view,
    record_beside_label_sides,
    resolve_section_bypass_requests,
    seat_position,
    unseated_margin_loops,
)
from nf_metro.layout.constants import (
    COORD_TOLERANCE_FINE,
    ENTRY_SHIFT_LR,
    ENTRY_SHIFT_TB,
    EXIT_GAP_MULTIPLIER,
    FONT_HEIGHT,
    ICON_CAPTION_GAP,
    ICON_HALF_HEIGHT,
    ICON_INTER_GAP,
    LABEL_BBOX_MARGIN,
    LABEL_MARGIN,
    LABEL_PAD,
    LINE_GAP,
    MIN_STRAIGHT_PORT,
    SAME_COORD_TOLERANCE,
    TB_LINE_Y_OFFSET,
    TB_PILL_EDGE_OFFSET,
    TERMINUS_ICON_GAP,
    TERMINUS_ICON_ROOM,
    TERMINUS_ICON_ROOM_V,
    TERMINUS_WIDTH,
    graph_offset_step,
)
from nf_metro.layout.geometry import (
    Axis,
    AxisFrame,
    flow_entry_side,
    lanes_run_along_x,
    lanes_run_along_y,
    section_bbox_span,
    section_lane_sign,
    section_lanes_follow_line_priority,
)
from nf_metro.layout.labels import (
    _label_text_height,
    beside_label_gap,
    label_text_width,
)
from nf_metro.layout.layers import assign_layers
from nf_metro.layout.ordering import (
    assign_tracks,
    peel_contenders,
    peel_lane_ends,
    seated_contender_helpers,
)
from nf_metro.layout.pass_metrics import (
    active_curve_radius,
    active_font_scale,
    active_metrics,
    diagonal_label_offset,
    icon_half_height_approx,
    icon_width_approx,
    label_height_approx,
    metrics_context,
    min_station_flat_length,
    station_radius_approx,
)
from nf_metro.layout.phases._common import (
    _build_section_subgraph,
    _exit_reaching_nodes,
    perp_entry_lands_left,
    section_exit_lines,
)
from nf_metro.layout.phases.fan_stagger import Pair, fan_stagger_needs
from nf_metro.layout.phases.off_track import (
    _align_phantom_pass_throughs,
    _compute_fork_join_gaps,
    _insert_phantom_pass_throughs,
    _space_off_track_outputs,
)
from nf_metro.layout.phases.planned_fans import (
    apply_planned_fans_to_section_subgraph,
    planned_fan_layout_station_ids,
)
from nf_metro.parser.model import (
    ICON_TYPE_FILES,
    MetroGraph,
    PortSide,
    Section,
    Station,
    is_bypass_v,
)
from nf_metro.text_metrics import (
    DEFAULT_TEXT_METRICS,
    MetricsFace,
    TextRole,
    text_style,
)


def _align_straight_diamond_trunks(
    sub: MetroGraph,
    tracks: dict[str, float],
) -> None:
    """Put a straight diamond's fork and join on its nearest branch track.

    Phantom entry tracks can push both branches to one side of the track that
    ``assign_tracks`` chose for the fork and join.  Leaving the shared trunk
    outside the branch envelope makes both arms bend in the same direction and
    consumes an otherwise empty track.  A clean one-layer fork/join diamond can
    instead use its nearest branch as the straight arm.

    The join's sole same-track continuation follows it so a convergence helper
    and its visible endpoint remain one horizontal trunk.
    """
    for fork_id, fork in sub.stations.items():
        if fork.is_hidden or fork_id not in tracks:
            continue
        branches = {
            edge.target
            for edge in sub.edges_from(fork_id)
            if edge.target in tracks and not sub.stations[edge.target].is_hidden
        }
        if len(branches) != 2:
            continue
        if any(
            {
                edge.source
                for edge in sub.edges_to(branch_id)
                if not sub.stations[edge.source].is_hidden
            }
            != {fork_id}
            for branch_id in branches
        ):
            continue

        branch_successors = [
            {edge.target for edge in sub.edges_from(branch_id) if edge.target in tracks}
            for branch_id in branches
        ]
        if (
            len(branch_successors[0]) != 1
            or branch_successors[0] != branch_successors[1]
        ):
            continue

        join_id = next(iter(branch_successors[0]))
        join = sub.stations[join_id]
        if join.is_port or join.is_hidden:
            continue
        if {edge.source for edge in sub.edges_to(join_id)} != branches:
            continue
        branch_tracks = [tracks[branch_id] for branch_id in branches]
        branch_lo = min(branch_tracks)
        branch_hi = max(branch_tracks)
        if branch_hi - branch_lo < SAME_COORD_TOLERANCE:
            continue

        trunk_track = tracks[fork_id]
        if (
            branch_lo - SAME_COORD_TOLERANCE
            <= trunk_track
            <= (branch_hi + SAME_COORD_TOLERANCE)
        ):
            continue
        if abs(tracks[join_id] - trunk_track) > SAME_COORD_TOLERANCE:
            continue

        branch_track = branch_lo if trunk_track < branch_lo else branch_hi
        tracks[fork_id] = branch_track
        tracks[join_id] = branch_track

        current = join_id
        while True:
            successors = {edge.target for edge in sub.edges_from(current)}
            if len(successors) != 1:
                break
            successor = next(iter(successors))
            if successor not in tracks:
                break
            predecessors = {edge.source for edge in sub.edges_to(successor)}
            if predecessors != {current}:
                break
            if abs(tracks[successor] - trunk_track) > SAME_COORD_TOLERANCE:
                break
            tracks[successor] = branch_track
            current = successor


def _align_terminus_to_upstream(graph: MetroGraph) -> None:
    """Pin a single downstream terminus to its sole upstream's Y.

    After ``_recenter_full_bundle_columns`` re-pitches fanned columns,
    a single-station downstream column (e.g. a ``file`` terminus
    consuming the fanned station's output) can be left at its pre-fan Y,
    so the connecting line and the icon caption drift away from the
    source station.  When the downstream station has exactly one in-
    section predecessor, snap it back onto the source's Y so its file
    icon sits level with the station it follows.

    Skips the pin when the target Y is already occupied by a sibling
    in the same X column: when a source fans out to a chain station
    (``bundle -> bundle_zip``) AND a terminus (``report_html``), pulling
    the terminus to the source's Y collides with the chain station that
    sits there.  Leaving the terminus at its grid Y preserves visual
    separation; the diagonal connector to the source is acceptable.
    """
    planned = planned_fan_layout_station_ids(graph)
    for section in graph.sections.values():
        if section.direction not in ("LR", "RL"):
            continue
        sec_sids = set(section.station_ids)
        for sid in section.station_ids:
            st = graph.stations.get(sid)
            if st is None or st.is_port or st.off_track or sid in planned:
                continue
            if not st.is_terminus:
                continue
            preds = {
                e.source
                for e in graph.edges_to(sid)
                if e.source in sec_sids and not graph.stations[e.source].is_port
            }
            if len(preds) != 1:
                continue
            src = graph.stations[next(iter(preds))]
            if abs(src.y - st.y) < SAME_COORD_TOLERANCE:
                continue
            collision = False
            for sib_sid in section.station_ids:
                if sib_sid == sid:
                    continue
                sib = graph.stations.get(sib_sid)
                if sib is None or sib.is_port or sib.is_hidden:
                    continue
                if abs(sib.x - st.x) > SAME_COORD_TOLERANCE:
                    continue
                if abs(sib.y - src.y) < SAME_COORD_TOLERANCE:
                    collision = True
                    break
            if collision:
                continue
            st.y = src.y


def reserve_fan_stagger_runway(
    graph: MetroGraph,
    sub: MetroGraph,
    section: Section | None,
    *,
    y_grid: float | None = None,
) -> None:
    """Lengthen *sub*'s fanned diagonals to their ``fan_stagger_needs``.

    *y_grid* is the lattice Stage 6.4 snaps *sub*'s station Ys to.  Along a
    vertical flow that snap moves stations along the flow, so an opening there
    is whole lattice steps.
    """
    stations = sub.stations
    direction = (section.direction if section else None) or "LR"
    flow = AxisFrame.axes_for_direction(direction)[0]
    quantum = 0.0
    if lanes_run_along_x(direction):
        assert y_grid is not None, "a vertical flow needs the Stage 6.4 Y grid"
        quantum = y_grid
    need = fan_stagger_needs(graph, stations, direction, y_grid=y_grid)
    if not need:
        return

    sign = AxisFrame.flow_sign(direction)

    def downstream(pair: Pair) -> float:
        return max(sign * getattr(stations[sid], flow) for sid in pair)

    for pair in sorted(need, key=downstream):
        lo, hi = sorted(getattr(stations[sid], flow) for sid in pair)
        shortfall = need[pair] - (hi - lo)
        if shortfall <= COORD_TOLERANCE_FINE:
            continue
        if quantum > 0:
            shortfall = quantum * math.ceil(
                (shortfall - COORD_TOLERANCE_FINE) / quantum
            )
        # Each opening lands just before the edge's downstream station, edges
        # taken in flow order so each is measured after every opening upstream
        # of it.  Everything on the high-coordinate side of the gap moves, so
        # the section box keeps its low edge on either flow sense.
        cut = hi - COORD_TOLERANCE_FINE if sign > 0 else lo + COORD_TOLERANCE_FINE
        for station in stations.values():
            position = getattr(station, flow)
            if position >= cut:
                setattr(station, flow, position + shortfall)
        if section is not None:
            size = "bbox_w" if flow == "x" else "bbox_h"
            setattr(section, size, getattr(section, size) + shortfall)


def _has_horizontal_predecessor_section(graph: MetroGraph, section: Section) -> bool:
    """True if any entry-port predecessor lives in an LR/RL section."""
    for pid in section.entry_ports:
        for edge in graph.edges_to(pid):
            src_port = graph.ports.get(edge.source)
            if not src_port:
                continue
            src_sec = graph.sections.get(src_port.section_id)
            if src_sec and src_sec.direction in ("LR", "RL"):
                return True
    return False


def _layout_single_section(
    graph: MetroGraph,
    section: Section,
    x_spacing: float,
    y_spacing: float,
    section_x_padding: float,
    section_y_padding: float,
    continuation_predecessors: dict[str, str],
) -> MetroGraph | None:
    """Lay out a single section's internal stations and compute its bbox.

    Runs layer/track assignment on the section's real stations, applies
    direction-specific adjustments (RL mirror, TB label extent, entry shifts),
    and computes the section bounding box. Returns the section subgraph with
    positioned stations, or None if the section has no layoutable stations.
    """
    sub = _build_section_subgraph(graph, section)
    if not sub.stations:
        return None

    # Insert phantom pass-throughs into the subgraph (not the main graph)
    # so that lines entering at a deep layer get their own track.
    _insert_phantom_pass_throughs(graph, section, sub)

    layers = assign_layers(sub)

    # Use entry-top ordering when the immediate predecessor section is
    # horizontal (LR/RL), so the entry-connected station stays at the
    # top and aligns with the upstream exit station (#165).  Skip for
    # TB predecessors where vertical entry makes top-biasing inappropriate.
    entry_top = section.direction in (
        "LR",
        "RL",
    ) and _has_horizontal_predecessor_section(graph, section)

    # A terminal spur carries only lines that never leave the section, so its
    # chain ends inside it.  The section subgraph cannot tell a spur from a
    # through-line node -- it omits the exit-port edges -- so classify against
    # the full-graph line set and the section's exit lines.
    exit_lines = section_exit_lines(graph, section)
    terminal_nodes = frozenset(
        sid
        for sid, st in sub.stations.items()
        if not st.is_port
        and (lines := set(graph.station_lines(sid)))
        and not (lines & exit_lines)
    )
    # Internal stations with a forward path to one of the section's exit ports:
    # the section's genuine through-line.  The subgraph omits the exit-port
    # edges, so this too is classified against the full graph (walking backward
    # from the exit ports through in-section feeders).
    exit_reaching = _exit_reaching_nodes(graph, section)
    priority_lane_sign = _priority_lane_sign(section, graph)
    G, contenders = peel_contenders(sub, layers)
    tracks = assign_tracks(
        sub,
        layers,
        entry_top=entry_top,
        continuation_predecessors=continuation_predecessors,
        terminal_nodes=terminal_nodes,
        exit_reaching=exit_reaching,
        flow_horizontal=lanes_run_along_y(section.direction),
        priority_lane_sign=priority_lane_sign,
        contenders=(G, contenders),
        request_legs=tuple(
            (r.source, r.skipped)
            for r in graph.bypass_requests
            if r.section_id == section.id
        ),
    )
    # Snap phantom pass-throughs' successors to the pass-through track
    # so the trunk line stays horizontal past bypassed stations.  The bypass
    # resolver below seats request lanes on these tracks, so no track mover
    # may run after it.
    _align_phantom_pass_throughs(sub, tracks)
    if graph.diamond_style == "straight":
        _align_straight_diamond_trunks(sub, tracks)
    # Widen track spacing when multi-line labels need more vertical room
    effective_y_spacing = _multiline_track_spacing(sub, y_spacing)

    # Assign local coordinates along the section's layer (primary) and
    # track (secondary) axes; TB transposes which screen axis each maps to.
    frame = AxisFrame.for_direction(section.direction, x_spacing, y_spacing)
    # Track ranks widen for multi-line labels only when the track axis is Y
    # (the LR/RL regime); a TB section stacks lines along X at the base step.
    rank_step = (
        effective_y_spacing if frame.secondary.name == "y" else frame.secondary.step
    )
    requested = resolve_section_bypass_requests(
        graph, section, sub, layers, tracks, _lane_sign(section, graph), rank_step
    )
    section.lane_ends, section.lane_end_seeds = peel_lane_ends(
        sub, G, contenders, tracks, _lane_sign(section, graph)
    )

    if not layers:
        return None
    seated_helpers = (
        seated_contender_helpers(G, contenders, tracks)
        | requested.helper_ids
        | requested.chain_ids
    )

    lead_extra = {
        pid: cols * x_spacing for pid, cols in section.off_track_lead_extra.items()
    }
    output_extra, output_layer_push = _space_off_track_outputs(
        sub,
        layers,
        tracks,
        x_spacing,
        lead_extra=lead_extra,
        graph=graph,
        section=section,
        exit_reaching=exit_reaching,
    )

    # Compact tracks so widely-spaced line priorities don't inflate
    # the vertical spread.  Gaps larger than LINE_GAP get capped so
    # distant line base tracks don't create excessive whitespace.
    # Off-track stations carry a placeholder track that will be
    # overwritten by Stage 5.2's lift-to-consumer pass, so they must not
    # influence the rank compaction of the on-track stations.
    unique_tracks = sorted(
        {tracks[sid] for sid in tracks if not sub.stations[sid].off_track}
    )
    track_rank: dict[float, float] = {}
    if unique_tracks:
        track_rank[unique_tracks[0]] = 0.0
        for idx in range(1, len(unique_tracks)):
            gap = unique_tracks[idx] - unique_tracks[idx - 1]
            track_rank[unique_tracks[idx]] = track_rank[unique_tracks[idx - 1]] + min(
                gap, LINE_GAP
            )

    # Detect fork/join layers and add extra spacing so stations
    # aren't too close to divergence/convergence points.
    # A MARGIN loop is no station here, but its line leaves the trunk
    # onto the loop's lane and back, so its diagonals need the same room.  A
    # helper seated on its lane anchor's own lane (no offset) holds the row
    # its leg already runs on, so its line leaves no lane there.
    loops = margin_loop_view(graph, section.id, sub)
    flow_spacing = x_spacing if section.direction in ("LR", "RL") else y_spacing
    layer_extra = _compute_fork_join_gaps(
        loops.sub,
        {**layers, **loops.layers},
        {**tracks, **loops.tracks},
        flow_spacing,
        graph,
        set(section.station_ids) | set(loops.layers),
        direction=section.direction,
        edges=loops.edges,
        request_helpers=lane_changing_helpers(graph, section.id),
    )

    # Label-strike clearance: a gap declared before layer ``L`` pushes ``L`` and
    # every downstream layer along the flow axis, lengthening the flat run into
    # the struck station so its own descent/ascent diagonal seats clear of its
    # name.  The strike-clearance loop populates this need-driven, so it is
    # empty (a no-op) for every layout that draws no strike.
    if section.label_strike_layer_gaps:
        all_layers = set(layers.values())
        for gap_layer, cols in section.label_strike_layer_gaps.items():
            extra = cols * x_spacing
            for layer in all_layers:
                if layer >= gap_layer:
                    layer_extra[layer] = layer_extra.get(layer, 0.0) + extra

    for sid, station in sub.stations.items():
        station.layer = layers.get(sid, 0)
        station.track = tracks.get(sid, 0)
        # Off-track stations get rank 0 here as a placeholder; Stage 5.2
        # overwrites their Y to ``consumer.y - n*y_spacing``.  On-track
        # stations must have a track that made it into the rank map.
        if not station.off_track:
            assert station.track in track_rank, (
                f"on-track station {sid!r} has track {station.track} "
                f"missing from rank map {sorted(track_rank)}"
            )
        rank = track_rank.get(station.track, 0.0)
        output_offset = output_extra.get(sid, 0.0)
        layer_push = output_layer_push.get(station.layer, 0.0)
        frame.primary.set(
            station,
            station.layer * frame.primary.step
            + layer_extra.get(station.layer, 0)
            + layer_push
            + output_offset,
        )
        frame.secondary.set(station, rank * rank_step)

    # Resolve same-cell station collisions: two stations on the same line
    # priority can land on identical (x,y) when the track allocator collapses
    # distinct line tracks at a layer with only one occupant per line.
    _resolve_station_collisions(
        sub,
        section,
        x_spacing,
        effective_y_spacing,
        lanes=requested.lanes,
    )

    _seat_fan_in_branches_on_lane_side(sub, graph, frame, priority_lane_sign)

    apply_planned_fans_to_section_subgraph(graph, sub, section)

    # Normalize Y so minimum is 0 (raw tracks can be negative)
    _normalize_min(sub, axis="y")

    # RL runs the primary axis in reverse: mirror it so layer 0 is at the far end.
    if frame.primary_sign < 0:
        _mirror_primary(sub, frame.primary)

    # Normalize local X so leftmost station is at x=0
    _normalize_min(sub, axis="x")

    # Ensure minimum inner extent so stations sit on visible track
    _enforce_min_extent(sub, section, x_spacing, y_spacing)

    # Put each bypass V on the side its carried line is drawn, so the fork
    # from the bypassed station's feeder reaches it without crossing the trunk.
    _align_bypass_v_to_lane_side(sub, section, graph, seated_helpers)

    # Bypass V helpers (``__bypass_``) have no rendered marker.  Use
    # them to extend the bbox only when V sits beyond the real-station
    # extent, and only by enough for the diversion curve to clear the
    # section edge (~the corner radius + half a station flat) - much less
    # than the full station_y_padding (which is reserved for label
    # clearance around real stations).
    real_for_bbox = [s for s in sub.stations.values() if not is_bypass_v(s.id)]
    if not real_for_bbox:
        real_for_bbox = list(sub.stations.values())
    bypass_v_ys = [s.y for s in sub.stations.values() if is_bypass_v(s.id)]
    bypass_v_xs = [s.x for s in sub.stations.values() if is_bypass_v(s.id)]
    xs = [s.x for s in real_for_bbox]
    ys = [s.y for s in real_for_bbox]
    extra_label_h = _multiline_label_padding(sub)
    y_pad = section_y_padding + extra_label_h
    v_curve_clearance = active_curve_radius() + min_station_flat_length() / 2
    y_min = min(ys)
    y_max = max(ys)
    section.bbox_x = min(xs) - section_x_padding
    section.bbox_w = (max(xs) - min(xs)) + section_x_padding * 2
    bbox_top = y_min - y_pad
    bbox_bot = y_max + y_pad
    bbox_top = min(
        bbox_top,
        *(
            station.y
            - (
                icon_half_height_approx()
                if station.off_track or station.is_terminus
                else station_radius_approx()
            )
            for station in real_for_bbox
        ),
    )
    bbox_bot = max(
        bbox_bot,
        *(
            station.y
            + (
                icon_half_height_approx()
                if station.off_track or station.is_terminus
                else station_radius_approx()
            )
            for station in real_for_bbox
        ),
    )
    # Angled labels (#527) hang below the lowest stations; reserve their
    # vertical reach so section/row placement keeps the row below clear.
    if section.direction in ("LR", "RL"):
        label_angle = graph.label_angle or 0.0
        angled_pad = _angled_label_bottom_padding(sub, label_angle)
        if angled_pad > 0:
            bbox_bot = max(bbox_bot, y_max + section_y_padding + angled_pad)
        # The angled label of the rightmost station overhangs to the right;
        # grow the bbox right edge so it matches the rendered box and the
        # inter-section feeder routes outside it (#527).
        angled_right_edge = _angled_label_right_edge(sub, label_angle)
        if angled_right_edge > 0:
            right_edge = max(
                section.bbox_x + section.bbox_w, angled_right_edge + LABEL_BBOX_MARGIN
            )
            section.bbox_w = right_edge - section.bbox_x
    if bypass_v_ys:
        # When V sits beyond the real-station extent, use curve-only
        # clearance rather than full label padding: V has no marker,
        # no label, just a curve corner to render past.
        v_min = min(bypass_v_ys)
        v_max = max(bypass_v_ys)
        if v_min < y_min:
            bbox_top = min(bbox_top, v_min - v_curve_clearance)
        if v_max > y_max:
            bbox_bot = v_max + v_curve_clearance
    # A TB section offsets its bypass V laterally (in X) rather than
    # vertically, so grow the bbox along X by the same curve-only clearance
    # when V sits beyond the real-station horizontal extent.
    if bypass_v_xs:
        x_left = section.bbox_x
        x_right = section.bbox_x + section.bbox_w
        v_xmin = min(bypass_v_xs)
        v_xmax = max(bypass_v_xs)
        if v_xmin - v_curve_clearance < x_left:
            x_left = v_xmin - v_curve_clearance
        if v_xmax + v_curve_clearance > x_right:
            x_right = v_xmax + v_curve_clearance
        section.bbox_x = x_left
        section.bbox_w = x_right - x_left
    section.bbox_y = bbox_top
    section.bbox_h = bbox_bot - bbox_top

    # Apply direction-specific bbox adjustments
    _adjust_tb_labels(
        sub,
        section,
        [
            seat_position(graph, seat, sub.stations)[0]
            for seat in unseated_margin_loops(graph, section.id)
        ],
    )
    record_beside_label_sides(graph, section.id, sub.stations)
    _reserve_beside_label_room(sub, section, graph)
    _adjust_tb_entry_shifts(section, sub, graph, y_spacing)
    _adjust_lr_entry_inset(sub, section, graph, x_spacing)
    _adjust_lr_exit_gap(sub, section, graph, layers, x_spacing)
    _apply_label_strike_runway(sub, section, x_spacing)
    _adjust_lr_label_clearance(sub, section)
    _adjust_terminus_icon_clearance(sub, section, graph)

    return sub


def _lane_sign(section: Section, graph: MetroGraph) -> float:
    """Screen sign of *section*'s lane stacking, positive-fan sections resolved."""
    from nf_metro.layout.routing.reversal import tb_positive_fan_sections

    return section_lane_sign(section, tb_positive_fan_sections(graph))


def _priority_lane_sign(section: Section, graph: MetroGraph) -> float | None:
    """*section*'s lane sign while its lanes follow line priority, else ``None``."""
    if not section_lanes_follow_line_priority(graph, section):
        return None
    return _lane_sign(section, graph)


def _in_section_sources(sub: MetroGraph, sid: str) -> list[str]:
    """Sources of *sid*'s in-edges that are non-port stations of *sub*, per edge."""
    return [
        e.source
        for e in sub.edges_to(sid)
        if e.source in sub.stations and not sub.stations[e.source].is_port
    ]


def _fan_in_branch_chain(sub: MetroGraph, head: str, join: str) -> list[str] | None:
    """The in-section source chain ending at *head* that feeds *join*, or ``None``.

    A fan-in branch is a run of stations with no in-section ancestor other than
    the run itself, each handing on to exactly one station.  Anything that forks
    or is fed from elsewhere in the section is not a free-standing branch.
    """
    chain = [head]
    current = head
    while True:
        if len({e.target for e in sub.edges_from(current)}) != 1:
            return None
        preds = set(_in_section_sources(sub, current))
        if not preds:
            return chain
        if len(preds) != 1:
            return None
        current = next(iter(preds))
        if current == join or current in chain:
            return None
        chain.append(current)


def _slot_occupied(
    sub: MetroGraph, frame: AxisFrame, sid: str, c: float, chain: list[str]
) -> bool:
    """Whether a station outside *chain* sits at *sid*'s flow position and track *c*."""
    at = frame.primary.get(sub.stations[sid])
    return any(
        abs(frame.primary.get(other) - at) < SAME_COORD_TOLERANCE
        and abs(frame.secondary.get(other) - c) < SAME_COORD_TOLERANCE
        for oid, other in sub.stations.items()
        if oid not in chain
    )


def _seat_fan_in_branches_on_lane_side(
    sub: MetroGraph,
    graph: MetroGraph,
    frame: AxisFrame,
    priority_lane_sign: float | None,
) -> None:
    """Seat a partitioned fan-in's branches on the side its section's lanes stack.

    The fan-in mirror of :func:`~nf_metro.layout.fan_plans.fan_lane_sign`: a
    branch carrying lines the join's trunk does not carry lands on its own lane at
    the join, so it must arrive from the side the bundle stacks that lane on.
    :func:`assign_tracks` progresses tracks along the positive secondary axis, so
    in a section whose lanes stack the other way each such branch is reflected
    across the join.
    """
    # assign_tracks seats lines in priority order, which is only the section's
    # lane order while no seam delivers an order of its own.
    lane_sign = priority_lane_sign
    if lane_sign is None or lane_sign > 0:
        return
    axis = frame.secondary

    for join_id, join in sub.stations.items():
        if join.is_port or join.off_track:
            continue
        preds = dict.fromkeys(_in_section_sources(sub, join_id))
        if len(preds) < 2:
            continue
        join_c = axis.get(join)
        pred_lines = {pid: set(graph.station_lines(pid)) for pid in preds}
        for pid, lines in pred_lines.items():
            st = sub.stations[pid]
            delta = axis.get(st) - join_c
            if delta * lane_sign >= -SAME_COORD_TOLERANCE:
                continue
            if any(lines & other for o, other in pred_lines.items() if o != pid):
                continue
            chain = _fan_in_branch_chain(sub, pid, join_id)
            if chain is None:
                continue
            reflected = {sid: 2 * join_c - axis.get(sub.stations[sid]) for sid in chain}
            if any(
                _slot_occupied(sub, frame, sid, c, chain)
                for sid, c in reflected.items()
            ):
                continue
            for sid, c in reflected.items():
                axis.set(sub.stations[sid], c)


def _align_bypass_v_to_lane_side(
    sub: MetroGraph,
    section: Section,
    graph: MetroGraph,
    seated: frozenset[str],
) -> None:
    """Seat a bypass V on its section's lane side of the trunk.

    A bypass V (``__bypass_`` helper) carries one line around the station it
    bypasses.  In a vertical-flow (TB/BT) section every lane is drawn on the
    section's lane-sign side of the trunk -- left for a downward (TB) section,
    right for an upward (BT) one or a positive-fan section.  But
    :func:`assign_tracks` slots the V by its line's priority index, which for a
    TB section is the mirror of that side, so a V left on the priority slot
    lands on the wrong side and the fork from the bypassed station's feeder
    crosses the trunk lane (#1163).

    Snap the V onto the lane-side grid column its bypass run should share with
    section content (the nearest real-station column on that side), so the run
    sits on the section's grid rather than drifting to an off-grid lane.  With
    no lane-side station to share, reflect the V across the bypassed station so
    it at least leaves on the side its line is drawn.  Horizontal (LR/RL)
    sections stack lanes on Y in the same order :func:`assign_tracks` uses, so
    they never transpose.  A V in *seated* is left where it is.
    """
    if not lanes_run_along_x(section.direction):
        return
    bypass_vs = [v for v in sub.stations.values() if is_bypass_v(v.id)]
    if not bypass_vs:
        return

    lane_sign = _lane_sign(section, graph)
    real_xs = [
        s.x
        for s in sub.stations.values()
        if not is_bypass_v(s.id) and not s.is_port and not s.off_track
    ]
    for v in bypass_vs:
        # The subgraph station is a coordinate-only copy; the bypassed-station
        # link lives on the full-graph station.
        full = graph.stations.get(v.id)
        bypassed_id = full.bypasses_station_id if full else None
        anchor = sub.stations.get(bypassed_id) if bypassed_id else None
        if anchor is None or v.id in seated:
            continue
        side_cols = [
            x for x in real_xs if (x - anchor.x) * lane_sign > SAME_COORD_TOLERANCE
        ]
        if side_cols:
            v.x = min(side_cols, key=lambda x: abs(x - v.x))
        elif (v.x - anchor.x) * lane_sign < 0.0:
            v.x = anchor.x - (v.x - anchor.x)


def _resolve_station_collisions(
    sub: MetroGraph,
    section: Section,
    x_spacing: float,
    y_spacing: float,
    lanes: Collection[str] = (),
) -> None:
    """Push stations apart when track compaction collides them in the same cell.

    The track allocator can return identical track values for two stations on
    different lines when each is the sole occupant of its line at a given
    layer (e.g. side-by-side terminus branches). After coordinate assignment
    they end up at the same (x, y), causing visual overlap. This pass detects
    such collisions and shifts the later-defined station along the section's
    secondary axis by one spacing unit, repeating until the cell is unique.

    The stations in *lanes* (ROW request helpers and their lane anchors) hold
    a bypass request's lane, whose slot was planned on the tracks.  One
    between two other stations of its column spreads with them; one beyond
    them keeps its slot, so a later station that collides with it moves
    instead.
    """
    frame = AxisFrame.for_direction(section.direction, x_spacing, y_spacing)
    primary, secondary = frame.primary, frame.secondary

    EPS = SAME_COORD_TOLERANCE
    # Off-track stations carry a placeholder Y here (the off-track lift in
    # Stage 5.2 overwrites it); letting that placeholder occupy a cell would
    # cascade on-track siblings off their true rows.
    real = [
        s
        for s in sub.stations.values()
        if not s.is_port and not s.is_hidden and not s.off_track
    ]
    if len(real) < 2:
        return

    # Group stations by primary-axis bucket (layer column for LR/RL,
    # row for TB).  Use the primary-axis step size; the bucket spans a
    # half-step either side of a layer centre so off-grid layer_extra
    # offsets stay in the same bucket as their layer peers.
    primary_step_norm = max(primary.step, 1.0)
    by_primary: dict[float, list[Station]] = {}
    for s in real:
        bucket = round(primary.get(s) / primary_step_norm)
        by_primary.setdefault(bucket, []).append(s)

    # Stable tiebreaker so the earlier-defined station keeps its slot
    # when two share a secondary coord (insertion order in sub.stations).
    order = {sid: i for i, sid in enumerate(sub.stations)}

    for stations in by_primary.values():
        if len(stations) < 2:
            continue
        stations.sort(key=lambda s: (secondary.get(s), order.get(s.id, 0)))
        # A cell blocks a newcomer only when the two cannot share it: markerless
        # bypass-V helpers carrying one tight exit-bound bundle may stack on a
        # single track (the offset engine spreads their lines by track_gap),
        # but a bypass-V and a real marker, or two real markers, may not.
        others = [secondary.get(s) for s in stations if s.id not in lanes]
        held = {
            s.id
            for s in stations
            if s.id in lanes
            and not (others and min(others) < secondary.get(s) < max(others))
        }
        used: list[tuple[float, bool]] = []
        for s in stations:
            pos = secondary.get(s)
            s_is_v = is_bypass_v(s.id)
            while s.id not in held and any(
                abs(pos - u) < secondary.step - EPS and not (s_is_v and u_is_v)
                for u, u_is_v in used
            ):
                pos += secondary.step
            if pos != secondary.get(s):
                secondary.set(s, pos)
            used.append((pos, s_is_v))


def _multiline_track_spacing(sub: MetroGraph, y_spacing: float) -> float:
    """Return effective Y track spacing, widened for multi-line labels.

    When labels from adjacent tracks face each other (one below, one
    above due to layer alternation) the track gap must be large enough
    for both labels plus clearance.  Returns *y_spacing* unchanged when
    no multi-line labels are present.
    """
    font_height = label_height_approx()
    max_text_h = font_height
    for s in sub.stations.values():
        if "\n" in s.label:
            max_text_h = max(max_text_h, _label_text_height(s.label))

    if max_text_h <= font_height:
        return y_spacing  # no multi-line labels

    # Worst case: adjacent tracks with labels facing inward.
    # Each side needs label_offset + its text height.
    offset = active_metrics().label_offset
    min_gap = offset + max_text_h + offset + font_height + LABEL_MARGIN
    return max(y_spacing, min_gap)


def _multiline_label_padding(sub: MetroGraph) -> float:
    """Return extra bbox Y padding for the tallest multi-line label."""
    font_height = label_height_approx()
    max_extra = 0.0
    for s in sub.stations.values():
        if "\n" in s.label:
            extra = _label_text_height(s.label) - font_height
            max_extra = max(max_extra, extra)
    return max_extra


def angled_label_reach(station: Station, label_angle: float) -> float:
    """Vertical reach below a station's marker of its hanging angled label.

    Angled labels (#527) anchor below the pill and tilt down, so a long
    name reaches well below the marker by ``anchor_drop + width*sin(angle)``.
    Returns 0 when the angle is 0 or the station carries no name label, so
    horizontal-label layouts are unaffected.
    """
    if not label_angle:
        return 0.0
    if station.is_port or station.is_hidden or station.is_terminus:
        return 0.0
    if not station.label.strip():
        return 0.0
    sin_a = abs(math.sin(math.radians(label_angle)))
    return (
        active_metrics().label_offset
        + diagonal_label_offset()
        + label_text_width(station.label) * sin_a
    )


def angled_label_right_reach(station: Station, label_angle: float) -> float:
    """Horizontal reach to the right of a station's marker of its angled label.

    An angled label (#527) is anchored at the station X and tilted clockwise,
    so its rotated text box extends right of the marker.  The renderer grows
    the section bbox to contain that box; computing the same reach here lets
    layout finalise the section's right edge *before* routing runs, so the
    inter-section feeder turns down outside the drawn box rather than crossing
    its bottom edge.  Matches the rotated-AABB right extent used by the
    renderer (``width*cos(angle) + height*sin(angle)``).  Returns 0 when the
    angle is 0 or the station carries no name label.
    """
    if not label_angle:
        return 0.0
    if station.is_port or station.is_hidden or station.is_terminus:
        return 0.0
    if not station.label.strip():
        return 0.0
    rad = math.radians(label_angle)
    return label_text_width(station.label) * abs(math.cos(rad)) + _label_text_height(
        station.label
    ) * abs(math.sin(rad))


def _angled_label_right_edge(sub: MetroGraph, label_angle: float) -> float:
    """Rightmost X any station's angled label reaches (absolute, not a delta).

    Each station's reach is measured from its own X, so the section's required
    right edge is ``max(station.x + reach)``.  Returns 0 when no labels are
    angled.
    """
    return max(
        (s.x + angled_label_right_reach(s, label_angle) for s in sub.stations.values()),
        default=0.0,
    )


def _angled_label_bottom_padding(sub: MetroGraph, label_angle: float) -> float:
    """Worst-case angled-label reach below the lowest station in a section.

    Used during single-section layout to reserve the vertical extent the
    hanging angled labels need, so section/row placement keeps the row below
    clear.  0 when no labels are angled.
    """
    return max(
        (angled_label_reach(s, label_angle) for s in sub.stations.values()),
        default=0.0,
    )


def _normalize_min(sub: MetroGraph, axis: str) -> None:
    """Shift all stations so the minimum coordinate on the given axis is 0."""
    vals = [getattr(s, axis) for s in sub.stations.values()]
    if vals:
        min_val = min(vals)
        if min_val != 0:
            for s in sub.stations.values():
                setattr(s, axis, getattr(s, axis) - min_val)


def _mirror_primary(sub: MetroGraph, axis: Axis) -> None:
    """Mirror the layer (primary) axis so layer 0 sits at the far end (RL).

    Anchors on non-terminus stations so adding terminus layers
    extends outward without shifting the entry point.
    """
    non_term = [s for s in sub.stations.values() if not (s.is_blank_terminus)]
    anchor_stations = non_term if non_term else list(sub.stations.values())
    max_val = max(axis.get(s) for s in anchor_stations)
    for s in sub.stations.values():
        axis.set(s, max_val - axis.get(s))


def _enforce_min_extent(
    sub: MetroGraph,
    section: Section,
    x_spacing: float,
    y_spacing: float,
) -> None:
    """Ensure minimum inner extent so stations sit on visible track."""
    axis = AxisFrame.for_direction(section.direction, x_spacing, y_spacing).primary
    vals = [axis.get(s) for s in sub.stations.values()]
    inner = max(vals) - min(vals)
    if inner < axis.step:
        shift = (axis.step - inner) / 2
        for station in sub.stations.values():
            axis.set(station, axis.get(station) + shift)


def _adjust_tb_labels(
    sub: MetroGraph, section: Section, loop_xs: Iterable[float] = ()
) -> None:
    """Vertical-flow sections: expand bbox and shift stations along the lane
    axis so side-placed labels fit.

    A vertical flow (TB/BT) stacks its lines along X and places labels beside
    the pill (extending leftward, ``text_anchor=end``), so the lane-axis (X)
    extent must be reserved.  Horizontal flows place labels above/below and
    reserve no extra X here.  *loop_xs* are the lanes of bypass loops that
    are no stations yet; labels clear them like any lane.
    """
    if lanes_run_along_y(section.direction):
        return

    xs = [s.x for s in sub.stations.values()] + list(loop_xs)
    max_label_extent = 0.0
    for sid, s in sub.stations.items():
        if s.label.strip():
            n_lines = len(sub.station_lines(sid))
            offset_span = (n_lines - 1) * TB_LINE_Y_OFFSET
            extent = offset_span / 2 + 11 + label_text_width(s.label)
            max_label_extent = max(max_label_extent, extent)
    need_left = max_label_extent + LABEL_PAD
    have_left = min(xs) - section.bbox_x
    if need_left > have_left:
        _widen_section_at(sub, section, -math.inf, need_left - have_left)


def _reserve_beside_label_room(
    sub: MetroGraph, section: Section, graph: MetroGraph
) -> None:
    """Room beside the pill for each label whose side Stage 1.1 recorded.

    The label pass hangs such a label off the pill edge on the side away from
    the request helper, and the pill may span every lane the section holds on
    the lane-sign side.  From there the label needs clear X up to the nearest
    obstacle on that side: a column whose lines run through the label's
    height, else the box edge.  A column in the way moves outward, with
    everything beyond it, by the shortfall; a box edge in the way moves out by
    the shortfall.
    """
    section_lines = {lid for sid in sub.stations for lid in sub.station_lines(sid)}
    full_reach = max(len(section_lines) - 1, 0) * graph_offset_step(graph)
    reach_hi = full_reach if _lane_sign(section, graph) > 0 else 0.0
    reach = {1.0: reach_hi, -1.0: full_reach - reach_hi}
    clearance = TB_PILL_EDGE_OFFSET + beside_label_gap() + LABEL_BBOX_MARGIN
    sent = sorted(
        (s.x, sid, -helper_side)
        for sid, s in sub.stations.items()
        if s.label.strip()
        and not s.is_port
        and (helper_side := beside_label_side(graph, sid)) is not None
    )
    for _x, sid, out in sent:
        s = sub.stations[sid]
        room = reach[out] + clearance + label_text_width(s.label)
        half_height = _label_text_height(s.label) / 2
        nearest = [
            out * x - reach[-out]
            for x, (lo, hi) in _column_runs(sub, section, graph)
            if out * (x - s.x) > SAME_COORD_TOLERANCE
            and lo < s.y + half_height
            and hi > s.y - half_height
        ]
        if nearest and (shortfall := out * s.x + room - min(nearest)) > 0:
            _widen_section_at(sub, section, s.x + out * SAME_COORD_TOLERANCE, shortfall)
        low, high = section_bbox_span(section, "x")
        edge = high if out > 0 else low
        if (overflow := out * (s.x - edge) + room) > 0:
            _widen_section_at(sub, section, out * math.inf, overflow)


def _widen_section_at(
    sub: MetroGraph, section: Section, x: float, width: float
) -> None:
    """Open *width* of room at *x*: every station right of it moves right."""
    for station in sub.stations.values():
        if station.x > x:
            station.x += width
    section.bbox_w += width


def _column_runs(
    sub: MetroGraph, section: Section, graph: MetroGraph
) -> list[tuple[float, tuple[float, float]]]:
    """Each drawn station's X and the Y span its lines run along that column.

    The span reaches every in-section neighbour and the station's ports.  Port
    Ys are not settled at Stage 1.1, so an entry's run is taken to reach the
    flow's start edge and an exit's its end edge, as far as either can go.
    """
    top, bottom = section_bbox_span(section, "y")
    start, end = (
        (top, bottom) if AxisFrame.flow_sign(section.direction) > 0 else (bottom, top)
    )
    runs = []
    for sid, s in sub.stations.items():
        if s.is_port or s.is_hidden:
            continue
        ys = [s.y]
        ys += [sub.stations[e.target].y for e in sub.edges_from(sid)]
        ys += [sub.stations[e.source].y for e in sub.edges_to(sid)]
        if any(e.source in section.entry_ports for e in graph.edges_to(sid)):
            ys.append(start)
        if any(e.target in section.exit_ports for e in graph.edges_from(sid)):
            ys.append(end)
        runs.append((s.x, (min(ys), max(ys))))
    return runs


def _adjust_tb_entry_shifts(
    section: Section,
    sub: MetroGraph,
    graph: MetroGraph,
    y_spacing: float,
) -> None:
    """Room on a vertical-flow section's entry side for what enters there.

    A TB section's stations shift down to clear a perpendicular entry port,
    and either direction leaves room for a request loop leaving its flow-side
    entry (:func:`_reserve_loop_entry_runway`).

    A TB TOP/BOTTOM entry port is flow-aligned, so :func:`position_ports`
    (Stage 3.1) seats it on its connected station's X -- the section trunk X --
    and nothing later pulls it off.  Its drop onto the first station is then a
    clean vertical continuation and the cross-column lead-in turns in the
    header corridor above the box, never inside it, so no in-section room is
    needed for it.  Only a perpendicular (LEFT/RIGHT) entry, whose port would
    otherwise coincide with the first station, needs the stations nudged down.
    On a horizontal-flow section Stage 3.1 seats a perpendicular (TOP/BOTTOM)
    port on a station's X the same way, but there the station-as-elbow
    constraint forbids the coincidence surviving and Stage 3.2's entry-port
    alignment moves it clear."""
    if not lanes_run_along_x(section.direction):
        return

    has_perp_entry = any(
        graph.ports[pid].side in (PortSide.LEFT, PortSide.RIGHT)
        for pid in section.entry_ports
        if pid in graph.ports
    )
    if section.direction == "TB" and has_perp_entry:
        entry_shift = y_spacing * ENTRY_SHIFT_TB
        for s in sub.stations.values():
            s.y += entry_shift
        section.bbox_h += entry_shift
    _reserve_loop_entry_runway(sub, section, graph)


def _adjust_lr_entry_inset(
    sub: MetroGraph,
    section: Section,
    graph: MetroGraph,
    x_spacing: float,
) -> None:
    """Room on a horizontal-flow section's entry side for what enters there.

    A perpendicular entry, a flow-side entry fanning out to several stations,
    and a request loop leaving the flow-side entry
    (:func:`_reserve_loop_entry_runway`) each need width before the first
    column.
    """
    if lanes_run_along_x(section.direction):
        return

    has_perp_entry = any(
        graph.ports[pid].side in (PortSide.TOP, PortSide.BOTTOM)
        for pid in section.entry_ports
        if pid in graph.ports
    )
    if has_perp_entry:
        # Reserve enough width for the perp-entry station shift that creates
        # a gap between the perpendicular entry port and the first station.
        # This ensures the grid column is sized correctly before the shift.
        entry_inset = x_spacing * ENTRY_SHIFT_LR
        section.bbox_w += entry_inset
    else:
        # Flow-side entry that fans out to multiple internal stations at
        # different Y positions needs extra room for the diagonal transitions.
        for pid in section.entry_ports:
            if pid not in graph.ports:
                continue
            flow_side = PortSide.LEFT if section.direction == "LR" else PortSide.RIGHT
            if graph.ports[pid].side != flow_side:
                continue
            targets = {
                e.target
                for e in graph.edges_from(pid)
                if e.target in section.station_ids
            }
            if len(targets) > 1:
                entry_inset = x_spacing * EXIT_GAP_MULTIPLIER
                # For single-layer sections the asymmetry is very visible,
                # so split the inset between both sides to keep stations
                # visually centered (same logic as _adjust_lr_exit_gap).
                n_layers = len({s.layer for s in sub.stations.values()})
                shift = entry_inset / 2 if n_layers <= 1 else entry_inset
                for s in sub.stations.values():
                    s.x += shift
                section.bbox_w += entry_inset
                break
    _reserve_loop_entry_runway(sub, section, graph)


def _reserve_loop_entry_runway(
    sub: MetroGraph, section: Section, graph: MetroGraph
) -> None:
    """Room before the column a request loop leaving the flow-side entry turns round.

    Such a loop changes lane between the entry port and the station it passes,
    so the port's straight, the diagonal and a station's flat on the loop's
    lane must fit between the box edge the port sits on and that station's
    column, as they would between two columns.
    """
    entry_side = flow_entry_side(section.direction)
    anchors = [
        anchor
        for feeder, column_anchors in loop_departures(graph, section.id).items()
        if feeder in section.entry_ports
        and feeder in graph.ports
        and graph.ports[feeder].side is entry_side
        for anchor in column_anchors
        if anchor in sub.stations
    ]
    if not anchors:
        return
    need = (
        active_curve_radius()
        + MIN_STRAIGHT_PORT
        + active_metrics().diagonal_run
        + min_station_flat_length()
    )
    flow = AxisFrame.axes_for_direction(section.direction)[0]
    low, high = section_bbox_span(section, flow)
    entry_low = AxisFrame.flow_sign(section.direction) > 0
    edge = low if entry_low else high
    runway = min(abs(getattr(sub.stations[a], flow) - edge) for a in anchors)
    deficit = need - runway
    if deficit <= COORD_TOLERANCE_FINE:
        return
    if entry_low:
        for station in sub.stations.values():
            setattr(station, flow, getattr(station, flow) + deficit)
    if flow == "x":
        section.bbox_w += deficit
    else:
        section.bbox_h += deficit


def _adjust_lr_exit_gap(
    sub: MetroGraph,
    section: Section,
    graph: MetroGraph,
    layers: dict[str, int],
    x_spacing: float,
) -> None:
    """LR/RL sections with flow-side exit: add label clearance gap.

    The gap is only added when lines converge from different Y tracks to
    the exit port (requiring diagonal routing).  When all feeder stations
    share the same Y, lines exit straight horizontally and no extra space
    is needed.
    """
    if lanes_run_along_x(section.direction):
        return

    flow_exit_side = PortSide.RIGHT if section.direction == "LR" else PortSide.LEFT
    flow_exit_port_ids = {
        pid
        for pid in section.exit_ports
        if pid in graph.ports and graph.ports[pid].side == flow_exit_side
    }
    if not flow_exit_port_ids or not layers:
        return

    # Collect Y positions of internal stations that feed into flow-side
    # exit ports.  If they all share the same Y, no diagonal convergence
    # is needed and the gap can be skipped.  When the feeder is a bypass
    # V helper (``__bypass_`` id), trace back through the helper chain to
    # its visible predecessor so the diagonal at the V is collapsed back
    # onto the predecessor's Y - the V exists only because the line
    # couldn't cross a consumer marker, and the diagonal terminates
    # at a visible station.
    real_ids = set(sub.stations)

    def visible_feeder(station_id: str) -> str | None:
        while is_bypass_v(station_id):
            preds = [
                e.source for e in graph.edges_to(station_id) if e.source in real_ids
            ]
            visible = [p for p in preds if not is_bypass_v(p)]
            if visible:
                return visible[0]
            if not preds:
                return None
            station_id = preds[0]
        return station_id

    feeder_ys: set[float] = set()
    for pid in flow_exit_port_ids:
        for edge in graph.edges_to(pid):
            if edge.source not in real_ids:
                continue
            src_id = visible_feeder(edge.source)
            if src_id is not None:
                feeder_ys.add(sub.stations[src_id].y)

    if len(feeder_ys) <= 1:
        return

    exit_gap = x_spacing * EXIT_GAP_MULTIPLIER

    # For single-layer sections the asymmetry is very visible, so split the
    # gap between both sides to keep the station visually centered.  For
    # multi-layer sections the gap belongs entirely on the exit side.
    n_layers = len(set(layers.values()))
    center = n_layers <= 1

    if section.direction == "LR":
        if center:
            half_gap = exit_gap / 2
            for s in sub.stations.values():
                s.x += half_gap
        section.bbox_w += exit_gap
    else:
        shift = exit_gap / 2 if center else exit_gap
        for s in sub.stations.values():
            s.x += shift
        section.bbox_w += exit_gap


def _apply_label_strike_runway(
    sub: MetroGraph,
    section: Section,
    x_spacing: float,
) -> None:
    """LR/RL sections: lengthen the entry and/or exit runway by whole columns.

    A label wider than its station's flat run lets a boundary-fan diagonal seat
    inside the label's x-extent.  Adding grid columns of runway on the struck
    side (the entry side shifts stations along the flow so room opens before the
    first column; the exit side grows the bbox past the last) moves the diagonal
    transition clear of the label, keeping the column pitch fixed.  The
    strike-clearance loop sets these only for the side of a section whose label
    is actually struck, so this is a no-op (zero columns) for every other
    render.
    """
    if section.direction not in ("LR", "RL"):
        return
    entry = section.label_strike_entry_cols * x_spacing
    exit_room = section.label_strike_exit_cols * x_spacing
    # Entry is the flow-source boundary (left for LR, right for RL); shifting
    # stations along the flow opens room between it and the first column.
    if section.direction == "RL":
        entry, exit_room = exit_room, entry
    if entry > 0:
        for s in sub.stations.values():
            s.x += entry
        section.bbox_w += entry
    if exit_room > 0:
        section.bbox_w += exit_room


def _adjust_lr_label_clearance(
    sub: MetroGraph,
    section: Section,
) -> None:
    """LR/RL sections: expand bbox so station labels fit within the box.

    Labels are centered on their station. If any label extends past the
    section bbox edge, expand the bbox (and shift stations if needed) so
    that section placement can equalize column widths correctly.
    """
    if section.direction not in ("LR", "RL"):
        return

    margin = LABEL_BBOX_MARGIN
    for s in sub.stations.values():
        if not s.label.strip():
            continue
        half_w = label_text_width(s.label) / 2
        label_left = s.x - half_w - margin
        label_right = s.x + half_w + margin

        if label_left < section.bbox_x:
            deficit = section.bbox_x - label_left
            # Shift all stations right and expand bbox on the left.
            # This moves the current station too, so we recompute
            # label_right below.  Later stations get more left-side
            # clearance, which is safe (they can only trigger further
            # right-side expansion, not undo this shift).
            for st in sub.stations.values():
                st.x += deficit
            section.bbox_w += deficit

        # Recompute after possible left-side shift
        label_right = s.x + half_w + margin
        bbox_right = section.bbox_x + section.bbox_w
        if label_right > bbox_right:
            section.bbox_w = label_right - section.bbox_x


def _terminus_icon_clearance(
    n_icons: int,
    names: list[str] | None = None,
) -> float:
    """Compute clearance needed for *n_icons* file icons side-by-side.

    ``TERMINUS_ICON_ROOM`` plus the theme's icon width covers one icon. Each
    additional icon adds the per-icon centre-to-centre step computed by the
    renderer's ``caption_aware_icon_step`` -- widened when adjacent captions
    would overrun the default ``ICON_INTER_GAP`` step.
    """
    clearance = TERMINUS_ICON_ROOM + icon_width_approx()
    if n_icons <= 1:
        return clearance
    return clearance + (n_icons - 1) * _terminus_icon_step(n_icons, names)


def _terminus_icon_step(n_icons: int, names: list[str] | None) -> float:
    """Centre-to-centre step between adjacent icons of one terminus.

    Mirrors the renderer's ``caption_aware_icon_step``, which widens the
    default ``ICON_INTER_GAP`` step when adjacent captions would overrun it.
    Caption widths are estimated at a 14px label size, no narrower than any
    built-in theme draws them; slight over-budget costs only a few px of
    section padding.
    """
    from nf_metro.render.constants import ICON_NAME_FONT_SCALE
    from nf_metro.render.svg import caption_aware_icon_step

    safe_names = names or [""] * n_icons
    caption_style = text_style(14.0 * ICON_NAME_FONT_SCALE, "bold")
    name_widths = [
        DEFAULT_TEXT_METRICS.reserve_width(name, caption_style, TextRole.ICON_CAPTION)
        for name in safe_names
    ]
    return caption_aware_icon_step(safe_names, name_widths, icon_width_approx())


def terminus_icon_flow_reach(station: Station) -> float:
    """Px from a terminus's marker centre to the far edge of its icon run.

    The *drawn* extent along the section's flow axis: the marker radius, the
    marker-to-icon gap, the icon body, a stacked ``files:`` back page's peek
    past it, and one step per additional icon.  Unlike
    :func:`_terminus_icon_clearance` this carries no cosmetic section-border
    margin, so reserving exactly this leaves the icon touching the box edge --
    which is what a caller wants when it is topping up padding that already
    supplies its own visual breathing room.
    """
    from nf_metro.render.constants import FILES_ICON_OFFSET_RATIO

    n_icons = max(1, len(station.terminus_labels))
    width = icon_width_approx()
    stacked = (
        width * FILES_ICON_OFFSET_RATIO
        if ICON_TYPE_FILES in (station.terminus_icon_types or [])
        else 0.0
    )
    extra = (
        (n_icons - 1) * _terminus_icon_step(n_icons, station.terminus_names)
        if n_icons > 1
        else 0.0
    )
    return station_radius_approx() + TERMINUS_ICON_GAP + width + stacked + extra


def _icon_caption_height(line_count: int = 1) -> float:
    """Drawn height of a terminus caption with *line_count* lines."""
    from nf_metro.render.constants import ICON_NAME_FONT_SCALE

    style = text_style(FONT_HEIGHT * ICON_NAME_FONT_SCALE * active_font_scale(), "bold")
    if style.face is MetricsFace.FALLBACK:
        first_line_height = style.font_size
    else:
        first_line_height = DEFAULT_TEXT_METRICS.ink_bbox(
            "Ag", style, TextRole.ICON_CAPTION
        ).height
    return first_line_height + max(0, line_count - 1) * style.font_size


def _terminus_icon_clearance_vertical(
    n_icons: int,
    caption_line_count: int = 0,
) -> float:
    """Vertical clearance for *n_icons* file icons stacked along the flow axis.

    TB/BT counterpart of ``_terminus_icon_clearance``: icons stack along Y,
    so each additional icon adds the icon height plus (when captions are
    present) a caption row, matching the renderer's TB step.

    ``TERMINUS_ICON_ROOM_V`` plus the theme's icon height covers one icon.
    """
    extra_caption_height = (
        _icon_caption_height(caption_line_count) - _icon_caption_height()
        if caption_line_count > 1
        else 0.0
    )
    base = TERMINUS_ICON_ROOM_V + 2 * icon_half_height_approx() + extra_caption_height
    if n_icons <= 1:
        return base
    caption_room = (
        ICON_CAPTION_GAP + _icon_caption_height(caption_line_count)
        if caption_line_count
        else 0.0
    )
    step = 2 * icon_half_height_approx() + ICON_INTER_GAP + caption_room
    return base + (n_icons - 1) * step


def _terminus_icon_flow_overhang(
    n_icons: int,
    caption_line_count: int = 0,
) -> float:
    """Distance from a TB/BT terminus's marker to the far edge of its icons.

    The drawn flow-axis extent of the icon stack (icon body height plus a
    caption row when captioned, times the icon count), matching what
    ``render.svg`` draws.  Unlike :func:`_terminus_icon_clearance_vertical`
    this omits the section-border visual margin: it locates the icon's
    *edge* so an exit corridor can be placed just clear of it, rather than
    reserving bbox padding.
    """
    caption_room = (
        ICON_CAPTION_GAP + _icon_caption_height(caption_line_count)
        if caption_line_count
        else 0.0
    )
    body = station_radius_approx() + TERMINUS_ICON_GAP + 2 * icon_half_height_approx()
    step = 2 * icon_half_height_approx() + ICON_INTER_GAP + caption_room
    return body + caption_room + (n_icons - 1) * step


def terminus_cross_extents(station: Station) -> tuple[float, float]:
    """(above, below) px an LR/RL terminus's icon reaches past its marker centre.

    LR/RL icons march horizontally, so their vertical reach is the icon body's
    half-height plus two asymmetric additions: a stacked ``files:`` icon's back
    page peeks *upward* past the front page, and a captioned icon hangs its
    name -- however many lines it wraps onto -- *below*.  Grid pitch has to
    clear the sum of an upper icon's ``below`` and a lower icon's ``above`` or
    the two collide, which is what an active ``font_scale`` provokes since every
    term here scales with it.
    """
    from nf_metro.render.constants import FILES_ICON_OFFSET_RATIO

    half = icon_half_height_approx()
    above = half
    if ICON_TYPE_FILES in (station.terminus_icon_types or []):
        above += icon_width_approx() * FILES_ICON_OFFSET_RATIO
    below = half
    line_count = station.terminus_caption_line_count
    if line_count:
        below += ICON_CAPTION_GAP + _icon_caption_height(line_count)
    return above, below


def _terminus_cross_reach(station: Station, section_dir: str) -> tuple[float, float]:
    """(low, high) px a terminus's icon reaches past its marker across the flow.

    ``low`` is toward the smaller coordinate: above an LR/RL marker, left of a
    TB/BT one.  A vertical-flow icon is centred on its marker across the flow,
    with a stacked ``files:`` back page peeking right; its caption is centred
    under it and does not grow with the icon.
    """
    if lanes_run_along_y(section_dir):
        return terminus_cross_extents(station)
    from nf_metro.render.constants import FILES_ICON_OFFSET_RATIO

    half = icon_width_approx() / 2
    stacked = (
        icon_width_approx() * FILES_ICON_OFFSET_RATIO
        if ICON_TYPE_FILES in (station.terminus_icon_types or [])
        else 0.0
    )
    return half, half + stacked


def terminus_cross_excess(station: Station, section_dir: str) -> tuple[float, float]:
    """(low, high) px a terminus's icon reaches past the default icon across the flow.

    Section padding across the flow is sized for the default icon, so a theme
    with larger icons owes the box this much more on each side.  Zero for a
    non-terminus and for icons no larger than the default.
    """
    if not station.is_terminus:
        return 0.0, 0.0
    low, high = _terminus_cross_reach(station, section_dir)
    with metrics_context(icon_width=TERMINUS_WIDTH, icon_half_height=ICON_HALF_HEIGHT):
        default_low, default_high = _terminus_cross_reach(station, section_dir)
    return max(0.0, low - default_low), max(0.0, high - default_high)


def _stacked_page_excess(station: Station) -> float:
    """Px a stacked ``files:`` back page peeks past the default icon's, along the flow.

    Flow-axis icon room is sized from the theme's icon width and height, but
    the back page's peek, a fraction of the width, comes on top of that.
    """
    if ICON_TYPE_FILES not in (station.terminus_icon_types or []):
        return 0.0
    from nf_metro.render.constants import FILES_ICON_OFFSET_RATIO

    default_width = TERMINUS_WIDTH * active_font_scale()
    return max(0.0, icon_width_approx() - default_width) * FILES_ICON_OFFSET_RATIO


def _terminus_icons_extend_forward(is_source: bool, section_dir: str) -> bool:
    """Whether a terminus's icons extend in the section's forward flow.

    Sinks extend forwards (down for TB, right for LR), sources backwards;
    RL/BT mirror that.  Single source of truth for the rule that
    ``render.svg._terminus_icon_centers`` applies on the render side.
    """
    return is_source if section_dir in ("RL", "BT") else not is_source


def _terminus_y_overhang(
    station: Station, section_dir: str, graph: MetroGraph
) -> tuple[float, float]:
    """(above, below) px a terminus's icons extend past its marker.

    A TB/BT terminus's icons march along Y, so this is their whole reach,
    room included.  An LR/RL terminus's icons march along X and the section
    padding already covers a default icon's height, so this is only the
    :func:`terminus_cross_excess` a larger theme icon reaches beyond it.
    Zero for non-terminus stations.
    """
    if not station.is_terminus:
        return 0.0, 0.0
    if lanes_run_along_y(section_dir):
        return terminus_cross_excess(station, section_dir)
    is_source = not graph.edges_to(station.id)
    extent = _terminus_icon_clearance_vertical(
        len(station.terminus_labels), station.terminus_caption_line_count
    ) + _stacked_page_excess(station)
    if _terminus_icons_extend_forward(is_source, section_dir):  # below
        return 0.0, extent
    return extent, 0.0


def _grow_cross_padding_for_icon(
    section: Section, station: Station, section_dir: str
) -> None:
    """Grow *section* across its flow so *station*'s icon keeps the padding."""
    low, high = terminus_cross_excess(station, section_dir)
    if not (low or high):
        return
    metrics = active_metrics()
    if lanes_run_along_y(section_dir):
        top = min(section.bbox_y, station.y - metrics.section_y_padding - low)
        bottom = max(
            section.bbox_y + section.bbox_h,
            station.y + metrics.section_y_padding + high,
        )
        section.bbox_y, section.bbox_h = top, bottom - top
    else:
        left = min(section.bbox_x, station.x - metrics.section_x_padding - low)
        right = max(
            section.bbox_x + section.bbox_w,
            station.x + metrics.section_x_padding + high,
        )
        section.bbox_x, section.bbox_w = left, right - left


def _adjust_terminus_icon_clearance(
    sub: MetroGraph,
    section: Section,
    graph: MetroGraph,
) -> None:
    """Expand bbox when terminus file icons would be too close to the edge.

    Terminus icons march along the section's flow axis (horizontally for
    LR/RL, vertically for TB/BT), on the station's "outside": forwards for
    sinks, backwards for sources, with RL/BT mirrored.  When the section
    padding doesn't leave enough room, grow the bbox on the affected side.
    Across the flow, an icon larger than the default grows the box by its
    :func:`terminus_cross_excess` beyond the section padding.
    """
    section_dir = section.direction or "LR"
    icons_march_on_y = lanes_run_along_x(section_dir)

    for station in sub.stations.values():
        if not station.is_terminus:
            continue

        _grow_cross_padding_for_icon(section, station, section_dir)

        n_icons = len(station.terminus_labels)
        is_source = not graph.edges_to(station.id)
        extends_forward = _terminus_icons_extend_forward(is_source, section_dir)

        if icons_march_on_y:
            needed = _terminus_icon_clearance_vertical(
                n_icons, station.terminus_caption_line_count
            ) + _stacked_page_excess(station)
            if extends_forward:  # icons below the station
                clearance = section.bbox_y + section.bbox_h - station.y
                if clearance < needed:
                    section.bbox_h += needed - clearance
            else:  # icons above the station
                clearance = station.y - section.bbox_y
                if clearance < needed:
                    expand = needed - clearance
                    section.bbox_y -= expand
                    section.bbox_h += expand
        else:
            needed = _terminus_icon_clearance(
                n_icons, station.terminus_names
            ) + _stacked_page_excess(station)
            if not extends_forward:  # icons left of the station
                clearance = station.x - section.bbox_x
                if clearance < needed:
                    expand = needed - clearance
                    section.bbox_x -= expand
                    section.bbox_w += expand
            else:  # icons right of the station
                clearance = section.bbox_x + section.bbox_w - station.x
                if clearance < needed:
                    section.bbox_w += needed - clearance


def _shift_lr_perp_entry_stations(
    graph: MetroGraph,
    x_spacing: float,
) -> bool:
    """Shift internal stations in LR/RL sections with perpendicular entry.

    Mirrors ``_adjust_tb_entry_shifts`` for horizontal-flow sections.
    In TB sections the station shift is applied in Stage 1.1, and entry-port
    alignment later overrides the port Y with the upstream source Y,
    creating a gap.  For LR/RL sections no such port-X override exists,
    so we shift stations after port initialisation (Stage 3.1) while ports
    stay put and internal stations move inward.

    The shift is only applied when the gap between the perpendicular entry
    port and the nearest entry-side internal station is smaller than the
    desired gap.  Sections where the gap is already sufficient are left
    untouched.

    Returns whether any section's bbox grew: only a grow changes a section's
    footprint, so it is the sole trigger for re-checking inter-column gaps.
    """
    desired_gap = x_spacing * ENTRY_SHIFT_LR
    any_grew = False

    for section in graph.sections.values():
        if section.direction not in ("LR", "RL"):
            continue

        # Collect perpendicular entry port positions
        perp_port_xs: list[float] = []
        for pid in section.entry_ports:
            port = graph.ports.get(pid)
            if port and port.side in (PortSide.TOP, PortSide.BOTTOM):
                perp_port_xs.append(graph.stations[pid].x)
        if not perp_port_xs:
            continue

        # Collect internal station X positions
        port_ids = section.port_ids
        internal_xs: list[float] = []
        for sid in section.station_ids:
            if sid in port_ids:
                continue
            s = graph.stations.get(sid)
            if s and not s.is_port:
                internal_xs.append(s.x)
        if not internal_xs:
            continue

        # Compute the current gap between port and nearest entry-side station.
        # The perp entry drops on the side of the trunk opposite the flow-axis
        # exit; internal stations then shift away from that side.
        run_lo, run_hi = min(internal_xs), max(internal_xs)
        entry_on_left = perp_entry_lands_left(section, graph)
        if entry_on_left:
            port_x = min(perp_port_xs)
            current_gap = run_lo - port_x
        else:
            port_x = max(perp_port_xs)
            current_gap = port_x - run_hi

        shift = desired_gap - current_gap
        if shift <= 0:
            continue  # gap is already sufficient

        # Shift internal stations away from the entry side.
        for sid in section.station_ids:
            if sid in port_ids:
                continue
            s = graph.stations.get(sid)
            if not s or s.is_port:
                continue
            if entry_on_left:
                s.x += shift
            else:
                s.x -= shift

        # Keep the shifted run inside the bbox. `left_pad` is the run's left
        # clearance before the shift.
        left_pad = run_lo - section.bbox_x
        drop_in_span = run_lo <= port_x <= run_hi
        grew = True
        if not entry_on_left and left_pad < shift:
            # The run shifts left past the section's own left edge, so the box
            # grows left by the shift to preserve `left_pad` there. The entry
            # port is then the rightmost content, and its exit-side clearance
            # mirrors the run's left padding.
            section.bbox_x -= shift
            section.bbox_w = (port_x + left_pad) - section.bbox_x
        elif entry_on_left and port_x > run_hi:
            # The run shifts right of the drop, leaving the entry port as the
            # leftmost content. The left edge anchors on the port with the run's
            # padding; the right edge keeps its pre-shift clearance past the run.
            right_pad = (section.bbox_x + section.bbox_w) - run_hi
            section.bbox_x = port_x - left_pad
            section.bbox_w = (run_hi + shift + right_pad) - section.bbox_x
        elif entry_on_left and drop_in_span and shift > desired_gap:
            # The drop sits within the run; `_adjust_lr_entry_inset` reserves one
            # `desired_gap` of width, so only the shift beyond that reserve adds
            # width on the right.
            section.bbox_w += shift - desired_gap
        else:
            grew = False

        if grew:
            _repin_flow_axis_exit_ports(section, graph)
            any_grew = True

    return any_grew


def _repin_flow_axis_exit_ports(section: Section, graph: MetroGraph) -> None:
    """Snap an LR/RL section's flow-axis exit ports back onto their bbox edge.

    A LEFT/RIGHT exit port's X is fixed on the section edge in Stage 3.1, but
    the Stage 3.3 runway grow moves that edge; without re-pinning the port
    stays on the old edge and its exit leg doubles back over the run.  Only the
    flow-axis X moves -- the port keeps its carrying-station Y, so the
    station-as-elbow constraint is untouched -- and perpendicular (TOP/BOTTOM)
    ports are left alone.
    """
    right_x = section.bbox_x + section.bbox_w
    for pid in section.exit_ports:
        port = graph.ports.get(pid)
        station = graph.stations.get(pid)
        if not port or not station:
            continue
        if port.side == PortSide.LEFT:
            station.x = section.bbox_x
        elif port.side == PortSide.RIGHT:
            station.x = right_x
        else:
            continue
        port.x = station.x
