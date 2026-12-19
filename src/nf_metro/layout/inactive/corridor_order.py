"""Corridor order: the lateral order of every corridor's lines.

The second half of the corridor stage's record, beside
:mod:`~nf_metro.layout.inactive.corridor_membership`, built from the stage's
stated inputs.  Nothing reads it.  It holds the gated fields of the order
record: per corridor key, the order of its items travel-left to travel-right
(``corridor_orders``); per strip holding both travels, the travel whose block
lies on the strip's low side (``gap_sides``); and every crossing the order
forces (``corridor_crossings``).  It holds no slot, seat, coordinate or
width.
"""

from __future__ import annotations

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
from nf_metro.layout.inactive.corridor_membership import (
    Boundary,
    CorridorEntry,
    CorridorKey,
    EdgeInput,
    Position,
    RunLegs,
    edge_inputs,
    edge_runs,
    flat_legs,
    grid_of,
    port_run,
)
from nf_metro.layout.lane_plan import lane_plan_of
from nf_metro.layout.port_order_plan import merge_relations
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


def fold_jogs(runs: Sequence[RunLegs]) -> list[RunLegs]:
    """*runs* with each sideways jog that stays in one gap folded into the
    runs of one axis, travel and grid position either side of it: the
    position model places a run by grid position, so they are one run."""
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
                and not jog.legs
                and (after.axis, after.lateral, after.sign)
                == (run.axis, run.lateral, run.sign)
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
    )


def corridor_entries(inputs: OrderInputs) -> list[Entry]:
    """Every corridor leg of *inputs*' runs, with its ends."""
    folded = [(e, fold_jogs(runs)) for e, runs in inputs.runs]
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
        (a0, a1), (b0, b1) = self.span(a), self.span(b)
        x, y = compare(a1, b0), compare(b1, a0)
        if touch:
            return x is None or y is None or (x >= 0 and y >= 0)
        return x is not None and y is not None and x > 0 and y > 0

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
