"""Two runs of one line with a turn between them hold two lanes, in the order
the turn states."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout import corridor_membership as membership
from nf_metro.layout.corridor_order import _Seating
from nf_metro.parser.model import PortSide
from nf_metro.render.svg import build_render_plan

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "run_patterns"
FORKS = (
    "fork_top_exit_to_right_entries_below_and_level",
    "fork_bottom_exit_to_bottom_and_right_entries",
    "fork_top_exit_to_top_and_right_entries",
    "fork_top_exit_to_left_entry_above_and_right_below",
)


def _arm(*runs: tuple[str, int, int]) -> list[SimpleNamespace]:
    return [SimpleNamespace(axis=a, lateral=("gap", at), sign=s) for a, at, s in runs]


OUT, OVER = ("x", 0, -1), ("y", 0, 1)
SHORT = _arm(OUT, OVER, ("x", 3, 1), ("y", 5, -1))
DOWN = _arm(OUT, OVER, ("x", 1, 1), ("y", 1, 1), ("x", 2, 1), ("y", 6, -1))
UP = _arm(OUT, OVER, ("x", 1, -1), ("y", 2, 1), ("x", 4, 1))
APART = _arm(OUT, ("y", 7, 1), ("x", 1, 1), ("y", 1, 1))


def _seating(folded, spans=None) -> _Seating:
    """The seat stage over stated runs alone, each run's usable stretch taken
    from *spans*."""
    seating = object.__new__(_Seating)
    seating.folded = folded
    seating.run_entries = {
        (edge, run): [SimpleNamespace(edge=edge, run=run)] for edge, run in spans or {}
    }
    seating.interval = lambda e: (spans or {})[(e.edge, e.run)]
    return seating


def _side(arms, a, b, spans=None) -> int:
    folded = {("s", name, "l"): runs for name, runs in arms.items()}
    held = {
        (("s", name, "l"), run): span for (name, run), span in (spans or {}).items()
    }
    first, second = (
        SimpleNamespace(edge=("s", name, "l"), run=run) for name, run in (a, b)
    )
    return _seating(folded, held).turned_off(first, second)


@pytest.mark.parametrize(
    ("arms", "a", "b", "side"),
    [
        pytest.param({"t": DOWN}, ("t", 1), ("t", 3), 1, id="one-connection"),
        pytest.param({"t": DOWN, "u": SHORT}, ("u", 1), ("t", 3), 1, id="sibling"),
        pytest.param({"t": UP, "u": SHORT}, ("u", 1), ("t", 3), -1, id="sibling-up"),
        pytest.param({"t": DOWN, "u": UP}, ("u", 3), ("t", 3), 1, id="parted"),
        pytest.param({"t": DOWN, "u": SHORT}, ("u", 1), ("t", 1), 0, id="shared-run"),
        pytest.param({"t": APART, "u": SHORT}, ("u", 1), ("t", 3), 0, id="never-one"),
    ],
)
def test_the_turn_between_two_runs_states_their_order(arms, a, b, side) -> None:
    assert (_side(arms, a, b), _side(arms, b, a)) == (side, -side)


def test_arms_that_join_state_the_order_from_the_run_they_end_on() -> None:
    long = _arm(("y", 1, 1), ("x", 1, 1), ("y", 4, 1), ("x", 6, 1))
    short = _arm(("y", 4, 1), ("x", 6, 1))
    folded = {("s", "t", "l"): long, ("q", "t", "l"): short}
    early = SimpleNamespace(edge=("s", "t", "l"), run=0)
    joined = SimpleNamespace(edge=("q", "t", "l"), run=0)
    seating = _seating(folded)
    assert seating.turned_off(early, joined) == 1
    assert seating.turned_off(joined, early) == -1


@pytest.mark.parametrize(("pinned", "side"), [(120, 1), (300, 0)])
def test_a_run_on_its_ports_level_is_one_stroke_where_the_stretches_meet(
    pinned, side
) -> None:
    """The arms' first level runs state two laterals; they can hold one lane
    only where the pinned level lies in the other's stretch."""
    spans = {("u", 1): (pinned, pinned), ("t", 1): (0, 194)}
    assert _side({"t": APART, "u": SHORT}, ("u", 1), ("t", 3), spans) == side


@pytest.mark.parametrize(("next_run", "one"), [((340, 390), False), ((600, 650), True)])
def test_a_run_shares_a_track_only_short_of_its_own_next_run(next_run, one) -> None:
    """The two arms' third runs have stretches that meet from 560 on; the
    first arm travels on from there to its own next run, so it can lie there
    only where that run lies further on."""
    t, u = ("s", "t", "l"), ("s", "u", "l")
    spans = {(t, 2): (146, 900), (t, 4): next_run, (u, 2): (560, 900)}
    seating = _seating({t: DOWN, u: SHORT}, spans)
    assert seating.one_stroke((t, 2), (u, 2)) is one


@pytest.mark.parametrize(
    ("sign", "onward", "side"), [(1, 1, 1), (1, -1, 0), (-1, 1, 1), (-1, -1, 1)]
)
def test_arms_on_one_lead_part_at_the_nearer_turn_the_record_states(
    sign, onward, side
) -> None:
    """One arm turns in the gap past the port, its sibling in the band past
    that gap; the open stretch the first may use holds the second's level.
    The first turns with its sibling only where it goes the same way and then
    on past it."""
    gap = _arm(OUT, ("y", 1, sign), ("x", 3, onward))
    band = [*_arm(OUT), SimpleNamespace(axis="y", lateral=("band", 0), sign=1)]
    spans = {("u", 1): (120, 120), ("t", 1): (float("-inf"), 200)}
    assert _side({"t": gap, "u": band}, ("u", 1), ("t", 1), spans) == side
    assert _side({"t": gap, "u": band}, ("t", 1), ("u", 1), spans) == -side


def _fork(name):
    """The drawn sections of the fork map *name* and its arms' points by the
    section they reach."""
    path = FIXTURES / f"{name}.mmd"
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    plan = build_render_plan(graph, resolve_theme(graph))
    arms = {
        route.edge.target.split("__")[0]: points
        for route, points in zip(plan.routes, plan.route_polylines, strict=True)
        if route.edge.source.startswith("__junction")
    }
    assert len(arms) == 2
    return plan.graph.sections, arms


@pytest.mark.parametrize(
    ("name", "lower", "upper"),
    [
        ("fork_top_exit_to_left_entry_above_and_right_below", "u", "t"),
        ("fork_top_exit_to_right_entry_below_and_left_entry_above_right", "t", "u"),
        (
            "fork_top_exit_to_bottom_entry_below_left_and_left_entry_above_right",
            "t",
            "u",
        ),
        (
            "fork_top_exit_to_right_entry_below_left_and_right_entry_above_left",
            "t",
            "u",
        ),
    ],
)
def test_the_branch_to_the_lower_target_turns_in_the_gap_over_its_source(
    name, lower, upper
) -> None:
    sections, arms = _fork(name)
    turn = min(y for _x, y in arms[lower])
    assert sections[upper].bbox_y + sections[upper].bbox_h < turn < sections["s"].bbox_y


def test_a_branch_that_travels_on_past_its_siblings_turn_rides_to_it() -> None:
    _sections, arms = _fork(
        "fork_top_exit_to_top_entry_above_right_and_left_entry_above_right"
    )
    assert arms["t"][1] == arms["u"][1]


@pytest.mark.parametrize("name", FORKS)
def test_a_forks_arms_draw_every_run_they_record(name) -> None:
    for points in _fork(name)[1].values():
        assert all(
            (x0 == x1) != (y0 == y1)
            for (x0, y0), (x1, y1) in zip(points, points[1:], strict=False)
        )


@pytest.mark.parametrize(
    ("side", "target_row", "pattern"),
    [
        (PortSide.TOP, 2, "x#S y<S x>S y>S x>T y#T"),
        (PortSide.TOP, 1, "x#S y<S x>T y#T"),
        (PortSide.TOP, 0, "x#S y<S x>T y#T"),
        (PortSide.BOTTOM, 0, "x#S y>S x>S y<S x>T y#T"),
        (PortSide.BOTTOM, 1, "x#S y>S x>T y#T"),
        (PortSide.BOTTOM, 2, "x#S y>S x>T y#T"),
    ],
)
def test_a_staged_wrap_crosses_back_only_to_a_row_behind_its_exit(
    side, target_row, pattern
) -> None:
    cells = {
        "s": SimpleNamespace(rows=(1, 1)),
        "t": SimpleNamespace(rows=(target_row, target_row)),
    }
    runs = SimpleNamespace(
        grid=SimpleNamespace(cells=cells),
        e=SimpleNamespace(
            src=SimpleNamespace(section="s", side=side),
            tgt=SimpleNamespace(section="t", side=PortSide.RIGHT),
        ),
    )
    assert membership._staged_wrap_out(runs) == pattern


def _leaving_arm(*runs: tuple[str, int, int, bool]) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(axis=a, lateral=("gap", at), sign=s, leaves=leaves)
        for a, at, s, leaves in runs
    ]


LEAD = (("x", 0, -1, False), ("y", 0, 1, False))
CARRIER = _leaving_arm(*LEAD, ("x", 1, -1, False), ("y", 1, 1, False))
HAND_OVER = _leaving_arm(*LEAD, ("x", 1, 1, True), ("y", 2, 1, False))
NO_LEAVER = _leaving_arm(*LEAD, ("x", 1, 1, False), ("y", 2, 1, False))
CARRIER_DOWN = _leaving_arm(*LEAD, ("x", 1, 1, False), ("y", 1, 1, False))


@pytest.mark.parametrize(
    ("arms", "side"),
    [
        pytest.param({"c": CARRIER, "h": HAND_OVER}, -1, id="hand-over-first"),
        pytest.param({"c": CARRIER_DOWN, "h": HAND_OVER}, 0, id="same-way"),
        pytest.param({"c": CARRIER, "h": NO_LEAVER}, 0, id="no-leaver"),
    ],
)
def test_a_run_leaving_a_shared_track_in_one_gap_turns_off_it_first(arms, side) -> None:
    """Two arms of one line part in one gap, one up and one down; the one
    that leaves the shared track there lies on the side the lead comes
    from, so the track runs on to the other."""
    assert (_side(arms, ("c", 2), ("h", 2)), _side(arms, ("h", 2), ("c", 2))) == (
        side,
        -side,
    )
