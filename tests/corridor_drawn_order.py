"""The order a render draws its corridor legs in.

The drawn side of ``test_corridor_order.py``: every corridor leg read from
the drawn polylines through :mod:`corridor_membership_oracle`, and, for each
two legs of distinct lines that run beside one another, which of them is
drawn on the other's travel-right.  It imports nothing from the order record
(:mod:`nf_metro.layout.corridor_order`) and states no rule.

Positions along a strip: a gap ``g`` (between bands ``g - 1`` and ``g``) has
rank ``2g``, band ``i`` rank ``2i + 1``; an end in a band carries its node's
coordinate along the strip, or the mate rank of the packed gap it turns in.
Two positions of one rank compare by coordinate (or mate rank); a coordinate
against a mate rank is undecidable.  Level means equal.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

import corridor_membership_oracle as oracle

EdgeKey = tuple[str, str, str]
Key = tuple[Any, ...]
"""``(axis, low, high, travel)``, travel ``+1`` toward higher coordinates."""
Strip = tuple[Any, ...]
"""``(axis, low, high)``."""
Pos = tuple[int, float | None, int | None]
"""``(rank, coordinate, mate rank)``."""


@dataclass(frozen=True)
class Entry:
    """One drawn corridor leg of one connection."""

    edge: EdgeKey
    ordinal: int
    """Index among the connection's corridor legs."""
    key: Key
    start: Pos
    end: Pos
    c: float | None = None
    """Drawn lateral coordinate."""

    @property
    def line(self) -> str:
        return self.edge[2]

    @property
    def strip(self) -> Strip:
        return self.key[:3]

    @property
    def travel(self) -> int:
        return int(self.key[3])


def cmp(p: Pos, q: Pos) -> int | None:
    """Order of *p* against *q* along a strip; ``None`` when undecidable."""
    if p[0] != q[0]:
        return 1 if p[0] > q[0] else -1
    if p[0] % 2 == 0:
        return 0
    if p[1] is not None and q[1] is not None:
        return (p[1] > q[1]) - (p[1] < q[1])
    if p[2] is not None and q[2] is not None:
        return (p[2] > q[2]) - (p[2] < q[2])
    if p[1] is None and q[1] is None and p[2] is None and q[2] is None:
        return 0
    return None


def _rank(pos: oracle.Position, band: int) -> tuple[int, int | None]:
    if pos[0] == "gap":
        return 2 * int(pos[1]), None
    if pos[0] == "pgap":
        return 2 * int(pos[1]) + 1, int(pos[3])
    return 2 * band + 1, None


def _jogless(runs: Sequence[Any]) -> list[Any]:
    """*runs* with each sideways jog that stays inside one gap folded into
    the runs it joins: the position model places a run by grid position, so
    two runs of one axis, travel and grid position either side of such a jog
    are one run."""
    out: list[Any] = []
    i = 0
    while i < len(runs):
        run, last = runs[i], i
        while last + 2 < len(runs):
            jog, after = runs[last + 1], runs[last + 2]
            if not (
                jog.axis not in ("d", run.axis)
                and jog.p0 == jog.p1
                and jog.p0 is not None
                and jog.p0[0] == "gap"
                and all(leg.kind != "corridor" for leg in jog.legs)
                and after.axis == run.axis
                and after.lateral == run.lateral
                and (after.a1 - after.a0) * (run.a1 - run.a0) > 0
            ):
                break
            legs = list(run.legs)
            for leg in after.legs:
                if (
                    legs
                    and legs[-1].kind == leg.kind == "corridor"
                    and legs[-1].key == leg.key
                ):
                    legs[-1] = replace(legs[-1], span=(legs[-1].span[0], leg.span[1]))
                else:
                    legs.append(leg)
            run = replace(run, a1=after.a1, p1=after.p1, legs=tuple(legs))
            last += 2
        out.append(run)
        i = last + 1
    return out


def drawn_entries(graph: Any, plan: Any, edges: set[EdgeKey]) -> list[Entry]:
    """Every corridor leg the render draws for *edges*, as an :class:`Entry`."""
    dm = oracle.drawn_map(graph, plan)
    grid = oracle.Grid(dm)
    out: list[Entry] = []
    for edge, poly in dm.routes:
        if edge not in edges:
            continue
        src = oracle._port_of(dm, grid, edge[0], poly[0])
        tgt = oracle._port_of(dm, grid, edge[1], poly[-1])
        runs = _jogless(oracle.edge_runs(grid, poly, src, tgt))
        n = len(runs)
        ordinal = 0
        for i, run in enumerate(runs):
            if run.axis == "d" or run.p0 is None or run.p1 is None:
                continue
            if all(leg.kind != "corridor" for leg in run.legs):
                continue
            along_axis = 1 if run.axis == "x" else 0

            def end(
                at_start: bool,
                band: int,
                run: Any = run,
                i: int = i,
                along_axis: int = along_axis,
            ) -> Pos:
                node = None
                if at_start and i <= 1:
                    node = edge[0]
                elif not at_start and i >= n - 2:
                    node = edge[1]
                rank, sub = _rank(run.p0 if at_start else run.p1, band)
                coord = None
                if rank % 2 and sub is None and node is not None:
                    st = plan.graph.stations.get(node)
                    coord = None if st is None else (st.x, st.y)[along_axis]
                return rank, coord, sub

            run_start = end(True, run.legs[0].span[0])
            run_end = end(False, run.legs[-1].span[1])
            for j, leg in enumerate(run.legs):
                if leg.kind != "corridor":
                    continue
                travel = int(leg.key[3])
                s0, s1 = leg.span
                start: Pos = (
                    run_start
                    if j == 0
                    else (2 * s0 if travel > 0 else 2 * s0 + 2, None, None)
                )
                stop: Pos = (
                    run_end
                    if j == len(run.legs) - 1
                    else (2 * s1 + 2 if travel > 0 else 2 * s1, None, None)
                )
                out.append(Entry(edge, ordinal, tuple(leg.key), start, stop, run.c))
                ordinal += 1
    return out


def _overlap(a: Entry, b: Entry) -> bool:
    (a0, a1), (b0, b1) = (
        (e.start, e.end) if e.travel > 0 else (e.end, e.start) for e in (a, b)
    )
    x, y = cmp(a1, b0), cmp(b1, a0)
    return x is not None and y is not None and x > 0 and y > 0


def drawn_relations(entries: Sequence[Entry]) -> dict[tuple[int, int], int]:
    """Per two entries of distinct lines that overlap along one strip (their
    indices, the earlier line name first), +1 where the first is drawn on its
    travel-right of the second, -1 on its travel-left, 0 on one coordinate."""
    by_strip: dict[Strip, list[int]] = defaultdict(list)
    for i, e in enumerate(entries):
        by_strip[e.strip].append(i)
    out: dict[tuple[int, int], int] = {}
    for idx in by_strip.values():
        for x in idx:
            for y in idx:
                a, b = entries[x], entries[y]
                if not (a.line < b.line and _overlap(a, b)):
                    continue
                if a.c is None or b.c is None:
                    out[(x, y)] = 0
                    continue
                travel_right = -a.travel if a.key[0] == "x" else a.travel
                d = (a.c - b.c) * travel_right
                out[(x, y)] = (d > 0) - (d < 0)
    return out
