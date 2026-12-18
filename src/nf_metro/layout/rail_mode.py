"""Opt-in "rail mode" layout (the nf-core/sarek subway idiom).

In normal layout a station shared by several metro lines is a single point
and the lines converge (bundle) to that one Y.  Rail mode instead lays each
line out as a fixed, evenly-spaced horizontal *rail* across the section and
renders a station several lines *pass through* as the classic metro
*interchange*: a circle on each rail the station uses, joined by a straight
connector segment.  Co-travelling lines stay on their own rails rather than
bundling to one Y; they converge only at a genuine fan-in/out to a single
node (e.g. a file terminus all lines reach), eased in with 45-degree
diagonals.

This module is the one owner of a rail section's interior.  Whole-graph rail
mode (``compute_rail_layout``) lays every section here instead of running the
numbered section pipeline.  In a mixed map each rail section is laid once at
Stage 1.1 (``lay_section_rails``), so the section pipeline sizes the grid from
its rail box and never computes a normal interior for it, and its ports are
seated at Stage 3.1 (``position_rail_section_ports``); later stages move the
panel only rigidly with its box, which ``_guard_rail_interior_as_laid`` holds
against the recorded lay (``RailLay``).

Scope (MVP): LR sections.  Each section's lines get rails centred about the
section trunk Y; stations are placed one per column in declaration-priority
topological order (X) and anchored to span their lines' rail range (Y).
Sections are stacked vertically in grid-row
order.  Ports/junctions are positioned at their connecting rail Y so that the
dedicated rail-mode router (see ``routing/rail.py``) can draw straight rails.
"""

from __future__ import annotations

import math

__all__ = [
    "RailLay",
    "compute_rail_layout",
    "lay_section_rails",
    "measure_rail_lay",
    "place_laid_rails",
    "position_rail_section_ports",
    "rail_lay_drift",
    "rail_section_members",
]

from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from nf_metro.layout.constants import (
    COORD_TOLERANCE_FINE,
    LABEL_BBOX_MARGIN,
    OFFTRACK_TERMINUS_NUB_CLEARANCE,
    RAIL_ABOVE_LABEL_TOP_PAD,
    SECTION_HEADER_PROTRUSION,
    SECTION_Y_GAP,
    X_OFFSET,
    X_SPACING,
    Y_OFFSET,
    graph_offset_step,
)
from nf_metro.layout.geometry import section_bbox_span, shift_section_rails
from nf_metro.layout.pass_metrics import (
    active_metrics,
    inter_row_edge_clearance,
    inter_row_header_clearance,
    min_straight_edge,
)
from nf_metro.layout.phases.canvas import assign_section_badge_numbers
from nf_metro.parser.model import MetroGraph, PortSide, Section, Station
from nf_metro.text_metrics import TextRole

_Measure = tuple[float | None, ...]


@dataclass(frozen=True)
class RailLay:
    """One rail section's interior, measured from its box's top-left corner.

    ``stations`` maps each real station to ``(x, y, rail_top_y, rail_bottom_y,
    *rail_used_ys)``.  ``ports`` stays empty until the rail owner seats the
    section's boundary ports.
    """

    size: tuple[float, float]
    stations: Mapping[str, _Measure]
    rails: Mapping[str, float]
    ports: Mapping[str, tuple[float, float]] = field(default_factory=dict)


def _measure_ports(
    section: Section, ports: Mapping[str, Station]
) -> dict[str, tuple[float, float]]:
    return {
        pid: (st.x - section.bbox_x, st.y - section.bbox_y) for pid, st in ports.items()
    }


def measure_rail_lay(
    section: Section,
    stations: Mapping[str, Station],
    rails: Mapping[str, float],
    ports: Mapping[str, Station],
) -> RailLay:
    """Measure *section*'s rail interior relative to its box."""
    bx, by = section.bbox_x, section.bbox_y

    def rel(y: float | None) -> float | None:
        return None if y is None else y - by

    return RailLay(
        size=(section.bbox_w, section.bbox_h),
        stations={
            sid: (
                st.x - bx,
                st.y - by,
                rel(st.rail_top_y),
                rel(st.rail_bottom_y),
                *(y - by for y in st.rail_used_ys),
            )
            for sid, st in stations.items()
        },
        rails={lid: y - by for lid, y in rails.items()},
        ports=_measure_ports(section, ports),
    )


def rail_section_members(
    graph: MetroGraph, section: Section
) -> tuple[dict[str, Station], dict[str, Station]]:
    """*section*'s real stations and its boundary ports, from the graph."""
    stations: dict[str, Station] = {}
    ports: dict[str, Station] = {}
    for sid in (*section.station_ids, *sorted(section.port_ids)):
        st = graph.stations.get(sid)
        if st is None:
            continue
        if sid in graph.ports:
            ports[sid] = st
        elif not st.is_port:
            stations[sid] = st
    return stations, ports


def rail_lay_drift(laid: RailLay, now: RailLay) -> list[str]:
    """Where *now* departs from *laid*, one line per departure."""

    def same(a: _Measure, b: _Measure) -> bool:
        return len(a) == len(b) and all(
            (u is None and v is None)
            or (u is not None and v is not None and abs(u - v) <= COORD_TOLERANCE_FINE)
            for u, v in zip(a, b)
        )

    out: list[str] = []
    if not same(laid.size, now.size):
        out.append(f"box size {laid.size} -> {now.size}")
    groups: list[tuple[str, Mapping[str, _Measure], Mapping[str, _Measure]]] = [
        ("station", laid.stations, now.stations),
        (
            "rail",
            {k: (v,) for k, v in laid.rails.items()},
            {k: (v,) for k, v in now.rails.items()},
        ),
    ]
    if laid.ports:
        groups.append(("port", laid.ports, now.ports))
    for kind, before, after in groups:
        for key in sorted(set(before) | set(after)):
            a, b = before.get(key), after.get(key)
            if a is None or b is None or not same(a, b):
                out.append(f"{kind} {key!r} {a} -> {b}")
    return out


def _terminus_stubs() -> float:
    """Straight runs a blank terminus's fan-out/fan-in needs besides its diagonal.

    The 45-degree diagonal eases between the convergence point and the rails
    without compressing given a flat lead plus a straight stub each side.  With
    the diagonal they are reserved as the gap between a fanning terminus and
    its neighbour column, so the S-curves keep their shape no matter how tight
    the shared (diagonal-label) column pitch is.
    """
    return 3.0 * min_straight_edge()


def _section_lines_in_order(graph: MetroGraph, section: Section) -> list[str]:
    """Lines present in *section*, ordered by line-definition priority.

    A line is "present" if any of the section's stations carry it.  Ports
    and junctions don't define which lines belong to the section's rail
    set on their own, so they're excluded here.
    """
    present: set[str] = set()
    for sid in section.station_ids:
        st = graph.stations.get(sid)
        if st is None or st.is_port:
            continue
        present.update(graph.station_lines(sid))
    return [lid for lid in graph.lines if lid in present]


def compute_rail_layout(
    graph: MetroGraph,
    *,
    x_spacing: float = X_SPACING,
    y_spacing: float,
    x_offset: float = X_OFFSET,
    y_offset: float = Y_OFFSET,
    section_x_padding: float | None = None,
    section_y_padding: float | None = None,
    section_y_gap: float = SECTION_Y_GAP,
) -> None:
    """Lay the whole graph out in rail mode.

    Writes ``x``/``y`` onto every station, ``rail_top_y``/``rail_bottom_y``
    onto multi-line stations, port/junction Ys onto their connecting rail,
    and section bboxes.  Sections stack top-to-bottom in grid-row order
    (then by grid column and declaration order). Badges are allocated in
    that same order, with authored overrides reserved.
    """
    if section_x_padding is None:
        section_x_padding = active_metrics().section_x_padding
    if section_y_padding is None:
        section_y_padding = active_metrics().section_y_padding
    declaration_index = {sid: i for i, sid in enumerate(graph.sections)}
    sections = sorted(
        graph.sections.values(),
        key=lambda s: (
            s.grid_row if s.grid_row >= 0 else 0,
            s.grid_col if s.grid_col >= 0 else 0,
            declaration_index[s.id],
        ),
    )
    assign_section_badge_numbers(sections)
    ordered = [s for s in sections if not s.is_implicit or s.station_ids]

    # Per-section rail Y maps, keyed by section id then line id.
    rail_y: dict[str, dict[str, float]] = {}

    cursor_top = y_offset
    for idx, section in enumerate(ordered):
        bottom = _layout_section_rails(
            graph,
            section,
            rail_y,
            placed=graph.stations,
            x_spacing=x_spacing,
            x_offset=x_offset,
            section_top=cursor_top,
            section_x_padding=section_x_padding,
            section_y_padding=section_y_padding,
            y_spacing=y_spacing,
        )
        # A multi-line inter-section connector wraps its cross leg through the
        # gap below this section; widen the gap so the whole bundle clears both
        # box edges (the default rail gap is tighter than the connector needs).
        gap = section_y_gap
        if idx + 1 < len(ordered):
            gap = max(gap, _connector_gap(graph, rail_y, section, ordered[idx + 1]))
        cursor_top = bottom + gap

    # Stash the per-section rail map so the dedicated router can resolve a
    # port's Y to its line's rail (rather than the port's stored average Y),
    # keeping inter-section legs on the right rail per line.
    graph._rail_y = rail_y

    _position_ports_and_junctions(graph, rail_y)


def _connector_gap(
    graph: MetroGraph,
    rail_y: dict[str, dict[str, float]],
    upper: Section,
    lower: Section,
) -> float:
    """Section gap below *upper* needed to seat a multi-line connector bundle.

    A whole-graph rail connector from *upper* to *lower* wraps its cross leg
    through the gap between them, spread vertically over the connector's rails.
    The band must fit that spread between ``inter_row_edge_clearance()`` below the
    upper box and ``inter_row_header_clearance()`` above the lower box's header
    badge.  Returns the gap that satisfies this, or ``0`` when fewer than two
    lines connect the two sections (a single track needs no extra room).
    """
    per_line = rail_y.get(upper.id, {})
    ys: list[float] = []
    for e in graph.edges:
        sp = graph.ports.get(e.source)
        tp = graph.ports.get(e.target)
        if sp is None or tp is None:
            continue
        if sp.section_id != upper.id or tp.section_id != lower.id:
            continue
        y = per_line.get(e.line_id)
        if y is not None:
            ys.append(y)
    if len(ys) < 2:
        return 0.0
    spread = max(ys) - min(ys)
    band = inter_row_edge_clearance() + spread + inter_row_header_clearance()
    return band - SECTION_HEADER_PROTRUSION


def _fit_box_to_label_extent(
    graph: MetroGraph, section: Section, sub: MetroGraph
) -> None:
    """Widen the rail panel's box to the centred labels of the stations it lays.

    Angled labels are left out: the lay fits its box to them
    (:func:`_fit_box_to_tilted_labels`).
    """
    from nf_metro.layout.window_plan import grow_box_to_extent, half_reach

    if graph.label_angle:
        return
    reach = [
        (st.x, half_reach(st.label))
        for st in sub.stations.values()
        if st.section_id == section.id
        and not st.is_port
        and not st.is_hidden
        and st.label.strip()
    ]
    if reach:
        grow_box_to_extent(
            section, min(x - k for x, k in reach), max(x + k for x, k in reach)
        )


def lay_section_rails(
    graph: MetroGraph,
    section: Section,
    *,
    x_spacing: float = X_SPACING,
    y_spacing: float,
    section_x_padding: float,
    section_y_padding: float,
) -> MetroGraph:
    """Lay one rail section of a mixed map as parallel rails (Stage 1.1).

    The rail owner lays the panel once, in section-local coordinates: the
    first column on the local origin and the box top one padding above the
    content, as a normal section's first station and box sit.  The returned
    section subgraph carries the laid stations, rail spans and rails
    (``sub._rail_y``), so section placement sizes the grid from the rail box
    and Stage 2.1 globalises the panel like any section; the graph's own
    stations and rail map are left untouched until then.  The lay is recorded
    in ``graph._rail_lay`` for the rail-interior guard.
    """
    from nf_metro.layout.phases._common import _build_section_subgraph

    sub = _build_section_subgraph(graph, section)
    _layout_section_rails(
        graph,
        section,
        sub._rail_y,
        placed=sub.stations,
        x_spacing=x_spacing,
        x_offset=0.0,
        section_top=-section_y_padding - SECTION_HEADER_PROTRUSION,
        section_x_padding=section_x_padding,
        section_y_padding=section_y_padding,
        y_spacing=y_spacing,
        first_column_x=0.0,
    )
    _fit_box_to_label_extent(graph, section, sub)
    graph._rail_lay[section.id] = measure_rail_lay(
        section, sub.stations, sub._rail_y[section.id], {}
    )
    return sub


def place_laid_rails(
    graph: MetroGraph, section: Section, sub: MetroGraph, dy: float
) -> None:
    """Carry a laid rail panel's spans and rails from its subgraph onto the
    graph at Stage 2.1, translated by the section's global offset *dy*."""
    for sid, local in sub.stations.items():
        st = graph.stations[sid]
        st.rail_used_ys = list(local.rail_used_ys)
        st.rail_top_y = local.rail_top_y
        st.rail_bottom_y = local.rail_bottom_y
    graph._rail_y[section.id] = dict(sub._rail_y[section.id])
    shift_section_rails(graph, section, dy)


def position_rail_section_ports(graph: MetroGraph, section: Section) -> None:
    """Seat one rail section's boundary ports on their lines' rails (Stage 3.1).

    A LEFT/RIGHT port sits on its box edge at the mean of its lines' rails;
    the seated ports join the section's rail lay.  Rails run left to right,
    so a TOP/BOTTOM port has no rail edge to sit on and is refused.
    """
    per_line = graph._rail_y[section.id]
    for port_id in sorted(section.port_ids):
        port = graph.ports.get(port_id)
        st = graph.stations.get(port_id)
        if port is None or st is None:
            continue
        if port.side is PortSide.LEFT:
            st.x = section.bbox_x
        elif port.side is PortSide.RIGHT:
            st.x = section.bbox_x + section.bbox_w
        else:
            raise ValueError(
                f"rail-mode section {section.id!r} has a {port.side.value} port "
                f"{port_id!r}; rails run left to right, so a rail section's "
                "connections enter and leave through its left and right sides."
            )
        lines = graph.station_lines_ordered(port_id)
        ys = [per_line[lid] for lid in lines if lid in per_line]
        if ys:
            st.y = sum(ys) / len(ys)
        port.x = st.x
        port.y = st.y
    ports = rail_section_members(graph, section)[1]
    graph._rail_lay[section.id] = replace(
        graph._rail_lay[section.id], ports=_measure_ports(section, ports)
    )


def _layout_section_rails(
    graph: MetroGraph,
    section: Section,
    rail_y: dict[str, dict[str, float]],
    *,
    placed: Mapping[str, Station],
    x_spacing: float,
    x_offset: float,
    section_top: float,
    section_x_padding: float,
    section_y_padding: float,
    y_spacing: float,
    first_column_x: float | None = None,
) -> float:
    """Lay out one section's rails and stations; return its bbox bottom Y.

    Station attributes and topology are read from *graph*; the laid
    coordinates and rail spans are written onto *placed*'s stations.  With
    *first_column_x* the box left follows from the first column instead of
    *x_offset*.
    """
    lines = _section_lines_in_order(graph, section)
    # Lines sharing a legend_combo collapse onto a single rail slot (a tight
    # bundle), so the slot count - not the line count - drives rail spacing and
    # the bbox height.  With no combos there is one slot per line.
    slot_offset, _n_slots = _rail_slot_offsets(graph, lines, y_spacing)

    # The section-number badge renders just above the bbox top edge (outside
    # the box), so the box itself hugs content: the top rail sits exactly
    # section_y_padding below the bbox top.  A header band above the box is
    # reserved by advancing section_top by SECTION_HEADER_PROTRUSION before
    # this section's bbox begins.
    box_top = section_top + SECTION_HEADER_PROTRUSION
    rails_top = box_top + section_y_padding
    per_line_y = {lid: rails_top + slot_offset[lid] for lid in lines}
    rail_y[section.id] = per_line_y

    # Longest-path layer over this section's internal stations, used below for
    # head/tail terminus depth checks (column X is assigned separately).
    import networkx as nx

    from nf_metro.layout.layers import assign_layers, build_station_digraph
    from nf_metro.layout.phases._common import _build_section_subgraph

    section_dag = _build_section_subgraph(graph, section)
    layers = assign_layers(section_dag)

    # Place real stations.
    real_ids = [
        sid
        for sid in section.station_ids
        if (st := graph.stations.get(sid)) is not None and not st.is_port
    ]

    # Widen the column step so a column's widest label fits between its
    # neighbours without wrapping.  Labels sit above/below the rails centred
    # on the station X, so a column needs roughly half the widest label of it
    # and of each neighbour to clear; using the per-column widest label as the
    # step keeps the rails evenly spaced while giving long names room.
    x_spacing = _label_aware_x_spacing(graph, real_ids, x_spacing)
    # Off-track input stations sit ABOVE the top rail and feed in with an
    # S-curve (see routing/rail.py), so reserve a band above the rails for
    # them.  rails_top is shifted down by that band; the off-track band Y is
    # computed from the original box-content top.
    off_track_ids = [sid for sid in real_ids if graph.stations[sid].off_track]
    off_track_band = y_spacing if off_track_ids else 0.0
    rails_top += off_track_band
    if off_track_band:
        per_line_y = {lid: rails_top + slot_offset[lid] for lid in lines}
        rail_y[section.id] = per_line_y
    off_track_y = box_top + section_y_padding

    # Top-rail station labels hang ABOVE the top rail (see labels._rail_label_side),
    # so reserve a band for them between the box top and the top rail.  Pushing
    # the rails down by the band keeps the labels inside the box -- the box top
    # (and thus the gap to the section above) stays put, instead of place_labels
    # growing the box upward at render time and overlapping the section above.
    above_ids = _rail_above_label_stations(graph, real_ids, per_line_y)
    above_band = _rail_label_band(graph, above_ids)
    # The angled band only reaches the box top with a thin label corner, so the
    # box hugs it with RAIL_ABOVE_LABEL_TOP_PAD rather than the full content
    # padding.  Off-track inputs anchor their own band to box_top +
    # section_y_padding, so leave the larger pad when they are present.
    if above_band and not off_track_ids:
        rails_top -= max(0.0, section_y_padding - RAIL_ABOVE_LABEL_TOP_PAD)
    rails_top += above_band
    if above_band:
        per_line_y = {lid: rails_top + slot_offset[lid] for lid in lines}
        rail_y[section.id] = per_line_y

    # Rails place one distinct station per column.  Order the columns by a
    # topological sort that breaks ties on declaration order, so the columns
    # follow the order stations are authored in (the intended reading) while
    # always respecting edge direction; each on-rail station gets its own column
    # and no two distinct stations share an X.
    decl_index = {sid: i for i, sid in enumerate(section.station_ids)}
    real_set = set(real_ids)
    dag = build_station_digraph(section_dag)
    topo = nx.lexicographical_topological_sort(dag, key=lambda n: decl_index.get(n, 0))
    on_rail_ids = [
        sid for sid in topo if sid in real_set and not graph.stations[sid].off_track
    ]
    seen = set(on_rail_ids)
    on_rail_ids += [
        sid for sid in real_ids if sid not in seen and not graph.stations[sid].off_track
    ]
    cols: dict[str, int] = {sid: i for i, sid in enumerate(on_rail_ids)}
    max_col = len(on_rail_ids) - 1 if on_rail_ids else 0

    # A blank terminus that fans across rails needs its own horizontal room so
    # the fan S-curves keep their shape regardless of the shared column pitch.
    # Reserve it as extra gap AFTER the first column (a head/source terminus)
    # and BEFORE the last column (a tail/sink terminus); the gap is the larger
    # of the column pitch and the fan room, so it never shrinks the fan.
    max_layer = max((layers.get(sid, 0) for sid in real_ids), default=0)

    def _fans(sid: str) -> bool:
        st = graph.stations.get(sid)
        if st is None or st.is_port or st.off_track:
            return False
        if not (st.is_blank_terminus):
            return False
        lns = graph.station_lines_ordered(sid)
        return len({per_line_y[lid] for lid in lns if lid in per_line_y}) > 1

    head_fan = any(_fans(sid) for sid in real_ids if layers.get(sid, 0) == 0)
    tail_fan = any(_fans(sid) for sid in real_ids if layers.get(sid, 0) == max_layer)
    fan_room = active_metrics().diagonal_run + _terminus_stubs()
    head_extra = max(0.0, fan_room - x_spacing) if head_fan else 0.0
    tail_extra = max(0.0, fan_room - x_spacing) if tail_fan else 0.0

    # A sink terminus marches its file icons rightward from the last column.
    # The normal-section layout reserves room for them via
    # _adjust_terminus_icon_clearance; the rail pipeline otherwise leaves only
    # the standard padding, so a multi-icon terminus would clamp its icons on
    # top of one another at the section's right edge.  Reserve the icon
    # clearance beyond the standard padding (right side only, without shifting
    # the terminus itself).
    from nf_metro.layout.phases.single_section import (
        _stacked_page_excess,
        _terminus_icon_clearance,
        terminus_icon_flow_reach,
    )
    from nf_metro.render.constants import ICON_BBOX_MARGIN

    tail_icon_extra = 0.0
    for sid in real_ids:
        st = graph.stations.get(sid)
        if (
            st is None
            or st.is_port
            or st.off_track
            or len(st.terminus_labels) <= 1
            or layers.get(sid, 0) != max_layer
            or graph.edges_from(sid)  # sink only: its icons extend rightward
        ):
            continue
        need = _terminus_icon_clearance(
            len(st.terminus_labels), st.terminus_names or None
        ) + _stacked_page_excess(st)
        tail_icon_extra = max(tail_icon_extra, need - section_x_padding)
    tail_icon_extra = max(0.0, tail_icon_extra)

    # A source terminus in the first column mirrors that, marching its icons
    # *leftward* out of the box.  The reach is the drawn one plus the clamp
    # margin the renderer keeps, since the padding already carries the visual
    # breathing room; every term scales with font_scale, so this only tops the
    # padding up once an enlarged icon outgrows it.
    head_icon_extra = 0.0
    for sid in real_ids:
        st = graph.stations.get(sid)
        if (
            st is None
            or st.is_port
            or st.off_track
            or not st.terminus_labels
            or layers.get(sid, 0) != 0
            or graph.edges_to(sid)  # source only: its icons extend leftward
        ):
            continue
        need = terminus_icon_flow_reach(st) + ICON_BBOX_MARGIN
        head_icon_extra = max(head_icon_extra, need - section_x_padding)
    head_icon_extra = max(0.0, head_icon_extra)

    # An off-track input parks above the rails half a column before its
    # consumer's, so the router draws a short, clean S-curve down into the
    # rail rather than a long diagonal traverse from the section head.
    consumer_col = {
        sid: min(
            (cols[e.target] for e in graph.edges_from(sid) if e.target in cols),
            default=max_col + 1,
        )
        for sid in real_ids
        if graph.stations[sid].off_track
    }
    station_col: dict[str, float] = {
        sid: max(0.0, consumer_col[sid] - 0.5) if sid in consumer_col else cols[sid]
        for sid in real_ids
    }

    for sid in real_ids:
        src = graph.stations[sid]
        st = placed[sid]

        if src.off_track:
            st.layer = consumer_col[sid]
            st.y = off_track_y + (
                OFFTRACK_TERMINUS_NUB_CLEARANCE if src.is_captioned_terminus else 0.0
            )
            st.track = 0.0
            st.rail_used_ys = []
            st.rail_top_y = None
            st.rail_bottom_y = None
            continue

        st.layer = cols[sid]
        st_lines = graph.station_lines_ordered(sid)
        ys = [per_line_y[lid] for lid in st_lines if lid in per_line_y]
        if not ys:
            # A station with no recognised line (shouldn't happen post-parse);
            # park it on the first rail.
            ys = [rails_top]
        top_y = min(ys)
        bot_y = max(ys)
        st.y = (top_y + bot_y) / 2
        st.track = 0.0
        # A blank terminus (file/dir/report icon) converges its lines to a tight
        # BUNDLE -- parallel lines a small offset apart, not all merged onto one
        # Y -- so the fan to the rails leaves/enters a bundle (several distinct
        # line widths) rather than a single line.  The slots are ordered by each
        # line's rail Y so the fan never crosses; the terminus bar caps the
        # bundle.  A single-line terminus stays a point.
        is_blank_terminus = src.is_blank_terminus
        if is_blank_terminus:
            n = len(ys)
            if n > 1:
                rank = {
                    i: r for r, i in enumerate(sorted(range(n), key=lambda i: ys[i]))
                }
                offset_step = graph_offset_step(graph)
                slots = [
                    st.y + (rank[i] - (n - 1) / 2.0) * offset_step for i in range(n)
                ]
                st.rail_used_ys = slots
                st.rail_top_y = min(slots)
                st.rail_bottom_y = max(slots)
            else:
                st.rail_used_ys = [st.y]
                st.rail_top_y = None
                st.rail_bottom_y = None
        else:
            # Record the rails this station actually uses (in line order) so
            # the renderer can draw a knob on each; rails that merely pass
            # behind the pill get no knob.
            st.rail_used_ys = list(ys)
            if len(set(ys)) > 1:
                st.rail_top_y = top_y
                st.rail_bottom_y = bot_y
            else:
                st.rail_top_y = None
                st.rail_bottom_y = None

    # A tilted label above the rails reads up and back from its station; the
    # box opens head room for the one reaching furthest back, as it does for a
    # head terminus's icons, before any column takes its x.
    head_label_extra = 0.0
    if graph.label_angle:
        from nf_metro.layout.labels import rail_tilted_label_boxes

        label_boxes = rail_tilted_label_boxes(graph, section, placed, per_line_y)
        head_label_extra = max(
            [0.0]
            + [
                LABEL_BBOX_MARGIN
                - (box[0] - placed[sid].x)
                - (
                    section_x_padding
                    + head_icon_extra
                    + station_col[sid] * x_spacing
                    + (head_extra if station_col[sid] >= 1 else 0.0)
                    + (tail_extra if station_col[sid] == max_col else 0.0)
                )
                for sid, box in label_boxes
            ]
        )
    if first_column_x is not None:
        x_offset = (
            first_column_x - section_x_padding - head_icon_extra - head_label_extra
        )

    def _col_x(col: float) -> float:
        x = (
            x_offset
            + section_x_padding
            + head_icon_extra
            + head_label_extra
            + col * x_spacing
        )
        if col >= 1:
            x += head_extra
        if col == max_col:
            x += tail_extra
        return x

    for sid in real_ids:
        placed[sid].x = _col_x(station_col[sid])

    # Section bbox: span columns and rails with symmetric padding.  rails_top
    # already includes the off-track band, so the box top stays at box_top and
    # the box height covers padding + band + rails + padding.  The terminus fan
    # room widens the column span, so include it.
    bbox_x = x_offset
    bbox_w = (
        section_x_padding * 2
        + max_col * x_spacing
        + head_extra
        + head_icon_extra
        + tail_extra
        + tail_icon_extra
        + head_label_extra
    )
    # The lowest rail Y is the largest per-line offset below rails_top (which
    # is a bundle sub-rail when the bottom slot is a combo), not simply the
    # last slot centre.
    rails_bottom = rails_top + (max(slot_offset.values()) if slot_offset else 0.0)
    bbox_y = box_top
    # Below-rail station labels hang under the bottom rail; the bbox must
    # contain them so a section stacked below this one clears them (the
    # stacking gap is measured bbox-to-bbox).  Reserve max(section_y_padding,
    # below-rail label band) so the box always wraps its labels.  With the
    # default 50px padding this is a no-op for short/level labels, but it grows
    # the box for a long or steeply-angled label whose footprint exceeds the
    # padding.
    below_ids = [sid for sid in real_ids if sid not in above_ids]
    bottom_pad = max(section_y_padding, _rail_label_band(graph, below_ids))
    bbox_h = (rails_bottom - box_top) + bottom_pad
    section.bbox_x = bbox_x
    section.bbox_y = bbox_y
    section.bbox_w = bbox_w
    section.bbox_h = bbox_h
    if graph.label_angle:
        _fit_box_to_tilted_labels(graph, section, placed, per_line_y)
    else:
        _fit_box_to_level_label_bands(graph, section, placed, per_line_y, below_ids)
    if section.direction != "LR":
        if graph.layout_provenance.author_owns_direction(section.id):
            raise ValueError(
                f"rail-mode section {section.id!r} declares direction "
                f"{section.direction!r}; rail mode lays rails left-to-right only. "
                "Drop the %%metro direction: directive or the rail idiom."
            )
        raise ValueError(
            f"rail-mode section {section.id!r} reached the rail lay with "
            f"direction {section.direction!r}; the grid stage locks a rail "
            "section to left-to-right."
        )

    return section_bbox_span(section, "y")[1]


def _fit_box_to_level_label_bands(
    graph: MetroGraph,
    section: Section,
    placed: Mapping[str, Station],
    rails: Mapping[str, float],
    below_ids: list[str],
) -> None:
    """Grow the laid panel's box down to its below group bands
    (:func:`~nf_metro.layout.labels.below_group_band_edge`) hung off its level
    labels, each hanging :func:`_rail_label_hang` under the bottom rail."""
    from nf_metro.layout.labels import below_group_band_edge

    bottom = max(rails.values(), default=0.0)
    spans = {
        sid: (bottom + hang[0], bottom + hang[0] + hang[1])
        for sid in below_ids
        if (st := placed[sid]).label.strip()
        and (hang := _rail_label_hang(graph, st)) is not None
    }
    band = below_group_band_edge(graph, section, spans, {}, placed)
    if band is not None and band > section.bbox_y + section.bbox_h:
        section.bbox_h = band - section.bbox_y


def _fit_box_to_tilted_labels(
    graph: MetroGraph,
    section: Section,
    placed: Mapping[str, Station],
    rails: Mapping[str, float],
) -> None:
    """Widen the laid panel's box right and down to the boxes its tilted
    labels draw in (:func:`~nf_metro.layout.labels.rail_tilted_label_boxes`),
    each with its box margin, and down to its below group bands
    (:func:`~nf_metro.layout.labels.below_group_band_edge`) hung off them."""
    from nf_metro.layout.labels import below_group_band_edge, rail_tilted_label_boxes
    from nf_metro.layout.window_plan import grow_box_to_extent

    boxes = dict(rail_tilted_label_boxes(graph, section, placed, rails))
    if not boxes:
        return
    grow_box_to_extent(
        section,
        section.bbox_x,
        max(box[2] for box in boxes.values()) + LABEL_BBOX_MARGIN,
    )
    spans = {sid: (box[1], box[3]) for sid, box in boxes.items()}
    band = below_group_band_edge(graph, section, spans, {}, placed)
    low = max(
        max(box[3] for box in boxes.values()) + LABEL_BBOX_MARGIN,
        -math.inf if band is None else band,
    )
    if low > section.bbox_y + section.bbox_h:
        section.bbox_h = low - section.bbox_y


def _rail_label_band(
    graph: MetroGraph,
    ids: list[str] | set[str],
) -> float:
    """Vertical room a set of rail-station labels need clear of their rail.

    A level rail label is offset ``LABEL_OFFSET`` from the rail then occupies
    its own text footprint.  A tilted label hangs the panel clearance outside
    the station's marker (:func:`~nf_metro.layout.labels.hug_rail_panel`) and
    occupies ``height*cos(angle) + width*sin(angle)``, its width the extent it
    draws at.  Returns the worst such band over the given stations (0 if
    none), so the caller can reserve enough room above the top rail (for
    above-labels) or below the bottom rail (for below-labels) that the section
    bbox contains every label.
    """
    band = 0.0
    for sid in ids:
        st = graph.stations.get(sid)
        hang = None if st is None else _rail_label_hang(graph, st)
        if hang is not None:
            band = max(band, hang[0] + hang[1])
    return band


def _rail_label_hang(graph: MetroGraph, st: Station) -> tuple[float, float] | None:
    """``(clearance, footprint)`` of *st*'s rail label off its rail, as
    :func:`_rail_label_band` describes, or None for a station that hangs no
    label off the rail panel."""
    from nf_metro.layout.labels import (
        _RAIL_LABEL_PANEL_CLEARANCE,
        _label_text_height,
        rail_label_drawn_width,
    )

    if st.is_port or st.off_track or st.is_blank_terminus:
        return None
    h = _label_text_height(st.label)
    angle = abs(graph.label_angle or 0.0)
    if not angle:
        return active_metrics().label_offset, h
    return (
        active_metrics().station_radius * graph.stroke_scale
        + _RAIL_LABEL_PANEL_CLEARANCE,
        h * abs(math.cos(math.radians(angle)))
        + rail_label_drawn_width(st.label) * abs(math.sin(math.radians(angle))),
    )


def _rail_above_label_stations(
    graph: MetroGraph,
    real_ids: list[str],
    per_line_y: dict[str, float],
) -> set[str]:
    """Stations whose labels hang above the top rail (so the box reserves room).

    Mirrors ``labels._rail_label_side``: only a single-rail station sitting on
    the topmost rail labels above; every other single-rail station labels below
    and a spanning (multi-rail) station keeps layer alternation, so both are
    excluded.  Uses each station's line rail Y (station ``y`` is not yet
    assigned when this runs).
    """
    from nf_metro.layout.labels import _rail_above_threshold

    def _labelled(sid: str) -> bool:
        st = graph.stations.get(sid)
        if st is None or st.is_port or st.off_track or st.is_blank_terminus:
            return False
        return bool(st.label.strip())

    threshold = _rail_above_threshold(per_line_y)
    if threshold is None:
        return set()
    above: set[str] = set()
    for sid in real_ids:
        if not _labelled(sid):
            continue
        station_ys = {
            per_line_y[lid]
            for lid in graph.station_lines_ordered(sid)
            if lid in per_line_y
        }
        if len(station_ys) == 1 and next(iter(station_ys)) < threshold:
            above.add(sid)
    return above


def rail_above_label_ids(graph: MetroGraph, section: Section) -> set[str]:
    """Section-level :func:`_rail_above_label_stations`: above-label station ids.

    Resolves the section's real (non-port) stations and per-line rail map before
    classifying, so callers that only have a ``Section`` need not repeat the
    prep.  Empty for non-rail sections and for rail sections whose rail map is
    not yet populated.
    """
    if not graph.is_rail_section(section.id):
        return set()
    per_line_y = graph._rail_y.get(section.id) or {}
    if not per_line_y:
        return set()
    real_ids = [
        sid
        for sid in section.station_ids
        if (st := graph.stations.get(sid)) is not None and not st.is_port
    ]
    return _rail_above_label_stations(graph, real_ids, per_line_y)


def rail_above_label_top_pad(graph: MetroGraph, section: Section) -> dict[str, float]:
    """Padding reserved above *section*'s above-labelled top-rail stations.

    Mirrors the reservation :func:`_layout_section_rails` makes above a
    top-rail station whose label hangs above the bundle: ``RAIL_ABOVE_LABEL_TOP_PAD``
    plus the label band, in place of the full ``section_y_padding`` a
    non-rail section reserves -- the angled band already reaches the box top
    with a thin corner, so the full padding would over-reserve.  An
    off-track feed anchors its own band to the full padding
    (:func:`_layout_section_rails`), so the reduction does not apply then.

    Returns a ``{station_id: pad}`` map covering only the affected stations,
    empty for a non-rail section or one with no above-labelled top-rail
    station.  Lets a content-hug calculation elsewhere
    (:func:`nf_metro.layout.phases.bbox._section_content_hug_top`) agree with
    the geometry this module actually draws, rather than re-deriving the
    same formula by hand.
    """
    above_ids = rail_above_label_ids(graph, section)
    if not above_ids:
        return {}
    has_off_track = any(
        graph.stations[sid].off_track
        for sid in section.station_ids
        if sid in graph.stations
    )
    if has_off_track:
        return {}
    pad = RAIL_ABOVE_LABEL_TOP_PAD + _rail_label_band(graph, above_ids)
    return dict.fromkeys(above_ids, pad)


def _label_aware_x_spacing(
    graph: MetroGraph, real_ids: list[str], x_spacing: float
) -> float:
    """Return a column step wide enough that no column's label wraps.

    Labels render centred on a station's X, so two adjacent columns' labels
    each consume half their own width either side of the column line.  Taking
    the widest label across the section and requiring the step to seat half of
    it plus half its neighbour (i.e. the full widest label, plus a small gap)
    keeps every label on one line while the rails stay evenly spaced.
    """
    from nf_metro.layout.constants import LABEL_MARGIN
    from nf_metro.layout.labels import label_text_width

    # Diagonal labels are all drawn at the same angle, so adjacent columns'
    # labels are parallel and collide only by their perpendicular separation,
    # not along their length.  They therefore share the one graph-wide pitch
    # compute_layout already resolved (labels.diagonal_label_pitch, passed in as
    # x_spacing), so every section -- rail and normal -- packs to the same tight
    # column step instead of each rail widening to seat its label's full width.
    if graph.label_angle:
        return x_spacing

    # Horizontal labels render centred on the station X, so the step must seat
    # the full widest label (plus a small gap) to keep every label on one line.
    widest = 0.0
    for sid in real_ids:
        st = graph.stations.get(sid)
        if st is None or st.is_port or st.off_track:
            continue
        # Blank termini render as icons, not text labels, so don't size to them.
        if st.is_blank_terminus:
            continue
        widest = max(widest, label_text_width(st.label, TextRole.RAIL_LABEL))
    if widest <= 0.0:
        return x_spacing
    return max(x_spacing, widest + LABEL_MARGIN * 2)


def _rail_slot_offsets(
    graph: MetroGraph,
    lines: list[str],
    y_spacing: float,
) -> tuple[dict[str, float], int]:
    """Map each line to a Y offset (from the top rail) and return the slot count.

    Each line normally occupies its own evenly-spaced rail slot.  Lines that
    are members of the same ``legend_combo`` instead share a SINGLE slot,
    drawn as a tight adjacent bundle: the slot's lines hug each other with a
    small sub-offset about the slot centre rather than spreading across full
    rail pitches.  With no combos each line takes its own slot, its slot index
    many rail pitches down from the top rail; the pitch is ``y_spacing`` scaled
    by ``graph.stroke_scale``.

    Returns ``(per_line_offset, n_slots)`` where ``n_slots`` is the number of
    distinct rail slots (non-combo lines + one per combo with members present).
    """
    # Build line -> combo-key, keeping only combos whose members appear here.
    line_combo: dict[str, int] = {}
    for ci, (combo_ids, _label) in enumerate(graph.legend_combos):
        members = [lid for lid in combo_ids if lid in lines]
        if len(members) >= 2:
            for lid in members:
                line_combo[lid] = ci

    # Walk the lines in order, allocating one slot per non-combo line and one
    # slot per combo (at the position of its first-encountered member).
    slot_of_combo: dict[int, int] = {}
    slot_index: dict[str, int] = {}
    n_slots = 0
    for lid in lines:
        combo_key = line_combo.get(lid)
        if combo_key is None:
            slot_index[lid] = n_slots
            n_slots += 1
        elif combo_key in slot_of_combo:
            slot_index[lid] = slot_of_combo[combo_key]
        else:
            slot_of_combo[combo_key] = n_slots
            slot_index[lid] = n_slots
            n_slots += 1

    bundle_gap = graph_offset_step(graph)
    members_in_slot: dict[int, list[str]] = {}
    for lid in lines:
        members_in_slot.setdefault(slot_index[lid], []).append(lid)

    # A spanning interchange reaches from its top rail to its bottom one, so the
    # rail pitch sets the glyph's length while the stroke scale sets its width.
    # Leaving the pitch fixed as the marker widens squashes the interchange into a
    # stub instead of enlarging it, so the pitch tracks the same scale.
    rail_pitch = y_spacing * graph.stroke_scale

    per_line_offset: dict[str, float] = {}
    for lid in lines:
        slot = slot_index[lid]
        members = members_in_slot[slot]
        base = slot * rail_pitch
        if len(members) == 1:
            per_line_offset[lid] = base
        else:
            k = members.index(lid)
            per_line_offset[lid] = base + (k - (len(members) - 1) / 2.0) * bundle_gap
    return per_line_offset, max(1, n_slots)


def _position_ports_and_junctions(
    graph: MetroGraph,
    rail_y: dict[str, dict[str, float]],
) -> None:
    """Place ports and junctions at the rail Y of the line(s) they carry.

    Ports sit on their section's boundary edge (X from the bbox) at the Y of
    their connecting line's rail.  Junctions sit in the inter-section gap at
    the Y of one of their lines.  This keeps the dedicated rail router's
    inter-section legs horizontal where possible.
    """
    for port_id, port in graph.ports.items():
        st = graph.stations.get(port_id)
        if st is None:
            continue
        section = graph.sections.get(port.section_id)
        per_line = rail_y.get(port.section_id, {})
        lines = graph.station_lines_ordered(port_id)
        ys = [per_line[lid] for lid in lines if lid in per_line]
        st.y = sum(ys) / len(ys) if ys else (section.bbox_y if section else 0.0)
        if section is not None:
            if port.side in (PortSide.LEFT,):
                st.x = section.bbox_x
            elif port.side in (PortSide.RIGHT,):
                st.x = section.bbox_x + section.bbox_w
            else:
                st.x = section.bbox_x + section.bbox_w / 2
        port.x = st.x
        port.y = st.y

    for jid in graph.junctions:
        st = graph.stations.get(jid)
        if st is None:
            continue
        # Place the junction midway between its predecessors and successors
        # in X, at the average rail Y of the lines passing through it.
        neighbours = [graph.station_for_edge_source(e) for e in graph.edges_to(jid)] + [
            graph.station_for_edge_target(e) for e in graph.edges_from(jid)
        ]
        xs = [n.x for n in neighbours]
        st.x = sum(xs) / len(xs) if xs else 0.0
        # Junction Y: average of its lines' rails across whichever section
        # rail map contains them (use the target section's map if present).
        line_ids = graph.station_lines_ordered(jid)
        jys: list[float] = []
        for per_line in rail_y.values():
            jys.extend(per_line[lid] for lid in line_ids if lid in per_line)
        st.y = sum(jys) / len(jys) if jys else 0.0
