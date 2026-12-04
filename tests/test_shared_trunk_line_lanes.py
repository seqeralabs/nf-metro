"""A route system's shared inter-row trunk: one lane per line, one line per lane.

Members of one route system that run one way through one inter-row gap over a
shared stretch draw one bundle there.  A line both carry keeps one lane along
the whole stretch, and no two lines ever share a lane, so the bundle's order
cannot change along it.  A trunk running the other way through that gap is a
separate bundle and stands a bundle clearance off it.
"""

from __future__ import annotations

import warnings
from itertools import combinations
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout.constants import BUNDLE_TO_BUNDLE_CLEARANCE, COORD_TOLERANCE
from nf_metro.layout.lane_plan import lane_plan_of
from nf_metro.layout.routing import normalize
from nf_metro.render import svg

ROOT = Path(__file__).parents[1]

TEST_OPTIONS = {"line_order": "span", "center_ports": False}
F8400369 = ("tests/data/canvas_placement/f8400369.mmd", TEST_OPTIONS)
ONE_PARTING = ("tests/data/shared_trunk/f8400369_one_parting.mmd", TEST_OPTIONS)
"""Every line leaves sec2 for sec3, so no parting orders sec0's born lines and
sec1's own lanes alone would order the trunk's second member."""

SHARED_TRUNKS = (
    pytest.param(*F8400369, 0, id="f8400369-gap0"),
    pytest.param(*ONE_PARTING, 0, id="one_parting-gap0"),
    pytest.param(
        *F8400369,
        1,
        id="f8400369-gap1",
        marks=pytest.mark.xfail(
            strict=True,
            reason=(
                "#2094: l1's feed from sec2's top exit to sec4 descends through sec3 "
                "after its trunk is laid, which stretches that trunk over sec3's "
                "own l1 trunk to sec5 on another lane"
            ),
        ),
    ),
)

COUNTER_RUNNERS = (pytest.param(*F8400369, id="f8400369"),)


def _gap_trunks(path: str, options: dict[str, object]) -> list[normalize._HTrunk]:
    source = ROOT / path
    graph = prepare_graph(
        source.read_text(),
        layout_options=options or None,
        source_dir=str(source.parent),
    )
    graph.permissive = True
    settles = []
    settle = svg._settle_render_geometry

    def spy(*args, **kwargs):
        settled = settle(*args, **kwargs)
        settles.append(settled)
        return settled

    with pytest.MonkeyPatch.context() as mp, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        mp.setattr(svg, "_settle_render_geometry", spy)
        svg.build_render_plan(graph, resolve_theme(graph))
    return [
        trunk
        for trunk in normalize._collect_htrunks(
            list(settles[-1].routes), include_exempt=True
        )
        if trunk.route.trunk_slot is not None
        and trunk.route.trunk_slot.gap_upper_row is not None
    ]


def _shared_stretch(a: normalize._HTrunk, b: normalize._HTrunk) -> float:
    return min(a.x_hi, b.x_hi) - max(a.x_lo, b.x_lo)


def _gap(trunk: normalize._HTrunk) -> int | None:
    assert trunk.route.trunk_slot is not None
    return trunk.route.trunk_slot.gap_upper_row


@pytest.mark.parametrize(("path", "options", "gap"), SHARED_TRUNKS)
def test_a_route_system_trunk_gives_each_line_one_lane(
    path: str, options: dict[str, object], gap: int
) -> None:
    trunks = [t for t in _gap_trunks(path, options) if _gap(t) == gap]
    defects = []
    for a, b in combinations(trunks, 2):
        if (
            a.route is b.route
            or a.route.route_system_id is None
            or a.route.route_system_id != b.route.route_system_id
            or a.sign_x != b.sign_x
            or _shared_stretch(a, b) <= COORD_TOLERANCE
        ):
            continue
        same_lane = abs(a.y - b.y) <= COORD_TOLERANCE
        if (a.route.line_id == b.route.line_id) != same_lane:
            defects.append((a.route.line_id, a.y, b.route.line_id, b.y))
    assert trunks
    assert not defects


@pytest.mark.parametrize(("path", "options"), COUNTER_RUNNERS)
def test_a_counter_running_trunk_stands_a_bundle_clearance_off(
    path: str, options: dict[str, object]
) -> None:
    trunks = _gap_trunks(path, options)
    defects = [
        (a.route.line_id, a.y, b.route.line_id, b.y)
        for a, b in combinations(trunks, 2)
        if _gap(a) == _gap(b)
        and a.sign_x != b.sign_x
        and _shared_stretch(a, b) > COORD_TOLERANCE
        and abs(a.y - b.y) < BUNDLE_TO_BUNDLE_CLEARANCE - COORD_TOLERANCE
    ]
    assert not defects


@pytest.mark.parametrize(
    ("path", "options"),
    [
        pytest.param(*F8400369, id="f8400369"),
        pytest.param(*ONE_PARTING, id="one_parting"),
    ],
)
def test_an_exit_whose_lines_run_back_along_a_u_turns_gap_carries_its_order(
    path: str, options: dict[str, object]
) -> None:
    source = ROOT / path
    graph = prepare_graph(
        source.read_text(), layout_options=options, source_dir=str(source.parent)
    )
    graph.permissive = True
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        svg.build_render_plan(graph, resolve_theme(graph))
    orders = lane_plan_of(graph).port_orders.orders
    wrap = orders["sec0__exit_left"].lines
    back = orders["sec1__exit_right"].lines
    assert wrap is not None and back is not None
    assert [lid for lid in back if lid in wrap] == [lid for lid in wrap if lid in back]


def test_a_born_line_heading_further_round_its_parting_lies_further_to_its_side() -> (
    None
):
    """sec2's top exit parts l0 for sec5, a row behind it, from l2 and l3 for
    sec3, level with it, all to the right: l0 turns further round, so the
    bundle sec0's born lines open carries it right of them all the way."""
    path, options = F8400369
    source = ROOT / path
    graph = prepare_graph(
        source.read_text(), layout_options=options, source_dir=str(source.parent)
    )
    graph.permissive = True
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        svg.build_render_plan(graph, resolve_theme(graph))
    orders = lane_plan_of(graph).port_orders.orders
    for port_id in ("sec0__exit_left", "sec2__exit_top"):
        order = orders[port_id].lines
        assert order is not None
        assert order[-1] == "l0", port_id


def test_a_u_turn_through_another_gap_lends_an_exit_no_order() -> None:
    """sec1's lines U-turn into sec2 through the gap above it, while sec2's
    right exit sends l1 and l3 back through the gap below it: no shared trunk,
    so l0, rising to sec3, keeps the exit's upper lane."""
    source = ROOT / "tests/fixtures/regressions/approach_order_junction_gap.mmd"
    graph = prepare_graph(source.read_text(), source_dir=str(source.parent))
    graph.permissive = True
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        svg.build_render_plan(graph, resolve_theme(graph))
    order = lane_plan_of(graph).port_orders.orders["sec2__exit_right"].lines
    assert order is not None
    assert order[0] == "l0"
