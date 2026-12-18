"""A JSON snapshot of a render plan's editable geometry, and its edit targets."""
# ruff: noqa: ANN401

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any, cast

from nf_metro.edits.model import (
    Box,
    MoveJunctionEdit,
    MovePortEdit,
    MoveStationEdit,
    point_json,
    round_coord,
    round_scale,
)
from nf_metro.edits.rules import MIN_TURN_ROOM
from nf_metro.layout.constants import DIAGONAL_RUN, X_SPACING, Y_SPACING
from nf_metro.render.legend import legend_layout
from nf_metro.render.plan import RenderPlan, route_ids


def lane_order(
    polylines: Sequence[Sequence[tuple[float, float]]], members: Mapping[str, int]
) -> tuple[str, ...]:
    """Order a bundle's lines across its travel, from the traveller's left.

    Lanes are offset copies of one path, so each lane's mean signed offset
    from the first lane's start, across that lane's start-to-end direction,
    ranks it.
    """
    reference = polylines[next(iter(members.values()))]
    (sx, sy), (ex, ey) = reference[0], reference[-1]
    length = math.hypot(ex - sx, ey - sy) or 1.0
    dx, dy = (ex - sx) / length, (ey - sy) / length

    def offset(line_id: str) -> float:
        points = polylines[members[line_id]]
        return sum(dx * (y - sy) - dy * (x - sx) for x, y in points) / len(points)

    return tuple(sorted(members, key=lambda line_id: (offset(line_id), line_id)))


def _is_visible(station: Any) -> bool:
    return not (station.is_port or station.is_hidden or station.id.startswith("__"))


def node_op(station: Any) -> str:
    """The edit op that moves *station*: a port, a junction or a station."""
    if station.is_port:
        return MovePortEdit.OP
    return MoveStationEdit.OP if _is_visible(station) else MoveJunctionEdit.OP


def _logical_end(graph: Any, station_id: str, line_id: str, upstream: bool) -> str:
    """Walk through ports and junctions on *line_id* to the nearest real station."""
    seen = {station_id}
    current = station_id
    while True:
        station = graph.stations.get(current)
        if station is None or _is_visible(station):
            return current
        edges = graph.edges_to(current) if upstream else graph.edges_from(current)
        nxt = next(
            (
                (e.source if upstream else e.target)
                for e in edges
                if e.line_id == line_id
            ),
            None,
        )
        if nxt is None or nxt in seen:
            return current
        seen.add(nxt)
        current = nxt


def logo_alone(plan: RenderPlan) -> bool:
    """Whether *plan* draws its logo on its own, outside the legend."""
    return plan.logo_site in ("title", "placed")


def logo_move_refusal(plan: RenderPlan) -> str | None:
    """Why *plan*'s logo cannot be moved on its own, or None when it can."""
    if logo_alone(plan):
        return None
    if plan.logo_site == "legend":
        return "this map draws its logo in the legend"
    return "this map draws no logo"


def logo_box(plan: RenderPlan) -> tuple[float, float, float, float] | None:
    """The logo's ``(x, y, w, h)`` as *plan* draws it, or None without one."""
    if logo_alone(plan):
        return (plan.logo_x, plan.logo_y, plan.logo_w, plan.logo_h)
    if not (plan.logo_site == "legend" and plan.show_legend):
        return None
    layout = legend_layout(
        cast(Any, plan.graph),
        cast(Any, plan.theme),
        plan.legend_x,
        plan.legend_y,
        plan.legend_logo_size,
        wrap=plan.legend_wrap,
    )
    return None if layout is None else layout.logo


def _canvas_box(plan: RenderPlan) -> Box:
    """The window of the map *plan* draws, in its coordinates."""
    x, y = plan.canvas_origin
    return Box(x, y, float(plan.svg_width), float(plan.svg_height))


def snapshot_geometry(plan: RenderPlan) -> dict[str, Any]:
    """Return the editable geometry of *plan* as JSON-ready data.

    This is the shared vocabulary of the browser editor and the edits file:
    sections with their boxes and grid cells, visible stations, ports, and
    every drawn route with its polyline and the real stations it connects.
    """
    graph: Any = plan.graph
    sections: dict[str, Any] = {}
    for section in graph.sections.values():
        if not section.draws_box:
            continue
        sections[section.id] = {
            "name": section.name,
            "bbox": Box.of_section(section).to_json(),
            "grid": _grid_cell(graph, section),
            "direction": section.direction,
            "carried": sorted(carried_nodes(plan, section.id)),
        }
    stations: dict[str, Any] = {}
    ports: dict[str, Any] = {}
    junctions: dict[str, Any] = {}
    sides = label_sides(plan)
    for station in graph.stations.values():
        if station.is_port:
            port = graph.ports.get(station.id)
            ports[station.id] = {
                "x": round_coord(station.x),
                "y": round_coord(station.y),
                "section": station.section_id,
                "side": str(port.side.value) if port is not None else None,
                "entry": bool(port.is_entry) if port is not None else None,
            }
        elif _is_visible(station):
            stations[station.id] = {
                "x": round_coord(station.x),
                "y": round_coord(station.y),
                "label": station.label,
                "label_side": sides.get(station.id),
                "section": station.section_id,
            }
        else:
            junctions[station.id] = {
                "x": round_coord(station.x),
                "y": round_coord(station.y),
                "section": station.section_id,
            }
    ids = route_ids(plan.routes)
    routes: dict[str, Any] = {}
    for rid, route, points in zip(ids, plan.routes, plan.route_polylines, strict=True):
        line_id = route.line_id
        routes[rid] = {
            "line": line_id,
            "source": route.edge.source,
            "target": route.edge.target,
            "from": _logical_end(graph, route.edge.source, line_id, upstream=True),
            "to": _logical_end(graph, route.edge.target, line_id, upstream=False),
            "inter_section": bool(route.is_inter_section),
            "points": [point_json(p) for p in points],
        }
    bundles = {
        bid: {
            "lines": list(lane_order(plan.route_polylines, members)),
            "routes": {line: ids[index] for line, index in members.items()},
        }
        for bid, members in plan.bundles.items()
    }
    snapshot: dict[str, Any] = {
        "canvas": {
            "x": plan.canvas_origin[0],
            "y": plan.canvas_origin[1],
            "width": plan.svg_width,
            "height": plan.svg_height,
        },
        "pitch": station_pitch(graph),
        "turn_room": MIN_TURN_ROOM,
        "transition_run": round_coord(graph.diagonal_run or DIAGONAL_RUN),
        "sections": sections,
        "stations": stations,
        "ports": ports,
        "junctions": junctions,
        "legends": (
            {
                "legend": {
                    "x": round_coord(plan.legend_x),
                    "y": round_coord(plan.legend_y),
                    "w": round_coord(plan.legend_w),
                    "h": round_coord(plan.legend_h),
                    "size": [
                        None if v is None else round_coord(v)
                        for v in (plan.graph.legend_width, plan.graph.legend_height)
                    ],
                }
            }
            if plan.show_legend
            else {}
        ),
        "logos": _logos(plan),
        "routes": routes,
        "bundles": bundles,
    }
    if plan.text_blocks:
        snapshot["texts"] = {
            block.id: {
                "x": round_coord(block.x),
                "y": round_coord(block.y),
                "w": round_coord(block.w),
                "h": round_coord(block.h),
                "size": round_coord(block.font_size),
            }
            for block in plan.text_blocks
        }
    return snapshot


def _logos(plan: RenderPlan) -> dict[str, Any]:
    box = logo_box(plan)
    if box is None:
        return {}
    x, y, w, h = box
    return {
        "logo": {
            "x": round_coord(x),
            "y": round_coord(y),
            "w": round_coord(w),
            "h": round_coord(h),
            "scale": round_scale(plan.graph.logo_scale),
            "in_legend": not logo_alone(plan),
        }
    }


def _grid_cell(graph: Any, section: Any) -> dict[str, int]:
    override = graph.grid_overrides.get(section.id)
    if override is not None:
        col, row, rowspan, colspan = override
    else:
        col, row = section.grid_col, section.grid_row
        rowspan, colspan = section.grid_row_span, section.grid_col_span
    return {
        "col": int(col),
        "row": int(row),
        "rowspan": int(rowspan),
        "colspan": int(colspan),
    }


def label_side(label: Any) -> str | None:
    """Which side of its marker a level label hangs on, or None for a label
    the renderer places some other way (angled, or beside the marker)."""
    if label.angle or label.dominant_baseline:
        return None
    return "above" if label.above else "below"


def label_sides(plan: RenderPlan) -> dict[str, str]:
    """The side of each station whose label hangs above or below it."""
    sides: dict[str, str] = {}
    for label in plan.labels:
        side = label_side(label)
        if side is not None and label.station_id in plan.graph.stations:
            sides[label.station_id] = side
    return sides


def engine_values(plan: RenderPlan) -> dict[tuple[str, str], Any]:
    """Every edit target's value in *plan*, keyed by ``(op, target)``.

    This is the ``before`` an edit records, and the value a check compares an
    edit's ``after`` against.
    """
    graph: Any = plan.graph
    values: dict[tuple[str, str], Any] = {}
    for section in graph.sections.values():
        values[("move_section", section.id)] = (section.bbox_x, section.bbox_y)
        values[("section_bbox", section.id)] = Box.of_section(section)
    for station in graph.stations.values():
        values[(node_op(station), station.id)] = (station.x, station.y)
    if plan.show_legend:
        values[("move_legend", "legend")] = (plan.legend_x, plan.legend_y)
        values[("legend_size", "legend")] = (plan.legend_w, plan.legend_h)
    if logo_alone(plan):
        values[("move_logo", "logo")] = (plan.logo_x, plan.logo_y)
    if logo_box(plan) is not None:
        values[("logo_scale", "logo")] = float(plan.graph.logo_scale)
    for station_id, side in label_sides(plan).items():
        values[("label_side", station_id)] = side
    for bid, members in plan.bundles.items():
        values[("bundle_order", bid)] = lane_order(plan.route_polylines, members)
    for rid, index in plan.route_index.items():
        values[("route_shape", rid)] = tuple(plan.route_polylines[index])
    values[("fit_canvas", "canvas")] = _canvas_box(plan)
    return values


def station_pitch(graph: Any) -> dict[str, float]:
    """The column and row pitch the engine laid stations out on, in px."""
    x = graph._resolved_x_spacing or graph.x_spacing or X_SPACING
    y = graph._resolved_y_spacing or graph._base_y_spacing or graph.y_spacing
    return {"x": round_coord(x), "y": round_coord(y or Y_SPACING)}


def carried_nodes(plan: RenderPlan, section_id: str) -> frozenset[str]:
    """The nodes a section move takes with it.

    That is everything drawn inside the section, plus each free-standing node
    outside any section whose inputs all come from carried nodes (a fan-out
    after the section) or whose outputs all go to them (a fan-in before it).
    """
    graph: Any = plan.graph
    carried = {s.id for s in graph.stations.values() if s.section_id == section_id}
    free = {
        s.id
        for s in graph.stations.values()
        if s.section_id is None and node_op(s) != MoveStationEdit.OP
    }
    grew = True
    while grew:
        grew = False
        for node in free - carried:
            ins = {e.source for e in graph.edges_to(node)}
            outs = {e.target for e in graph.edges_from(node)}
            if (ins and ins <= carried) or (outs and outs <= carried):
                carried.add(node)
                grew = True
    return frozenset(carried)
