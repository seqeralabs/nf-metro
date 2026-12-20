"""Corridor order: the lateral order of every corridor's lines.

The second half of the corridor stage's record, beside
:mod:`~nf_metro.layout.corridor_membership`, built from the stage's
stated inputs.  Nothing reads it.  It holds the gated fields of the order
record: per corridor key, the order of its items travel-left to travel-right
(``corridor_orders``); per strip holding both travels, the travel whose block
lies on the strip's low side (``gap_sides``); and every crossing the order
forces (``corridor_crossings``).  It holds no slot, seat, coordinate or
width.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import partial
from itertools import combinations
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple, TypeAlias

from nf_metro.layout.auto_layout import _topological_section_columns
from nf_metro.layout.constants import BUNDLE_TO_BUNDLE_CLEARANCE
from nf_metro.layout.corridor_membership import (
    Boundary,
    Box,
    CorridorEntry,
    CorridorKey,
    CorridorMembership,
    EdgeInput,
    Position,
    RunLegs,
    boxes_of,
    edge_inputs,
    edge_runs,
    flat_legs,
    grid_of,
    port_run,
)
from nf_metro.layout.lane_plan import lane_plan_of
from nf_metro.layout.port_order_plan import merge_relations
from nf_metro.layout.routing.common import Direction
from nf_metro.parser.model import FORK_JUNCTION_PREFIX, MERGE_JUNCTION_PREFIX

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
PinLane: TypeAlias = tuple[str, str, str]
"""A pin node, a line and the axis of a run across which the line's lane
there is read."""
"""A closed stretch of one lateral axis; an open side is infinite."""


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


@dataclass(frozen=True)
class CorridorCrossing:
    """Two lines (or, for a cycle break, a merge's stuck lines) crossing in
    corridor *key*; *corner* is the leg end the crossing lies at, ``None``
    for a cycle break."""

    key: CorridorKey
    lines: tuple[str, ...]
    corner: LegEnd | None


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
    if p[0] != q[0]:
        return _cmp(p[0], q[0])
    if p[0] % 2 == 0:
        return 0
    if p[1] is not None and q[1] is not None:
        return _cmp(p[1], q[1])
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
        return 2 * int(pos[1]), None, None
    if pos[0] == "pgap":
        return 2 * int(pos[1]) + 1, None, int(pos[3])
    return 2 * band + 1, coord, None


def _lateral_rank(pos: Position) -> int | None:
    if pos[0] == "gap":
        return 2 * int(pos[1])
    if pos[0] == "band":
        return 2 * int(pos[1]) + 1
    return None


def join_side(last: RunLegs, siblings: Iterable[Sequence[RunLegs]]) -> int:
    """The side a merge branch's *last* run turns to where it stops on the
    run of a sibling (a connection into the same merge junction) that
    passes its stop: that run's travel, or straight on where the sibling
    turns onto the branch's axis there."""
    at = _lateral_rank(last.lateral)
    for runs in siblings:
        for j, run in enumerate(runs):
            if run.axis == last.axis or run.lateral != last.end:
                continue
            lo, hi = _lateral_rank(run.start), _lateral_rank(run.end)
            if at is None or lo is None or hi is None:
                continue
            if not min(lo, hi) <= at <= max(lo, hi):
                continue
            turns = j + 1 < len(runs) and runs[j + 1].axis == last.axis
            return 0 if at == hi and turns else run.sign
    return 0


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
    return lo, hi


def fold_jogs(
    runs: Sequence[RunLegs], boxes: Mapping[str, Box] | None = None
) -> list[RunLegs]:
    """*runs* with each sideways jog that stays in one gap folded into the
    runs of one axis, travel and grid position either side of it: the
    position model places a run by grid position, so they are one run.
    Given the placed *boxes*, a jog folds only where the two runs' usable
    stretches meet, so one lateral can hold both."""
    out: list[RunLegs] = []
    i = 0
    while i < len(runs):
        run = runs[i]
        while i + 2 < len(runs):
            jog, after = runs[i + 1], runs[i + 2]
            if not (
                jog.axis != run.axis
                and jog.start == jog.end
                and jog.start[0] == "gap"
                and (after.axis, after.lateral, after.sign)
                == (run.axis, run.lateral, run.sign)
                and (
                    boxes is None
                    or _meets(
                        run_interval((run,), boxes), run_interval((after,), boxes)
                    )
                )
            ):
                break
            run = replace(
                run,
                end=after.end,
                legs=flat_legs((run, after))[0],
                stop=after.stop,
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
            xy = None if node is None else coordinates.get(node)
            coord = None if xy is None else xy[1 if run.axis == "x" else 0]
            return End(_rank(pos, band, coord), side, node)

        run_start = end(True, run.legs[0].span[0])
        run_end = end(False, run.legs[-1].span[1])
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


def order_inputs(
    ctx: _RoutingCtx, paths: Mapping[EdgeKey, CorridorPath]
) -> OrderInputs:
    """The record's inputs for the decided *paths*, read in the corridor
    stage's routing context *ctx*: the one read of node placement."""
    graph = ctx.graph
    grid = grid_of(graph)
    runs = tuple(
        (e, stated)
        for e in edge_inputs(ctx, paths, grid)
        if (stated := edge_runs(grid, e)) is not None
    )
    nodes = {node for e, _ in runs for node in e.edge[:2]}
    plan = lane_plan_of(graph)
    ranks = section_ranks(graph)
    pins = frozenset(
        node
        for node in nodes
        if node in graph.ports
        or node.startswith((FORK_JUNCTION_PREFIX, MERGE_JUNCTION_PREFIX))
    )
    orders = {node: order for node in nodes if (order := node_order(plan, node))}
    return OrderInputs(
        runs,
        MappingProxyType(
            {
                node: (graph.stations[node].x, graph.stations[node].y)
                for node in nodes
                if node in graph.stations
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
        boxes_of(graph),
        pins,
        MappingProxyType(pin_lanes(ctx, pins)),
    )


def corridor_entries(inputs: OrderInputs) -> list[Entry]:
    """Every corridor leg of *inputs*' runs, with its ends."""
    folded = [(e, fold_jogs(runs, inputs.boxes)) for e, runs in inputs.runs]
    into: dict[tuple[str, str], list[list[RunLegs]]] = defaultdict(list)
    for e, runs in folded:
        into[(e.edge[1], e.edge[2])].append(runs)
    out: list[Entry] = []
    for e, runs in folded:
        siblings = [r for r in into[(e.edge[1], e.edge[2])] if r is not runs]
        join = join_side(runs[-1], siblings) if runs and runs[-1].stop else 0
        out.extend(_run_entries(inputs.coordinates, e, runs, join))
    return out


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


class VoteKind(Enum):
    """The rule's vote kinds."""

    V1 = "V1"
    V1S = "V1s"
    V3 = "V3"
    V3C = "V3c"
    V3M = "V3m"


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


TurnTogether = Callable[[Entry, End, Entry, End], int]


def _all_votes(votes: Sequence[Vote]) -> int:
    return sum(v.relation for v in votes)


def _join_votes(votes: Sequence[Vote]) -> int:
    return sum(v.relation for v in votes if v.join)


def _first_section_votes(votes: Sequence[Vote]) -> int:
    first = min((v.rank for v in votes), default=0)
    return sum(v.relation for v in votes if v.rank == first)


TIERS: tuple[Callable[[Sequence[Vote]], int], ...] = (
    _all_votes,
    _join_votes,
    _first_section_votes,
)
"""T1 to T3: the first that is not zero decides a chain's relation by its
sign.  A chain all three leave at zero is T4: the merge orders its items by
line declaration order."""

_TIED_MARGIN = 0.5
"""The weight in the merge of a chain whose votes cancel: below that of any
chain T1 decides, whose margin is a whole number of votes."""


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
    ) -> None:
        self.entries = entries
        self.priority = priority
        self.rank_of = rank_of
        self.turn_together = turn_together
        self.index = {(e.edge, e.ordinal): i for i, e in enumerate(entries)}

    @staticmethod
    def span(e: Entry, run: bool = False) -> tuple[Pos, Pos]:
        a, b = (e.run_start, e.run_end) if run else (e.start, e.end)
        return (a.pos, b.pos) if e.travel > 0 else (b.pos, a.pos)

    def overlap(self, a: Entry, b: Entry, touch: bool = False) -> bool:
        return entries_overlap(a, b, touch)

    def items(self) -> list[Item]:
        """Each entry's item: a line's entries in one key that overlap or
        touch along it are one lane, ordered by where they start."""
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
                    if any(self.overlap(entries[i], entries[j], True) for j in g)
                ]
                groups = [g for g in groups if g not in hit] + [
                    [i] + [j for g in hit for j in g]
                ]
            groups.sort(key=lambda g: min(_start_key(entries[j]) for j in g))
            for visit, g in enumerate(groups):
                for j in g:
                    item[j] = (key, line, visit)
        return [it for it in item if it is not None]

    def cooccurrences(self) -> list[tuple[int, int]]:
        by_strip: dict[Strip, list[int]] = defaultdict(list)
        for i, e in enumerate(self.entries):
            by_strip[e.strip].append(i)
        return [
            (x, y)
            for idx in by_strip.values()
            for x in idx
            for y in idx
            if self.entries[x].line < self.entries[y].line
            and self.overlap(self.entries[x], self.entries[y])
        ]

    def chains(self, cos: Sequence[tuple[int, int]], item: Sequence[Item]) -> _Chains:
        """Union of each item pair's co-occurrences in one strip and of each
        link to the pair's co-occurrence in the next corridor both enter."""
        entries = self.entries
        sets = _UnionFind(len(cos))
        first: dict[tuple[Item, Item], int] = {}
        for k, (x, y) in enumerate(cos):
            sets.union(k, first.setdefault((item[x], item[y]), k))
        co_index = {pair: k for k, pair in enumerate(cos)}
        out = _Chains([], [])
        for k, (x, y) in enumerate(cos):
            a, b = entries[x], entries[y]
            for da in (-1, 1):
                for db in (-1, 1):
                    x2 = self.index.get((a.edge, a.ordinal + da))
                    y2 = self.index.get((b.edge, b.ordinal + db))
                    if x2 is None or y2 is None:
                        continue
                    strip = entries[x2].strip
                    if strip != entries[y2].strip or strip == a.strip:
                        continue
                    k2 = co_index.get((x2, y2))
                    if k2 is None:
                        continue
                    out.links.append((k, k2, a.end_ref(da < 0)))
                    sets.union(k, k2)
                    out.linked.add((k, x, da < 0))
                    out.linked.add((k, y, db < 0))
        out.root = [sets.find(k) for k in range(len(cos))]
        return out

    def votes(
        self, cos: Sequence[tuple[int, int]], linked: AbstractSet[tuple[int, int, bool]]
    ) -> dict[tuple[Any, ...], Vote]:
        votes: dict[tuple[Any, ...], Vote] = {}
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
                        and ea.node == eb.node
                        and ea.side == eb.side
                    ):
                        together.add(at_start)
            for xi, yi, pol in ((x, y, 1), (y, x, -1)):
                self._turn_votes(votes, k, a, xi, yi, pol, linked, together)
            for at_start, ea, eb in ((True, a.start, b.start), (False, a.end, b.end)):
                if (k, x, at_start) in linked or at_start not in together:
                    continue
                rel = self.turn_together(a, ea, b, eb)
                if rel:
                    vk = (a.line, ea.pos, a.strip, at_start, b.line, ea.side == 0)
                    votes.setdefault(
                        vk,
                        Vote(
                            k,
                            rel,
                            at_start,
                            self.rank_of(a.edge),
                            a.end_ref(at_start),
                            VoteKind.V1S if ea.side == 0 else VoteKind.V1,
                        ),
                    )
        return votes

    def _turn_votes(
        self,
        votes: dict[tuple[Any, ...], Vote],
        k: int,
        a: Entry,
        xi: int,
        yi: int,
        pol: int,
        linked: AbstractSet[tuple[int, int, bool]],
        together: AbstractSet[bool],
    ) -> None:
        xe, ye = self.entries[xi], self.entries[yi]
        counter = xe.travel != ye.travel
        lo, hi = self.span(ye, run=True)
        for at_start, e in ((True, xe.start), (False, xe.end)):
            if (k, xi, at_start) in linked or not e.side or at_start in together:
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
            vk: tuple[Any, ...] = (
                (xe.line, e.pos, a.strip, at_start, ye.line)
                if inside or within
                else ("meet", a.strip, e.pos, *sorted((xe.line, ye.line)))
            )
            votes.setdefault(
                vk,
                Vote(
                    k,
                    e.side * pol * travel_right(a.key),
                    at_start,
                    self.rank_of(xe.edge),
                    xe.end_ref(at_start),
                    VoteKind.V3 if inside else VoteKind.V3C if within else VoteKind.V3M,
                ),
            )

    @staticmethod
    def decide(
        roots: Sequence[int], votes: Mapping[tuple[Any, ...], Vote]
    ) -> tuple[dict[int, int], dict[int, float]]:
        """Per chain, its relation (0 undecided) and margin."""
        by_chain: dict[int, list[Vote]] = defaultdict(list)
        for vote in votes.values():
            by_chain[roots[vote.co]].append(vote)
        decision: dict[int, int] = {}
        margin: dict[int, float] = {}
        for chain in set(roots):
            vs = by_chain.get(chain, [])
            total = _all_votes(vs)
            margin[chain] = abs(total) if total else _TIED_MARGIN
            decision[chain] = next(
                (1 if t > 0 else -1 for tier in TIERS if (t := tier(vs))), 0
            )
        return decision, margin

    @staticmethod
    def relations(
        cos: Sequence[tuple[int, int]],
        item: Sequence[Item],
        roots: Sequence[int],
        decision: Mapping[int, int],
        margin: Mapping[int, float],
    ) -> dict[tuple[Item, Item], float]:
        """Each decided item pair's relation, weighted by its chain's margin
        once however often the pair co-occurs."""
        rels: dict[tuple[Item, Item], float] = {}
        for k, (x, y) in enumerate(cos):
            d = decision[roots[k]]
            if d:
                rels.setdefault((item[x], item[y]), d * margin[roots[k]])
        return rels

    def item_key(self, it: Item) -> tuple[Any, ...]:
        return (self.priority.get(it[1], 0), it[1], it[2])

    def orders(
        self,
        items: Mapping[CorridorKey, AbstractSet[Item]],
        rels: Mapping[tuple[Item, Item], float],
        on_cycle: Callable[[CorridorKey, AbstractSet[Item]], None],
    ) -> tuple[dict[CorridorKey, list[Item]], dict[Strip, Direction]]:
        """Per key, its items travel-left to travel-right; per two-way strip,
        its low side's travel."""
        orders: dict[CorridorKey, list[Item]] = {}
        for key in items:
            succ: dict[Item, set[Item]] = {it: set() for it in items[key]}
            weight: dict[tuple[Item, Item], float] = {}
            for (ia, ib), w in rels.items():
                if ia[0] == key and ib[0] == key and w:
                    before, after = (ib, ia) if w > 0 else (ia, ib)
                    succ[before].add(after)
                    weight[(before, after)] = abs(w)
            orders[key] = merge_relations(
                sorted(succ, key=self.item_key),
                succ,
                self.item_key,
                weight=weight,
                on_cycle=partial(on_cycle, key),
            )
        low: dict[Strip, Direction] = {}
        by_strip: dict[Strip, list[CorridorKey]] = defaultdict(list)
        for key in items:
            by_strip[(key.axis, key.low, key.high)].append(key)
        for strip, pair in by_strip.items():
            if len(pair) == 2:
                low[strip] = self._low_block(pair, orders, rels).travel
        return orders, low

    def _low_block(
        self,
        pair: Sequence[CorridorKey],
        orders: Mapping[CorridorKey, list[Item]],
        rels: Mapping[tuple[Item, Item], float],
    ) -> CorridorKey:
        score = 0.0
        for (ia, ib), w in rels.items():
            if ia[0] == ib[0] or ia[0] not in pair:
                continue
            low_a = (1 if w > 0 else -1) * travel_right(ia[0]) < 0
            score += abs(w) * (1 if low_a == (ia[0] == pair[0]) else -1)
        if score:
            return pair[0] if score > 0 else pair[1]
        lead = min((it for key in pair for it in orders[key]), key=self.item_key)[0]
        return lead if travel_right(lead) > 0 else next(k for k in pair if k != lead)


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

    def crossing(k: int, corner: LegEnd) -> CorridorCrossing:
        a, b = entries[cos[k][0]], entries[cos[k][1]]
        return CorridorCrossing(a.key, (a.line, b.line), corner)

    for vote in votes.values():
        if relation(vote.co) and relation(vote.co) != vote.relation:
            out.append(crossing(vote.co, vote.end))
    seen: set[tuple[int, int]] = set()
    for k1, k2, corner in chains.links:
        pair = (min(k1, k2), max(k1, k2))
        r1, r2 = relation(k1), relation(k2)
        if pair not in seen and r1 and r2 and r1 != r2:
            seen.add(pair)
            out.append(crossing(k1, corner))
    for parts in lane_splits(cos, chains):
        signs = [{relation(k) for k in part} - {0} for part in parts]
        found = next(
            (
                end
                for i, j in combinations(range(len(parts)), 2)
                if signs[i] | signs[j] == {1, -1}
                and not signs[i] & signs[j]
                and (end := _shared_end(entries, cos, parts[i], parts[j])) is not None
            ),
            None,
        )
        if found is not None:
            out.append(crossing(parts[0][0], found))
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


def _shared_end(
    entries: Sequence[Entry],
    cos: Sequence[tuple[int, int]],
    p: Sequence[int],
    q: Sequence[int],
) -> LegEnd | None:
    """Where the lanes of two parts of one chain part or join: on one side
    of the pair, distinct connections of one line leaving or reaching one
    node."""
    for side in (0, 1):
        for k in p:
            e = entries[cos[k][side]]
            for m in q:
                f = entries[cos[m][side]]
                if e.edge != f.edge and e.edge[0] == f.edge[0]:
                    return e.end_ref(True)
                if e.edge != f.edge and e.edge[1] == f.edge[1]:
                    return e.end_ref(False)
    return None


def decide_orders(
    entries: Sequence[Entry],
    priority: Mapping[str, int],
    rank_of: Callable[[EdgeKey], int],
    turn_together: TurnTogether,
) -> CorridorOrders:
    """The corridor orders of *entries* under the rule.

    **Positions along a strip.**  A gap ``g`` (between bands ``g - 1`` and
    ``g``) has rank ``2g``, band ``i`` rank ``2i + 1``.  An end in a band
    carries the placed coordinate of the node it stands at or turns one corner
    from, or the mate rank of the packed gap it turns in.  Two ends of one rank
    compare by coordinate (or mate rank); a coordinate against a mate rank is
    undecidable, and an undecidable comparison casts no vote.  Level is equal.

    **The rule**, per strip (one lateral axis between two facing boundaries,
    both travels):

    - *items*: a line's entries in one key that overlap or touch along it are
      one lane; its disjoint stretches are separate visits;
    - *co-occurrence*: two entries of distinct lines overlapping along the
      strip.  A *chain* joins the co-occurrences of one item pair in one strip,
      and links a co-occurrence to the pair's co-occurrence in the next
      corridor both connections enter; it holds one relation;
    - *votes*, at unlinked ends, each one crossing if violated: two lines
      turning together at one node keep its order round the corner (V1), or
      straight on (V1s); an end turning toward a side strictly inside the other
      line's run lies on that side (V3), also where level with a
      counter-runner's run (V3c) or meeting the other's run end from the
      opposite side (V3m);
    - a chain takes the relation violating the fewest votes (T1); on a tie,
      the join-end votes only (T2), then the votes of the line whose source
      section ranks first in the section DAG (T3); a tie left after that orders
      its items by line declaration order (T4);
    - per key one weighted topological merge of its items, each item pair's
      relation weighing its chain's margin once; where it is stuck, the item
      whose relations from those left weigh least goes next, a cycle
      crossing.  The strip's two travel blocks lie by their weighted relations;
      on a tie the block holding the first line lies on its own travel-left.

    Crossings are those of the order by one evaluator: each violated vote, each
    relation change across a chain link, and one per chain where a line's
    lanes part or join at one node across the other line; plus each cycle
    break.
    """
    rule = _Rule(entries, priority, rank_of, turn_together)
    item = rule.items()
    cos = rule.cooccurrences()
    chains = rule.chains(cos, item)
    votes = rule.votes(cos, chains.linked)
    decision, margin = rule.decide(chains.root, votes)
    rels = rule.relations(cos, item, chains.root, decision, margin)
    cycles: list[CorridorCrossing] = []
    key_items: dict[CorridorKey, set[Item]] = defaultdict(set)
    for it in item:
        key_items[it[0]].add(it)
    orders, low = rule.orders(
        key_items,
        rels,
        lambda key, left: cycles.append(
            CorridorCrossing(key, tuple(sorted({it[1] for it in left})), None)
        ),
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
                key: tuple(CorridorItem(it[1], tuple(members[it])) for it in seq)
                for key, seq in orders.items()
            }
        ),
        MappingProxyType(low),
        tuple(_crossings(rule, cos, chains, votes, relation) + cycles),
    )


def turn_together_of(
    node_orders: Mapping[str, Mapping[str, int]],
) -> TurnTogether:
    """The relation of two lines turning together at one node: their order
    there."""

    def turn_together(a: Entry, ea: End, b: Entry, eb: End) -> int:
        assert ea.node is not None
        order = node_orders.get(ea.node)
        if order is None or a.line not in order or b.line not in order:
            return 0
        return _cmp(order[a.line], order[b.line])

    return turn_together


def orders_of(inputs: OrderInputs) -> CorridorOrders:
    """The corridor orders *inputs* state."""
    return decide_orders(
        corridor_entries(inputs),
        inputs.priority,
        inputs.source_rank.__getitem__,
        turn_together_of(inputs.node_orders),
    )


def corridor_orders(
    ctx: _RoutingCtx, paths: Mapping[EdgeKey, CorridorPath]
) -> CorridorOrders:
    """The corridor orders of the decided *paths*, in the corridor stage's
    routing context *ctx*."""
    return orders_of(order_inputs(ctx, paths))


# ---------------------------------------------------------------------------
# Seats
# ---------------------------------------------------------------------------


def _meets(a: Interval, b: Interval) -> bool:
    return max(a[0], b[0]) <= min(a[1], b[1]) + _SEAT_TOLERANCE


def _same(a: Interval, b: Interval) -> bool:
    return all(
        x == y or abs(x - y) <= _SEAT_TOLERANCE for x, y in zip(a, b, strict=True)
    )


def _cap(a: Interval, b: Interval) -> Interval:
    return max(a[0], b[0]), min(a[1], b[1])


_SEAT_TOLERANCE = 0.5
"""Two placed coordinates closer than this are one."""

LaneRef: TypeAlias = "tuple[EdgeKey, int]"
"""A corridor leg: its connection and its index among the connection's legs."""


@dataclass(frozen=True)
class SeatLane:
    """One lane of a channel: one line's legs that hold one lateral across
    the channel's keys (step 2), with the strips and the pinned end that
    bound it and its index in its block (step 4)."""

    line: str
    legs: tuple[LaneRef, ...]
    strips: frozenset[Strip]
    pin: str | None
    index: int


@dataclass(frozen=True)
class SeatBlock:
    """Lanes of one channel and travel laid at one pitch (step 5).

    ``right`` is the screen sign of the block's travel-right side; ``hug`` the
    screen side of the boxes its runs round where every run is a loop, else
    0."""

    lanes: tuple[SeatLane, ...]
    right: int
    hug: int

    @property
    def width_steps(self) -> int:
        return max(lane.index for lane in self.lanes)

    def offset_steps(self, lane: SeatLane) -> int:
        """*lane*'s place, in pitches, up from the block's low edge."""
        return lane.index if self.right > 0 else self.width_steps - lane.index


@dataclass(frozen=True)
class SeatGroup:
    """Blocks sharing a stretch of one strip, low to high, and the spacing
    between each block and the next (step 6)."""

    blocks: tuple[SeatBlock, ...]
    gaps: tuple[float, ...]
    side: int = 0
    """The side an unpinned group lies against (step 6), decided on the
    stage's boxes: the boxes it hugs, or 0 where it centres."""


@dataclass(frozen=True)
class CorridorSeats:
    """Where every corridor leg sits across its strip: the lanes, blocks and
    groups decided at the corridor stage, placed against the boxes."""

    groups: tuple[SeatGroup, ...]
    pitch: float
    radius: float
    clearance: float
    """Where a block hugs boxes, its distance from them."""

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


class SeatError(RuntimeError):
    """The record states a seat no placement can hold."""


def pin_at(node: str, line: str, axis: str, lanes: Mapping[PinLane, float]) -> float:
    """Where *line* runs straight on from pin *node*, across a run of
    *axis*: its lane there."""
    lane = lanes.get((node, line, axis))
    if lane is None:
        raise SeatError(f"pin {node} states no {axis} lane for {line}")
    return lane


def lane_interval(
    lane: SeatLane,
    boxes: Mapping[str, Box],
    lanes: Mapping[PinLane, float],
    axis: str,
) -> Interval:
    """The stretch *lane* may sit in: a pinned lane's pin, else what all its
    strips leave free."""
    if lane.pin is not None:
        at = pin_at(lane.pin, lane.line, axis, lanes)
        return at, at
    lo, hi = -math.inf, math.inf
    for strip in lane.strips:
        lo, hi = _cap((lo, hi), strip_interval(strip, boxes))
    return lo, hi


def place_group(
    group: SeatGroup,
    boxes: Mapping[str, Box],
    lanes: Mapping[PinLane, float],
    pitch: float,
    clearance: float,
) -> list[tuple[SeatLane, float]]:
    """Each lane of *group* with its coordinate (steps 6 and 7)."""
    from nf_metro.layout.routing.common import centred_block_starts

    widths = [block.width_steps * pitch for block in group.blocks]
    intervals = block_intervals(group, boxes, lanes)
    starts: list[float | None] = [None] * len(group.blocks)
    for i, block in enumerate(group.blocks):
        pinned = next((lane for lane in block.lanes if lane.pin is not None), None)
        if pinned is not None:
            starts[i] = intervals[i][0] - block.offset_steps(pinned) * pitch
    if any(start is not None for start in starts):
        _fill_from_pins(starts, widths, group.gaps)
    elif group.side:
        _hug(starts, intervals, widths, group.gaps, clearance, group.side)
    else:
        lo, hi = -math.inf, math.inf
        for interval in intervals:
            lo, hi = _cap((lo, hi), interval)
        starts[0] = centred_block_starts(lo, hi, widths, group.gaps)[0]
        _fill_from_pins(starts, widths, group.gaps)
    out: list[tuple[SeatLane, float]] = []
    for i, block in enumerate(group.blocks):
        start = starts[i]
        assert start is not None
        out.extend(
            (lane, start + block.offset_steps(lane) * pitch) for lane in block.lanes
        )
    return out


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
            lo, hi = _cap((lo, hi), lane_interval(lane, boxes, lanes, axis))
        out.append((lo, hi))
    return out


def group_side(group: SeatGroup, intervals: Sequence[Interval]) -> int:
    """The side unpinned *group* lies against over its blocks' *intervals*."""
    lo, hi = -math.inf, math.inf
    for interval in intervals:
        lo, hi = _cap((lo, hi), interval)
    return _hug_side(lo, hi, {block.hug for block in group.blocks} - {0})


def seat_faults(
    seats: CorridorSeats, boxes: Mapping[str, Box], lanes: Mapping[PinLane, float]
) -> list[str]:
    """Where the seats placed against *boxes* break what the stage decided:
    a lane whose strips leave no stretch, a group whose blocks no longer
    share one, a group lying against another side, or a lane seated outside
    its usable stretch."""
    out: list[str] = []
    for group in seats.groups:
        axis = group_axis(group)
        names = sorted({lane.line for b in group.blocks for lane in b.lanes})
        intervals = block_intervals(group, boxes, lanes)
        running: Interval = (-math.inf, math.inf)
        for interval in intervals:
            running = _cap(running, interval)
        if running[0] > running[1] + _SEAT_TOLERANCE:
            out.append(f"group of {names} shares no stretch: {running}")
        pinned = any(lane.pin is not None for b in group.blocks for lane in b.lanes)
        if not pinned:
            try:
                side = group_side(group, intervals)
            except SeatError as ex:
                side = None
                out.append(f"group of {names}: {ex}")
            if side is not None and side != group.side:
                out.append(
                    f"group of {names} lies against side {side}, not {group.side}"
                )
        placed = place_group(group, boxes, lanes, seats.pitch, seats.clearance)
        for lane, at in placed:
            lo, hi = lane_interval(lane, boxes, lanes, axis)
            if not lo - _SEAT_TOLERANCE <= at <= hi + _SEAT_TOLERANCE:
                out.append(
                    f"lane of {lane.line} on {sorted(lane.strips)} seats at "
                    f"{at:.1f}, outside its usable stretch [{lo:.1f}, {hi:.1f}]"
                )
    return out


def _hug_side(lo: float, hi: float, hugs: AbstractSet[int]) -> int:
    """The side a group lies against: an open strip's closed side, else the
    side of the boxes its loops round, else none (it centres)."""
    if math.isinf(lo) and math.isinf(hi):
        raise SeatError("a group with no pin lies in a strip open on both sides")
    if math.isinf(hi):
        return -1
    if math.isinf(lo):
        return 1
    if len(hugs) > 1:
        raise SeatError("a group's loops round boxes on both its sides")
    return next(iter(hugs), 0)


def _hug(
    starts: list[float | None],
    intervals: Sequence[Interval],
    widths: Sequence[float],
    gaps: Sequence[float],
    clearance: float,
    side: int,
) -> None:
    """Lay a hugging group's blocks outward from its *side*: each at
    *clearance* from the boxes on that side of its own stretch, and at least
    its gap from the block before it."""
    order = range(len(starts)) if side < 0 else range(len(starts) - 1, -1, -1)
    prev: int | None = None
    for i in order:
        if side < 0:
            at = intervals[i][0] + clearance
            if prev is not None:
                before = starts[prev]
                assert before is not None
                at = max(at, before + widths[prev] + gaps[prev])
        else:
            at = intervals[i][1] - clearance - widths[i]
            if prev is not None:
                after = starts[prev]
                assert after is not None
                at = min(at, after - gaps[i] - widths[i])
        starts[i] = at
        prev = i


def _fill_from_pins(
    starts: list[float | None], widths: Sequence[float], gaps: Sequence[float]
) -> None:
    """Lay every unplaced block of a group at its gap from its placed
    neighbour, outward from the placed ones."""
    for i in range(1, len(starts)):
        before = starts[i - 1]
        if starts[i] is None and before is not None:
            starts[i] = before + widths[i - 1] + gaps[i - 1]
    for i in range(len(starts) - 2, -1, -1):
        after = starts[i + 1]
        if starts[i] is None and after is not None:
            starts[i] = after - gaps[i] - widths[i]


def _is_loop(e: Entry) -> int:
    """The side *e*'s run turns to at both ends, where it does, else 0."""
    side = e.run_start.side
    return side if side and side == e.run_end.side else 0


class _Seating:
    """The corridor stage's seat decisions over one map's entries."""

    def __init__(
        self, inputs: OrderInputs, orders: CorridorOrders, pitch: float, radius: float
    ) -> None:
        self.inputs = inputs
        self.orders = orders
        self.pitch = pitch
        self.radius = radius
        self.entries = corridor_entries(inputs)
        self.by_leg = {(e.edge, e.leg): e for e in self.entries}
        self.folded = {e.edge: fold_jogs(runs, inputs.boxes) for e, runs in inputs.runs}
        self.run_entries: dict[tuple[EdgeKey, int], list[Entry]] = defaultdict(list)
        for e in self.entries:
            self.run_entries[(e.edge, e.run)].append(e)
        self.run_strips = {
            run: frozenset(x.strip for x in members)
            for run, members in self.run_entries.items()
        }
        self.block_members: dict[int, list[Entry]] = {}
        self.lane_root: dict[LaneRef, int] = {}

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

    def interval(self, e: Entry) -> Interval:
        """Step 1: *e*'s usable stretch at the corridor stage."""
        node = self.pin(e)
        if node is not None:
            at = pin_at(node, e.line, e.key.axis, self.inputs.lanes)
            return at, at
        lo, hi = -math.inf, math.inf
        for strip in self.run_strips[(e.edge, e.run)]:
            lo, hi = _cap((lo, hi), strip_interval(strip, self.inputs.boxes))
        return lo, hi

    def key_lanes(self) -> dict[CorridorKey, list[list[Entry]]]:
        """Step 2: per key, its lanes travel-left to travel-right."""
        out: dict[CorridorKey, list[list[Entry]]] = {}
        for key, items in self.orders.orders.items():
            lanes: list[list[Entry]] = []
            for item in items:
                members = [self.by_leg[(c.edge, c.leg)] for c in item.entries]
                spans = [self.interval(e) for e in members]
                sets = _UnionFind(len(members))
                for i, j in combinations(range(len(members)), 2):
                    if share_lane(members[i], members[j], spans[i], spans[j]):
                        sets.union(i, j)
                groups: dict[int, list[int]] = defaultdict(list)
                for i in range(len(members)):
                    groups[sets.find(i)].append(i)
                found = []
                for idx in groups.values():
                    span = (-math.inf, math.inf)
                    for i in idx:
                        span = _cap(span, spans[i])
                    if span[0] > span[1] + _SEAT_TOLERANCE:
                        raise SeatError(
                            f"the lane of {item.line} in {key} holds legs "
                            "whose usable stretches do not meet"
                        )
                    found.append((span, [members[i] for i in idx]))
                found.sort(key=lambda f: f[0][0] * travel_right(key))
                lanes.extend(group for _span, group in found)
            out[key] = lanes
        return out

    def build(self, clearance: float) -> CorridorSeats:
        key_lanes = self.key_lanes()
        ids = [(key, i) for key, lanes in key_lanes.items() for i in range(len(lanes))]
        index = {lid: n for n, lid in enumerate(ids)}
        sets = _UnionFind(len(ids))
        lane_of: dict[LaneRef, int] = {}
        for key, lanes in key_lanes.items():
            for i, lane in enumerate(lanes):
                for e in lane:
                    lane_of[(e.edge, e.leg)] = index[(key, i)]
        for members in self.run_entries.values():
            for a, b in zip(members, members[1:], strict=False):
                sets.union(lane_of[(a.edge, a.leg)], lane_of[(b.edge, b.leg)])
        root = [sets.find(n) for n in range(len(ids))]
        members_of: dict[int, list[Entry]] = defaultdict(list)
        for key, lanes in key_lanes.items():
            for i, lane in enumerate(lanes):
                members_of[root[index[(key, i)]]].extend(lane)
        self.lane_root = {ref: root[n] for ref, n in lane_of.items()}
        channels: dict[int, set[int]] = defaultdict(set)
        key_root = {key: sets.find(index[(key, 0)]) for key in key_lanes}
        chan_sets = _UnionFind(len(ids))
        for r in members_of:
            for e in members_of[r]:
                chan_sets.union(r, key_root[e.key])
        for r in members_of:
            channels[chan_sets.find(r)].add(r)
        blocks: list[tuple[CorridorKey, SeatBlock, list[Interval]]] = []
        for channel in channels.values():
            ordered = self.channel_order(
                sorted(channel), key_lanes, index, root, members_of
            )
            blocks.extend(self.channel_blocks(ordered, members_of))
        return CorridorSeats(
            tuple(self.groups(blocks)), self.pitch, self.radius, clearance
        )

    def channel_order(
        self,
        lanes: list[int],
        key_lanes: Mapping[CorridorKey, list[list[Entry]]],
        index: Mapping[tuple[CorridorKey, int], int],
        root: Sequence[int],
        members_of: Mapping[int, list[Entry]],
    ) -> list[int]:
        """Step 3: the channel's lanes travel-left to travel-right, merging
        its keys' orders; two pinned lanes of one key take the order their
        pins force (T0)."""
        succ: dict[int, set[int]] = {r: set() for r in lanes}
        pins: dict[int, float] = {}
        for key, lanes_k in key_lanes.items():
            if root[index[(key, 0)]] not in succ:
                continue
            rs = [root[index[(key, i)]] for i in range(len(lanes_k))]
            for i, lane in enumerate(lanes_k):
                spans = {self.interval(e) for e in lane if self.pin(e) is not None}
                if spans:
                    pins[rs[i]] = next(iter(spans))[0] * travel_right(key)
            for i, j in combinations(range(len(rs)), 2):
                a, b = rs[i], rs[j]
                if a == b:
                    continue
                if a in pins and b in pins and abs(pins[a] - pins[b]) > _SEAT_TOLERANCE:
                    a, b = (a, b) if pins[a] < pins[b] else (b, a)
                succ[a].add(b)

        def lane_key(r: int) -> tuple[Any, ...]:
            line = members_of[r][0].line
            return (self.inputs.priority.get(line, 0), line, r)

        def cycle(left: AbstractSet[int]) -> None:
            raise SeatError(f"a channel's key orders cycle over {len(left)} lanes")

        return merge_relations(lanes, succ, lane_key, on_cycle=cycle)

    def channel_blocks(
        self, ordered: list[int], members_of: Mapping[int, list[Entry]]
    ) -> Iterator[tuple[CorridorKey, SeatBlock, list[Interval]]]:
        """Steps 4 and 5: the channel's blocks, each lane at its index."""
        open_blocks: list[tuple[Interval, list[int]]] = []
        for r in ordered:
            span = (-math.inf, math.inf)
            for e in members_of[r]:
                span = _cap(span, self.interval(e))
            line = members_of[r][0].line
            for b, (running, held) in enumerate(open_blocks):
                if _meets(running, span) and all(
                    members_of[h][0].line != line for h in held
                ):
                    open_blocks[b] = (_cap(running, span), [*held, r])
                    break
            else:
                open_blocks.append((span, [r]))
        for running, held in open_blocks:
            idx: list[int] = []
            for n, r in enumerate(held):
                earlier = [
                    idx[m]
                    for m in range(n)
                    if self.share_stretch(members_of[held[m]], members_of[r], True)
                ]
                idx.append(1 + max(earlier, default=-1))
            first = members_of[held[0]][0]
            loops = {_is_loop(e) for r in held for e in members_of[r]}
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
                )
                for n, r in enumerate(held)
            )
            hug = next(iter(loops)) if len(loops) == 1 else 0
            block = SeatBlock(lanes, travel_right(first.key), hug)
            self.block_members[id(block)] = [e for r in held for e in members_of[r]]
            yield first.key, block, [running]

    @staticmethod
    def share_stretch(a: Sequence[Entry], b: Sequence[Entry], touch: bool) -> bool:
        return any(
            x.key == y.key and entries_overlap(x, y, touch) for x in a for y in b
        )

    def groups(
        self, blocks: list[tuple[CorridorKey, SeatBlock, list[Interval]]]
    ) -> Iterator[SeatGroup]:
        """Step 6: blocks sharing a stretch of a strip, ordered across it,
        with the spacing each pair of neighbours needs."""
        n = len(blocks)
        members = [self.block_members[id(b)] for _k, b, _s in blocks]
        spans = [s[0] for _k, _b, s in blocks]
        sets = _UnionFind(n)
        before: dict[int, set[int]] = {i: set() for i in range(n)}
        for i, j in combinations(range(n), 2):
            (ki, _bi, _), (kj, _bj, _) = blocks[i], blocks[j]
            if ki.travel == kj.travel and ki.axis == kj.axis:
                if not self.share_stretch(members[i], members[j], True):
                    continue
                low = min((spans[i], i), (spans[j], j))[1]
            else:
                strip = self._shared_strip(members[i], members[j])
                if strip is None:
                    continue
                if not _meets(spans[i], spans[j]):
                    continue
                low_travel = self.orders.low_travel.get(strip)
                if low_travel is None:
                    continue
                low = i if ki.travel is low_travel else j
            sets.union(i, j)
            high = j if low == i else i
            before[low].add(high)
        comps: dict[int, list[int]] = defaultdict(list)
        for i in range(n):
            comps[sets.find(i)].append(i)
        for comp in comps.values():

            def cycle(left: AbstractSet[int]) -> None:
                raise SeatError(f"blocks of one strip order in a cycle ({len(left)})")

            order = merge_relations(
                sorted(comp),
                {i: before[i] & set(comp) for i in comp},
                lambda i: ((spans[i][0] + spans[i][1]) / 2, i),
                on_cycle=cycle,
            )
            for run in _clusters(order, spans):
                gaps = tuple(
                    self.gap(blocks[a][1], members[a], blocks[b][1], members[b])
                    for a, b in zip(run, run[1:], strict=False)
                )
                group = SeatGroup(tuple(blocks[i][1] for i in run), gaps)
                pinned = any(
                    lane.pin is not None for b in group.blocks for lane in b.lanes
                )
                yield (
                    group
                    if pinned
                    else replace(group, side=group_side(group, [spans[i] for i in run]))
                )

    def _shared_strip(self, a: Sequence[Entry], b: Sequence[Entry]) -> Strip | None:
        """The strip where two opposite-travel blocks' legs strictly overlap
        along it, if any."""
        for x in a:
            for y in b:
                if x.strip == y.strip and entries_overlap(x, y, False):
                    return x.strip
        return None

    def gap(
        self,
        low: SeatBlock,
        low_members: Sequence[Entry],
        high: SeatBlock,
        high_members: Sequence[Entry],
    ) -> float:
        """B between two neighbouring blocks, or more where one line's leg in
        one joins a straight its leg in the other leaves after it (H1): their
        corners then need 2 x the curve radius."""
        need = BUNDLE_TO_BUNDLE_CLEARANCE
        if low.right == high.right:
            return need
        offset = {
            ref: block.offset_steps(lane) * self.pitch
            for block in (low, high)
            for lane in block.lanes
            for ref in lane.legs
        }
        width = low.width_steps * self.pitch
        for a in low_members:
            for b in high_members:
                if a.line != b.line or a.edge == b.edge:
                    continue
                if self.runway_binds(a, b, 1) or self.runway_binds(b, a, -1):
                    inner = (width - offset[(a.edge, a.leg)]) + offset[(b.edge, b.leg)]
                    need = max(need, 2 * self.radius - inner)
        return need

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


def _clusters(order: Sequence[int], spans: Sequence[Interval]) -> list[list[int]]:
    """*order* cut where the next block's stretch leaves none in common with
    the blocks before it: blocks on disjoint stretches sit apart already."""
    out: list[list[int]] = []
    running: Interval = (-math.inf, math.inf)
    for i in order:
        if out and _meets(running, spans[i]):
            out[-1].append(i)
            running = _cap(running, spans[i])
        else:
            out.append([i])
            running = spans[i]
    return out


def share_lane(a: Entry, b: Entry, span_a: Interval, span_b: Interval) -> bool:
    """Step 2: whether two legs of one line in one key share a lane: one
    connection's, equal usable stretches, or leaving one fork or feeding one
    target with stretches that meet."""
    if a.edge == b.edge or _same(span_a, span_b):
        return True
    return (a.edge[0] == b.edge[0] or a.edge[1] == b.edge[1]) and _meets(span_a, span_b)


def entries_overlap(a: Entry, b: Entry, touch: bool = False) -> bool:
    """Whether *a* and *b* share a stretch along their strip; with *touch*,
    meeting at one end (or an undecidable comparison) counts."""
    (a0, a1), (b0, b1) = _Rule.span(a), _Rule.span(b)
    x, y = compare(a1, b0), compare(b1, a0)
    if touch:
        return x is None or y is None or (x >= 0 and y >= 0)
    return x is not None and y is not None and x > 0 and y > 0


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
    of a strip lie B apart (2 x *radius* where one line's corners would
    otherwise pinch), centred where a block runs through and at *clearance*
    from the boxes its loops round."""
    return _Seating(inputs, orders, pitch, radius).build(clearance)


@dataclass(frozen=True)
class SeatInputs:
    """What placing seats reads: the section boxes and each line's lane at
    each pin node."""

    boxes: Mapping[str, Box]
    lanes: Mapping[PinLane, float]


@dataclass(frozen=True)
class CorridorRecord:
    """The corridor stage's record: each connection's legs, every corridor's
    order and how every leg seats (its lane, block and the group's mode);
    the coordinates are placed per routing pass against its live boxes."""

    membership: CorridorMembership
    orders: CorridorOrders
    seats: CorridorSeats
    runs: Mapping[EdgeKey, tuple[RunLegs, ...]]
    """Each connection's runs in travel order, its in-gap jogs folded where
    one lateral holds both sides: the runs its route draws."""
    stage: SeatInputs
    """The placement the stage read, which names the pin nodes."""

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
    for node in pins:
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
    return out


def seat_inputs(ctx: _RoutingCtx, pins: Iterable[str]) -> SeatInputs:
    """*ctx*'s placement as seats read it, for pin nodes *pins*."""
    return SeatInputs(dict(boxes_of(ctx.graph)), pin_lanes(ctx, pins))


def corridor_record(
    ctx: _RoutingCtx, paths: Mapping[EdgeKey, CorridorPath]
) -> CorridorRecord:
    """The record of the decided *paths*, read once in the corridor stage's
    routing context *ctx*."""
    from nf_metro.layout.corridor_membership import corridor_membership
    from nf_metro.layout.pass_metrics import bypass_clearance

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
        {e.edge: tuple(fold_jogs(runs, inputs.boxes)) for e, runs in inputs.runs}
    )
    return CorridorRecord(
        corridor_membership(ctx, paths),
        orders,
        seats,
        folded,
        seat_inputs(ctx, inputs.pins),
    )
