"""The crossings each committed map draws, against its stored ceiling.

A crossing is a point of the finished drawing where the strokes of two
different lines pass through one another, whatever the two share: a port, a
hub or a whole connection.  A line's stroke is the union of its drawn route
polylines with their corners rounded, so runs of one line lying on one
another are one stroke.  A line that ends on another, or turns beside it
without passing to its other side, does not cross it, and a point under a
drawn station marker is not counted: lines change order there by design.

``CEILINGS`` holds one number per curated map that renders.  A map may draw
fewer crossings than its number, never more.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from functools import cache
from pathlib import Path
from typing import Any

import pytest
from corpus_sweep import corpus_check, corpus_observed_render

ROOT = Path(__file__).resolve().parent.parent
CURATED = tuple(
    p
    for p in sorted(
        [
            *(ROOT / "examples").rglob("*.mmd"),
            *(ROOT / "tests" / "fixtures").rglob("*.mmd"),
        ]
    )
    if "invalid" not in p.parts and not p.stem.startswith("seed_")
)
CEILINGS = ROOT / "tests" / "data" / "drawn_crossings.txt"

Point = tuple[float, float]
Segment = tuple[Point, Point]

_SAME_POINT = 0.75
_SAME_DIRECTION = 0.05
_ARC_STEPS = 6
_MARKER_REACH = 10.0


@cache
def _ceilings() -> dict[str, int]:
    rows = (
        line.rsplit(" ", 1)
        for line in CEILINGS.read_text().splitlines()
        if line and not line.startswith("#")
    )
    return {name: int(count) for name, count in rows}


def _rounded(
    points: Sequence[Point], radii: Sequence[float] | None, default: float
) -> list[Point]:
    """*points* with each corner replaced by the curve drawn there."""
    pts = [
        p for i, p in enumerate(points) if i == 0 or math.dist(p, points[i - 1]) > 1e-6
    ]
    if len(pts) < 3:
        return pts
    use = radii if radii is not None and len(radii) == len(pts) - 2 else None
    out = [pts[0]]
    for i in range(1, len(pts) - 1):
        a, v, b = pts[i - 1], pts[i], pts[i + 1]
        la, lb = math.dist(a, v), math.dist(v, b)
        ua = ((a[0] - v[0]) / la, (a[1] - v[1]) / la)
        ub = ((b[0] - v[0]) / lb, (b[1] - v[1]) / lb)
        angle = math.acos(max(-1.0, min(1.0, ua[0] * ub[0] + ua[1] * ub[1])))
        radius = default if use is None else use[i - 1]
        if angle > math.pi - 1e-3 or angle < 1e-3 or not radius or radius <= 0:
            out.append(v)
            continue
        t = min(radius / math.tan(angle / 2), la / 2, lb / 2)
        p0 = (v[0] + ua[0] * t, v[1] + ua[1] * t)
        p1 = (v[0] + ub[0] * t, v[1] + ub[1] * t)
        for k in range(_ARC_STEPS + 1):
            s = k / _ARC_STEPS
            out.append(
                (
                    (1 - s) ** 2 * p0[0] + 2 * s * (1 - s) * v[0] + s * s * p1[0],
                    (1 - s) ** 2 * p0[1] + 2 * s * (1 - s) * v[1] + s * s * p1[1],
                )
            )
    out.append(pts[-1])
    return out


def _meet(a: Segment, b: Segment) -> Point | None:
    (p, q), (r, s) = a, b
    d = (q[0] - p[0]) * (s[1] - r[1]) - (q[1] - p[1]) * (s[0] - r[0])
    if abs(d) < 1e-9:
        return None
    t = ((r[0] - p[0]) * (s[1] - r[1]) - (r[1] - p[1]) * (s[0] - r[0])) / d
    u = ((r[0] - p[0]) * (q[1] - p[1]) - (r[1] - p[1]) * (q[0] - p[0])) / d
    if -1e-6 <= t <= 1 + 1e-6 and -1e-6 <= u <= 1 + 1e-6:
        return (p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1]))
    return None


def _directions(stroke: Sequence[Segment], at: Point) -> list[float]:
    """The angles at which *stroke* leaves the point *at*."""
    found = []
    for a, b in stroke:
        length = math.dist(a, b)
        t = (
            (at[0] - a[0]) * (b[0] - a[0]) + (at[1] - a[1]) * (b[1] - a[1])
        ) / length**2
        t = max(0.0, min(1.0, t))
        near = (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))
        if math.dist(near, at) > _SAME_POINT:
            continue
        if (1 - t) * length > _SAME_POINT:
            found.append(math.atan2(b[1] - a[1], b[0] - a[0]))
        if t * length > _SAME_POINT:
            found.append(math.atan2(a[1] - b[1], a[0] - b[0]))
    distinct: list[float] = []
    for angle in sorted(found):
        if not any(_turn(angle, other) < _SAME_DIRECTION for other in distinct):
            distinct.append(angle)
    return distinct


def _turn(a: float, b: float) -> float:
    return abs(math.remainder(a - b, 2 * math.pi))


def _passes(da: Sequence[float], db: Sequence[float]) -> bool:
    """Whether two of one stroke's directions round a point separate two of
    the other's: the strokes pass through one another there."""
    for i in range(len(da)):
        for j in range(i + 1, len(da)):
            lo, hi = da[i], da[j]
            sides = {
                lo < g < hi
                for g in db
                if min(_turn(g, lo), _turn(g, hi)) > _SAME_DIRECTION
            }
            if len(sides) == 2:
                return True
    return False


def visible_crossings(
    lines: Sequence[str],
    polylines: Sequence[Sequence[Point]],
    radii: Sequence[Sequence[float] | None],
    markers: Sequence[Point],
    default_radius: float,
) -> int:
    """The crossings of a drawing: route ``i`` belongs to ``lines[i]`` and is
    drawn along ``polylines[i]`` with corner ``radii[i]``; *markers* are the
    drawn stations."""
    strokes: dict[str, list[Segment]] = defaultdict(list)
    for line, points, corner in zip(lines, polylines, radii):
        path = _rounded(
            [(float(x), float(y)) for x, y in points], corner, default_radius
        )
        strokes[line] += [
            (a, b) for a, b in zip(path, path[1:]) if math.dist(a, b) > 1e-9
        ]
    boxes = {
        line: [
            (
                min(a[0], b[0]) - 1,
                max(a[0], b[0]) + 1,
                min(a[1], b[1]) - 1,
                max(a[1], b[1]) + 1,
            )
            for a, b in stroke
        ]
        for line, stroke in strokes.items()
    }
    count = 0
    names = sorted(strokes)
    for i, la in enumerate(names):
        for lb in names[i + 1 :]:
            points: list[Point] = []
            for a, (ax0, ax1, ay0, ay1) in zip(strokes[la], boxes[la]):
                for b, (bx0, bx1, by0, by1) in zip(strokes[lb], boxes[lb]):
                    if bx1 < ax0 + 1 or bx0 > ax1 - 1 or by1 < ay0 + 1 or by0 > ay1 - 1:
                        continue
                    at = _meet(a, b)
                    if at is not None and all(
                        math.dist(at, seen) > _SAME_POINT for seen in points
                    ):
                        points.append(at)
            count += sum(
                1
                for at in points
                if _passes(_directions(strokes[la], at), _directions(strokes[lb], at))
                and not any(
                    abs(at[0] - x) <= _MARKER_REACH and abs(at[1] - y) <= _MARKER_REACH
                    for x, y in markers
                )
            )
    return count


def drawn_crossings(
    plan: Any, polylines: Sequence[Sequence[Point]] | None = None
) -> int:
    """The crossings of the drawing *plan* publishes (or of that drawing with
    *polylines* in the place of its own)."""
    graph = plan.graph
    return visible_crossings(
        [route.line_id for route in plan.routes],
        plan.route_polylines if polylines is None else polylines,
        plan.route_curve_radii,
        [
            (s.x, s.y)
            for s in graph.stations.values()
            if not s.is_port and not getattr(s, "is_hidden", False)
        ],
        float(getattr(graph, "curve_radius", 0) or 10.0),
    )


@corpus_check(CURATED)
def test_a_map_draws_no_more_crossings_than_its_ceiling(path: Path) -> None:
    name = str(path.relative_to(ROOT))
    observed = corpus_observed_render(path)
    if observed is None and name not in _ceilings():
        pytest.skip("the map does not render and holds no ceiling")
    assert observed is not None, f"{name} holds a ceiling and does not render"
    assert name in _ceilings(), f"{name} has no row in {CEILINGS.name}"
    assert drawn_crossings(observed.plan) <= _ceilings()[name]


def test_two_lanes_of_one_connection_swapped_exceed_the_ceiling() -> None:
    """Two lines leave one port for another side by side; drawn so that each
    ends on the other's lane they cross once, between the two ports."""
    path = ROOT / "examples" / "topologies" / "lr_perp_bottom_exit_side_entry.mmd"
    observed = corpus_observed_render(path)
    assert observed is not None
    plan = observed.plan
    ceiling = _ceilings()[str(path.relative_to(ROOT))]
    assert drawn_crossings(plan) == ceiling
    a, b = (
        next(
            i
            for i, route in enumerate(plan.routes)
            if route.line_id == line
            and (route.edge.source, route.edge.target)
            == ("mid__exit_bottom", "dst__entry_left")
        )
        for line in ("a", "b")
    )
    polylines = [list(points) for points in plan.route_polylines]
    assert len(polylines[a]) == len(polylines[b]) > 2
    cut = len(polylines[a]) // 2
    polylines[a], polylines[b] = (
        [*polylines[a][:cut], *polylines[b][cut:]],
        [*polylines[b][:cut], *polylines[a][cut:]],
    )
    assert drawn_crossings(plan, polylines) == ceiling + 1
