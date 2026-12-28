"""Every corridor record entry names the rule that decided it, and the rule
agrees with the value it decided.

Each rule is a :class:`CorridorRule` or :class:`VoteKind` member, stated once,
in the member's docstring.  Over the curated corpus, every item's place in
its key, every strip's low side, every crossing and every seat names a member
of its own family, and each member's predicate holds of the value both ways.
"""

from __future__ import annotations

import ast
import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from collections.abc import Set as AbstractSet
from itertools import pairwise, product
from pathlib import Path
from typing import Any

import pytest
from corpus_sweep import CORRIDOR_REDECISIONS, corpus_check, corpus_observed_render
from corridor_rule_witnesses import BRANCH_GAPS, Decided
from lane_witnesses import repeated_statements
from rule_witnesses import UNWITNESSED
from test_corridor_order import CURATED

import nf_metro.layout.corridor_order as order_module
from nf_metro.errors import PlanMisuseError
from nf_metro.layout.constants import (
    BUNDLE_TO_BUNDLE_CLEARANCE,
    EDGE_TO_BUNDLE_CLEARANCE,
    SAME_COORD_TOLERANCE,
)
from nf_metro.layout.corridor_membership import CorridorKey
from nf_metro.layout.corridor_order import (
    CorridorItem,
    CorridorOrders,
    CorridorRecord,
    CorridorSeats,
    SeatBlock,
    SeatGroup,
    SeatLane,
    _Rule,
    _Seating,
    block_intervals,
    corridor_seats,
    edge_name,
    key_name,
    merge_why,
    orders_of,
    travel_right,
)
from nf_metro.layout.corridor_rules import CorridorRule as R
from nf_metro.layout.corridor_rules import CorridorWhy, VoteKind
from nf_metro.layout.geometry import cotravelling_lane_clearance
from nf_metro.layout.port_order_plan import STALL, merge_relations
from nf_metro.layout.routing.common import Direction

SRC = Path(order_module.__file__).parent
RULES_PY = SRC / "corridor_rules.py"
ORDER_PY = SRC / "corridor_order.py"

LADDER = (
    R.MAJORITY,
    R.TOGETHER_TIE,
    R.TURN_OFF_TIE,
    R.JOIN_TIE,
    R.FIRST_SECTION_TIE,
    R.PLACED_TIE,
)
ORDER = {
    *LADDER,
    R.WEIGHED,
    R.APART,
    R.TURNED,
    R.REST,
    R.HELD,
    R.CYCLE,
    R.LINE_ORDER,
    R.VISIT,
    R.LANE_SET_TIE,
}
CHANNEL = ORDER | {R.ROOT_TIE}
FORCED = {R.APART, R.TURNED, R.REST}
LOW = {R.LOW_WEIGHED, R.LOW_FORCED, R.LOW_LEAD}
CROSSING = {R.UNMET_VOTE, R.LINK_FLIP, R.LANES_PART, R.CYCLE}
STATEMENT_ONLY = {R.ITEMS, R.CHAINS, R.LANE_JOIN, R.BLOCK_JOIN, R.JOINED_BUNDLE}
TOGETHER = {VoteKind.TURN_TOGETHER, VoteKind.STRAIGHT_TOGETHER}


# ---------------------------------------------------------------------------
# One statement per rule
# ---------------------------------------------------------------------------


def _docstrings() -> str:
    """The module docstrings of the corridor record's two modules, and the
    docstrings of the functions that decide it."""
    found = []
    for path in (RULES_PY, ORDER_PY):
        tree = ast.parse(path.read_text())
        found.append(ast.get_docstring(tree) or "")
        found += [
            ast.get_docstring(node) or ""
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef | ast.ClassDef)
            and node.name not in ("VoteKind", "CorridorRule")
        ]
    return " ".join(" ".join(doc.split()) for doc in found)


def test_no_corridor_rule_is_stated_twice() -> None:
    """A member's statement is the only one: no docstring of the corridor
    record's modules repeats a sentence of it, and no two members share
    one."""
    enums = [(RULES_PY, "VoteKind"), (RULES_PY, "CorridorRule")]
    assert repeated_statements(enums, _docstrings()) == []


def test_statement_only_members_are_listed() -> None:
    module = ast.get_docstring(ast.parse(RULES_PY.read_text())) or ""
    listed = {R[name] for name in re.findall(r"``([A-Z_]+)``", module)}
    assert listed == STATEMENT_ONLY


# ---------------------------------------------------------------------------
# The record over the curated corpus
# ---------------------------------------------------------------------------


def _record(path: Path) -> CorridorRecord:
    if corpus_observed_render(path) is None:
        pytest.skip("the map does not render")
    record = CORRIDOR_REDECISIONS[path].record
    if record is None:
        pytest.skip("the map has no corridor record")
    return record


def _visit(read: str) -> int:
    return int(read.rsplit(" ", 1)[1])


def _votes_for(why: CorridorWhy) -> int:
    return sum(1 if v.agrees else -1 for v in why.votes)


def _first_read_low(why: CorridorWhy) -> bool:
    """Whether the first stretch or gap an APART or REST why reads lies below
    the second."""
    if why.rule is R.APART:
        first, second = (
            [float(v) for v in read.strip("[]").split(", ")] for read in why.read
        )
        return first < second
    first_gap, second_gap = (int(read.split()[1]) for read in why.read)
    return first_gap < second_gap


def _item_faults(
    x: CorridorItem,
    y: CorridorItem,
    why: CorridorWhy,
    priority: dict[str, int],
    rightward: bool,
) -> Iterator[str]:
    """What *why*, the rule putting *y* after *x* in one key, gets wrong;
    *rightward* where that key's travel-right is up the strip."""
    rule = why.rule
    if rule not in ORDER:
        yield f"{rule} is no order rule"
    if rule in LADDER:
        at = LADDER.index(rule)
        if why.over != LADDER[:at] or _votes_for(why) <= 0:
            yield f"{rule} over {why.over} with votes {why.votes}"
        if rule is R.TOGETHER_TIE and {v.kind for v in why.votes} - TOGETHER:
            yield "a together tie counted another vote"
        if rule is R.TURN_OFF_TIE and {v.kind for v in why.votes} != {
            VoteKind.TURN_INSIDE
        }:
            yield "a turn-off tie counted another vote"
    if rule is R.LINE_ORDER and not (
        (priority.get(x.line, 0), x.line) < (priority.get(y.line, 0), y.line)
    ):
        yield "line order against declaration order"
    if rule is R.VISIT and (
        x.line != y.line or _visit(why.read[0]) >= _visit(why.read[1])
    ):
        yield f"visit order reads {why.read}"
    if rule is R.LANE_SET_TIE and (
        x.line != y.line or _visit(why.read[0]) != _visit(why.read[1])
    ):
        yield f"set tie reads {why.read}"
    if rule in (R.APART, R.REST) and _first_read_low(why) != rightward:
        yield f"{rule} reads {why.read} out of the entry's order"
    if rule is R.WEIGHED and not why.votes:
        yield "weighed by no votes"
    if rule is R.HELD and (
        len(why.read) != 2 or not why.read[0].startswith(f"{y.line} ")
    ):
        yield f"held by {why.read}"


def _crossing_faults(record: CorridorRecord) -> Iterator[str]:
    keys = {key_name(key) for key in record.orders.orders}
    for c in record.crossings:
        why, corner = c.why, c.corner
        unmet = (
            corner is not None
            and len(why.votes) == 1
            and why.votes[0].end == corner
            and not why.votes[0].agrees
        )
        parts = corner is not None and why.read == (
            corner.edge[0] if corner.at_start else corner.edge[1],
        )
        flips = (
            corner is not None
            and len(why.read) == 1
            and why.read[0] in keys - {key_name(c.key)}
        )
        cycle = corner is None and why.read == c.lines
        expected = {
            R.UNMET_VOTE: unmet,
            R.LANES_PART: parts,
            R.LINK_FLIP: flips,
            R.CYCLE: cycle,
        }
        if why.rule not in CROSSING or not expected[why.rule]:
            yield f"crossing {c.lines} at {corner}: {why}"


def _order_faults(record: CorridorRecord, priority: dict[str, int]) -> Iterator[str]:
    orders = record.orders
    assert orders.crossings is record.crossings
    for key, items in orders.orders.items():
        for x, y in zip(items, items[1:], strict=False):
            assert y.why is not None
            rightward = travel_right(key) > 0
            for fault in _item_faults(x, y, y.why, priority, rightward):
                yield f"{key_name(key)} {x.line} < {y.line}: {fault}"
    yield from _low_faults(orders, priority)
    yield from _crossing_faults(record)
    for block in (b for group in record.seats.groups for b in group.blocks):
        for lane in block.lanes:
            if lane.after is not None and lane.after.rule not in CHANNEL:
                yield f"lane of {lane.line} follows by {lane.after}"


def _low_faults(orders: CorridorOrders, priority: dict[str, int]) -> Iterator[str]:
    """Each strip's low side against its rule.  The strips one straight run
    threads share one decision, so one why; the first-declared line of their
    items leads them."""
    shared: dict[int, list[Any]] = defaultdict(list)
    for strip, why in orders.low_why.items():
        shared[id(why)].append(strip)
    for strips in shared.values():
        why, low = orders.low_why[strips[0]], orders.low_travel[strips[0]]
        if why.rule not in LOW:
            yield f"low side of {strips} by {why.rule}"
        if why.rule is R.LOW_LEAD:
            items = [
                (priority.get(item.line, 0), item.line, key)
                for key in orders.orders
                if (key.axis, key.low, key.high) in strips
                for item in orders.orders[key]
            ]
            lead = min(items, key=lambda found: found[:2])
            keys = {key for _p, line, key in items if line == lead[1]}
            (key, *_) = keys
            if why.read != (lead[1],) or (
                len(keys) == 1 and (low is key.travel) != (travel_right(key) > 0)
            ):
                yield f"lead of {strips} reads {why.read}, lies {low}"
        if why.rule is R.LOW_FORCED:
            marks = [read.rsplit(" ", 1)[1] for read in why.read]
            if marks.count("for") <= marks.count("against"):
                yield f"forced low side of {strips} by {why.read}"


@corpus_check(CURATED)
def test_every_corridor_entry_names_a_rule_that_agrees(path: Path) -> None:
    record = _record(path)
    inputs = CORRIDOR_REDECISIONS[path].order_inputs
    assert inputs is not None
    assert [*_order_faults(record, dict(inputs.priority))] == []


@corpus_check(CURATED)
def test_the_low_side_names_the_term_that_decided_it(path: Path) -> None:
    """Re-reading the score a low side was decided from: forced terms decide
    where they do not cancel, then weighed relations, then the lead line.  A
    weighed side rests on the chains that say it, and names the rule of each
    chain that says the other."""
    _record(path)
    inputs = CORRIDOR_REDECISIONS[path].order_inputs
    assert inputs is not None
    real = _Rule._low_travel
    seen: list[tuple[R, R]] = []

    def spy(
        self: _Rule,
        pairs: Any,
        orders: Any,
        rels: Any,
        beside: Any,
        forced_low: Any,
        turned: Any = (),
        *,
        chain_behind: Any,
    ) -> Any:
        low, why = real(
            self,
            pairs,
            orders,
            rels,
            beside,
            forced_low,
            turned,
            chain_behind=chain_behind,
        )
        keys = {key for pair in pairs for key in pair}
        first = pairs[0][0].travel
        forced = sum(
            1 if found == (ia[0].travel is first) else -1
            for pair in pairs
            for ia, ib in product(*(orders[key] for key in pair))
            if (found := forced_low(ia, ib)) is not None
        ) + sum(1 if travel is first else -1 for travel, _edge in turned)
        score = sum(
            abs(w)
            * (
                1
                if ((1 if w > 0 else -1) * travel_right(ia[0]) < 0)
                == (ia[0].travel is first)
                else -1
            )
            for (ia, ib), w in rels.items()
            if ia[0] != ib[0]
            and ia[0] in keys
            and (ia, ib) in beside
            and forced_low(ia, ib) is None
        )
        expected = R.LOW_FORCED if forced else R.LOW_WEIGHED if score else R.LOW_LEAD
        seen.append((why.rule, expected))
        if why.rule is R.LOW_WEIGHED:
            said: dict[bool, set[CorridorWhy]] = {True: set(), False: set()}
            for (ia, ib), w in rels.items():
                if (
                    ia[0] != ib[0]
                    and ia[0] in keys
                    and (ia, ib) in beside
                    and forced_low(ia, ib) is None
                ):
                    lower = ia if (1 if w > 0 else -1) * travel_right(ia[0]) < 0 else ib
                    said[lower[0].travel is low].add(chain_behind(ia, ib))
            cancelled = any(
                forced_low(ia, ib) is not None
                for pair in pairs
                for ia, ib in product(*(orders[key] for key in pair))
            ) or bool(turned)
            assert set(why.by) == said[True], why
            assert Counter(why.over) == Counter(
                [R.LOW_FORCED] * cancelled + [chain.rule for chain in said[False]]
            ), why
        return low, why

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(_Rule, "_low_travel", spy)
        orders_of(inputs)
    assert [found for found in seen if found[0] is not found[1]] == []


@corpus_check(CURATED)
def test_a_forced_order_names_what_forced_it(path: Path) -> None:
    """An item follows another by APART, TURNED or REST exactly where their
    lanes are forced, and by the rule that forced them."""
    _record(path)
    inputs = CORRIDOR_REDECISIONS[path].order_inputs
    assert inputs is not None
    real = order_module._item_whys
    faults: list[str] = []

    def spy(
        orders: Any,
        lane: Any,
        lowest: Any,
        succ: Any,
        released: Any,
        place: Any,
        stalled: Any,
        chains: Any,
        forced: Any,
    ) -> Any:
        whys = real(
            orders, lane, lowest, succ, released, place, stalled, chains, forced
        )
        for key, items in orders.items():
            for x, y in pairwise(items):
                if lane[x] == lane[y]:
                    continue
                held, why = forced.get((lane[x], lane[y])), whys[y]
                named = why.rule if why.rule in FORCED else None
                if named is not (None if held is None else held.rule):
                    faults.append(f"{key_name(key)} {x[1]} < {y[1]}: {why.rule}")
        return whys

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(order_module, "_item_whys", spy)
        orders_of(inputs)
    assert faults == []


def _direct(x: int, y: int) -> CorridorWhy:
    return CorridorWhy(R.MAJORITY, (f"{x} before {y}",))


_KEYED = CorridorWhy(R.LINE_ORDER, ("keyed",))


@pytest.mark.parametrize(
    ("succ", "pair", "expected"),
    [
        pytest.param({0: {1}, 1: set()}, (0, 1), _direct(0, 1), id="edge"),
        pytest.param(
            {0: {1}, 1: {2}, 2: {1}}, (0, 1), _direct(0, 1), id="edge-to-stall-pick"
        ),
        pytest.param(
            {0: {1}, 1: {2}, 2: set()},
            (0, 2),
            CorridorWhy(R.HELD, ("2", "1")),
            id="held-through-a-path",
        ),
        pytest.param(
            {0: set(), 1: set(), 2: {1}},
            (0, 1),
            CorridorWhy(R.HELD, ("1", "2")),
            id="held-by-a-later-lane",
        ),
        pytest.param(
            {0: {2}, 1: set(), 2: set()}, (1, 2), _KEYED, id="freed-by-an-earlier-lane"
        ),
        pytest.param(
            {0: set(), 1: {2}, 2: {1}},
            (0, 1),
            CorridorWhy(R.CYCLE, ("1", "2")),
            id="later-is-a-stall-pick",
        ),
        pytest.param(
            {0: {1}, 1: {2}, 2: {0}},
            (0, 2),
            CorridorWhy(R.CYCLE, ("0", "1", "2"), over=(R.MAJORITY,)),
            id="stall-pick-over-an-edge",
        ),
        pytest.param(
            {0: {1}, 1: {2}, 2: {3}, 3: {0}},
            (0, 2),
            CorridorWhy(R.CYCLE, ("0", "1", "2", "3")),
            id="stall-pick-over-a-path",
        ),
        pytest.param({0: set(), 1: set()}, (0, 1), _KEYED, id="both-free"),
    ],
)
def test_a_merge_names_why_one_item_went_before_another(
    succ: dict[int, set[int]], pair: tuple[int, int], expected: CorridorWhy
) -> None:
    """*succ* holds the items each item goes before; free items go lowest
    number first."""
    released: dict[int, Any] = {}
    stalled: dict[int, tuple[str, ...]] = {}
    left_at: list[tuple[str, ...]] = []

    def stuck(left: AbstractSet[int]) -> None:
        left_at.append(tuple(sorted(map(str, left))))

    def release(item: int, by: object) -> None:
        released[item] = by
        if by is STALL:
            stalled[item] = left_at[-1]

    ordered = merge_relations(
        range(len(succ)),
        succ,
        lambda item: item,
        on_cycle=stuck,
        on_release=release,
    )
    place = {item: n for n, item in enumerate(ordered)}
    x, y = pair
    assert place[x] < place[y]
    why = merge_why(x, y, succ, released, place, stalled, _direct, _KEYED, str)
    assert why == expected


_KEY = CorridorKey("x", ("a",), ("b",), Direction.D)


def test_an_order_entry_without_its_rule_is_refused() -> None:
    first = CorridorItem("a", (), why=None)
    unnamed = CorridorItem("b", (), why=None)
    named = CorridorItem("b", (), why=CorridorWhy(R.LINE_ORDER, ("a", "b")))
    strip = ("x", ("a",), ("b",))
    CorridorOrders({_KEY: (first, named)}, {}, ())
    CorridorOrders({}, {}, ())
    with pytest.raises(PlanMisuseError):
        CorridorOrders({_KEY: (first, unnamed)}, {}, ())
    with pytest.raises(PlanMisuseError):
        CorridorOrders({_KEY: (named, first)}, {}, ())
    with pytest.raises(PlanMisuseError):
        CorridorOrders({}, {strip: Direction.D}, ())


# ---------------------------------------------------------------------------
# Seats
# ---------------------------------------------------------------------------

LANE = {R.LANE_FLOOR, R.LANE_PAST}
BLOCK = {R.PINNED, R.AGAINST, R.HUG, R.CENTRE}
GROUP = {
    R.OUTSIDE_PINS,
    R.CHANNEL_ORDER,
    R.APART,
    R.REST,
    R.LOW_TRAVEL,
    R.TURNED,
    R.NODE_TIE_DECLARED,
    R.THROUGH,
    R.JOG,
    R.MEETING_TURN,
    R.PAST_EACH_OTHER,
    R.ROOM,
    R.OWN_SEAT,
    R.SPAN_MIDDLE,
    R.HELD,
}
SPACING = {
    R.BUNDLE,
    R.OWN_STROKES,
    R.OWN_RETURN,
    R.RUNWAY,
    R.CORNER,
    R.FORK,
    R.ONE_FAN,
    R.JOG,
}


def _lane_faults(block: SeatBlock) -> Iterator[str]:
    for n, lane in enumerate(block.lanes):
        why = lane.why
        assert why is not None
        floor = lane.index == 0
        past = why.read[:1] in (
            (earlier.line,)
            for earlier in block.lanes[:n]
            if earlier.index == lane.index - 1
        )
        if (
            why.rule not in LANE
            or (why.rule is R.LANE_FLOOR) != floor
            or (why.rule is R.LANE_PAST and not past)
        ):
            yield f"lane {lane.line} at {lane.index}: {why}"


def _block_faults(group: SeatGroup, record: CorridorRecord) -> Iterator[str]:
    stretches = block_intervals(group, record.stage.boxes, record.stage.lanes)
    for block, (lo, hi) in zip(group.blocks, stretches, strict=True):
        why = block.seat
        assert why is not None
        pins = tuple(sorted({lane.pin for lane in block.lanes if lane.pin}))
        side = "low" if block.side < 0 else "high"
        expected = (
            R.PINNED
            if pins
            else R.AGAINST
            if math.isinf(lo) != math.isinf(hi)
            else R.HUG
            if block.hug
            else R.CENTRE
        )
        holds = {
            R.PINNED: block.side == 0 and why.read == pins,
            R.AGAINST: block.side == (1 if math.isinf(lo) else -1)
            and why.read[0] == side,
            R.HUG: block.side == block.hug and why.read[0] == side,
            R.CENTRE: block.side == 0 and why.read[0] == "low",
        }
        if why.rule is not expected or not holds[why.rule]:
            yield f"block of {block.lanes[0].line} on {block.side}: {why}"
        yield from _lane_faults(block)


def _travel(block: SeatBlock) -> int:
    axis = next(iter(block.lanes[0].strips))[0]
    return -block.right if axis == "x" else block.right


def _order_why_faults(group: SeatGroup, orders: CorridorOrders) -> Iterator[str]:
    for (low, high), why in zip(pairwise(group.blocks), group.order_why, strict=True):
        same = low.right == high.right
        if why.rule not in GROUP:
            yield f"blocks ordered by {why.rule}"
        if (why.rule is R.CHANNEL_ORDER) and not (same and why.by):
            yield f"channel order of counter blocks or with no lanes: {why}"
        if why.rule in (R.APART, R.REST) and not _first_read_low(why):
            yield f"{why.rule} reads {why.read}, the higher block first"
        if why.rule is R.SPAN_MIDDLE and (why.read or why.by):
            yield f"span middle reading {why}"
        if why.rule is R.LOW_TRAVEL:
            strips = {s for lane in low.lanes for s in lane.strips} & {
                s for lane in high.lanes for s in lane.strips
            }
            if same or not any(
                orders.low_travel.get(s) is not None
                and orders.low_travel[s].sign == _travel(low)
                and why.by == (orders.low_why[s],)
                for s in strips
            ):
                yield f"low travel of {why}"


def _spacing_faults(group: SeatGroup, seats: CorridorSeats) -> Iterator[str]:
    r, pitch = seats.radius, seats.pitch
    own_return = cotravelling_lane_clearance(
        same_line=True, counter_running=True, curve_radius=r
    )
    for (low, high, gap), why in zip(group.spacings, group.spacing_why, strict=True):
        lower, upper = group.blocks[low], group.blocks[high]
        width = lower.width_steps * pitch
        inner = {
            (width - lower.offset_steps(a) * pitch) + upper.offset_steps(b) * pitch
            for a in lower.lanes
            for b in upper.lanes
            if a.line == b.line
        }
        terms = {
            R.BUNDLE: [BUNDLE_TO_BUNDLE_CLEARANCE],
            R.OWN_STROKES: [
                max(
                    BUNDLE_TO_BUNDLE_CLEARANCE,
                    2 * r,
                    EDGE_TO_BUNDLE_CLEARANCE + SAME_COORD_TOLERANCE,
                )
            ],
            R.CORNER: [BUNDLE_TO_BUNDLE_CLEARANCE + r],
            R.FORK: [0.0],
            R.ONE_FAN: [0.0],
            R.JOG: [2 * r],
            R.RUNWAY: [2 * r - n for n in inner],
            R.OWN_RETURN: [own_return - n for n in inner],
        }
        if why.rule not in SPACING or not any(
            abs(gap - term) < 1e-9 for term in terms[why.rule]
        ):
            yield f"spacing {low}-{high} of {gap} by {why}"


@corpus_check(CURATED)
def test_every_seat_names_a_rule_that_agrees(path: Path) -> None:
    record = _record(path)
    faults = [
        fault
        for group in record.seats.groups
        for found in (
            _block_faults(group, record),
            _order_why_faults(group, record.orders),
            _spacing_faults(group, record.seats),
        )
        for fault in found
    ]
    assert faults == []


@corpus_check(CURATED)
def test_a_node_tie_names_the_turns_it_read(path: Path) -> None:
    """Re-reading the turns between two blocks meeting at one node: one side
    is the turn's, none or two the declared connection's."""
    record = _record(path)
    inputs = CORRIDOR_REDECISIONS[path].order_inputs
    assert inputs is not None
    real = _Seating.low_at_one_node
    seen: list[tuple[R, R, bool]] = []

    def spy(self: _Seating, a: Any, b: Any) -> Any:
        found = real(self, a, b)
        if found is not None:
            turns = {(x, y): self.turned_off(x, y) for x, y in product(a, b)}
            sides = set(turns.values()) - {0}
            turned = sorted(
                {edge_name(e.edge) for pair, s in turns.items() if s for e in pair}
            )
            low, why = found
            one = len(sides) == 1
            expected = R.TURNED if one else R.NODE_TIE_DECLARED
            holds = (
                low == (sides == {1})
                if one
                else why.over == ((R.TURNED,) if sides else ())
            ) and list(why.read[0 if one else 1 :]) == turned
            seen.append((why.rule, expected, holds))
        return found

    seats = record.seats
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(_Seating, "low_at_one_node", spy)
        corridor_seats(
            inputs,
            record.orders,
            pitch=seats.pitch,
            radius=seats.radius,
            clearance=seats.clearance,
        )
    assert [s for s in seen if s[0] is not s[1] or not s[2]] == []


def test_a_seat_without_its_rule_is_refused() -> None:
    lane = SeatLane("a", (), frozenset(), None, 0)
    block = SeatBlock((lane,), 1, 0)
    with pytest.raises(PlanMisuseError):
        CorridorSeats((SeatGroup((block,), ()),), 1.0, 1.0, 1.0)


@corpus_check(CURATED, path_of=Path)
def test_no_map_takes_what_is_declared_unwitnessed(path: Path) -> None:
    """A member or a branch declared to have no witness is taken by no map; the
    map that takes one is the witness it owes."""
    record = _record(path)
    found = CORRIDOR_REDECISIONS[path]
    assert found.order_inputs is not None and found.stage is not None
    decided = Decided(record, found.order_inputs, found.stage[0])
    taken = [
        entry.member.name
        for entry in UNWITNESSED
        if isinstance(entry.member, R | VoteKind) and decided.names(entry.member)
    ]
    taken += [
        f"{gap.member.name}: {gap.branch}" for gap in BRANCH_GAPS if gap.taken(decided)
    ]
    assert not taken, taken
