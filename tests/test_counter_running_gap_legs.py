"""Legs that run opposite ways through one inter-column gap, as drawn: each
bundle keeps its own column, a bundle clearance off the one it runs against."""

from __future__ import annotations

from pathlib import Path

from rule_drawing import draw
from test_entry_frame_through_junction import STRANDED_BRANCH_MMD, _polylines

from nf_metro.layout.constants import (
    BUNDLE_TO_BUNDLE_CLEARANCE,
    CURVE_RADIUS,
    OFFSET_STEP,
)

DATA = Path(__file__).resolve().parent / "data"
Points = list[tuple[float, float]]


def _vertical_x(points: Points, lo: float, hi: float) -> float:
    (x,) = {
        x0
        for (x0, _y0), (x1, _y1) in zip(points, points[1:])
        if x0 == x1 and lo < x0 < hi
    }
    return x


def test_a_leg_from_a_junction_inside_the_gap_turns_away_from_it() -> None:
    # __junction_sec1__exit_right stands in the 400..452 gap's left half: its
    # descent turns down a full corner radius past the junction and stands a
    # bundle clearance short of the bundle climbing into sec2.
    polylines = _polylines(STRANDED_BRANCH_MMD)
    leg = polylines["__junction_sec1__exit_right", "sec3__entry_left", "l1"]
    descent = _vertical_x(leg, 400, 452)
    climb = [
        _vertical_x(
            polylines["__junction_sec0__exit_right", "sec2__entry_left", line], 400, 452
        )
        for line in ("l0", "l2")
    ]
    assert descent - leg[0][0] >= CURVE_RADIUS
    assert descent <= min(climb) - BUNDLE_TO_BUNDLE_CLEARANCE


def test_a_junctions_climb_keeps_clear_of_the_descent_beside_it() -> None:
    # l2 climbs out of the source junction into sec1 while l1 descends into
    # sec2 through the same gap.
    routes = draw(DATA / "gate_witnesses" / "entry_runway_sibling.mmd").routes
    source = "__junction___implicit____exit_right"
    climb = _vertical_x(routes[source, "sec1__entry_left", "l2"], 196, 246)
    descent = _vertical_x(
        routes["sec0__exit_right", "sec2__entry_left", "l1"], 196, 246
    )
    assert climb - descent >= BUNDLE_TO_BUNDLE_CLEARANCE


def test_the_lines_looping_into_a_port_nest_at_the_graph_pitch() -> None:
    # l2 loops into sec3's RIGHT entry and leaves sec3 up the same sec3..sec4
    # gap into sec4.  l1 and l3 run the loop along the bottom with l2, nested
    # concentric inside it at the graph pitch, and the riser stands on the
    # gap's centre.
    drawn = draw(DATA / "landing_deal" / "multi_source.mmd")
    graph, polylines = drawn.graph, drawn.routes
    sections = graph.sections
    gap = (
        sections["sec3"].bbox_x + sections["sec3"].bbox_w,
        sections["sec4"].bbox_x,
    )

    def column(source: str, target: str, line: str) -> float:
        return _vertical_x(polylines[source, target, line], *gap)

    loop = column("sec1__exit_right", "sec3__entry_right", "l2")
    riser = column("sec3__exit_right", "sec4__entry_left", "l2")
    nest = sorted(
        column("sec2__exit_right", "sec3__entry_right", line) for line in ("l1", "l3")
    )
    assert [nest[1] - nest[0], loop - nest[1]] == [OFFSET_STEP, OFFSET_STEP]
    assert riser == sum(gap) / 2
