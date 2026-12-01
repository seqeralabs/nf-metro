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
from typing import Any

import networkx as nx

from nf_metro.edits.geometry import (
    carried_nodes,
    engine_values,
    lane_order,
    node_op,
    station_pitch,
)
from nf_metro.edits.model import (
    EDIT_TYPES,
    Box,
    BundleOrderEdit,
    Edit,
    EditsFormatError,
    FitCanvasEdit,
    MoveJunctionEdit,
    MoveLegendEdit,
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
from nf_metro.layout.constants import DIAGONAL_RUN, EDGE_TO_BUNDLE_CLEARANCE
from nf_metro.layout.geometry import spans_share_corridor
from nf_metro.layout.pass_metrics import active_curve_radius
from nf_metro.parser.model import PortSide
from nf_metro.render.bridges import BridgeInvariantError
from nf_metro.render.plan import FrozenMap, FrozenRecord, RenderPlan, with_fields

NODE_MOVES = (MoveStationEdit, MovePortEdit, MoveJunctionEdit)

# Beyond this distance (px) between an edit's ``before`` and the geometry it
# is applied to, the engine's layout has moved since the edit was made.
DRIFT_TOLERANCE = 1.0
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
        self._move_node(edit.port, edit, report)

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
        :meth:`reconnect_lines` joins them instead.
        """
        graph: Any = self.plan.graph
        meeting: dict[tuple[str, str], int] = {}
        for route in self.plan.routes:
            for node in {route.edge.source, route.edge.target}:
                key = (node, route.line_id)
                meeting[key] = meeting.get(key, 0) + 1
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
                was, now = graph.stations[node], self.stations[node]
                lane_end = engine[0] if at_start else engine[-1]
                want = (now.x + lane_end[0] - was.x, now.y + lane_end[1] - was.y)
                end = self.polylines[i][0] if at_start else self.polylines[i][-1]
                dx, dy = want[0] - end[0], want[1] - end[1]
                if math.hypot(dx, dy) < DRIFT_TOLERANCE:
                    continue
                self.move_end(i, at_start, dx, dy)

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
                moved = _slid_corner(points[k], points[other], run.across_axis, delta)
                if moved is None:
                    return
                moves.append((run.route, k, moved))
        for route, k, moved in moves:
            self.polylines[route][k] = moved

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


def _slid_corner(corner: Point, other: Point, axis: int, delta: float) -> Point | None:
    """*corner* moved *delta* along *axis*, keeping its leg to *other* on its line.

    None when the leg would shrink to nothing or turn back on itself.
    """
    leg = (corner[0] - other[0], corner[1] - other[1])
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
        xs.append(work.legend_xy[0] + (work.plan.legend_w if high else 0.0))
        ys.append(work.legend_xy[1] + (work.plan.legend_h if high else 0.0))
    return xs, ys


def _fitted_window(plan: RenderPlan, work: _Working) -> Box:
    """The window round *work*'s content with the engine's margins, the title
    clear above it as the engine leaves it."""
    low = _content_origin(work)
    engine = _content_origin(_Working(plan))
    high = _content_extent(work)
    x, y = low[0] - engine[0], low[1] - engine[1]
    return Box(x, y, high[0] + plan.padding - x, high[1] + plan.padding - y)


def _window(plan: RenderPlan, work: _Working) -> Box:
    """The window of the map *work* is drawn in.

    A kept window grows to hold the content; a fit (``true``) is the fitted
    window itself; with no canvas edit the engine's canvas grows to the right
    and down as the content does.
    """
    fitted = _fitted_window(plan, work)
    if work.canvas is True:
        return fitted
    if isinstance(work.canvas, Box):
        return _union(work.canvas, fitted)
    return Box(
        0.0,
        0.0,
        max(float(plan.svg_width), fitted.x + fitted.w),
        max(float(plan.svg_height), fitted.y + fitted.h),
    )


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
    work.attach_ends()
    work.reconnect_lines()
    work.grow_sections({e.target for e in changeset if isinstance(e, SectionBboxEdit)})
    work.clear_corridors()
    work.enforce_rules(report)

    graph = work.frozen_graph()
    polylines = tuple(tuple(points) for points in work.polylines)
    radii = tuple(work.radii)
    if not full:
        geometry_only = replace(
            plan,
            graph=graph,
            route_polylines=polylines,
            route_curve_radii=radii,
            labels=tuple(work.labels),
            header_placements=FrozenMap(tuple(work.headers.items())),
            legend_x=work.legend_xy[0],
            legend_y=work.legend_xy[1],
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
    window = _window(plan, work)
    origin = (round_coord(window.x), round_coord(window.y))
    svg_width = math.ceil(window.x + window.w - origin[0])
    svg_height = math.ceil(window.y + window.h - origin[1])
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
        title_x=plan.title_x + origin[0],
        title_y=plan.title_y + origin[1],
        logo_x=plan.logo_x + origin[0],
        logo_y=plan.logo_y + origin[1],
        manifest=manifest,
        legend_x=work.legend_xy[0],
        legend_y=work.legend_xy[1],
        group_bands=tuple(work.group_bands),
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
    """The boxes round what a section draws: its nodes, and its line bends.

    Stations, file icons and junctions count by their centre with their
    labels, as the engine measures its padding.  Bends of the lines inside
    the section form the second box; the ports on its edge and the ends of
    lines stopping at them count in neither.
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


def _engine_section_padding(plan: RenderPlan) -> Point:
    """The engine's usual gap between a section's box and its nodes, per axis."""
    graph: Any = plan.graph
    gaps: tuple[list[float], list[float]] = ([], [])
    for section in graph.sections.values():
        found = _section_content(plan, section.id)
        if not section.draws_box or found is None:
            continue
        nodes = found[0]
        gaps[0].extend(
            (
                nodes.x - section.bbox_x,
                section.bbox_x + section.bbox_w - nodes.x - nodes.w,
            )
        )
        gaps[1].extend(
            (
                nodes.y - section.bbox_y,
                section.bbox_y + section.bbox_h - nodes.y - nodes.h,
            )
        )
    return (_most_common(gaps[0]), _most_common(gaps[1]))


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
    nodes, bends = found
    box = _padded(nodes, *_engine_section_padding(plan))
    if bends is not None:
        box = _union(box, _padded(bends, MIN_TURN_ROOM, MIN_TURN_ROOM))
    current = _fold(
        plan,
        values,
        current,
        {"op": "section_bbox", "section": section_id, "after": asdict(box)},
    )
    for port in graph.ports.values():
        station = graph.stations.get(port.id)
        if station is None or station.section_id != section_id:
            continue
        x, y = station.x, station.y
        if port.side is PortSide.LEFT:
            x = box.x
        elif port.side is PortSide.RIGHT:
            x = box.x + box.w
        elif port.side is PortSide.TOP:
            y = box.y
        else:
            y = box.y + box.h
        if abs(x - station.x) > _EPS or abs(y - station.y) > _EPS:
            current = _fold(
                plan,
                values,
                current,
                {"op": MovePortEdit.OP, "port": port.id, "after": [x, y]},
            )
    return current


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
    if isinstance(edit, FitCanvasEdit):
        return not isinstance(edit.before, Box) or bool(engine.close_to(edit.before))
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
    if isinstance(edit, FitCanvasEdit):
        return replace(edit, before=engine) if isinstance(edit.after, Box) else edit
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
        # A node inside a moved section is drawn away from its engine place,
        # so the shapes it carries move by the change from where it is drawn.
        edited = _geometry(plan, current)
        stations: Any = edited.graph.stations
        drawn = stations[target]
        dx, dy = edit.after[0] - drawn.x, edit.after[1] - drawn.y
        if math.hypot(dx, dy) < _EPS:
            return current
        moving = frozenset({target})
        current = tuple(_carry_shape_end(plan, e, moving, dx, dy) for e in current)
        current = _canonical(plan, [*current, edit])
        for rider in _riders(plan, edited, target):
            r = stations[rider]
            current = _fold(
                plan,
                values,
                current,
                {
                    "op": MoveStationEdit.OP,
                    "station": rider,
                    "after": [r.x + dx, r.y + dy],
                },
            )
        return _settle_around(plan, values, current, {target})
    if isinstance(edit, BundleOrderEdit):
        current = _reordered_shapes(plan, current, edit)
    return _canonical(plan, [*current, edit])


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
