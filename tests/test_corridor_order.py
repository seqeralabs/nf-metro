"""The corridor record against the drawing.

:mod:`corridor_drawn_order` reads the legs a render draws (keyed by the
corridor membership's whole-strip keys) and which of two legs running beside
one another is drawn on the other's travel-right.  The record's seats, built
from the corridor stage's stated inputs, are what the drawing is seated from:
the relation they give every such pair is the drawn one.  How many crossings
a map may draw is held per map by ``test_drawn_crossings.py``.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import corridor_drawn_order as drawn_order
import pytest
from corpus_sweep import CORRIDOR_REDECISIONS, corpus_check, corpus_observed_render

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout.constants import (
    BUNDLE_TO_BUNDLE_CLEARANCE,
    CURVE_RADIUS,
    EDGE_TO_BUNDLE_CLEARANCE,
    OFFSET_STEP,
)
from nf_metro.layout.corridor_membership import End, RunLegs, flat_legs
from nf_metro.layout.corridor_order import (
    CorridorCrossing,
    CorridorOrders,
    LegEnd,
    SeatBlock,
    SeatGroup,
    SeatLane,
    Vote,
    _Rule,
    _Seating,
    corridor_seats,
    group_limits,
    hug_clearance,
    join_side,
    lane_join,
    side_join,
    straight_join,
    travel_right,
)
from nf_metro.layout.corridor_rules import VoteKind
from nf_metro.layout.routing.invariants import CurveInvariantError
from nf_metro.parser.model import PortSide
from nf_metro.render.svg import build_render_plan

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"
FIXTURES = ROOT / "tests" / "fixtures"
CURATED = tuple(
    p
    for p in sorted([*EXAMPLES.rglob("*.mmd"), *FIXTURES.rglob("*.mmd")])
    if "invalid" not in p.parts and not p.stem.startswith("seed_")
)


def _drawn(
    path: Path,
) -> tuple[list[drawn_order.Entry], dict[tuple[int, int], int]] | None:
    """The drawn corridor legs of the map at *path* and the drawn relation of
    each two that run beside one another, or ``None`` where it renders no
    corridor plan."""
    observed = corpus_observed_render(path)
    found = CORRIDOR_REDECISIONS[path]
    if observed is None or found.plan is None:
        return None
    plan = observed.plan
    entries = drawn_order.drawn_entries(plan.graph, plan, set(found.plan.paths))
    return entries, drawn_order.drawn_relations(entries)


def _nth(legs: Iterable[tuple[Any, Any, int]]) -> dict[tuple[Any, Any, int], int]:
    """Per ``(edge, key, leg)``, the leg's place among its connection's legs
    in that key."""
    seen: dict[tuple[Any, Any], int] = defaultdict(int)
    out: dict[tuple[Any, Any, int], int] = {}
    for edge, key, leg in sorted(legs, key=lambda found: (found[0], found[2])):
        out[(edge, key, leg)] = seen[(edge, key)]
        seen[(edge, key)] += 1
    return out


def record_seats(
    path: Path, orders: CorridorOrders | None = None
) -> tuple[tuple[CorridorCrossing, ...], Mapping[tuple[Any, int], float]] | None:
    """What the corridor record of the map at *path* states: its crossings
    and every leg's seat, placed as the last routing pass placed them.  With
    *orders*, the record the stage seats from them in the place of its
    rule's."""
    if corpus_observed_render(path) is None:
        return None
    record = CORRIDOR_REDECISIONS[path].record
    placement = CORRIDOR_REDECISIONS[path].placement
    if record is None or placement is None:
        return None
    crossings = record.crossings
    groups = record.seats
    if orders is not None:
        inputs = CORRIDOR_REDECISIONS[path].order_inputs
        assert inputs is not None
        crossings = orders.crossings
        groups = corridor_seats(
            inputs,
            orders,
            pitch=groups.pitch,
            radius=groups.radius,
            clearance=groups.clearance,
        )
    return crossings, groups.seats(placement.boxes, placement.lanes)


def record_rows(
    path: Path, orders: CorridorOrders | None = None
) -> frozenset[str] | None:
    """A row for every two legs drawn beside one another whose order the
    corridor record of the map at *path* (the record seated from *orders*,
    given them) states otherwise than drawn:
    ``order <strip> <line>:<travel> <line>:<travel>``.

    A drawn leg is the record's leg of the same connection and key, in turn."""
    found = _drawn(path)
    stated = record_seats(path, orders)
    record = CORRIDOR_REDECISIONS[path].record
    if found is None or stated is None or record is None:
        return None
    entries, drawn_relations = found
    _crossings, seats = stated
    keyed = {
        (edge, key, leg): seats[(edge, leg)]
        for edge, leg in seats
        for key in [flat_legs(record.runs[edge])[0][leg].key]
        if key is not None
    }
    turn = _nth(keyed)
    place = {
        (edge, (key.axis, key.low, key.high, int(key.travel.sign)), turn[ref]): (
            key,
            keyed[ref],
        )
        for ref in keyed
        for edge, key, _leg in [ref]
    }
    drawn_turn = _nth((e.edge, e.key, e.ordinal) for e in entries)
    rows: set[str] = set()
    for (x, y), drawn in drawn_relations.items():
        first, second = entries[x], entries[y]
        a, b = (
            place.get((e.edge, e.key, drawn_turn[(e.edge, e.key, e.ordinal)]))
            for e in (first, second)
        )
        stated_relation = 0
        if a is not None and b is not None:
            d = (a[1] - b[1]) * travel_right(a[0])
            stated_relation = (d > 0) - (d < 0)
        if stated_relation != drawn:
            rows.add(
                f"order {first.strip} {first.line}:{first.travel:+d} "
                f"{second.line}:{second.travel:+d}"
            )
    return frozenset(rows)


@corpus_check(CURATED)
def test_the_record_orders_every_pair_as_drawn(path: Path) -> None:
    """The drawing is seated from the record, so the two state one order:
    no pair is ordered otherwise by the record than drawn."""
    rows = record_rows(path)
    if rows is None:
        pytest.skip("no corridor plan rendered")
    assert sorted(rows) == []


def test_the_record_reads_no_drawn_geometry() -> None:
    """The record reads stated inputs only: no box extent, route or polyline is
    named in it."""
    source = ROOT / "src" / "nf_metro" / "layout" / "corridor_order.py"
    names: set[str] = set()
    for node in ast.walk(ast.parse(source.read_text())):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.alias):
            names.add(node.name)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
    banned = {
        name
        for name in names
        if name.startswith(("bbox_", "route"))
        or "polyline" in name.lower()
        or name in {"routes", "points", "waypoints"}
    }
    assert not banned


def _inside_turn(relation: int, join: bool, *runs: int) -> Vote:
    edge = ("a", "b", "line")
    return Vote(
        0,
        relation,
        join,
        0,
        LegEnd(edge, runs[0], join),
        VoteKind.TURN_INSIDE,
        runs=frozenset((edge, run) for run in runs),
    )


def test_a_run_joining_and_leaving_inside_another_lies_on_its_leaving_side() -> None:
    """A run whose two turns both lie inside another line's run, toward
    opposite sides, takes the side it turns off to; a join and a turn-off of
    two different runs keep the joining side.  Several runs making one turn
    all count as making it, whichever is met first."""
    off = _inside_turn(1, False, 2)

    for joining, side in (((2,), 1), ((4,), -1), ((2, 4), 1), ((4, 2), 1)):
        votes = {"join": _inside_turn(-1, True, *joining), "off": off}
        assert _Rule.decide([0], votes)[0] == {0: side}


def test_a_turn_several_runs_make_is_one_vote_naming_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On this map two connections of one line join another line's run at one
    turn, and only one of them leaves it again inside that run."""
    path = Path("tests/fixtures/topologies/shared_entry_bundle_order_repro.mmd")
    decide = _Rule.decide
    shared: list[tuple[Vote, Vote]] = []

    def record(roots, votes):
        inside = [v for v in votes.values() if v.kind is VoteKind.TURN_INSIDE]
        shared.extend(
            (join, off)
            for join in inside
            for off in inside
            if join.join and not off.join and roots[join.co] == roots[off.co]
            if len(join.runs) > 1 and join.runs & off.runs
        )
        return decide(roots, votes)

    monkeypatch.setattr(_Rule, "decide", staticmethod(record))
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    build_render_plan(graph, resolve_theme(graph))
    assert any(join.runs - off.runs for join, off in shared)


def test_a_line_leaving_a_shared_run_early_leaves_no_empty_lane() -> None:
    """``rnaseq`` joins the row gap's leftward run beside ``annotation`` and
    turns down off it long before ``riboseq`` and ``annotation`` reach the
    left margin: those two run one pitch apart, with ``rnaseq`` below."""
    path = Path("tests/fixtures/curve_invariant_repros/riboseq_inter_row_corridor.mmd")
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    plan = build_render_plan(graph, resolve_theme(graph))
    level = {}
    for route, points in zip(plan.routes, plan.route_polylines, strict=True):
        if len(points) == 6 and route.edge.target in {
            "te__entry_left",
            "orf_calling__entry_left",
            "psite_id__entry_left",
        }:
            level[route.line_id] = points[2][1]

    assert level["annotation"] - level["riboseq"] == pytest.approx(OFFSET_STEP)
    assert level["rnaseq"] - level["annotation"] == pytest.approx(OFFSET_STEP)


def test_two_walled_blocks_stand_in_the_order_that_leaves_them_room() -> None:
    """At ``label_angle: 10`` the gap ``riboseq`` descends between two packed
    sections stands 12px right of the gap ``rnaseq`` descends between two
    packed sections of the next row, and no grid boundary parts either:
    ``rnaseq`` lies low of ``riboseq`` by their clearance, the one order with
    a layout."""
    path = ROOT / "tests/fixtures/curve_invariant_repros/riboseq_inter_row_corridor.mmd"
    graph = prepare_graph(
        path.read_text(),
        source_dir=str(path.parent),
        layout_options={"label_angle": 10.0},
    )
    plan = build_render_plan(graph, resolve_theme(graph))

    def descents(source: str, target: str) -> list[float]:
        (route,) = (
            r
            for r in plan.routes
            if r.edge.source == source and r.edge.target == target
        )
        return [a[0] for a, b in pairwise(route.points) if a[0] == b[0]]

    riboseq = descents(
        "__junction_preprocessing__exit_right",
        "__merge_orf_calling__entry_left__riboseq",
    )[0]
    rnaseq = descents("__junction_alignment__exit_right", "te__entry_left")[-1]
    assert riboseq - rnaseq >= BUNDLE_TO_BUNDLE_CLEARANCE


def test_rooms_order_two_walled_blocks_only_where_their_spacing_is_one() -> None:
    """Two walled blocks stand with the lower room middle low.  Blocks that
    travel opposite ways and share a line owe each other a spacing that
    depends on which lies low, so their rooms state no order; without the
    shared line, or travelling the same way, they do."""
    seating = SimpleNamespace(
        walled=lambda members: True, room_middle=lambda block: block.middle
    )

    def block(right: bool, middle: float) -> SimpleNamespace:
        return SimpleNamespace(right=right, middle=middle)

    def members(*lines: str) -> list[SimpleNamespace]:
        return [SimpleNamespace(line=line) for line in lines]

    def low(a: Any, a_lines: Any, b: Any, b_lines: Any) -> bool | None:
        return _Seating.low_by_room(seating, a, a_lines, b, b_lines)  # type: ignore[arg-type]

    lower, higher = block(True, 100.0), block(False, 140.0)
    assert low(lower, members("a", "b"), higher, members("b")) is None
    assert low(higher, members("b"), lower, members("a", "b")) is None
    assert low(lower, members("a"), higher, members("b")) is True
    assert low(higher, members("b"), lower, members("a")) is False
    same_way = block(True, 140.0)
    assert low(lower, members("a", "b"), same_way, members("b")) is True

    assert low(lower, members("a"), block(False, 100.0), members("b")) is None
    seating.walled = lambda members: len(members) > 1
    assert low(lower, members("a"), higher, members("b")) is None


@pytest.mark.parametrize("angle", [-45.0, 45.0])
@pytest.mark.parametrize(
    "name",
    ["stacked_top_entry_flanked_riser", "stacked_top_entry_flanked_riser_crossline"],
)
def test_a_riser_beside_a_widened_box_rises_once(name: str, angle: float) -> None:
    """A slanted label widens ``c``, and the connection off its right side
    into ``d`` rises once in the column gap between them: the gap holds the
    riser, so it never jogs back between two risers."""
    path = EXAMPLES / "topologies" / f"{name}.mmd"
    graph = prepare_graph(
        path.read_text(),
        source_dir=str(path.parent),
        layout_options={"label_angle": angle},
    )
    plan = build_render_plan(graph, resolve_theme(graph))
    (route,) = (
        r
        for r in plan.routes
        if r.edge.source == "c__exit_right" and r.edge.target == "d__entry_left"
    )
    risers = [a[0] for a, b in pairwise(route.points) if a[0] == b[0]]
    assert len(risers) == 1
    c, d = graph.sections["c"], graph.sections["d"]
    assert c.bbox_x + c.bbox_w < risers[0] < d.bbox_x


_OWNER_7RP_8 = (
    "#2094 7rp-8: the row gap is not sized for the up-and-over corner the "
    "chosen corridor draws, so the render aborts on a bundle-order check"
)


@pytest.mark.parametrize(
    "name",
    [
        pytest.param(
            name,
            marks=pytest.mark.xfail(
                strict=True, raises=CurveInvariantError, reason=_OWNER_7RP_8
            ),
        )
        for name in ("packed_cell_cellmate_bypass", "manual_rl_row_nonconsumer_bypass")
    ],
)
def test_port_mates_turn_back_as_one_bundle(name: str) -> None:
    """At ``y_spacing: 90`` the two lines from ``normalization``'s bottom exit
    to ``consensus``'s top entry turn out and back between the two rows.  They
    leave one port and reach one port by the same runs, so the run they turn
    back on holds them a lane pitch apart, one inside the other, and each
    line's two corners fit that run."""
    path = EXAMPLES / "topologies" / f"{name}.mmd"
    graph = prepare_graph(
        path.read_text(),
        source_dir=str(path.parent),
        layout_options={"y_spacing": 90.0},
    )
    plan = build_render_plan(graph, resolve_theme(graph))
    routes = [
        r
        for r in plan.routes
        if r.edge.source == "normalization__exit_bottom"
        and r.edge.target == "consensus__entry_top"
    ]
    assert len(routes) == 2
    turns = []
    for route in routes:
        _lead, _out, (a, b), _back, _reach = pairwise(route.points)
        assert a[0] == b[0]
        radii = route.curve_radii
        assert abs(b[1] - a[1]) >= radii[1] + radii[2] - 1e-6
        turns.append(a[0])
    assert abs(turns[0] - turns[1]) == pytest.approx(OFFSET_STEP)


def test_a_branch_meeting_its_trunk_head_on_holds_the_lane_it_meets() -> None:
    """A merge branch climbs to the first turn of its sibling's trunk, where
    the sibling descends into that turn from across the trunk: it turns onto
    the trunk as a side join does and holds the lane of the descent it meets.
    A branch that stops on the trunk's side, or comes into that turn the way
    the descent does, holds no sibling's lane; one that rides on as the
    trunk's next run holds that run's."""
    trunk = [
        RunLegs("y", ("band", 0), ("gap", 1), ("gap", 1), 1, ()),
        RunLegs("x", ("gap", 1), ("band", 0), ("gap", 1), 1, ()),
        RunLegs("y", ("gap", 1), ("gap", 1), ("gap", 2), 1, ()),
        RunLegs("x", ("gap", 2), ("gap", 1), ("band", 0), -1, ()),
    ]
    head_on = RunLegs("x", ("gap", 1), ("band", 1), ("gap", 1), -1, (), stop=True)
    assert join_side(head_on, [trunk]) == 1
    assert side_join(head_on, [trunk]) == (0, 2)
    assert straight_join(head_on, [trunk]) is None
    assert lane_join(head_on, [trunk]) == (0, 1)

    alongside = replace(head_on, start=("band", -1), sign=1)
    mid = replace(head_on, lateral=("band", 1))
    for branch in (alongside, mid):
        assert side_join(branch, [trunk]) == (0, 2)
        assert lane_join(branch, [trunk]) is None

    on = replace(head_on, lateral=("gap", 2))
    assert join_side(on, [trunk]) == 0
    assert straight_join(on, [trunk]) == lane_join(on, [trunk]) == (0, 3)


_FEED_EDGE = 100.0
_MARGIN = hug_clearance("x", EDGE_TO_BUNDLE_CLEARANCE)


def _seat_between_feed_and_target(
    cuts: tuple[tuple[str, int, float], ...], port_side: PortSide, target_edge: float
) -> float:
    """Where the seat stands a lane descending between Feed and Target, its
    route's target, with *cuts* and Target's port on *port_side*."""
    port = cuts[0][0].removesuffix("@") if cuts else "target__entry_left"
    edge = ("source__exit_right", port, "l")
    seating = SimpleNamespace(
        ends={edge: (End("source", PortSide.RIGHT), End("target", port_side))},
        cuts=lambda e: cuts,
        lead_cuts=lambda e: (),
    )
    entry = SimpleNamespace(edge=edge, key=SimpleNamespace(axis="x"))
    sides = _Seating.port_sides(seating, entry)  # type: ignore[arg-type]
    lane = SeatLane(
        "l",
        (),
        frozenset({("x", ("feed",), ("target",))}),
        None,
        0,
        cuts,
        own_sides=sides,
    )
    boxes = {
        "feed": (0.0, 0.0, _FEED_EDGE, 200.0),
        "target": (target_edge, 0.0, target_edge + 200.0, 200.0),
    }
    lanes = {(port, "@", "x"): target_edge}
    group = SeatGroup((SeatBlock((lane,), 1, 0),), ())
    lows, highs = group_limits(
        group, boxes, lanes, OFFSET_STEP, EDGE_TO_BUNDLE_CLEARANCE
    ).inner()
    assert lows == highs
    return lows[0]


@pytest.mark.parametrize(
    ("cuts", "port_side", "yields"),
    [
        ((("target__entry_left@", -1, CURVE_RADIUS),), PortSide.LEFT, True),
        ((), PortSide.LEFT, False),
        ((("target__entry_top@", -1, CURVE_RADIUS),), PortSide.TOP, False),
    ],
)
def test_a_lanes_margin_off_its_own_box_gives_way_only_at_a_port_cut_into_it(
    cuts: tuple[tuple[str, int, float], ...], port_side: PortSide, yields: bool
) -> None:
    """A lane descends between Feed and Target, its route's target, in a gap
    narrower than a margin off each.  Where its cut at a port on Target's
    facing edge keeps it a corner's radius off Target, the margin off Target
    gives way and the lane keeps its whole margin off Feed.  A lane passing
    Target with no cut into it, or cut at a port on another edge, keeps the
    same margin off both."""
    target_edge = _FEED_EDGE + 2 * _MARGIN - OFFSET_STEP
    seat = _seat_between_feed_and_target(cuts, port_side, target_edge)
    if yields:
        assert seat == pytest.approx(_FEED_EDGE + _MARGIN)
        assert target_edge - seat >= CURVE_RADIUS
    else:
        assert seat - _FEED_EDGE == pytest.approx(target_edge - seat)


def test_a_lane_giving_way_off_its_own_box_stops_at_the_cuts_runway() -> None:
    """In a gap too narrow for the whole margin off Feed and the corner's
    runway into Target's port, the lane moves from the middle of the gap
    toward Feed's margin only as far as the runway lets it."""
    target_edge = _FEED_EDGE + _MARGIN + CURVE_RADIUS - 1.0
    cuts = (("target__entry_left@", -1, CURVE_RADIUS),)
    seat = _seat_between_feed_and_target(cuts, PortSide.LEFT, target_edge)
    assert seat == pytest.approx(target_edge - CURVE_RADIUS)


def _belong(walled: bool, kept_b: tuple[float, float]) -> bool:
    """Whether two lanes of different lines, beside each other and leaving
    one port together, whose usable stretches meet, belong to one block
    where *b*'s rides leave it *kept_b* and *a*'s leave it (0, 40), *b* on
    *a*'s travel-right, which lies high."""
    key = SimpleNamespace(axis="y", travel=SimpleNamespace(sign=1))
    a = [SimpleNamespace(edge=("s", "t", "l1"), run=1, line="l1", key=key)]
    b = [SimpleNamespace(edge=("s", "u", "l2"), run=1, line="l2", key=key)]
    kept = {id(a): (0.0, 40.0), id(b): kept_b}
    seating = SimpleNamespace(
        pitch=OFFSET_STEP,
        clearance=EDGE_TO_BUNDLE_CLEARANCE,
        share_stretch=lambda x, y, touch: True,
        ride_cut=lambda lane, span: kept[id(lane)],
        walled=lambda lane: walled,
        share_port=lambda x, y, ends=(0, 1): True,
        crosses_corner=lambda x, y: False,
        led_out=lambda x, y: False,
        rests=lambda lane: 0,
        is_offset=lambda e: False,
    )
    return _Seating.belong(seating, a, b, (0.0, 100.0), (50.0, 150.0))  # type: ignore[arg-type]


def test_lanes_between_fixed_walls_belong_together_only_with_a_seat_a_pitch_apart() -> (
    None
):
    """Two lanes whose usable stretches meet lie in one block, one pitch
    apart, unless they stand between walls no widening moves and their rides
    leave them no seats a pitch apart there.  Where a widening can open the
    gap, the room their rides leave says nothing."""
    apart = (40.0 + 2 * OFFSET_STEP, 100.0)
    a_pitch_on = (40.0 + OFFSET_STEP, 100.0)
    assert not _belong(True, apart)
    assert _belong(True, a_pitch_on)
    assert _belong(False, apart)
