"""A junction fan descending beside a column nests outside the column's
stacked same-side wrap.

``sec3``'s RIGHT exit drops into ``sec4``'s RIGHT entry stacked below it, on
the lanes nearest the column's right face. The fan leaving ``sec1``'s top exit
descends past that wrap on the same face, so it stands outside the wrap's
bundle: never on one of its lanes, and never across its lead-out or lead-in.
"""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph, render_string
from nf_metro.render.svg import build_observed_render_plan
from nf_metro.themes import resolve_theme

FIXTURE = (
    Path(__file__).parent
    / "fixtures"
    / "curve_invariant_repros"
    / "stacked_wrap_fan_nesting.mmd"
)

_FAN_SOURCE = "__junction_sec1__exit_top"
_WRAP = ("sec3__exit_right", "sec4__entry_right")

Point = tuple[float, float]


def _declaration_swapped(text: str) -> str:
    """*text* with line ``l1`` declared after ``l2``."""
    lines = text.splitlines(keepends=True)
    l1 = next(i for i, line in enumerate(lines) if line.startswith("%%metro line: l1"))
    l2 = next(i for i, line in enumerate(lines) if line.startswith("%%metro line: l2"))
    lines.insert(l2, lines.pop(l1))
    return "".join(lines)


_VARIANTS = {
    "declared": FIXTURE.read_text(),
    "declaration_swapped": _declaration_swapped(FIXTURE.read_text()),
}


def _orient(a: Point, b: Point, c: Point) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _on_segment(a: Point, b: Point, c: Point) -> bool:
    return min(a[0], b[0]) <= c[0] <= max(a[0], b[0]) and min(a[1], b[1]) <= c[
        1
    ] <= max(a[1], b[1])


def _segments_meet(p1: Point, p2: Point, q1: Point, q2: Point) -> bool:
    d1, d2 = _orient(q1, q2, p1), _orient(q1, q2, p2)
    d3, d4 = _orient(p1, p2, q1), _orient(p1, p2, q2)
    if ((d1 > 0) != (d2 > 0) and d1 and d2) and ((d3 > 0) != (d4 > 0) and d3 and d4):
        return True
    return any(
        abs(d) < 1e-6 and _on_segment(a, b, c)
        for d, a, b, c in (
            (d1, q1, q2, p1),
            (d2, q1, q2, p2),
            (d3, p1, p2, q1),
            (d4, p1, p2, q2),
        )
    )


def _polylines_meet(fan: tuple[Point, ...], wrap: tuple[Point, ...]) -> bool:
    return any(
        _segments_meet(p1, p2, q1, q2)
        for p1, p2 in zip(fan, fan[1:])
        for q1, q2 in zip(wrap, wrap[1:])
    )


@pytest.mark.parametrize("text", _VARIANTS.values(), ids=_VARIANTS.keys())
def test_fan_nests_outside_the_stacked_wrap(text: str) -> None:
    render_string(text)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(text, source_dir=str(FIXTURE.parent))
        plan = build_observed_render_plan(graph, resolve_theme(graph)).plan
    fans, wraps = [], []
    for route, points in zip(plan.routes, plan.route_polylines):
        if route.edge.source == _FAN_SOURCE:
            fans.append((route.line_id, points))
        elif (route.edge.source, route.edge.target) == _WRAP:
            wraps.append((route.line_id, points))
    assert fans and wraps
    met = [
        (fan_line, wrap_line)
        for fan_line, fan in fans
        for wrap_line, wrap in wraps
        if _polylines_meet(fan, wrap)
    ]
    assert not met, f"fan lines meet stacked-wrap lines: {met}"
