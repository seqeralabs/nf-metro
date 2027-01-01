"""Corridor order and seats: which lane every corridor run takes.

The second half of the corridor stage's record, beside
:mod:`~nf_metro.layout.corridor_membership`, built from the stage's stated
inputs.  First the order (:func:`decide_orders`): per corridor key, its items
travel-left to travel-right; per strip holding both travels, the travel lying
on its low side; and every crossing the order forces.  Then the seats
(:class:`_Seating`): the lanes runs share, the blocks they stand in at lane
pitch, and the spacing between blocks.  The record states no coordinate:
:func:`place_group` reads each lane's off the placed boxes, and raises
:class:`SeatError` where none holds it.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from functools import reduce
from itertools import combinations, pairwise, permutations, product
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple, TypeAlias, TypeVar

from nf_metro.errors import PlanError, PlanMisuseError
from nf_metro.layout.auto_layout import _topological_section_columns
from nf_metro.layout.constants import (
    BUNDLE_TO_BUNDLE_CLEARANCE,
    EDGE_TO_BUNDLE_CLEARANCE,
    SAME_COORD_TOLERANCE,
    SECTION_HEADER_PROTRUSION,
)
from nf_metro.layout.corridor_membership import (
    BOX_EDGES,
    Boundary,
    Box,
    CorridorEntry,
    CorridorKey,
    CorridorMembership,
    EdgeInput,
    Grid,
    Position,
    RunLegs,
    _numeric,
    box_across,
    boxes_of,
    edge_inputs,
    edge_runs,
    flat_legs,
    grid_of,
    header_box_id,
    header_of,
    invert_legs,
    port_run,
)
from nf_metro.layout.corridor_rules import (
    CorridorRule,
    CorridorWhy,
    VoteKind,
    VoteRead,
)
from nf_metro.layout.geometry import cotravelling_lane_clearance
from nf_metro.layout.lane_plan import lane_plan_of
from nf_metro.layout.pass_metrics import bypass_clearance, column_edge_clearance
from nf_metro.layout.port_order_plan import STALL, merge_relations, reaches
from nf_metro.layout.routing.common import Direction
from nf_metro.parser.model import FORK_JUNCTION_PREFIX

if TYPE_CHECKING:
    from nf_metro.layout.corridor_plan import CorridorPath
    from nf_metro.layout.lane_plan import LanePlan
    from nf_metro.layout.routing.context import _RoutingCtx
    from nf_metro.layout.routing.reserved_bands import EdgeKey
    from nf_metro.parser.model import MetroGraph

Strip: TypeAlias = tuple[str, Boundary, Boundary]
"""A strip: lateral axis and its two facing boundaries, both travels."""

Pos: TypeAlias = tuple[int, float | None, int | None]
"""An end's place along a strip: rank, node coordinate, packed mate rank."""

Interval: TypeAlias = tuple[float, float]
"""A closed stretch of one lateral axis; an open side is infinite."""
PinLane: TypeAlias = tuple[str, str, str]
"""A pin node, a line and the axis of a run across which the line's lane
there is read."""


@dataclass(frozen=True)
class LegEnd:
    """The start (``at_start``) or end of leg *leg* of connection *edge*."""

    edge: EdgeKey
    leg: int
    at_start: bool


@dataclass(frozen=True)
class CorridorItem:
    """One lane of a corridor: a line's entries there that overlap along
    it."""

    line: str
    entries: tuple[CorridorEntry, ...]
    why: CorridorWhy | None = field(compare=False, kw_only=True)
    """What put it after the item before it in its key; ``None`` for a key's
    first item."""


@dataclass(frozen=True)
class CorridorCrossing:
    """Two lines (or, for a cycle break, a merge's stuck lines) crossing in
    corridor *key*; *corner* is the leg end the crossing lies at, ``None``
    for a cycle break."""

    key: CorridorKey
    lines: tuple[str, ...]
    corner: LegEnd | None
    corners: frozenset[LegEnd] = frozenset()
    """Every leg end that makes the turn the crossing lies at, *corner* the
    first declared of them."""
    why: CorridorWhy = field(compare=False, kw_only=True)


@dataclass(frozen=True)
class CorridorOrders:
    """Every corridor's order, every two-way strip's low side, and every
    crossing they force."""

    orders: Mapping[CorridorKey, tuple[CorridorItem, ...]]
    """Per key, its items travel-left to travel-right."""
    low_travel: Mapping[Strip, Direction]
    """Per strip holding both travels, the travel whose block lies on the
    strip's low side."""
    crossings: tuple[CorridorCrossing, ...]
    low_why: Mapping[Strip, CorridorWhy] = field(
        default_factory=lambda: MappingProxyType({}), compare=False, kw_only=True
    )
    """Per strip of :attr:`low_travel`, what decided its low side."""

    def __post_init__(self) -> None:
        if self.low_why.keys() != self.low_travel.keys() or any(
            (place == 0) != (item.why is None)
            for items in self.orders.values()
            for place, item in enumerate(items)
        ):
            raise PlanMisuseError("a corridor order entry names no deciding rule")


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class End:
    """One end of an entry or a run."""

    pos: Pos
    side: int
    """Screen sign, on the strip's lateral axis, of the side the line turns
    to (an end) or comes from (a start); 0 straight on."""
    node: str | None = None
    """The route end it stands at or turns one corner from."""


@dataclass(frozen=True)
class Entry:
    """One corridor leg of one connection, with its ends and its run's."""

    edge: EdgeKey
    leg: int
    ordinal: int
    """Index among the connection's corridor legs."""
    run: int
    """Index of the folded run holding it among the connection's runs."""
    key: CorridorKey
    span: tuple[int, int]
    start: End
    end: End
    run_start: End
    run_end: End
    onto: tuple[EdgeKey, int, int] | None = None
    """Where its run stops on a sibling's run at their merge: that
    connection, the ordinal of its leg there and the rank it stops at."""
    detour: bool = False
    """Its connection leaves a grid row and comes back to it."""
    turn: int = 0
    """The screen sign of the run its connection takes after this leg's run,
    0 where that run is its last."""
    leaves: bool = False
    """Its run is where its connection leaves a track it shares with
    another branch of its line (:attr:`RunLegs.leaves`)."""

    @property
    def line(self) -> str:
        return self.edge[2]

    @property
    def strip(self) -> Strip:
        return (self.key.axis, self.key.low, self.key.high)

    @property
    def travel(self) -> int:
        return int(self.key.travel.sign)

    def end_ref(self, at_start: bool) -> LegEnd:
        return LegEnd(self.edge, self.leg, at_start)


def travel_right(key: CorridorKey) -> int:
    """Screen sign, on *key*'s lateral axis, of its travel-right side."""
    forward = int(key.travel.sign)
    return -forward if key.axis == "x" else forward


def _cmp(a: float, b: float) -> int:
    return (a > b) - (a < b)


def compare(p: Pos, q: Pos) -> int | None:
    """Order of *p* against *q* along a strip; ``None`` when undecidable."""
    if p[1] is not None and q[1] is not None:
        if abs(p[1] - q[1]) <= SAME_COORD_TOLERANCE:
            return 0
        return _cmp(p[1], q[1])
    if p[0] != q[0]:
        return _cmp(p[0], q[0])
    if p[0] % 2 == 0:
        return 0
    if p[2] is not None and q[2] is not None:
        return _cmp(p[2], q[2])
    if p[1:] == q[1:]:
        return 0
    return None


def _rank(pos: Position, band: int, coord: float | None) -> Pos:
    if pos[0] == "split":
        _, first, rest, lo, hi = pos
        return _rank(first if lo <= band <= hi else rest, band, coord)
    if pos[0] == "gap":
        return 2 * int(pos[1]), coord, None
    if pos[0] == "pgap":
        return 2 * int(pos[1]) + 1, coord, int(pos[3])
    return 2 * band + 1, coord, None


def _lateral_rank(pos: Position) -> int | None:
    if pos[0] == "gap":
        return 2 * int(pos[1])
    if pos[0] == "band":
        return 2 * int(pos[1]) + 1
    return None


class _Join(NamedTuple):
    """How a merge branch's last run meets a sibling's run.

    *side* is the side it turns to there: that run's travel, or 0 straight
    on.  *run* is the sibling's index and the index of the run it stops on,
    or continues as straight on.  *lane* is the sibling run whose lane the
    branch's last run holds, where one does."""

    side: int = 0
    run: tuple[int, int] | None = None
    lane: tuple[int, int] | None = None


def join_side(last: RunLegs, siblings: Iterable[Sequence[RunLegs]]) -> int:
    """The side a merge branch's *last* run turns to where it stops on the
    run of a sibling (a connection into the same merge junction) that
    passes its stop: that run's travel, or straight on where the sibling
    turns onto the branch's axis there."""
    return _join(last, siblings).side


def straight_join(
    last: RunLegs, siblings: Sequence[Sequence[RunLegs]]
) -> tuple[int, int] | None:
    """Where a merge branch's *last* run joins straight on (:func:`join_side`
    0 at a sibling's turn): the sibling's index in *siblings* and the index of
    its run the branch continues as, which holds the branch's lane."""
    join = _join(last, siblings)
    return join.run if join.side == 0 else None


def side_join(
    last: RunLegs, siblings: Sequence[Sequence[RunLegs]]
) -> tuple[int, int] | None:
    """Where a merge branch's *last* run stops on the side of a sibling's
    run: the sibling's index in *siblings* and that run's index."""
    join = _join(last, siblings)
    return join.run if join.side != 0 else None


def lane_join(
    last: RunLegs, siblings: Sequence[Sequence[RunLegs]]
) -> tuple[int, int] | None:
    """The sibling's index in *siblings* and the index of its run whose lane
    a merge branch's *last* run holds: the run it continues as straight on,
    or the run it meets head-on where both come into the turn a sibling's
    run starts with from opposite sides; ``None`` where it holds none."""
    return _join(last, siblings).lane


def _join(last: RunLegs, siblings: Iterable[Sequence[RunLegs]]) -> _Join:
    at = _lateral_rank(last.lateral)
    for k, runs in enumerate(siblings):
        for j, run in enumerate(runs):
            if run.axis == last.axis or run.lateral != last.end:
                continue
            lo, hi = _lateral_rank(run.start), _lateral_rank(run.end)
            if at is None or lo is None or hi is None:
                continue
            if not min(lo, hi) <= at <= max(lo, hi):
                continue
            turns = j + 1 < len(runs) and runs[j + 1].axis == last.axis
            if at == hi and turns:
                return _Join(0, (k, j + 1), (k, j + 1))
            meets = (
                at == lo
                and j > 0
                and runs[j - 1].axis == last.axis
                and runs[j - 1].sign == -last.sign
            )
            return _Join(run.sign, (k, j), (k, j - 1) if meets else None)
    return _Join()


def lead_parts(a: Sequence[RunLegs], b: Sequence[RunLegs], k: int) -> int:
    """The screen side of arm *a*'s run *k* that arm *b*'s lies on, where the
    two arms share the lead before it and the record says how they part
    there, else 0.

    Runs stated at two grid places part at the nearer place.  An arm that
    turns the way its sibling does and then travels on the way of the lead
    turns with that sibling instead, since a run of its own beside the lead
    would cross the sibling's.

    Of two runs turning opposite ways in one gap, one that leaves the shared
    track there (:attr:`RunLegs.leaves`) lies on the side the lead comes
    from: the track runs on to the other, so the other's lane alone says
    which lanes of the gap the track crosses.  The side orders the two lanes
    only where the seat relates them; where it does not,
    :func:`~nf_metro.layout.routing.invariants.check_packed_cell_same_line_handoff`
    refuses a run-on past the other's turn that crosses a line."""
    x, y = (_lateral_rank(arm[k].lateral) for arm in (a, b))
    lead = a[k - 1].sign
    if x is not None and x == y and a[k].sign == -b[k].sign:
        if a[k].leaves != b[k].leaves:
            return lead if a[k].leaves else -lead
    if x is None or y is None or x == y:
        return 0
    near = a if (y - x) * lead > 0 else b
    onward = k + 1 < len(near) and near[k + 1].sign == lead
    return 0 if onward and a[k].sign == b[k].sign else _cmp(y, x)


def strip_interval(strip: Strip, boxes: Mapping[str, Box]) -> Interval:
    """The free stretch of *strip* between its two boundaries' placed boxes;
    a margin side is open."""
    axis, low, high = strip
    near, far = (0, 2) if axis == "x" else (1, 3)
    return (
        max((boxes[s][far] for s in low if s in boxes), default=-math.inf),
        min((boxes[s][near] for s in high if s in boxes), default=math.inf),
    )


def run_interval(runs: Iterable[RunLegs], boxes: Mapping[str, Box]) -> Interval:
    """The stretch every strip *runs*' corridor legs pass leaves free."""
    lo, hi = -math.inf, math.inf
    for run in runs:
        for leg in run.legs:
            if leg.key is not None:
                a, b = strip_interval((leg.key.axis, leg.key.low, leg.key.high), boxes)
                lo, hi = max(lo, a), min(hi, b)
        near, far = (0, 2) if run.axis == "x" else (1, 3)
        for sid, side in run.walls:
            if side < 0:
                lo = max(lo, boxes[sid][far])
            else:
                hi = min(hi, boxes[sid][near])
    return lo, hi


def turn_walls(runs: Sequence[RunLegs], boxes: Mapping[str, Box]) -> list[RunLegs]:
    """*runs* with each turn between two gaps clear of the box standing
    diagonally across it (:attr:`RunLegs.walls`).

    Where one of the two runs rests level with that box, the other passes
    beside it before it turns, and stands clear of it; where both do, the
    turn would stand in the box, and the run with more room beside it
    stands clear."""
    out = list(runs)
    for i, run in enumerate(runs):
        for sid, side, step in run.across:
            if step < 0 or sid not in boxes:
                continue
            sides = {
                i: side,
                i + 1: next(s for b, s, t in runs[i + 1].across if (b, t) == (sid, -1)),
            }
            room: dict[int, float] = {}
            for j, other in ((i, runs[i + 1]), (i + 1, run)):
                level = _rest(run_interval((other,), boxes), other.rests)
                near, far = (0, 2) if other.axis == "x" else (1, 3)
                if level is None or not boxes[sid][near] < level < boxes[sid][far]:
                    continue
                walled = replace(out[j], walls=(*out[j].walls, (sid, sides[j])))
                if run_interval((walled,), boxes) != run_interval((out[j],), boxes):
                    lo, hi = run_interval((walled,), boxes)
                    room[j] = hi - lo
            if room:
                j = max(room, key=lambda j: room[j])
                out[j] = replace(out[j], walls=(*out[j].walls, (sid, sides[j])))
    return out


def rest_side(side: int, stretch: Interval) -> int:
    """The flank a run stating *side* (:attr:`RunLegs.rests`) rests against
    in *stretch*: none where the stretch is too narrow for runs resting
    against its two flanks to stand a clearance apart."""
    return side if stretch[1] - stretch[0] > 3 * bypass_clearance() else 0


def _rest(stretch: Interval, side: int = 0) -> float | None:
    """Where a run alone in *stretch* lies: its middle, or the clearance off
    its one closed side or off the flank on *side* it rests against."""
    lo, hi = stretch
    side = rest_side(side, stretch)
    if math.isfinite(lo) and (side < 0 or not math.isfinite(hi)):
        return lo + bypass_clearance()
    if math.isfinite(hi) and (side > 0 or not math.isfinite(lo)):
        return hi - bypass_clearance()
    if math.isfinite(lo):
        return (lo + hi) / 2
    return None


def _keep_level(
    e: EdgeInput,
    runs: Sequence[RunLegs],
    boxes: Mapping[str, Box],
    coordinates: Mapping[str, tuple[float, float]],
) -> list[RunLegs]:
    """*runs* with a run passing beside a section (:attr:`RunLegs.passing`)
    made one with the port-level run it leaves, or returns to, where its
    strip leaves that port's level free by the clearance a lone run keeps:
    one lateral holds both, so nothing steps aside.  Where the route turns off
    that level again before it reaches the port, the passing run keeps its own
    lateral that far where both runs' strips leave one free by that
    clearance."""

    def free(run: RunLegs, node: str) -> bool:
        at = coordinates.get(node)
        if not run.passing or at is None:
            return False
        lo, hi = run_interval((run,), boxes)
        level = at[0 if run.axis == "x" else 1]
        return lo + bypass_clearance() <= level <= hi - bypass_clearance()

    out = list(runs)
    if len(out) > 2 and free(out[2], e.edge[0]):
        lead, _step, beside = out[:3]
        legs = flat_legs((lead, beside))[0]
        out[:3] = [replace(lead, end=beside.end, legs=legs, passing=True)]
    if len(out) > 2 and free(out[-3], e.edge[1]):
        beside, _step, lead = out[-3:]
        legs = flat_legs((beside, lead))[0]
        out[-3:] = [replace(lead, start=beside.start, legs=legs)]

    def one_lateral(a: RunLegs, b: RunLegs) -> bool:
        lo, hi = run_interval((a, b), boxes)
        return (a.axis, a.sign) == (b.axis, b.sign) and (
            lo + bypass_clearance() <= hi - bypass_clearance()
        )

    for i in range(len(out) - 4, 0, -1):
        first, _step, last = out[i : i + 3]
        if first.passing != last.passing and one_lateral(first, last):
            beside = first if first.passing else last
            out[i : i + 3] = [
                replace(
                    beside,
                    start=first.start,
                    end=last.end,
                    legs=flat_legs((first, last))[0],
                    across=(
                        *(turn for turn in first.across if turn[2] < 0),
                        *(turn for turn in last.across if turn[2] > 0),
                    ),
                )
            ]
    return out


def fold_jogs(
    e: EdgeInput,
    runs: Sequence[RunLegs],
    boxes: Mapping[str, Box],
    coordinates: Mapping[str, tuple[float, float]],
) -> list[RunLegs]:
    """*runs* with each sideways jog that stays in one gap folded into the
    runs of one axis, travel and grid position either side of it: the
    position model places a run by grid position, so they are one run.
    A jog folds only where the two runs' usable stretches between the placed
    *boxes* meet, so one lateral can hold both, and never where the route
    leaves a shared track at it (:attr:`RunLegs.leaves`)."""
    out: list[RunLegs] = []
    runs = turn_walls(_keep_level(e, runs, boxes, coordinates), boxes)
    i = 0
    while i < len(runs):
        run = runs[i]
        while i + 2 < len(runs):
            jog, after = runs[i + 1], runs[i + 2]
            if not (
                jog.axis != run.axis
                and not jog.leaves
                and jog.start == jog.end
                and jog.start[0] == "gap"
                and (after.axis, after.lateral, after.sign)
                == (run.axis, run.lateral, run.sign)
                and _meets(run_interval((run,), boxes), run_interval((after,), boxes))
            ):
                break
            run = replace(
                run,
                end=after.end,
                legs=flat_legs((run, after))[0],
                stop=after.stop,
                rests=run.rests if run.rests == after.rests else 0,
                walls=(*run.walls, *after.walls),
            )
            i += 2
        out.append(run)
        i += 1
    return out


def _run_entries(
    coordinates: Mapping[str, tuple[float, float]],
    e: EdgeInput,
    runs: Sequence[RunLegs],
    join: int,
    mate_gaps: Mapping[tuple[int, int, int], float] | None = None,
    boxes: Mapping[str, Box] | None = None,
    detour: bool = False,
) -> Iterator[Entry]:
    edge = e.edge
    legs, index = flat_legs(runs)
    n = len(runs)
    src_axis, leave = port_run(e.src.side)
    tgt_axis, reach = port_run(e.tgt.side)
    ordinal = 0
    for i, run in enumerate(runs):
        if not run.legs:
            continue

        def end(at_start: bool, band: int, i: int = i, run: RunLegs = run) -> End:
            if at_start:
                node = edge[0] if i <= 1 else None
                if i > 0:
                    side = -runs[i - 1].sign
                else:
                    side = 0 if run.axis == src_axis else -leave
                pos = run.start
            else:
                node = edge[1] if i >= n - 2 else None
                if i + 1 < n:
                    side = runs[i + 1].sign
                elif run.stop:
                    side = join
                else:
                    side = 0 if run.axis == tgt_axis else -reach
                pos = run.end
            if not at_start and run.stop:
                node = None
            xy = None if node is None else coordinates.get(node)
            coord = None if xy is None else xy[1 if run.axis == "x" else 0]
            if pos[0] == "pgap" and mate_gaps is not None:
                coord = mate_gaps.get((int(pos[1]), int(pos[2]), int(pos[3])))
            elif coord is None and boxes is not None and pos[0] != "split":
                k = i - 1 if at_start else i + 1
                if 0 <= k < n and runs[k].legs:
                    coord = _rest(run_interval((runs[k],), boxes), runs[k].rests)
            return End(_rank(pos, band, coord), side, node)

        run_start = end(True, run.legs[0].span[0])
        run_end = end(False, run.legs[-1].span[1])
        a, b = run_start.pos[1], run_end.pos[1]
        if a is not None and b is not None and (b - a) * run.sign < 0:
            # A neighbouring run's rest, read where it would lie alone, is no
            # end of this run once it lies behind the run's other end.
            if run_start.node is None:
                run_start = replace(
                    run_start, pos=(run_start.pos[0], None, run_start.pos[2])
                )
            if run_end.node is None:
                run_end = replace(run_end, pos=(run_end.pos[0], None, run_end.pos[2]))
        for j, leg in enumerate(run.legs):
            if leg.key is None:
                continue
            up = leg.key.travel.sign > 0
            s0, s1 = leg.span
            start = (
                run_start
                if j == 0
                else End((2 * s0 if up else 2 * s0 + 2, None, None), 0)
            )
            stop = (
                run_end
                if j == len(run.legs) - 1
                else End((2 * s1 + 2 if up else 2 * s1, None, None), 0)
            )
            flat = index[i][j]
            yield Entry(
                edge,
                flat,
                ordinal,
                i,
                leg.key,
                legs[flat].span,
                start,
                stop,
                run_start,
                run_end,
                detour=detour,
                turn=runs[i + 1].sign if i + 1 < n else 0,
                leaves=run.leaves,
            )
            ordinal += 1


@dataclass(frozen=True)
class OrderInputs:
    """Everything the record reads, taken at the corridor stage."""

    runs: tuple[tuple[EdgeInput, tuple[RunLegs, ...]], ...]
    """Each connection with a run template, and its runs."""
    coordinates: Mapping[str, tuple[float, float]]
    """The placed x, y of each route end node."""
    node_orders: Mapping[str, Mapping[str, int]]
    """Per route end node at (or hanging off) a planned port, each line's
    place there travel-left to travel-right."""
    priority: Mapping[str, int]
    """Each line's declaration order."""
    source_rank: Mapping[EdgeKey, int]
    """Each connection's source section's column in the section DAG."""
    boxes: Mapping[str, Box] = field(default_factory=dict)
    """Each placed section's box."""
    pins: frozenset[str] = frozenset()
    """The route end nodes a run leaving or reaching them straight on is
    pinned to: ports, the fork junctions runs leave and the merge junctions
    runs reach."""
    lanes: Mapping[PinLane, float] = field(default_factory=dict)
    """Each line's lane at each pin node (:func:`pin_lanes`)."""
    mate_gaps: Mapping[tuple[int, int, int], float] = field(default_factory=dict)
    junctions: frozenset[str] = frozenset()
    """The route end nodes that are fork or merge junctions."""
    runways: Mapping[str, float] = field(default_factory=dict)
    """Per fork, the runway a planned fan that emits its routes states for
    the lead leaving it."""
    hangs: Mapping[str, str] = field(default_factory=dict)
    """Each merge junction's entry port."""
    pitch: float = 0.0
    """The lane pitch."""
    radius: float = 0.0
    """The curve radius."""
    detours: frozenset[EdgeKey] = frozenset()
    """The connections between two sections of one grid row that lead out of
    that row and back to it."""
    starts: Mapping[str, tuple[int, int]] = field(default_factory=dict)
    """Each section's first grid column and first grid row: a widening at a
    grid boundary carries the sections that start past it."""
    bands: Mapping[str, tuple[int, int, int, int]] = field(default_factory=dict)
    """Each section's grid cell as ``(first column, first row, last column,
    last row)``: a box edge lies in its band, whatever the gap beside it."""


def order_inputs(
    ctx: _RoutingCtx, paths: Mapping[EdgeKey, CorridorPath]
) -> OrderInputs:
    """The record's inputs for the decided *paths*, read in the corridor
    stage's routing context *ctx*: the one read of node placement."""
    graph = ctx.graph
    grid = grid_of(graph)
    runs = tuple((e, edge_runs(grid, e)) for e in edge_inputs(ctx, paths, grid))
    graph._lanes_between = lanes_between(stated for _e, stated in runs)
    boxes = boxes_of(graph)
    nodes = {node for e, _ in runs for node in e.edge[:2]}
    plan = lane_plan_of(graph)
    ranks = section_ranks(graph)
    junctions = frozenset(nodes & graph.junction_ids)
    pins = frozenset(node for node in nodes if node in graph.ports) | junctions
    hangs = {
        node: port for node in nodes if (port := ctx.merge.entry_port_for.get(node))
    }
    orders = {
        node: order
        for node in nodes
        if (order := node_order(plan, hangs.get(node, node)))
    }
    return OrderInputs(
        runs,
        MappingProxyType(
            {
                node: (graph.stations[at].x, graph.stations[at].y)
                for node in nodes
                if (at := ctx.merge.entry_port_for.get(node, node)) in graph.stations
            }
        ),
        MappingProxyType(orders),
        MappingProxyType({lid: i for i, lid in enumerate(graph.lines)}),
        MappingProxyType(
            {
                e.edge: ranks.get(source_section(graph, e.edge[0]) or "", len(ranks))
                for e, _ in runs
            }
        ),
        boxes,
        pins,
        MappingProxyType(pin_lanes(ctx, pins)),
        _mate_gaps(grid, boxes),
        junctions,
        MappingProxyType(
            {
                plan.fork_station_id: plan.entry_runway
                for plan in graph.fan_plans
                if plan.emits_right_landings and plan.entry_runway is not None
            }
        ),
        MappingProxyType(hangs),
        ctx.offset_step,
        ctx.curve_radius,
        frozenset(
            e.edge
            for e, stated in runs
            if len(stated) > 1
            and grid.cells[e.src.section].rows[0] == grid.cells[e.tgt.section].rows[0]
        ),
        MappingProxyType(
            {sid: (cell.cols[0], cell.rows[0]) for sid, cell in grid.cells.items()}
        ),
        MappingProxyType(
            {
                sid: (cell.cols[0], cell.rows[0], cell.cols[1], cell.rows[1])
                for sid, cell in grid.cells.items()
            }
        ),
    )


def lanes_between(
    stated: Iterable[Sequence[RunLegs]],
) -> Mapping[str, frozenset[str]]:
    """Per section, the sections one of the *stated* runs passes under while
    it passes over this one: read from the runs' corridor keys alone, so it is
    fixed before any box or header extent is read."""
    out: dict[str, set[str]] = defaultdict(set)
    for runs in stated:
        for run in runs:
            keys = [leg.key for leg in run.legs if leg.key and leg.key.axis == "y"]
            roofs = {sid for key in keys for sid in key.low}
            for key in keys:
                for sid in key.high:
                    out[sid] |= roofs - {sid}
    return {sid: frozenset(v) for sid, v in out.items()}


def _mate_gaps(
    grid: Grid, boxes: Mapping[str, Box]
) -> dict[tuple[int, int, int], float]:
    by_cell = defaultdict(list)
    for sid, cell in grid.cells.items():
        if cell.pack is not None and cell.pack[3] > 1 and sid in boxes:
            col, row, rank, _size = cell.pack
            by_cell[(col, row)].append((rank, sid))
    out = {}
    for (col, row), mates in by_cell.items():
        mates.sort()
        for (_r0, a), (r1, b) in zip(mates, mates[1:]):
            out[(col, row, r1)] = (boxes[a][2] + boxes[b][0]) / 2
    return out


def corridor_entries(inputs: OrderInputs) -> list[Entry]:
    """Every corridor leg of *inputs*' runs, with its ends."""
    folded = [
        (e, fold_jogs(e, runs, inputs.boxes, inputs.coordinates))
        for e, runs in inputs.runs
    ]
    into: dict[tuple[str, str], list[tuple[EdgeKey, list[RunLegs]]]] = defaultdict(list)
    for e, runs in folded:
        into[(e.edge[1], e.edge[2])].append((e.edge, runs))
    made: dict[EdgeKey, list[Entry]] = {}
    stops: list[tuple[EdgeKey, EdgeKey, int, int]] = []
    for e, runs in folded:
        others = [(k, r) for k, r in into[(e.edge[1], e.edge[2])] if r is not runs]
        siblings = [r for _k, r in others]
        stop = bool(runs) and runs[-1].stop
        join = join_side(runs[-1], siblings) if stop else 0
        made[e.edge] = list(
            _run_entries(
                inputs.coordinates,
                e,
                runs,
                join,
                inputs.mate_gaps,
                inputs.boxes,
                e.edge in inputs.detours,
            )
        )
        found = side_join(runs[-1], siblings) if stop else None
        at = _lateral_rank(runs[-1].lateral) if stop else None
        if found is not None and at is not None and made[e.edge]:
            stops.append((e.edge, others[found[0]][0], found[1], at))
    for edge, sibling, run, at in stops:
        for f in made[sibling]:
            ranks = (f.start.pos[0], f.end.pos[0])
            if f.run == run and min(ranks) <= at <= max(ranks) and at != ranks[1]:
                made[edge][-1] = replace(made[edge][-1], onto=(sibling, f.ordinal, at))
                break
    return [entry for entries in made.values() for entry in entries]


def _port_of(node: str) -> str:
    """The port *node* is, or the port a fork junction *node* hangs off."""
    if node.startswith(FORK_JUNCTION_PREFIX):
        return node[len(FORK_JUNCTION_PREFIX) :]
    return node


def source_section(graph: MetroGraph, node: str) -> str | None:
    """The section a connection leaving *node* leaves."""
    for port in (node, _port_of(node)):
        if port in graph.ports:
            return graph.ports[port].section_id
    station = graph.stations.get(node)
    return None if station is None else station.section_id


def section_ranks(graph: MetroGraph) -> dict[str, int]:
    """Each section's topological column in the section DAG."""
    dag = graph.section_dag
    if dag is None:
        return {}
    return _topological_section_columns(list(graph.sections), dag.successors)


def node_order(plan: LanePlan, node: str) -> dict[str, int] | None:
    """Each line's place travel-left to travel-right at the port *node* is,
    or hangs off: a perpendicular port's offsets, else its order."""
    port = _port_of(node)
    offsets = plan.tracks.perpendicular.get(port)
    if offsets is not None:
        return dict(offsets)
    order = plan.port_orders.orders.get(port)
    if order is None or order.lines is None:
        return None
    return {lid: i for i, lid in enumerate(order.lines)}


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------

Item: TypeAlias = tuple[CorridorKey, str, int]
"""A key and one line's visit of it."""


class Vote(NamedTuple):
    """One vote on a co-occurrence's relation."""

    co: int
    relation: int
    """+1: the co-occurrence's first entry on its travel-right of the second."""
    join: bool
    """Cast at a join end."""
    rank: int
    """The casting line's source rank."""
    end: LegEnd
    kind: VoteKind
    placed: bool = False
    """Cast between counter-travel legs at an end standing on a placed node
    (a port or junction)."""
    counts: bool = True
    """Costs a crossing where it is not met; a vote that does not only
    says where a crossing would sit."""
    runs: frozenset[tuple[EdgeKey, int]] = frozenset()
    """Every run, by connection and index, that makes the turn the vote is
    cast for: one stroke's turn is one vote however many runs make it."""
    ends: frozenset[LegEnd] = frozenset()
    """The leg end of every run that makes the turn, :attr:`end` (the one
    :func:`_stated` names) among them."""


class _Cast(NamedTuple):
    """One pair of legs stating a vote: the vote as that pair reads it,
    whether the turning run's own leg is of the pair (else a leg running on
    past the turn reports it), the pair's place in declaration order, and
    whether the turning run is where its connection leaves a track it shares
    with another branch of its line (:attr:`Entry.leaves`)."""

    vote: Vote
    own: bool
    declared: tuple[int, ...]
    leaves: bool = False


_KINDS = (
    VoteKind.TURN_TOGETHER,
    VoteKind.STRAIGHT_TOGETHER,
    VoteKind.TURN_INSIDE,
    VoteKind.TURN_ALONG_COUNTER,
    VoteKind.MEET_RUN_END,
)


def _stated(casts: Sequence[_Cast]) -> Vote:
    """The one vote the pairs of legs in *casts* state for one turn.

    A turn's crossing lies at its corner, so it counts where the turning
    run's own leg runs beside the lane it turns past; a leg running on past
    the turn states it only where no own leg meets that lane.  Of several
    such pairs one whose turning run does not leave a shared track names the
    co-occurrence and the end, the first declared of those:
    :func:`lead_parts` asks for the shared track to run on to that branch,
    whose pair then says whether the track crosses the lane.  The rank is the
    least of the connections making the turn; the turn lies inside the
    passed lane's run, stands on a placed node, or is free of a crossing,
    where any of those pairs says so."""
    near = [c for c in casts if c.own] or casts
    first = min(near, key=lambda c: (c.leaves, c.declared)).vote
    return first._replace(
        rank=min(c.vote.rank for c in casts),
        kind=min((c.vote.kind for c in near), key=_KINDS.index),
        placed=any(c.vote.placed for c in near),
        counts=all(c.vote.counts for c in near),
        runs=frozenset().union(*(c.vote.runs for c in casts)),
        ends=frozenset(c.vote.end for c in casts),
    )


TurnTogether = Callable[[Entry, End, Entry, End], tuple[int, bool]]
Split = Callable[[Sequence[Entry]], Sequence[Sequence[Entry]]]
"""A line's overlapping legs in one key as the lanes they hold, the lane
usable nearest the travel-left first."""
OnCrossedStraight = Callable[[Entry, End, Entry, End], bool]


def _all_votes(votes: Sequence[Vote]) -> list[Vote]:
    return [v for v in votes if v.counts]


def _together_votes(votes: Sequence[Vote]) -> list[Vote]:
    together = (VoteKind.TURN_TOGETHER, VoteKind.STRAIGHT_TOGETHER)
    return [v for v in votes if v.kind in together]


def _turn_off_votes(votes: Sequence[Vote]) -> list[Vote]:
    """:attr:`~CorridorRule.TURN_OFF_TIE`'s votes."""
    inside = [v for v in votes if v.kind is VoteKind.TURN_INSIDE]
    joined = {run for v in inside if v.join for run in v.runs}
    return [v for v in inside if not v.join and v.runs & joined]


def _join_votes(votes: Sequence[Vote]) -> list[Vote]:
    return [v for v in votes if v.join]


def _first_section_votes(votes: Sequence[Vote]) -> list[Vote]:
    first = min((v.rank for v in votes), default=0)
    return [v for v in votes if v.rank == first]


def _placed_votes(votes: Sequence[Vote]) -> list[Vote]:
    return [v for v in votes if v.placed]


TIERS: tuple[tuple[CorridorRule, Callable[[Sequence[Vote]], list[Vote]]], ...] = (
    (CorridorRule.MAJORITY, _all_votes),
    (CorridorRule.TOGETHER_TIE, _together_votes),
    (CorridorRule.TURN_OFF_TIE, _turn_off_votes),
    (CorridorRule.JOIN_TIE, _join_votes),
    (CorridorRule.FIRST_SECTION_TIE, _first_section_votes),
    (CorridorRule.PLACED_TIE, _placed_votes),
)
"""Each rule with the votes it counts: the first whose votes do not sum to
zero decides a chain's relation by the sign of their sum.  A chain every tier
leaves at zero states no relation."""

_TIED_MARGIN = 0.5
"""The weight in the merge of a chain whose votes cancel: below that of any
chain :func:`_all_votes` decides, whose margin is a whole number of votes."""
_FORCED = 1e9
"""The weight of a side two lanes' usable stretches force, above any vote's."""


@dataclass(frozen=True)
class Rigid:
    """What the seat holds fixed before any order: each item's lane (items
    of one lane take one place across their keys) and each lane's stretch
    across its strips as its seat reads it (:meth:`_Seating.lane_span`), a pinned
    lane's being its pin."""

    lane: Mapping[Item, Any] = field(default_factory=dict)
    span: Mapping[Any, Interval] = field(default_factory=dict)
    rest: Mapping[Any, tuple[int, int]] = field(default_factory=dict)
    """The gap each lane stands in, where its runs state one, with the flank
    it rests against there (:meth:`_Seating.rests`)."""
    turned: Mapping[tuple[Any, Any], int] = field(default_factory=dict)
    """Per two lanes with a turn of one connection between them, the screen
    side of the first the second lies on (:meth:`_Seating.turned_off`)."""

    def low(self, a: object, b: object) -> bool | None:
        """Whether lane *a* lies on the low side of lane *b* whatever the
        votes (:meth:`low_why`), ``None`` where nothing holds them."""
        found = self.low_why(a, b)
        return None if found is None else found[0]

    def low_why(self, a: object, b: object) -> tuple[bool, CorridorWhy] | None:
        """Whether lane *a* lies on the low side of lane *b* by
        :attr:`~CorridorRule.APART`, :attr:`~CorridorRule.TURNED` or
        :attr:`~CorridorRule.REST`, with that rule; ``None`` where none
        holds."""
        sa, sb = self.span.get(a), self.span.get(b)
        if sa is not None and sb is not None and not _meets(sa, sb):
            stretches = (interval_name(sa), interval_name(sb))
            return sa < sb, CorridorWhy(CorridorRule.APART, stretches)
        if side := self.turned.get((a, b), 0) or -self.turned.get((b, a), 0):
            return side > 0, CorridorWhy(CorridorRule.TURNED)
        ra, rb = self.rest.get(a), self.rest.get(b)
        if ra is None or rb is None or ra[0] == rb[0] or ra[1] == rb[1]:
            return None
        rests = (rest_name(*ra), rest_name(*rb))
        return ra[0] < rb[0], CorridorWhy(CorridorRule.REST, rests)


def interval_name(stretch: Interval) -> str:
    return f"[{stretch[0]:g}, {stretch[1]:g}]"


def rest_name(gap: int, flank: int) -> str:
    """A run's gap and the flank it rests against, as a why reads them."""
    return f"gap {gap} flank {flank}"


def strip_name(strip: Strip) -> str:
    """*strip* as a why reads it: axis, then low and high boundaries
    (``margin`` where open)."""
    axis, *sides = strip
    low, high = ("+".join(side) or "margin" for side in sides)
    return f"{axis}:{low}|{high}"


def key_name(key: CorridorKey) -> str:
    return f"{strip_name((key.axis, key.low, key.high))}:{key.travel.name}"


def edge_name(edge: EdgeKey) -> str:
    return f"{edge[0]} -> {edge[1]} ({edge[2]})"


_Lane = TypeVar("_Lane", bound=Hashable)


def merge_why(
    x: _Lane,
    y: _Lane,
    succ: Mapping[_Lane, AbstractSet[_Lane]],
    released: Mapping[_Lane, Any],
    place: Mapping[_Lane, int],
    stalled: Mapping[_Lane, tuple[str, ...]],
    direct: Callable[[_Lane, _Lane], CorridorWhy],
    keyed: CorridorWhy,
    name: Callable[[_Lane], str],
) -> CorridorWhy:
    """Why a merge of *succ* (:func:`merge_relations`) placed *x* before *y*,
    from what the merge recorded as it ran: what freed each (*released*,
    :data:`STALL` for a stall's pick), where each went (*place*) and the
    lines left at each stall (*stalled*).  *direct* names a relation of
    *succ*, *keyed* the merge key's order and *name* an item."""
    if y in succ[x]:
        return direct(x, y)
    if y in stalled:
        return CorridorWhy(CorridorRule.CYCLE, stalled[y])
    if x in stalled and reaches(succ, y, x):
        over = (direct(y, x).rule,) if x in succ[y] else ()
        return CorridorWhy(CorridorRule.CYCLE, stalled[x], over=over)
    by = released[y]
    if reaches(succ, x, y) or (by is not None and place[by] > place[x]):
        return CorridorWhy(CorridorRule.HELD, (name(y), name(by)))
    return keyed


class _UnionFind:
    """Disjoint sets of ``range(n)``."""

    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def find(self, i: int) -> int:
        parent = self.parent
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(self, a: int, b: int) -> None:
        self.parent[self.find(a)] = self.find(b)


@dataclass
class _Chains:
    root: list[int]
    links: list[tuple[int, int, LegEnd]]
    linked: set[tuple[int, int, bool]] = field(default_factory=set)


class _Rule:
    def __init__(
        self,
        entries: Sequence[Entry],
        priority: Mapping[str, int],
        rank_of: Callable[[EdgeKey], int],
        turn_together: TurnTogether,
        junctions: AbstractSet[str] = frozenset(),
        hangs: Mapping[str, str] = MappingProxyType({}),
        on_crossed_straight: OnCrossedStraight = lambda a, ea, b, eb: False,
        split: Split = lambda legs: [legs],
    ) -> None:
        self.hangs = hangs
        self.split = split
        self.on_crossed_straight = on_crossed_straight
        self.entries = entries
        self.priority = priority
        self.rank_of = rank_of
        self.turn_together = turn_together
        self.junctions = junctions
        self.index = {(e.edge, e.ordinal): i for i, e in enumerate(entries)}
        self.declared: dict[EdgeKey, int] = {}
        for e in entries:
            self.declared.setdefault(e.edge, len(self.declared))
        self.by_key_line: dict[tuple[CorridorKey, str], list[Entry]] = defaultdict(list)
        self.stopping: dict[tuple[EdgeKey, int], list[Entry]] = defaultdict(list)
        for e in entries:
            self.by_key_line[(e.key, e.line)].append(e)
            if e.onto is not None:
                self.stopping[e.onto[:2]].append(e)

    @staticmethod
    def span(e: Entry, run: bool = False) -> tuple[Pos, Pos]:
        a, b = (e.run_start, e.run_end) if run else (e.start, e.end)
        return (a.pos, b.pos) if e.travel > 0 else (b.pos, a.pos)

    def overlap(self, a: Entry, b: Entry, touch: bool = False) -> bool:
        return entries_overlap(a, b, touch)

    def items(self) -> list[Item]:
        """Each entry's item (:attr:`~CorridorRule.ITEMS`, by :func:`parts`
        and :func:`share_lane`), ordered by where they start: the order's
        unit is the seat's."""
        entries = self.entries
        by_key_line: dict[tuple[CorridorKey, str], list[int]] = defaultdict(list)
        for i, e in enumerate(entries):
            by_key_line[(e.key, e.line)].append(i)
        item: list[Item | None] = [None] * len(entries)
        for (key, line), idx in by_key_line.items():
            groups: list[list[int]] = []
            for i in idx:
                hit = [
                    g
                    for g in groups
                    if any(
                        self.overlap(entries[i], entries[j], True)
                        and not parts(entries[i], entries[j], self.hangs)
                        for j in g
                    )
                ]
                groups = [g for g in groups if g not in hit] + [
                    [i] + [j for g in hit for j in g]
                ]
            groups.sort(key=lambda g: min(_start_key(entries[j]) for j in g))
            groups = [
                [self.index[(e.edge, e.ordinal)] for e in lane]
                for g in groups
                for lane in self.split([entries[j] for j in g])
            ]
            for visit, g in enumerate(groups):
                for j in g:
                    item[j] = (key, line, visit)
        return [it for it in item if it is not None]

    def one_junction(self, a: Entry, b: Entry) -> bool:
        """Whether a junction joins the runs of one line's connections *a*
        and *b*: they leave one fork, or either reaches a merge, which stands
        on a run of its own line.  The line meets itself there whichever side
        either run lies on, so no order of the two saves it a crossing."""
        return (a.edge[0] == b.edge[0] and a.edge[0] in self.junctions) or any(
            e.edge[1] in self.junctions for e in (a, b)
        )

    def cooccurrences(self, item: Sequence[Item]) -> list[tuple[int, int]]:
        """The entry pairs of one strip that lie beside each other: of two
        lines, of one line running both ways between connections no junction
        joins, or of one line where a detour holds a lane of its own beside
        the other, so that nested detours order by where they turn off."""
        by_strip: dict[Strip, list[int]] = defaultdict(list)
        for i, e in enumerate(self.entries):
            by_strip[e.strip].append(i)
        return [
            (x, y)
            for idx in by_strip.values()
            for x in idx
            for y in idx
            if (
                self.entries[x].line < self.entries[y].line
                or (
                    x < y
                    and self.entries[x].line == self.entries[y].line
                    and self.entries[x].travel != self.entries[y].travel
                    and self.entries[x].edge != self.entries[y].edge
                    and not self.one_junction(self.entries[x], self.entries[y])
                )
                or (
                    x < y
                    and item[x] != item[y]
                    and item[x][:2] == item[y][:2]
                    and any(
                        e.detour and _is_loop(e)
                        for e in (self.entries[x], self.entries[y])
                    )
                )
            )
            and self.overlap(self.entries[x], self.entries[y], True)
        ]

    def beyond(self, e: Entry, step: int) -> int | None:
        """The entry *e*'s connection passes next (*step* 1) or last (-1);
        past a stop on the side of a sibling's run, that sibling's entry
        there."""
        found = self.index.get((e.edge, e.ordinal + step))
        if found is None and step > 0 and e.onto is not None:
            found = self.index.get(e.onto[:2])
        return found

    def chains(self, cos: Sequence[tuple[int, int]], item: Sequence[Item]) -> _Chains:
        """Union of each item pair's co-occurrences in one strip and of each
        link to the pair's co-occurrence in the next corridor both enter,
        unless the later corridor's pair is entered from several pairs of the
        earlier: where lanes join round the corner the joined pair has no one
        relation to carry back, and the link only costs a crossing where the
        relations differ."""
        entries = self.entries
        sets = _UnionFind(len(cos))
        first: dict[tuple[Item, Item], int] = {}
        for k, (x, y) in enumerate(cos):
            sets.union(k, first.setdefault((item[x], item[y]), k))
        co_index = {pair: k for k, pair in enumerate(cos)}
        out = _Chains([], [])
        found: list[tuple[int, int, int, int, bool, bool]] = []
        fan: dict[tuple[Strip, tuple[Item, Item], Strip], set[tuple[Item, Item]]] = (
            defaultdict(set)
        )
        for k, (x, y) in enumerate(cos):
            a, b = entries[x], entries[y]
            for da in (-1, 1):
                for db in (-1, 1):
                    x2, y2 = self.beyond(a, da), self.beyond(b, db)
                    if x2 is None or y2 is None:
                        continue
                    strip = entries[x2].strip
                    if strip != entries[y2].strip or strip == a.strip:
                        continue
                    k2 = co_index.get((x2, y2))
                    if k2 is None:
                        continue
                    found.append((k, k2, x, y, da < 0, db < 0))
                    fan[(a.strip, (item[x], item[y]), strip)].add((item[x2], item[y2]))
                    fan[(strip, (item[x2], item[y2]), a.strip)].add((item[x], item[y]))
        for k, k2, x, y, a_start, b_start in found:
            out.links.append((k, k2, entries[x].end_ref(a_start)))
            near = (entries[x].strip, (item[x], item[y]), entries[cos[k2][0]].strip)
            far = (near[2], (item[cos[k2][0]], item[cos[k2][1]]), near[0])
            if len(fan[near if a_start else far]) == 1:
                sets.union(k, k2)
                out.linked.add((k, x, a_start))
                out.linked.add((k, y, b_start))
        out.root = [sets.find(k) for k in range(len(cos))]
        return out

    def votes(
        self,
        cos: Sequence[tuple[int, int]],
        linked: AbstractSet[tuple[int, int, bool]],
        item: Sequence[Item],
    ) -> dict[tuple[Any, ...], Vote]:
        """One vote per turn (:meth:`turner`) and lane it turns past, however
        many of the lane's legs it co-occurs with: every pair of legs that
        reads the turn casts it, and the pairs together state it
        (:func:`_stated`), whatever order they are read in."""
        self.lane = [(it[1], it[2]) for it in item]
        apart = {it for it, e in zip(item, self.entries, strict=True) if e.detour}
        self.stroke = [(it[1], it[2] if it in apart else None) for it in item]
        casts: dict[tuple[Any, ...], list[_Cast]] = defaultdict(list)
        for k, (x, y) in enumerate(cos):
            a, b = self.entries[x], self.entries[y]
            together: set[bool] = set()
            if a.travel == b.travel:
                for at_start, ea, eb in (
                    (True, a.start, b.start),
                    (False, a.end, b.end),
                ):
                    if (
                        ea.node is not None
                        and eb.node is not None
                        and self.hangs.get(ea.node, ea.node)
                        == self.hangs.get(eb.node, eb.node)
                        and ea.side == eb.side
                    ):
                        together.add(at_start)
            turns = [
                cast
                for xi, yi, pol in ((x, y, 1), (y, x, -1))
                for cast in self._turn_votes(k, a, xi, yi, pol, linked, together)
            ]
            for vk, cast in self._void_level_meetings(turns):
                casts[vk].append(cast)
            for at_start, ea, eb in ((True, a.start, b.start), (False, a.end, b.end)):
                if (k, x, at_start) in linked or at_start not in together:
                    continue
                rel, counts = self.turn_together(a, ea, b, eb)
                if rel:
                    vk = (
                        "together",
                        self.turner(a),
                        ea.pos,
                        a.strip,
                        at_start,
                        self.lane[y],
                        ea.side == 0,
                    )
                    casts[vk].append(
                        _Cast(
                            Vote(
                                k,
                                rel,
                                at_start,
                                self.rank_of(a.edge),
                                a.end_ref(at_start),
                                VoteKind.STRAIGHT_TOGETHER
                                if ea.side == 0
                                else VoteKind.TURN_TOGETHER,
                                counts=counts,
                                runs=frozenset({(a.edge, a.run)}),
                            ),
                            True,
                            self._declared(a, b),
                        )
                    )
        return {vk: _stated(found) for vk, found in casts.items()}

    def _declared(self, *legs: Entry) -> tuple[int, ...]:
        """The place of *legs* in declaration order, the first leading."""
        return tuple(n for e in legs for n in (self.declared[e.edge], e.leg))

    @staticmethod
    def _void_level_meetings(
        turns: Sequence[tuple[tuple[Any, ...], _Cast]],
    ) -> list[tuple[tuple[Any, ...], _Cast]]:
        """*turns*, the votes one pair of legs casts, with those of a level
        meeting voided.  Two counter-travel legs that each end level with the
        other's end cast opposite votes for one meeting: the node they meet
        at orders them, not their lanes, so neither vote costs a crossing."""
        level = [
            n
            for n, (_vk, cast) in enumerate(turns)
            if cast.vote.kind is VoteKind.TURN_ALONG_COUNTER and cast.vote.counts
        ]
        void = {
            n
            for p, q in combinations(level, 2)
            if turns[p][0][1] == turns[q][0][1]
            and turns[p][1].vote.relation == -turns[q][1].vote.relation
            for n in (p, q)
        }
        return [
            (vk, cast._replace(vote=cast.vote._replace(counts=False)))
            if n in void
            else (vk, cast)
            for n, (vk, cast) in enumerate(turns)
        ]

    def branch_ends(self, e: Entry) -> list[tuple[bool, End, Entry]]:
        """Where a sibling of *e*'s connection turns off the straight *e*
        continues, the far ends of its line's legs sharing the lane of the
        leg before or after *e* on its run, and where a sibling's run stops
        on *e*: a turn into its lane from the side that run comes from."""
        found = [
            (False, End((o.onto[2], None, None), -o.travel, None), o)
            for o in self.stopping[(e.edge, e.ordinal)]
            if o.onto is not None
        ]
        for step in (-1, 1):
            at = self.index.get((e.edge, e.ordinal + step))
            if at is None or self.entries[at].run != e.run:
                continue
            leg = self.entries[at]
            for o in self.by_key_line[(leg.key, leg.line)]:
                if o.edge != leg.edge and self.overlap(o, leg, True):
                    found.append((step > 0, o.start if step > 0 else o.end, o))
        return found

    def turner(self, e: Entry) -> tuple[str, int | None]:
        """Whose turn an end of *e* is: one stroke of its line, drawn once
        however many legs make it.  A line's legs leaving one node turn there
        as one stroke, save that a lane holding a detour keeps its own track
        past the turn, and all legs of that lane turn with it."""
        return self.stroke[self.index[(e.edge, e.ordinal)]]

    def _turn_votes(
        self,
        k: int,
        a: Entry,
        xi: int,
        yi: int,
        pol: int,
        linked: AbstractSet[tuple[int, int, bool]],
        together: AbstractSet[bool],
    ) -> Iterator[tuple[tuple[Any, ...], _Cast]]:
        xe, ye = self.entries[xi], self.entries[yi]
        counter = xe.travel != ye.travel
        lo, hi = self.span(ye, run=True)
        for at_start, e, of in (
            (True, xe.start, xe),
            (False, xe.end, xe),
            *self.branch_ends(xe),
        ):
            if not e.side or (
                of is xe and ((k, xi, at_start) in linked or at_start in together)
            ):
                continue
            c_lo, c_hi = compare(lo, e.pos), compare(e.pos, hi)
            inside = c_lo == -1 and c_hi == -1
            within = counter and c_lo in (-1, 0) and c_hi in (-1, 0)
            meet = any(
                compare(o.pos, e.pos) == 0 and o.side and o.side != e.side
                for o in (ye.run_start, ye.run_end)
            )
            if not (inside or within or meet):
                continue
            free = of is xe and any(
                compare(o.pos, e.pos) == 0
                and (
                    self.on_crossed_straight(xe, e, ye, o)
                    or self.on_crossed_straight(ye, o, xe, e)
                )
                for o in (ye.run_start, ye.run_end)
            )
            vk: tuple[Any, ...] = (
                (self.turner(of), e.pos, of.strip, at_start, self.lane[yi], ye.travel)
                if inside or within
                else ("meet", a.strip, e.pos, *sorted((self.lane[xi], self.lane[yi])))
            )
            vote = Vote(
                k,
                e.side * pol * travel_right(a.key),
                at_start,
                self.rank_of(of.edge),
                of.end_ref(at_start),
                VoteKind.TURN_INSIDE
                if inside
                else VoteKind.TURN_ALONG_COUNTER
                if within
                else VoteKind.MEET_RUN_END,
                counter and e.node is not None,
                not free,
                frozenset({(of.edge, of.run)}),
            )
            yield vk, _Cast(vote, of is xe, self._declared(of, ye, xe), of.leaves)

    @staticmethod
    def decide(
        roots: Sequence[int], votes: Mapping[tuple[Any, ...], Vote]
    ) -> tuple[dict[int, int], dict[int, float], dict[int, CorridorWhy]]:
        """Per chain, its relation (0 undecided), margin, and the tier that
        decided it with the votes that tier counted."""
        by_chain: dict[int, list[Vote]] = defaultdict(list)
        for vote in votes.values():
            by_chain[roots[vote.co]].append(vote)
        decision: dict[int, int] = {}
        margin: dict[int, float] = {}
        why: dict[int, CorridorWhy] = {}
        for chain in set(roots):
            vs = by_chain.get(chain, [])
            total = sum(v.relation for v in _all_votes(vs))
            margin[chain] = abs(total) if total else _TIED_MARGIN
            decision[chain] = 0
            for n, (rule, select) in enumerate(TIERS):
                counted = select(vs)
                if t := sum(v.relation for v in counted):
                    d = decision[chain] = 1 if t > 0 else -1
                    why[chain] = CorridorWhy(
                        rule,
                        votes=tuple(
                            VoteRead(v.kind, v.relation == d, v.end) for v in counted
                        ),
                        over=tuple(earlier for earlier, _ in TIERS[:n]),
                    )
                    break
        return decision, margin, why

    @staticmethod
    def relations(
        cos: Sequence[tuple[int, int]],
        item: Sequence[Item],
        roots: Sequence[int],
        decision: Mapping[int, int],
        margin: Mapping[int, float],
    ) -> tuple[dict[tuple[Item, Item], float], dict[tuple[Item, Item], int]]:
        """Each decided item pair's relation, weighted by its chain's margin
        once however often the pair co-occurs, and that chain."""
        rels: dict[tuple[Item, Item], float] = {}
        chain_of: dict[tuple[Item, Item], int] = {}
        for k, (x, y) in enumerate(cos):
            d = decision[roots[k]]
            if d:
                rels.setdefault((item[x], item[y]), d * margin[roots[k]])
                chain_of.setdefault((item[x], item[y]), roots[k])
        return rels, chain_of

    def item_key(self, it: Item) -> tuple[Any, ...]:
        return (self.priority.get(it[1], 0), it[1], it[2])

    def cycle_key(self, it: Item) -> tuple[Any, ...]:
        """A total order of a channel's items: one line holds an item of the
        same rank in each key of the channel."""
        key = it[0]
        return (*self.item_key(it), key.axis, key.low, key.high, key.travel.name)

    def orders(
        self,
        items: Mapping[CorridorKey, AbstractSet[Item]],
        rels: Mapping[tuple[Item, Item], float],
        on_cycle: Callable[[AbstractSet[Item]], None],
        beside: AbstractSet[tuple[Item, Item]],
        rigid: Rigid,
        chain_of: Mapping[tuple[Item, Item], int],
        chain_why: Mapping[int, CorridorWhy],
    ) -> tuple[
        dict[CorridorKey, list[Item]],
        dict[Strip, Direction],
        dict[Item, CorridorWhy | None],
        dict[Strip, CorridorWhy],
    ]:
        """Per key, its items travel-left to travel-right: the projection of
        one weighted merge of each channel's lanes, a lane being the items
        *rigid* holds as one and a channel the lanes of keys sharing one;
        what *rigid* forces (:meth:`Rigid.low_why`) overrides the relations.
        Per item, what put it after the item before it in its key, from the
        chain behind each relation (*chain_of*, per item pair) and its rule
        (*chain_why*), and what the merge recorded.  Per two-way strip, its
        low side's travel and what decided it."""
        lane = {it: rigid.lane.get(it, it) for its in items.values() for it in its}
        lowest: dict[Hashable, Item] = {}
        for it, r in lane.items():
            if r not in lowest or self.item_key(it) < self.item_key(lowest[r]):
                lowest[r] = it
        lanes = sorted(set(lane.values()), key=lambda r: self.item_key(lowest[r]))
        at = {r: n for n, r in enumerate(lanes)}
        channel = _UnionFind(len(lanes))
        for its in items.values():
            first, *rest = (at[lane[it]] for it in its)
            for n in rest:
                channel.union(first, n)
        weight: dict[tuple[Any, Any], float] = defaultdict(float)
        chains: dict[tuple[Any, Any], dict[int, CorridorWhy]] = defaultdict(dict)
        for (ia, ib), w in rels.items():
            if ia[0] == ib[0] and w and lane[ia] != lane[ib]:
                before, after = (ib, ia) if w > 0 else (ia, ib)
                weight[(lane[before], lane[after])] += abs(w)
                chain = chain_of[(ia, ib)]
                chains[(lane[before], lane[after])][chain] = chain_why[chain]
        forced: dict[tuple[Any, Any], CorridorWhy] = {}
        for its in items.values():
            for ia, ib in combinations(sorted(its, key=self.item_key), 2):
                held_low = rigid.low_why(lane[ia], lane[ib])
                if held_low is None:
                    continue
                low_a, why = held_low
                before, after = ia, ib
                if low_a != (travel_right(ia[0]) > 0):
                    before, after = ib, ia
                    why = replace(why, read=why.read[::-1])
                weight[(lane[before], lane[after])] = math.inf
                weight[(lane[after], lane[before])] = 0.0
                forced[(lane[before], lane[after])] = why
                forced.pop((lane[after], lane[before]), None)
        place: dict[Any, int] = {}
        by_channel: dict[int, list[Any]] = defaultdict(list)
        for r in lanes:
            by_channel[channel.find(at[r])].append(r)
        succ: dict[Any, set[Any]] = {r: set() for r in lanes}
        released: dict[Any, Any] = {}
        stalled: dict[Any, tuple[str, ...]] = {}
        for members in by_channel.values():
            mine = set(members)
            net: dict[tuple[Any, Any], float] = {}
            for (ra, rb), w in weight.items():
                if ra in mine and w > weight.get((rb, ra), 0.0):
                    succ[ra].add(rb)
                    net[(ra, rb)] = w - weight.get((rb, ra), 0.0)
            left_at: list[tuple[str, ...]] = []

            def stuck(left: AbstractSet[Any], left_at: list[Any] = left_at) -> None:
                held = {it for it in lane if lane[it] in left}
                left_at.append(tuple(sorted({it[1] for it in held})))
                on_cycle(held)

            def release(r: Hashable, by: object, left_at: list[Any] = left_at) -> None:
                released[r] = by
                if by is STALL:
                    stalled[r] = left_at[-1]

            ordered = merge_relations(
                members,
                succ,
                at.__getitem__,
                weight=net,
                on_cycle=stuck,
                on_release=release,
            )
            place.update({r: len(place) + n for n, r in enumerate(ordered)})
        orders = {
            key: sorted(its, key=lambda it: (place[lane[it]], it[2]))
            for key, its in items.items()
        }

        whys = _item_whys(
            orders, lane, lowest, succ, released, place, stalled, chains, forced
        )
        low: dict[Strip, Direction] = {}
        low_why: dict[Strip, CorridorWhy] = {}
        by_strip: dict[Strip, list[CorridorKey]] = defaultdict(list)
        for key in items:
            by_strip[(key.axis, key.low, key.high)].append(key)
        two_way = [strip for strip, pair in by_strip.items() if len(pair) == 2]
        at = {strip: n for n, strip in enumerate(two_way)}
        sets = _UnionFind(len(two_way))
        through: dict[tuple[EdgeKey, int, int], set[int]] = defaultdict(set)
        for e in self.entries:
            if e.strip in at:
                through[(e.edge, e.run, e.travel)].add(at[e.strip])
        threaded: dict[tuple[int, int], set[int]] = defaultdict(set)
        for (_edge, _run, travel), found in through.items():
            for pair in combinations(sorted(found), 2):
                threaded[pair].add(travel)
        for (m, n), travels in threaded.items():
            # One side holds along a straight only where runs of both
            # travels thread both strips.
            if len(travels) == 2:
                sets.union(m, n)
        linked: dict[int, list[Strip]] = defaultdict(list)
        for strip in two_way:
            linked[sets.find(at[strip])].append(strip)
        by_run = {(e.edge, e.run, e.strip): e for e in self.entries}
        leaving: dict[Strip, list[tuple[Direction, EdgeKey]]] = defaultdict(list)
        for (edge, run, strip), e in by_run.items():
            back = by_run.get((edge, run + 2, strip))
            if back is not None and back.travel != e.travel and e.turn:
                leaving[strip].append(((e if e.turn > 0 else back).key.travel, edge))
        for strips in linked.values():
            low_travel, why = self._low_travel(
                [by_strip[s] for s in strips],
                orders,
                rels,
                beside,
                lambda ia, ib: rigid.low(lane[ia], lane[ib]),
                [found for s in strips for found in leaving[s]],
                chain_behind=lambda ia, ib: chain_why[chain_of[(ia, ib)]],
            )
            for strip in strips:
                low[strip] = low_travel
                low_why[strip] = why
        return orders, low, whys, low_why

    def _low_travel(
        self,
        pairs: Sequence[Sequence[CorridorKey]],
        orders: Mapping[CorridorKey, list[Item]],
        rels: Mapping[tuple[Item, Item], float],
        beside: AbstractSet[tuple[Item, Item]],
        forced_low: Callable[[Item, Item], bool | None],
        turned_low: Sequence[tuple[Direction, EdgeKey]] = (),
        *,
        chain_behind: Callable[[Item, Item], CorridorWhy],
    ) -> tuple[Direction, CorridorWhy]:
        """The travel lying low on every strip of one set of strips a
        straight run threads, and the rule that decided it
        (:attr:`~CorridorRule.LOW_FORCED`, :attr:`~CorridorRule.LOW_WEIGHED`,
        :attr:`~CorridorRule.LOW_LEAD`): one decision, since a lane keeps its
        side along a straight.  Lanes that cannot stand side by side say
        nothing of the side either travel takes.  *turned_low* holds each
        turned-back connection with the travel of the leg it leaves on;
        *chain_behind* names the chain that decided each weighed relation."""
        keys = {key for pair in pairs for key in pair}
        first = pairs[0][0].travel
        score = 0.0
        weighed: set[str] = set()
        toward_first: dict[tuple[Item, Item], bool] = {}
        forcing: list[tuple[str, int]] = []
        for (ia, ib), w in rels.items():
            if ia[0] == ib[0] or ia[0] not in keys or (ia, ib) not in beside:
                continue
            if forced_low(ia, ib) is None:
                low_a = (1 if w > 0 else -1) * travel_right(ia[0]) < 0
                toward_first[(ia, ib)] = low_a == (ia[0].travel is first)
                score += abs(w) * (1 if toward_first[(ia, ib)] else -1)
                weighed.update((ia[1], ib[1]))
        for pair in pairs:
            for ia, ib in product(*(orders[key] for key in pair)):
                forced = forced_low(ia, ib)
                if forced is not None:
                    sign = 1 if forced == (ia[0].travel is first) else -1
                    score += _FORCED * sign
                    forcing.append((f"{ia[1]} beside {ib[1]}", sign))
        for travel, edge in turned_low:
            sign = 1 if travel is first else -1
            score += _FORCED * sign
            forcing.append((edge_name(edge), sign))
        other = next(k.travel for k in pairs[0] if k.travel is not first)
        cancelled: tuple[CorridorRule, ...] = (
            (CorridorRule.LOW_FORCED,) if forcing else ()
        )
        if score:
            low = first if score > 0 else other
            if sum(sign for _name, sign in forcing):
                marked = tuple(
                    f"{name} {'for' if (sign > 0) == (low is first) else 'against'}"
                    for name, sign in forcing
                )
                return low, CorridorWhy(CorridorRule.LOW_FORCED, marked)
            by: dict[CorridorWhy, None] = {}
            beaten: dict[CorridorWhy, None] = {}
            for ia, ib in sorted(
                toward_first,
                key=lambda pair: (self.cycle_key(pair[0]), self.cycle_key(pair[1])),
            ):
                side = by if toward_first[(ia, ib)] == (low is first) else beaten
                side.setdefault(chain_behind(ia, ib))
            return low, CorridorWhy(
                CorridorRule.LOW_WEIGHED,
                tuple(sorted(weighed)),
                over=cancelled + tuple(chain.rule for chain in beaten),
                by=tuple(by),
            )
        lead = min((it for key in keys for it in orders[key]), key=self.item_key)
        if weighed:
            cancelled += (CorridorRule.LOW_WEIGHED,)
        return (
            lead[0].travel
            if travel_right(lead[0]) > 0
            else (other if lead[0].travel is first else first)
        ), CorridorWhy(CorridorRule.LOW_LEAD, (lead[1],), over=cancelled)


def _item_whys(
    orders: Mapping[CorridorKey, list[Item]],
    lane: Mapping[Item, Hashable],
    lowest: Mapping[Hashable, Item],
    succ: Mapping[Hashable, AbstractSet[Hashable]],
    released: Mapping[Hashable, Any],
    place: Mapping[Hashable, int],
    stalled: Mapping[Hashable, tuple[str, ...]],
    chains: Mapping[tuple[Hashable, Hashable], Mapping[int, CorridorWhy]],
    forced: Mapping[tuple[Hashable, Hashable], CorridorWhy],
) -> dict[Item, CorridorWhy | None]:
    """Per item of *orders*, what put it after the item before it in its key
    (:func:`merge_why`): a relation between their lanes names the chains that
    weigh it, or what *forced* it over them; else the order of each lane's
    *lowest* item, the merge's key."""

    def direct(ra: Hashable, rb: Hashable) -> CorridorWhy:
        ahead = [*chains.get((ra, rb), {}).values()]
        behind = [*chains.get((rb, ra), {}).values()]
        if (ra, rb) in forced:
            erased = tuple(w.rule for w in ahead + behind)
            return replace(forced[(ra, rb)], over=erased)
        if len(ahead) == 1 and not behind:
            return ahead[0]
        return CorridorWhy(
            CorridorRule.WEIGHED,
            votes=tuple(v for w in ahead for v in w.votes)
            + tuple(v._replace(agrees=not v.agrees) for w in behind for v in w.votes),
            over=tuple(w.rule for w in behind),
        )

    def visit_name(it: Item) -> str:
        return f"{it[1]} visit {it[2]}"

    def visits(x: Item, y: Item) -> CorridorWhy:
        if x[1] != y[1]:
            rule = CorridorRule.LINE_ORDER
        elif x[2] != y[2]:
            rule = CorridorRule.VISIT
        else:
            rule = CorridorRule.LANE_SET_TIE
        return CorridorWhy(rule, (visit_name(x), visit_name(y)))

    whys: dict[Item, CorridorWhy | None] = {}
    for seq in orders.values():
        whys[seq[0]] = None
        for x, y in pairwise(seq):
            rx, ry = lane[x], lane[y]
            whys[y] = (
                visits(x, y)
                if rx == ry
                else merge_why(
                    rx,
                    ry,
                    succ,
                    released,
                    place,
                    stalled,
                    direct,
                    visits(lowest[rx], lowest[ry]),
                    lambda r: visit_name(lowest[r]),
                )
            )
    return whys


def _start_key(e: Entry) -> tuple[Any, ...]:
    p = e.start.pos if e.travel > 0 else e.end.pos
    return (p[0], p[1] if p[1] is not None else 0.0, p[2] or 0)


def screen_ranks(
    orders: Mapping[CorridorKey, Sequence[Any]], low_travel: Mapping[Strip, Direction]
) -> dict[tuple[CorridorKey, int], int]:
    """Each ``(key, place)``'s rank across its strip, low to high."""
    out: dict[tuple[CorridorKey, int], int] = {}
    by_strip: dict[Strip, list[CorridorKey]] = defaultdict(list)
    for key in orders:
        by_strip[(key.axis, key.low, key.high)].append(key)
    for strip, keys in by_strip.items():
        low = low_travel.get(strip)
        keys = sorted(keys, key=lambda k: k.travel is not low)
        n = 0
        for key in keys:
            places = range(len(orders[key]))
            for place in places if travel_right(key) > 0 else reversed(places):
                out[(key, place)] = n
                n += 1
    return out


def _crossings(
    rule: _Rule,
    cos: Sequence[tuple[int, int]],
    chains: _Chains,
    votes: Mapping[tuple[Any, ...], Vote],
    relation: Callable[[int], int],
) -> list[CorridorCrossing]:
    entries = rule.entries
    out: list[CorridorCrossing] = []

    def crossing(
        k: int, corner: LegEnd, why: CorridorWhy, corners: Iterable[LegEnd] = ()
    ) -> CorridorCrossing:
        a, b = entries[cos[k][0]], entries[cos[k][1]]
        return CorridorCrossing(
            a.key, (a.line, b.line), corner, frozenset({corner, *corners}), why=why
        )

    def first(found: Iterable[tuple[int, LegEnd]]) -> tuple[int, LegEnd] | None:
        """Of co-occurrences with a corner each, the first declared corner's."""
        return min(
            found,
            key=lambda at: (rule.declared[at[1].edge], at[1].leg, not at[1].at_start),
            default=None,
        )

    for vote in votes.values():
        if vote.counts and relation(vote.co) not in (0, vote.relation):
            unmet = (VoteRead(vote.kind, False, vote.end),)
            why = CorridorWhy(CorridorRule.UNMET_VOTE, votes=unmet)
            out.append(crossing(vote.co, vote.end, why, vote.ends))
    links: dict[tuple[int, int], list[tuple[int, LegEnd]]] = defaultdict(list)
    for k1, k2, corner in chains.links:
        links[(min(k1, k2), max(k1, k2))].append((k1, corner))
    for (k1, k2), found in links.items():
        r1, r2 = relation(k1), relation(k2)
        if r1 and r2 and r1 != r2 and (at := first(found)) is not None:
            far = entries[cos[k2 if at[0] == k1 else k1][0]].key
            out.append(
                crossing(*at, CorridorWhy(CorridorRule.LINK_FLIP, (key_name(far),)))
            )
    for parts in lane_splits(cos, chains):
        signs = [{relation(k) for k in part} - {0} for part in parts]
        at = first(
            end
            for i, j in permutations(range(len(parts)), 2)
            if signs[i] | signs[j] == {1, -1} and not signs[i] & signs[j]
            for end in _shared_ends(entries, cos, parts[i], parts[j])
        )
        if at is not None:
            node = at[1].edge[0] if at[1].at_start else at[1].edge[1]
            out.append(crossing(*at, CorridorWhy(CorridorRule.LANES_PART, (node,))))
    return out


def lane_splits(
    cos: Sequence[tuple[int, int]], chains: _Chains
) -> list[list[list[int]]]:
    """Per chain of two or more link-joined parts, its parts."""
    sets = _UnionFind(len(cos))
    for k1, k2, _corner in chains.links:
        sets.union(k1, k2)
    by_chain: dict[int, dict[int, list[int]]] = defaultdict(lambda: defaultdict(list))
    for k in range(len(cos)):
        by_chain[chains.root[k]][sets.find(k)].append(k)
    return [list(parts.values()) for parts in by_chain.values() if len(parts) > 1]


def _shared_ends(
    entries: Sequence[Entry],
    cos: Sequence[tuple[int, int]],
    p: Sequence[int],
    q: Sequence[int],
) -> Iterator[tuple[int, LegEnd]]:
    """Where the lanes of two parts of one chain part or join: on one side
    of the pair, distinct connections of one line leaving or reaching one
    node.  Each as the co-occurrence of *p* and its leg's end there."""
    for side in (0, 1):
        for k in p:
            e = entries[cos[k][side]]
            for m in q:
                f = entries[cos[m][side]]
                if e.edge != f.edge and e.edge[0] == f.edge[0]:
                    yield k, e.end_ref(True)
                elif e.edge != f.edge and e.edge[1] == f.edge[1]:
                    yield k, e.end_ref(False)


def decide_orders(
    entries: Sequence[Entry],
    priority: Mapping[str, int],
    rank_of: Callable[[EdgeKey], int],
    turn_together: TurnTogether,
    junctions: AbstractSet[str] = frozenset(),
    boxes: Mapping[str, Box] = MappingProxyType({}),
    hangs: Mapping[str, str] = MappingProxyType({}),
    on_crossed_straight: OnCrossedStraight = lambda a, ea, b, eb: False,
    split: Split = lambda legs: [legs],
    rigid: Callable[[Mapping[Item, Sequence[Entry]]], Rigid] = lambda lanes: Rigid(),
    bands: Mapping[str, tuple[int, int, int, int]] = MappingProxyType({}),
) -> CorridorOrders:
    """The corridor orders of *entries* under the rule.

    **Positions along a strip.**  A gap ``g`` (between bands ``g - 1`` and
    ``g``) has rank ``2g``, band ``i`` rank ``2i + 1``.  An end in a band
    carries the placed coordinate of the node it stands at or turns one corner
    from, or the mate rank of the packed gap it turns in.  Two ends of one rank
    compare by coordinate (or mate rank); a coordinate against a mate rank is
    undecidable, and an undecidable comparison casts no vote.  Level is equal.

    **The rule**, per strip, in the terms of
    :mod:`~nf_metro.layout.corridor_rules`: items
    (:attr:`~CorridorRule.ITEMS`) and their co-occurrences form chains
    (:attr:`~CorridorRule.CHAINS`); votes, one per :class:`VoteKind` member,
    are cast at unlinked ends, each one crossing if violated, save that a
    turn lying on a straight of its own line that the other line crosses in
    either order costs none (:func:`on_crossed_straight_of`); :data:`TIERS`
    decides each chain's relation; each channel's lanes are one weighted
    merge (:meth:`_Rule.orders`); and each two-way strip's low side is one
    decision per set of strips a straight run threads
    (:meth:`_Rule._low_travel`).  Every item, low side and crossing names
    the member that decided it.
    """
    rule = _Rule(
        entries,
        priority,
        rank_of,
        turn_together,
        junctions,
        hangs,
        on_crossed_straight,
        split,
    )
    item = rule.items()
    cos = rule.cooccurrences(item)
    chains = rule.chains(cos, item)
    votes = rule.votes(cos, chains.linked, item)
    decision, margin, chain_why = rule.decide(chains.root, votes)
    rels, chain_of = rule.relations(cos, item, chains.root, decision, margin)
    cycles: list[CorridorCrossing] = []
    key_items: dict[CorridorKey, set[Item]] = defaultdict(set)
    for it in item:
        key_items[it[0]].add(it)
    strips_of: dict[tuple[EdgeKey, int], set[Strip]] = defaultdict(set)
    item_entries: dict[Item, list[Entry]] = defaultdict(list)
    for i, e in enumerate(entries):
        strips_of[(e.edge, e.run)].add(e.strip)
        item_entries[item[i]].append(e)

    def stretch(e: Entry) -> Interval:
        return reduce(
            _cap, (strip_interval(strip, boxes) for strip in strips_of[(e.edge, e.run)])
        )

    def grid_stretch(e: Entry) -> GridInterval | None:
        found = [
            grid_strip_interval(strip, boxes, bands)
            for strip in strips_of[(e.edge, e.run)]
        ]
        if any(f is None for f in found):
            return None
        return reduce(_grid_cap, found)  # type: ignore[arg-type]

    def is_beside(x: int, y: int) -> bool:
        a, b = grid_stretch(entries[x]), grid_stretch(entries[y])
        if a is None or b is None:
            return _overlaps(stretch(entries[x]), stretch(entries[y]))
        return _grid_overlaps(a, b)

    beside = {(item[x], item[y]) for x, y in cos if is_beside(x, y)}

    def cycle(left: AbstractSet[Item]) -> None:
        lines = tuple(sorted({it[1] for it in left}))
        why = CorridorWhy(CorridorRule.CYCLE, lines)
        key = min(left, key=rule.cycle_key)[0]
        cycles.append(CorridorCrossing(key, lines, None, why=why))

    orders, low, whys, low_why = rule.orders(
        key_items,
        rels,
        cycle,
        beside,
        rigid(item_entries),
        chain_of,
        chain_why,
    )
    place = {it: n for key in orders for n, it in enumerate(orders[key])}
    ranks = screen_ranks(orders, low)

    def relation(k: int) -> int:
        a, b = item[cos[k][0]], item[cos[k][1]]
        d = ranks[(a[0], place[a])] - ranks[(b[0], place[b])]
        return _cmp(d, 0) * travel_right(a[0])

    members: dict[Item, list[CorridorEntry]] = defaultdict(list)
    for i, e in enumerate(entries):
        members[item[i]].append(CorridorEntry(e.edge, e.leg, e.span))
    return CorridorOrders(
        MappingProxyType(
            {
                key: tuple(
                    CorridorItem(it[1], tuple(members[it]), why=whys[it]) for it in seq
                )
                for key, seq in orders.items()
            }
        ),
        MappingProxyType(low),
        tuple(_crossings(rule, cos, chains, votes, relation) + cycles),
        low_why=MappingProxyType(low_why),
    )


def turn_together_of(
    node_orders: Mapping[str, Mapping[str, int]],
    straight_on: Mapping[str, frozenset[str]] = MappingProxyType({}),
) -> TurnTogether:
    """The relation of two lines turning together at one node, their order
    there, and whether it counts.  It does not where the line on the inside
    of the turn also runs straight on from the node: the outer line crosses
    that straight whichever side of it the inner line's turn leaves by, so
    the order only says which keeps the crossing off the fork's corner."""

    def turn_together(a: Entry, ea: End, b: Entry, eb: End) -> tuple[int, bool]:
        assert ea.node is not None
        order = node_orders.get(ea.node)
        if order is None or a.line not in order or b.line not in order:
            return 0, True
        rel = _cmp(order[a.line], order[b.line])
        inner = a if rel == ea.side * travel_right(a.key) else b
        return rel, inner.line not in straight_on.get(ea.node, ())

    return turn_together


def on_crossed_straight_of(
    node_orders: Mapping[str, Mapping[str, int]],
    straights: AbstractSet[tuple[str, str, str]],
) -> OnCrossedStraight:
    """Whether a line's turn at one end of a strip lies on a straight the
    line it meets there crosses in either order: line *a* turns at *ea*, at a
    node the straight of another of its connections (one run, in
    *straights*) joins to the node line *b* turns at level with it, from the
    opposite side, at *eb*; and *b* stands on the outside of its turn there,
    so its run crosses that straight.  The crossing the two turns would
    make lies on the straight, where *b* crosses *a*'s line already."""

    def on_crossed_straight(a: Entry, ea: End, b: Entry, eb: End) -> bool:
        if ea.node is None or eb.node is None or not ea.side or ea.side != -eb.side:
            return False
        a_starts = ea is a.run_start
        if a_starts == (eb is b.run_start):
            return False
        straight = (ea.node, eb.node) if a_starts else (eb.node, ea.node)
        order = node_orders.get(eb.node)
        if (
            (*straight, a.line) not in straights
            or order is None
            or a.line not in order
            or b.line not in order
        ):
            return False
        inner = eb.side * travel_right(b.key)
        return _cmp(order[b.line], order[a.line]) == -inner

    return on_crossed_straight


def straights(inputs: OrderInputs) -> frozenset[tuple[str, str, str]]:
    """Every connection of one run: source node, target node and line."""
    return frozenset(e.edge for e, runs in inputs.runs if len(runs) == 1)


def straight_on(inputs: OrderInputs) -> dict[str, frozenset[str]]:
    """Per fork junction, the lines with a connection of one run: straight
    on from it to the facing port."""
    out: dict[str, set[str]] = defaultdict(set)
    for e, runs in inputs.runs:
        if len(runs) == 1 and e.edge[0] in inputs.junctions:
            out[e.edge[0]].add(e.edge[2])
    return {node: frozenset(lines) for node, lines in out.items()}


def orders_of(inputs: OrderInputs) -> CorridorOrders:
    """The corridor orders *inputs* state."""
    seating = _Seating(inputs, None, inputs.pitch, inputs.radius)
    return decide_orders(
        seating.entries,
        inputs.priority,
        inputs.source_rank.__getitem__,
        turn_together_of(inputs.node_orders, straight_on(inputs)),
        inputs.junctions,
        inputs.boxes,
        inputs.hangs,
        on_crossed_straight_of(inputs.node_orders, straights(inputs)),
        seating.split,
        seating.rigid,
        inputs.bands,
    )


# ---------------------------------------------------------------------------
# Seats
# ---------------------------------------------------------------------------


def _meets(a: Interval, b: Interval) -> bool:
    return max(a[0], b[0]) <= min(a[1], b[1]) + SAME_COORD_TOLERANCE


GridEdge = tuple[float, float]
"""A box edge in grid order: its band, then its placed coordinate."""
GridInterval = tuple[GridEdge, GridEdge]


def grid_strip_interval(
    strip: Strip,
    boxes: Mapping[str, Box],
    bands: Mapping[str, tuple[int, int, int, int]],
) -> GridInterval | None:
    """:func:`strip_interval` in grid order: each boundary box's edge is read
    in its band first, so a box reaching past its band's gap still bounds
    the strip from its own band.  ``None`` when a boundary box has no grid
    cell."""
    axis, low, high = strip
    near, far = (0, 2) if axis == "x" else (1, 3)

    def band(sid: str, end: int) -> float:
        cell = bands.get(sid.removesuffix(header_box_id("")))
        return math.nan if cell is None else cell[end]

    lows = [(band(s, far), boxes[s][far]) for s in low if s in boxes]
    highs = [(band(s, near), boxes[s][near]) for s in high if s in boxes]
    if any(math.isnan(b) for b, _ in lows + highs):
        return None
    return (
        max(lows, default=(-math.inf, -math.inf)),
        min(highs, default=(math.inf, math.inf)),
    )


def _grid_cap(a: GridInterval, b: GridInterval) -> GridInterval:
    return max(a[0], b[0]), min(a[1], b[1])


def _grid_overlaps(a: GridInterval, b: GridInterval) -> bool:
    """:func:`_overlaps` in grid order: two stretches whose shared part runs
    from one band into another share a length; within one band, pixels
    decide."""
    lo, hi = _grid_cap(a, b)
    if lo[0] != hi[0]:
        return hi > lo
    if hi[1] - lo[1] > SAME_COORD_TOLERANCE:
        return True

    def holds(s: GridInterval) -> bool:
        return (s[0][0] < lo[0] or s[0][1] + SAME_COORD_TOLERANCE < lo[1]) and (
            hi[0] < s[1][0] or hi[1] < s[1][1] - SAME_COORD_TOLERANCE
        )

    return hi[1] >= lo[1] - SAME_COORD_TOLERANCE and any(holds(s) for s in (a, b))


def _overlaps(a: Interval, b: Interval) -> bool:
    """Whether two stretches share more than an end of each: a length, or
    a point inside one of them."""
    lo, hi = _cap(a, b)
    if hi - lo > SAME_COORD_TOLERANCE:
        return True
    return hi >= lo - SAME_COORD_TOLERANCE and any(
        s[0] + SAME_COORD_TOLERANCE < lo and hi < s[1] - SAME_COORD_TOLERANCE
        for s in (a, b)
    )


def _same(a: Interval, b: Interval) -> bool:
    return all(
        x == y or abs(x - y) <= SAME_COORD_TOLERANCE for x, y in zip(a, b, strict=True)
    )


def _cap(a: Interval, b: Interval) -> Interval:
    return max(a[0], b[0]), min(a[1], b[1])


def _placed(span: Interval) -> Interval:
    """Where *span* lies on its strip, whether or not it holds room."""
    return min(span), max(span)


LaneRef: TypeAlias = "tuple[EdgeKey, int]"
"""A corridor leg: its connection and its index among the connection's legs."""


@dataclass(frozen=True)
class SeatLane:
    """One lane of a channel: one line's legs that hold one lateral across
    the channel's keys, with the strips and the pinned end that bound it
    and its index in its block."""

    line: str
    legs: tuple[LaneRef, ...]
    strips: frozenset[Strip]
    pin: str | None
    index: int
    cuts: tuple[tuple[str, int, float], ...] = ()
    rides: tuple[tuple[str, int, float], ...] = ()
    """The box edges its rides along a merge trunk end short of, as cuts: a
    margin (:func:`margin_interval`)."""
    bare: frozenset[str] = frozenset()
    """The boxes whose header the lane's runs pass clear of
    (:func:`headers_passed_clear`)."""
    own_sides: frozenset[tuple[str, int]] = frozenset()
    """The boxes every connection of the lane turns into or out of through a
    port cut on the edge the lane faces, each with the side of that edge the
    cut keeps the lane on (:meth:`_Seating.port_sides`)."""
    after: CorridorWhy | None = field(default=None, compare=False)
    """What put it after the lane before it in its channel's order; ``None``
    for a channel's first lane."""
    why: CorridorWhy | None = field(default=None, compare=False)
    """What set its index."""


@dataclass(frozen=True)
class SeatBlock:
    """Lanes of one channel and travel laid at one pitch.

    ``right`` is the screen sign of the block's travel-right side; ``hug`` the
    screen side of the boxes its runs round where every run is a loop, else
    0."""

    lanes: tuple[SeatLane, ...]
    right: int
    hug: int
    side: int = 0
    """The side the stage read the block lying against (0: it centres)."""
    seat: CorridorWhy | None = field(default=None, compare=False)
    """What set its side."""

    @property
    def width_steps(self) -> int:
        return max(lane.index for lane in self.lanes)

    def offset_steps(self, lane: SeatLane) -> int:
        """*lane*'s place, in pitches, up from the block's low edge."""
        return lane.index if self.right > 0 else self.width_steps - lane.index


@dataclass(frozen=True)
class SeatGroup:
    """Blocks linked through shared stretches of strips, listed so that every
    spacing runs from an earlier block to a later one.

    ``spacings`` holds ``(low, high, gap)``: block ``high`` lies at least
    ``gap`` above block ``low``."""

    blocks: tuple[SeatBlock, ...]
    spacings: tuple[tuple[int, int, float], ...]
    seated: tuple[tuple[int, int], ...] = ()
    """Pairs of blocks whose order the stage took from their own seats."""
    joins: tuple[tuple[int, int, float, tuple[tuple[PinLane, PinLane], ...]], ...] = ()
    """``(low, high, length, offsets)``: blocks one pitch apart by
    :attr:`~CorridorRule.JOINED_BUNDLE`, wherever each of the *offsets* (the
    lanes a run leaves and reaches) is at least *length* long."""
    order_why: tuple[CorridorWhy, ...] = field(default=(), compare=False)
    """What put each block after the block before it."""
    spacing_why: tuple[CorridorWhy, ...] = field(default=(), compare=False)
    """What set each of ``spacings``, in its order."""

    def spacings_at(
        self, lanes: Mapping[PinLane, float], pitch: float
    ) -> Iterator[tuple[int, int, float]]:
        """The spacings owed against the placed *lanes*: one *pitch* between
        the blocks of a join whose offsets are long enough."""
        joined = {
            (low, high)
            for low, high, length, offsets in self.joins
            if all(
                abs(lanes[a] - lanes[b]) >= length - SAME_COORD_TOLERANCE
                for a, b in offsets
            )
        }
        for low, high, gap in self.spacings:
            yield (low, high, pitch if (low, high) in joined else gap)


@dataclass(frozen=True)
class CorridorSeats:
    """Where every corridor leg sits across its strip: the lanes, blocks and
    groups decided at the corridor stage, placed against the boxes."""

    groups: tuple[SeatGroup, ...]
    pitch: float
    radius: float
    clearance: float
    """Where a block hugs boxes, its distance from them."""

    def __post_init__(self) -> None:
        for group in self.groups:
            if (
                len(group.order_why) != len(group.blocks) - 1
                or len(group.spacing_why) != len(group.spacings)
                or any(block.seat is None for block in group.blocks)
                or any(lane.why is None for b in group.blocks for lane in b.lanes)
            ):
                raise PlanMisuseError("a corridor seat names no deciding rule")

    def seats(
        self,
        boxes: Mapping[str, Box],
        lanes: Mapping[PinLane, float],
    ) -> dict[LaneRef, float]:
        """Every corridor leg's lateral coordinate against the placed *boxes*
        and the placed *lanes* of the nodes lanes are pinned to."""
        out: dict[LaneRef, float] = {}
        for group in self.groups:
            for lane, at in place_group(
                group, boxes, lanes, self.pitch, self.clearance
            ):
                out.update(dict.fromkeys(lane.legs, at))
        return out

    def pinned_legs(self) -> frozenset[LaneRef]:
        """The legs the placed ports fix: every lane of a group holding a
        pinned lane sits at the pin plus whole pitches and block gaps."""
        return frozenset(
            ref
            for group in self.groups
            if any(lane.pin is not None for b in group.blocks for lane in b.lanes)
            for block in group.blocks
            for lane in block.lanes
            for ref in lane.legs
        )

    def lanes(self) -> Iterator[tuple[SeatBlock, SeatLane]]:
        for group in self.groups:
            for block in group.blocks:
                for lane in block.lanes:
                    yield block, lane


class SeatError(PlanError):
    """The record states a seat no placement can hold."""

    default_plan = "corridor order"


class SeatFault(NamedTuple):
    """One way placed seats break what was decided: the ids it is about and
    what breaks."""

    subject: tuple[str, ...]
    text: str


def block_name(block: SeatBlock) -> str:
    """*block* as a why reads it: its lanes' lines in lane order."""
    return "+".join(lane.line for lane in block.lanes)


def _lines_of(*blocks: SeatBlock) -> tuple[str, ...]:
    """The lines holding a lane in any of *blocks*, sorted."""
    return tuple(sorted({lane.line for block in blocks for lane in block.lanes}))


def pin_at(node: str, line: str, axis: str, lanes: Mapping[PinLane, float]) -> float:
    """Where *line* runs straight on from pin *node*, across a run of
    *axis*: its lane there."""
    lane = lanes.get((node, line, axis))
    if lane is None:
        raise SeatError(
            f"pin {node} states no {axis} lane for {line}",
            rule="pin lanes",
            subject=(node, line),
        )
    return lane


def without_headers(
    strip: Strip, boxes: Mapping[str, Box], bare: AbstractSet[str]
) -> Mapping[str, Box]:
    """*boxes* as *strip* reads them: where it is open on one side (the band
    past the boxes of its other side), each box whose header stands on the
    side facing the band ends at the room that header is owed there, its
    header box's outer edge, or at its own edge where it is in *bare*."""
    axis, low, high = strip
    if low and high:
        return boxes
    out = dict(boxes)
    for sid, side in (*((s, -1) for s in high), *((s, 1) for s in low)):
        header = header_of(boxes, sid)
        if sid not in boxes or header is None:
            continue
        if (header.axis, header.side) != (axis, side):
            continue
        edges = list(boxes[sid])
        edges[BOX_EDGES[axis][side > 0]] = header.edge if sid in bare else header.outer
        out[sid] = (edges[0], edges[1], edges[2], edges[3])
    return out


def headers_passed_clear(
    members: Sequence[Entry],
    boxes: Mapping[str, Box],
    coordinates: Mapping[str, tuple[float, float]],
    lanes: Mapping[PinLane, float],
) -> frozenset[str]:
    """The boxes a run past the outer side of the boxes (its corridor legs
    *members*) passes without coming within ``EDGE_TO_BUNDLE_CLEARANCE`` of
    the box of a header standing on that side: a run leaving or reaching a
    port on that side of a box passes the box only on the side of the port it
    travels, and the header owes it nothing there."""
    out: set[str] = set()
    for e in members:
        axis = e.key.axis
        if e.key.low and e.key.high:
            continue
        across = "x" if axis == "y" else "y"
        lateral, along = (1, 0) if axis == "y" else (0, 1)
        near, far = BOX_EDGES[across]
        faced = (*((s, -1) for s in e.key.high), *((s, 1) for s in e.key.low))
        for sid, side in faced:
            header = header_of(boxes, sid)
            if sid not in boxes or header is None:
                continue
            if (header.axis, header.side) != (axis, side):
                continue
            if header.empty:
                out.add(sid)
                continue
            lo, hi = boxes[sid][near], boxes[sid][far]
            start, stop = lo, hi
            for end, leaving in ((e.run_start, True), (e.run_end, False)):
                if end.node is None:
                    continue
                at = coordinates.get(end.node)
                if at is None:
                    continue
                if abs(at[lateral] - header.edge) > SAME_COORD_TOLERANCE:
                    continue
                port = lanes.get((end.node, e.line, across), at[along])
                if not start <= port <= stop:
                    continue
                if (e.travel > 0) == leaving:
                    lo = max(lo, port)
                else:
                    hi = min(hi, port)
            if (
                hi < header[near] - EDGE_TO_BUNDLE_CLEARANCE
                or lo > header[far] + EDGE_TO_BUNDLE_CLEARANCE
            ):
                out.add(sid)
    return frozenset(out)


def lane_interval(
    lane: SeatLane,
    boxes: Mapping[str, Box],
    lanes: Mapping[PinLane, float],
    axis: str,
    cut: bool = True,
) -> Interval:
    """The stretch *lane* may sit in: a pinned lane's pin, else what all its
    strips leave free, with *cut* less what its port cuts take."""
    if lane.pin is not None:
        at = pin_at(lane.pin, lane.line, axis, lanes)
        return at, at
    return cut_interval(
        _strips_interval(lane.strips, boxes, lane.bare),
        lane.cuts if cut else (),
        lane.line,
        axis,
        boxes,
        lanes,
    )


def _strips_interval(
    strips: Iterable[Strip], boxes: Mapping[str, Box], bare: AbstractSet[str]
) -> Interval:
    """What every one of *strips* leaves free, each reading *boxes* as
    :func:`without_headers` gives them."""
    lo, hi = -math.inf, math.inf
    for strip in strips:
        lo, hi = _cap(
            (lo, hi), strip_interval(strip, without_headers(strip, boxes, bare))
        )
    return lo, hi


def cut_interval(
    stretch: Interval,
    cuts: Iterable[tuple[str, int, float]],
    line: str,
    axis: str,
    boxes: Mapping[str, Box],
    lanes: Mapping[PinLane, float],
) -> Interval:
    """*stretch* less each of *cuts*: ``(reference, side, runway)`` keeps the
    lane *runway* to *side* of its reference, which is *line*'s lane at a pin
    node, a node's own coordinate (``node@``), or the near (``box<``) or far
    (``box>``) edge of a placed box.  A reference the placement does not hold
    cuts nothing."""
    lo, hi = stretch
    near, far = (0, 2) if axis == "x" else (1, 3)
    for ref, side, runway in cuts:
        if ref[-1] in "<>":
            box = boxes.get(ref[:-1])
            at = None if box is None else box[near if ref[-1] == "<" else far]
        elif ref[-1] == "@":
            at = lanes.get((ref[:-1], "@", axis))
        else:
            at = lanes.get((ref, line, axis))
        if at is None:
            continue
        if side > 0:
            lo = max(lo, at + runway)
        else:
            hi = min(hi, at - runway)
    return lo, hi


def margin_interval(
    lane: SeatLane,
    boxes: Mapping[str, Box],
    lanes: Mapping[PinLane, float],
    axis: str,
    clearance: float,
    cut: bool = True,
    spare: AbstractSet[tuple[str, int]] = frozenset(),
) -> Interval:
    """The stretch *lane* keeps its edge margins in.  Between two bands whose
    boxes' headers stand across its axis it is the band its gap's reservation
    allots it: *clearance* off the boxes either side, and
    ``SECTION_HEADER_PROTRUSION`` more off the own edge of each box whose
    header faces the gap, whatever height their titles wrap to.  Elsewhere it
    is *clearance* inside the free stretch, the gap its axis keeps off a box
    (:func:`hug_clearance`).  With *cut*, its rides end short of their boxes
    either way, and it keeps *clearance* off each box edge its walls put it
    past.  It keeps no margin off a box on a side in *spare*, given as
    ``(box, side)`` with the side of the box the lane stands on."""
    near, far = BOX_EDGES[axis]

    def margin(sid: str, side: int) -> float:
        return 0.0 if (sid, side) in spare else clearance

    lo, hi = -math.inf, math.inf
    for strip in lane.strips:
        seen = without_headers(strip, boxes, lane.bare)
        _axis, low, high = strip
        lo = max([lo, *(seen[s][far] + margin(s, 1) for s in low if s in seen)])
        hi = min([hi, *(seen[s][near] - margin(s, -1) for s in high if s in seen)])

    def bound(sid: str, side: int) -> float:
        """Where the room of *sid* ends on its *side* facing the gap."""
        header = header_of(boxes, sid)
        if header is not None and (header.axis, header.side) == (axis, side):
            return header.edge + side * SECTION_HEADER_PROTRUSION
        return boxes[sid][far if side > 0 else near]

    before = [s for _, low, _ in lane.strips for s in low]
    after = [s for _, _, high in lane.strips for s in high]
    headed = any(
        (header := header_of(boxes, s)) is not None and header.axis == axis
        for s in (*before, *after)
    )
    if before and after and headed:
        lo = max(bound(s, 1) + margin(s, 1) for s in before)
        hi = min(bound(s, -1) - margin(s, -1) for s in after)
    if not cut:
        return lo, hi
    beside = [
        (ref, side, runway + margin(ref[:-1], side))
        for ref, side, runway in lane.cuts
        if ref[-1] in "<>"
    ]
    return cut_interval((lo, hi), (*lane.rides, *beside), lane.line, axis, boxes, lanes)


@dataclass(frozen=True)
class GroupLimits:
    """What one placement leaves each block of a group, as the coordinate of
    the block's first lane: its pin, its walls and port cuts, its edge
    margins, and the distance owed to the blocks below and above it, each as
    ``(block, distance)`` between the two blocks' first lanes."""

    below: Sequence[Sequence[tuple[int, float]]]
    above: Sequence[Sequence[tuple[int, float]]]
    pins: Sequence[float | None]
    wall_lo: Sequence[float]
    wall_hi: Sequence[float]
    edge_lo: Sequence[float]
    edge_hi: Sequence[float]
    foreign_lo: Sequence[float]
    foreign_hi: Sequence[float]
    """The edge margins less those a block's lanes owe a box they turn into
    through a port cut (:attr:`SeatLane.own_sides`)."""

    def laid_low(self, least: Sequence[float]) -> list[float]:
        """The lowest layout with every block at or above *least*."""
        out: list[float] = []
        for u, pin in enumerate(self.pins):
            out.append(
                pin
                if pin is not None
                else max([least[u], *(out[v] + step for v, step in self.below[u])])
            )
        return out

    def laid_high(self, most: Sequence[float]) -> list[float]:
        """The highest layout with every block at or below *most*."""
        out = [0.0] * len(self.pins)
        for u in range(len(self.pins) - 1, -1, -1):
            pin = self.pins[u]
            out[u] = (
                pin
                if pin is not None
                else min([most[u], *(out[v] - step for v, step in self.above[u])])
            )
        return out

    def band(
        self, lows: Sequence[float], highs: Sequence[float]
    ) -> tuple[list[float], list[float]] | None:
        """The lowest and highest layouts between *lows* and *highs*, or
        ``None`` where no layout stands between them."""
        least, most = self.laid_low(lows), self.laid_high(highs)
        if any(
            lo > hi + SAME_COORD_TOLERANCE for lo, hi in zip(least, most, strict=True)
        ):
            return None
        return least, [max(lo, hi) for lo, hi in zip(least, most, strict=True)]

    def inner(self) -> tuple[list[float], list[float]]:
        """The band of margins within walls.  A block whose own stretch is
        narrower than its two margins keeps the same margin on both sides,
        except that it moves from there toward the margin off a box it does
        not turn into through a port cut, giving way on the margin off one it
        does, as far as its walls let it: no nearer that box than the cut's
        runway."""
        lows, highs = [], []
        for u in range(len(self.pins)):
            lo, hi = self.edge_lo[u], self.edge_hi[u]
            if lo > hi:
                even = lo = hi = (lo + hi) / 2
                least, most = self.foreign_lo[u], self.foreign_hi[u]
                if least <= most:
                    to = max(least, min(even, most))
                    floor = min(even, self.wall_lo[u])
                    ceiling = max(even, self.wall_hi[u])
                    lo = hi = max(floor, min(to, ceiling))
            lows.append(max(lo, self.wall_lo[u]))
            highs.append(min(hi, self.wall_hi[u]))
        return lows, highs

    def short(self, upper: GroupLimits) -> float:
        """How far the lowest layout over this placement's lower limits
        overruns the highest layout under *upper*'s upper limits, each
        margin taken whole."""
        lows = [max(a, b) for a, b in zip(self.edge_lo, self.wall_lo, strict=True)]
        highs = [min(a, b) for a, b in zip(upper.edge_hi, upper.wall_hi, strict=True)]
        low, high = self.laid_low(lows), upper.laid_high(highs)
        return max(
            max(lo, least) - min(hi, most)
            for lo, hi, least, most in zip(low, high, lows, highs, strict=True)
        )


def group_limits(
    group: SeatGroup,
    boxes: Mapping[str, Box],
    lanes: Mapping[PinLane, float],
    pitch: float,
    clearance: float,
) -> GroupLimits:
    """The limits the placed *boxes* and *lanes* leave each block of
    *group*."""
    axis = group_axis(group)
    clearance = hug_clearance(axis, clearance)
    m = len(group.blocks)
    widths = [block.width_steps * pitch for block in group.blocks]
    below: list[list[tuple[int, float]]] = [[] for _ in range(m)]
    above: list[list[tuple[int, float]]] = [[] for _ in range(m)]
    for low, high, gap in group.spacings_at(lanes, pitch):
        if low >= high:
            raise SeatError(
                "a spacing runs against the order of its group",
                rule="spacings",
                subject=_lines_of(*group.blocks),
            )
        below[high].append((low, widths[low] + gap))
        above[low].append((high, widths[low] + gap))

    pins: list[float | None] = [None] * m
    wall_lo = [-math.inf] * m
    wall_hi = [math.inf] * m
    edge_lo = [-math.inf] * m
    edge_hi = [math.inf] * m
    foreign_lo = [-math.inf] * m
    foreign_hi = [math.inf] * m
    for u, block in enumerate(group.blocks):
        for lane in block.lanes:
            off = block.offset_steps(lane) * pitch
            if lane.pin is not None:
                if pins[u] is None:
                    pins[u] = pin_at(lane.pin, lane.line, axis, lanes) - off
                a, b = margin_interval(lane, boxes, lanes, axis, clearance, False)
                edge_lo[u] = max(edge_lo[u], a - off)
                edge_hi[u] = min(edge_hi[u], b - off)
                foreign_lo[u] = max(foreign_lo[u], a - off)
                foreign_hi[u] = min(foreign_hi[u], b - off)
                continue
            a, b = margin_interval(lane, boxes, lanes, axis, clearance)
            edge_lo[u] = max(edge_lo[u], a - off)
            edge_hi[u] = min(edge_hi[u], b - off)
            a, b = margin_interval(
                lane, boxes, lanes, axis, clearance, spare=lane.own_sides
            )
            foreign_lo[u] = max(foreign_lo[u], a - off)
            foreign_hi[u] = min(foreign_hi[u], b - off)
            a, b = lane_interval(lane, boxes, lanes, axis, True)
            wall_lo[u] = max(wall_lo[u], a - off)
            wall_hi[u] = min(wall_hi[u], b - off)
    return GroupLimits(
        below, above, pins, wall_lo, wall_hi, edge_lo, edge_hi, foreign_lo, foreign_hi
    )


def gap_need(
    seats: CorridorSeats,
    boxes: Mapping[str, Box],
    lanes: Mapping[PinLane, float],
    axis: str,
    after: Callable[[str], bool],
) -> float:
    """The width the gap before a row (``y``) or column (``x``) boundary is
    short of for the groups of *seats* on the placed *boxes* and *lanes*,
    every lane keeping both its margins whole.  *after* tells whether a box
    or a pin node stands past the boundary, where a widening of the gap
    carries it.

    A widening parts what stands before the boundary from what stands past
    it and nothing else, so the gap owes a group the overrun of its lowest
    layout over the lower limits standing before the boundary against its
    highest layout under the upper limits standing past it: the limits of
    the placement with the other side taken infinitely far off."""
    near, far = (0, 2) if axis == "x" else (1, 3)

    def side(keep_after: bool, off: float) -> SeatInputs:
        placed: dict[str, Box] = {}
        for key, box in boxes.items():
            placed[key] = (
                box
                if after(key) == keep_after
                else box_across(box, near, far, off, off)
            )
        return SeatInputs(
            placed,
            {
                pin: off if pin[2] == axis and after(pin[0]) != keep_after else at
                for pin, at in lanes.items()
            },
        )

    groups = [group for group in seats.groups if group_axis(group) == axis]
    if not groups:
        return 0.0
    args = (seats.pitch, seats.clearance)
    before, past = side(False, -math.inf), side(True, math.inf)
    need = 0.0
    for group in groups:
        lower = group_limits(group, before.boxes, before.lanes, *args)
        upper = group_limits(group, past.boxes, past.lanes, *args)
        need = max(need, lower.short(upper))
    return need


def place_group(
    group: SeatGroup,
    boxes: Mapping[str, Box],
    lanes: Mapping[PinLane, float],
    pitch: float,
    clearance: float,
) -> list[tuple[SeatLane, float]]:
    """Each lane of *group* with its coordinate.

    Guarantees: every pin is kept, two blocks stand at least their spacing
    apart, and every lane keeps its edge margins (:func:`margin_interval`)
    inside its walls and port cuts.  The corridor stage widens each gap by
    what its groups are short of (:func:`gap_need`) before anything is
    placed, so such a layout exists; a group that has none raises.

    How: an unpinned block has a seat, *clearance* off the side it lies
    against (:func:`block_side`) or the centre of its stretch.  The group is
    laid twice, as low as its spacings let it with every block at or above
    its seat and as high with every block at or below it, and each block
    takes the middle of its two places: a block neither lay moved stands at
    its seat, and two blocks whose seats are closer than their spacing each
    give half of what is missing.  The two lays read seats and spacings
    only, not the margins, so that middle can stand outside its walls.  The
    last step is what enforces the margins: each block is held between
    its places in the lowest and the highest layout the guarantees allow,
    and where the widened gap leaves one legal layout, that layout is the
    group's placement."""
    axis = group_axis(group)
    limits = group_limits(group, boxes, lanes, pitch, clearance)
    held = limits.band(*limits.inner())
    if held is None:
        lines = _lines_of(*group.blocks)
        raise SeatError(
            f"the group of {list(lines)} cannot keep its margins and its spacings",
            rule="margins",
            subject=lines,
        )
    hug = hug_clearance(axis, clearance)
    m = len(group.blocks)
    floor = [-math.inf] * m
    ceiling = [math.inf] * m
    sides: list[int | None] = [None] * m
    for u, block in enumerate(group.blocks):
        if limits.pins[u] is not None:
            continue
        lo, hi = reduce(
            _cap, (lane_interval(x, boxes, lanes, axis, False) for x in block.lanes)
        )
        width = block.width_steps * pitch
        sides[u] = block_side(block, (lo, hi))
        if sides[u] == -1:
            floor[u] = lo + hug
        elif sides[u] == 1:
            ceiling[u] = hi - hug - width
        else:
            floor[u] = (lo + hi) / 2
            ceiling[u] = (lo + hi) / 2 - width
    for ul in range(m):
        for uh, _step in limits.above[ul]:
            if sides[ul] == 1 and sides[uh] == -1:
                floor[ul] = ceiling[ul]
                ceiling[uh] = floor[uh]
    least, most = held
    low_laid, high_laid = limits.laid_low(floor), limits.laid_high(ceiling)
    up = limits.laid_low(
        [hi if math.isinf(f) else f for f, hi in zip(floor, high_laid, strict=True)]
    )
    down = limits.laid_high(
        [lo if math.isinf(c) else c for c, lo in zip(ceiling, low_laid, strict=True)]
    )
    starts = [
        max(lo, min((a + b) / 2, hi))
        for a, b, lo, hi in zip(up, down, least, most, strict=True)
    ]
    return [
        (lane, starts[u] + block.offset_steps(lane) * pitch)
        for u, block in enumerate(group.blocks)
        for lane in block.lanes
    ]


def block_side(block: SeatBlock, stretch: Interval) -> int:
    """The side an unpinned *block* lies against in its own *stretch*
    (:func:`block_seat`)."""
    return block_seat(block, stretch)[0]


def block_seat(block: SeatBlock, stretch: Interval) -> tuple[int, CorridorWhy]:
    """The side an unpinned *block* lies against in its own *stretch*, by
    :attr:`~CorridorRule.AGAINST`, :attr:`~CorridorRule.HUG` or
    :attr:`~CorridorRule.CENTRE`."""
    lo, hi = stretch

    def bounds(side: int) -> tuple[str, ...]:
        at = 1 if side < 0 else 2
        found = {s for lane in block.lanes for strip in lane.strips for s in strip[at]}
        return ("low" if side < 0 else "high", *sorted(found))

    if math.isinf(lo) and math.isinf(hi):
        raise SeatError(
            "a block with no pin lies in a strip open on both sides",
            rule="block side",
            subject=_lines_of(block),
        )
    if math.isinf(hi):
        return -1, CorridorWhy(CorridorRule.AGAINST, bounds(-1))
    if math.isinf(lo):
        return 1, CorridorWhy(CorridorRule.AGAINST, bounds(1))
    if block.hug:
        return block.hug, CorridorWhy(CorridorRule.HUG, bounds(block.hug))
    return 0, CorridorWhy(CorridorRule.CENTRE, (*bounds(-1), *bounds(1)))


def group_axis(group: SeatGroup) -> str:
    return next(iter(group.blocks[0].lanes[0].strips))[0]


def block_intervals(
    group: SeatGroup, boxes: Mapping[str, Box], lanes: Mapping[PinLane, float]
) -> list[Interval]:
    """Each block of *group*'s stretch: what all its lanes leave free."""
    axis = group_axis(group)
    out = []
    for block in group.blocks:
        lo, hi = -math.inf, math.inf
        for lane in block.lanes:
            lo, hi = _cap((lo, hi), lane_interval(lane, boxes, lanes, axis, False))
        out.append((lo, hi))
    return out


def seat_faults(
    seats: CorridorSeats, boxes: Mapping[str, Box], lanes: Mapping[PinLane, float]
) -> list[SeatFault]:
    """Where the seats placed against *boxes* break what the stage decided:
    a block whose lanes leave no stretch (they do not belong in one
    block), a block lying against another side than the stage read, two
    blocks whose own seats stand the other way round than the order the
    stage took from them, a lane seated outside its usable stretch, or two
    blocks closer than their spacing."""
    out: list[SeatFault] = []
    for group in seats.groups:
        axis = group_axis(group)
        stretches = block_intervals(group, boxes, lanes)
        own: list[float | None] = []
        for block, (lo, hi) in zip(group.blocks, stretches, strict=True):
            half = block.width_steps * seats.pitch / 2
            own.append(
                None
                if math.isinf(lo) and math.isinf(hi)
                else lo
                if hi - lo <= SAME_COORD_TOLERANCE
                else lo + hug_clearance(axis, seats.clearance) + half
                if math.isinf(hi) or (not math.isinf(lo) and block.hug < 0)
                else hi - hug_clearance(axis, seats.clearance) - half
                if math.isinf(lo) or block.hug > 0
                else (lo + hi) / 2
            )
        for low, high in group.seated:
            a, b = own[low], own[high]
            if a is None or b is None or a > b + SAME_COORD_TOLERANCE:
                out.append(
                    SeatFault(
                        _lines_of(group.blocks[low], group.blocks[high]),
                        f"blocks {low} and {high} took their order from their own "
                        f"seats, which now stand at {a} and {b}",
                    )
                )
        for block, (lo, hi) in zip(group.blocks, stretches, strict=True):
            lines = _lines_of(block)
            names = list(lines)
            if lo > hi + SAME_COORD_TOLERANCE:
                out.append(
                    SeatFault(lines, f"block of {names} has no stretch: {(lo, hi)}")
                )
            if any(lane.pin is not None for lane in block.lanes):
                continue
            try:
                side = block_side(block, (lo, hi))
            except SeatError as ex:
                out.append(SeatFault(lines, f"block of {names}: {ex.message}"))
                continue
            if side != block.side:
                out.append(
                    SeatFault(
                        lines,
                        f"block of {names} lies against side {side}, not {block.side}",
                    )
                )
        try:
            placed = place_group(group, boxes, lanes, seats.pitch, seats.clearance)
        except SeatError as ex:
            out.append(SeatFault(ex.subject, ex.message))
            continue
        for lane, at in placed:
            lo, hi = lane_interval(lane, boxes, lanes, axis)
            if not lo - SAME_COORD_TOLERANCE <= at <= hi + SAME_COORD_TOLERANCE:
                out.append(
                    SeatFault(
                        (lane.line,),
                        f"lane of {lane.line} on {sorted(lane.strips)} seats at "
                        f"{at:.1f}, outside its usable stretch [{lo:.1f}, {hi:.1f}]",
                    )
                )
        start = {
            id(block): at - block.offset_steps(lane) * seats.pitch
            for block in group.blocks
            for lane, at in placed
            if lane is block.lanes[0]
        }
        for low, high, gap in group.spacings_at(lanes, seats.pitch):
            lower, upper = group.blocks[low], group.blocks[high]
            got = start[id(upper)] - start[id(lower)] - lower.width_steps * seats.pitch
            if got < gap - SAME_COORD_TOLERANCE:
                out.append(
                    SeatFault(
                        _lines_of(lower, upper),
                        f"blocks of {list(_lines_of(lower))} and "
                        f"{list(_lines_of(upper))} stand {got:.1f} "
                        f"apart, under their spacing {gap:.1f}",
                    )
                )
    return out


def hug_clearance(axis: str, clearance: float) -> float:
    """The gap a lane keeps off a box beside a strip of lateral *axis*:
    *clearance* for a horizontal run, the vertical corridor's own for one
    running down a side."""
    return clearance if axis == "y" else column_edge_clearance()


def _holds_anchor(
    running: Interval, span: Interval, clearance: float, after: int = 0, rests: int = 0
) -> bool:
    """Whether a lane whose usable stretch is *span* keeps its own anchor
    (centre of a closed stretch, or *clearance* off the flank it *rests*
    against or off the closed side of an open one) inside a block's *running*
    stretch.  A lane ordered on the block's *after* side (a screen sign) whose
    anchor lies short of the stretch on the other side holds it as well: the
    order has already taken it past its anchor."""
    lo, hi = span
    if math.isinf(lo) and math.isinf(hi):
        return True
    at = (
        hi - clearance
        if math.isinf(lo) or (rests > 0 and not math.isinf(hi))
        else lo + clearance
        if math.isinf(hi) or rests < 0
        else (lo + hi) / 2
    )
    if (after > 0 and at < running[0]) or (after < 0 and at > running[1]):
        return True
    return running[0] - SAME_COORD_TOLERANCE <= at <= running[1] + SAME_COORD_TOLERANCE


def _is_loop(e: Entry) -> int:
    """The side *e*'s run turns to at both ends, where it does, else 0."""
    side = e.run_start.side
    return side if side and side == e.run_end.side else 0


class _Stated:
    """The orders stated between blocks of one strip, each with what stated
    it first; a later statement of one order is listed in that why's
    ``over``."""

    def __init__(self, before: dict[int, set[int]]) -> None:
        self.before = before
        self.why: dict[tuple[int, int], CorridorWhy] = {}

    def state(self, low: int, high: int, why: CorridorWhy) -> None:
        self.before[low].add(high)
        first = self.why.setdefault((low, high), why)
        if first is not why:
            self.why[(low, high)] = replace(first, over=(*first.over, why.rule))


class _Seating:
    """The corridor stage's seat decisions over one map's entries."""

    def __init__(
        self,
        inputs: OrderInputs,
        orders: CorridorOrders | None,
        pitch: float,
        radius: float,
    ) -> None:
        self.inputs = inputs
        self.orders = orders or CorridorOrders({}, {}, ())
        self.pitch = pitch
        self.radius = radius
        self.entries = corridor_entries(inputs)
        self.by_leg = {(e.edge, e.leg): e for e in self.entries}
        self.by_ordinal = {(e.edge, e.ordinal): e for e in self.entries}
        self.declared: dict[EdgeKey, int] = {}
        for e in self.entries:
            self.declared.setdefault(e.edge, len(self.declared))
        self.folded = {
            e.edge: fold_jogs(e, runs, inputs.boxes, inputs.coordinates)
            for e, runs in inputs.runs
        }
        self.stop_lines: dict[tuple[str, str], set[str]] = defaultdict(set)
        for edge, runs in self.folded.items():
            if runs[-1].stop:
                port = inputs.hangs.get(edge[1], edge[1])
                self.stop_lines[(edge[0], port)].add(edge[2])
        self._free: dict[LaneRef, Interval] = {}
        self._interval: dict[LaneRef, Interval] = {}
        self.run_entries: dict[tuple[EdgeKey, int], list[Entry]] = defaultdict(list)
        for e in self.entries:
            self.run_entries[(e.edge, e.run)].append(e)
        self.run_strips = {
            run: frozenset(x.strip for x in members)
            for run, members in self.run_entries.items()
        }
        self.ends = {e.edge: (e.src, e.tgt) for e, _ in inputs.runs}
        self.run_bare = {
            run: headers_passed_clear(
                members, inputs.boxes, inputs.coordinates, inputs.lanes
            )
            for run, members in self.run_entries.items()
        }
        ranks = screen_ranks(self.orders.orders, self.orders.low_travel)
        self.screen_rank = {
            (c.edge, c.leg): ranks[(key, place)]
            for key, items in self.orders.orders.items()
            for place, item in enumerate(items)
            for c in item.entries
        }
        self.block_members: dict[int, list[Entry]] = {}
        self.block_place: dict[int, int] = {}
        self.lane_root: dict[LaneRef, int] = {}
        self.lane_members: Mapping[int, list[Entry]] = {}
        self.after: dict[int, CorridorWhy] = {}
        self.ordered_of: dict[int, list[int]] = {}
        self.stated: tuple[Sequence[Sequence[Entry]], Callable[[int, int], bool]] = (
            (),
            lambda _a, _b: False,
        )

    def pin(self, e: Entry) -> str | None:
        """The node *e*'s run is pinned to, where it leaves or reaches it
        straight on, or starts or ends at it, across a lane the node states:
        every leg of that run holds the pin's lateral, since the route's
        end stands on it."""
        runs = self.folded[e.edge]
        last = e.run == len(runs) - 1 and not runs[-1].stop
        at_node = {True: e.run == 0, False: last}
        for at_start, end in ((True, e.run_start), (False, e.run_end)):
            node = end.node
            if (
                (end.side == 0 or at_node[at_start])
                and node is not None
                and (node, e.line, e.key.axis) in self.inputs.lanes
            ):
                if at_start or not node.startswith(FORK_JUNCTION_PREFIX):
                    return node
        return None

    def rests(self, members: Sequence[Entry]) -> int:
        """The flank the runs of *members* all rest against
        (:func:`rest_side`), 0 where they do not agree on one."""
        sides = {self.folded[e.edge][e.run].rests for e in members}
        if len(sides) != 1:
            return 0
        return rest_side(
            next(iter(sides)), reduce(_cap, (self.free(e) for e in members))
        )

    def gap_of(self, members: Iterable[Entry]) -> int | None:
        """The gap the runs of *members* all stand in, if they state one."""
        found = {self.folded[e.edge][e.run].lateral for e in members}
        at = next(iter(found))
        return int(at[1]) if len(found) == 1 and at[0] == "gap" else None

    def lane_sets(self, lanes: Sequence[Sequence[Entry]]) -> _UnionFind:
        """*lanes* joined where one run passes from one to the next or a
        merge branch holds a sibling's lane (:meth:`lane_joins`): each set is
        one lane."""
        lane_of = {(e.edge, e.leg): n for n, lane in enumerate(lanes) for e in lane}
        sets = _UnionFind(len(lanes))
        for members in self.run_entries.values():
            for a, b in zip(members, members[1:], strict=False):
                sets.union(lane_of[(a.edge, a.leg)], lane_of[(b.edge, b.leg)])
        for a, b in self.lane_joins():
            sets.union(lane_of[(a.edge, a.leg)], lane_of[(b.edge, b.leg)])
        return sets

    def rigid(self, lanes: Mapping[Item, Sequence[Entry]]) -> Rigid:
        items = list(lanes)
        sets = self.lane_sets([lanes[it] for it in items])
        lane = {it: sets.find(n) for n, it in enumerate(items)}
        members: dict[int, list[Entry]] = defaultdict(list)
        for it in items:
            members[lane[it]].extend(lanes[it])
        span = {r: self.lane_span(es) for r, es in members.items()}
        by_line: dict[tuple[str, str], list[int]] = defaultdict(list)
        for root, es in members.items():
            by_line[(es[0].line, es[0].key.axis)].append(root)
        turned = {
            (a, b): next(iter(sides))
            for mates in by_line.values()
            for a, b in combinations(mates, 2)
            if len(
                sides := {self.turned_off(x, y) for x in members[a] for y in members[b]}
                - {0}
            )
            == 1
        }
        return Rigid(
            lane,
            span,
            {
                r: (gap, self.rests(es))
                for r, es in members.items()
                if (gap := self.gap_of(es)) is not None
            },
            turned,
        )

    def turned_off(self, a: Entry, b: Entry) -> int:
        """The screen side of *a*'s run *b*'s run lies on by the turns
        between them: they are two runs of one connection, or runs of two
        arms that leave one port, or reach one, as one stroke
        (:meth:`one_stroke`), and part on the way.  A run with a length lies
        between the two, so they are never one seat.  Two arms that leave a
        port on one lead may part at the turn off it (:func:`lead_parts`).  0
        where the record states no such turn."""
        for end, step in ((0, 1), (1, -1)):
            if a.edge[end] != b.edge[end]:
                continue
            arms = [self.folded[e.edge][::step] for e in (a, b)]
            at = [
                e.run if step > 0 else len(arm) - 1 - e.run
                for e, arm in zip((a, b), arms, strict=True)
            ]
            last = min(*at, *(len(arm) - 1 for arm in arms))
            for k in range(last + 1):
                i, j = (k if step > 0 else len(arm) - 1 - k for arm in arms)
                if step > 0 and 0 < k == at[0] == at[1]:
                    if side := lead_parts(arms[0], arms[1], k):
                        return side
                if not self.one_stroke((a.edge, i), (b.edge, j)):
                    last = k - 1
                    break
            last -= (at[0] - last) % 2
            if last < 0:
                continue
            sides = [
                {step * run.sign for run in arm[last + 1 : to : 2]} or {0}
                for arm, to in zip(arms, at, strict=True)
            ]
            if len(sides[0]) == len(sides[1]) == 1 and sides[0] != sides[1]:
                (from_a,), (from_b,) = sides
                return 1 if from_b > from_a else -1
        return 0

    def one_stroke(self, a: tuple[EdgeKey, int], b: tuple[EdgeKey, int]) -> bool:
        """Whether runs *a* and *b*, as many turns from a port two arms share,
        are drawn as one: they travel alike, on one stated lateral or on
        usable stretches that meet."""
        x, y = (self.folded[edge][run] for edge, run in (a, b))
        if (x.axis, x.sign) != (y.axis, y.sign):
            return False
        if x.lateral == y.lateral:
            return True
        legs = [self.run_entries.get(run) for run in (a, b)]
        return all(legs) and _meets(*(self.reach(es[0]) for es in legs if es))

    def split(self, legs: Sequence[Entry]) -> list[list[Entry]]:
        """The lanes one line's overlapping *legs* in one key hold
        (:func:`share_lane`), the lane usable nearest the travel-left first.
        Two legs with a turn between them hold two."""
        spans = [self.reach(e) for e in legs]
        walls = [set(self.folded[e.edge][e.run].walls) for e in legs]
        sets = _UnionFind(len(legs))
        for i, j in combinations(range(len(legs)), 2):
            if (
                not self.turned_off(legs[i], legs[j])
                and (
                    legs[i].edge == legs[j].edge
                    or self.rests((legs[i],)) == self.rests((legs[j],))
                )
                and share_lane(
                    legs[i],
                    legs[j],
                    spans[i],
                    spans[j],
                    self.inputs.hangs,
                    walls[i] == walls[j],
                )
            ):
                sets.union(i, j)
        lanes: dict[int, list[int]] = defaultdict(list)
        for i in range(len(legs)):
            lanes[sets.find(i)].append(i)
        right = travel_right(legs[0].key)
        left_end = 0 if right > 0 else 1
        return [
            [legs[i] for i in idx]
            for idx in sorted(
                lanes.values(),
                key=lambda idx: reduce(_cap, (spans[i] for i in idx))[left_end] * right,
            )
        ]

    def interval(self, e: Entry) -> Interval:
        """*e*'s usable stretch at the corridor stage."""
        ref = (e.edge, e.leg)
        if ref not in self._interval:
            at = self.free(e)
            pinned = self.pin(e) is not None
            self._interval[ref] = at if pinned else self.port_cut(e, *at)
        return self._interval[ref]

    def reach(self, e: Entry) -> Interval:
        """*e*'s usable stretch as far as its own connection lets it lie: the
        run between it and the parallel one either side of it travels a
        stated way, so it stands short of the far end of that one's stretch.
        Two runs share a track only where these meet; past them one would
        have to travel back to its own next run."""
        lo, hi = self.interval(e)
        runs = self.folded[e.edge]
        for step in (-1, 1):
            between, beyond = e.run + step, e.run + 2 * step
            found = self.run_entries.get((e.edge, beyond))
            if not 0 <= beyond < len(runs) or not found:
                continue
            far = self.interval(found[0])
            if runs[between].sign * step > 0:
                hi = min(hi, far[1])
            else:
                lo = max(lo, far[0])
        return lo, hi

    def free(self, e: Entry) -> Interval:
        """*e*'s usable stretch before its port cuts."""
        ref = (e.edge, e.leg)
        if ref not in self._free:
            node = self.pin(e)
            if node is not None:
                at = pin_at(node, e.line, e.key.axis, self.inputs.lanes)
                self._free[ref] = at, at
            else:
                run = (e.edge, e.run)
                self._free[ref] = _strips_interval(
                    self.run_strips[run], self.inputs.boxes, self.run_bare[run]
                )
        return self._free[ref]

    def cuts(self, e: Entry) -> tuple[tuple[str, int, float], ...]:
        """The ports *e*'s run's stretch is cut at: the port the run before it
        leaves and the port the run after it reaches, each with the side of
        it their stated travel puts the run on and the runway it keeps."""
        runs = self.folded[e.edge]
        n = len(runs)
        out = [
            (sid + (">" if side < 0 else "<"), -side, 0.0)
            for sid, side in runs[e.run].walls
        ]
        for k, node, toward in ((1, e.edge[0], 1), (n - 2, e.edge[1], -1)):
            if e.run != k + toward or not 0 < k < n - 1:
                continue
            if runs[k].stop or runs[k].level or runs[k].axis == e.key.axis:
                continue
            if (node, e.line, e.key.axis) not in self.inputs.lanes:
                continue
            nest = self.pitch * (len(self.s_bend_lines(e.edge, k, toward)) - 1)
            out.append((node, runs[k].sign * toward, 2 * self.radius + nest))
        node = e.edge[0]
        if (
            e.run == 1
            and not (runs[0].stop or runs[0].level or runs[0].axis == e.key.axis)
            and (node, "@", e.key.axis) in self.inputs.lanes
        ):
            out.append(
                (
                    node + "@",
                    runs[0].sign,
                    max(self.radius, self.inputs.runways.get(node, 0.0)),
                )
            )
        return tuple(out)

    def lead_cuts(self, e: Entry) -> tuple[tuple[str, int, float], ...]:
        """The port *e*'s run turns onto its last run for, as a cut: the
        last run is the lead that reaches the port, so the run before it
        stands a corner's radius short of the port on the side the lead
        comes from.  It bounds where the lane is placed, so the lead keeps
        a length and its stated travel; which lanes share a lane or a block
        does not read it."""
        runs = self.folded[e.edge]
        node = e.edge[1]
        if (
            len(runs) < 2
            or e.run != len(runs) - 2
            or node in self.inputs.junctions
            or runs[-1].stop
            or runs[-1].level
            or runs[-1].axis == e.key.axis
            or (node, "@", e.key.axis) not in self.inputs.lanes
        ):
            return ()
        return ((node + "@", -runs[-1].sign, self.radius),)

    def rides(self, e: Entry) -> tuple[tuple[str, int, float], ...]:
        """The boxes a merge trunk passes next after *e*'s run stops on it:
        the run rides the trunk for two corner radii, or the length of the
        outermost arc of the lines that turn onto it together, and either
        ends short of them."""
        last = self.run_entries[(e.edge, e.run)][-1]
        if last.onto is None:
            return ()
        side = last.run_end.side
        trunk = self.by_ordinal[last.onto[:2]].key
        source, target, _line = e.edge
        port = self.inputs.hangs.get(target, target)
        nest = self.pitch * (len(self.stop_lines.get((source, port), ())) - 1)
        ride = self.radius + max(self.radius, nest)
        return tuple(
            (sid + ("<" if side > 0 else ">"), -side, ride)
            for sid in (*trunk.low, *trunk.high)
        )

    def s_bend_lines(self, edge: EdgeKey, k: int, toward: int) -> set[str]:
        """The lines that take *edge*'s two turns either side of its run *k*
        with it, off the same port, where those turns are opposite: they
        keep their order across the bend, so each needs both its corners'
        radii, the innermost of one being the outermost of the other.  Lines
        that reach one port through a merge junction each reach that port.  A
        line that joins them in that run, on its way to or from the port at
        their other end, nests in the far one of the two corners and is
        counted with them.  A connection that turns twice the same way has
        none."""
        end = 0 if toward > 0 else 1
        own = self.folded[edge]

        def port(key: EdgeKey, at: int = end) -> str:
            return self.inputs.hangs.get(key[at], key[at])

        def joins(key: EdgeKey) -> bool:
            runs = self.folded[key]
            j = k if toward < 0 else len(runs) - len(own) + k
            return (
                port(key, 1 - end) == port(edge, 1 - end)
                and 0 < j < len(runs) - 1
                and all(
                    (runs[j + step].axis, runs[j + step].sign)
                    == (own[k + step].axis, own[k + step].sign)
                    for step in (-1, 0, 1)
                )
                and any(
                    leg.key is not None and leg.key == mate.key
                    for leg in runs[j].legs
                    for mate in own[k].legs
                )
            )

        def bend(key: EdgeKey) -> tuple[int, int, int] | None:
            runs = self.folded[key]
            j = 1 if toward > 0 else len(runs) - 2
            if not 0 < j < len(runs) - 1:
                return None
            return runs[j - toward].sign, runs[j].sign, runs[j + toward].sign

        mine = bend(edge)
        assert mine is not None and k in (1, len(self.folded[edge]) - 2)
        if mine[0] != mine[2]:
            return {edge[2]}
        return {
            other[2]
            for other in self.folded
            if (port(other) == port(edge) and bend(other) == mine) or joins(other)
        }

    def port_sides(self, e: Entry) -> frozenset[tuple[str, int]]:
        """The boxes *e*'s run turns into or out of through a port on the
        edge it faces, each with the side of that edge its cut at the port
        keeps it on: the port stands on that edge, so the cut's runway keeps
        the run that far off the box."""
        facing = "y" if e.key.axis == "x" else "x"
        return frozenset(
            (end.section, side)
            for ref, side, _runway in (*self.cuts(e), *self.lead_cuts(e))
            for node, end in zip(e.edge, self.ends[e.edge])
            if ref.removesuffix("@") == node and port_run(end.side) == (facing, side)
        )

    def port_cut(self, e: Entry, lo: float, hi: float) -> Interval:
        return cut_interval(
            (lo, hi),
            self.cuts(e),
            e.line,
            e.key.axis,
            self.inputs.boxes,
            self.inputs.lanes,
        )

    def is_offset(self, e: Entry) -> bool:
        """Whether *e*'s run is an offset: an interior run between two
        laterals the stage's pins fix less than two corners apart.  Its
        corners are smaller than the radius, so no other connection's corner
        nests inside one."""
        runs = self.folded[e.edge]
        if not 0 < e.run < len(runs) - 1:
            return False
        ends: list[float] = []
        for r, node in ((e.run - 1, e.edge[0]), (e.run + 1, e.edge[1])):
            axis = runs[r].axis
            members = self.run_entries.get((e.edge, r))
            if members:
                pins = {self.pin(m) for m in members}
                if len(pins) != 1 or None in pins:
                    return False
                pin = next(iter(pins))
                assert pin is not None
                ends.append(pin_at(pin, e.line, axis, self.inputs.lanes))
            elif r in (0, len(runs) - 1) and (node, e.line, axis) in self.inputs.lanes:
                ends.append(self.inputs.lanes[(node, e.line, axis)])
            else:
                return False
        return 0 < abs(ends[1] - ends[0]) < 2 * self.radius

    def key_lanes(self) -> dict[CorridorKey, list[list[Entry]]]:
        """Per key, its lanes travel-left to travel-right: the order's
        items."""
        out: dict[CorridorKey, list[list[Entry]]] = {}
        for key, items in self.orders.orders.items():
            out[key] = [
                [self.by_leg[(c.edge, c.leg)] for c in item.entries] for item in items
            ]
        return out

    def build(self, clearance: float) -> CorridorSeats:
        self.clearance = clearance
        key_lanes = self.key_lanes()
        ids = [(key, i) for key, lanes in key_lanes.items() for i in range(len(lanes))]
        index = {lid: n for n, lid in enumerate(ids)}
        sets = self.lane_sets([key_lanes[key][i] for key, i in ids])
        lane_of: dict[LaneRef, int] = {
            (e.edge, e.leg): index[(key, i)]
            for key, i in ids
            for e in key_lanes[key][i]
        }
        root = [sets.find(n) for n in range(len(ids))]
        members_of: dict[int, list[Entry]] = defaultdict(list)
        for key, lanes in key_lanes.items():
            for i, lane in enumerate(lanes):
                members_of[root[index[(key, i)]]].extend(lane)
        self.lane_root = {ref: root[n] for ref, n in lane_of.items()}
        self.lane_members = members_of
        channels: dict[int, set[int]] = defaultdict(set)
        key_root = {key: sets.find(index[(key, 0)]) for key in key_lanes}
        chan_sets = _UnionFind(len(ids))
        for r in members_of:
            for e in members_of[r]:
                chan_sets.union(r, key_root[e.key])
        for r in members_of:
            channels[chan_sets.find(r)].add(r)
        blocks: list[tuple[CorridorKey, SeatBlock, Interval]] = []
        for channel in channels.values():
            ordered = self.channel_order(
                sorted(channel), key_lanes, index, root, members_of
            )
            blocks.extend(self.channel_blocks(ordered, members_of))
        return CorridorSeats(
            tuple(self.groups(blocks)), self.pitch, self.radius, clearance
        )

    def lane_joins(self) -> Iterator[tuple[Entry, Entry]]:
        """A leg of each merge branch whose last run holds a sibling's run's
        lane (:attr:`~CorridorRule.LANE_JOIN`, by :func:`lane_join`), with a
        leg of that run."""
        into: dict[tuple[str, str], list[EdgeKey]] = defaultdict(list)
        for edge in self.folded:
            into[(edge[1], edge[2])].append(edge)
        for edge, runs in self.folded.items():
            if not runs or not runs[-1].stop:
                continue
            mine = self.run_entries.get((edge, len(runs) - 1))
            if not mine:
                continue
            others = [o for o in into[(edge[1], edge[2])] if o != edge]
            joined = lane_join(runs[-1], [self.folded[o] for o in others])
            if joined is None:
                continue
            theirs = self.run_entries.get((others[joined[0]], joined[1]))
            if theirs:
                yield mine[0], theirs[0]

    def channel_order(
        self,
        lanes: list[int],
        key_lanes: Mapping[CorridorKey, list[list[Entry]]],
        index: Mapping[tuple[CorridorKey, int], int],
        root: Sequence[int],
        members_of: Mapping[int, list[Entry]],
    ) -> list[int]:
        """The channel's lanes travel-left to travel-right: its keys'
        orders, each a projection of the channel's one order.  What put each
        lane after the one before it goes to :attr:`after`: the key order's
        own rule where a key puts the two side by side."""
        succ: dict[int, set[int]] = {r: set() for r in lanes}
        cite: dict[tuple[int, int], CorridorWhy] = {}
        for key, lanes_k in key_lanes.items():
            if root[index[(key, 0)]] not in succ:
                continue
            rs = [root[index[(key, i)]] for i in range(len(lanes_k))]
            for n, (a, b) in enumerate(pairwise(rs)):
                if a != b:
                    succ[a].add(b)
                    why = self.orders.orders[key][n + 1].why
                    assert why is not None
                    cite.setdefault((a, b), why)

        def line(r: int) -> str:
            return members_of[r][0].line

        def lane_key(r: int) -> tuple[Any, ...]:
            return (self.inputs.priority.get(line(r), 0), line(r), r)

        def cycle(left: AbstractSet[int]) -> None:
            raise SeatError(
                f"a channel's key orders cycle over {len(left)} lanes",
                rule="channel order",
                subject=tuple(sorted({members_of[r][0].line for r in left})),
            )

        released: dict[int, Any] = {}
        ordered = merge_relations(
            lanes, succ, lane_key, on_cycle=cycle, on_release=released.__setitem__
        )
        place = {r: n for n, r in enumerate(ordered)}
        self.ordered_of.update(dict.fromkeys(ordered, ordered))
        for a, b in pairwise(ordered):
            keyed = (
                CorridorWhy(CorridorRule.ROOT_TIE, (line(a),))
                if line(a) == line(b)
                else CorridorWhy(CorridorRule.LINE_ORDER, (line(a), line(b)))
            )
            self.after[b] = merge_why(
                a, b, succ, released, place, {}, lambda x, y: cite[(x, y)], keyed, line
            )
        return ordered

    def channel_blocks(
        self, ordered: list[int], members_of: Mapping[int, list[Entry]]
    ) -> Iterator[tuple[CorridorKey, SeatBlock, Interval]]:
        """The channel's blocks, each lane at its index.

        Lanes join by :attr:`~CorridorRule.BLOCK_JOIN`: two may lie in one
        block (:meth:`belong`) by a statement about the two alone, a pair's
        strength (:meth:`together`) is how long the two travel together, and
        equal pairs join in the declared order of the two lanes' first
        connections.  A join is made only where the joined set holds no line
        twice side by side, no lane that crosses
        another at a corner, stretches that meet (:meth:`lane_span`) and, where a
        lane stands between walls no widening moves, one seat: one place of
        its first lane puts every lane, each at its own pitch offset, inside
        the stretch its walls, port cuts and rides leave it.  Neither the
        order the lanes are read in nor the hand enters that list."""
        spans = {r: self.lane_span(members_of[r]) for r in ordered}
        place = {r: n for n, r in enumerate(ordered)}

        def declared(r: int) -> tuple[int, int]:
            return min((self.declared[e.edge], e.leg) for e in members_of[r])

        def kept(r: int) -> Interval:
            return self.ride_cut(members_of[r], spans[r])

        def laid(
            held: list[int],
        ) -> tuple[Interval, list[int], list[CorridorWhy]] | None:
            """The stretch and the lane indices of *held* as one block, with
            what set each index, ``None`` where it is not one."""
            first = members_of[held[0]][0]
            step = self.pitch * travel_right(first.key)
            idx: list[int] = []
            why: list[CorridorWhy] = []
            running = seat = (-math.inf, math.inf)
            walled = any(self.walled(members_of[r]) for r in held)
            for n, r in enumerate(held):
                beside = [
                    m
                    for m in range(n)
                    if self.share_stretch(members_of[held[m]], members_of[r], True)
                ]
                if any(
                    members_of[held[m]][0].line == members_of[r][0].line for m in beside
                ):
                    return None
                past = max(beside, key=idx.__getitem__, default=None)
                idx.append(0 if past is None else idx[past] + 1)
                why.append(
                    CorridorWhy(CorridorRule.LANE_FLOOR)
                    if past is None
                    else CorridorWhy(
                        CorridorRule.LANE_PAST, (members_of[held[past]][0].line,)
                    )
                )
                lo, hi = kept(r)
                running = _cap(running, spans[r])
                seat = _cap(seat, (lo - idx[n] * step, hi - idx[n] * step))
            if len(held) > 1 and (
                running[0] > running[1] + SAME_COORD_TOLERANCE
                or (walled and seat[0] > seat[1] + SAME_COORD_TOLERANCE)
                or any(
                    self.crosses_corner(members_of[a], members_of[b])
                    for a, b in combinations(held, 2)
                )
            ):
                return None
            return running, idx, why

        def parted(held: list[int], stretch: Interval) -> bool:
            """Whether *held*, a block on *stretch*, would break the channel's
            order: the order puts between two of its lanes, beside both, a
            lane whose usable stretch lies clear of *stretch*, so the block
            lies whole on one side of that lane, and the lane of the two the
            order puts on the other side can lie there."""
            right = travel_right(members_of[held[0]][0].key)
            for m, n in combinations(range(len(held)), 2):
                for r in ordered[place[held[m]] + 1 : place[held[n]]]:
                    if r in held or _meets(spans[r], stretch):
                        continue
                    above = stretch[0] > spans[r][1]
                    far = kept(held[m] if above == (right > 0) else held[n])
                    if (
                        (far[0] < spans[r][0] if above else far[1] > spans[r][1])
                        and self.share_stretch(members_of[held[m]], members_of[r], True)
                        and self.share_stretch(members_of[r], members_of[held[n]], True)
                    ):
                        return True
            return False

        pairs = sorted(
            (
                (a, b)
                for a, b in combinations(ordered, 2)
                if self.belong(members_of[a], members_of[b], spans[a], spans[b])
            ),
            key=lambda ab: (
                [-n for n in self.together(members_of[ab[0]], members_of[ab[1]])],
                sorted((declared(ab[0]), declared(ab[1]))),
            ),
        )
        block_of = {r: [r] for r in ordered}
        for a, b in pairs:
            if block_of[a] is block_of[b]:
                continue
            joined = sorted((*block_of[a], *block_of[b]), key=place.__getitem__)
            found = laid(joined)
            if found is not None and not parted(joined, found[0]):
                for r in joined:
                    block_of[r] = joined
        open_blocks: list[tuple[Interval, list[int], list[int], list[CorridorWhy]]] = []
        for r in ordered:
            held = block_of[r]
            if held[0] == r:
                found = laid(held)
                assert found is not None
                open_blocks.append((found[0], held, found[1], found[2]))
        for running, held, idx, whys in open_blocks:
            first = members_of[held[0]][0]
            loops = {
                _is_loop(e) or self.rests((e,)) for r in held for e in members_of[r]
            }
            lanes = tuple(
                SeatLane(
                    members_of[r][0].line,
                    tuple(sorted((e.edge, e.leg) for e in members_of[r])),
                    frozenset(
                        s
                        for e in members_of[r]
                        for s in self.run_strips[(e.edge, e.run)]
                    ),
                    next(
                        (p for e in members_of[r] if (p := self.pin(e)) is not None),
                        None,
                    ),
                    idx[n],
                    tuple(
                        sorted(
                            {
                                c
                                for e in members_of[r]
                                for c in (*self.cuts(e), *self.lead_cuts(e))
                            }
                        )
                    ),
                    tuple(sorted({c for e in members_of[r] for c in self.rides(e)})),
                    frozenset.intersection(
                        *(self.run_bare[(e.edge, e.run)] for e in members_of[r])
                    ),
                    frozenset.intersection(
                        *(self.port_sides(e) for e in members_of[r])
                    ),
                    self.after.get(r),
                    whys[n],
                )
                for n, r in enumerate(held)
            )
            hug = next(iter(loops)) if len(loops) == 1 else 0
            block = SeatBlock(lanes, travel_right(first.key), hug)
            self.block_members[id(block)] = [e for r in held for e in members_of[r]]
            self.block_place[id(block)] = ordered.index(held[0])
            yield first.key, block, running

    def belong(
        self,
        a: Sequence[Entry],
        b: Sequence[Entry],
        span_a: Interval,
        span_b: Interval,
    ) -> bool:
        """Whether lanes *a* and *b* may lie at lane pitch in one block: they
        run beside each other and share a port, they are not one line twice,
        their usable stretches meet (:meth:`lane_span`) and, where either stands
        between walls no widening moves, leave the two a seat a pitch apart,
        neither crosses the other at a corner nor is led out of its way
        (:meth:`led_out`), and they are bundle mates on
        one run or neither is offset.  Lanes whose runs rest against opposite
        flanks (:meth:`rests`) stand in different gaps of their strip, so
        they lie in one block only where they leave one port together: a
        lane that reaches a port from the far flank beside one that reaches
        it from the near one would be drawn across the near flank's other
        lanes, its own line's among them.  Lanes that do not reach one port
        together must each keep its own anchor in the stretch they share,
        *a* being the one ordered travel-left.  Two connections between the
        same two ports are beside each other on every run they both hold: the
        run a bundle turns back on lies between two turns of one gap, so its
        ends alone do not say the two overlap."""
        runs = [{(e.edge[0], e.edge[1], e.run) for e in lane} for lane in (a, b)]
        beside = self.share_stretch(a, b, True)
        step = self.pitch * travel_right(a[0].key) if beside else 0.0
        kept = [self.ride_cut(a, span_a), self.ride_cut(b, span_b)]
        walled = self.walled(a) or self.walled(b)
        if not (
            _meets(span_a, span_b)
            and (not walled or _meets(kept[0], (kept[1][0] - step, kept[1][1] - step)))
            and not (beside and a[0].line == b[0].line)
            and (self.share_stretch(a, b, False) or runs[0] & runs[1])
            and self.share_port(a, b)
            and not self.crosses_corner(a, b)
            and not self.led_out(a, b)
            and not self.led_out(b, a)
            and (self.rests(a) * self.rests(b) >= 0 or self.share_port(a, b, (0,)))
            and (runs[0] & runs[1] or not any(self.is_offset(e) for e in (*a, *b)))
        ):
            return False
        if self.share_port(a, b, (1,)):
            return True
        both = _cap(span_a, span_b)
        clearance = hug_clearance(a[0].key.axis, self.clearance)
        right = travel_right(a[0].key)
        return _holds_anchor(
            both, span_a, clearance, -right, self.rests(a)
        ) and _holds_anchor(both, span_b, clearance, right, self.rests(b))

    def ride_cut(self, lane: Sequence[Entry], span: Interval) -> Interval:
        """*lane*'s usable stretch *span* less what its rides take."""
        return cut_interval(
            span,
            {c for e in lane for c in self.rides(e)},
            lane[0].line,
            lane[0].key.axis,
            self.inputs.boxes,
            self.inputs.lanes,
        )

    def led_out(self, a: Sequence[Entry], b: Sequence[Entry]) -> bool:
        """Whether lane *a* would go out of its way to lie beside lane *b*: a
        run of *a* turns to one side at both ends, and *b* is stated at a grid
        level further from that side.  *a* would cover the distance between
        the two levels once out and once back; a run whose ends turn to
        opposite sides covers it wherever it lies.  Lanes leaving one port
        are one bundle, which only a box in its way parts."""
        if self.share_port(a, b, (0,)):
            return False

        def level(e: Entry) -> float | None:
            at = self.folded[e.edge][e.run].lateral
            return _numeric(at) if at[0] in ("gap", "band") else None

        return any(
            (at := level(x)) is not None
            and (other := level(y)) is not None
            and (at - other) * _is_loop(x) > 0
            for x in a
            for y in b
        )

    def together(self, a: Sequence[Entry], b: Sequence[Entry]) -> tuple[int, int, int]:
        """How long lanes *a* and *b* travel together, by the record alone:
        the most consecutive runs a connection of each holds in the same
        keys, counted both ways from a key the two lanes share; then whether
        they leave one port; then whether they reach one.  Keys, runs and
        ports are the same in a mirrored map, so the strength is."""

        def keys(edge: EdgeKey, run: int) -> frozenset[CorridorKey]:
            return frozenset(e.key for e in self.run_entries.get((edge, run), ()))

        most = 0
        for x in a:
            for y in b:
                if x.key != y.key:
                    continue
                count = 1
                for way in (-1, 1):
                    k = way
                    while (
                        min(x.run + k, y.run + k) >= 0
                        and (held := keys(x.edge, x.run + k))
                        and held == keys(y.edge, y.run + k)
                    ):
                        count += 1
                        k += way
                most = max(most, count)
        return (
            most,
            int(self.share_port(a, b, (0,))),
            int(self.share_port(a, b, (1,))),
        )

    def crosses_corner(self, a: Sequence[Entry], b: Sequence[Entry]) -> bool:
        """Whether a line of one comes in from the side, in the gap and on
        the side where another line of the other turns off after it: it
        crosses that line where it turns, so it needs the corner's room and
        cannot lie at lane pitch beside it.  Two connections between the same
        two ports on the same run come in together and turn off together,
        one inside the other, and do not cross."""
        return any(
            x.line != y.line
            and x.start.side
            and x.start.side == y.end.side
            and x.start.pos[0] == y.end.pos[0]
            and x.start.pos[0] % 2 == 0
            and compare(x.start.pos, y.end.pos) != 1
            and not (x.edge[:2] == y.edge[:2] and x.run == y.run)
            and not self.enters_past(x, y)
            for p, q in ((a, b), (b, a))
            for x in p
            for y in q
        )

    def enters_past(self, x: Entry, y: Entry) -> bool:
        """Whether the run *x* comes in off lies, by the order of the strip
        it shares beside the run *y* turns off into, past that run along
        *y*'s travel: *x* then comes in where *y* has already left."""
        before = self.run_entries.get((x.edge, x.run - 1), ())
        after = self.run_entries.get((y.edge, y.run + 1), ())
        return any(
            p.strip == q.strip
            and entries_overlap(p, q)
            and (self.screen_rank[(p.edge, p.leg)] - self.screen_rank[(q.edge, q.leg)])
            * y.travel
            > 0
            for p in before
            for q in after
        )

    def drawn_end(self, e: Entry, at_start: bool) -> Pos:
        """Where *e*'s leg ends once its lanes are shared: at a turn onto a
        run that shares its lane, where every run of that lane may lie, not
        where that run would lie alone."""
        end, run_end = (e.start, e.run_start) if at_start else (e.end, e.run_end)
        if end is not run_end or end.node is not None or end.pos[2] is not None:
            return end.pos
        onto = self.run_entries.get((e.edge, e.run + (-1 if at_start else 1)))
        if not onto:
            return end.pos
        lane = self.lane_members[self.lane_root[(onto[0].edge, onto[0].leg)]]
        at = _rest(reduce(_cap, (self.free(x) for x in lane)), self.rests(lane))
        return end.pos if at is None else (end.pos[0], at, None)

    def passes_corner(self, low: Sequence[Entry], high: Sequence[Entry]) -> bool:
        """Whether a line of one block turns, at an end of its leg, to the
        side the other block lies on while a line of that block runs on past
        the end: the turn crosses that line, on its straight only where the
        blocks stand a corner radius further apart."""
        for turners, side, passers in ((high, -1, low), (low, 1, high)):
            for x in turners:
                for end, at_start in ((x.start, True), (x.end, False)):
                    if end.side != side:
                        continue
                    at = self.drawn_end(x, at_start)
                    for y in passers:
                        ends = self.drawn_end(y, True), self.drawn_end(y, False)
                        lo, hi = ends if y.travel > 0 else ends[::-1]
                        if compare(lo, at) == -1 and compare(at, hi) == -1:
                            return True
        return False

    def share_port(
        self, a: Sequence[Entry], b: Sequence[Entry], ends: Sequence[int] = (0, 1)
    ) -> bool:
        """Whether a connection of *a* and one of *b* leave one port or
        reach one."""
        hangs = self.inputs.hangs
        found = [
            {(i, hangs.get(e.edge[i], _port_of(e.edge[i]))) for e in lane for i in ends}
            for lane in (a, b)
        ]
        return bool(found[0] & found[1])

    @staticmethod
    def share_stretch(a: Sequence[Entry], b: Sequence[Entry], touch: bool) -> bool:
        return any(
            x.key == y.key and entries_overlap(x, y, touch) for x in a for y in b
        )

    def groups(
        self, blocks: list[tuple[CorridorKey, SeatBlock, Interval]]
    ) -> Iterator[SeatGroup]:
        """Blocks sharing a stretch of a strip, ordered across it, with the
        spacing each pair of neighbours needs."""
        n = len(blocks)
        members = [self.block_members[id(b)] for _k, b, _s in blocks]
        spans = [s for _k, _b, s in blocks]
        pinned = [any(lane.pin is not None for lane in b.lanes) for _k, b, _s in blocks]
        sets = _UnionFind(n)
        before: dict[int, set[int]] = {i: set() for i in range(n)}
        seated: set[tuple[int, int]] = set()
        forks: set[tuple[int, int]] = set()
        ties: list[tuple[int, int, bool, CorridorWhy]] = []
        stated = _Stated(before)
        state = stated.state

        def below(a: int, b: int) -> bool:
            """Whether the statements so far put *a* below *b*, through
            any blocks between them."""
            return a != b and reaches(before, a, b)

        outside = self.outside_pins(blocks, members, spans, pinned)
        for i, j in combinations(range(n), 2):
            (ki, _bi, _), (kj, _bj, _) = blocks[i], blocks[j]
            if ki.travel == kj.travel and ki.axis == kj.axis:
                if not self.share_stretch(members[i], members[j], True):
                    continue
                if (i, j) in outside:
                    low, why = outside[(i, j)]
                elif _meets(spans[i], spans[j]):
                    pi = self.block_place[id(blocks[i][1])]
                    pj = self.block_place[id(blocks[j][1])]
                    first, second = (i, j) if pi <= pj else (j, i)
                    low = first if travel_right(ki) > 0 else second
                    why = self.channel_why(blocks[first][1], blocks[second][1])
                else:
                    low = min((spans[i], i), (spans[j], j))[1]
                    stretches = (spans[low], spans[j if low == i else i])
                    why = CorridorWhy(
                        CorridorRule.APART, tuple(map(interval_name, stretches))
                    )
            else:
                if ki.axis != kj.axis or not _meets(spans[i], spans[j]):
                    continue
                strip = self._shared_strip(members[i], members[j])
                gi, gj = self.gap_of(members[i]), self.gap_of(members[j])
                if (
                    gi is not None
                    and gj is not None
                    and gi != gj
                    and self.rests(members[i]) != self.rests(members[j])
                    and any(x.strip == y.strip for x in members[i] for y in members[j])
                ):
                    low = i if gi < gj else j
                    rests = {
                        i: (gi, self.rests(members[i])),
                        j: (gj, self.rests(members[j])),
                    }
                    why = CorridorWhy(
                        CorridorRule.REST,
                        (rest_name(*rests[low]), rest_name(*rests[i + j - low])),
                    )
                elif strip is not None:
                    low_travel = self.orders.low_travel.get(strip)
                    if low_travel is None:
                        continue
                    low = i if ki.travel is low_travel else j
                    why = CorridorWhy(
                        CorridorRule.LOW_TRAVEL,
                        (strip_name(strip),),
                        by=(self.orders.low_why[strip],),
                    )
                else:
                    tie = self.low_at_one_node(members[i], members[j])
                    if tie is not None:
                        ties.append((i, j, *tie))
                    continue
            sets.union(i, j)
            state(low, j if low == i else i, why)
        jogs = self.jog_pairs(members, pinned, below, sets, state)
        # A tie speaks only for a pair the statements leave unordered: two
        # blocks ordered through a third are not tied.
        for i, j, is_low, why in ties:
            ab, ba = below(i, j), below(j, i)
            low = i if ab or (is_low and not ba) else j
            forks.add((i, j))
            sets.union(i, j)
            state(
                low,
                j if low == i else i,
                CorridorWhy(CorridorRule.THROUGH) if ab or ba else why,
            )
        for i, j in combinations(range(n), 2):
            if below(i, j) or below(j, i):
                continue
            if blocks[i][0].axis != blocks[j][0].axis or not _meets(spans[i], spans[j]):
                continue
            met = CorridorRule.MEETING_TURN
            if side := self.turn_at_meeting(members[i], members[j]):
                low = i if side < 0 else j
            elif side := self.turn_at_meeting(members[j], members[i]):
                low = j if side < 0 else i
            elif self.turn_past_each_other(members[i], members[j]):
                low = min(i, j, key=lambda k: self.first_declared(members[k]))
                met = CorridorRule.PAST_EACH_OTHER
            else:
                continue
            why = CorridorWhy(met)
            own_i, own_j = (self.own_seat(blocks[k][1], members[k]) for k in (i, j))
            if own_i is None or own_j is None:
                continue
            by_room = self.low_by_room(
                blocks[i][1], members[i], blocks[j][1], members[j]
            )
            if by_room is not None:
                low = i if by_room else j
                why = CorridorWhy(CorridorRule.ROOM, over=(met,))
            elif abs(own_i - own_j) > SAME_COORD_TOLERANCE:
                low = i if own_i < own_j else j
                seated.add((i, j))
                why = CorridorWhy(CorridorRule.OWN_SEAT, over=(met,))
            sets.union(i, j)
            state(low, j if low == i else i, why)
        self.stated = (members, below)
        comps: dict[int, list[int]] = defaultdict(list)
        for i in range(n):
            comps[sets.find(i)].append(i)
        for comp in comps.values():

            def cycle(left: AbstractSet[int]) -> None:
                raise SeatError(
                    f"blocks of one strip order in a cycle ({len(left)})",
                    rule="strip order",
                    subject=_lines_of(*(blocks[k][1] for k in left)),
                )

            released: dict[int, Any] = {}
            order = merge_relations(
                sorted(comp),
                {i: before[i] & set(comp) for i in comp},
                lambda i: ((spans[i][0] + spans[i][1]) / 2, i),
                on_cycle=cycle,
                on_release=released.__setitem__,
            )
            place = {i: n for n, i in enumerate(order)}
            rows = [
                (place[a], place[b], *self.owed(blocks, members, a, b, forks, jogs))
                for a in comp
                for b in before[a]
                if not (pinned[a] and pinned[b])
            ]
            ranked = sorted(range(len(rows)), key=lambda n: rows[n][:3])
            staged = [self.staged(blocks[i][1], members[i], pinned[i]) for i in order]
            yield SeatGroup(
                tuple(staged),
                tuple(rows[n][:3] for n in ranked),
                tuple(
                    sorted(
                        (min(place[a], place[b]), max(place[a], place[b]))
                        for a, b in seated
                        if a in place
                    )
                ),
                tuple(
                    sorted(
                        (place[a], place[b], *join)
                        for a in comp
                        for b in before[a]
                        if (
                            join := self.join(
                                blocks[a][1], members[a], blocks[b][1], members[b]
                            )
                        )
                    )
                ),
                tuple(
                    merge_why(
                        a,
                        b,
                        before,
                        released,
                        place,
                        {},
                        lambda x, y: stated.why[(x, y)],
                        CorridorWhy(CorridorRule.SPAN_MIDDLE),
                        lambda k: block_name(blocks[k][1]),
                    )
                    for a, b in pairwise(order)
                ),
                tuple(rows[n][3] for n in ranked),
            )

    def owed(
        self,
        blocks: Sequence[tuple[CorridorKey, SeatBlock, Interval]],
        members: Sequence[Sequence[Entry]],
        a: int,
        b: int,
        forks: AbstractSet[tuple[int, int]],
        jogs: Mapping[tuple[int, int], tuple[float, CorridorWhy]],
    ) -> tuple[float, CorridorWhy]:
        """The spacing block *b* owes block *a* below it, and its rule: the
        larger of :meth:`spacing_why` and a jog's."""
        gap = self.gap_why(blocks[a][1], members[a], blocks[b][1], members[b])
        fork = (min(a, b), max(a, b)) in forks
        owed = self.spacing_why(members[a], members[b], gap, fork)
        jog = jogs.get((a, b))
        return jog if jog is not None and jog[0] > owed[0] else owed

    def staged(
        self, block: SeatBlock, members: Sequence[Entry], pinned: bool
    ) -> SeatBlock:
        """*block* with the side it lies against and the rule that set it."""
        if pinned:
            pins = {lane.pin for lane in block.lanes if lane.pin is not None}
            return replace(
                block, seat=CorridorWhy(CorridorRule.PINNED, tuple(sorted(pins)))
            )
        free = reduce(_cap, (self.free(e) for e in members))
        side, seat = block_seat(block, free)
        return replace(block, side=side, seat=seat)

    def channel_why(self, first: SeatBlock, second: SeatBlock) -> CorridorWhy:
        """:attr:`~CorridorRule.CHANNEL_ORDER` of two blocks of one channel,
        resting on what put each lane after the one before it from the first
        block's first lane to the second's."""
        ordered = self.ordered_of[self.lane_root[first.lanes[0].legs[0]]]
        steps = ordered[
            self.block_place[id(first)] + 1 : self.block_place[id(second)] + 1
        ]
        if ordered is not self.ordered_of[self.lane_root[second.lanes[0].legs[0]]]:
            steps = []
        return CorridorWhy(
            CorridorRule.CHANNEL_ORDER,
            (first.lanes[0].line, second.lanes[0].line),
            by=tuple(self.after[r] for r in steps),
        )

    def outside_pins(
        self,
        blocks: Sequence[tuple[CorridorKey, SeatBlock, Interval]],
        members: Sequence[Sequence[Entry]],
        spans: Sequence[Interval],
        pinned: Sequence[bool],
    ) -> dict[tuple[int, int], tuple[int, CorridorWhy]]:
        """The lower block of each pair the pins order
        (:attr:`~CorridorRule.OUTSIDE_PINS`), the side read from its own
        seat (:meth:`own_seat`).  Nothing can stand between two pins that
        leave it no room, and no widening parts lanes pinned at placed
        nodes."""
        place = [self.block_place[id(b)] for _k, b, _s in blocks]
        widths = [b.width_steps * self.pitch for _k, b, _s in blocks]

        def gap(low: int, high: int) -> float:
            return self.gap_why(
                blocks[low][1], members[low], blocks[high][1], members[high]
            )[0]

        out: dict[tuple[int, int], tuple[int, CorridorWhy]] = {}
        for u, (key, block, _s) in enumerate(blocks):
            if pinned[u]:
                continue
            mates = [
                p
                for p, (other, _b, _t) in enumerate(blocks)
                if pinned[p]
                and (other.axis, other.travel) == (key.axis, key.travel)
                and _meets(spans[u], spans[p])
                and self.share_stretch(members[u], members[p], True)
            ]
            before = [p for p in mates if place[p] < place[u]]
            after = [p for p in mates if place[p] > place[u]]
            if not before or not after:
                continue
            ends = (
                max(before, key=place.__getitem__),
                min(after, key=place.__getitem__),
            )
            low, high = sorted(ends, key=lambda p: spans[p][0])
            room = widths[low] + gap(low, u) + widths[u] + gap(u, high)
            if spans[high][0] - spans[low][0] >= room - SAME_COORD_TOLERANCE:
                continue
            seat = self.own_seat(block, members[u])
            if seat is None:
                continue
            above = seat >= (spans[low][0] + spans[high][0]) / 2
            pins = {lane.pin for p in ends for lane in blocks[p][1].lanes if lane.pin}
            why = CorridorWhy(CorridorRule.OUTSIDE_PINS, tuple(sorted(pins)))
            for p in ends:
                out[(min(u, p), max(u, p))] = (p if above else u), why
        return out

    def join(
        self,
        low: SeatBlock,
        low_members: Sequence[Entry],
        high: SeatBlock,
        high_members: Sequence[Entry],
    ) -> tuple[float, tuple[tuple[PinLane, PinLane], ...]] | None:
        """What two neighbouring blocks need to lie as one bundle, ``None``
        where they never do: they run one way beside each other to one port,
        share no line and cross at no corner, and only an offset of theirs
        keeps them apart.  An offset holds the nested corners once it is two
        corners and the joined bundle's width long."""
        members = (*low_members, *high_members)
        if (
            low.right != high.right
            or not self.share_port(low_members, high_members, (1,))
            or not self.share_stretch(low_members, high_members, True)
            or {e.line for e in low_members} & {e.line for e in high_members}
            or self.crosses_corner(low_members, high_members)
        ):
            return None
        across = "y" if members[0].key.axis == "x" else "x"
        offsets = {
            ((e.edge[0], e.line, across), (e.edge[1], e.line, across))
            for e in members
            if self.is_offset(e)
        }
        if not offsets or any(
            lane not in self.inputs.lanes for ends in offsets for lane in ends
        ):
            return None
        width = (low.width_steps + high.width_steps + 1) * self.pitch
        return 2 * self.radius + width, tuple(sorted(offsets))

    def low_at_one_node(
        self, a: Sequence[Entry], b: Sequence[Entry]
    ) -> tuple[bool, CorridorWhy] | None:
        """Where runs of opposite-travel blocks *a* and *b* leave one node
        both ways along one strip, or reach one node from both, whether *a*
        lies low (:attr:`~CorridorRule.TURNED`, by :meth:`turned_off`, else
        :attr:`~CorridorRule.NODE_TIE_DECLARED`) and by which; ``None`` where
        no two do."""
        best: tuple[int, bool, EdgeKey] | None = None
        for x in a:
            for y in b:
                if x.strip != y.strip:
                    continue
                for p, q in ((x.start, y.start), (x.end, y.end)):
                    if p.node is None or p.node != q.node or compare(p.pos, q.pos) != 0:
                        continue
                    for edge, mine in ((x.edge, True), (y.edge, False)):
                        found = (self.declared[edge], mine, edge)
                        if best is None or found[:2] < best[:2]:
                            best = found
        if best is None:
            return None
        turns = {(x, y): self.turned_off(x, y) for x, y in product(a, b)}
        sides = set(turns.values()) - {0}
        turned = tuple(
            sorted({edge_name(e.edge) for pair, s in turns.items() if s for e in pair})
        )
        if len(sides) == 1:
            return sides == {1}, CorridorWhy(CorridorRule.TURNED, turned)
        over = (CorridorRule.TURNED,) if sides else ()
        why = CorridorWhy(
            CorridorRule.NODE_TIE_DECLARED, (edge_name(best[2]), *turned), over=over
        )
        return best[1], why

    def own_seat(self, block: SeatBlock, members: Sequence[Entry]) -> float | None:
        """The middle of *block* at its own seat on the stage's boxes, or
        ``None`` where its stretch is open on both sides."""
        half = block.width_steps * self.pitch / 2
        lo, hi = reduce(_cap, (self.free(e) for e in members))
        if lo == hi:
            return lo
        if math.isinf(lo) and math.isinf(hi):
            return None
        side = block_side(block, (lo, hi))
        hug = hug_clearance(members[0].key.axis, self.clearance)
        if side < 0:
            return lo + hug + half
        if side > 0:
            return hi - hug - half
        return (lo + hi) / 2

    def meetings(
        self, enders: Sequence[Entry], starters: Sequence[Entry]
    ) -> Iterator[tuple[Entry, Entry, Entry, Entry]]:
        """Each place a run of *enders* ends where a run of *starters* of
        another connection starts, both turning there, as ``(ender, starter,
        onward, off)`` with a leg of the run the ender turns into and a leg of
        the run the starter comes off lying in one strip: the two turn at one
        gap point."""
        for x in enders:
            if not x.run_end.side or compare(x.end.pos, x.run_end.pos) != 0:
                continue
            onward = self.run_entries.get((x.edge, x.run + 1), ())
            for y in starters:
                if (
                    x.edge == y.edge
                    or not y.run_start.side
                    or compare(y.start.pos, y.run_start.pos) != 0
                    or compare(x.run_end.pos, y.run_start.pos) != 0
                ):
                    continue
                off = self.run_entries.get((y.edge, y.run - 1), ())
                for ex in onward:
                    for ey in off:
                        if ex.strip == ey.strip:
                            yield x, y, ex, ey

    def turn_at_meeting(
        self, enders: Sequence[Entry], starters: Sequence[Entry]
    ) -> int:
        """The side a run of *enders* turns to where it turns at one gap
        point with a run of *starters* (:meth:`meetings`); 0 where none
        does."""
        return next((x.run_end.side for x, *_ in self.meetings(enders, starters)), 0)

    def turn_past_each_other(self, a: Sequence[Entry], b: Sequence[Entry]) -> bool:
        """Whether a line of *a* and another line of *b*, travelling opposite
        ways, turn off runs that lie beside one another at one place, or onto
        such runs, each from the run on the far side of the other's: their
        spans only touch there, yet by the width between those two runs each
        passes through the other's corner."""

        def past(x: Entry, y: Entry, way: int) -> bool:
            return any(
                p.key == q.key
                and (
                    self.screen_rank[(p.edge, p.leg)]
                    - self.screen_rank[(q.edge, q.leg)]
                )
                * x.travel
                * way
                > 0
                for p in self.run_entries.get((x.edge, x.run + way), ())
                for q in self.run_entries.get((y.edge, y.run + way), ())
            )

        return any(
            x.line != y.line
            and x.travel != y.travel
            and compare(p.pos, q.pos) == 0
            and compare(p.pos, run_p.pos) == 0
            and compare(q.pos, run_q.pos) == 0
            and past(x, y, way)
            for x in a
            for y in b
            for way, p, run_p, q, run_q in (
                (-1, x.start, x.run_start, y.start, y.run_start),
                (1, x.end, x.run_end, y.end, y.run_end),
            )
        )

    def first_declared(self, members: Iterable[Entry]) -> int:
        """The rank of the earliest declared connection of *members*."""
        return min(self.declared[e.edge] for e in members)

    def _shared_strip(self, a: Sequence[Entry], b: Sequence[Entry]) -> Strip | None:
        """The strip where two opposite-travel blocks' legs run beside one
        another, if any."""
        for x in a:
            for y in b:
                if x.strip == y.strip and entries_overlap(x, y, False):
                    return x.strip
        return None

    def jog_pairs(
        self,
        members: Sequence[Sequence[Entry]],
        pinned: Sequence[bool],
        below: Callable[[int, int], bool],
        sets: _UnionFind,
        state: Callable[[int, int, CorridorWhy], None],
    ) -> dict[tuple[int, int], tuple[float, CorridorWhy]]:
        """The spacing of each two blocks a jog (:meth:`jog`) stands apart,
        stated in *sets* and by *state* (:attr:`~CorridorRule.JOG`).  Two
        pinned blocks state nothing, nor does a pair the statements so far
        (*below*) order the other way."""
        out: dict[tuple[int, int], tuple[float, CorridorWhy]] = {}
        for i, j in product(range(len(members)), repeat=2):
            if pinned[i] and pinned[j]:
                continue
            leg = self.jog(members[i], members[j])
            turn = 0 if leg is None else leg.turn
            low, high = (i, j) if turn > 0 else (j, i)
            if leg is None or not turn or below(high, low):
                continue
            why = CorridorWhy(CorridorRule.JOG, (edge_name(leg.edge),))
            out[(low, high)] = 2 * self.radius, why
            sets.union(low, high)
            state(low, high, why)
        return out

    def jog(self, a: Sequence[Entry], b: Sequence[Entry]) -> Entry | None:
        """The leg of *a* whose connection's next run but one, both in one
        gap or band, holds its leg of *b*, ``None`` where no such pair: the
        two legs stand that run apart, no box between them, and the run
        holds both its corners besides the bundle it carries."""
        return next(
            (
                x
                for x in a
                for y in b
                if x.edge == y.edge
                and y.run == x.run + 2
                and self.folded[x.edge][x.run].lateral
                == self.folded[y.edge][y.run].lateral
            ),
            None,
        )

    @staticmethod
    def beside(a: Sequence[Entry], b: Sequence[Entry]) -> bool:
        return any(
            x.strip == y.strip and entries_overlap(x, y, False) for x in a for y in b
        )

    def gap_why(
        self,
        low: SeatBlock,
        low_members: Sequence[Entry],
        high: SeatBlock,
        high_members: Sequence[Entry],
    ) -> tuple[float, CorridorWhy]:
        """What two neighbouring blocks owe each other before their turns,
        and the rule of the term that binds: :attr:`~CorridorRule.BUNDLE`,
        :attr:`~CorridorRule.OWN_STROKES`
        (whose split clearance is
        :func:`~nf_metro.layout.routing.invariants.check_no_same_line_parallel_descents`'s),
        :attr:`~CorridorRule.OWN_RETURN`
        (:func:`~nf_metro.layout.geometry.cotravelling_lane_clearance`) or
        :attr:`~CorridorRule.RUNWAY`."""
        need = BUNDLE_TO_BUNDLE_CLEARANCE
        why = CorridorWhy(CorridorRule.BUNDLE)
        if low.right == high.right:
            if shared := {e.line for e in low_members} & {e.line for e in high_members}:
                need = max(
                    need,
                    2 * self.radius,
                    EDGE_TO_BUNDLE_CLEARANCE + SAME_COORD_TOLERANCE,
                )
                if need > BUNDLE_TO_BUNDLE_CLEARANCE:
                    why = CorridorWhy(CorridorRule.OWN_STROKES, tuple(sorted(shared)))
            return need, why
        offset = {
            ref: block.offset_steps(lane) * self.pitch
            for block in (low, high)
            for lane in block.lanes
            for ref in lane.legs
        }
        width = low.width_steps * self.pitch
        own_return = cotravelling_lane_clearance(
            same_line=True, counter_running=True, curve_radius=self.radius
        )
        for a in low_members:
            for b in high_members:
                if a.line != b.line or a.edge == b.edge:
                    continue
                binds = self.runway_binds(a, b, 1) or self.runway_binds(b, a, -1)
                inner = (width - offset[(a.edge, a.leg)]) + offset[(b.edge, b.leg)]
                term = (2 * self.radius if binds else own_return) - inner
                if term > need:
                    need = term
                    rule = CorridorRule.RUNWAY if binds else CorridorRule.OWN_RETURN
                    why = CorridorWhy(rule, (a.line,))
        return need, why

    def spacing_why(
        self,
        a: Sequence[Entry],
        b: Sequence[Entry],
        gap: tuple[float, CorridorWhy],
        fork: bool,
    ) -> tuple[float, CorridorWhy]:
        """What two neighbouring blocks owe each other, by what the pair is,
        and the rule that set it.

        A block with a leg in a strip no grid boundary parts
        (:meth:`parted`) stands between walls no widening moves apart.  Two
        such blocks owe *gap*, or nothing where they are a *fork*
        (:attr:`~CorridorRule.FORK`).  Every other pair owes its turns room
        as well (:meth:`corner_gap`), and the corridor stage widens the gap
        that is short of it, save for :attr:`~CorridorRule.ONE_FAN`."""
        if self.walled(a) and self.walled(b):
            return (0.0, CorridorWhy(CorridorRule.FORK)) if fork else gap
        if fork and self.one_fan(a, b):
            return 0.0, CorridorWhy(CorridorRule.ONE_FAN)
        corner = self.corner_gap(a, b)
        return (corner, CorridorWhy(CorridorRule.CORNER)) if corner > gap[0] else gap

    def one_fan(self, a: Sequence[Entry], b: Sequence[Entry]) -> bool:
        """Whether every run of *a* and *b* is the riser an arm of one fork
        turns off that fork's lead into, in the gap the fan turns in
        (:attr:`EdgeInput.turn`), those of *a* to one side of the lead and
        those of *b* to the other, and no line has a riser on both sides: no
        corner of the one then meets a corner of the other."""
        turns = {e.edge: e.turn for e, _ in self.inputs.runs}
        if not {x.key.travel for x in a}.isdisjoint(y.key.travel for y in b):
            return False
        if not {x.line for x in a}.isdisjoint(y.line for y in b):
            return False
        return len({x.edge[0] for x in (*a, *b)}) == 1 and all(
            x.run <= 1 and self.folded[x.edge][x.run].lateral == ("gap", turns[x.edge])
            for x in (*a, *b)
        )

    def walled(self, members: Sequence[Entry]) -> bool:
        """Whether any of *members* has a leg in a strip no grid boundary
        parts (:meth:`parted`): it stands between walls no widening moves."""
        return any(not self.parted(e.strip) for e in members)

    def lane_span(self, members: Sequence[Entry]) -> Interval:
        """The usable stretch the lane of *members* shares, as its seat reads
        it.  Between walls no widening moves (:meth:`walled`) it is the room
        the lane has.  Elsewhere the corridor stage widens a gap short of
        room, so a stretch empty within one strip says only where the lane
        lies there.  Two strips whose stretches lie apart are short of room
        in neither gap, so across them the lane's stretch stays empty."""
        if self.walled(members):
            return reduce(_cap, (self.interval(e) for e in members))
        by_strip: dict[Strip, list[Interval]] = defaultdict(list)
        for e in members:
            by_strip[e.strip].append(self.interval(e))
        return reduce(_cap, (_placed(reduce(_cap, s)) for s in by_strip.values()))

    def low_by_room(
        self,
        a: SeatBlock,
        a_members: Sequence[Entry],
        b: SeatBlock,
        b_members: Sequence[Entry],
    ) -> bool | None:
        """Whether *a* lies low of *b* by :attr:`~CorridorRule.ROOM`
        (:meth:`room_middle`), ``None`` where the rooms state no order: only
        blocks :meth:`gap_why` owes one spacing whichever lies low, those that
        travel the same way or share no line."""
        if a.right != b.right and not {e.line for e in a_members}.isdisjoint(
            e.line for e in b_members
        ):
            return None
        if not (self.walled(a_members) and self.walled(b_members)):
            return None
        room_a, room_b = self.room_middle(a), self.room_middle(b)
        if (
            room_a is None
            or room_b is None
            or abs(room_a - room_b) <= SAME_COORD_TOLERANCE
        ):
            return None
        return room_a < room_b

    def room_middle(self, block: SeatBlock) -> float | None:
        """The middle of the places *block* may take on the stage's boxes,
        both its margins kept inside its walls and port cuts; ``None``
        where it is pinned or a side of that room is open.

        Ordering two blocks by these middles, :attr:`~CorridorRule.ROOM`,
        leaves them the most room: where either order has a layout for the
        two, that one has."""
        limits = group_limits(
            SeatGroup((block,), ()),
            self.inputs.boxes,
            self.inputs.lanes,
            self.pitch,
            self.clearance,
        )
        (lo,), (hi,) = limits.inner()
        if limits.pins[0] is not None or math.isinf(lo) or math.isinf(hi):
            return None
        return (lo + hi + block.width_steps * self.pitch) / 2

    def parted(self, strip: Strip) -> bool:
        """Whether a grid boundary parts *strip*'s two sides: every section
        of its high side starts, on its lateral axis, past every section of
        its low side, so a widening at that boundary carries the one side
        off the other.  A strip open on one side has no wall to carry."""
        axis, low, high = strip
        at = 0 if axis == "x" else 1
        starts = self.inputs.starts
        return not (low and high) or (
            max(starts[s][at] for s in low) < min(starts[s][at] for s in high)
        )

    def corner_gap(self, a: Sequence[Entry], b: Sequence[Entry]) -> float:
        """What two neighbouring blocks keep where the strip has it: B, or
        :attr:`~CorridorRule.CORNER` (:meth:`crosses_corner`,
        :meth:`passes_corner`, :meth:`turns_face_away`)."""
        if self.crosses_corner(a, b) or self.passes_corner(a, b):
            return BUNDLE_TO_BUNDLE_CLEARANCE + self.radius
        if not self.beside(a, b) and (
            any(x.strip == y.strip and entries_meet(x, y) for x in a for y in b)
            or (self.turn_at_meeting(a, b) and not self.turns_face_away(a, b))
            or (self.turn_at_meeting(b, a) and not self.turns_face_away(b, a))
        ):
            return BUNDLE_TO_BUNDLE_CLEARANCE + self.radius
        return BUNDLE_TO_BUNDLE_CLEARANCE

    def turns_face_away(
        self, enders: Sequence[Entry], starters: Sequence[Entry]
    ) -> bool:
        """Whether every place a run of *enders* turns at one gap point with a
        run of *starters* (:meth:`meetings`) has the two turns facing away:
        the strip they turn through holds the two travels, and the stage's
        order statements put the ender's lane on the side it came from there
        (:meth:`stated_low`), so neither run reaches past the other's turn."""
        found = False
        for x, _y, ex, ey in self.meetings(enders, starters):
            low = self.stated_low(ex, ey)
            if low is None or ex.travel == ey.travel or low != (x.travel > 0):
                return False
            found = True
        return found

    def stated_low(self, a: Entry, b: Entry) -> bool | None:
        """Whether the block holding *a* lies below the one holding *b* by a
        chain of the stage's order statements between the two; ``None``
        where no chain orders them."""
        members, below = self.stated
        i, j = (
            next((k for k, held in enumerate(members) if e in held), None)
            for e in (a, b)
        )
        if i is None or j is None or i == j:
            return None
        if below(i, j):
            return True
        if below(j, i):
            return False
        return None

    def runway_binds(self, joiner: Entry, leaver: Entry, leave_minus_join: int) -> bool:
        """Whether *joiner*'s run ends on a straight *leaver*'s run starts
        from, with the leave after the join along the straight's travel;
        *leave_minus_join* is the sign of the leaver's seat less the
        joiner's."""
        side = joiner.run_end.side
        if not side:
            return False
        if not self.end_straights(joiner) & self.start_straights(leaver):
            return False
        return leave_minus_join * side > 0

    def start_straights(self, e: Entry) -> set[tuple[Any, ...]]:
        out: set[tuple[Any, ...]] = set()
        if e.run_start.side and e.run_start.pos[1] is not None:
            out.add(("pos", e.run_start.pos, -e.run_start.side))
        previous = self.run_entries.get((e.edge, e.run - 1))
        if previous:
            last = previous[-1]
            out.add(("lane", self.lane_root[(last.edge, last.leg)]))
        return out

    def end_straights(self, e: Entry) -> set[tuple[Any, ...]]:
        out: set[tuple[Any, ...]] = set()
        if e.run_end.side and e.run_end.pos[1] is not None:
            out.add(("pos", e.run_end.pos, e.run_end.side))
        following = self.run_entries.get((e.edge, e.run + 1))
        if following:
            first = following[0]
            out.add(("lane", self.lane_root[(first.edge, first.leg)]))
        runs = self.folded[e.edge]
        last = runs[e.run]
        if e.run == len(runs) - 1 and last.stop:
            for edge, sibling in self.folded.items():
                if edge == e.edge or edge[1:] != e.edge[1:]:
                    continue
                for r, run in enumerate(sibling):
                    if run.axis == last.axis or run.lateral != last.end:
                        continue
                    for x in self.run_entries.get((edge, r), ()):
                        out.add(("lane", self.lane_root[(x.edge, x.leg)]))
        return out


def share_lane(
    a: Entry,
    b: Entry,
    span_a: Interval,
    span_b: Interval,
    hangs: Mapping[str, str] = MappingProxyType({}),
    walled_alike: bool = True,
) -> bool:
    """Whether two legs of one line in one key share a lane: one
    connection's, or legs that do not part again (:func:`parts`), neither a
    detour the other leads out (:func:`detours_short_of`), with equal
    usable stretches bounded by the same turns' boxes (*walled_alike*), or
    leaving one fork or feeding one target with stretches that meet."""
    if a.edge == b.edge:
        return True
    if (
        parts(a, b, hangs)
        or detours_short_of(a, span_a, span_b)
        or detours_short_of(b, span_b, span_a)
    ):
        return False
    if walled_alike and _same(span_a, span_b):
        return True
    return (a.edge[0] == b.edge[0] or a.edge[1] == b.edge[1]) and _meets(span_a, span_b)


def parts(a: Entry, b: Entry, hangs: Mapping[str, str]) -> bool:
    """Whether two legs of one line from different sources feed one target
    port (a merge junction counts as its port) yet end apart: one would join
    the other's lane and leave it again, which is not one stroke."""
    return (
        a.edge[0] != b.edge[0]
        and hangs.get(a.edge[1], a.edge[1]) == hangs.get(b.edge[1], b.edge[1])
        and not (a.end.side == b.end.side and compare(a.end.pos, b.end.pos) == 0)
    )


def detours_short_of(a: Entry, span_a: Interval, span_b: Interval) -> bool:
    """Whether *a* is a detour that passes what it goes round on a track
    nearer than any the stretch *span_b* holds.  A detour leaves its grid row
    and comes back to it directly past the sections between its own two ends:
    on a lane further out it would cover the difference once out and once
    back."""
    side = _is_loop(a)
    if not a.detour or not side:
        return False
    near_a, near_b = (span[0 if side < 0 else 1] for span in (span_a, span_b))
    return (near_a - near_b) * side > SAME_COORD_TOLERANCE


def entries_overlap(a: Entry, b: Entry, touch: bool = False) -> bool:
    """Whether *a* and *b* share a stretch along their strip; with *touch*,
    meeting at one end (or an undecidable comparison) counts."""
    (a0, a1), (b0, b1) = _Rule.span(a), _Rule.span(b)
    x, y = compare(a1, b0), compare(b1, a0)
    if touch:
        return x is None or y is None or (x >= 0 and y >= 0)
    return x is not None and y is not None and x > 0 and y > 0


def entries_meet(a: Entry, b: Entry) -> bool:
    """Whether *a* and *b* run beside one another along their strip or one
    ends where the other starts, by decided comparisons only."""
    (a0, a1), (b0, b1) = _Rule.span(a), _Rule.span(b)
    x, y = compare(a1, b0), compare(b1, a0)
    return x is not None and y is not None and x >= 0 and y >= 0


def corridor_seats(
    inputs: OrderInputs,
    orders: CorridorOrders,
    *,
    pitch: float,
    radius: float,
    clearance: float,
) -> CorridorSeats:
    """Every corridor leg's lane, block and group, decided from *inputs* and
    *orders* at the corridor stage: one line's legs of one key share a lane
    where their usable stretches are equal or they leave one fork or feed
    one target with stretches that meet; a channel's lanes merge its keys'
    orders; a block holds lanes at *pitch* and never one line twice; blocks
    of a strip lie B apart, further where one line's two strokes need it
    (:meth:`_Seating.gap_why`), centred where a block runs through and at
    *clearance* from the boxes its loops round."""
    return _Seating(inputs, orders, pitch, radius).build(clearance)


@dataclass(frozen=True)
class SeatInputs:
    """What placing seats reads: the section boxes and each line's lane at
    each pin node."""

    boxes: Mapping[str, Box]
    lanes: Mapping[PinLane, float]


@dataclass(frozen=True)
class CorridorRecord:
    """The corridor stage's record: each connection's legs and how every leg
    seats (its lane and block); the coordinates are placed per routing pass
    against its live boxes."""

    membership: CorridorMembership
    crossings: tuple[CorridorCrossing, ...]
    """Where the stage's rule crosses two lines, each at its corner: the
    tuple :attr:`orders` holds."""
    seats: CorridorSeats
    runs: Mapping[EdgeKey, tuple[RunLegs, ...]]
    """Each connection's runs in travel order, its in-gap jogs folded where
    one lateral holds both sides: the runs its route draws."""
    stage: SeatInputs
    """The placement the stage read, which names the pin nodes."""
    orders: CorridorOrders = field(compare=False)
    """The orders the seats were decided from, each entry naming its rule."""

    def run_legs(self, edge: EdgeKey, run: int) -> tuple[int, ...]:
        """The indices among *edge*'s legs of the legs of its run *run*."""
        return flat_legs(self.runs[edge])[1][run]

    def place(self, inputs: SeatInputs) -> Mapping[LaneRef, float]:
        """Every leg's seat against the placement *inputs* of one routing
        pass: a function of the record and *inputs* alone, so equal inputs
        give equal seats."""
        return MappingProxyType(self.seats.seats(inputs.boxes, inputs.lanes))


def pin_lanes(ctx: _RoutingCtx, pins: Iterable[str]) -> dict[PinLane, float]:
    """Each line's lane at each of the pin nodes *pins*, across a run of
    each axis the node states one on
    (:func:`~nf_metro.layout.routing.perp.node_lane`).  A merge junction's
    lanes are its entry port's, where the port states one: its runs land on
    that port; a run across the port's own axis lands on the junction."""
    from nf_metro.layout.routing.perp import node_lane

    graph = ctx.graph
    out: dict[PinLane, float] = {}
    for node in sorted(pins):
        if node not in graph.stations:
            continue
        lane_node = ctx.merge.entry_port_for.get(node, node)
        for line in graph.station_lines(node):
            for axis in "xy":
                lane = node_lane(ctx, lane_node, line, axis)
                if lane is None and lane_node != node:
                    lane = node_lane(ctx, node, line, axis)
                if lane is not None:
                    out[(node, line, axis)] = lane
        station = graph.stations[node]
        out[(node, "@", "x")] = station.x
        out[(node, "@", "y")] = station.y
    return out


def seat_inputs(ctx: _RoutingCtx, pins: Iterable[str]) -> SeatInputs:
    """*ctx*'s placement as seats read it, for pin nodes *pins*."""
    return SeatInputs(dict(boxes_of(ctx.graph)), pin_lanes(ctx, pins))


def corridor_record(
    ctx: _RoutingCtx, paths: Mapping[EdgeKey, CorridorPath]
) -> CorridorRecord:
    """The record of the decided *paths*, read once in the corridor stage's
    routing context *ctx*."""
    inputs = order_inputs(ctx, paths)
    orders = orders_of(inputs)
    seats = corridor_seats(
        inputs,
        orders,
        pitch=ctx.offset_step,
        radius=ctx.curve_radius,
        clearance=bypass_clearance(),
    )
    folded = MappingProxyType(
        {
            e.edge: tuple(fold_jogs(e, runs, inputs.boxes, inputs.coordinates))
            for e, runs in inputs.runs
        }
    )
    return CorridorRecord(
        invert_legs({e.edge: flat_legs(runs)[0] for e, runs in inputs.runs}),
        orders.crossings,
        seats,
        folded,
        seat_inputs(ctx, inputs.pins),
        orders,
    )
