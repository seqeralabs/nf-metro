"""Snap station and port Ys back to the row grid pitch after fractional shifts."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Collection, Mapping
from typing import Any, NamedTuple

from nf_metro.layout.constants import (
    CANVAS_GRID_SHIFT_THRESHOLD,
    COORD_TOLERANCE_FINE,
)
from nf_metro.layout.geometry import lanes_run_along_y
from nf_metro.layout.phase_state import require_phase_field
from nf_metro.layout.phases._common import (
    flow_axis_port_ids,
    grow_section_bbox_min_edge,
)
from nf_metro.layout.phases.canvas import _canvas_top_preserved, translate_graph
from nf_metro.layout.phases.fan_bundles import (
    _branches_reconverge,
    _centreline_trunk_followers,
    _convergence_source_ys,
    _divergence_midpoint_targets,
    _entry_fan_centre_ports,
    _evenly_spaced_ys,
    _fan_reconvergence_joins,
    _in_section_ontrack_successors,
    _reachable_in_section,
    _station_rooted_fans,
    _symmetric_reconvergence_joins,
    symfan_close_port_ids,
)
from nf_metro.layout.phases.guards import PhaseInvariantError
from nf_metro.layout.phases.junctions import junction_anchor_port
from nf_metro.layout.phases.planned_fans import (
    _planned_fans,
    planned_fan_centreline_port_ids,
    planned_fan_layout_station_ids,
    planned_fan_port_ids,
)
from nf_metro.layout.phases.ports import _set_port_y
from nf_metro.layout.section_placement import _find_downstream_bundle_y
from nf_metro.parser.model import MetroGraph, PortSide, Section


def _snap_all_y_to_grid(graph: MetroGraph, y_spacing: float) -> None:
    """Snap every station and port Y to the nearest row-wide grid slot.

    Earlier phases (``_align_row_trunk_ys``, port-snap, downstream
    alignment) compute shifts that don't respect the grid pitch, so
    stations can land at fractional Ys (e.g. ``298.785`` when the pitch
    is 55).  This final pass restores a clean grid by:

    1. Grouping sections by row.  Sections sharing a row from
       ``_align_row_y_grids`` use the row's ``slot_spacing`` as pitch
       and snap to a single origin so trunks stay co-linear across the
       row.  Sections without a row grid entry are treated as their
       own one-section group at the input ``y_spacing``.
    2. Finding the group's grid origin as the mode of ``y % pitch``
       across ALL non-port, on-track stations in the group.  Using a
       global mode prevents per-section origins from drifting (which
       would kink the trunk between sections).
    3. Snapping every station and LEFT/RIGHT port in the group to the
       nearest ``origin + n * pitch``, bounded by half a pitch so
       adjacency cannot flip.

    Three exclusions preserve deliberate non-grid Ys:

    * LR/RL exit ports on TB-direction sections were placed by
      ``_resolve_tb_exit_y`` at the receiving section's entry-port Y
      (in a different row).  Snapping them to the TB's own row grid
      reintroduces the kink the alignment removed.
    * LR/RL exit ports on horizontal-flow sections that Stage 3.1 seated on
      their downstream bundle Y and that still line up with it.  Rounding one
      onto its own section's grid breaks the level run into the consumer by up
      to half a pitch, which is shorter than a full-radius S.  Such an exit
      still takes part in tie-breaking, and once every group has snapped it
      takes its bundle's settled Y.
    * Stations that act as a convergence point for two or more inbound
      sources at different Ys (fan-in midpoint) carry geometric meaning
      that snapping destroys.

    Fan-out divergence hubs (stations whose Y sits strictly between
    targets above and below) are snapped to grid, then - for the narrower
    case of a ``diamond_style: symmetric`` diamond whose targets exactly
    match a join's source set - recentred on the post-snap midpoint of
    those targets by :func:`_restore_divergence_midpoints`, so the fork hub
    agrees with its join hub on one centreline. Unlike the convergence
    restore above, this recentring only fires when the targets are distinct
    and evenly spaced; a diamond that doesn't qualify keeps its hub on the
    grid-snapped slot. Between the snap and any recentring the hub briefly
    sits flat with whichever target it snapped nearest; the downstream
    column-centring pass recognises that flat connection as an artefact of
    the snap rather than a topological chain, and lets the target's column
    centre on its own merits.

    Groups with no on-grid majority are left untouched.
    """
    if y_spacing <= 0:
        return
    # A rail panel's stations and ports belong to the rail owner, so none is
    # protected, restored, carried or held here.
    rail = graph.station_is_rail
    # Map each convergence station/port to the set of source Ys it
    # converges (recorded pre-snap so the midpoint can be restored
    # after sources move).
    convergence_sources = {
        t: srcs for t, srcs in _convergence_source_ys(graph).items() if not rail(t)
    }
    # A trunkless symmetric entry fan's reconvergence join is a convergence the
    # midpoint restore must also protect and recentre, even though one arm's
    # extra hop keeps it out of the ordinary source-midpoint set above.
    for join_id, src_ids in _symmetric_reconvergence_joins(graph).items():
        if not rail(join_id):
            convergence_sources.setdefault(join_id, src_ids)
    divergence_targets, trunk_followers = _divergence_restore_sets(
        graph, convergence_sources
    )
    held_exits = frozenset(
        p for p in _exits_level_with_their_bundle(graph) if not rail(p)
    )
    require_phase_field(graph, "_row_seat_refs")
    hold = graph._row_seat_refs["hold"]
    refs = graph._row_seat_refs["refs"]

    fan_fixed = _decided_fan_ids(graph)

    def may_write(station_id: str) -> bool:
        return station_id not in fan_fixed and (
            station_id not in graph.ports or station_id in hold
        )

    groups = _snap_groups(graph, y_spacing)
    for sec_ids, pitch in groups:
        _snap_group_to_grid(
            graph,
            pitch,
            sec_ids,
            convergence_sources,
            held_exits,
            may_write,
            refs.get(tuple(sorted(sec_ids))),
            fan_fixed,
        )

    section_pitch = {sec_id: pitch for sec_ids, pitch in groups for sec_id in sec_ids}
    _restore_convergence_midpoints(graph, convergence_sources, section_pitch, may_write)
    _restore_divergence_midpoints(graph, divergence_targets, trunk_followers, may_write)
    for pid in sorted(held_exits):
        section = graph.sections[graph.ports[pid].section_id]
        anchor = _find_downstream_bundle_y(pid, section, graph)
        if anchor is not None and may_write(pid):
            _set_port_y(graph, pid, anchor)


def _decided_fan_ids(graph: MetroGraph) -> frozenset[str]:
    """The stations and ports whose Y a planned fan decides, which Stage 6.4
    leaves alone: each fan's layout stations and centreline ports, and the
    centreline anchor of each framed fan that lays out stations."""
    ids = planned_fan_layout_station_ids(graph) | planned_fan_centreline_port_ids(graph)
    for plan in _planned_fans(graph):
        if (
            plan.frame is not None
            and plan.centreline_anchor is not None
            and plan.layout_station_ids
        ):
            ids.add(plan.centreline_anchor.station_id)
    return frozenset(ids)


def _snap_groups(graph: MetroGraph, y_spacing: float) -> list[tuple[list[str], float]]:
    """``(section ids, pitch)`` for each row grid, then each ungrouped section.

    Sections sharing a row from ``_align_row_y_grids`` snap to the row's
    ``slot_spacing``; a non-rail section outside every row grid is its own
    group at *y_spacing*.
    """
    require_phase_field(graph, "_row_y_grid_info")
    groups: list[tuple[list[str], float]] = []
    grouped_ids: set[str] = set()
    for info in (graph._row_y_grid_info or {}).values():
        sec_ids = list(info.get("section_ids", []))
        groups.append((sec_ids, info.get("slot_spacing", y_spacing)))
        grouped_ids.update(sec_ids)
    groups.extend(
        ([sec.id], y_spacing)
        for sec in graph.sections.values()
        if sec.id not in grouped_ids and not graph.is_rail_section(sec.id)
    )
    return groups


def _divergence_restore_sets(
    graph: MetroGraph, convergence_sources: dict[str, list[str]]
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Each fork hub's target set and the trunk riding its centreline.

    Recorded pre-snap so the hub's midpoint can be restored once the targets
    have moved.  Narrowed to hubs already centred (see
    ``_divergence_midpoint_targets``) so a fan-out deliberately biased toward
    one branch is left on its snapped grid slot.  The trunk running into the
    fork hub and out of the join shares their centreline pre-snap, and must be
    recorded before the snap rounds each member to its own row and that
    co-linearity stops being readable.  Rail stations are left out.
    """
    rail = graph.station_is_rail
    divergence_targets = {
        h: tgts
        for h, tgts in _divergence_midpoint_targets(graph, convergence_sources).items()
        if not rail(h)
    }
    trunk_followers = {
        h: [f for f in fs if not rail(f)]
        for h, fs in _centreline_trunk_followers(
            graph, divergence_targets, convergence_sources
        ).items()
    }
    return divergence_targets, trunk_followers


def _exits_level_with_their_bundle(graph: MetroGraph) -> frozenset[str]:
    """Downstream-anchored flow-side exit ports still level with that bundle.

    Read before any group snaps, because the bundle's own section may snap
    first.  A vertical-flow section's side exits are left out: they are placed
    by ``_resolve_tb_exit_y`` and never snapped.
    """
    require_phase_field(graph, "downstream_anchored_exit_ids")
    held: set[str] = set()
    for pid in graph.downstream_anchored_exit_ids:
        port = graph.ports.get(pid)
        station = graph.stations.get(pid)
        if port is None or station is None:
            continue
        section = graph.sections.get(port.section_id)
        if section is None or not lanes_run_along_y(section.direction):
            continue
        anchor = _find_downstream_bundle_y(pid, section, graph)
        if anchor is not None and abs(anchor - station.y) <= COORD_TOLERANCE_FINE:
            held.add(pid)
    return frozenset(held)


def _register_half_grid_reconvergence_branches(graph: MetroGraph) -> None:
    """Register a station-rooted reconvergence fan's half-pitch branch tracks.

    A fan rooted at an internal station reconverges onto a hidden merge node
    seated on the branch midpoint (:func:`_symmetric_reconvergence_joins`).
    When the section's trunk anchor port itself rides a half-grid centreline,
    that midpoint - and the whole branch column mirrored about it - sits half a
    pitch off the trunk grid, the same genuine half-pitch a fork hub takes.  The
    entry-port form of this fan has its centred port in
    ``graph.half_grid_station_ids``, where the Stage 4.8 seat records the port
    it places on the fan midpoint; the station-rooted form records its
    branches likewise, so the grid-alignment invariants read those
    offsets as the fan's spine grid rather than stray off-grid placement.

    Runs after the branches have settled onto their spine, so it only sets a
    flag: a branch already at a half-pitch offset is recorded, none is moved.
    That is also why the record goes to
    ``graph.post_layout_half_grid_station_ids`` rather than the placement
    channel: every reader of ``half_grid_station_ids`` has already run, and one
    that keys a geometric decision off it - :func:`_off_track_output_below`
    treats a section whose every trunk station is marked as having a vacated
    trunk row - would give a different answer here than it gave while the
    section's content was being placed.
    """
    for _hub, section, targets in _station_rooted_fans(graph):
        anchor_id = next(
            (
                pid
                for pid in section.entry_ports
                if (p := graph.ports.get(pid)) is not None
                and p.side in (PortSide.LEFT, PortSide.RIGHT)
            ),
            None,
        )
        anchor_st = graph.stations.get(anchor_id) if anchor_id is not None else None
        if anchor_st is None:
            continue
        half_off_trunk = anchor_id in graph.half_grid_station_ids
        joins = _fan_reconvergence_joins(graph, section, targets, hidden_only=True)
        for src_ids in joins.values():
            branch_ys = _evenly_spaced_ys(
                [graph.stations[s].y for s in src_ids if s in graph.stations]
            )
            if branch_ys is None:
                continue
            pitch = branch_ys[1] - branch_ys[0]
            trunk_y = anchor_st.y + (0.5 * pitch if half_off_trunk else 0.0)
            for sid in src_ids:
                st = graph.stations.get(sid)
                if st is None:
                    continue
                if _off_grid_line(st.y, trunk_y, pitch):
                    graph.post_layout_half_grid_station_ids.add(sid)


def _off_grid_line(y: float, origin: float, pitch: float, tol: float = 1.0) -> bool:
    """True when ``y`` sits more than ``tol`` from the nearest ``origin + k*pitch``."""
    residue = (y - origin) % pitch
    return min(residue, pitch - residue) > tol


_SNAP_TOLERANCE_PX: float = COORD_TOLERANCE_FINE
"""Distance within which two grid snap Ys count as coinciding.

It decides which residues vote for one grid line, which Ys sit midway between
two slots, and when a tie's snap levels a relation.  The group origin is
rounded to 0.001 px, so it must comfortably exceed that rounding's 5e-4 px
error for these answers not to depend on where the row sits on the canvas.
"""

_UP = -1
_DOWN = 1


def _is_slot_tie(y: float, origin: float, pitch: float) -> bool:
    """True when ``y`` sits midway between two ``origin + n*pitch`` slots."""
    q = (y - origin) / pitch
    return abs(q - math.floor(q) - 0.5) * pitch <= _SNAP_TOLERANCE_PX


def _slot_snap(
    y: float, origin: float, pitch: float, half: float, tie_direction: int = _UP
) -> float:
    """Snap ``y`` to ``origin + n*pitch`` unless that shifts it over half a pitch.

    A ``y`` midway between two slots takes the one ``tie_direction`` names
    (:data:`_UP` or :data:`_DOWN`); any other ``y`` takes the nearest slot.
    """
    q = (y - origin) / pitch
    if _is_slot_tie(y, origin, pitch):
        n = math.floor(q) + (1 if tie_direction == _DOWN else 0)
    else:
        n = round(q)
    snapped = origin + n * pitch
    return snapped if abs(snapped - y) <= half + _SNAP_TOLERANCE_PX else y


def _group_grid_origin(
    graph: MetroGraph, sec_ids: list[str], pitch: float
) -> tuple[float, dict[str, set[str]]] | None:
    """Most-held grid line ``y % pitch`` of the group's on-grid stations, with port map.

    Returns ``(origin, per_section_ports)``, or None when the group holds no
    station to read a grid from.  Residues within :data:`_SNAP_TOLERANCE_PX` of
    each other, wrapping at the pitch, vote for one line, so float noise cannot
    split a line's vote; the origin is the line's first residue, rounded to
    0.001 px.  Off-track stations were lifted relative to their consumers; they
    snap to the same grid but don't influence the origin.

    Rows a section allocator spread to a pitch the grid does not divide carry
    one residue each and so name no mode.  Every candidate origin puts each of
    them within half a pitch of a slot, so the group anchors on the residue its
    first station holds; refusing the vote is the one outcome that leaves the
    rows off the grid the snap exists to restore them to.
    """
    require_phase_field(graph, "half_grid_station_ids")
    require_phase_field(graph, "symfan_trunk_station_ids")
    # Half-grid branches and the symfan source/trunk stations they share a
    # frame with carry the section's own local Y, not the row origin.
    return _grid_origin_vote(
        graph,
        sec_ids,
        pitch,
        graph.half_grid_station_ids | graph.symfan_trunk_station_ids,
    )


def _grid_origin_vote(
    graph: MetroGraph, sec_ids: list[str], pitch: float, excluded: Collection[str]
) -> tuple[float, dict[str, set[str]]] | None:
    """:func:`_group_grid_origin`'s vote, with the excluded stations as an input."""
    line_residues: list[float] = []
    line_votes: list[int] = []
    per_section_ports: dict[str, set[str]] = {}
    for sec_id in sec_ids:
        section = graph.sections.get(sec_id)
        if section is None or section.bbox_h <= 0:
            continue
        port_ids = section.port_ids
        per_section_ports[sec_id] = port_ids
        for sid in section.station_ids:
            if sid in port_ids or sid in excluded:
                continue
            st = graph.stations.get(sid)
            if st is None or st.off_track:
                continue
            residue = st.y % pitch
            for i, line in enumerate(line_residues):
                gap = abs(residue - line)
                if min(gap, pitch - gap) <= _SNAP_TOLERANCE_PX:
                    line_votes[i] += 1
                    break
            else:
                line_residues.append(residue)
                line_votes.append(1)
    if not line_votes:
        return None
    winner = line_votes.index(max(line_votes))
    return round(line_residues[winner], 3), per_section_ports


def _snap_group_to_grid(
    graph: MetroGraph,
    pitch: float,
    sec_ids: list[str],
    convergence_sources: dict[str, list[str]],
    held_exits: frozenset[str],
    may_write: Callable[[str], bool],
    origin_ref: tuple[str, float] | None,
    fan_fixed: frozenset[str],
) -> None:
    """Snap one row-group's stations, and the ports it may write, to its grid.

    The grid origin is read from *origin_ref*, the group's seated port and its
    residue off the grid, when the Stage 4.8 seat recorded one; otherwise it is
    the group's own vote.  Ports in *held_exits*, and ports *may_write*
    refuses, count toward tie-breaking but keep their Y.  Stations and ports in
    *fan_fixed* keep the Y their fan plan decided.
    """
    half = pitch / 2.0
    origin_info = _group_grid_origin(graph, sec_ids, pitch)
    if origin_info is None:
        return
    origin_r, per_section_ports = origin_info
    if origin_ref is not None:
        ref_id, residue = origin_ref
        origin_r = round((graph.stations[ref_id].y - residue) % pitch, 3)
    candidates = _snap_candidates(graph, per_section_ports, convergence_sources)
    group_ids = {
        sid
        for sec_id in per_section_ports
        for sid in graph.sections[sec_id].station_ids
        if sid in graph.stations
    }
    tie_directions = _tie_directions(
        graph, [sid for sid, _is_port in candidates], group_ids, origin_r, pitch
    )

    # Independent snapping can round two same-column stations onto one slot;
    # the later one keeps its pre-snap Y rather than collapsing.  Stations
    # that already share a column and a Y are one track and take one slot.
    column_slots: dict[float, dict[float, float]] = {}
    column_taken: dict[float, set[float]] = {}

    for sid, is_port in candidates:
        st = graph.stations[sid]
        if sid in fan_fixed:
            continue
        target = _slot_snap(st.y, origin_r, pitch, half, tie_directions.get(sid, _UP))
        if is_port:
            if sid not in held_exits and may_write(sid):
                _set_port_y(graph, sid, target)
            continue
        column = round(st.x, 3)
        slots = column_slots.setdefault(column, {})
        taken = column_taken.setdefault(column, set())
        pre_snap = round(st.y, 3)
        if pre_snap in slots:
            target = slots[pre_snap]
        else:
            if round(target, 3) in taken:
                target = st.y
            slots[pre_snap] = target
            taken.add(round(target, 3))
        st.y = target


def _snap_candidates(
    graph: MetroGraph,
    per_section_ports: dict[str, set[str]],
    convergence_sources: dict[str, list[str]],
) -> list[tuple[str, bool]]:
    """``(station id, is_port)`` for everything the group snap moves, in snap order."""
    require_phase_field(graph, "half_grid_station_ids")
    half_grid_ids = graph.half_grid_station_ids
    require_phase_field(graph, "symfan_trunk_station_ids")
    symfan_trunk_ids = graph.symfan_trunk_station_ids
    candidates: list[tuple[str, bool]] = []
    for sec_id, port_ids in per_section_ports.items():
        section = graph.sections.get(sec_id)
        if section is None:
            continue
        vertical_flow = not lanes_run_along_y(section.direction)
        for sid in section.station_ids:
            if sid in port_ids or sid in half_grid_ids or sid in symfan_trunk_ids:
                continue
            if sid not in graph.stations or sid in convergence_sources:
                continue
            candidates.append((sid, False))
        for pid in port_ids:
            port = graph.ports.get(pid)
            if port is None or pid not in graph.stations:
                continue
            if port.side not in (PortSide.LEFT, PortSide.RIGHT):
                continue
            # A vertical-flow section's perpendicular exit ports are anchored
            # to the downstream entry-port Y by _resolve_tb_exit_y; preserve
            # that alignment rather than snapping them to the row grid.
            if vertical_flow and not port.is_entry:
                continue
            if pid in convergence_sources:
                continue
            candidates.append((pid, True))
    return candidates


def _tie_directions(
    graph: MetroGraph,
    candidate_ids: list[str],
    group_ids: set[str],
    origin: float,
    pitch: float,
) -> dict[str, int]:
    """One snap direction for each connected set of stations tied between slots.

    The grid origin is a residue of ``y % pitch``, so how a row's slots are
    numbered depends on where the row sits on the canvas; ties are therefore
    resolved from the row's relative geometry alone.  Tied stations joined by
    an edge, or sharing one hub in the same column (a fan's branches), form a
    component that moves as one, so neither a fan nor a run is split across two
    slots.  A component takes the direction that levels more of its relations
    to the group's other stations (see :func:`_tie_relations`); failing that,
    the direction its feeders sit in, then its consumers; then the direction
    whose levelled neighbours carry more of its lines (see
    :func:`_levelled_line_counts`); then the direction that carries on a level
    run reaching it from outside the snap (see :func:`_level_run_direction`);
    failing that, up.
    """
    ys = {sid: graph.stations[sid].y for sid in candidate_ids}
    tied = sorted(sid for sid, y in ys.items() if _is_slot_tie(y, origin, pitch))
    if not tied:
        return {}
    half = pitch / 2.0
    tied_set = set(tied)
    feeders: dict[str, set[str]] = {}
    consumers: dict[str, set[str]] = {}
    for edge in graph.edges:
        if edge.source in tied_set or edge.target in tied_set:
            consumers.setdefault(edge.source, set()).add(edge.target)
            feeders.setdefault(edge.target, set()).add(edge.source)
    partner_ys = {sid: graph.stations[sid].y for sid in group_ids}
    partner_ys.update(
        (sid, _slot_snap(y, origin, pitch, half)) for sid, y in ys.items()
    )

    directions: dict[str, int] = {}
    for component in _tie_components(graph, tied, feeders, consumers):
        feeder_relations = _tie_relations(component, feeders, ys, partner_ys, pitch)
        consumer_relations = _tie_relations(component, consumers, ys, partner_ys, pitch)
        line_counts = _levelled_line_counts(
            graph, component, group_ids, ys, partner_ys, pitch
        )
        direction = _component_tie_direction(
            feeder_relations,
            consumer_relations,
            half,
            line_counts,
            _level_run_direction(graph, component, group_ids, tied_set),
        )
        for sid in component:
            directions[sid] = direction
    return directions


def _tie_components(
    graph: MetroGraph,
    tied: list[str],
    feeders: dict[str, set[str]],
    consumers: dict[str, set[str]],
) -> list[list[str]]:
    """Tied stations joined by an edge or by one hub's same-column fan."""
    tied_set = set(tied)
    links: dict[str, set[str]] = {sid: set() for sid in tied}

    def link(a: str, b: str) -> None:
        links[a].add(b)
        links[b].add(a)

    for sid in tied:
        for other in consumers.get(sid, set()) & tied_set:
            link(sid, other)
    for neighbours in (feeders, consumers):
        for hub in sorted(neighbours):
            fan_ids = neighbours[hub] & tied_set
            if len(fan_ids) < 2:
                continue
            columns: dict[float, list[str]] = {}
            for sid in sorted(fan_ids):
                st = graph.stations[sid]
                if not st.is_port and not st.off_track:
                    columns.setdefault(round(st.x, 3), []).append(sid)
            for fan in columns.values():
                for sid in fan[1:]:
                    link(fan[0], sid)
    components: list[list[str]] = []
    seen: set[str] = set()
    for root in tied:
        if root in seen:
            continue
        seen.add(root)
        component, frontier = [], [root]
        while frontier:
            sid = frontier.pop()
            component.append(sid)
            for other in sorted(links[sid] - seen):
                seen.add(other)
                frontier.append(other)
        components.append(sorted(component))
    return components


def _tie_relations(
    component: list[str],
    neighbours: dict[str, set[str]],
    ys: dict[str, float],
    partner_ys: dict[str, float],
    pitch: float,
) -> list[tuple[float, float]]:
    """``(component y, partner y)`` pairs along one side of a tied component.

    Partners are the snap group's stations outside the component, keyed in
    ``partner_ys`` by the Y they hold once snapped.  A partner
    shared by several members (the hub of a tied fan) is compared with the
    members' centre; a member with several partners on this side is compared
    with their centre.  Partners more than one pitch away say nothing about
    which neighbouring slot keeps the member level, and are dropped.
    """
    members = set(component)

    def partners_of(sid: str) -> list[str]:
        return sorted(
            p
            for p in neighbours.get(sid, set())
            if p not in members and p in partner_ys
        )

    members_by_partner: dict[str, list[str]] = {}
    for sid in component:
        for partner in partners_of(sid):
            members_by_partner.setdefault(partner, []).append(sid)
    shared = {p: ms for p, ms in members_by_partner.items() if len(ms) >= 2}

    relations = [
        (_centre([ys[sid] for sid in ms]), partner_ys[p]) for p, ms in shared.items()
    ]
    for sid in component:
        own = [p for p in partners_of(sid) if p not in shared]
        if own:
            relations.append((ys[sid], _centre([partner_ys[p] for p in own])))
    return [(a, b) for a, b in relations if abs(b - a) <= pitch + _SNAP_TOLERANCE_PX]


def _centre(ys: list[float]) -> float:
    return (max(ys) + min(ys)) / 2.0


def _component_tie_direction(
    feeder_relations: list[tuple[float, float]],
    consumer_relations: list[tuple[float, float]],
    half: float,
    line_counts: dict[int, int],
    level_run: int,
) -> int:
    """The direction levelling more relations; else toward feeders, consumers.

    Failing those, the direction whose levelled neighbours carry more of the
    component's lines (``line_counts``); then the direction that carries on a
    level run from outside the snap (``level_run``); failing that, up.
    """

    def levelled(direction: int) -> int:
        return sum(
            abs(own + direction * half - partner) < _SNAP_TOLERANCE_PX
            for own, partner in feeder_relations + consumer_relations
        )

    up, down = levelled(_UP), levelled(_DOWN)
    if up != down:
        return _UP if up > down else _DOWN
    for relations in (feeder_relations, consumer_relations):
        net = sum(partner - own for own, partner in relations)
        if abs(net) > _SNAP_TOLERANCE_PX:
            return _UP if net < 0 else _DOWN
    if line_counts[_UP] != line_counts[_DOWN]:
        return _UP if line_counts[_UP] > line_counts[_DOWN] else _DOWN
    if level_run:
        return level_run
    return _UP


def _level_run_direction(
    graph: MetroGraph, component: list[str], group_ids: set[str], tied: set[str]
) -> int:
    """The snap direction that carries on a level run reaching the component.

    A route reaching a tied member level from a neighbour the snap leaves in
    place keeps that row until it turns off toward the side its far end lies
    on.  Snapping the member half a pitch the other way lets the route cross
    rows once, in the sense it already travels; snapping toward the far end
    makes it turn back within half a pitch.  A station of another row group's
    section stays; a junction stays unless the port it is derived from
    (:func:`junction_anchor_port`) is one of the group's tied stations (*tied*),
    which carries it along.  0 when no such run exists or the runs disagree.
    """
    members = set(component)
    sections = {graph.stations[sid].section_id for sid in group_ids}
    junction_ids = graph.junction_ids
    steps: tuple[dict[str, set[str]], dict[str, set[str]]] = ({}, {})
    for edge in graph.edges:
        steps[0].setdefault(edge.target, set()).add(edge.source)
        steps[1].setdefault(edge.source, set()).add(edge.target)

    def stays(p: str) -> bool:
        if p in junction_ids:
            anchor = junction_anchor_port(graph, p)
            return anchor is not None and anchor not in tied
        return graph.stations[p].section_id not in sections

    votes: set[int] = set()
    for sid in component:
        y = graph.stations[sid].y

        def level(p: str) -> bool:
            return abs(graph.stations[p].y - y) <= _SNAP_TOLERANCE_PX

        for step in steps:
            run = [
                p
                for p in step.get(sid, set())
                if p in graph.stations and level(p) and stays(p)
            ]
            seen: set[str] = set()
            while run:
                p = run.pop()
                if p in seen or p in members:
                    continue
                seen.add(p)
                for q in step.get(p, set()):
                    if q not in graph.stations:
                        continue
                    if level(q):
                        run.append(q)
                    else:
                        votes.add(_DOWN if graph.stations[q].y < y else _UP)
    return votes.pop() if len(votes) == 1 else 0


def _levelled_line_counts(
    graph: MetroGraph,
    component: list[str],
    group_ids: set[str],
    ys: dict[str, float],
    partner_ys: dict[str, float],
    pitch: float,
) -> dict[int, int]:
    """Per direction, the lines passing through the neighbours it levels with.

    A member's neighbour counts each line that reaches it from the member along
    the group's own edges, directly or via other group stations, so the station
    where a member's bundle reunites outweighs a one-line detour.
    """
    members = set(component)
    consumers_by_line: dict[tuple[str, str], set[str]] = {}
    feeders_by_line: dict[tuple[str, str], set[str]] = {}
    for edge in graph.edges:
        if edge.source in group_ids and edge.target in group_ids:
            consumers_by_line.setdefault((edge.line_id, edge.source), set()).add(
                edge.target
            )
            feeders_by_line.setdefault((edge.line_id, edge.target), set()).add(
                edge.source
            )
    line_ids = sorted({line_id for line_id, _sid in consumers_by_line})
    half = pitch / 2.0
    counts = {_UP: 0, _DOWN: 0}
    for sid in component:
        for step in (consumers_by_line, feeders_by_line):
            adjacent = {
                p for line_id in line_ids for p in step.get((line_id, sid), ())
            } - members
            for line_id in line_ids:
                for p in _line_reach(sid, line_id, step, members) & adjacent:
                    for direction in (_UP, _DOWN):
                        gap = ys[sid] + direction * half - partner_ys[p]
                        if abs(gap) < _SNAP_TOLERANCE_PX:
                            counts[direction] += 1
    return counts


def _line_reach(
    start: str,
    line_id: str,
    step: dict[tuple[str, str], set[str]],
    blocked: set[str],
) -> set[str]:
    """Stations ``line_id`` reaches from ``start`` without entering ``blocked``."""
    reached: set[str] = set()
    frontier = list(step.get((line_id, start), ()))
    while frontier:
        sid = frontier.pop()
        if sid in reached or sid in blocked:
            continue
        reached.add(sid)
        frontier.extend(step.get((line_id, sid), ()))
    return reached


def _restore_convergence_midpoints(
    graph: MetroGraph,
    convergence_sources: dict[str, list[str]],
    section_pitch: dict[str, float],
    may_write: Callable[[str], bool],
) -> None:
    """Re-centre each fan-in target *may_write* allows on its post-snap source midpoint.

    Sources an odd number of slots apart put the midpoint half a pitch off the
    section's grid; the target is then registered in ``graph.half_grid_station_ids``
    so the grid-alignment invariants read it as an intentional centreline, as
    :func:`_restore_divergence_midpoints` does for a fork hub.  A seated port
    keeps the midpoint the Stage 4.8 seat gave it and is registered the same way.
    """
    for target_id, src_ids in convergence_sources.items():
        st = graph.stations.get(target_id)
        if st is None or st.off_track:
            continue
        new_src_ys = [graph.stations[sid].y for sid in src_ids if sid in graph.stations]
        if len(set(round(y, 3) for y in new_src_ys)) < 2:
            continue
        midpoint = (max(new_src_ys) + min(new_src_ys)) / 2.0
        if may_write(target_id):
            _set_port_y(graph, target_id, midpoint)
        pitch = section_pitch.get(st.section_id or "")
        if pitch and _off_grid_line(midpoint, min(new_src_ys), pitch):
            graph.half_grid_station_ids.add(target_id)


def _restore_divergence_midpoints(
    graph: MetroGraph,
    divergence_targets: dict[str, list[str]],
    trunk_followers: dict[str, list[str]],
    may_write: Callable[[str], bool],
) -> None:
    """Re-centre each fan-out hub on its post-snap successor midpoint.

    A port moves only where *may_write* allows (the divergence-restore group
    the Stage 4.8 seat left to this stage).

    An even successor count leaves the midpoint at a genuine half-pitch
    offset from the successors' own grid; when that happens the hub is
    registered in ``graph.half_grid_station_ids`` so the grid-alignment
    invariants recognise it as intentional, the same way the 2-branch
    symmetric fan's hub already is.  An odd count lands the midpoint back
    on-grid (it coincides with the middle successor), so no registration
    is needed there.

    ``trunk_followers`` names the pass-through run that shared the hub's Y
    before the snap (see :func:`_centreline_trunk_followers`): the section's own
    LR/RL ports and the single-line trunk stations beyond them.  They move onto
    the restored centreline with the hub, so the boundary run leaves the section
    as a straight riser and the neighbouring trunk stays flat through it; when
    the centreline is half-pitch they are registered alongside the hub, since
    they ride the same off-grid track.

    Skipped when the successors' grid-snapped Ys are not distinct and evenly
    spaced - two lines sharing one row while a third sits alone on the next
    has no single well-defined half-pitch centreline, so the hub is left on
    its own grid-snapped slot, and its trunk with it.
    """
    for hub_id, tgt_ids in divergence_targets.items():
        st = graph.stations.get(hub_id)
        if st is None or st.off_track:
            continue
        tgt_ys = [graph.stations[sid].y for sid in tgt_ids if sid in graph.stations]
        new_tgt_ys = _evenly_spaced_ys(tgt_ys)
        if new_tgt_ys is None:
            continue
        local_pitch = new_tgt_ys[1] - new_tgt_ys[0]
        # The rounded Ys only classify the spread; the hub centres on the
        # stations' own Ys, as a fan-in target does, so a pitch off the
        # 0.001 px lattice leaves the two on one centreline.
        midpoint = (min(tgt_ys) + max(tgt_ys)) / 2.0
        residue = (midpoint - new_tgt_ys[0]) % local_pitch
        half_pitch = min(residue, local_pitch - residue) > 1.0
        for sid in (hub_id, *trunk_followers.get(hub_id, ())):
            if may_write(sid):
                _set_port_y(graph, sid, midpoint)
            if half_pitch:
                graph.half_grid_station_ids.add(sid)


class SeatedRowGroup(NamedTuple):
    """One snap group the Stage 4.8 seat put on its grid, and the ports it seated."""

    section_ids: tuple[str, ...]
    anchors: tuple[str, ...]
    pitch: float
    origin: float


class RowSeat(NamedTuple):
    """The Stage 4.8 seat's groups and the ports it left to Stage 6.4."""

    groups: tuple[SeatedRowGroup, ...]
    hold: frozenset[str]


def _seat_anchor_ports(graph: MetroGraph, sec_ids: list[str]) -> list[str]:
    """The LEFT/RIGHT ports of the group's horizontal-flow sections, in order."""
    ports: list[str] = []
    for sec_id in sec_ids:
        section = graph.sections.get(sec_id)
        if section is None or not lanes_run_along_y(section.direction):
            continue
        ports.extend(flow_axis_port_ids(graph, section))
    return ports


def _centreline_convergences(
    graph: MetroGraph, *, skip_rail: bool
) -> dict[str, list[str]]:
    """Every station held on a fan centreline, mapped to the stations it centres on.

    The fan-in convergences, then the entry-fan reconvergence joins, then the
    ``center_ports`` fan-in entry ports; an id keeps its first mapping.
    """

    def keep(sid: str) -> bool:
        return not (skip_rail and graph.station_is_rail(sid))

    convergences = {
        t: srcs for t, srcs in _convergence_source_ys(graph).items() if keep(t)
    }
    for join_id, src_ids in _symmetric_reconvergence_joins(graph).items():
        if keep(join_id):
            convergences.setdefault(join_id, src_ids)
    for port_id, target_ids in _entry_fan_centre_ports(graph).items():
        if keep(port_id):
            convergences.setdefault(port_id, target_ids)
    return convergences


def _divergence_restore_ports(graph: MetroGraph) -> frozenset[str]:
    """The ports of the divergence-restore group: Stage 6.4's to round.

    The group is each centred fork hub and the trunk riding its centreline
    (:func:`_divergence_restore_sets`), over every convergence the snap
    protects plus the ``center_ports`` entry-fan ports.
    """
    rail = graph.station_is_rail
    convergence_sources = _centreline_convergences(graph, skip_rail=True)
    targets, followers = _divergence_restore_sets(graph, convergence_sources)
    group = set(targets) | {f for fs in followers.values() for f in fs}
    return frozenset(p for p in group if p in graph.ports and not rail(p))


def _seat_row_anchors(
    graph: MetroGraph,
    y_spacing: float,
    carriers: Mapping[str, list[str]],
    centred: Mapping[str, tuple[float, list[str]]],
) -> RowSeat:
    """Seat every LR/RL port anchor on its snap group's grid, once (Stage 4.8).

    Each group of :func:`_snap_groups` votes its grid origin from its
    stations, leaving out planned-fan layout stations (their plan owns them)
    and the half-grid ports this seat writes; a group with no vote is left
    unrounded.  Each port anchor then takes its nearest slot, with ties broken
    as Stage 6.4 breaks them, and carries along what rides it: the carriers
    of a carrier-owned exit (*carriers*) on its old Y, and the column the
    close's centring fanned about it (*centred*).  A convergence port whose
    sources all seat in the group takes their midpoint instead, and is
    recorded half-grid when that midpoint is off the grid.

    The divergence-restore group's ports (:func:`_divergence_restore_ports`)
    are seated with their fork hub on its targets' midpoint when every target
    is an on-track station of the group, and a horizontal-flow one left over
    takes its nearest slot; the rest are returned as the hold, Stage 6.4's to
    round.  The ports the close's symmetric-fork steps place
    (:func:`symfan_close_port_ids`) are left to those steps.  Fails closed if
    one of those is also a divergence-restore port, or if leaving them out
    leaves a voted group with no anchor.
    """
    hold = _divergence_restore_ports(graph)
    left_to_symfan = symfan_close_port_ids(graph)
    if hold & left_to_symfan:
        raise PhaseInvariantError(
            "Stage 4.8 seat: divergence-restore ports "
            f"{sorted(hold & left_to_symfan)} are also placed by the close's "
            "symmetric-fork steps"
        )
    seat_convergences = _centreline_convergences(graph, skip_rail=True)
    div_targets, div_followers = _divergence_restore_sets(graph, seat_convergences)
    convergence_ports = set(_convergence_source_ys(graph)) | set(
        _entry_fan_centre_ports(graph)
    )
    planned_ids = planned_fan_layout_station_ids(graph)
    planned_centreline_ports = planned_fan_centreline_port_ids(graph)
    planned_anchor_ids = sorted(
        plan.centreline_anchor.station_id
        for plan in graph.fan_plans
        if plan.owns_geometry
        and plan.centreline_anchor is not None
        and plan.centreline_anchor.station_id in plan.layout_station_ids
    )
    seated_half_grid: set[str] = set()
    all_seated_hold: set[str] = set()
    groups: list[SeatedRowGroup] = []
    for sec_ids, pitch in _snap_groups(graph, y_spacing):
        vote = _grid_origin_vote(graph, sec_ids, pitch, planned_ids | seated_half_grid)
        if vote is None:
            continue
        origin = vote[0]
        half = pitch / 2.0
        seatable = _seat_anchor_ports(graph, sec_ids)
        candidates = [p for p in seatable if p not in left_to_symfan]

        def rides_centred_column(port_id: str) -> bool:
            unit = centred.get(graph.ports[port_id].section_id)
            return (
                unit is not None
                and abs(graph.stations[port_id].y - unit[0]) <= COORD_TOLERANCE_FINE
            )

        anchors = [
            pid
            for pid in candidates
            if (pid not in convergence_ports or rides_centred_column(pid))
            and pid not in hold
        ]
        if not anchors and len(candidates) < len(seatable):
            raise PhaseInvariantError(
                f"Stage 4.8 seat: group {sec_ids} has no anchor once the "
                "symmetric-fork steps' ports "
                f"{sorted(set(seatable) - set(candidates))} are left out"
            )
        sections = [graph.sections[s] for s in sec_ids if s in graph.sections]
        group_ids = {
            sid for sec in sections for sid in sec.station_ids if sid in graph.stations
        }
        tie_directions = _tie_directions(
            graph,
            [
                sid
                for sec in sections
                for sid in sec.station_ids
                if sid in graph.stations and not graph.stations[sid].is_port
            ]
            + anchors,
            group_ids,
            origin,
            pitch,
        )
        moved_columns: set[str] = set()
        for pid in anchors:
            y = graph.stations[pid].y
            target = _slot_snap(y, origin, pitch, half, tie_directions.get(pid, _UP))
            if target == y:
                continue
            sec_id = graph.ports[pid].section_id
            if sec_id not in moved_columns and rides_centred_column(pid):
                moved_columns.add(sec_id)
                for sid in centred[sec_id][1]:
                    graph.stations[sid].y += target - y
            _set_port_y(graph, pid, target)
            for sid in carriers.get(pid, ()):
                carrier = graph.stations.get(sid)
                if carrier is not None and abs(carrier.y - y) <= COORD_TOLERANCE_FINE:
                    carrier.y = target
        convergences = dict(_convergence_source_ys(graph))
        for pid, target_ids in _entry_fan_centre_ports(graph).items():
            convergences.setdefault(pid, target_ids)
        for pid in planned_centreline_ports:
            convergences.pop(pid, None)
        group_fan_anchors = [
            sid
            for sid in planned_anchor_ids
            if sid in group_ids and not graph.stations[sid].is_port
        ]
        for pid in candidates + group_fan_anchors:
            if pid not in convergences or pid in anchors or pid in hold:
                continue
            sources = convergences[pid]
            if not all(
                sid in group_ids
                and not graph.stations[sid].is_port
                and not graph.stations[sid].off_track
                and sid not in seated_half_grid
                for sid in sources
            ):
                continue
            for sid in sources:
                st = graph.stations[sid]
                st.y = _slot_snap(
                    st.y, origin, pitch, half, tie_directions.get(sid, _UP)
                )
            source_ys = [graph.stations[sid].y for sid in sources]
            if len({round(v, 3) for v in source_ys}) < 2:
                continue
            midpoint = (max(source_ys) + min(source_ys)) / 2.0
            _set_port_y(graph, pid, midpoint)
            if _off_grid_line(midpoint, min(source_ys), pitch):
                seated_half_grid.add(pid)
        seated_hold = _seat_divergence_restore_group(
            graph,
            hold,
            group_ids,
            (div_targets, div_followers),
            graph.half_grid_station_ids
            | graph.symfan_trunk_station_ids
            | set(seat_convergences)
            | seated_half_grid,
            (origin, pitch),
            tie_directions,
            seated_half_grid,
        )
        all_seated_hold.update(seated_hold)
        groups.append(SeatedRowGroup(tuple(sec_ids), tuple(anchors), pitch, origin))
    graph.half_grid_station_ids |= seated_half_grid
    return RowSeat(tuple(groups), frozenset(hold - all_seated_hold))


def _seat_divergence_restore_group(
    graph: MetroGraph,
    hold: frozenset[str],
    group_ids: set[str],
    restore_sets: tuple[dict[str, list[str]], dict[str, list[str]]],
    unsnapped: set[str],
    grid: tuple[float, float],
    tie_directions: Mapping[str, int],
    seated_half_grid: set[str],
) -> set[str]:
    """Seat the divergence-restore ports (*hold*) of the group (*group_ids*);
    return those seated.

    A fork hub whose targets are all on-track stations of the group snaps the
    targets not in *unsnapped* to the grid and, when they are evenly spaced,
    puts the hub and its followers on their midpoint, half-grid when that is
    off the grid.  A horizontal-flow port of *hold* left over takes its nearest
    slot.
    """
    targets, followers = restore_sets
    origin, pitch = grid
    half = pitch / 2.0
    seated: set[str] = set()
    for hub_id in sorted(targets):
        members = [hub_id, *followers.get(hub_id, ())]
        if not any(m in hold and m in group_ids for m in members):
            continue
        tgt_ids = [t for t in targets[hub_id] if t in graph.stations]
        if not all(
            t in group_ids
            and not graph.stations[t].is_port
            and not graph.stations[t].off_track
            for t in tgt_ids
        ):
            continue
        for t in tgt_ids:
            if t not in unsnapped:
                st = graph.stations[t]
                st.y = _slot_snap(st.y, origin, pitch, half, tie_directions.get(t, _UP))
        tgt_ys = [graph.stations[t].y for t in tgt_ids]
        new_tgt_ys = _evenly_spaced_ys(tgt_ys)
        if new_tgt_ys is None:
            continue
        midpoint = (min(tgt_ys) + max(tgt_ys)) / 2.0
        local_pitch = new_tgt_ys[1] - new_tgt_ys[0]
        residue = (midpoint - new_tgt_ys[0]) % local_pitch
        off = min(residue, local_pitch - residue) > 1.0
        for sid in members:
            if sid not in graph.stations or graph.station_is_rail(sid):
                continue
            _set_port_y(graph, sid, midpoint)
            if off:
                seated_half_grid.add(sid)
            if sid in hold:
                seated.add(sid)
    for pid in sorted(hold & group_ids - seated):
        if pid not in graph.ports or not lanes_run_along_y(
            graph.sections[graph.ports[pid].section_id].direction
        ):
            continue
        y = graph.stations[pid].y
        _set_port_y(
            graph, pid, _slot_snap(y, origin, pitch, half, tie_directions.get(pid, _UP))
        )
        seated.add(pid)
    return seated


def row_seat_refs(graph: MetroGraph, seat: RowSeat) -> dict[str, Any]:
    """The seat's hand-off to Stage 6.4: its ``hold`` ports and each group's ref.

    A group's ref is one of its anchors and that anchor's residue off the group
    origin: the first anchor on the group grid (residue 0), else the first on a
    half-grid centreline.  Stage 6.4 reads the origin back as the ref's Y less
    that residue, so a later whole-section move carries the origin with it.  A
    seated anchor sits on its grid or half-way between two grid lines (checked
    under ``validate``).
    """
    refs: dict[tuple[str, ...], tuple[str, float]] = {}
    for group in seat.groups:
        if not group.anchors:
            continue
        key = tuple(sorted(group.section_ids))
        residues = {
            pid: (graph.stations[pid].y - group.origin) % group.pitch
            for pid in group.anchors
        }
        on_grid = [
            p
            for p in group.anchors
            if not _off_grid_line(graph.stations[p].y, group.origin, group.pitch)
        ]
        half = [p for p in group.anchors if abs(residues[p] - group.pitch / 2.0) <= 1.0]
        if graph._validate_active and len(on_grid) + len(half) != len(group.anchors):
            from nf_metro.layout.phases.guards import PhaseInvariantError

            raise PhaseInvariantError(
                f"Stage 4.8 seat: a seated port of group {list(key)} sits on "
                "neither its grid nor a half-grid centreline"
            )
        ref = (on_grid or half or list(group.anchors))[0]
        refs[key] = (ref, 0.0 if ref in on_grid else residues[ref])
    return {"hold": seat.hold, "refs": refs}


def _snap_canvas_y_to_grid(
    graph: MetroGraph,
    y_spacing: float,
    section_y_padding: float,
) -> None:
    """Final pass: align canvas-wide so stations land on integer y_spacing.

    The user rule is that real stations sit at integer multiples of
    ``y_spacing`` from a consistent canvas origin.  Earlier phases
    (Stage 6.4 ``_snap_all_y_to_grid`` + Stage 6.4's junction repos)
    produce a per-row grid, but late helpers can still shift the whole
    canvas by a non-grid amount.  Notably ``_shift_graph_into_canvas``
    can shift by ``section_y_padding - min_bbox_y`` which is not a
    multiple of ``y_spacing`` when padding is not a multiple of the
    pitch (default 50 / 40 = half-grid drift).

    Detection: collect the residue ``station.y % y_spacing`` for every
    real (non-port, non-off-track, non-half-grid, non-convergence)
    station.  If a single residue covers
    ``>= CANVAS_GRID_SHIFT_THRESHOLD`` of the population (default 85%),
    the canvas as a whole is uniformly off-grid by that residue.
    Compute the smallest signed shift ``delta`` such that:

      * ``(residue + delta) % y_spacing == 0`` (residue returns to grid)
      * ``min(section.bbox_y) + delta >= section_y_padding`` (top
        margin preserved)

    Apply ``delta`` to every station, port, junction (via bbox + offset
    chain) and section bbox.  If the dominant residue does NOT meet
    threshold, no shift is applied: the per-section snap from Stage
    6.4 is honoured as the best-effort alignment.
    """
    if y_spacing <= 0 or not graph.sections:
        return
    require_phase_field(graph, "half_grid_station_ids")
    half_grid_ids = graph.half_grid_station_ids
    # An entry-fan reconvergence join and a center_ports fan-in entry port are
    # both held off the grid on the fan centreline; they stay out of the
    # residue vote on this second pass too, or the pass reads them as off-grid
    # and pulls them back onto a slot.
    convergence_sources = _centreline_convergences(graph, skip_rail=False)
    residues: Counter[float] = Counter()
    for st in graph.stations.values():
        if st.is_port or st.off_track:
            continue
        if st.id in half_grid_ids or st.id in convergence_sources:
            continue
        residues[round(st.y % y_spacing, 3)] += 1
    total = sum(residues.values())
    if total == 0:
        return
    mode_residue, mode_count = residues.most_common(1)[0]
    if mode_count / total < CANVAS_GRID_SHIFT_THRESHOLD:
        return
    if abs(mode_residue) < 1e-3 or abs(mode_residue - y_spacing) < 1e-3:
        return  # already on grid

    # Two candidate shifts: down by `-mode_residue`, or up by
    # `y_spacing - mode_residue`.  Prefer the one that preserves the
    # top margin; among equal choices prefer the smaller absolute shift.
    shift_down = -mode_residue
    shift_up = y_spacing - mode_residue
    candidates: list[float] = []
    if _canvas_top_preserved(graph, section_y_padding, shift_down):
        candidates.append(shift_down)
    if _canvas_top_preserved(graph, section_y_padding, shift_up):
        candidates.append(shift_up)
    if not candidates:
        # Neither preserves the margin; pick the up-shift since
        # shifting down would clip the canvas.
        candidates.append(shift_up)
    shift = min(candidates, key=abs)
    if abs(shift) < 1e-6:
        return
    translate_graph(graph, 0.0, shift)


def snap_entry_fork_branches(
    graph: MetroGraph, seat: RowSeat, section_y_padding: float
) -> None:
    """Put each symmetric two-way entry fork's branches on its seated group's grid.

    Under ``diamond_style: symmetric``, a reconverging two-way fork off a
    horizontal-flow section's LEFT/RIGHT entry port either fans its branches
    whole slots apart, symmetric about that port when the seat placed the port
    (a group anchor), or else snaps each branch to the group grid.  A fork
    fanned about its seated port can lift its upper branch into the box's top
    padding band, so the box top grows to keep that band in the same write and
    the row stacking spaces the row for it.

    Two successors where one reaches the other inside the section are one
    chain that a line skips into, not a fork, and keep their rows.

    A vertical-flow section has no such fork: its LEFT/RIGHT ports are side
    entries derived from their feeders (:func:`derive_side_entry_ports`), and
    its forks fan across x, which no row grid governs.
    """
    if graph.diamond_style != "symmetric":
        return
    planned_ports = planned_fan_port_ids(graph)
    for group in seat.groups:
        for sec_id in group.section_ids:
            section = graph.sections.get(sec_id)
            if section is None or not lanes_run_along_y(section.direction):
                continue
            for pid in section.entry_ports:
                port = graph.ports.get(pid)
                if (
                    pid in planned_ports
                    or port is None
                    or port.side not in (PortSide.LEFT, PortSide.RIGHT)
                ):
                    continue
                branches = _in_section_ontrack_successors(graph, section, pid)
                if (
                    len(branches) != 2
                    or len({round(graph.stations[b].y, 1) for b in branches}) != 2
                    or not _branches_reconverge(graph, section, *branches)
                    or branches[1] in _reachable_in_section(graph, section, branches[0])
                    or branches[0] in _reachable_in_section(graph, section, branches[1])
                    or graph.half_grid_station_ids & set(branches)
                ):
                    continue
                if pid in group.anchors:
                    _fan_about_seated_port(
                        graph, section, pid, branches, group.pitch, section_y_padding
                    )
                    continue
                for b in branches:
                    st = graph.stations[b]
                    st.y = _slot_snap(
                        st.y, group.origin, group.pitch, group.pitch / 2.0
                    )


def _fan_about_seated_port(
    graph: MetroGraph,
    section: Section,
    port_id: str,
    branches: list[str],
    pitch: float,
    section_y_padding: float,
) -> None:
    """Fan *branches* whole slots apart about *port_id*, keeping the top band."""
    lo, hi = sorted(branches, key=lambda b: graph.stations[b].y)
    slots = max(1, round((graph.stations[hi].y - graph.stations[lo].y) / pitch))
    half = slots * pitch / 2.0
    graph.stations[lo].y = graph.stations[port_id].y - half
    graph.stations[hi].y = graph.stations[port_id].y + half
    if slots % 2:
        graph.half_grid_station_ids.update((lo, hi))
    grow_section_bbox_min_edge(
        graph, section, "y", graph.stations[lo].y - section_y_padding
    )
