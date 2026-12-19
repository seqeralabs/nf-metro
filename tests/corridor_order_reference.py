"""The corridor order rule evaluated on a render's drawn routes.

The independent side of the corridor order census (``test_corridor_order.py``):
it states the rule of the order record
(:mod:`nf_metro.layout.inactive.corridor_order`) once more, on inputs read
from the drawn polylines through :mod:`corridor_membership_oracle`, and
imports nothing from the record.  The rule's inputs and the record's differ
only in provenance: the drawn legs, turns and node positions here, the decided
paths, the lane plan and the placement at the corridor stage there.

Positions along a strip: a gap ``g`` (between bands ``g - 1`` and ``g``) has
rank ``2g``, band ``i`` rank ``2i + 1``; an end in a band carries its node's
coordinate along the strip, or the mate rank of the packed gap it turns in.
Two positions of one rank compare by coordinate (or mate rank); a coordinate
against a mate rank is undecidable.  Level means equal.

Per strip (one lateral axis between two facing boundaries, both travels):

- a *co-occurrence* is two entries of distinct lines overlapping along it;
- a *chain* joins the co-occurrences of one item pair in one strip and links
  a co-occurrence to the pair's co-occurrence in the next corridor both
  connections enter; it holds one relation;
- *votes* at unlinked ends: two lines turning together at one node keep its
  order round the corner (V1, or straight on, V1s); an end turning toward a
  side strictly inside the other line's run lies on that side (V3), also
  where level with a counter-runner's run (V3c) or meeting the other's run
  end from the opposite side (V3m);
- a chain takes the relation violating the fewest votes (T1), on a tie the
  join-end votes only (T2), then the votes of the line whose source section
  ranks first in the section DAG (T3); a tie left after that orders its
  items by line declaration order (T4);
- per key one weighted topological merge of the items travel-left to
  travel-right, each item pair's relation weighing its chain's margin once;
  the two travel blocks of a strip lie by their weighted relations, on a tie
  with the block holding the first line on its own travel-left.

Crossings are counted with one evaluator for any order: each violated vote,
and each relation change across a chain link.
"""

from __future__ import annotations

import heapq
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

import corridor_membership_oracle as oracle

from nf_metro.graph_views import directed_graph, longest_path_layers

EdgeKey = tuple[str, str, str]
Key = tuple[Any, ...]
"""``(axis, low, high, travel)``, travel ``+1`` toward higher coordinates."""
Strip = tuple[Any, ...]
"""``(axis, low, high)``."""
Pos = tuple[int, float | None, int | None]
"""``(rank, coordinate, mate rank)``."""


@dataclass(frozen=True)
class End:
    """One end of an entry or a run."""

    pos: Pos
    side: int
    """Screen sign, on the strip's lateral axis, of the side the line turns
    to (an end) or comes from (a start); 0 straight on."""
    node: str | None = None
    """The route end the end stands at or turns one corner from."""
    lat: float | None = None
    """The drawn coordinate that orders two lines turning together at one
    node: the corner's along coordinate, or straight on the run's lateral."""


@dataclass(frozen=True)
class Entry:
    """One corridor leg of one connection."""

    edge: EdgeKey
    ordinal: int
    """Index among the connection's corridor legs."""
    key: Key
    start: End
    end: End
    run_start: End
    run_end: End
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


def _tr(key: Key) -> int:
    """Screen sign of the travel-right side of a key's travel."""
    return -int(key[3]) if key[0] == "x" else int(key[3])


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


# ---- drawn inputs


def _rank(pos: oracle.Position, band: int) -> tuple[int, int | None]:
    if pos[0] == "gap":
        return 2 * int(pos[1]), None
    if pos[0] == "pgap":
        return 2 * int(pos[1]) + 1, int(pos[3])
    return 2 * band + 1, None


def _jogless(
    runs: Sequence[Any],
) -> list[tuple[Any, int, int]]:
    """*runs* with each sideways jog that stays inside one gap folded into
    the runs it joins, as ``(run, first, last)`` drawn run indices: the
    position model places a run by grid position, so two runs of one axis,
    travel and grid position either side of such a jog are one run."""
    out: list[tuple[Any, int, int]] = []
    i = 0
    while i < len(runs):
        run, first, last = runs[i], i, i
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
        out.append((run, first, last))
        i = last + 1
    return out


def _node_xy(graph: Any, node: str) -> tuple[float, float] | None:
    st = graph.stations.get(node)
    return None if st is None else (st.x, st.y)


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
        raw = oracle._runs_of(poly)
        runs = _jogless(oracle.edge_runs(grid, poly, src, tgt))
        n = len(runs)
        ordinal = 0
        for i, (run, first, last) in enumerate(runs):
            if run.axis == "d" or run.p0 is None or run.p1 is None:
                continue
            keyed = [leg for leg in run.legs if leg.kind == "corridor"]
            if not keyed:
                continue
            lat_axis = 0 if run.axis == "x" else 1
            along_axis = 1 - lat_axis

            def side(nb: int, at_start: bool, c: float, run: Any = run) -> int:
                if not 0 <= nb < len(raw):
                    return 0
                r = raw[nb]
                if r[0] == "d":
                    pt = r[1] if at_start else r[2]
                    v = pt[0 if run.axis == "x" else 1]
                else:
                    v = r[2] if at_start else r[3]
                d = v - c
                return 0 if abs(d) <= oracle.TOL else (1 if d > 0 else -1)

            def end(
                at_start: bool,
                band: int,
                run: Any = run,
                i: int = i,
                first: int = first,
                last: int = last,
            ) -> End:
                pos = run.p0 if at_start else run.p1
                nb = first - 1 if at_start else last + 1
                node = None
                if at_start and i <= 1:
                    node = edge[0]
                elif not at_start and i >= n - 2:
                    node = edge[1]
                rank, sub = _rank(pos, band)
                coord = None
                if rank % 2 and sub is None and node is not None:
                    xy = _node_xy(plan.graph, node)
                    coord = None if xy is None else xy[along_axis]
                c = raw[first if at_start else last][1]
                s = side(nb, at_start, c)
                lat = (run.a0 if at_start else run.a1) if s else c
                return End((rank, coord, sub), s, node, lat)

            first_band = run.legs[0].span[0]
            last_band = run.legs[-1].span[1]
            run_start = end(True, first_band)
            run_end = end(False, last_band)
            for j, leg in enumerate(run.legs):
                if leg.kind != "corridor":
                    continue
                travel = int(leg.key[3])
                s0, s1 = leg.span
                start = (
                    run_start
                    if j == 0
                    else End((2 * s0 if travel > 0 else 2 * s0 + 2, None, None), 0)
                )
                stop = (
                    run_end
                    if j == len(run.legs) - 1
                    else End((2 * s1 + 2 if travel > 0 else 2 * s1, None, None), 0)
                )
                out.append(
                    Entry(
                        edge,
                        ordinal,
                        tuple(leg.key),
                        start,
                        stop,
                        run_start,
                        run_end,
                        run.c,
                    )
                )
                ordinal += 1
    return out


def source_section(graph: Any, node: str) -> str | None:
    """The section a connection leaving *node* leaves."""
    if node in graph.ports:
        return str(graph.ports[node].section_id)
    prefix = "__junction_"
    if node.startswith(prefix) and node[len(prefix) :] in graph.ports:
        return str(graph.ports[node[len(prefix) :]].section_id)
    st = graph.stations.get(node)
    return None if st is None else st.section_id


def section_ranks(graph: Any) -> dict[str, int]:
    """Each section's longest-path layer in the section DAG."""
    dag = graph.section_dag
    if dag is None:
        return {}
    order = list(graph.sections)
    edges = [
        (s, t) for s in order for t in sorted(dag.successors.get(s, ())) if t in order
    ]
    return longest_path_layers(directed_graph(order, edges), order)


# ---- the rule


@dataclass
class Result:
    """The rule's relations and crossings on one map."""

    pairs: dict[tuple[int, int], tuple[int, int]] = field(default_factory=dict)
    """Per co-occurrence (entry indices), (rule relation, drawn relation),
    each +1 where the first entry lies on its travel-right of the second."""
    drawn_crossings: int = 0
    rule_crossings: int = 0
    cycles: int = 0
    undecidable: int = 0
    hows: dict[str, int] = field(default_factory=dict)
    votes: list[tuple[Any, ...]] = field(default_factory=list)
    """Per vote: (co-occurrence, relation, join, rank, kind, chain)."""
    links: list[tuple[tuple[int, int], tuple[int, int]]] = field(default_factory=list)


Item = tuple[Key, tuple[str, int]]
"""A key and one ``(line, visit)`` of it."""


def drawn_v1(a: Entry, ea: End, b: Entry, eb: End, start: bool) -> int:
    """The drawn relation of *a* and *b* turning together at one node (or
    running straight on from it), +1 where *a* lies on its travel-right."""
    if ea.lat is None or eb.lat is None:
        return 0
    if ea.side == 0:
        assert a.c is not None and b.c is not None
        d = (a.c - b.c) * _tr(a.key)
    else:
        t = -ea.side if start else ea.side
        lead_vertical = a.key[0] != "x"
        d = (ea.lat - eb.lat) * (-t if lead_vertical else t)
    return (d > 0) - (d < 0)


class _Rule:
    def __init__(
        self,
        entries: Sequence[Entry],
        priority: Mapping[str, int],
        rank_of: Callable[[EdgeKey], int],
        v1: Callable[[Entry, End, Entry, End, bool], int],
    ) -> None:
        self.entries = entries
        self.priority = priority
        self.rank_of = rank_of
        self.v1 = v1
        self.undecided = 0
        self.index = {(e.edge, e.ordinal): i for i, e in enumerate(entries)}

    def c(self, p: Pos, q: Pos) -> int | None:
        out = cmp(p, q)
        if out is None:
            self.undecided += 1
        return out

    @staticmethod
    def span(e: Entry, run: bool = False) -> tuple[Pos, Pos]:
        a, b = (e.run_start, e.run_end) if run else (e.start, e.end)
        return (a.pos, b.pos) if e.travel > 0 else (b.pos, a.pos)

    def overlap(self, a: Entry, b: Entry, touch: bool = False) -> bool:
        """Whether *a* and *b* overlap along their strip; with *touch*, an
        undecidable or level meeting counts."""
        (a0, a1), (b0, b1) = self.span(a), self.span(b)
        x, y = self.c(a1, b0), self.c(b1, a0)
        if touch:
            return x is None or y is None or (x >= 0 and y >= 0)
        return x is not None and y is not None and x > 0 and y > 0

    # -- items and co-occurrences

    def items(self) -> dict[int, tuple[str, int]]:
        """A line's entries in one key that overlap or touch along it are
        one lane; its disjoint stretches are separate visits."""
        entries = self.entries
        by_key_line: dict[tuple[Key, str], list[int]] = defaultdict(list)
        for i, e in enumerate(entries):
            by_key_line[(e.key, e.line)].append(i)
        item: dict[int, tuple[str, int]] = {}
        for (_key, line), idx in by_key_line.items():
            groups: list[list[int]] = []
            for i in idx:
                hit = [
                    g
                    for g in groups
                    if any(self.overlap(entries[i], entries[j], True) for j in g)
                ]
                merged = [i] + [j for g in hit for j in g]
                groups = [g for g in groups if g not in hit] + [merged]
            groups.sort(key=lambda g: min(_sort_pos(entries[j]) for j in g))
            for n, g in enumerate(groups):
                for j in g:
                    item[j] = (line, n)
        return item

    def cooccurrences(self) -> list[tuple[int, int]]:
        by_strip: dict[Strip, list[int]] = defaultdict(list)
        for i, e in enumerate(self.entries):
            by_strip[e.strip].append(i)
        out = []
        for idx in by_strip.values():
            for x in idx:
                for y in idx:
                    a, b = self.entries[x], self.entries[y]
                    if a.line < b.line and self.overlap(a, b):
                        out.append((x, y))
        return out

    # -- chains

    def chains(
        self, cos: Sequence[tuple[int, int]], item: Mapping[int, tuple[str, int]]
    ) -> tuple[list[int], list[tuple[int, int]], set[tuple[int, int, str]]]:
        """Each co-occurrence's chain root, the links, and the linked ends."""
        entries = self.entries
        parent = list(range(len(cos)))

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        co_index = {pair: k for k, pair in enumerate(cos)}
        first_of: dict[tuple[Any, ...], int] = {}
        for k, (x, y) in enumerate(cos):
            ik = (entries[x].key, item[x], entries[y].key, item[y])
            if ik in first_of:
                parent[find(k)] = find(first_of[ik])
            else:
                first_of[ik] = k
        links: list[tuple[int, int]] = []
        linked: set[tuple[int, int, str]] = set()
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
                    links.append((k, k2))
                    parent[find(k)] = find(k2)
                    linked.add((k, x, "S" if da < 0 else "E"))
                    linked.add((k, y, "S" if db < 0 else "E"))
        return [find(k) for k in range(len(cos))], links, linked

    # -- votes

    def votes(
        self, cos: Sequence[tuple[int, int]], linked: set[tuple[int, int, str]]
    ) -> dict[tuple[Any, ...], tuple[int, int, bool, int, str]]:
        """Per vote: (co-occurrence, relation, join end, rank, kind)."""
        votes: dict[tuple[Any, ...], tuple[int, int, bool, int, str]] = {}
        for k, (x, y) in enumerate(cos):
            a, b = self.entries[x], self.entries[y]
            together: set[str] = set()
            if a.travel == b.travel:
                for tag, ea, eb in (("S", a.start, b.start), ("E", a.end, b.end)):
                    if (
                        ea.node is not None
                        and ea.node == eb.node
                        and ea.side == eb.side
                    ):
                        together.add(tag)
            for xi, yi, pol in ((x, y, 1), (y, x, -1)):
                self._turn_votes(votes, k, a, xi, yi, pol, linked, together)
            for tag, ea, eb in (("S", a.start, b.start), ("E", a.end, b.end)):
                if (k, x, tag) in linked or tag not in together:
                    continue
                rel = self.v1(a, ea, b, eb, tag == "S")
                if rel:
                    kind = "V1s" if ea.side == 0 else "V1"
                    vk = (a.line, ea.pos, a.strip, tag, b.line, kind)
                    votes.setdefault(
                        vk, (k, rel, tag == "S", self.rank_of(a.edge), kind)
                    )
        return votes

    def _turn_votes(
        self,
        votes: dict[tuple[Any, ...], tuple[int, int, bool, int, str]],
        k: int,
        a: Entry,
        xi: int,
        yi: int,
        pol: int,
        linked: set[tuple[int, int, str]],
        together: set[str],
    ) -> None:
        xe, ye = self.entries[xi], self.entries[yi]
        counter = xe.travel != ye.travel
        lo, hi = self.span(ye, run=True)
        for tag, e in (("S", xe.start), ("E", xe.end)):
            if (k, xi, tag) in linked or not e.side or tag in together:
                continue
            p = e.pos
            c_lo, c_hi = self.c(lo, p), self.c(p, hi)
            inside = c_lo == -1 and c_hi == -1
            within = (
                counter
                and c_lo is not None
                and c_hi is not None
                and c_lo <= 0
                and c_hi <= 0
            )
            meet = any(
                self.c(o.pos, p) == 0 and o.side and o.side != e.side
                for o in (ye.run_start, ye.run_end)
            )
            if not (inside or meet or within):
                continue
            rel = e.side * pol * _tr(a.key)
            kind = "V3" if inside else ("V3c" if within else "V3m")
            vk: tuple[Any, ...] = (
                ("meet", a.line, a.strip, p)
                if kind == "V3m"
                else (xe.line, p, a.strip, tag, ye.line)
            )
            if kind == "V3m":
                vk = (*vk, ye.line if pol == 1 else xe.line)
            votes.setdefault(vk, (k, rel, tag == "S", self.rank_of(xe.edge), kind))

    # -- decisions and orders

    @staticmethod
    def decide(
        roots: Sequence[int],
        votes: Mapping[tuple[Any, ...], tuple[int, int, bool, int, str]],
    ) -> tuple[dict[int, int], dict[int, float], dict[str, int]]:
        """Per chain root: relation, margin; and the count per tier."""
        chain_votes: dict[int, list[tuple[int, bool, int]]] = defaultdict(list)
        for k, rel, join, rank, _kind in votes.values():
            chain_votes[roots[k]].append((rel, join, rank))
        decision: dict[int, int] = {}
        margin: dict[int, float] = {}
        hows: dict[str, int] = defaultdict(int)
        for ch in sorted(set(roots)):
            vs = chain_votes.get(ch, [])
            s = sum(v[0] for v in vs)
            margin[ch] = abs(s) if s else 0.5
            sj = sum(v[0] for v in vs if v[1])
            mr = min((v[2] for v in vs), default=0)
            sr = sum(v[0] for v in vs if v[2] == mr)
            if not vs:
                decision[ch], how = 0, "none"
            elif s:
                forced = len({v[0] for v in vs}) > 1
                decision[ch], how = (1 if s > 0 else -1), ("T1" if forced else "agree")
            elif sj:
                decision[ch], how = (1 if sj > 0 else -1), "T2"
            elif sr:
                decision[ch], how = (1 if sr > 0 else -1), "T3"
            else:
                decision[ch], how = 0, "T4"
            hows[how] += 1
        return decision, margin, dict(hows)

    def item_key(self, it: Item) -> tuple[Any, ...]:
        line, visit = it[1]
        return (self.priority.get(line, 0), line, visit)

    def screen(
        self, item: Mapping[int, tuple[str, int]], rels: Mapping[Strip, Mapping]
    ) -> tuple[dict[Item, int], int]:
        """Each item's screen rank across its strip, low to high, and the
        number of cycle breaks."""
        key_items: dict[Key, set[tuple[str, int]]] = defaultdict(set)
        for i, e in enumerate(self.entries):
            key_items[e.key].add(item[i])
        screen: dict[Item, int] = {}
        cycles = 0
        for strip in sorted({e.strip for e in self.entries}, key=repr):
            keys = sorted({k for k in key_items if k[:3] == strip}, key=lambda k: k[3])
            strip_rels = rels.get(strip, {})
            orders: dict[Key, list[Item]] = {}
            for key in keys:
                succ: dict[Item, dict[Item, float]] = {
                    (key, it): {} for it in key_items[key]
                }
                for (ia, ib), w in strip_rels.items():
                    if ia[0] != key or ib[0] != key or not w:
                        continue
                    lo_, hi_ = (ib, ia) if w > 0 else (ia, ib)
                    succ[lo_][hi_] = succ[lo_].get(hi_, 0.0) + abs(w)
                orders[key], stuck = _kahn(
                    sorted(succ, key=self.item_key), succ, self.item_key
                )
                cycles += stuck
            if len(keys) == 2:
                keys = self._blocks(keys, orders, strip_rels)
            n = 0
            for key in keys:
                seq = orders[key] if _tr(key) > 0 else list(reversed(orders[key]))
                for it in seq:
                    screen[it] = n
                    n += 1
        return screen, cycles

    def _blocks(
        self,
        keys: list[Key],
        orders: Mapping[Key, list[Item]],
        rels: Mapping[tuple[Item, Item], float],
    ) -> list[Key]:
        """A strip's two travel keys, the low side's first."""
        score = 0.0
        for (ia, ib), w in rels.items():
            if ia[0] == ib[0]:
                continue
            low_a = (1 if w > 0 else -1) * _tr(ia[0]) < 0
            score += abs(w) * (1 if low_a == (ia[0] == keys[0]) else -1)
        if score:
            low = keys[0] if score > 0 else keys[1]
        else:
            lead = min((it for k in keys for it in orders[k]), key=self.item_key)
            low = lead[0] if _tr(lead[0]) > 0 else next(k for k in keys if k != lead[0])
        return [low] + [k for k in keys if k != low]


def evaluate(
    entries: Sequence[Entry],
    priority: Mapping[str, int],
    rank_of: Callable[[EdgeKey], int],
    v1: Callable[[Entry, End, Entry, End, bool], int] = drawn_v1,
) -> Result:
    """The rule on *entries*; *v1* gives the relation of two lines turning
    together at one node."""
    rule = _Rule(entries, priority, rank_of, v1)
    item = rule.items()
    cos = rule.cooccurrences()
    roots, links, linked = rule.chains(cos, item)
    votes = rule.votes(cos, linked)
    decision, margin, hows = rule.decide(roots, votes)
    rels: dict[Strip, dict[tuple[Item, Item], float]] = defaultdict(dict)
    weighed: set[tuple[int, Item, Item]] = set()
    for k, (x, y) in enumerate(cos):
        d = decision[roots[k]]
        a, b = entries[x], entries[y]
        pair = ((a.key, item[x]), (b.key, item[y]))
        if d and (roots[k], *pair) not in weighed:
            weighed.add((roots[k], *pair))
            rels[a.strip][pair] = d * margin[roots[k]]
    screen, cycles = rule.screen(item, rels)

    def rel_rule(k: int) -> int:
        x, y = cos[k]
        a, b = entries[x], entries[y]
        d = (screen[(a.key, item[x])] - screen[(b.key, item[y])]) * _tr(a.key)
        return (d > 0) - (d < 0)

    def rel_drawn(k: int) -> int:
        x, y = cos[k]
        a, b = entries[x], entries[y]
        if a.c is None or b.c is None:
            return 0
        d = (a.c - b.c) * _tr(a.key)
        return (d > 0) - (d < 0)

    splits = lane_splits(entries, cos, roots, links)

    def crossings(relf: Callable[[int], int]) -> int:
        n = sum(1 for k, rel, *_ in votes.values() if relf(k) and relf(k) != rel)
        for k1, k2 in {(min(link), max(link)) for link in links}:
            r1, r2 = relf(k1), relf(k2)
            if r1 and r2 and r1 != r2:
                n += 1
        for parts in splits:
            signs = [{relf(k) for k in part} - {0} for part in parts]
            n += any(
                {1, -1} <= signs[i] | signs[j]
                and not (signs[i] & signs[j])
                and _share_end(entries, cos, parts[i], parts[j])
                for i in range(len(parts))
                for j in range(i + 1, len(parts))
            )
        return n

    return Result(
        pairs={cos[k]: (rel_rule(k), rel_drawn(k)) for k in range(len(cos))},
        drawn_crossings=crossings(rel_drawn),
        rule_crossings=crossings(rel_rule),
        cycles=cycles,
        undecidable=rule.undecided,
        hows=hows,
        votes=[
            (cos[k], rel, j, r, kind, roots[k]) for k, rel, j, r, kind in votes.values()
        ],
        links=[(cos[k1], cos[k2]) for k1, k2 in links],
    )


def lane_splits(
    entries: Sequence[Entry],
    cos: Sequence[tuple[int, int]],
    roots: Sequence[int],
    links: Sequence[tuple[int, int]],
) -> list[list[list[int]]]:
    """Per chain of two or more link-joined parts, its parts: the
    co-occurrences one pair of drawn lanes holds along the links.  Parts of
    one chain whose relations differ are one line drawn on lanes either side
    of the other line."""
    parent = list(range(len(cos)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for k1, k2 in links:
        parent[find(k1)] = find(k2)
    chains: dict[int, dict[int, list[int]]] = defaultdict(lambda: defaultdict(list))
    for k in range(len(cos)):
        chains[roots[k]][find(k)].append(k)
    return [list(parts.values()) for parts in chains.values() if len(parts) > 1]


def _share_end(
    entries: Sequence[Entry],
    cos: Sequence[tuple[int, int]],
    p: Sequence[int],
    q: Sequence[int],
) -> bool:
    """Whether the lanes of two parts of one chain part at, or join at, one
    node: on one side of the pair, distinct connections of the line leaving
    one node or reaching one node.  Only then does the other line lie across
    the split."""
    for side in (0, 1):
        ep = {entries[cos[k][side]].edge for k in p}
        eq = {entries[cos[k][side]].edge for k in q}
        if any(e != f and (e[0] == f[0] or e[1] == f[1]) for e in ep for f in eq):
            return True
    return False


def _sort_pos(e: Entry) -> tuple[Any, ...]:
    p = e.start.pos if e.travel > 0 else e.end.pos
    return (p[0], p[1] if p[1] is not None else 0.0, p[2] or 0)


def _kahn(
    items: Sequence[Any],
    succ: Mapping[Any, Mapping[Any, float]],
    key: Callable[[Any], Any],
) -> tuple[list[Any], int]:
    """Topological merge, *key* deciding among ready items; stuck, the item
    whose unsatisfied incoming relations weigh least goes first."""
    indeg = dict.fromkeys(items, 0)
    for i in items:
        for j in succ[i]:
            indeg[j] += 1
    order = {i: n for n, i in enumerate(items)}
    heap = [(key(i), order[i], i) for i in items if indeg[i] == 0]
    heapq.heapify(heap)
    left = set(items)
    out: list[Any] = []
    stuck = 0
    while left:
        if not heap:
            stuck += 1
            pick = min(
                left,
                key=lambda i: (
                    sum(succ[j].get(i, 0.0) for j in left if j != i),
                    key(i),
                ),
            )
            heap = [(key(pick), order[pick], pick)]
        _, _, i = heapq.heappop(heap)
        if i not in left:
            continue
        left.discard(i)
        out.append(i)
        for j in succ[i]:
            indeg[j] -= 1
            if indeg[j] == 0 and j in left:
                heapq.heappush(heap, (key(j), order[j], j))
    return out, stuck
