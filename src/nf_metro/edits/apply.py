"""Apply an edits changeset to a finished render plan.

Edits are geometry overrides on the plan the engine produced: routing does not
re-run, so the drawn map is exactly the edited geometry.  Bridges, chevrons
and the canvas extent are derived from the edited routes.
"""
# ruff: noqa: ANN401

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence, Set
from dataclasses import asdict, dataclass, replace
from types import SimpleNamespace
from typing import Any, cast

import networkx as nx

from nf_metro.edits.geometry import (
    carried_nodes,
    engine_values,
    label_side,
    lane_order,
    logo_alone,
    logo_box,
    logo_move_refusal,
    node_op,
    snapshot_geometry,
    station_pitch,
)
from nf_metro.edits.model import (
    EDIT_TYPES,
    SCALE_TOLERANCE,
    Box,
    BundleOrderEdit,
    Edit,
    EditsFormatError,
    FitCanvasEdit,
    LabelSideEdit,
    LegendSizeEdit,
    LogoScaleEdit,
    MoveJunctionEdit,
    MoveLegendEdit,
    MoveLogoEdit,
    MovePortEdit,
    MoveSectionEdit,
    MoveStationEdit,
    Point,
    RouteShapeEdit,
    SectionBboxEdit,
    canonicalize,
    edit_from_json,
    points_close,
    polylines_close,
    round_coord,
    sizes_close,
)
from nf_metro.edits.rules import (
    MIN_TURN_ROOM,
    aligned_transition,
    crossed_stations,
    lateral_offset,
    map_style,
    moved_endpoint,
    normal_offset,
    normalize,
    offset_polyline,
    route_style,
    shifted_segment,
    transition_at,
)
from nf_metro.edits.sides import (
    FLOW,
    OUTWARD,
    at_lane,
    axis_of,
    dot,
    edge_coord,
    lane_place,
    nearest_side,
    onto_side,
    polyline_hits_boxes,
    right_of,
    side_of,
    span_along,
    travel_at,
    turned,
    with_coord,
)
from nf_metro.layout.constants import (
    DIAGONAL_RUN,
    EDGE_TO_BUNDLE_CLEARANCE,
    TITLE_BAND_BOTTOM,
)
from nf_metro.layout.geometry import lanes_run_along_x, spans_share_corridor
from nf_metro.layout.pass_metrics import active_curve_radius, graph_radius_context
from nf_metro.layout.title_band import standalone_logo_bottom, title_band_lift
from nf_metro.parser.model import PortSide
from nf_metro.render.bridges import BridgeInvariantError
from nf_metro.render.constants import LEGEND_GAP
from nf_metro.render.legend import compute_legend_dimensions
from nf_metro.render.plan import (
    FrozenMap,
    FrozenRecord,
    RenderPlan,
    route_id,
    with_fields,
)
from nf_metro.render.svg import (
    _icon_obstacles_by_station,
    _legend_overlaps_content,
    _title_origin,
)

NODE_MOVES = (MoveStationEdit, MovePortEdit, MoveJunctionEdit)

# Beyond this distance (px) between an edit's ``before`` and the geometry it
# is applied to, the engine's layout has moved since the edit was made.
DRIFT_TOLERANCE = 1.0
_STATION_ELBOW_GAP = 12.0
_EPS = 0.01


@dataclass(frozen=True)
class SkippedEdit:
    """An edit whose target is missing from the plan."""

    edit: Edit
    reason: str


@dataclass(frozen=True)
class ApplyReport:
    """What happened to each edit of a changeset."""

    applied: tuple[Edit, ...] = ()
    skipped: tuple[SkippedEdit, ...] = ()
    drifted: tuple[Edit, ...] = ()
    warnings: tuple[str, ...] = ()


def _shift_route_ends(
    route: Any, points: Sequence[Point], node_id: str, dx: float, dy: float
) -> list[Point]:
    """Move whichever ends of *route* sit on *node_id* by (dx, dy)."""
    pts = list(points)
    with route_style(route.is_inter_section):
        if route.edge.source == node_id:
            pts = moved_endpoint(pts, True, dx, dy)
        if route.edge.target == node_id:
            pts = moved_endpoint(pts, False, dx, dy)
    return pts


class _Report:
    def __init__(self) -> None:
        self.applied: list[Edit] = []
        self.skipped: list[SkippedEdit] = []
        self.drifted: list[Edit] = []
        self.warnings: list[str] = []

    def skip(self, edit: Edit, reason: str) -> None:
        self.skipped.append(SkippedEdit(edit, reason))

    def applied_or_drifted(self, edit: Edit, drifted: bool) -> None:
        self.applied.append(edit)
        if drifted:
            self.drifted.append(edit)

    def freeze(self) -> ApplyReport:
        return ApplyReport(
            tuple(self.applied),
            tuple(self.skipped),
            tuple(self.drifted),
            tuple(self.warnings),
        )


class _Working:
    """Mutable copies of the plan values edits touch, frozen once at the end.

    Each method that applies an edit is named after the edit's op.
    """

    def __init__(self, plan: RenderPlan) -> None:
        graph: Any = plan.graph
        self.plan = plan
        self.stations: dict[str, Any] = dict(graph.stations.items())
        self.sections: dict[str, Any] = dict(graph.sections.items())
        self.ports: dict[str, Any] = dict(graph.ports.items())
        self.polylines = [list(points) for points in plan.route_polylines]
        self.radii: list[Any] = list(plan.route_curve_radii)
        self.legend_xy: Point = (plan.legend_x, plan.legend_y)
        self.legend_wh: Point = (plan.legend_w, plan.legend_h)
        self.logo_xy: Point = (plan.logo_x, plan.logo_y)
        self.logo_wh: Point = (plan.logo_w, plan.logo_h)
        self.logo_site = plan.logo_site
        self.logo_factor = float(graph.logo_scale)
        self.legend_size_req = (graph.legend_width, graph.legend_height)
        self.group_bands = list(plan.group_bands)
        # How far each route has been translated whole, so a route that only
        # moved keeps the engine's shape and is not reshaped by the rules.
        self.shift: list[Point] = [(0.0, 0.0)] * len(plan.routes)
        # Routes the user shaped directly, whose shape the rules leave alone.
        self.explicit: set[int] = set()
        self.reordered: set[int] = set()
        # The engine route whose lane each route is drawn in; a lane reorder
        # hands one line another's lane.
        self.lane = list(range(len(plan.routes)))
        self.canvas: Box | bool = False
        self.labels = list(plan.labels)
        self.headers = dict(plan.header_placements.items())
        self.manifest_nodes: list[Any] | None = (
            list(plan.manifest["nodes"]) if plan.manifest is not None else None
        )
        self.routes_at: dict[str, list[int]] = {}
        for i, route in enumerate(plan.routes):
            self.routes_at.setdefault(route.edge.source, []).append(i)
            if route.edge.target != route.edge.source:
                self.routes_at.setdefault(route.edge.target, []).append(i)
        self.labels_of: dict[str, list[int]] = {}
        for i, label in enumerate(self.labels):
            self.labels_of.setdefault(label.station_id, []).append(i)
        self.node_of = (
            {node["id"]: i for i, node in enumerate(self.manifest_nodes)}
            if self.manifest_nodes is not None
            else {}
        )

    def set_polyline(self, index: int, points: Sequence[Point]) -> None:
        if len(points) != len(self.polylines[index]):
            radius = active_curve_radius()
            self.radii[index] = tuple(radius for _ in range(max(len(points) - 2, 0)))
        self.polylines[index] = list(points)

    def move_route_ends(self, node_id: str, dx: float, dy: float) -> None:
        for i in self.routes_at.get(node_id, ()):
            if len(self.polylines[i]) >= 2:
                route = self.plan.routes[i]
                self.set_polyline(
                    i, _shift_route_ends(route, self.polylines[i], node_id, dx, dy)
                )

    def move_section(self, edit: MoveSectionEdit, report: _Report) -> None:
        section = self.sections.get(edit.section)
        if section is None:
            report.skip(edit, f"section {edit.section!r} not in this map")
            return
        here = (section.bbox_x, section.bbox_y)
        report.applied_or_drifted(
            edit, not points_close(here, edit.before, DRIFT_TOLERANCE)
        )
        dx, dy = edit.after[0] - here[0], edit.after[1] - here[1]
        self.sections[edit.section] = with_fields(
            section, bbox_x=section.bbox_x + dx, bbox_y=section.bbox_y + dy
        )
        self.shift_header(edit.section, dx, dy)
        members = carried_nodes(self.plan, edit.section)
        for station_id in members:
            self.translate_station(station_id, dx, dy)
        for i, route in enumerate(self.plan.routes):
            ends = (route.edge.source in members, route.edge.target in members)
            if all(ends):
                self.polylines[i] = [(x + dx, y + dy) for x, y in self.polylines[i]]
                sx, sy = self.shift[i]
                self.shift[i] = (sx + dx, sy + dy)
            elif any(ends):
                node = route.edge.source if ends[0] else route.edge.target
                self.set_polyline(
                    i, _shift_route_ends(route, self.polylines[i], node, dx, dy)
                )

    def translate_station(self, station_id: str, dx: float, dy: float) -> None:
        """Move a station or port and everything drawn with it, not its routes."""
        station = self.stations[station_id]
        changes: dict[str, Any] = {"x": station.x + dx, "y": station.y + dy}
        if station.rail_top_y is not None:
            changes["rail_top_y"] = station.rail_top_y + dy
        if station.rail_bottom_y is not None:
            changes["rail_bottom_y"] = station.rail_bottom_y + dy
        if station.rail_used_ys:
            changes["rail_used_ys"] = tuple(y + dy for y in station.rail_used_ys)
        self.stations[station_id] = with_fields(station, **changes)
        port = self.ports.get(station_id)
        if port is not None:
            self.ports[station_id] = with_fields(port, x=port.x + dx, y=port.y + dy)
        for i in self.labels_of.get(station_id, ()):
            self.labels[i] = _translated_label(self.labels[i], dx, dy)
        node_index = self.node_of.get(station_id)
        if node_index is not None and self.manifest_nodes is not None:
            node = self.manifest_nodes[node_index]
            self.manifest_nodes[node_index] = _map_with(
                node, x=node["x"] + dx, y=node["y"] + dy
            )

    def section_bbox(self, edit: SectionBboxEdit, report: _Report) -> None:
        section = self.sections.get(edit.section)
        if section is None:
            report.skip(edit, f"section {edit.section!r} not in this map")
            return
        current = Box.of_section(section)
        engine = Box.of_section(self.plan.graph.sections[edit.section])
        report.applied_or_drifted(
            edit, not engine.close_to(edit.before, DRIFT_TOLERANCE)
        )
        after = edit.after
        self.sections[edit.section] = with_fields(
            section, bbox_x=after.x, bbox_y=after.y, bbox_w=after.w, bbox_h=after.h
        )
        self.shift_header(edit.section, after.x - current.x, after.y - current.y)

    def move_station(self, edit: MoveStationEdit, report: _Report) -> None:
        station = self.stations.get(edit.station)
        if station is None or station.is_port or station.is_hidden:
            report.skip(edit, f"station {edit.station!r} not in this map")
            return
        self._move_node(edit.station, edit, report)

    def move_port(self, edit: MovePortEdit, report: _Report) -> None:
        station = self.stations.get(edit.port)
        if station is None or not station.is_port:
            report.skip(edit, f"port {edit.port!r} not in this map")
            return
        port = self.ports.get(edit.port)
        section = self.sections.get(station.section_id)
        if port is not None and section is not None and section.draws_box:
            box = Box.of_section(section)
            side = nearest_side(box, edit.after)
            if side is not port.side:
                # Lines inside run on to the port and step across just short
                # of it; lines outside leave the new side straight out and
                # turn clear of the box.  Each lane keeps its place to the
                # traveller's left, laid along the new side.
                engine = self.plan.graph.stations[edit.port]
                report.applied_or_drifted(
                    edit,
                    not points_close(
                        (engine.x, engine.y), edit.before, DRIFT_TOLERANCE
                    ),
                )
                self._put_on_side(edit.port, side, box, edit.after)
                return
        self._move_node(edit.port, edit, report)

    def boxes(self) -> list[Box]:
        return [Box.of_section(s) for s in self.sections.values() if s.draws_box]

    def titled_boxes(self) -> list[Box]:
        """Every section box and every section title's keepout."""
        titles = [
            Box(x0, y0, x1 - x0, y1 - y0)
            for x0, y0, x1, y1 in (h.keepout for h in self.headers.values())
        ]
        return [*self.boxes(), *titles]

    def _ends_at(self, pid: str) -> list[tuple[int, bool, Point]]:
        """The drawn routes at node *pid*: index, whether the route starts
        there, and its end there."""
        out = []
        for i in self.routes_at.get(pid, ()):
            points = self.polylines[i]
            if len(points) >= 2:
                at_start = self.plan.routes[i].edge.source == pid
                out.append((i, at_start, points[0] if at_start else points[-1]))
        return out

    def _toward(self, i: int, at_start: bool) -> list[Point]:
        """Route *i* as drawn, ending at the node it starts from if *at_start*."""
        points = self.polylines[i]
        return list(reversed(points)) if at_start else list(points)

    def _lane_places(self, pid: str) -> dict[str, float]:
        """Each line's place to the traveller's left at port *pid*, as drawn.

        A line's place comes from its route outside the section, the bundle
        whose order carries on across the boundary.
        """
        station, port = self.stations[pid], self.ports[pid]
        travel = travel_at(port.side, port.is_entry)
        places: dict[str, float] = {}
        ends = sorted(
            self._ends_at(pid),
            key=lambda e: not self.plan.routes[e[0]].is_inter_section,
        )
        for i, _, end in ends:
            places.setdefault(
                self.plan.routes[i].line_id,
                lane_place(end, (station.x, station.y), travel),
            )
        return places

    def _side_lanes(
        self, pid: str, side: PortSide, at: Point, places: Mapping[str, float]
    ) -> list[tuple[int, bool, Point]]:
        """Each drawn route at port *pid* with its lane once the port sits at
        *at* on *side*."""
        travel = travel_at(side, self.ports[pid].is_entry)
        return [
            (i, at_start, at_lane(at, places[self.plan.routes[i].line_id], travel))
            for i, at_start, _ in self._ends_at(pid)
        ]

    def side_shortfall(self, pid: str, side: PortSide, at: Point) -> float:
        """How much further out *side* must lie for port *pid*'s lines inside
        to reach it at *at* with every turn formed (see :func:`_into_side`)."""
        places = self._lane_places(pid)
        lead = _lead_for(self.plan, places.values())
        return max(
            (
                _side_shortfall(self._toward(i, at_start), lane, OUTWARD[side], lead)
                for i, at_start, lane in self._side_lanes(pid, side, at, places)
                if not self.plan.routes[i].is_inter_section
            ),
            default=0.0,
        )

    def seat_on_side(self, pid: str, side: PortSide, box: Box, at: Point) -> Point:
        """Where port *pid* sits on *side* of *box* nearest *at*.

        It keeps its bundle's clearance in from either corner and off the
        section's title, and on a side running along its section's flow, off
        every station's row: a port level with a station would make the
        station its lines' corner.
        """
        section_id = self.stations[pid].section_id
        places = list(self._lane_places(pid).values()) or [0.0]
        along = 1 - axis_of(side)
        flow = FLOW.get(self.sections[section_id].direction, FLOW["LR"])
        rows = [
            (st.x, st.y)[along]
            for sid, st in self.stations.items()
            if st.section_id == section_id and not st.is_port and sid != pid
        ]
        header = self.headers.get(section_id)
        titles = (
            [(header.keepout[0], header.keepout[2])]
            if header is not None and side is PortSide.TOP
            else []
        )
        return _seat_on_side(
            box,
            side,
            at,
            max(places) - min(places),
            rows if flow[along] else (),
            titles,
        )

    def _put_on_side(
        self,
        pid: str,
        side: PortSide,
        box: Box,
        point: Point,
        places: Mapping[str, float] | None = None,
    ) -> None:
        """Seat port *pid* on *side* of *box* nearest *point*, its lines with it.

        *places* gives each line's lane place when the lines at the port
        were already redrawn; by default it is read from them.
        """
        if places is None:
            places = self._lane_places(pid)
        station = self.stations[pid]
        now = onto_side(box, side, point)
        self.translate_station(pid, now[0] - station.x, now[1] - station.y)
        self.ports[pid] = with_fields(self.ports[pid], side=side)
        outward = OUTWARD[side]
        lead = _lead_for(self.plan, places.values())
        outside: list[tuple[int, bool, Point]] = []
        for i, at_start, lane in self._side_lanes(pid, side, now, places):
            if self.plan.routes[i].is_inter_section:
                outside.append((i, at_start, lane))
                continue
            built = _into_side(self._toward(i, at_start), lane, outward, lead)
            self.set_polyline(i, list(reversed(built)) if at_start else built)
        if outside:
            self._leave_side(pid, outside, outward, box)

    def _leave_side(
        self,
        pid: str,
        lanes: list[tuple[int, bool, Point]],
        outward: Point,
        box: Box,
    ) -> None:
        """Route the lines leaving port *pid* outward, one parallel bundle."""
        port_xy = (self.stations[pid].x, self.stations[pid].y)
        ref, ref_start, ref_lane = min(
            lanes, key=lambda lane: math.dist(lane[2], port_xy)
        )
        route = self.plan.routes[ref]
        far = route.edge.target if ref_start else route.edge.source
        far_port = self.ports.get(far)
        half = max(math.dist(lane[2], port_xy) for lane in lanes)
        with route_style(True):
            path = _out_of_side(
                list(reversed(self._toward(ref, ref_start))),
                ref_lane,
                outward,
                box,
                self.titled_boxes(),
                None if far_port is None else far_port.side,
                EDGE_TO_BUNDLE_CLEARANCE + half,
            )
        for (i, at_start, _), drawn in zip(
            lanes, _offset_lanes(path, [lane for _, _, lane in lanes]), strict=True
        ):
            self.set_polyline(i, drawn if at_start else list(reversed(drawn)))

    def face_moved_sections(self, changeset: Sequence[Edit]) -> None:
        """Turn the ports between a moved box and its neighbours to face.

        A port keeps its side while that side faces the box at the other end
        of its routes (the other box reaches past that edge).  When a move
        leaves an exit or entry facing away, both ends of the link go onto
        the sides between the two boxes, across the widest gap (or the least
        overlap), each where its own stations want it.  A port the user
        placed, or one whose links would want it on different sides, stays
        where it is.
        """
        moved = {
            e.target
            for e in changeset
            if isinstance(e, (MoveSectionEdit, SectionBboxEdit))
        }
        if not moved:
            return
        pinned = {e.target for e in changeset if isinstance(e, MovePortEdit)}
        boxes = {
            sid: Box.of_section(s) for sid, s in self.sections.items() if s.draws_box
        }
        votes: dict[str, set[PortSide]] = {}
        links: dict[tuple[str, str], tuple[str, str]] = {}
        for route in self.plan.routes:
            if not route.is_inter_section:
                continue
            exit_id, entry_id = route.edge.source, route.edge.target
            ex, en = self.ports.get(exit_id), self.ports.get(entry_id)
            if ex is None or en is None:
                continue
            ends = (
                self.stations[exit_id].section_id,
                self.stations[entry_id].section_id,
            )
            if not moved.intersection(ends) or not all(e in boxes for e in ends):
                continue
            source, target = boxes[ends[0]], boxes[ends[1]]
            if _side_faces(ex.side, source, target) and _side_faces(
                en.side, target, source
            ):
                votes.setdefault(exit_id, set()).add(ex.side)
                votes.setdefault(entry_id, set()).add(en.side)
                continue
            toward = _side_toward(source, target)
            votes.setdefault(exit_id, set()).add(toward)
            votes.setdefault(entry_id, set()).add(_opposite(toward))
            links[(exit_id, entry_id)] = ends
        turning = {
            pid
            for pid, sides in votes.items()
            if len(sides) == 1
            and pid not in pinned
            and next(iter(sides)) is not self.ports[pid].side
        }
        for (exit_id, entry_id), (src, tgt) in sorted(links.items()):
            ends_turning = [p for p in (exit_id, entry_id) if p in turning]
            if not ends_turning:
                continue
            places = {pid: self._lane_places(pid) for pid in ends_turning}
            for pid, sid in ((exit_id, src), (entry_id, tgt)):
                if pid not in turning:
                    continue
                side = next(iter(votes[pid]))
                wanted = self._side_place(pid, sid, side, places[pid])
                at = self.seat_on_side(pid, side, boxes[sid], wanted)
                self._put_on_side(pid, side, boxes[sid], at, places[pid])
                turning.discard(pid)
            self._link_ports(exit_id, entry_id)

    def _side_place(
        self, pid: str, section_id: str, side: PortSide, places: Mapping[str, float]
    ) -> Point:
        """Where on *side* port *pid* serves its own stations best.

        On a side running along the section's flow, an entry sits a lead
        upstream of the first station its lines run to and an exit a lead
        downstream of the last they come from, so the lines turn once into
        the flow; on a side across the flow, level with those stations.
        """
        port, station = self.ports[pid], self.stations[pid]
        here = (station.x, station.y)
        inner = [
            self.polylines[i][-1 if at_start else 0]
            for i, at_start, _ in self._ends_at(pid)
            if not self.plan.routes[i].is_inter_section
        ]
        if not inner:
            return here
        graph: Any = self.plan.graph
        flow = FLOW.get(graph.sections[section_id].direction, FLOW["LR"])
        along = 1 - axis_of(side)
        lead = _lead_for(self.plan, places.values()).runway
        coords = [p[along] for p in inner]
        if flow[along]:
            sign = flow[along]
            if port.is_entry:
                place = min(c * sign for c in coords) * sign - sign * lead
            else:
                place = max(c * sign for c in coords) * sign + sign * lead
        else:
            place = sum(coords) / len(coords)
        return with_coord(here, along, place)

    def _link_ports(self, exit_id: str, entry_id: str) -> None:
        """Run the lines from one port to the other as one parallel bundle.

        Facing sides get a straight run, or a step across halfway when the
        ports are not level; sides at right angles get one corner where it
        lies beyond both ports.  Otherwise each end leaves its side straight
        out and the two meet clear of every box (see :func:`_out_of_side`).
        """
        routes = [
            i
            for i, at_start, _ in self._ends_at(exit_id)
            if at_start and self.plan.routes[i].edge.target == entry_id
        ]
        if not routes:
            return
        a = (self.stations[exit_id].x, self.stations[exit_id].y)
        b = (self.stations[entry_id].x, self.stations[entry_id].y)
        oa = OUTWARD[self.ports[exit_id].side]
        ob = OUTWARD[self.ports[entry_id].side]
        k = 0 if oa[0] else 1
        starts = [self.polylines[n][0] for n in routes]
        if oa == (-ob[0], -ob[1]):
            if abs(a[1 - k] - b[1 - k]) < _EPS:
                raw = [a, b]
            else:
                sign = 1.0 if (b[k] - a[k]) > 0 else -1.0
                ends = [p[1 - k] - a[1 - k] for p in starts]
                half = (max(ends) - min(ends)) / 2 if ends else 0.0
                margin = half + EDGE_TO_BUNDLE_CLEARANCE / 2
                reach = (b[k] - a[k]) * sign
                header = self.headers.get(self.stations[entry_id].section_id)
                if header is not None and ob == OUTWARD[PortSide.TOP]:
                    top = header.keepout[1]
                    if a[1] < top < b[1] and (top - a[1]) - margin >= margin:
                        reach = top - a[1]
                mid = a[k] + sign * reach / 2
                raw = [a, with_coord(a, k, mid), with_coord(b, k, mid), b]
        else:
            corner = with_coord(a, k, b[k])
            if (
                dot(oa, ob) == 0
                and dot(_minus(corner, a), oa) > 0
                and dot(_minus(corner, b), ob) > 0
            ):
                raw = [a, corner, b]
            else:
                spread = [dot(_minus(p, a), right_of(oa)) for p in starts]
                stub = EDGE_TO_BUNDLE_CLEARANCE + max(abs(d) for d in spread)
                own = Box.of_section(self.sections[self.stations[exit_id].section_id])
                raw = _out_of_side(
                    [a, b],
                    a,
                    oa,
                    own,
                    self.titled_boxes(),
                    self.ports[entry_id].side,
                    stub,
                )
        with route_style(True):
            path = normalize(raw)
        for i, drawn in zip(routes, _offset_lanes(path, starts), strict=True):
            self.set_polyline(i, drawn)

    def move_junction(self, edit: MoveJunctionEdit, report: _Report) -> None:
        station = self.stations.get(edit.junction)
        if station is None or node_op(station) != MoveJunctionEdit.OP:
            report.skip(edit, f"junction {edit.junction!r} not in this map")
            return
        self._move_node(edit.junction, edit, report)

    def _move_node(
        self,
        node_id: str,
        edit: MoveStationEdit | MovePortEdit | MoveJunctionEdit,
        report: _Report,
    ) -> None:
        station = self.stations[node_id]
        here = (station.x, station.y)
        engine = self.plan.graph.stations[node_id]
        report.applied_or_drifted(
            edit, not points_close((engine.x, engine.y), edit.before, DRIFT_TOLERANCE)
        )
        dx, dy = edit.after[0] - here[0], edit.after[1] - here[1]
        self.translate_station(node_id, dx, dy)
        self.move_route_ends(node_id, dx, dy)

    def move_legend(self, edit: MoveLegendEdit, report: _Report) -> None:
        if not self.plan.show_legend:
            report.skip(edit, "this map draws no legend")
            return
        engine = (self.plan.legend_x, self.plan.legend_y)
        report.applied_or_drifted(
            edit, not points_close(engine, edit.before, DRIFT_TOLERANCE)
        )
        self.legend_xy = edit.after

    def move_logo(self, edit: MoveLogoEdit, report: _Report) -> None:
        refusal = logo_move_refusal(self.plan)
        if refusal is not None:
            report.skip(edit, refusal)
            return
        engine = (self.plan.logo_x, self.plan.logo_y)
        report.applied_or_drifted(
            edit, not points_close(engine, edit.before, DRIFT_TOLERANCE)
        )
        self.logo_xy = edit.after
        self.logo_site = "placed"

    def logo_scale(self, edit: LogoScaleEdit, report: _Report) -> None:
        plan = self.plan
        if logo_box(plan) is None:
            report.skip(edit, "this map draws no logo")
            return
        engine = float(plan.graph.logo_scale)
        report.applied_or_drifted(edit, abs(engine - edit.before) > SCALE_TOLERANCE)
        self.logo_factor = edit.after
        if logo_alone(plan):
            ratio = edit.after / engine
            self.logo_wh = (plan.logo_w * ratio, plan.logo_h * ratio)
        else:
            self.relayout_legend()

    def legend_size(self, edit: LegendSizeEdit, report: _Report) -> None:
        plan = self.plan
        if not plan.show_legend:
            report.skip(edit, "this map draws no legend")
            return
        engine = (plan.legend_w, plan.legend_h)
        report.applied_or_drifted(
            edit, not sizes_close(edit.before, engine, DRIFT_TOLERANCE)
        )
        graph: Any = plan.graph
        w, h = edit.after
        self.legend_size_req = (
            graph.legend_width if w is None else w,
            graph.legend_height if h is None else h,
        )
        self.relayout_legend()

    def legend_overrides(self) -> dict[str, Any]:
        """The graph fields the logo and legend edits change."""
        graph: Any = self.plan.graph
        wanted = {
            "logo_scale": self.logo_factor,
            "legend_width": self.legend_size_req[0],
            "legend_height": self.legend_size_req[1],
        }
        return {k: v for k, v in wanted.items() if getattr(graph, k) != v}

    def relayout_legend(self) -> None:
        plan = self.plan
        self.legend_wh = compute_legend_dimensions(
            cast(Any, with_fields(plan.graph, **self.legend_overrides())),
            cast(Any, plan.theme),
            logo_size=plan.legend_logo_size,
            wrap=plan.legend_wrap,
        )

    def logo_fields(self, origin: Point) -> dict[str, Any]:
        """The plan's logo and title fields once the edits are applied.

        A logo still in the title band keeps its place in the window, as the
        title does, and the title stays beside it when it is resized; one
        moved out of the band leaves the title its place.
        """
        plan = self.plan
        title_x, title_y = plan.title_x, plan.title_y
        logo_x, logo_y = self.logo_xy
        if _left_title_band(plan, self):
            title_x, title_y = _title_origin(
                plan.logo_x, cast(Any, plan.theme).title_font_size, None
            )
        if self.logo_site != "placed":
            if self.logo_wh != (plan.logo_w, plan.logo_h) and logo_alone(plan):
                title_x, title_y = _title_origin(
                    plan.title_x,
                    cast(Any, plan.theme).title_font_size,
                    (logo_x, logo_y, *self.logo_wh),
                )
            logo_x, logo_y = logo_x + origin[0], logo_y + origin[1]
        return {
            "logo_x": logo_x,
            "logo_y": logo_y,
            "logo_w": self.logo_wh[0],
            "logo_h": self.logo_wh[1],
            "logo_site": self.logo_site,
            "title_x": title_x + origin[0],
            "title_y": title_y + origin[1],
            "legend_w": self.legend_wh[0],
            "legend_h": self.legend_wh[1],
        }

    def clear_legend(self, changeset: Sequence[Edit]) -> None:
        """Move an engine-placed legend that edited boxes or lines now run
        under to below the drawing, as the engine does with one that would."""
        if not self.plan.show_legend or any(
            isinstance(e, MoveLegendEdit) for e in changeset
        ):
            return
        size = self.legend_wh

        def covers(
            graph: Any, polylines: Sequence[Sequence[Point]], headers: Any
        ) -> bool:
            routes: Any = [SimpleNamespace(points=p) for p in polylines]
            return _legend_overlaps_content(
                *self.legend_xy, *size, graph, routes, headers
            )

        plan = self.plan
        if covers(self.frozen_graph(), self.polylines, self.headers) and not covers(
            plan.graph, plan.route_polylines, plan.header_placements
        ):
            bottom = max(
                [b.y + b.h for b in self.boxes()]
                + [q[1] for points in self.polylines for q in points]
            )
            self.legend_xy = (self.legend_xy[0], bottom + LEGEND_GAP)

    def label_side(self, edit: LabelSideEdit, report: _Report) -> None:
        station = self.stations.get(edit.station)
        sided = [
            i
            for i in self.labels_of.get(edit.station, ())
            if label_side(self.labels[i]) is not None
        ]
        if station is None or not sided:
            report.skip(edit, f"station {edit.station!r} has no label above or below")
            return
        engine = {label_side(self.plan.labels[i]) for i in sided}
        report.applied_or_drifted(edit, engine != {edit.before})
        offsets = [
            self.plan.station_offsets.get((edit.station, line), 0.0)
            for line in self.plan.graph.station_lines(edit.station)
        ] or [0.0]
        centre = station.y + (min(offsets) + max(offsets)) / 2
        for i in sided:
            if label_side(self.labels[i]) != edit.after:
                self.labels[i] = _mirrored_label(self.labels[i], centre)

    def bundle_order(self, edit: BundleOrderEdit, report: _Report) -> None:
        members = self.plan.bundles.get(edit.bundle)
        if members is None or sorted(members) != sorted(edit.after):
            report.skip(
                edit, f"bundle {edit.bundle!r} with these lines not in this map"
            )
            return
        current = lane_order(self.polylines, members)
        report.applied_or_drifted(edit, current != edit.before)
        lanes = [
            (
                self.polylines[members[line]],
                self.radii[members[line]],
                self.lane[members[line]],
            )
            for line in current
        ]
        for line, (points, radii, lane) in zip(edit.after, lanes, strict=True):
            self.polylines[members[line]] = list(points)
            self.radii[members[line]] = radii
            self.lane[members[line]] = lane
        self.reordered.update(members.values())

    def attach_ends(self) -> None:
        """Keep a line's only route at a node on that node, at its lane's place.

        A lane meets a node at a fixed offset from it (the engine's, for the
        lane the route now occupies), so a route whose end has come apart
        from its node, by an edit that moved one but not the other, has that
        end moved back onto the node.  Where several routes of the line meet,
        :meth:`reconnect_lines` joins them instead.  A station whose lines
        already take its lanes one each, in whatever order, is left alone.
        """
        graph: Any = self.plan.graph
        meeting: dict[tuple[str, str], int] = {}
        for route in self.plan.routes:
            for node in {route.edge.source, route.edge.target}:
                key = (node, route.line_id)
                meeting[key] = meeting.get(key, 0) + 1
        holding: dict[str, bool] = {}
        for i, route in enumerate(self.plan.routes):
            if len(self.polylines[i]) < 2:
                continue
            engine = self.plan.route_polylines[self.lane[i]]
            for node, at_start in (
                (route.edge.source, True),
                (route.edge.target, False),
            ):
                if meeting[(node, route.line_id)] > 1:
                    continue
                if node not in holding:
                    holding[node] = self._holds_its_lanes(node)
                if holding[node]:
                    continue
                was, now = graph.stations[node], self.stations[node]
                lane_end = engine[0] if at_start else engine[-1]
                want = (now.x + lane_end[0] - was.x, now.y + lane_end[1] - was.y)
                end = self.polylines[i][0] if at_start else self.polylines[i][-1]
                dx, dy = want[0] - end[0], want[1] - end[1]
                if math.hypot(dx, dy) < DRIFT_TOLERANCE:
                    continue
                self.move_end(i, at_start, dx, dy)

    def _holds_its_lanes(self, node_id: str) -> bool:
        """Whether station *node_id*'s lines each end on a different one of
        the lanes the engine gives it, wherever the station sits."""
        station = self.stations[node_id]
        if node_op(station) != MoveStationEdit.OP:
            return False
        indices = self.routes_at.get(node_id, ())
        lanes = _lanes_at(self.plan, node_id, indices)
        held: dict[str, set[Point]] = {}
        for i, _, end in self._ends_at(node_id):
            held.setdefault(self.plan.routes[i].line_id, set()).add(
                (round(end[0] - station.x, 2), round(end[1] - station.y, 2))
            )
        if held.keys() != lanes.keys() or any(len(v) != 1 for v in held.values()):
            return False
        ends = sorted(next(iter(v)) for v in held.values())
        places = sorted((round(x, 2), round(y, 2)) for x, y in lanes.values())
        return all(points_close(a, b, _EPS) for a, b in zip(ends, places, strict=True))

    def seat_port_lanes(self) -> None:
        """Give every port its lines side by side across its edge.

        Each line crosses a port at one lane, on the port's edge, and no two
        lines share a lane.  Where the routes at a port break that (ends
        left along the flow or past the edge, two lines on one lane), every
        end there goes to its line's lane at the engine's spacing, and the
        bundle between that port and the next is drawn afresh from its lanes.
        """
        graph: Any = self.plan.graph
        relink: set[tuple[str, str]] = set()
        for pid, port in self.ports.items():
            station = self.stations[pid]
            centre = (station.x, station.y)
            travel = travel_at(port.side, port.is_entry)
            ends = self._ends_at(pid)
            places: dict[str, set[float]] = {}
            off_edge = False
            for i, _, end in ends:
                off_edge |= (
                    abs(dot((end[0] - centre[0], end[1] - centre[1]), travel)) > _EPS
                )
                line = self.plan.routes[i].line_id
                places.setdefault(line, set()).add(
                    round(lane_place(end, centre, travel), 1)
                )
            shared = [p for v in places.values() for p in v]
            if (
                not off_edge
                and all(len(v) == 1 for v in places.values())
                and len(set(shared)) == len(shared)
            ):
                continue
            was = graph.stations[pid]
            was_travel = travel_at(graph.ports[pid].side, port.is_entry)
            for i, at_start, _ in ends:
                drawn = self.plan.route_polylines[self.lane[i]]
                place = lane_place(
                    drawn[0 if at_start else -1], (was.x, was.y), was_travel
                )
                want = at_lane(centre, place, travel)
                end = self.polylines[i][0 if at_start else -1]
                if math.dist(want, end) > _EPS:
                    self.move_end(i, at_start, want[0] - end[0], want[1] - end[1])
                edge = self.plan.routes[i].edge
                if self.plan.routes[i].is_inter_section:
                    relink.add((edge.source, edge.target))
        for exit_id, entry_id in sorted(relink):
            if exit_id in self.ports and entry_id in self.ports:
                self._link_ports(exit_id, entry_id)

    def seat_stations(self) -> None:
        """Put each station back where its lanes meet it.

        A station's marker spans its lines' offsets from it, so a station
        whose lines all stop one step off the engine's offsets, as when a
        saved layout placed it from another edge of its lanes, takes that
        step across the flow.  Lanes in another order, or meeting it at
        different steps, are left as they are.
        """
        graph: Any = self.plan.graph
        for sid, station in list(self.stations.items()):
            if node_op(station) != MoveStationEdit.OP:
                continue
            section = graph.sections.get(station.section_id)
            across = 0 if section and lanes_run_along_x(section.direction) else 1
            engine = graph.stations[sid]
            steps: dict[str, set[float]] = {}
            for i, at_start, end in self._ends_at(sid):
                drawn = self.plan.route_polylines[i]
                if len(drawn) < 2:
                    continue
                was = drawn[0] if at_start else drawn[-1]
                step = (end[across] - (station.x, station.y)[across]) - (
                    was[across] - (engine.x, engine.y)[across]
                )
                steps.setdefault(self.plan.routes[i].line_id, set()).add(round(step, 2))
            found = set().union(*steps.values()) if steps else set()
            if len(found) != 1:
                continue
            step = found.pop()
            if abs(step) < _EPS:
                continue
            self.translate_station(
                sid, step if across == 0 else 0.0, step if across == 1 else 0.0
            )

    def fit_canvas(self, edit: FitCanvasEdit, report: _Report) -> None:
        report.applied_or_drifted(edit, False)
        self.canvas = edit.after

    def reconnect_lines(self) -> None:
        """Make every line meet itself at each node it passes.

        A line runs through a station, port or junction at one place, so
        when edits leave its route ends at a node apart, the ends move
        sideways onto one of them: the widest bundle's (the run the others
        join or leave), then a hand-drawn route's, then a reordered lane's.
        Hand-drawn ends move too, since a line broken at a node is never
        wanted; nodes where no route of the line changed are left as the
        engine drew them.
        """
        width = {i: len(m) for m in self.plan.bundles.values() for i in m.values()}
        groups: dict[tuple[str, str], list[tuple[int, bool]]] = {}
        for i, route in enumerate(self.plan.routes):
            if len(self.polylines[i]) < 2:
                continue
            groups.setdefault((route.edge.source, route.line_id), []).append((i, True))
            groups.setdefault((route.edge.target, route.line_id), []).append((i, False))

        def end_of(i: int, at_start: bool) -> Point:
            points = self.polylines[i]
            return points[0] if at_start else points[-1]

        for ends in groups.values():
            if len(ends) < 2 or not any(self._changed(i) for i, _ in ends):
                continue
            lead = max(
                ends,
                key=lambda e: (
                    width.get(e[0], 1),
                    e[0] in self.explicit,
                    e[0] in self.reordered,
                ),
            )
            target = end_of(*lead)
            for i, at_start in ends:
                if (i, at_start) == lead:
                    continue
                points = self.polylines[i]
                end = end_of(i, at_start)
                inner = points[1] if at_start else points[-2]
                dx, dy = normal_offset(
                    inner, end, (target[0] - end[0], target[1] - end[1])
                )
                if math.hypot(dx, dy) < _EPS:
                    continue
                route = self.plan.routes[i]
                self.move_end(i, at_start, dx, dy)

    def _changed(self, i: int) -> bool:
        return not polylines_close(tuple(self.polylines[i]), self.base(i))

    def base(self, i: int) -> tuple[Point, ...]:
        """Route *i* as the engine drew it, moved with any section it rode in."""
        sx, sy = self.shift[i]
        return tuple((x + sx, y + sy) for x, y in self.plan.route_polylines[i])

    def shift_header(self, section_id: str, dx: float, dy: float) -> None:
        header = self.headers.get(section_id)
        if header is not None:
            self.headers[section_id] = _translated_header(header, dx, dy)

    def move_end(self, i: int, at_start: bool, dx: float, dy: float) -> None:
        """Move one end of route *i*, keeping the route in the map's style."""
        with route_style(self.plan.routes[i].is_inter_section):
            self.set_polyline(i, moved_endpoint(self.polylines[i], at_start, dx, dy))

    def route_shape(self, edit: RouteShapeEdit, report: _Report) -> None:
        index = self.plan.route_index.get(edit.route)
        if index is None:
            report.skip(edit, f"route {edit.route!r} not in this map")
            return
        engine_points = tuple(self.plan.route_polylines[index])
        report.applied_or_drifted(
            edit, not polylines_close(engine_points, edit.before, DRIFT_TOLERANCE)
        )
        self.set_polyline(index, edit.after)
        self.explicit.add(index)

    def grow_sections(self, resized: set[str]) -> None:
        """Grow each box a hand edit pushed stations out of.

        The stations keep the clearance from each edge that the engine gave
        them.  A box the user resized is theirs, so it is left as set.
        """
        engine: Any = self.plan.graph
        for section_id, section in self.sections.items():
            if section_id in resized or not section.draws_box:
                continue
            members = [
                st.id
                for st in engine.stations.values()
                if st.section_id == section_id and node_op(st) == MoveStationEdit.OP
            ]
            if not members:
                continue
            old = Box.of_section(engine.sections[section_id])
            engine_xy = [(engine.stations[m].x, engine.stations[m].y) for m in members]
            now_xy = [(self.stations[m].x, self.stations[m].y) for m in members]
            pad_l = min(x for x, _ in engine_xy) - old.x
            pad_t = min(y for _, y in engine_xy) - old.y
            pad_r = old.x + old.w - max(x for x, _ in engine_xy)
            pad_b = old.y + old.h - max(y for _, y in engine_xy)
            box = Box.of_section(section)
            left = min(box.x, min(x for x, _ in now_xy) - pad_l)
            top = min(box.y, min(y for _, y in now_xy) - pad_t)
            right = max(box.x + box.w, max(x for x, _ in now_xy) + pad_r)
            bottom = max(box.y + box.h, max(y for _, y in now_xy) + pad_b)
            if (left, top, right, bottom) == (
                box.x,
                box.y,
                box.x + box.w,
                box.y + box.h,
            ):
                continue
            self.sections[section_id] = with_fields(
                section,
                bbox_x=left,
                bbox_y=top,
                bbox_w=right - left,
                bbox_h=bottom - top,
            )
            self.shift_header(section_id, left - box.x, top - box.y)

    def clear_corridors(self) -> None:
        """Keep the runs between sections clear of the boxes either side.

        A run the user has not shaped keeps the offset from the middle of its
        gap that the engine gave it, so it follows a box that moves or
        resizes beside it.  Every run keeps the engine's clearance from the
        box edges either side, capped at the clearance it had in the engine's
        layout, so a map whose boxes did not move keeps every run in place.
        A bundle moves as one, and is left as drawn when its gap is closed
        or too narrow to hold it.
        """
        boxes = {
            sid: Box.of_section(s) for sid, s in self.sections.items() if s.draws_box
        }
        engine_boxes = {
            sid: Box.of_section(s)
            for sid, s in self.plan.graph.sections.items()
            if s.draws_box
        }
        runs = [
            run
            for i, route in enumerate(self.plan.routes)
            if route.is_inter_section
            for run in _corridor_runs(self.polylines[i], i)
        ]
        for group in _bundled_runs(runs, _lane_spread(self.plan)):
            pulls: list[float] = []
            lower, upper = -math.inf, math.inf
            for run in group:
                engine = self._engine_run(run)
                sides = None if engine is None else _sides(engine_boxes, engine)
                before, after = _gap(boxes, run, sides)
                if before >= after:
                    break
                near = far = EDGE_TO_BUNDLE_CLEARANCE
                if engine is not None:
                    was_before, was_after = _gap(engine_boxes, engine, sides)
                    near = min(near, engine.across - was_before)
                    far = min(far, was_after - engine.across)
                    middle = (before + after) / 2
                    was_middle = (was_before + was_after) / 2
                    if run.route not in self.explicit and math.isfinite(
                        middle - was_middle
                    ):
                        pulls.append(middle + engine.across - was_middle - run.across)
                lower = max(lower, before + near - run.across)
                upper = min(upper, after - far - run.across)
            else:
                if lower > upper:
                    continue
                pull = sum(pulls) / len(pulls) if pulls else 0.0
                self._move_runs(group, min(max(pull, lower), upper))

    def _move_runs(self, group: list[_Run], delta: float) -> None:
        """Move every run of *group* *delta* across, unless a leg would fold."""
        if abs(delta) < _EPS:
            return
        moves = []
        for run in group:
            points = self.polylines[run.route]
            for k, other in (
                (run.index, run.index - 1),
                (run.index + 1, run.index + 2),
            ):
                moved = _slid_corner(
                    points[k],
                    points[other],
                    run.across_axis,
                    delta,
                    self._end_leg_side(run.route, other, run.across_axis),
                )
                if moved is None:
                    return
                moves.append((run.route, k, moved))
        for route, k, moved in moves:
            self.polylines[route][k] = moved

    def _end_leg_side(self, route: int, other: int, axis: int) -> float | None:
        """The side of the route's end *other* that the engine put its corner on.

        Only for a square end leg; None for an interior point or a diagonal.
        """
        points, engine = self.polylines[route], self.plan.route_polylines[route]
        if other == 0:
            corner, end = engine[1], engine[0]
        elif other == len(points) - 1:
            corner, end = engine[-2], engine[-1]
        else:
            return None
        if abs(corner[1 - axis] - end[1 - axis]) >= _EPS:
            return None
        return math.copysign(1.0, corner[axis] - end[axis])

    def _engine_run(self, run: _Run) -> _Run | None:
        """The engine's own run that *run* is, if the edits only moved it."""
        sx, sy = self.shift[run.route]
        offset = sx if run.across_axis == 0 else sy
        for engine in _corridor_runs(self.plan.route_polylines[run.route], run.route):
            if (
                engine.across_axis == run.across_axis
                and abs(engine.across + offset - run.across) < _EPS
            ):
                return engine
        return None

    def enforce_rules(self, report: _Report) -> None:
        """Hold every route an edit reshaped to the rules in ``edits.rules``.

        A route only translated whole (inside a moved section) keeps the
        engine's shape.  Reshaped routes are normalised, bundles whose every
        lane was reshaped are rebuilt as parallel offsets of one lane, and a
        reshaped route drawn through a station it does not serve is reported.
        """
        changed = []
        bases = []
        for i, points in enumerate(self.polylines):
            base = self.base(i)
            bases.append(base)
            if polylines_close(tuple(points), base):
                continue
            changed.append(i)
            keep = frozenset(zip(base, base[1:], strict=False))
            with route_style(self.plan.routes[i].is_inter_section):
                self.set_polyline(i, normalize(points, keep))
        moved = set(changed)
        for members in self.plan.bundles.values():
            lanes = list(members.values())
            if len(lanes) > 1 and moved.intersection(lanes):
                fixed = [i for i in lanes if i not in moved]
                self.rebuild_bundle(lanes, fixed[0] if fixed else None)
        self.align_fans(changed, bases)
        for members in self.plan.bundles.values():
            lanes = list(members.values())
            if moved.intersection(lanes):
                self.nest_corners(lanes)
        graph: Any = self.plan.graph
        visible = [
            (sid, (st.x, st.y))
            for sid, st in self.stations.items()
            if node_op(st) == MoveStationEdit.OP
        ]
        for i in changed:
            route = self.plan.routes[i]
            ends = {route.edge.source, route.edge.target}
            others = [
                (sid, xy)
                for sid, xy in visible
                if sid not in ends and route.line_id not in graph.station_lines(sid)
            ]
            for sid in crossed_stations(self.polylines[i], others):
                report.warnings.append(
                    f"the {route.line_id} line runs through station {sid!r}"
                )

    def align_fans(self, changed: list[int], bases: list[tuple[Point, ...]]) -> None:
        """Line up the transitions of the routes leaving or joining each node.

        Only an end whose transition a rule moved is aligned; an end that kept
        the engine's transition is left as drawn.  A moved transition takes
        its distance from the node from the node's other routes: untouched
        ones on the same line first, then untouched ones on any line.  When
        every route there was reshaped, they share the tightest of their own
        distances, which is how the engine tucks a split or merge against its
        node.  The lanes of a bundle are no one's siblings among themselves
        and shift as one, so their spacing holds.  A route the user shaped
        directly keeps its shape.
        """
        reshaped = set(changed)
        bundle_of = {
            i: bid
            for bid, members in self.plan.bundles.items()
            for i in members.values()
        }
        groups: dict[tuple[str, bool], list[int]] = {}
        for i, route in enumerate(self.plan.routes):
            groups.setdefault((route.edge.source, True), []).append(i)
            groups.setdefault((route.edge.target, False), []).append(i)
        for (_node, at_start), members in groups.items():
            found = {
                i: t
                for i in members
                if (t := transition_at(self.polylines[i], at_start)) is not None
            }
            movable = [
                i
                for i in members
                if i in reshaped
                and i not in self.explicit
                and i in found
                and not _same_transition(found[i], transition_at(bases[i], at_start))
            ]
            done: set[int] = set()
            for i in movable:
                if i in done:
                    continue
                unit = [j for j in movable if j == i or _bundled(bundle_of, i, j)]
                done.update(unit)
                mine = found[i]
                matching = {
                    j: t[1]
                    for j, t in found.items()
                    if j != i
                    and not _bundled(bundle_of, i, j)
                    and t[0] == mine[0]
                    and t[1] * mine[1] > 0
                }
                fixed = {j: o for j, o in matching.items() if j not in movable}
                target = _same_line_offset(self.plan.routes, fixed, i)
                if target is None and fixed:
                    offsets = sorted(fixed.values())
                    target = offsets[len(offsets) // 2]
                elif target is None and matching:
                    target = min([mine[1], *matching.values()], key=abs)
                elif target is None:
                    continue
                shift = target - mine[1]
                same = {j: _same_line_offset(self.plan.routes, fixed, j) for j in unit}
                if None in same.values():
                    own = {j: found[j][1] + shift for j in unit}
                else:
                    own = {j: o for j, o in same.items() if o is not None}
                aligned = [
                    aligned_transition(self.polylines[j], at_start, own[j])
                    for j in unit
                ]
                if all(a is not None for a in aligned):
                    for j, a in zip(unit, aligned, strict=True):
                        assert a is not None
                        self.set_polyline(j, a)

    def nest_corners(self, lanes: list[int]) -> None:
        """Give a bundle's lanes concentric corners.

        At each corner the innermost lane takes the base radius and every
        other lane adds its distance from it, so the lanes keep their spacing
        round the bend instead of pinching or gapping.
        """
        shapes = [self.polylines[i] for i in lanes]
        if len({len(p) for p in shapes}) != 1 or len(shapes[0]) < 3:
            return
        base = active_curve_radius()
        radii: list[list[float]] = [[] for _ in lanes]
        for k in range(1, len(shapes[0]) - 1):
            ref = shapes[0]
            u = (ref[k][0] - ref[k - 1][0], ref[k][1] - ref[k - 1][1])
            v = (ref[k + 1][0] - ref[k][0], ref[k + 1][1] - ref[k][1])
            length = math.hypot(*u) or 1.0
            turn = u[0] * v[1] - u[1] * v[0]
            side = 1.0 if turn > 0 else -1.0
            inward = (-u[1] / length * side, u[0] / length * side)
            depth = [inward[0] * p[k][0] + inward[1] * p[k][1] for p in shapes]
            deepest = max(depth)
            for lane_radii, d in zip(radii, depth, strict=True):
                lane_radii.append(base + deepest - d)
        for i, lane_radii in zip(lanes, radii, strict=True):
            self.radii[i] = tuple(lane_radii)

    def rebuild_bundle(self, lanes: list[int], reference: int | None) -> None:
        """Redraw a bundle's lanes as parallel offsets of one lane.

        The reference is an untouched lane when there is one, else the middle
        lane, and a lane the user drew by hand keeps its shape.  Each lane
        keeps its own end points, which may sit further along their runs than
        the reference's; a lane whose ends no longer sit at its offset from
        the reference (the bundle closes up or opens out along the way) keeps
        its own shape.
        """
        if any(len(self.polylines[i]) < 2 for i in lanes):
            return
        ordered = sorted(
            lanes,
            key=lambda i: lateral_offset(self.polylines[lanes[0]], self.polylines[i]),
        )
        if reference is None:
            reference = ordered[len(ordered) // 2]
        base = self.polylines[reference]
        if len(base) < 2:
            return
        for i in ordered:
            if i == reference or i in self.explicit:
                continue
            lane = self.polylines[i]
            redrawn = _offset_lane(base, lane[0], lane[-1], lateral_offset(base, lane))
            if redrawn is not None:
                self.set_polyline(i, redrawn)

    def frozen_graph(self) -> Any:
        return with_fields(
            self.plan.graph,
            stations=FrozenMap(tuple(self.stations.items())),
            sections=FrozenMap(tuple(self.sections.items())),
            ports=FrozenMap(tuple(self.ports.items())),
        )


@dataclass(frozen=True)
class _Run:
    """A straight run of a route between two corners: ``index`` to ``index + 1``."""

    route: int
    index: int
    across_axis: int
    across: float
    lo: float
    hi: float


def _corridor_runs(points: Sequence[Point], route: int) -> list[_Run]:
    """The straight interior runs of a polyline that can move across.

    Each end of the run turns square or onto a 45-degree diagonal; moving
    the run across stretches a square turn's leg and slides a diagonal's
    corner along it, so no angle changes.
    """
    runs = []
    for k in range(1, len(points) - 2):
        a, b = points[k], points[k + 1]
        for along in (0, 1):
            across = 1 - along
            if abs(a[across] - b[across]) >= _EPS or abs(a[along] - b[along]) < _EPS:
                continue
            prev, nxt = points[k - 1], points[k + 2]
            if _turns_off(prev, a, along) and _turns_off(nxt, b, along):
                runs.append(
                    _Run(
                        route,
                        k,
                        across,
                        a[across],
                        min(a[along], b[along]),
                        max(a[along], b[along]),
                    )
                )
    return runs


def _turns_off(other: Point, corner: Point, along: int) -> bool:
    """Whether the leg from *corner* to *other* leaves a run along *along*
    square or at 45 degrees."""
    d_along = abs(other[along] - corner[along])
    d_across = abs(other[1 - along] - corner[1 - along])
    return d_across >= _EPS and (d_along < _EPS or abs(d_along - d_across) < _EPS)


def _slid_corner(
    corner: Point, other: Point, axis: int, delta: float, sign: float | None = None
) -> Point | None:
    """*corner* moved *delta* along *axis*, keeping its leg to *other* on its line.

    None when the leg has no length, would shrink to nothing or would turn
    back on itself.  A
    square leg given *sign*, the side of *other* its corner belongs on, may
    instead cross *other* to land on that side, unfolding a leg that a moved
    box left pointing the wrong way.
    """
    leg = (corner[0] - other[0], corner[1] - other[1])
    if math.hypot(*leg) < _EPS:
        return None
    if sign is not None and abs(leg[1 - axis]) < _EPS:
        across = corner[axis] + delta - other[axis]
        if across * sign < _EPS:
            return None
        return (
            (corner[0] + delta, corner[1])
            if axis == 0
            else (corner[0], corner[1] + delta)
        )
    t = 1 + delta / leg[axis]
    if t < _EPS:
        return None
    return (other[0] + t * leg[0], other[1] + t * leg[1])


def _bundled_runs(runs: list[_Run], spread: float) -> list[list[_Run]]:
    """*runs* grouped into the bundles they run in.

    Parallel runs sharing a corridor along their length, each within a lane
    spread of the next, are one bundle.
    """
    graph: nx.Graph[int] = nx.Graph()
    graph.add_nodes_from(range(len(runs)))
    for i, r in enumerate(runs):
        for j in range(i):
            s = runs[j]
            if (
                r.across_axis == s.across_axis
                and abs(r.across - s.across) <= spread + _EPS
                and spans_share_corridor(r.lo, r.hi, s.lo, s.hi)
            ):
                graph.add_edge(i, j)
    return [
        [runs[i] for i in sorted(component)]
        for component in nx.connected_components(graph)
    ]


def _spans(box: Box, run: _Run) -> tuple[tuple[float, float], tuple[float, float]]:
    """*box*'s extent along *run* and across it."""
    x, y = (box.x, box.x + box.w), (box.y, box.y + box.h)
    return (x, y) if run.across_axis == 1 else (y, x)


def _sides(boxes: Mapping[str, Box], run: _Run) -> dict[str, bool]:
    """For each box alongside *run*, whether it lies before the run across it."""
    sides = {}
    for sid, box in boxes.items():
        (along0, along1), (across0, across1) = _spans(box, run)
        if along1 <= run.lo + _EPS or along0 >= run.hi - _EPS:
            continue
        sides[sid] = (across0 + across1) / 2 <= run.across
    return sides


def _gap(
    boxes: Mapping[str, Box], run: _Run, sides: Mapping[str, bool] | None
) -> tuple[float, float]:
    """The nearest box edges either side of *run*, across it.

    A box counts on the side *sides* gives it, the side it lay on in the
    engine's layout, so a box moved or grown over the run keeps the run on
    the side it started; a box with no recorded side counts on the side its
    middle is on.  Infinite on a side with no box.
    """
    own = _sides(boxes, run)
    before, after = -math.inf, math.inf
    for sid, side in own.items():
        (_, _), (across0, across1) = _spans(boxes[sid], run)
        if sides is not None and sid in sides:
            side = sides[sid]
        if side:
            before = max(before, across1)
        else:
            after = min(after, across0)
    return before, after


def _canonical(plan: RenderPlan, edits: Iterable[Edit]) -> tuple[Edit, ...]:
    """Canonicalise *edits*, pinning nodes only where a moved section carries."""
    edits = list(edits)
    moved = [e.target for e in canonicalize(edits) if isinstance(e, MoveSectionEdit)]
    carried: set[str] = set()
    for section_id in moved:
        carried |= carried_nodes(plan, section_id)
    return canonicalize(
        edits, still=lambda e: isinstance(e, NODE_MOVES) and e.target in carried
    )


@dataclass(frozen=True)
class _Lead:
    """A port bundle's corner radius and width.  Its straight lead into the
    side is at least ``least`` (the outermost lane's turn) and ``runway``
    where there is room."""

    radius: float
    spread: float

    @property
    def least(self) -> float:
        return self.radius + self.spread

    @property
    def runway(self) -> float:
        return 2 * self.radius + self.spread


def _lead_for(plan: RenderPlan, places: Iterable[float]) -> _Lead:
    spread = list(places) or [0.0]
    return _Lead(_plan_radius(plan), max(spread) - min(spread))


@dataclass(frozen=True)
class _Approach:
    """The kept part of a route into a side, the corner it turns off from,
    the run before it and the turn's room that run keeps."""

    kept: list[Point]
    corner: Point
    run_start: Point
    turn: float


def _approach(
    points: Sequence[Point], lane: Point, outward: Point, lead: _Lead
) -> _Approach:
    """How a route ending at a port reaches *lane* on the port's side.

    It keeps its runs up to the last one along the side's normal.  A route
    with none turns off its own first leg level with *lane*, or a few turns'
    room out, so its node is never the corner; the run after that corner
    keeps two turns' room plus the bundle's width.
    """
    other = 1 if outward[0] else 0
    head = _side_head(points, outward)
    if len(head) > 1:
        return _Approach(head[:-1], head[-1], head[-2], lead.radius)
    start = head[0]
    reach = _side_level(points, outward) - start[other]
    wanted = lane[other] - start[other]
    if wanted * reach > 0 and abs(wanted) >= MIN_TURN_ROOM:
        reach = wanted
    corner = with_coord(start, other, start[other] + reach)
    return _Approach([start, corner], corner, corner, 2 * lead.radius + lead.spread)


def _into_side(
    points: Sequence[Point], lane: Point, outward: Point, lead: _Lead
) -> list[Point]:
    """A route inside a section redrawn to end at *lane* on a port's side.

    It turns off its approach (see :func:`_approach`) onto a straight lead
    of the bundle's runway, or its least lead where the box is short, and
    steps across to *lane* on a 45-degree diagonal slid back along its last
    run, or square where the step is too tall.  A box too shallow for either
    gets a square step as deep as it allows.
    """
    other = 1 if outward[0] else 0
    way = _approach(points, lane, outward, lead)
    corner = way.corner
    rise = abs(lane[other] - corner[other])
    with route_style(False):
        if rise < _EPS:
            return normalize([*way.kept, lane])
        for runway in (lead.runway, lead.least):
            end = (lane[0] - outward[0] * runway, lane[1] - outward[1] * runway)
            back = dot(_minus(end, way.run_start), outward) - way.turn
            if back >= rise or (back >= 0 and rise >= 2 * lead.radius):
                step = rise if back >= rise else 0.0
                at = (end[0] - outward[0] * step, end[1] - outward[1] * step)
                level = with_coord(at, other, corner[other])
                return normalize([*_upto(way.kept, level, outward), end, lane])
        depth = max(dot(_minus(lane, corner), outward) - lead.least, 0.0)
        drop = (corner[0] + outward[0] * depth, corner[1] + outward[1] * depth)
        return normalize([*way.kept, drop, with_coord(drop, other, lane[other]), lane])


def _side_shortfall(
    points: Sequence[Point], lane: Point, outward: Point, lead: _Lead
) -> float:
    """How much further out *lane*'s side must lie for :func:`_into_side` to
    reach it with every turn formed and the least lead; 0 when it has room."""
    other = 1 if outward[0] else 0
    way = _approach(points, lane, outward, lead)
    rise = abs(lane[other] - way.corner[other])
    if rise < _EPS:
        need = dot(way.corner, outward) + lead.least
    else:
        step = 0.0 if rise >= 2 * lead.radius else rise
        need = dot(way.run_start, outward) + way.turn + step + lead.least
    return max(need - dot(lane, outward), 0.0)


def _plan_radius(plan: RenderPlan) -> float:
    """The radius the map's routes turn corners with."""
    graph: Any = plan.graph
    with graph_radius_context(graph):
        return active_curve_radius()


def _upto(kept: Sequence[Point], at: Point, outward: Point) -> list[Point]:
    """*kept* carried on along *outward* to *at*, when *at* lies beyond it."""
    out = list(kept)
    if dot((at[0] - out[-1][0], at[1] - out[-1][1]), outward) > _EPS:
        out.append(at)
    return out


def _side_head(points: Sequence[Point], outward: Point) -> list[Point]:
    """The part of a route kept when it is redrawn into a port on a side.

    *points* end at the port.  The route keeps everything up to the end of
    its last run along the side's normal; a route with no such run keeps
    only its start.
    """
    other = 1 if outward[0] else 0
    kept = list(points[:-1])
    k = len(kept) - 1
    while k >= 1 and abs(kept[k - 1][other] - kept[k][other]) >= _EPS:
        k -= 1
    return kept[: k + 1]


_FIRST_LEG_ROOM = 3 * MIN_TURN_ROOM


def _side_level(points: Sequence[Point], outward: Point) -> float:
    """Across a side's normal, where a route redrawn into it arrives.

    That is the level of its last run toward the side, or for a route with
    none, a turn's room along its own first leg from its start.
    """
    other = 1 if outward[0] else 0
    head = _side_head(points, outward)
    if len(head) > 1:
        return head[-1][other]
    start, nxt = points[0], points[1]
    step = nxt[other] - start[other]
    sign = 1.0 if step >= 0 else -1.0
    return start[other] + sign * _FIRST_LEG_ROOM


def _side_faces(side: PortSide, own: Box, other: Box) -> bool:
    """Whether *other* reaches past *own*'s edge on *side*."""
    return edge_coord(other, side) > edge_coord(own, side)


def _side_toward(own: Box, other: Box) -> PortSide:
    """The side of *own* across the widest gap to *other*, or the least overlap."""
    return max(
        (PortSide.RIGHT, PortSide.LEFT, PortSide.BOTTOM, PortSide.TOP),
        key=lambda side: -edge_coord(own, side) - edge_coord(other, _opposite(side)),
    )


def _opposite(side: PortSide) -> PortSide:
    return side_of((-OUTWARD[side][0], -OUTWARD[side][1]))


def _out_of_side(
    points: Sequence[Point],
    lane: Point,
    outward: Point,
    own: Box,
    boxes: Sequence[Box],
    far_side: PortSide | None,
    stub: float,
) -> list[Point]:
    """A route leaving a port at *lane* straight out of its side.

    The route leaves by at least *stub* and never crosses its own box.  In
    order of preference it is one corner onto its far end, a stub joining
    a run of its old path that carries on away from the box, or a stub
    joined by one or two corners to the far end's own stub (for a port on
    *far_side*, which the route enters square), the fewest corners and then
    the shortest first.  A path clear of every box beats one clear only of
    its own.
    """
    axis = 0 if outward[0] else 1
    other = 1 - axis
    far = points[-1]
    tip = (lane[0] + outward[0] * stub, lane[1] + outward[1] * stub)
    into = None if far_side is None else OUTWARD[far_side]
    approach = (
        far if into is None else (far[0] + into[0] * stub, far[1] + into[1] * stub)
    )
    preferred: list[list[Point]] = []
    elbow = with_coord(lane, axis, far[axis])
    if dot(_minus(elbow, lane), outward) >= stub:
        preferred.append([lane, elbow, far])
    for j in range(1, len(points)):
        a, b = points[j - 1], points[j]
        join = with_coord(tip, other, a[other])
        if abs(a[other] - b[other]) < _EPS and dot(_minus(b, join), outward) > _EPS:
            preferred.append([lane, tip, join, *points[j:]])
    ends = [own, *(b for b in boxes if _on_edge(far, b))]
    framed = [*ends, *(b for b in boxes if any(_meets(b, e) for e in ends))]
    connectors: list[list[Point]] = []
    for k in (0, 1):
        levels = {tip[k], approach[k], (tip[k] + approach[k]) / 2}
        for box in framed:
            lo, hi = span_along(box, k)
            levels |= {lo - stub, hi + stub}
        for m in sorted(levels):
            connectors.append(
                [
                    lane,
                    tip,
                    with_coord(tip, k, m),
                    with_coord(approach, k, m),
                    approach,
                    far,
                ]
            )
    shaped = [normalize(raw) for raw in preferred]
    shaped += sorted(
        (normalize(raw) for raw in connectors),
        key=lambda p: (
            len(p),
            sum(math.dist(a, b) for a, b in zip(p, p[1:], strict=False)),
        ),
    )
    paths = [p for p in shaped if len(p) >= 2 and _leaves_and_arrives(p, outward, into)]
    for clear_of in (boxes, [own]):
        for path in paths:
            if not polyline_hits_boxes(path, clear_of):
                return path
    return normalize([lane, tip, far])


def _meets(a: Box, b: Box) -> bool:
    """Whether boxes *a* and *b* overlap or touch."""
    return (
        a.x <= b.x + b.w + _EPS
        and b.x <= a.x + a.w + _EPS
        and a.y <= b.y + b.h + _EPS
        and b.y <= a.y + a.h + _EPS
    )


def _on_edge(point: Point, box: Box) -> bool:
    """Whether *point* lies on an edge of *box*."""
    x, y = point
    inside = (
        box.x - _EPS <= x <= box.x + box.w + _EPS
        and box.y - _EPS <= y <= box.y + box.h + _EPS
    )
    return (
        inside
        and min(
            abs(x - box.x),
            abs(x - box.x - box.w),
            abs(y - box.y),
            abs(y - box.y - box.h),
        )
        < 1.0
    )


def _minus(a: Point, b: Point) -> Point:
    return (a[0] - b[0], a[1] - b[1])


def _leaves_and_arrives(
    path: Sequence[Point], outward: Point, into: Point | None
) -> bool:
    """Whether *path* leaves square along *outward*, never doubles back, and
    arrives square travelling against *into* (a port side's outward)."""
    legs = [_minus(b, a) for a, b in zip(path, path[1:], strict=False)]
    first, last = legs[0], legs[-1]
    if dot(first, outward) <= _EPS or abs(dot(first, right_of(outward))) > _EPS:
        return False
    if any(dot(u, v) < -_EPS for u, v in zip(legs, legs[1:], strict=False)):
        return False
    if into is None:
        return True
    return dot(last, into) < -_EPS and abs(dot(last, right_of(into))) < _EPS


def _offset_lanes(path: Sequence[Point], starts: Sequence[Point]) -> list[list[Point]]:
    """A lane of *path* for each of *starts*, offset to run through it."""
    out = []
    for start in starts:
        d = lateral_offset(path, [start])
        out.append(offset_polyline(path, d) if abs(d) > _EPS else list(path))
    return out


# A port slides along its side in steps of this many px, at most this many
# steps either way, to clear the rows of its section's stations.
_ROW_CLEAR_STEP = 4.0
_ROW_CLEAR_STEPS = 40


def _seat_on_side(
    box: Box,
    side: PortSide,
    at: Point,
    spread: float,
    rows: Sequence[float],
    blocked: Sequence[tuple[float, float]] = (),
) -> Point:
    """*at* put onto *side* of *box*, a bundle of *spread*'s edge clearance
    in from either corner and more than the station-as-elbow gap from every
    station row in *rows*, moving as little as it can; clear of every span in
    *blocked* too, where the side has room for that."""
    along = 1 - axis_of(side)
    point = onto_side(box, side, at)
    lo, hi = span_along(box, along)
    margin = EDGE_TO_BUNDLE_CLEARANCE + spread / 2
    if hi - lo < 2 * margin:
        place = (lo + hi) / 2
    else:
        place = min(max(point[along], lo + margin), hi - margin)
    for spans, inset in ((blocked, margin), ((), 0.0)):
        for step in range(_ROW_CLEAR_STEPS):
            for candidate in (
                place - step * _ROW_CLEAR_STEP,
                place + step * _ROW_CLEAR_STEP,
            ):
                if (
                    lo + inset <= candidate <= hi - inset
                    and lo < candidate < hi
                    and all(abs(candidate - r) > _STATION_ELBOW_GAP for r in rows)
                    and all(not a - margin < candidate < b + margin for a, b in spans)
                ):
                    return with_coord(point, along, candidate)
    return with_coord(point, along, place)


def _translated_header(header: FrozenRecord, dx: float, dy: float) -> FrozenRecord:
    kx0, ky0, kx1, ky1 = header.keepout
    return with_fields(
        header,
        badge_cx=header.badge_cx + dx,
        badge_cy=header.badge_cy + dy,
        label_x=header.label_x + dx,
        label_y=header.label_y + dy,
        keepout=(kx0 + dx, ky0 + dy, kx1 + dx, ky1 + dy),
    )


def _off_line(p: Point, a: Point, b: Point) -> float:
    """How far *p* lies off the infinite line through *a* and *b*."""
    length = math.dist(a, b)
    if length == 0:
        return math.dist(p, a)
    return abs((b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])) / length


def _same_line_offset(
    routes: Sequence[Any], fixed: Mapping[int, float], lane: int
) -> float | None:
    """The transition offset of an untouched sibling on *lane*'s own line."""
    line = routes[lane].line_id
    offsets = sorted(o for j, o in fixed.items() if routes[j].line_id == line)
    return offsets[len(offsets) // 2] if offsets else None


def _same_transition(a: tuple[int, float] | None, b: tuple[int, float] | None) -> bool:
    return a is not None and b is not None and a[0] == b[0] and abs(a[1] - b[1]) < 0.5


def _bundled(bundle_of: Mapping[int, str], i: int, j: int) -> bool:
    return i in bundle_of and bundle_of.get(j) == bundle_of[i]


def _map_with(mapping: FrozenMap, **changes: Any) -> FrozenMap:
    """*mapping* with *changes* applied, new keys after the existing ones."""
    kept = tuple((k, changes.pop(k, v)) for k, v in mapping.entries)
    return FrozenMap(kept + tuple(changes.items()))


def _translated_label(label: FrozenRecord, dx: float, dy: float) -> FrozenRecord:
    changes: dict[str, Any] = {"x": label.x + dx, "y": label.y + dy}
    if label.obstacle_bbox is not None:
        x0, y0, x1, y1 = label.obstacle_bbox
        changes["obstacle_bbox"] = (x0 + dx, y0 + dy, x1 + dx, y1 + dy)
    return with_fields(label, **changes)


def _mirrored_label(label: FrozenRecord, centre_y: float) -> FrozenRecord:
    """*label* hung on the other side of a marker centred at *centre_y*."""
    changes: dict[str, Any] = {"y": 2 * centre_y - label.y, "above": not label.above}
    if label.obstacle_bbox is not None:
        x0, y0, x1, y1 = label.obstacle_bbox
        changes["obstacle_bbox"] = (x0, 2 * centre_y - y1, x1, 2 * centre_y - y0)
    return with_fields(label, **changes)


def _content_extent(work: _Working) -> tuple[float, float]:
    xs, ys = _content_coords(work, high=True)
    return (max(xs, default=0.0), max(ys, default=0.0))


def _content_origin(work: _Working) -> Point:
    xs, ys = _content_coords(work, high=False)
    return (min(xs, default=0.0), min(ys, default=0.0))


def _content_coords(work: _Working, *, high: bool) -> tuple[list[float], list[float]]:
    """The far (or near) edges of everything drawn, as x and y lists."""
    xs: list[float] = []
    ys: list[float] = []
    for section in work.sections.values():
        if section.draws_box:
            xs.append(section.bbox_x + (section.bbox_w if high else 0.0))
            ys.append(section.bbox_y + (section.bbox_h if high else 0.0))
    for points in work.polylines:
        xs.extend(x for x, _ in points)
        ys.extend(y for _, y in points)
    for label in work.labels:
        if label.obstacle_bbox is not None:
            box = label.obstacle_bbox
            xs.append(box[2] if high else box[0])
            ys.append(box[3] if high else box[1])
    for header in work.headers.values():
        xs.append(header.keepout[2] if high else header.keepout[0])
        ys.append(header.keepout[3] if high else header.keepout[1])
    if work.plan.show_legend:
        xs.append(work.legend_xy[0] + (work.legend_wh[0] if high else 0.0))
        ys.append(work.legend_xy[1] + (work.legend_wh[1] if high else 0.0))
    if work.logo_site == "placed":
        xs.append(work.logo_xy[0] + (work.logo_wh[0] if high else 0.0))
        ys.append(work.logo_xy[1] + (work.logo_wh[1] if high else 0.0))
    for block in work.plan.text_blocks:
        xs.append(block.x + (block.w if high else 0.0))
        ys.append(block.y + (block.h if high else 0.0))
    return xs, ys


def _left_title_band(plan: RenderPlan, work: _Working) -> bool:
    """Whether *work* has moved a logo *plan* drew in the title band."""
    return plan.logo_site == "title" and work.logo_site == "placed"


def _edited_band(plan: RenderPlan, work: _Working) -> float | None:
    """The title band's depth once *work*'s logo edits apply, or None when
    they leave it as the engine resolved it."""
    graph: Any = plan.graph
    if plan.logo_site != "title":
        return None
    if work.logo_site == "title" and work.logo_factor == graph.logo_scale:
        return None
    band = TITLE_BAND_BOTTOM if graph.title else 0.0
    if work.logo_site == "title":
        band = max(band, standalone_logo_bottom(work.logo_factor))
    return band


def _fitted_window(plan: RenderPlan, work: _Working) -> Box:
    """The window round *work*'s content with the engine's margins, the title
    band above it at the depth *work*'s logo leaves it."""
    low = _content_origin(work)
    engine = _content_origin(_Working(plan))
    high = _content_extent(work)
    top = engine[1]
    band = _edited_band(plan, work)
    if band is not None:
        graph: Any = plan.graph
        top += title_band_lift(graph, band) - graph.title_band_lift
    x, y = low[0] - engine[0], low[1] - top
    return Box(x, y, high[0] + plan.padding - x, high[1] + plan.padding - y)


def _window(plan: RenderPlan, work: _Working) -> Box:
    """The window of the map *work* is drawn in.

    A kept window grows to hold the content; a fit (``true``) is the fitted
    window itself.  With no canvas edit it is the engine's canvas, grown on
    each side by however far the content reaches past where the engine's
    own content does, so content the engine drew keeps its canvas.
    """
    fitted = _fitted_window(plan, work)
    if work.canvas is True:
        return fitted
    if isinstance(work.canvas, Box):
        return _union(work.canvas, fitted)
    engine = _fitted_window(plan, _Working(plan))
    x0 = min(fitted.x - engine.x, 0.0)
    y0 = min(fitted.y - engine.y, 0.0)
    x1 = plan.svg_width + max(fitted.x + fitted.w - engine.x - engine.w, 0.0)
    y1 = plan.svg_height + max(fitted.y + fitted.h - engine.y - engine.h, 0.0)
    return Box(x0, y0, x1 - x0, y1 - y0)


def apply_edits(
    plan: RenderPlan, edits: Iterable[Edit]
) -> tuple[RenderPlan, ApplyReport]:
    """Return *plan* with *edits* applied, and what became of each edit.

    With no edits the very same plan comes back.
    """

    changeset = _canonical(plan, edits)
    if not changeset:
        return plan, ApplyReport()
    with _plan_style(plan):
        return _apply(plan, changeset)


def _plan_style(plan: RenderPlan) -> Any:
    return map_style(transition_run(plan), max_s_rise(plan))


def transition_run(plan: RenderPlan) -> float:
    """The horizontal run the map's S-transitions cross."""
    graph: Any = plan.graph
    return float(graph.diagonal_run or DIAGONAL_RUN)


def max_s_rise(plan: RenderPlan) -> tuple[float, float]:
    """The furthest an S-curve between sections steps across x and y: one
    column or one row."""
    pitch = station_pitch(plan.graph)
    return (pitch["x"], pitch["y"])


# The last geometry-only application, by plan (held, so identity is safe)
# and changeset.  A gesture asks for the same edited geometry several times
# over while it folds and settles, and edits are frozen, so they key it.
_last_geometry: list[tuple[RenderPlan, tuple[Edit, ...], RenderPlan]] = []


def _geometry(plan: RenderPlan, edits: Iterable[Edit]) -> RenderPlan:
    """*plan* with *edits* applied, geometry only: no bridges or chevrons.

    For the fold, settle and rebase steps, which read only where routes,
    nodes, labels and sections end up; the canvas plays no part in that.
    """
    changeset = tuple(
        e for e in _canonical(plan, edits) if not isinstance(e, FitCanvasEdit)
    )
    if not changeset:
        return plan
    for key_plan, key_edits, edited in _last_geometry:
        if key_plan is plan and key_edits == changeset:
            return edited
    with _plan_style(plan):
        edited = _apply(plan, changeset, full=False)[0]
    _last_geometry[:] = [(plan, changeset, edited)]
    return edited


def _apply(
    plan: RenderPlan, changeset: tuple[Edit, ...], *, full: bool = True
) -> tuple[RenderPlan, ApplyReport]:
    from nf_metro.render.svg import (
        compute_bridge_breaks,
        compute_directional_chevrons,
    )

    work = _Working(plan)
    report = _Report()
    for edit in changeset:
        getattr(work, edit.op)(edit, report)
    work.face_moved_sections(changeset)
    work.attach_ends()
    work.seat_port_lanes()
    work.reconnect_lines()
    work.seat_stations()
    work.grow_sections({e.target for e in changeset if isinstance(e, SectionBboxEdit)})
    work.clear_corridors()
    work.enforce_rules(report)
    work.clear_legend(changeset)

    graph = work.frozen_graph()
    if overrides := work.legend_overrides():
        graph = with_fields(graph, **overrides)
    polylines = tuple(tuple(points) for points in work.polylines)
    radii = tuple(work.radii)
    window = _window(plan, work)
    origin = (round_coord(window.x), round_coord(window.y))
    svg_width = math.ceil(window.x + window.w - origin[0])
    svg_height = math.ceil(window.y + window.h - origin[1])
    if not full:
        geometry_only = replace(
            plan,
            graph=graph,
            route_polylines=polylines,
            route_curve_radii=radii,
            svg_width=svg_width,
            svg_height=svg_height,
            canvas_origin=origin,
            labels=tuple(work.labels),
            header_placements=FrozenMap(tuple(work.headers.items())),
            legend_x=work.legend_xy[0],
            legend_y=work.legend_xy[1],
            **work.logo_fields(origin),
        )
        return geometry_only, report.freeze()
    theme: Any = plan.theme
    routes: Any = plan.routes
    try:
        bridge_breaks: Any = compute_bridge_breaks(
            graph,
            theme,
            routes,
            polylines,
            radii,
            plan.edge_route_indices,
            curve_radius=active_curve_radius(),
        )
    except BridgeInvariantError:
        # Hand-moved routes can cross in ways the engine never produces; such
        # a crossing is drawn without its bridge gap rather than not at all.
        bridge_breaks = tuple(() for _ in plan.edge_route_indices)
    chevrons: Any = (
        compute_directional_chevrons(
            graph,
            theme,
            routes,
            polylines,
            radii,
            plan.edge_route_indices,
            bridge_breaks,
        )
        if graph.directional
        else ()
    )
    manifest = plan.manifest
    if manifest is not None and work.manifest_nodes is not None:
        placed = {"x": origin[0], "y": origin[1]} if origin != (0.0, 0.0) else {}
        manifest = _map_with(
            manifest,
            width=svg_width,
            height=svg_height,
            nodes=tuple(work.manifest_nodes),
            **placed,
        )
    edited = replace(
        plan,
        graph=graph,
        route_polylines=polylines,
        route_curve_radii=radii,
        bridge_breaks=bridge_breaks,
        directional_chevrons=chevrons,
        labels=tuple(work.labels),
        header_placements=FrozenMap(tuple(work.headers.items())),
        svg_width=svg_width,
        svg_height=svg_height,
        canvas_origin=origin,
        manifest=manifest,
        legend_x=work.legend_xy[0],
        legend_y=work.legend_xy[1],
        group_bands=tuple(work.group_bands),
        **work.logo_fields(origin),
    )
    return edited, report.freeze()


def bundle_run(plan: RenderPlan, bundle: str) -> tuple[str, ...]:
    """The bundles chained with *bundle* through shared ends and the same lines.

    The run continues through any station, port or junction where exactly one
    bundle of the same line set carries on, in travel order.
    """
    members = plan.bundles.get(bundle)
    if members is None:
        return ()
    lines = frozenset(members)
    ends: dict[str, tuple[str, str]] = {}
    for bid, by_line in plan.bundles.items():
        if frozenset(by_line) == lines:
            edge = _bundle_edge(plan, by_line)
            ends[bid] = (edge.source, edge.target)

    def step(node: str, forward: bool) -> str | None:
        side = 0 if forward else 1
        found = [bid for bid, end in ends.items() if end[side] == node]
        return found[0] if len(found) == 1 else None

    run = [bundle]
    for forward in (True, False):
        seen = set(run)
        node = ends[bundle][1 if forward else 0]
        while (nxt := step(node, forward)) is not None and nxt not in seen:
            seen.add(nxt)
            run.insert(len(run) if forward else 0, nxt)
            node = ends[nxt][1 if forward else 0]
    return tuple(run)


def _section_content(
    plan: RenderPlan, section_id: str
) -> tuple[Box, Box | None] | None:
    """The boxes round what a section draws: its nodes, and what only needs
    a turn's room from the edge.

    Stations, file icons and junctions count by their centre with their
    labels, as the engine measures its padding.  Bends of the lines inside
    the section and the drawn file icons form the second box; the ports on
    its edge and the ends of lines stopping at them count in neither.
    """
    graph: Any = plan.graph
    inside = {
        s.id
        for s in graph.stations.values()
        if s.section_id == section_id and node_op(s) != MovePortEdit.OP
    }
    if not inside:
        return None
    xs = [graph.stations[s].x for s in inside]
    ys = [graph.stations[s].y for s in inside]
    for label in plan.labels:
        if label.station_id in inside and label.obstacle_bbox is not None:
            box = label.obstacle_bbox
            xs += [box[0], box[2]]
            ys += [box[1], box[3]]
    bends: list[Point] = []
    for route, points in zip(plan.routes, plan.route_polylines, strict=True):
        if {route.edge.source, route.edge.target} & inside:
            bends.extend(points[1:-1])
    theme: Any = plan.theme
    offsets: Any = plan.station_offsets
    icons = _icon_obstacles_by_station(graph, theme, offsets)
    for station_id, (x0, y0, x1, y1) in icons.items():
        if station_id in inside:
            bends += [(x0, y0), (x1, y1)]
    return _box_round(xs, ys), _box_round(
        [x for x, _ in bends], [y for _, y in bends]
    ) if bends else None


def _box_round(xs: Sequence[float], ys: Sequence[float]) -> Box:
    return Box(min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))


def _padded(box: Box, pad_x: float, pad_y: float) -> Box:
    return Box(box.x - pad_x, box.y - pad_y, box.w + 2 * pad_x, box.h + 2 * pad_y)


def _union(a: Box, b: Box) -> Box:
    x0, y0 = min(a.x, b.x), min(a.y, b.y)
    x1, y1 = max(a.x + a.w, b.x + b.w), max(a.y + a.h, b.y + b.h)
    return Box(x0, y0, x1 - x0, y1 - y0)


def _fitted_box(plan: RenderPlan, nodes: Box, bends: Box | None) -> Box:
    """A section box round *nodes* (with their labels) at the engine's
    padding, keeping a turn's room round line *bends*."""
    box = _padded(nodes, *_engine_section_padding(plan))
    if bends is None:
        return box
    return _union(box, _padded(bends, MIN_TURN_ROOM, MIN_TURN_ROOM))


def _engine_section_padding(plan: RenderPlan) -> Point:
    """The engine's gap between a section's box and its nodes, per axis.

    Horizontally it is the engine's own rule: a box stretched to fill its
    grid column, or widened for a fan at a port, has more room on that side,
    so measured gaps would pad every box by the widest stretch. Vertically
    it is the gap the engine most often leaves, which takes in the room for
    labels hanging above and below a row.
    """
    graph: Any = plan.graph
    gaps: list[float] = []
    for section in graph.sections.values():
        found = _section_content(plan, section.id)
        if not section.draws_box or found is None:
            continue
        nodes = found[0]
        gaps.extend(
            (
                nodes.y - section.bbox_y,
                section.bbox_y + section.bbox_h - nodes.y - nodes.h,
            )
        )
    return (graph.layout_metrics.section_x_padding, _most_common(gaps))


def _most_common(values: list[float]) -> float:
    if not values:
        return 0.0
    counts: dict[float, int] = {}
    for v in values:
        counts[round(v)] = counts.get(round(v), 0) + 1
    return float(max(sorted(counts), key=lambda v: counts[v]))


def _fit_section(
    plan: RenderPlan,
    values: Mapping[tuple[str, str], Any],
    current: tuple[Edit, ...],
    section_id: str,
) -> tuple[Edit, ...]:
    """Fit a section's box round its content, the engine's padding all round.

    Nodes and labels get the engine's usual padding; line bends only keep a
    turn's room inside the edge, as a fan leaving a port does in the engine.
    The ports on the box move with the edge they sit on, keeping their place
    along it.
    """
    edited = _geometry(plan, current)
    graph: Any = edited.graph
    if section_id not in graph.sections:
        raise EditsFormatError(f"section {section_id!r} is not in this map")
    found = _section_content(edited, section_id)
    if found is None or not graph.sections[section_id].draws_box:
        return current
    box = _fitted_box(plan, *found)
    return _fold(
        plan,
        values,
        current,
        {"op": "section_bbox", "section": section_id, "after": asdict(box)},
    )


def _ports_onto_box(
    plan: RenderPlan,
    values: Mapping[tuple[str, str], Any],
    current: tuple[Edit, ...],
    edited: RenderPlan,
    section_id: str,
    box: Box,
) -> tuple[Edit, ...]:
    """Put each port of a resized section back on the edge of its side.

    *edited* is drawn before the resize; a port keeps its place along its
    edge where the edge still reaches it (see :meth:`_Working.seat_on_side`).
    """
    work = _Working(edited)
    moves = {}
    for pid, port in work.ports.items():
        station = work.stations.get(pid)
        if station is None or station.section_id != section_id:
            continue
        at = work.seat_on_side(pid, port.side, box, (station.x, station.y))
        if math.dist(at, (station.x, station.y)) > _EPS:
            moves[pid] = at
    return _moved_nodes(plan, values, current, moves) if moves else current


def _dropped_port(
    edited: RenderPlan, edit: MovePortEdit
) -> tuple[MovePortEdit, tuple[str, Box] | None]:
    """*edit* as a drop onto another side of the port's box seats it, and the
    box grown where the lines inside need more room to reach that side.

    A drop on the port's own side is left as it is.
    """
    work = _Working(edited)
    station, port = work.stations.get(edit.port), work.ports.get(edit.port)
    section = None if station is None else work.sections.get(station.section_id)
    if port is None or section is None or not section.draws_box:
        return edit, None
    box = Box.of_section(section)
    side = nearest_side(box, edit.after)
    if side is port.side:
        return edit, None
    at = work.seat_on_side(edit.port, side, box, edit.after)
    short = math.ceil(work.side_shortfall(edit.port, side, at) - _EPS)
    if short <= 0:
        return replace(edit, after=at), None
    out = OUTWARD[side]
    grown = Box(
        box.x + min(out[0], 0.0) * short,
        box.y + min(out[1], 0.0) * short,
        box.w + abs(out[0]) * short,
        box.h + abs(out[1]) * short,
    )
    moved = (at[0] + out[0] * short, at[1] + out[1] * short)
    return replace(edit, after=moved), (section.id, grown)


def _moved_nodes(
    plan: RenderPlan,
    values: Mapping[tuple[str, str], Any],
    current: tuple[Edit, ...],
    moves: Mapping[str, Point],
) -> tuple[Edit, ...]:
    """*current* with each node of *moves* moved to its point.

    Shapes drawn to a node move their ends with it, and terminus file icons
    hanging straight off it ride along (see :func:`_riders`).  A node inside
    a moved section is drawn away from its engine place, so its shapes move
    by the change from where it is drawn.  The rows the moves touch settle
    once, together.
    """
    edited = _geometry(plan, current)
    stations: Any = edited.graph.stations
    added: list[Edit] = []
    riders: dict[str, Point] = {}
    for node_id, after in moves.items():
        drawn = stations[node_id]
        dx, dy = after[0] - drawn.x, after[1] - drawn.y
        if math.hypot(dx, dy) < _EPS:
            continue
        current = tuple(
            _carry_shape_end(plan, e, frozenset({node_id}), dx, dy) for e in current
        )
        cls = EDIT_TYPES[node_op(drawn)]
        added.append(
            edit_from_json(
                {
                    "op": cls.OP,
                    cls.TARGET_KEY: node_id,
                    "before": cls.value_json(values[(cls.OP, node_id)]),
                    "after": list(after),
                }
            )
        )
        for rider in _riders(plan, edited, node_id):
            r = stations[rider]
            riders[rider] = (r.x + dx, r.y + dy)
    if not added:
        return current
    current = _canonical(plan, [*current, *added])
    if riders:
        current = _moved_nodes(plan, values, current, riders)
    return _settle_around(plan, values, current, set(moves))


def _fit_canvas(
    plan: RenderPlan,
    values: Mapping[tuple[str, str], Any],
    current: tuple[Edit, ...],
) -> tuple[Edit, ...]:
    """Fit the canvas window round the content as it now stands, once."""
    kept = tuple(e for e in current if not isinstance(e, FitCanvasEdit))
    window = _fitted_window(plan, _Working(_geometry(plan, kept)))
    fit = FitCanvasEdit("canvas", values[(FitCanvasEdit.OP, "canvas")], window)
    return _canonical(plan, [*kept, fit])


def _reordered_shapes(
    plan: RenderPlan, current: tuple[Edit, ...], edit: BundleOrderEdit
) -> tuple[Edit, ...]:
    """Swap the hand-drawn shapes of a bundle's lanes along with the lanes.

    A lane's shape belongs to its place in the bundle, so the line moving
    into a lane takes the shape drawn for it; a line moving into a lane with
    no drawn shape loses its own and takes the lane as the reorder leaves it.
    """
    members = plan.bundles.get(edit.bundle)
    if members is None:
        return current
    id_of = {i: rid for rid, i in plan.route_index.items()}
    ids = {line: id_of[i] for line, i in members.items()}
    shapes = {
        line: e
        for e in current
        if isinstance(e, RouteShapeEdit)
        for line, rid in ids.items()
        if e.route == rid
    }
    if not shapes:
        return current
    if len(shapes) == len(members):
        drawn = [list(plan.route_polylines[i]) for i in range(len(plan.routes))]
        for line, e in shapes.items():
            drawn[members[line]] = list(e.after)
        was = lane_order(drawn, members)
    else:
        bare = tuple(e for e in current if e not in shapes.values())
        was = lane_order(_geometry(plan, bare).route_polylines, members)
    kept = [e for e in current if e not in shapes.values()]
    values = engine_values(plan)
    for old_line, new_line in zip(was, edit.after, strict=True):
        shape = shapes.get(old_line)
        if shape is None:
            continue
        rid = ids[new_line]
        kept.append(
            RouteShapeEdit(
                route=rid,
                before=values[("route_shape", rid)],
                after=shape.after,
            )
        )
    return _canonical(plan, kept)


def _reordered_with(
    plan: RenderPlan, bundle: str, order: list[str]
) -> list[tuple[str, list[str]]]:
    """Every bundle a reorder of *bundle* to *order* must carry, with its order.

    A line keeps one lane through every station it runs straight through, so
    the reorder covers the whole run of the same lines, and every bundle of
    some of those lines meeting a carried run at one of its nodes takes the
    lines' new relative order, carrying it on through its own run in turn.
    A bundle whose lines the engine had in a different relative order is
    left as drawn, so the reorder only spreads where it keeps lanes in step.
    """
    current = {
        bid: lane_order(plan.route_polylines, members)
        for bid, members in plan.bundles.items()
    }
    old = list(current[bundle])
    out: dict[str, list[str]] = {}
    queue = [(bundle, order)]
    while queue:
        bid, new = queue.pop()
        run = bundle_run(plan, bid)
        nodes: set[str] = set()
        for rid in run:
            if rid in out:
                continue
            out[rid] = new
            edge = _bundle_edge(plan, plan.bundles[rid])
            nodes |= {edge.source, edge.target}
        lines = set(new)
        for other, by_line in plan.bundles.items():
            if other in out or not set(by_line) <= lines:
                continue
            edge = _bundle_edge(plan, by_line)
            if not {edge.source, edge.target} & nodes:
                continue
            was = [line for line in old if line in by_line]
            if list(current[other]) == was:
                queue.append((other, [line for line in new if line in by_line]))
    return list(out.items())


def rebase_edits(
    plan: RenderPlan, edits: Iterable[Edit]
) -> tuple[tuple[Edit, ...], tuple[Edit, ...]]:
    """Carry a changeset made on one engine layout onto *plan*'s.

    An edit records the engine's value (``before``) and the user's
    (``after``); when *plan* puts the target elsewhere (a theme or option
    change re-lays the map out, or the source changed), the edit keeps the
    user's adjustment relative to the engine: a move keeps its offset from the
    engine's new place, a drawn route shape follows its ends, a lane order
    stays the order.  The rows the edits touch then settle again, so each
    line lands exactly on the layout's lanes (and a changeset that left a
    line a lane's width off its row is mended).  Returns the rebased
    changeset and the edits that needed rebasing.
    """
    changeset = _canonical(plan, edits)
    values = engine_values(plan)
    out: list[Edit] = []
    drifted: list[Edit] = []
    with _plan_style(plan):
        for edit in changeset:
            engine = values.get((edit.op, edit.target))
            if engine is None or _same_value(edit, engine):
                out.append(edit)
                continue
            drifted.append(edit)
            out.append(_rebased(plan, edit, engine))
        rebased = _canonical(plan, out)
        if rebased:
            touched: set[str] = set()
            for edit in rebased:
                if isinstance(edit, NODE_MOVES):
                    touched.add(edit.target)
                elif isinstance(edit, (MoveSectionEdit, SectionBboxEdit)):
                    touched |= carried_nodes(plan, edit.target)
                elif isinstance(edit, RouteShapeEdit):
                    index = plan.route_index.get(edit.route)
                    if index is not None:
                        edge = plan.routes[index].edge
                        touched |= {edge.source, edge.target}
            rebased = _settle_around(plan, values, rebased, touched)
    return rebased, tuple(drifted)


def _same_value(edit: Edit, engine: Any) -> bool:
    if isinstance(edit, SectionBboxEdit):
        return bool(engine.close_to(edit.before))
    if isinstance(edit, RouteShapeEdit):
        return polylines_close(tuple(engine), edit.before)
    if isinstance(edit, BundleOrderEdit):
        return tuple(engine) == tuple(edit.before)
    if isinstance(edit, LabelSideEdit):
        return bool(engine == edit.before)
    if isinstance(edit, FitCanvasEdit):
        return not isinstance(edit.before, Box) or bool(engine.close_to(edit.before))
    if isinstance(edit, LogoScaleEdit):
        return abs(engine - edit.before) <= SCALE_TOLERANCE
    if isinstance(edit, LegendSizeEdit):
        return sizes_close(engine, edit.before)
    return points_close(engine, edit.before)


def _rebased(plan: RenderPlan, edit: Edit, engine: Any) -> Edit:
    """*edit* moved onto the engine value *engine*, keeping the user's change."""
    if isinstance(edit, SectionBboxEdit):
        b, a = edit.before, edit.after
        after = Box(
            a.x + engine.x - b.x,
            a.y + engine.y - b.y,
            a.w + engine.w - b.w,
            a.h + engine.h - b.h,
        )
        return replace(edit, before=engine, after=after)
    if isinstance(edit, RouteShapeEdit):
        old = edit.before
        sx, sy = engine[0][0] - old[0][0], engine[0][1] - old[0][1]
        ex, ey = engine[-1][0] - old[-1][0], engine[-1][1] - old[-1][1]
        moved = [(x + sx, y + sy) for x, y in edit.after]
        route = plan.routes[plan.route_index[edit.route]]
        with route_style(route.is_inter_section):
            moved = moved_endpoint(moved, False, ex - sx, ey - sy)
        return replace(edit, before=tuple(engine), after=tuple(moved))
    if isinstance(edit, BundleOrderEdit):
        return replace(
            edit, before=tuple(engine), after=_merged_lane_order(engine, edit.after)
        )
    if isinstance(edit, (LabelSideEdit, LegendSizeEdit)):
        return replace(edit, before=engine)
    if isinstance(edit, FitCanvasEdit):
        return replace(edit, before=engine) if isinstance(edit.after, Box) else edit
    if isinstance(edit, LogoScaleEdit):
        return replace(edit, before=engine, after=edit.after * engine / edit.before)
    dx, dy = engine[0] - edit.before[0], engine[1] - edit.before[1]
    return replace(edit, before=engine, after=(edit.after[0] + dx, edit.after[1] + dy))


def _merged_lane_order(engine: Sequence[str], wanted: Sequence[str]) -> tuple[str, ...]:
    """*engine*'s lane order with the lines both orders share put in *wanted*'s.

    A line the engine added keeps its lane, and one it dropped is forgotten,
    so a lane order survives lines joining or leaving the bundle.
    """
    shared = [line for line in wanted if line in engine]
    placed = iter(shared)
    return tuple(next(placed) if line in shared else line for line in engine)


# Edits a later one may stand on are tried last, so an edit that only
# repeats what its section or a node already does goes first.
_COMPACT_ORDER = (
    RouteShapeEdit.OP,
    LabelSideEdit.OP,
    MoveJunctionEdit.OP,
    MovePortEdit.OP,
    MoveStationEdit.OP,
    BundleOrderEdit.OP,
    SectionBboxEdit.OP,
    MoveLegendEdit.OP,
    LegendSizeEdit.OP,
    MoveLogoEdit.OP,
    LogoScaleEdit.OP,
    MoveSectionEdit.OP,
    FitCanvasEdit.OP,
)
# Coordinates within this (px) count as the same drawing.
_COMPACT_TOLERANCE = 0.6
_UNREPEATED_OPS = frozenset(
    {
        LabelSideEdit.OP,
        MoveLegendEdit.OP,
        LegendSizeEdit.OP,
        MoveLogoEdit.OP,
        LogoScaleEdit.OP,
    }
)


def compact_edits(plan: RenderPlan, edits: Iterable[Edit]) -> tuple[Edit, ...]:
    """Drop the edits that the rest of *edits* already draw.

    An edit goes when the map drawn without it matches the map drawn with
    every edit, to within a fraction of a pixel: a route shape the edited
    stations route the same way anyway, a station a moved section carries
    there, a section move its nodes' own moves outweigh.  An edit the plan
    skips or finds drifted is kept: it draws nothing here only because its
    target is missing or moved, and it may draw again on another layout.  A
    label flip, legend or logo move or resize is kept too, since no other edit
    draws it.
    *edits* must already sit on *plan*.
    """
    changeset = _canonical(plan, edits)
    if not changeset:
        return changeset

    def drawn(kept: Sequence[Edit]) -> dict[str, Any]:
        if not kept:
            return snapshot_geometry(plan)
        with _plan_style(plan):
            return snapshot_geometry(_apply(plan, tuple(kept), full=False)[0])

    with _plan_style(plan):
        edited, report = _apply(plan, changeset, full=False)
    held = {id(s.edit) for s in report.skipped} | {id(e) for e in report.drifted}
    target = snapshot_geometry(edited)
    kept = list(changeset)
    rank = {op: i for i, op in enumerate(_COMPACT_ORDER)}
    for edit in sorted(changeset, key=lambda e: rank.get(e.op, len(rank))):
        if id(edit) in held or edit.op in _UNREPEATED_OPS:
            continue
        trial = [e for e in kept if e is not edit]
        if _same_drawing(drawn(trial), target):
            kept = trial
    return tuple(kept)


def _same_drawing(a: Any, b: Any) -> bool:
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same_drawing(a[k], b[k]) for k in a)
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(
            _same_drawing(x, y) for x, y in zip(a, b, strict=True)
        )
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= _COMPACT_TOLERANCE
    return bool(a == b)


def rebase_and_apply(
    plan: RenderPlan, edits: Iterable[Edit]
) -> tuple[RenderPlan, ApplyReport]:
    """Carry *edits* onto *plan* (see :func:`rebase_edits`) and apply them.

    The report's ``drifted`` lists the edits that needed carrying.
    """
    rebased, drifted = rebase_edits(plan, edits)
    edited, report = apply_edits(plan, rebased)
    return edited, replace(report, drifted=(*drifted, *report.drifted))


def apply_hand_edits(
    plan: RenderPlan,
    edits: Iterable[Edit] | None,
    embedded: Iterable[Edit],
) -> tuple[RenderPlan, ApplyReport | None]:
    """Apply a render's hand edits to *plan*.

    *edits* are the caller's; ``None`` means the map's own (*embedded*, from
    its ``%%metro edits:`` line).  With no edits the plan comes back as it is,
    with no report.
    """
    changeset = tuple(embedded if edits is None else edits)
    if not changeset:
        return plan, None
    return rebase_and_apply(plan, changeset)


def fold_edit(
    plan: RenderPlan, edits: Iterable[Edit], gesture: Mapping[str, Any]
) -> tuple[Edit, ...]:
    """Merge one editor gesture into the canonical changeset *edits*.

    *plan* is the engine's unedited plan; it supplies each target's ``before``,
    so a gesture only names its target and its ``after``.  A ``bundle_order``
    gesture folds into every bundle on its run (``single`` keeps it to one).  Moving a
    station or port also carries the ends of incident routes that already have
    an explicit shape, so a shape drawn earlier stays attached.  A
    ``fit_canvas`` gesture with no ``after`` fits the canvas window round the
    content as it now stands.
    """
    with _plan_style(plan):
        return _fold(plan, engine_values(plan), _canonical(plan, edits), gesture)


def _fold(
    plan: RenderPlan,
    values: Mapping[tuple[str, str], Any],
    current: tuple[Edit, ...],
    gesture: Mapping[str, Any],
) -> tuple[Edit, ...]:
    op = str(gesture.get("op"))
    if op == "shift_segment":
        return _shift_segment(plan, values, current, gesture)
    if op == "fit_section":
        return _fit_section(plan, values, current, str(gesture.get("section", "")))
    if op == FitCanvasEdit.OP and "after" not in gesture:
        return _fit_canvas(plan, values, current)
    if op == "reorient_section":
        return _reorient_section(plan, values, current, gesture)
    cls = EDIT_TYPES.get(op)
    if cls is None:
        raise EditsFormatError(f"unknown edit op {op!r}")
    target = str(gesture.get(cls.TARGET_KEY, ""))
    if cls is BundleOrderEdit and not gesture.get("single"):
        order = [str(line) for line in gesture.get("after", ())]
        touched: set[str] = set()
        for bid, after in _reordered_with(plan, target, order):
            current = _fold(
                plan,
                values,
                current,
                {"op": op, "bundle": bid, "after": after, "single": True},
            )
            edge = _bundle_edge(plan, plan.bundles[bid])
            touched |= {edge.source, edge.target}
        return _settle_around(plan, values, current, touched)
    before = values.get((op, target))
    if before is None:
        raise EditsFormatError(f"{cls.TARGET_KEY} {target!r} is not in this map")
    edit = edit_from_json(
        {
            **{k: v for k, v in gesture.items() if k != "single"},
            "before": cls.value_json(before),
        }
    )
    if isinstance(edit, MoveSectionEdit):
        prior: Any = next(
            (e.after for e in current if e.op == op and e.target == target), before
        )
        carried = carried_nodes(plan, target)
        moved = _section_moved(plan, current, edit, prior)
        step = _section_lane_step(plan, moved, carried)
        if step != (0.0, 0.0):
            stepped = (edit.after[0] + step[0], edit.after[1] + step[1])
            moved = _section_moved(plan, current, replace(edit, after=stepped), prior)
        return _settle_around(plan, values, moved, carried)
    elif isinstance(edit, NODE_MOVES):
        grown: tuple[str, Box] | None = None
        if isinstance(edit, MovePortEdit):
            edit, grown = _dropped_port(_geometry(plan, current), edit)
        current = _moved_nodes(plan, values, current, {target: edit.after})
        if grown is not None:
            section_id, box = grown
            current = _fold(
                plan,
                values,
                current,
                {"op": SectionBboxEdit.OP, "section": section_id, "after": asdict(box)},
            )
        return current
    if isinstance(edit, SectionBboxEdit):
        edited = _geometry(plan, current)
        current = _canonical(plan, [*current, edit])
        if not edited.graph.sections[target].draws_box:
            return current
        return _ports_onto_box(plan, values, current, edited, target, edit.after)
    if isinstance(edit, BundleOrderEdit):
        current = _reordered_shapes(plan, current, edit)
    return _canonical(plan, [*current, edit])


# Room (px) kept between a turned section's columns of labels and lines.
_TRACK_CLEARANCE = 20.0


@dataclass(frozen=True)
class _Turn:
    """A section's old layout and the frames of its old and new flow."""

    old_flow: Point
    new_flow: Point
    stations: dict[str, Point]
    junctions: dict[str, Point]
    ports: dict[str, Any]
    routes: dict[str, Any]

    def uv(self, p: Point) -> Point:
        return dot(p, self.old_flow), dot(p, right_of(self.old_flow))

    def points(self) -> list[Point]:
        return [
            *self.stations.values(),
            *self.junctions.values(),
            *(_xy(p) for p in self.ports.values()),
            *(
                (float(q[0]), float(q[1]))
                for r in self.routes.values()
                for q in r.get("points", ())
            ),
        ]


def _xy(entry: Mapping[str, Any]) -> Point:
    return (float(entry["x"]), float(entry["y"]))


def _label_boxes(plan: RenderPlan) -> dict[str, list[tuple[float, ...]]]:
    """Each station's label boxes as the renderer measures them."""
    from nf_metro.layout.labels import LabelPlacement, _label_bbox

    boxes: dict[str, list[tuple[float, ...]]] = {}
    for label in plan.labels:
        placement = cast(LabelPlacement, label)
        boxes.setdefault(label.station_id, []).append(_label_bbox(placement))
    return boxes


def _turned_tracks(plan: RenderPlan, turn: _Turn) -> Any:
    """The map from old positions to turned ones, before placing the box.

    Along the flow, distances scale by the ratio of the map's pitches on the
    two axes.  Across it, each track (a row of stations, or a bundle's lanes)
    keeps its lanes' offsets and moves out far enough to clear the labels
    the new direction hangs beside the stations of its neighbours.
    """
    graph: Any = plan.graph
    every = turn.points()
    pitch = station_pitch(graph)
    along_old = pitch["x"] if turn.old_flow[0] else pitch["y"]
    along_new = pitch["x"] if turn.new_flow[0] else pitch["y"]
    scale = along_new / along_old if along_old > 0 else 1.0
    u0 = min(turn.uv(p)[0] for p in every)
    tolerance = max(_lane_spread(plan), 6.0) + 1.0
    station_v = sorted(turn.uv(p)[1] for p in turn.stations.values())
    tracks: list[list[float]] = []
    for v in sorted(turn.uv(p)[1] for p in every):
        if tracks and v - tracks[-1][-1] <= tolerance:
            tracks[-1].append(v)
        else:
            tracks.append([v])
    anchors = []
    for track in tracks:
        own = [v for v in station_v if track[0] - _EPS <= v <= track[-1] + _EPS]
        anchors.append(own[len(own) // 2] if own else track[len(track) // 2])

    def track_of(v: float) -> int:
        return min(range(len(anchors)), key=lambda i: abs(v - anchors[i]))

    new_right = right_of(turn.new_flow)
    reach = [
        [min(v - a for v in t), max(v - a for v in t)]
        for t, a in zip(tracks, anchors, strict=True)
    ]
    labels = _label_boxes(plan)
    for sid, p in turn.stations.items():
        station = graph.stations.get(sid)
        if station is None:
            continue
        i = track_of(turn.uv(p)[1])
        for x0, y0, x1, y1 in labels.get(sid, ()):
            for cx, cy in ((x0, y0), (x1, y1)):
                off = dot((cx - station.x, cy - station.y), new_right)
                reach[i][0] = min(reach[i][0], off)
                reach[i][1] = max(reach[i][1], off)
    placed = [0.0]
    for i in range(1, len(anchors)):
        needed = reach[i - 1][1] - reach[i][0] + _TRACK_CLEARANCE
        placed.append(placed[-1] + max(anchors[i] - anchors[i - 1], needed))

    along = _turned_along(plan, turn, scale)

    def turned_point(p: Point) -> Point:
        u, v = turn.uv(p)
        i = track_of(v)
        a, b = along(u) - along(u0), placed[i] + v - anchors[i]
        f, r = turn.new_flow, new_right
        return (a * f[0] + b * r[0], a * f[1] + b * r[1])

    return turned_point


def _seat_on_turned_lanes(
    plan: RenderPlan, turn: _Turn, turned_point: Any, nodes: dict[str, Point]
) -> None:
    """Seat each turned station of *nodes* where its lanes meet its lines.

    A station's marker spans the lanes the engine gives its lines, measured
    from a different edge of them than the turned layout uses, and possibly
    in another order: the turned layout keeps each line on its side of the
    traveller.  So a turned station takes the place where the engine's lanes
    fall on its turned lines, whichever line holds which lane.  A station
    whose lines do not meet it at one place each is left as turned.
    """
    across = 1 if turn.new_flow[0] else 0
    ends: dict[str, set[tuple[str, float]]] = {}
    for route in turn.routes.values():
        points: list[Any] = list(route.get("points") or ())
        if len(points) < 2:
            continue
        for node, q in (
            (route.get("source"), points[0]),
            (route.get("target"), points[-1]),
        ):
            if node in nodes and node in turn.stations:
                v = turned_point((float(q[0]), float(q[1])))[across]
                ends.setdefault(node, set()).add((str(route.get("line")), round(v, 2)))
    every = range(len(plan.routes))
    for nid, held in ends.items():
        lanes = _lanes_at(plan, nid, every)
        if {line for line, _ in held} != lanes.keys() or len(held) != len(lanes):
            continue
        offsets = sorted(q[across] for q in lanes.values())
        seats = {
            round(v - off, 2)
            for v, off in zip(sorted(v for _, v in held), offsets, strict=True)
        }
        if len(seats) == 1:
            nodes[nid] = with_coord(nodes[nid], across, seats.pop())


def _lanes_at(
    plan: RenderPlan, node_id: str, indices: Iterable[int]
) -> dict[str, Point]:
    """Where each line meets node *node_id* in the engine's drawing, from the
    node, over the routes *indices*."""
    node: Any = plan.graph.stations[node_id]
    lanes: dict[str, Point] = {}
    for i in indices:
        route, points = plan.routes[i], plan.route_polylines[i]
        if len(points) < 2:
            continue
        for end_id, end in (
            (route.edge.source, points[0]),
            (route.edge.target, points[-1]),
        ):
            if end_id == node_id:
                lanes.setdefault(route.line_id, (end[0] - node.x, end[1] - node.y))
    return lanes


def _turned_along(plan: RenderPlan, turn: _Turn, scale: float) -> Any:
    """The map of old positions along the flow to new ones.

    Gaps scale by *scale*, except that a route's last bend before a station
    it ends at keeps a turn's room from it (two radii and the marker's half
    size along the flow), or its old distance where that was less, so the
    station never sits on the curve.
    """
    radius = _plan_radius(plan)
    theme: Any = plan.theme
    floor = 2 * radius + float(theme.station_radius)

    def key(u: float) -> float:
        return round(u, 6)

    pairs: dict[float, list[tuple[float, float]]] = {}
    for route in turn.routes.values():
        points = [(float(q[0]), float(q[1])) for q in route.get("points", ())]
        if len(points) < 3:
            continue
        for end, bend, node in (
            (points[0], points[1], route.get("source")),
            (points[-1], points[-2], route.get("target")),
        ):
            if node not in turn.stations:
                continue
            a, b = sorted((turn.uv(end)[0], turn.uv(bend)[0]))
            if b - a > _EPS:
                pairs.setdefault(key(b), []).append((key(a), min(b - a, floor)))
    events = sorted({key(turn.uv(p)[0]) for p in turn.points()})
    placed: dict[float, float] = {}
    for k, u in enumerate(events):
        at = 0.0 if k == 0 else placed[events[k - 1]] + (u - events[k - 1]) * scale
        for a, room in pairs.get(u, ()):
            at = max(at, placed[a] + room)
        placed[u] = at

    def along(u: float) -> float:
        return placed.get(key(u), u * scale)

    return along


def _turned_box(
    plan: RenderPlan,
    drawn: RenderPlan,
    section_id: str,
    turn: _Turn,
    nodes: Mapping[str, Point],
    bends: Sequence[Point],
) -> tuple[Box, Point]:
    """The fitted box round turned content, and the shift that places it.

    The box takes the engine's padding round the nodes and their labels and
    a turn's room round line bends.  It starts at the leading edge, for the
    new flow, of the section's box as *drawn* (moved, if the user moved
    it), centred across it, then moves as little as keeps it inside the
    room around that box (see :func:`_room_around`); content wider than
    the room overhangs it evenly.
    """
    graph: Any = plan.graph
    labels = _label_boxes(plan)
    xs, ys = [], []
    for sid, (x, y) in nodes.items():
        station = graph.stations[sid]
        xs.append(x)
        ys.append(y)
        for x0, y0, x1, y1 in labels.get(sid, ()):
            xs += [x + x0 - station.x, x + x1 - station.x]
            ys += [y + y0 - station.y, y + y1 - station.y]
    content = _fitted_box(
        plan,
        _box_round(xs, ys),
        _box_round([x for x, _ in bends], [y for _, y in bends]) if bends else None,
    )
    here = Box.of_section(drawn.graph.sections[section_id])
    room = _room_around(drawn, section_id, here)
    shift = []
    for axis in (0, 1):
        lo, hi = span_along(here, axis)
        c_lo, c_hi = span_along(content, axis)
        size = c_hi - c_lo
        flow = turn.new_flow[axis]
        start = lo if flow > 0 else hi - size if flow < 0 else (lo + hi - size) / 2
        floor, ceiling = room[axis]
        if size <= ceiling - floor:
            start = min(max(start, floor), ceiling - size)
        else:
            start = (floor + ceiling - size) / 2
        shift.append(start - c_lo)
    box = Box(content.x + shift[0], content.y + shift[1], content.w, content.h)
    return box, (shift[0], shift[1])


def _room_around(
    drawn: RenderPlan, section_id: str, box: Box
) -> tuple[tuple[float, float], tuple[float, float]]:
    """How far *box* may reach on each axis: up to the edge clearance from
    the nearest other box or run between sections beside it."""
    graph: Any = drawn.graph
    walls: list[tuple[int, float, tuple[float, float]]] = []
    for sid, section in graph.sections.items():
        if sid != section_id and section.draws_box:
            other = Box.of_section(section)
            for axis in (0, 1):
                across = span_along(other, 1 - axis)
                walls += [(axis, edge, across) for edge in span_along(other, axis)]
    for route, points in zip(drawn.routes, drawn.route_polylines, strict=True):
        if not route.is_inter_section:
            continue
        for a, b in zip(points, points[1:], strict=False):
            for axis in (0, 1):
                if (
                    abs(a[axis] - b[axis]) < _EPS
                    and abs(a[1 - axis] - b[1 - axis]) > _EPS
                ):
                    across = (
                        min(a[1 - axis], b[1 - axis]),
                        max(a[1 - axis], b[1 - axis]),
                    )
                    walls.append((axis, a[axis], across))
    room = [[-math.inf, math.inf], [-math.inf, math.inf]]
    for axis, at, (lo, hi) in walls:
        b_lo, b_hi = span_along(box, 1 - axis)
        if hi <= b_lo + _EPS or lo >= b_hi - _EPS:
            continue
        edge_lo, edge_hi = span_along(box, axis)
        if at >= edge_hi - _EPS:
            room[axis][1] = min(room[axis][1], at - EDGE_TO_BUNDLE_CLEARANCE)
        elif at <= edge_lo + _EPS:
            room[axis][0] = max(room[axis][0], at + EDGE_TO_BUNDLE_CLEARANCE)
    return (room[0][0], room[0][1]), (room[1][0], room[1][1])


def _new_port_for(
    graph: Any, section_id: str, entry: Mapping[str, Any], turned_side: PortSide
) -> str | None:
    """The new direction's port in the role of an old one: an entry or exit,
    on the turned side when the engine has one there."""
    is_entry = bool(entry.get("entry"))
    same = [
        s.id
        for s in graph.stations.values()
        if s.section_id == section_id
        and s.id in graph.ports
        and bool(graph.ports[s.id].is_entry) == is_entry
    ]
    sided = [p for p in same if graph.ports[p].side is turned_side]
    pick = sided or same
    return pick[0] if len(pick) == 1 else None


def _seated_shapes(
    plan: RenderPlan,
    turn: _Turn,
    section_id: str,
    box: Box,
    place: Any,
) -> tuple[dict[str, Point], dict[str, list[Point]]]:
    """The section's ports on the engine's sides for the new flow, and its
    turned routes ending on them.

    A port whose side the turn carried elsewhere moves to the engine's
    side, level with the run its lines arrive on, and those lines are
    redrawn into it as a port drag onto that side would draw them; each
    lane keeps its place to the traveller's left.
    """
    graph: Any = plan.graph
    ports: dict[str, Point] = {}
    shapes: dict[str, list[Point]] = {}
    origin = (0.0, 0.0)
    for old_id, entry in turn.ports.items():
        try:
            old_side = PortSide(str(entry.get("side")))
        except ValueError:
            continue
        turned_side = side_of(
            turned(OUTWARD[old_side], origin, turn.old_flow, turn.new_flow)
        )
        new_id = _new_port_for(graph, section_id, entry, turned_side)
        if new_id is None:
            continue
        side = graph.ports[new_id].side
        is_entry = bool(entry.get("entry"))
        old_at = _xy(entry)
        turned_at = onto_side(box, turned_side, place(old_at))
        own = []
        for route in turn.routes.values():
            if old_id not in (route["source"], route["target"]):
                continue
            src = new_id if route["source"] == old_id else route["source"]
            tgt = new_id if route["target"] == old_id else route["target"]
            rid = route_id(src, tgt, route["line"])
            points = [place((float(q[0]), float(q[1]))) for q in route["points"]]
            if rid in plan.route_index and len(points) >= 2:
                at_start = route["source"] == old_id
                toward = list(reversed(points)) if at_start else points
                place_of = lane_place(
                    toward[-1], place(old_at), travel_at(turned_side, is_entry)
                )
                own.append((rid, at_start, toward, place_of))
        if side is turned_side or not own:
            at = turned_at
        else:
            level = sum(_side_level(t, OUTWARD[side]) for _, _, t, _ in own) / len(own)
            centre = (box.x + box.w / 2, box.y + box.h / 2)
            at = onto_side(box, side, with_coord(centre, 1 - axis_of(side), level))
        ports[new_id] = at
        for rid, at_start, toward, place_of in own:
            lane = at_lane(at, place_of, travel_at(side, is_entry))
            if side is turned_side:
                axis = axis_of(side)
                drawn = [*toward[:-1], with_coord(toward[-1], axis, at[axis])]
            else:
                drawn = _into_side(
                    toward, lane, OUTWARD[side], _lead_for(plan, [p for *_, p in own])
                )
            shapes[rid] = list(reversed(drawn)) if at_start else drawn
    return ports, shapes


def _reorient_section(
    plan: RenderPlan,
    values: Mapping[tuple[str, str], Any],
    current: tuple[Edit, ...],
    gesture: Mapping[str, Any],
) -> tuple[Edit, ...]:
    """Lay a section that changed flow direction out as its old layout, turned.

    *gesture* carries the section's drawn geometry from before the change:
    its direction, and the stations, junctions, ports and routes inside it.
    That layout is turned so travel along the old flow runs along the new
    one, each line keeping its side of the traveller, and it replaces every
    hand edit the section had.  The result is ordinary node, port, route and
    box edits.
    """
    graph: Any = plan.graph
    section_id = str(gesture.get("section", ""))
    section = graph.sections.get(section_id)
    if section is None or not section.draws_box:
        raise EditsFormatError(f"section {section_id!r} is not in this map")
    layout = gesture.get("layout") or {}
    old_dir, new_dir = str(layout.get("direction", "")), str(section.direction)
    if old_dir == new_dir or old_dir not in FLOW or new_dir not in FLOW:
        return current
    turn = _Turn(
        FLOW[old_dir],
        FLOW[new_dir],
        {k: _xy(v) for k, v in (layout.get("stations") or {}).items()},
        {k: _xy(v) for k, v in (layout.get("junctions") or {}).items()},
        dict(layout.get("ports") or {}),
        dict(layout.get("routes") or {}),
    )
    if not turn.stations:
        return current
    turned_point = _turned_tracks(plan, turn)
    nodes = {
        nid: turned_point(p)
        for nid, p in {**turn.stations, **turn.junctions}.items()
        if nid in graph.stations
        and node_op(graph.stations[nid]) in (MoveStationEdit.OP, MoveJunctionEdit.OP)
    }
    _seat_on_turned_lanes(plan, turn, turned_point, nodes)
    bends = [
        turned_point((float(q[0]), float(q[1])))
        for r in turn.routes.values()
        for q in r.get("points", ())[1:-1]
    ]
    members = {s.id for s in graph.stations.values() if s.section_id == section_id}
    kept = [e for e in current if not _shapes_section(plan, e, section_id, members)]
    drawn = _geometry(plan, kept)
    box, (dx, dy) = _turned_box(plan, drawn, section_id, turn, nodes, bends)

    def place(p: Point) -> Point:
        x, y = turned_point(p)
        return (x + dx, y + dy)

    ports, shapes = _seated_shapes(plan, turn, section_id, box, place)
    for route in turn.routes.values():
        rid = route_id(route["source"], route["target"], route["line"])
        points = route["points"]
        if rid in plan.route_index and rid not in shapes and len(points) > 1:
            shapes[rid] = [place((float(q[0]), float(q[1]))) for q in points]

    def made(op: str, target: str, after: Any) -> Edit:
        cls = EDIT_TYPES[op]
        return edit_from_json(
            {
                "op": op,
                cls.TARGET_KEY: target,
                "before": cls.value_json(values[(op, target)]),
                "after": after,
            }
        )

    fresh: list[Edit] = [made(SectionBboxEdit.OP, section_id, asdict(box))]
    for nid, (x, y) in nodes.items():
        fresh.append(made(node_op(graph.stations[nid]), nid, [x + dx, y + dy]))
    for pid, (x, y) in ports.items():
        fresh.append(made(MovePortEdit.OP, pid, [x, y]))
    for rid, points in shapes.items():
        fresh.append(made(RouteShapeEdit.OP, rid, [list(q) for q in points]))
    return _canonical(plan, [*kept, *fresh])


def _shapes_section(
    plan: RenderPlan, edit: Edit, section_id: str, members: Set[str]
) -> bool:
    """Whether *edit* shapes the inside of a section with nodes *members*."""
    if isinstance(edit, SectionBboxEdit):
        return edit.section == section_id
    if isinstance(edit, MoveSectionEdit):
        return False
    if isinstance(edit, RouteShapeEdit):
        index = plan.route_index.get(edit.route)
        if index is None:
            return False
        edge = plan.routes[index].edge
        return edge.source in members or edge.target in members
    if isinstance(edit, BundleOrderEdit):
        bundle = plan.bundles.get(edit.bundle)
        if not bundle:
            return False
        edge = _bundle_edge(plan, bundle)
        return edge.source in members or edge.target in members
    return edit.target in members


def _section_moved(
    plan: RenderPlan, current: tuple[Edit, ...], edit: MoveSectionEdit, prior: Point
) -> tuple[Edit, ...]:
    dx, dy = edit.after[0] - prior[0], edit.after[1] - prior[1]
    carried = _carry_section(plan, current, edit.section, dx, dy)
    return _canonical(plan, [*carried, edit])


def _section_lane_step(
    plan: RenderPlan, current: tuple[Edit, ...], carried: frozenset[str]
) -> Point:
    """The lane-width step that puts a moved section's lines on their rows.

    A section landing on a row where its lines already run outside it takes
    up the step between the lane offsets, so each line meets itself exactly.
    """
    edited = _geometry(plan, current)
    spread = _lane_spread(plan)
    step = [0.0, 0.0]
    for other in (1, 0):
        found = _lane_step(plan, edited, set(carried), other, spread)
        if found is not None:
            step[other] = found
    return (step[0], step[1])


def _riders(plan: RenderPlan, edited: RenderPlan, node_id: str) -> list[str]:
    """Terminus file icons hanging straight off *node_id* and nothing else.

    An input or output icon right at a node's side only marks where its line
    starts or ends, so it keeps its place relative to that node when the node
    moves.  An icon whose line reaches the node through turns stands where
    the line starts on its own and holds its place.
    """
    graph: Any = plan.graph
    riders = []
    for station in graph.stations.values():
        if station.id == node_id or not station.terminus_labels:
            continue
        neighbours = {e.target for e in graph.edges_from(station.id)} | {
            e.source for e in graph.edges_to(station.id)
        }
        if neighbours != {node_id}:
            continue
        runs = [
            points
            for route, points in zip(plan.routes, edited.route_polylines, strict=True)
            if {route.edge.source, route.edge.target} == {station.id, node_id}
        ]
        if runs and all(
            _straight_along(points, 0) or _straight_along(points, 1) for points in runs
        ):
            riders.append(station.id)
    return riders


def _carry_section(
    plan: RenderPlan, current: tuple[Edit, ...], section_id: str, dx: float, dy: float
) -> tuple[Edit, ...]:
    """Move the edits made inside a section along with the section."""
    members = carried_nodes(plan, section_id)
    carried: list[Edit] = []
    for e in current:
        if isinstance(e, SectionBboxEdit) and e.section == section_id:
            a = e.after
            e = replace(e, after=Box(a.x + dx, a.y + dy, a.w, a.h))
        elif isinstance(e, NODE_MOVES) and e.target in members:
            e = replace(e, after=(e.after[0] + dx, e.after[1] + dy))
        else:
            e = _carry_shape_end(plan, e, members, dx, dy)
        carried.append(e)
    return tuple(carried)


def _carry_shape_end(
    plan: RenderPlan, edit: Edit, nodes: frozenset[str], dx: float, dy: float
) -> Edit:
    """Keep an explicit route shape attached to *nodes* moving by (dx, dy)."""
    if not isinstance(edit, RouteShapeEdit):
        return edit
    index = plan.route_index.get(edit.route)
    if index is None:
        return edit
    route = plan.routes[index]
    if route.edge.source in nodes and route.edge.target in nodes:
        return replace(edit, after=tuple((x + dx, y + dy) for x, y in edit.after))
    moved = list(edit.after)
    for node in sorted({route.edge.source, route.edge.target} & nodes):
        moved = _shift_route_ends(route, moved, node, dx, dy)
    return replace(edit, after=tuple(moved))


def _shift_segment(
    plan: RenderPlan,
    values: Mapping[tuple[str, str], Any],
    current: tuple[Edit, ...],
    gesture: Mapping[str, Any],
) -> tuple[Edit, ...]:
    """Fold a segment drag: ``{op: shift_segment, route, index, offset}``.

    The segment moves along its normal by ``offset`` together with the same
    segment of every lane in its bundle (unless ``single``).  A segment ending
    at a port or junction takes that node along, so the routes beyond it
    reattach; one ending at a station leaves it through a 45-degree jog.
    """
    rid = str(gesture.get("route", ""))
    index = int(gesture.get("index", -1))
    offset = gesture.get("offset") or (0, 0)
    route_index = plan.route_index.get(rid)
    if route_index is None:
        raise EditsFormatError(f"route {rid!r} is not in this map")
    edited = _geometry(plan, current)
    points = edited.route_polylines[route_index]
    if not 0 <= index < len(points) - 1:
        raise EditsFormatError(f"route {rid!r} has no segment {index}")
    off = _level_with_neighbours(
        points, index, normal_offset(points[index], points[index + 1], offset)
    )
    lanes = [rid]
    if not gesture.get("single"):
        for members in plan.bundles.values():
            if route_index in members.values():
                lanes = [
                    lane
                    for lane, i in plan.route_index.items()
                    if i in members.values()
                    and len(edited.route_polylines[i]) == len(points)
                ]
    graph: Any = edited.graph
    node_moves: dict[str, Point] = {}
    shapes: dict[str, list[Point]] = {}
    dragged = {plan.route_index[lane] for lane in lanes}
    for lane in lanes:
        i = plan.route_index[lane]
        route = plan.routes[i]
        lane_points = list(edited.route_polylines[i])
        free_ends = (
            _follows_drag(plan, edited, route.edge.source, off, dragged),
            _follows_drag(plan, edited, route.edge.target, off, dragged),
        )
        with route_style(route.is_inter_section):
            shifted = shifted_segment(lane_points, index, off, free_ends)
        if shifted is None:
            raise EditsFormatError(
                f"route {lane!r} cannot bend that far within its segment"
            )
        shapes[lane] = shifted
        last = len(lane_points) - 2
        for end, node, moves in (
            (0, route.edge.source, index == 0),
            (1, route.edge.target, index == last),
        ):
            if moves and free_ends[end]:
                station = graph.stations[node]
                node_moves[node] = (station.x + off[0], station.y + off[1])
    _parallel_to_grabbed(edited, plan, rid, shapes)
    for node, after in node_moves.items():
        node_cls = EDIT_TYPES[node_op(graph.stations[node])]
        current = _fold(
            plan,
            values,
            current,
            {"op": node_cls.OP, node_cls.TARGET_KEY: node, "after": list(after)},
        )
    for lane, shape in shapes.items():
        current = _fold(
            plan,
            values,
            current,
            {"op": "route_shape", "route": lane, "after": [list(p) for p in shape]},
        )
    ends = set(node_moves)
    for lane in lanes:
        edge = plan.routes[plan.route_index[lane]].edge
        ends |= {edge.source, edge.target}
    return _settle_around(plan, values, current, ends)


def _level_with_neighbours(points: Sequence[Point], index: int, off: Point) -> Point:
    """*off*, snapped so the moved segment never leaves a square leg too short
    to round both its corners: within two turns' room of a neighbouring
    corner's far end, the segment lands level with it instead."""
    a, b = points[index], points[index + 1]
    u = (b[0] - a[0], b[1] - a[1])
    length = math.hypot(*u)
    if length < _EPS:
        return off
    n = (-u[1] / length, u[0] / length)
    shift = off[0] * n[0] + off[1] * n[1]
    for corner, far in ((index, index - 1), (index + 1, index + 2)):
        if not 0 <= far < len(points):
            continue
        leg = (points[corner][0] - points[far][0], points[corner][1] - points[far][1])
        if abs(leg[0] * u[0] + leg[1] * u[1]) >= _EPS * length:
            continue
        across = leg[0] * n[0] + leg[1] * n[1]
        left = across + shift
        if _EPS < abs(left) < 2 * MIN_TURN_ROOM:
            shift -= left
            break
    return (n[0] * shift, n[1] * shift)


def _parallel_to_grabbed(
    edited: RenderPlan, plan: RenderPlan, grabbed: str, shapes: dict[str, list[Point]]
) -> None:
    """Redraw the dragged bundle's lanes as offsets of the grabbed one.

    Each lane keeps its side of the grabbed lane and its own end points, so
    the bundle holds its order through every turn of the new path, and the
    grabbed lane's end turns move along until every lane turns with room.
    """
    before = edited.route_polylines[plan.route_index[grabbed]]
    offsets = {
        lane: lateral_offset(before, edited.route_polylines[plan.route_index[lane]])
        for lane in shapes
        if lane != grabbed
    }

    def lanes_along(shape: list[Point]) -> dict[str, list[Point]]:
        out = {grabbed: shape}
        for lane, offset in offsets.items():
            own = shapes[lane]
            out[lane] = _offset_lane(shape, own[0], own[-1], offset) or own
        return out

    drawn = lanes_along(shapes[grabbed])
    roomier = _end_turns_with_room(shapes[grabbed], list(drawn.values()))
    shapes.update(lanes_along(roomier) if roomier is not None else drawn)


def _offset_lane(
    base: Sequence[Point], start: Point, end: Point, offset: float
) -> list[Point] | None:
    """The lane *offset* to the left of *base*, from *start* to *end*.

    None when *start* or *end* does not sit on the offset lane's end runs.
    """
    candidate = offset_polyline(base, offset)
    if len(candidate) < 3:
        return None
    ends = ((start, candidate[0], candidate[1]), (end, candidate[-1], candidate[-2]))
    if any(_off_line(p, a, b) >= DRIFT_TOLERANCE for p, a, b in ends):
        return None
    return [start, *candidate[1:-1], end]


def _end_turns_with_room(
    shape: list[Point], lanes: list[list[Point]]
) -> list[Point] | None:
    """*shape* with its first and last square turns moved along until every
    lane of its bundle runs a turn's room before turning; None if all do.

    A turn moves only when the run beyond it is parallel to its end run, so
    the riser between them slides whole.
    """
    pts = list(shape)
    moved = False
    for at_start in (True, False):
        if len(pts) < 4:
            break
        seq = pts if at_start else pts[::-1]
        short = min(
            math.dist(*((lane[0], lane[1]) if at_start else (lane[-1], lane[-2])))
            for lane in lanes
            if len(lane) >= 2
        )
        deficit = MIN_TURN_ROOM - short
        e, c, d, f = seq[0], seq[1], seq[2], seq[3]
        run = (c[0] - e[0], c[1] - e[1])
        rise = (d[0] - c[0], d[1] - c[1])
        beyond = (f[0] - d[0], f[1] - d[1])
        length = math.hypot(*run)
        square = abs(run[0] * rise[0] + run[1] * rise[1]) < _EPS
        parallel = abs(run[0] * beyond[1] - run[1] * beyond[0]) < _EPS and (
            run[0] * beyond[0] + run[1] * beyond[1] > 0
        )
        if deficit <= _EPS or length < _EPS or not (square and parallel):
            continue
        if math.hypot(*beyond) - deficit < MIN_TURN_ROOM:
            continue
        step = (run[0] / length * deficit, run[1] / length * deficit)
        seq[1] = (c[0] + step[0], c[1] + step[1])
        seq[2] = (d[0] + step[0], d[1] + step[1])
        pts = seq if at_start else seq[::-1]
        moved = True
    return pts if moved else None


def _follows_drag(
    plan: RenderPlan, edited: RenderPlan, node_id: str, off: Point, dragged: set[int]
) -> bool:
    """Whether *node_id* moves by *off* with a dragged end segment.

    A port slides along its box edge and a terminus icon follows its line.  A
    hidden junction follows only when each of its other routes meets it on a
    run along *off*, which just stretches; otherwise the junction holds its
    place and the dragged line leaves it through a jog.
    """
    station: Any = edited.graph.stations[node_id]
    if not _rides_along(station):
        return False
    if node_id in edited.graph.ports or station.terminus_labels:
        return True
    for i, route in enumerate(plan.routes):
        if i in dragged or node_id not in (route.edge.source, route.edge.target):
            continue
        points = edited.route_polylines[i]
        if len(points) < 2:
            continue
        a, b = (
            (points[0], points[1])
            if route.edge.source == node_id
            else (
                points[-1],
                points[-2],
            )
        )
        run = (b[0] - a[0], b[1] - a[1])
        if abs(run[0] * off[1] - run[1] * off[0]) >= _EPS * max(math.hypot(*run), 1.0):
            return False
    return True


def _rides_along(station: Any) -> bool:
    """Whether a route end moves with a dragged end segment.

    Ports, junctions and terminus file icons sit at a route end only to
    anchor it, so they follow the run; any other station holds its place.
    """
    return node_op(station) != MoveStationEdit.OP or bool(station.terminus_labels)


def _bundle_edge(plan: RenderPlan, members: Mapping[str, int]) -> Any:
    """The edge a bundle's routes share."""
    return plan.routes[next(iter(members.values()))].edge


_spread_of: list[tuple[RenderPlan, float]] = []


def _lane_spread(plan: RenderPlan) -> float:
    """The furthest any route's lane is drawn from the node it ends at, plus
    the coordinate tolerance, so a step of exactly that width counts.

    It stays below the editor's snap step (half a station pitch): a step that
    large is a deliberate move, never a lane-width offset to take up.
    """
    for known, spread in _spread_of:
        if known is plan:
            return spread
    stations: Any = plan.graph.stations
    spread = 0.0
    for route, points in zip(plan.routes, plan.route_polylines, strict=True):
        if len(points) < 2:
            continue
        for node_id, end in (
            (route.edge.source, points[0]),
            (route.edge.target, points[-1]),
        ):
            node = stations[node_id]
            spread = max(spread, abs(end[0] - node.x), abs(end[1] - node.y))
    pitch = station_pitch(plan.graph)
    snap = min(pitch["x"], pitch["y"]) / 2
    spread = min(spread + _EPS, snap - 1.0)
    _spread_of[:] = [(plan, spread)]
    return spread


def _straight_along(points: Sequence[Point], other: int) -> bool:
    return all(abs(p[other] - points[0][other]) < _EPS for p in points)


# How much keeping a node where it is counts when settling a row: an
# invisible port or junction can shift a lane's width almost for free.
_FREE_NODE_WEIGHT = 0.1
_JUST_MOVED_BONUS = 0.5


def _settle_around(
    plan: RenderPlan,
    values: Mapping[tuple[str, str], Any],
    current: tuple[Edit, ...],
    moved: Set[str],
) -> tuple[Edit, ...]:
    """Give every line one exact coordinate along each row a move touched.

    Nodes joined by straight or nearly straight runs (off by no more than
    the map's lane spread) form one row.  Lanes sit at different offsets
    from the node line at junctions, ports and stations, so the row has one
    placement of its nodes that makes every such run exactly straight; the
    nodes take the placement that disturbs least, weighing real stations
    over free nodes and favouring what was just moved.  The step is absorbed
    by the transitions on the row's other lines.  A row whose runs disagree
    is left as drawn.
    """
    spread = _lane_spread(plan)
    for other in (1, 0):
        edited = _geometry(plan, current)
        shifts = _row_shifts(plan, edited, moved, other, spread)
        by_step: dict[float, set[str]] = {}
        for node_id, d in shifts.items():
            by_step.setdefault(round(d, 2), set()).add(node_id)
        for d, nodes in sorted(by_step.items()):
            shift = (0.0, d) if other == 1 else (d, 0.0)
            current = _shifted_nodes(plan, values, current, edited, nodes, shift)
    return current


def _row_shifts(
    plan: RenderPlan,
    edited: RenderPlan,
    moved: Set[str],
    other: int,
    spread: float,
) -> dict[str, float]:
    """How far each node on the rows through *moved* must shift along *other*.

    A run joins a row when it is straight, or nearly straight with a step the
    edits made; a step the engine drew itself (a fan, a rail spread) is the
    layout's own and is never taken up.  A row whose settle would put two
    nodes on one place is left as drawn.
    """
    stations: Any = edited.graph.stations
    links: dict[str, list[tuple[str, float]]] = {}
    for route, points, engine in zip(
        plan.routes, edited.route_polylines, plan.route_polylines, strict=True
    ):
        a, b = route.edge.source, route.edge.target
        if a == b or len(points) < 2 or len(engine) < 2:
            continue
        across = [p[other] for p in points]
        if not (
            abs(points[0][other] - points[1][other]) < _EPS
            and abs(points[-1][other] - points[-2][other]) < _EPS
            and max(across) - min(across) <= spread
        ):
            continue
        step = points[-1][other] - points[0][other]
        engine_step = engine[-1][other] - engine[0][other]
        if abs(step) > _EPS and abs(step - engine_step) < _EPS:
            continue
        lane_a = points[0][other] - _coord(stations[a], other)
        lane_b = points[-1][other] - _coord(stations[b], other)
        links.setdefault(a, []).append((b, lane_a - lane_b))
        links.setdefault(b, []).append((a, lane_b - lane_a))
    shifts: dict[str, float] = {}
    seen: set[str] = set()
    for start in sorted(moved):
        if start in seen or start not in links:
            continue
        rel = {start: 0.0}
        frontier = [start]
        consistent = True
        while frontier:
            here = frontier.pop()
            for there, delta in links[here]:
                want = rel[here] + delta
                if there not in rel:
                    rel[there] = want
                    frontier.append(there)
                elif abs(rel[there] - want) > _EPS:
                    consistent = False
        seen |= rel.keys()
        if not consistent:
            continue
        votes: dict[float, float] = {}
        for n, r in rel.items():
            base = round(_coord(stations[n], other) - r, 2)
            weight = (
                _FREE_NODE_WEIGHT if node_op(stations[n]) != MoveStationEdit.OP else 1.0
            )
            if n in moved:
                weight += _JUST_MOVED_BONUS
            votes[base] = votes.get(base, 0.0) + weight
        line = max(sorted(votes), key=lambda v: votes[v])
        row = {
            n: d
            for n, r in rel.items()
            if abs(d := line + r - _coord(stations[n], other)) > _EPS
        }
        if not _collides(stations, row, other):
            shifts.update(row)
    return shifts


def _collides(stations: Any, shifts: Mapping[str, float], axis: int) -> bool:
    """Whether moving nodes by *shifts* along *axis* lands two on one place."""
    placed: dict[tuple[int, int], str] = {}
    for sid, st in stations.items():
        d = shifts.get(sid, 0.0)
        x, y = (st.x + d, st.y) if axis == 0 else (st.x, st.y + d)
        key = (round(x), round(y))
        if key in placed and (sid in shifts or placed[key] in shifts):
            return True
        placed[key] = sid
    return False


def _coord(station: Any, axis: int) -> float:
    return float(station.x if axis == 0 else station.y)


def _shifted_nodes(
    plan: RenderPlan,
    values: Mapping[tuple[str, str], Any],
    current: tuple[Edit, ...],
    edited: RenderPlan,
    nodes: set[str],
    shift: Point,
) -> tuple[Edit, ...]:
    """Move *nodes* together by *shift*, carrying the shapes drawn to them."""
    stations: Any = edited.graph.stations
    moving = frozenset(nodes)
    current = tuple(_carry_shape_end(plan, e, moving, *shift) for e in current)
    moved = []
    for node_id in sorted(nodes):
        station = stations[node_id]
        op = node_op(station)
        before = values.get((op, node_id))
        if before is None:
            continue
        moved.append(
            edit_from_json(
                {
                    "op": op,
                    EDIT_TYPES[op].TARGET_KEY: node_id,
                    "before": EDIT_TYPES[op].value_json(before),
                    "after": [station.x + shift[0], station.y + shift[1]],
                }
            )
        )
    return _canonical(plan, [*current, *moved])


def _lane_step(
    plan: RenderPlan,
    edited: RenderPlan,
    chain: set[str],
    other: int,
    spread: float,
) -> float | None:
    """The smallest lane-width step between *chain* and a node outside it.

    None when there is none, or when a line already runs straight from the
    chain to a node outside it along that axis.
    """
    step: float | None = None
    for i, route in enumerate(plan.routes):
        ends = (route.edge.source, route.edge.target)
        inside = [n in chain for n in ends]
        if inside[0] == inside[1]:
            continue
        points = list(edited.route_polylines[i])
        if len(points) < 2:
            continue
        if not inside[0]:
            points.reverse()
        if not (
            abs(points[0][other] - points[1][other]) < _EPS
            and abs(points[-1][other] - points[-2][other]) < _EPS
        ):
            continue
        offset = points[-1][other] - points[0][other]
        if abs(offset) < _EPS:
            return None
        if abs(offset) <= spread and (step is None or abs(offset) < abs(step)):
            step = offset
    return step
