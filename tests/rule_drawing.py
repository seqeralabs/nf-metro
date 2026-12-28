"""A laid-out map as the rule witnesses read it: the sealed record beside the
drawn offsets and routes."""

from __future__ import annotations

import warnings
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from corridor_drawn_order import Entry, drawn_entries
from lane_witnesses import lateral

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout.constants import graph_offset_step
from nf_metro.layout.corridor_order import CorridorRecord, strip_name
from nf_metro.layout.corridor_plan import corridor_record_of
from nf_metro.layout.lane_plan import ForcedCrossing, LanePlan, lane_plan_of
from nf_metro.layout.lane_rules import LaneRule, LaneWhy
from nf_metro.layout.routing.common import segments_properly_cross
from nf_metro.parser.model import MetroGraph, is_bypass_v
from nf_metro.render.svg import RenderPlan, build_render_plan

Point = tuple[float, float]
Edge = tuple[str, str, str]


@dataclass(frozen=True)
class Drawn:
    source: MetroGraph
    graph: MetroGraph
    plan: LanePlan
    offsets: dict[tuple[str, str], float]
    routes: dict[Edge, list[Point]]
    step: float
    render: RenderPlan

    @property
    def record(self) -> CorridorRecord:
        record = corridor_record_of(self.source)
        assert record is not None
        return record

    @cached_property
    def corridor_legs(self) -> list[Entry]:
        """Every corridor leg of every route, read from the drawn polylines."""
        return drawn_entries(self.graph, self.render, set(self.routes))

    def legs(self, key: str, *edges: Edge) -> list[float]:
        """The coordinates across corridor *key* (``x:a|b:D``) at which
        *edges* are drawn running along it."""
        found = {
            leg.c
            for leg in self.corridor_legs
            if leg.edge in edges and _key_of(leg) == key and leg.c is not None
        }
        assert found, f"none of {edges} runs along {key}"
        return sorted(found)

    def off(self, node: str, line: str) -> float:
        return self.offsets[(node, line)]

    def lateral(self, node: str, line: str) -> float:
        """*line*'s drawn coordinate across *node*'s section's lanes."""
        return lateral(self.graph, node) + self.off(node, line)

    def order(self, node: str) -> list[str]:
        """*node*'s lines up its drawn offsets."""
        return sorted(self.graph.station_lines(node), key=lambda m: self.off(node, m))

    def why(self, node: str, line: str) -> LaneWhy:
        """The record of *line*'s offset at a perpendicular port *node*, else
        of its lane there."""
        across = self.plan.tracks.perpendicular_why.get(node, {})
        return across[line] if line in across else self.plan.tracks.why[(node, line)]

    def forced(self, port: str) -> list[ForcedCrossing]:
        return [f for f in self.plan.tracks.forced if f.port == port]

    def port_lines(self, port: str) -> tuple[str, ...]:
        lines = self.plan.port_orders.orders[port].lines
        assert lines is not None, port
        return lines

    def connectors(self, port: str, line: str) -> Iterator[list[Point]]:
        """Every drawn polyline of *line* into *port* from its upstream exits,
        and from *port* to the stations it hands the line to, through
        junctions and bypass helpers."""
        graph = self.graph
        seen: set[tuple[str, str]] = set()
        for step, far in ((graph.edges_to, "source"), (graph.edges_from, "target")):
            frontier = [port]
            while frontier:
                for e in step(frontier.pop()):
                    if e.line_id != line or (e.source, e.target) in seen:
                        continue
                    seen.add((e.source, e.target))
                    points = self.routes.get((e.source, e.target, line))
                    if points:
                        yield points
                    other = getattr(e, far)
                    if other in graph.junctions or is_bypass_v(other):
                        frontier.append(other)

    def lines_cross(self, a: str, b: str) -> bool:
        """Whether any drawn route of line *a* crosses one of line *b*."""
        return any(
            _cross(first, second)
            for edge, first in self.routes.items()
            if edge[2] == a
            for other, second in self.routes.items()
            if other[2] == b
        )

    def crossings(self, port: str) -> set[frozenset[str]]:
        """The pairs of lines whose connectors through *port* cross."""
        lines = self.graph.station_lines(port)
        found = set()
        for i, a in enumerate(lines):
            for b in lines[i + 1 :]:
                if any(
                    _cross(pa, pb)
                    for pa in self.connectors(port, a)
                    for pb in self.connectors(port, b)
                ):
                    found.add(frozenset((a, b)))
        return found


def _cross(a: list[Point], b: list[Point]) -> bool:
    """Whether a segment of *a* passes through a segment of *b*, meeting it at
    neither one's end."""
    return any(
        segments_properly_cross(p, q, r, s, reject_collinear_touch=True) is not None
        for p, q in zip(a, a[1:])
        for r, s in zip(b, b[1:])
    )


def draw(path: Path) -> Drawn:
    return draw_source(path.read_text(), str(path.parent))


def _key_of(leg: Entry) -> str:
    travel = ("D", "U") if leg.key[0] == "x" else ("R", "L")
    return f"{strip_name(leg.strip)}:{travel[leg.travel < 0]}"


def draw_source(text: str, source_dir: str) -> Drawn:
    """The map *text* describes, laid out and drawn."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(text, source_dir=source_dir)
        plan = build_render_plan(graph, resolve_theme(graph))
    routes = {
        (route.edge.source, route.edge.target, route.line_id): list(points)
        for route, points in zip(plan.routes, plan.route_polylines, strict=True)
    }
    return Drawn(
        graph,
        plan.graph,
        lane_plan_of(graph),
        dict(plan.station_offsets),
        routes,
        graph_offset_step(graph),
        plan,
    )


def crossing_pairs(crossing: ForcedCrossing) -> set[frozenset[str]]:
    """The pairs *crossing* can exchange: its passing line with each line it
    crosses, or any two of the lines of a crossing within an entry's bundles
    that names no passing line."""
    lines = crossing.lines
    if crossing.rule is LaneRule.SEAM_OPPOSED_CROSSING:
        return {frozenset((a, b)) for a in lines for b in lines if a != b}
    return {frozenset((lines[0], other)) for other in lines[1:]}
