"""A junction fan descending beside a column nests outside the column's
stacked same-side wrap.

In ``stacked_wrap_fan_nesting``, ``P0``'s RIGHT exit drops into ``P1``'s RIGHT
entry stacked below it, on the lanes nearest the column's right face, and the
fan leaving ``T``'s right exit descends past that wrap on the same face: ``a``
to ``U``'s left entry and ``b`` round to ``W``'s right entry.  Both branches
turn through the one column outside the wrap's bundle, so the validated layout
is clean in either declaration order.  ``stacked_serpentine_fan_nesting`` is the
LEFT form: ``m``'s LEFT exit drops into ``k``'s LEFT entry below it while the
fan leaving ``t``'s LEFT exit staircases down past it to RIGHT entries further
west. Each fan stands outside the wrap's bundle, never on one of its lanes and
never across its lead-out or lead-in, and the LEFT fan clears it without its
branches meeting.

The ``*_outside_reach`` maps stack such wraps in the fan's column above, and on
the RIGHT also below, the span its branches descend through: they render
strict and untouched by the fan.
"""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph, render_string
from nf_metro.layout.engine import compute_layout
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.render.svg import build_observed_render_plan
from nf_metro.themes import resolve_theme

REPROS = Path(__file__).parent / "fixtures" / "curve_invariant_repros"
WRAP_LOCKS = Path(__file__).parent / "data" / "stacked_wrap_fan"
RIGHT_FIXTURE = REPROS / "stacked_wrap_fan_nesting.mmd"
LEFT_FIXTURE = REPROS / "stacked_serpentine_fan_nesting.mmd"

Point = tuple[float, float]


def _declaration_swapped(text: str, first: str, second: str) -> str:
    """*text* with line *first* declared after line *second*."""
    lines = text.splitlines(keepends=True)
    i = next(
        n for n, line in enumerate(lines) if line.startswith(f"%%metro line: {first} ")
    )
    j = next(
        n for n, line in enumerate(lines) if line.startswith(f"%%metro line: {second} ")
    )
    lines.insert(j, lines.pop(i))
    return "".join(lines)


_RIGHT = ("__junction_t__exit_right", ("p0__exit_right", "p1__entry_right"))
_LEFT = ("__junction_t__exit_left", ("m__exit_left", "k__entry_left"))

_VARIANTS = {
    "right_declared": (RIGHT_FIXTURE.read_text(), *_RIGHT),
    "right_declaration_swapped": (
        _declaration_swapped(RIGHT_FIXTURE.read_text(), "a", "b"),
        *_RIGHT,
    ),
    "left_serpentine": (LEFT_FIXTURE.read_text(), *_LEFT),
    "right_wraps_outside_reach": (
        (REPROS / "stacked_wrap_fan_outside_reach.mmd").read_text(),
        "__junction_t__exit_right",
        ("lo0__exit_right", "lo1__entry_right"),
    ),
    "left_serpentine_outside_reach": (
        (REPROS / "stacked_serpentine_fan_outside_reach.mmd").read_text(),
        "__junction_t__exit_left",
        ("hi0__exit_left", "hi1__entry_left"),
    ),
}


def _orient(a: Point, b: Point, c: Point) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _on_segment(a: Point, b: Point, c: Point) -> bool:
    return min(a[0], b[0]) <= c[0] <= max(a[0], b[0]) and min(a[1], b[1]) <= c[
        1
    ] <= max(a[1], b[1])


def _segments_meet(p1: Point, p2: Point, q1: Point, q2: Point) -> bool:
    """Touching or collinear overlap counts as meeting."""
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


def _routes_from(
    text: str, fan_source: str, wrap: tuple[str, str]
) -> tuple[list[tuple[str, tuple[Point, ...]]], list[tuple[str, tuple[Point, ...]]]]:
    render_string(text)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(text, source_dir=str(REPROS))
        plan = build_observed_render_plan(graph, resolve_theme(graph)).plan
    fans, wraps = [], []
    for route, points in zip(plan.routes, plan.route_polylines):
        if route.edge.source == fan_source:
            fans.append((route.line_id, points))
        elif (route.edge.source, route.edge.target) == wrap:
            wraps.append((route.line_id, points))
    assert fans and wraps
    return fans, wraps


@pytest.mark.parametrize(
    ("text", "fan_source", "wrap"), _VARIANTS.values(), ids=_VARIANTS.keys()
)
def test_fan_nests_outside_the_stacked_wrap(
    text: str, fan_source: str, wrap: tuple[str, str]
) -> None:
    fans, wraps = _routes_from(text, fan_source, wrap)
    met = [
        (fan_line, wrap_line)
        for fan_line, fan in fans
        for wrap_line, wrap_points in wraps
        if _polylines_meet(fan, wrap_points)
    ]
    assert not met, f"fan lines meet stacked-wrap lines: {met}"


def test_left_fan_clears_the_serpentine_as_one_unit() -> None:
    fans, _wraps = _routes_from(LEFT_FIXTURE.read_text(), *_LEFT)
    crossed = [
        (line, other)
        for i, (line, fan) in enumerate(fans)
        for other, other_fan in fans[i + 1 :]
        if _polylines_meet(fan, other_fan)
    ]
    assert not crossed, f"fan branches meet one another: {crossed}"


def _validates(text: str) -> None:
    graph = parse_metro_mermaid(text)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        compute_layout(graph, validate=True)


@pytest.mark.parametrize("swapped", [False, True], ids=["declared", "swapped"])
def test_fan_past_the_stacked_wrap_validates(swapped: bool) -> None:
    text = RIGHT_FIXTURE.read_text()
    _validates(_declaration_swapped(text, "a", "b") if swapped else text)


@pytest.mark.parametrize(
    "path", sorted(WRAP_LOCKS.glob("*.mmd")), ids=lambda path: path.stem
)
def test_fan_past_a_wide_stacked_wrap_renders_strict(path: Path) -> None:
    """Each branch of the fan turns through the column outside the wrap, whichever
    handler family draws it."""
    text = path.read_text()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        render_string(text, source_dir=str(path.parent))
    _validates(text)
