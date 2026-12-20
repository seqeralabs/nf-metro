"""Corridor membership: the corridors each inter-section connection runs through.

A corridor is the free strip, inside one grid band, between two laterally
adjacent occupants of that band.  The band is a grid row for a vertical run and
a grid column for a horizontal one; an occupant is a section that draws its box
and whose cell range covers the band.  Packed cell-mates stand side by side, so
a vertical run between two of them faces each alone, while a horizontal run
passing a pack faces the whole cell.  No occupant on a side is the canvas
margin (:data:`MARGIN`); an empty cell is no boundary, the strip runs on through
it.

Each connection's decided :class:`~nf_metro.layout.corridor_plan.CorridorPath`
names its family, shape and level; with the grid cells, the port sides and
the sign of the difference of the connection's own two port coordinates, it
fixes the run sequence, which this module states as a tuple of legs in travel
order.  It records which strips a connection uses and in which travel, never
where inside a strip it sits.  :class:`CorridorMembership` inverts the legs
into per-corridor entries.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypeAlias

from nf_metro.layout.corridor_plan import CorridorLevel, CorridorShape
from nf_metro.layout.geometry import packed_section_visual_order
from nf_metro.layout.routing.common import Direction, section_header_top
from nf_metro.layout.routing.families import RouteFamilyId
from nf_metro.layout.routing.inter_section_handlers import _build_inter_facts
from nf_metro.layout.routing.offsets import _recorded_approach
from nf_metro.parser.model import FORK_JUNCTION_PREFIX, MERGE_JUNCTION_PREFIX, PortSide

if TYPE_CHECKING:
    from nf_metro.layout.corridor_plan import CorridorPath
    from nf_metro.layout.routing.context import _RoutingCtx
    from nf_metro.layout.routing.reserved_bands import EdgeKey
    from nf_metro.parser.model import MetroGraph

Boundary: TypeAlias = tuple[str, ...]
"""The occupant facing a strip on one side: one section, a whole packed cell
faced across, or :data:`MARGIN`."""

MARGIN: Boundary = ()

Box: TypeAlias = tuple[float, float, float, float]
"""A placed section box: its low x, low y, high x and high y."""


@dataclass(frozen=True)
class CorridorKey:
    """One corridor: lateral axis (``"x"`` for a vertical run), its two facing
    boundaries in increasing lateral order, and the travel along it."""

    axis: str
    low: Boundary
    high: Boundary
    travel: Direction


class LegKind(str, Enum):
    """What one leg of a run sequence passes."""

    CORRIDOR = "corridor"
    # Level with a box of its own band: the stub beside a port or a box it
    # passes the end of.
    BESIDE = "beside"


@dataclass(frozen=True)
class Leg:
    """One run's stretch over consecutive bands with one facing pair.

    ``span`` holds the first and last band in travel order.  A corridor leg
    has a ``key``; a leg beside a box names it in ``beside``.
    """

    kind: LegKind
    span: tuple[int, int]
    key: CorridorKey | None = None
    beside: str | None = None


@dataclass(frozen=True)
class CorridorEntry:
    """Leg *leg* of connection *edge*, over bands ``span`` of its corridor."""

    edge: EdgeKey
    leg: int
    span: tuple[int, int]


@dataclass(frozen=True)
class CorridorMembership:
    """Every connection's legs and, inverted, every corridor's entries."""

    legs: Mapping[EdgeKey, tuple[Leg, ...]]
    members: Mapping[CorridorKey, tuple[CorridorEntry, ...]]


def invert_legs(
    legs: Mapping[EdgeKey, tuple[Leg, ...]],
) -> CorridorMembership:
    """The membership whose per-corridor entries are exactly *legs*' corridor
    legs."""
    members: dict[CorridorKey, list[CorridorEntry]] = defaultdict(list)
    for edge, sequence in legs.items():
        for index, leg in enumerate(sequence):
            if leg.key is not None:
                members[leg.key].append(CorridorEntry(edge, index, leg.span))
    return CorridorMembership(
        MappingProxyType(dict(legs)),
        MappingProxyType({key: tuple(entries) for key, entries in members.items()}),
    )


# ---------------------------------------------------------------------------
# Grid structure
# ---------------------------------------------------------------------------

Span: TypeAlias = tuple[int, int]


@dataclass(frozen=True)
class GridCell:
    """A section's compressed grid span and, inside a pack, its rank."""

    cols: Span
    rows: Span
    occupant: bool
    pack: tuple[int, int, int, int] | None = None  # (col, row, rank, size)


class Grid:
    """The occupants of every band, from grid cells and packs alone.

    Grid indices no section stands on are compressed away: they hold no
    band and no gap of their own.
    """

    def __init__(
        self,
        cells: Mapping[str, tuple[Span, Span, bool]],
        packs: Mapping[tuple[int, int], tuple[str, ...]],
    ) -> None:
        used: dict[str, set[int]] = {"col": set(), "row": set()}
        for cols, rows, _occ in cells.values():
            used["col"].update(range(cols[0], cols[1] + 1))
            used["row"].update(range(rows[0], rows[1] + 1))
        self.indices = {k: tuple(sorted(v)) for k, v in used.items()}
        """Each axis's grid indices sections stand on, by band."""
        remap = {
            k: {old: new for new, old in enumerate(sorted(v))} for k, v in used.items()
        }

        def squeeze(k: str, span: Span) -> Span:
            return remap[k][span[0]], remap[k][span[1]]

        rank: dict[str, tuple[int, int, int, int]] = {}
        for (col, row), members in packs.items():
            present = [m for m in members if m in cells and cells[m][2]]
            for i, member in enumerate(present):
                rank[member] = (remap["col"][col], remap["row"][row], i, len(present))
        self.cells: dict[str, GridCell] = {
            sid: GridCell(
                squeeze("col", cols), squeeze("row", rows), occ, rank.get(sid)
            )
            for sid, (cols, rows, occ) in cells.items()
        }

    def lateral(self, sid: str, axis: str) -> Span:
        """*sid*'s span on the lateral axis of a run of *axis*."""
        cell = self.cells[sid]
        return cell.cols if axis == "x" else cell.rows

    def along(self, sid: str, axis: str) -> Span:
        """*sid*'s span on the along axis of a run of *axis*."""
        cell = self.cells[sid]
        return cell.rows if axis == "x" else cell.cols

    def packed(self, sid: str) -> bool:
        pack = self.cells[sid].pack
        return pack is not None and pack[3] > 1

    def occupants(self, axis: str, band: int) -> list[str]:
        return [
            sid
            for sid, cell in self.cells.items()
            if cell.occupant
            and self.along(sid, axis)[0] <= band <= self.along(sid, axis)[1]
        ]

    def _bound(self, axis: str, cands: list[str], last: bool) -> Boundary:
        if not cands:
            return MARGIN

        def reach(sid: str) -> int:
            span = self.lateral(sid, axis)
            return span[1] if last else -span[0]

        best = max(reach(s) for s in cands)
        cell = sorted(
            (s for s in cands if reach(s) == best),
            key=lambda s: (self.cells[s].pack or (0, 0, 0, 1))[2],
        )
        if axis == "x":
            return (cell[-1] if last else cell[0],)
        return tuple(cell)

    def facing(
        self, axis: str, pos: Position, band: int
    ) -> tuple[Boundary, Boundary] | str:
        """The facing pair of a run of *axis* at *pos* in *band*, or the id
        of the occupant it lies level with."""
        occ = self.occupants(axis, band)
        if pos[0] == "split":
            _, first, rest, lo, hi = pos
            pos = first if lo <= band <= hi else rest
        if pos[0] == "pgap":
            _, col, row, k = pos
            if axis == "x" and band == row:
                mates = sorted(
                    (
                        m
                        for m in occ
                        if (self.cells[m].pack or (-1, -1))[:2] == (col, row)
                    ),
                    key=lambda m: (self.cells[m].pack or (0, 0, 0, 0))[2],
                )
                return (mates[k - 1],), (mates[k],)
            pos = ("band", col)
        if pos[0] == "gap":
            g = pos[1]
            across = [
                s
                for s in occ
                if self.lateral(s, axis)[0] < g <= self.lateral(s, axis)[1]
            ]
            if across:
                return across[0]
            lows = [s for s in occ if self.lateral(s, axis)[1] < g]
            highs = [s for s in occ if self.lateral(s, axis)[0] >= g]
        else:
            lo, hi = pos[1], pos[-1]
            inside = [
                s
                for s in occ
                if self.lateral(s, axis)[0] <= hi and lo <= self.lateral(s, axis)[1]
            ]
            free = [
                i
                for i in range(lo, hi + 1)
                if not any(
                    self.lateral(s, axis)[0] <= i <= self.lateral(s, axis)[1]
                    for s in inside
                )
            ]
            # A run level with a section standing on several bands crosses
            # no box: past an occupant of some of those bands it lies in the
            # rest, which name its strip only where they lie together.
            if not free or free[-1] - free[0] + 1 != len(free):
                return inside[0]
            lows = [s for s in occ if self.lateral(s, axis)[1] < free[0]]
            highs = [s for s in occ if self.lateral(s, axis)[0] > free[-1]]
        return self._bound(axis, lows, True), self._bound(axis, highs, False)


# A run's lateral position, or a run end's along position, on one grid axis:
# ("gap", g) between indices g-1 and g, ("band", i) inside index i,
# ("bandset", i, j) somewhere in indices i..j, ("pgap", col, row, k) between
# packed mates k-1 and k of cell (col, row) (lateral x only), ("split", a, b,
# lo, hi) at a across along indices lo..hi and at b elsewhere.
Position: TypeAlias = tuple[Any, ...]
Run: TypeAlias = tuple[str, Position]

_NORMAL_AXIS = {
    PortSide.LEFT: "y",
    PortSide.RIGHT: "y",
    PortSide.TOP: "x",
    PortSide.BOTTOM: "x",
}


def _numeric(pos: Position) -> float:
    if pos[0] == "split":
        return _numeric(pos[1])
    if pos[0] == "gap":
        return float(pos[1]) - 0.5
    return float(pos[1])


def _bands_between(p0: Position, p1: Position) -> list[int]:
    """The along-axis bands a move from *p0* to *p1* passes, in travel order.

    A band set stands at its index nearest the move's other end."""

    def resolve(p: Position, other: Position) -> Position:
        if p[0] != "bandset":
            return p
        lo, hi = int(p[1]), int(p[2])
        o = (
            (_numeric(other) + float(other[2])) / 2
            if other[0] == "bandset"
            else _numeric(other)
        )
        return ("band", hi if o > hi else lo)

    a, b = _numeric(resolve(p0, p1)), _numeric(resolve(p1, p0))
    if a == b:
        return [] if p0[0] == "gap" else [int(a)]
    step = 1 if b > a else -1
    i = int(-(-a // 1)) if step > 0 else int(a // 1)
    out = []
    while (i <= b) if step > 0 else (i >= b):
        out.append(i)
        i += step
    return out


@dataclass(frozen=True)
class End:
    """A route end: the section of the port it is (or hangs off) and its side."""

    section: str
    side: PortSide


@dataclass(frozen=True)
class EdgeInput:
    """One connection's decided path and the stated inputs its legs read.

    ``sign_x``/``sign_y`` are the strict signs of the connection's own two
    port coordinates' difference, 0 exactly where the same-x/same-y
    predicates hold.
    """

    edge: EdgeKey
    path: CorridorPath
    src: End
    tgt: End
    sign_x: int
    sign_y: int
    approach: str = "flat"
    """The screen side (``"above"``/``"below"``/``"flat"``) the lane plan's
    approach record sends the connection round its entry's band on."""
    trunk: str | None = None
    """For a merge branch, the section its merge's trunk leaves from."""


class _Runs:
    """Positions named relative to a connection's two end sections."""

    def __init__(self, grid: Grid, e: EdgeInput) -> None:
        self.grid = grid
        self.e = e

    def section(self, who: str) -> str:
        return self.e.src.section if who == "S" else self.e.tgt.section

    def at(self, token: str) -> Run:
        """``<axis><rel><who>``: rel ``<`` the gap before, ``>`` the gap after,
        ``_`` the gap after the first band, ``#`` the own band of section
        ``S`` or ``T``, on the run's lateral axis.  ``<first>|<rest>`` stands
        at *first* across the source's along span and at *rest* elsewhere."""
        if "|" in token:
            first, rest = token.split("|")
            lo, hi = self.grid.along(self.e.src.section, token[0])
            return token[0], ("split", self.at(first)[1], self.at(rest)[1], lo, hi)
        axis, rel, who = token[0], token[1], token[2:].rstrip("^v*")
        if rel == "=":
            return axis, self.channel()
        if rel == "~":
            toward = self.e.sign_y if axis == "y" else self.e.sign_x
            rel = (
                (">" if toward > 0 else "<")
                if who == "S"
                else ("<" if toward > 0 else ">")
            )
        sid = self.section(who)
        span = self.grid.lateral(sid, axis)
        pack = self.grid.cells[sid].pack
        if axis == "x" and pack is not None and pack[3] > 1:
            col, row, rank, size = pack
            if rel == "<" and rank > 0:
                return axis, ("pgap", col, row, rank)
            if rel == ">" and rank + 1 < size:
                return axis, ("pgap", col, row, rank + 1)
        if rel == "<":
            return axis, ("gap", span[0])
        if rel == ">":
            return axis, ("gap", span[1] + 1)
        if rel == "_":
            return axis, ("gap", span[0] + 1)
        return axis, self.own(self.section(who), axis)

    def channel(self) -> Position:
        """The row gap a U bypass's trunk runs in (``y=B``): from structure
        alone, the rule the bypass channel follows.

        Within one row it passes under the deepest section of that row
        standing between its two columns, or, with none between, the deeper
        of its two ends.  Across rows it passes under every section of its
        column range, except into a target on the bottommost row, which it
        reaches through the gap above that row.  A merge branch drops to the
        channel of its merge's trunk.
        """
        src, tgt = self.e.trunk or self.e.src.section, self.e.tgt.section
        grid = self.grid
        s, t = grid.cells[src], grid.cells[tgt]
        lo, hi = sorted((s.cols[0], t.cols[0]))
        occupants = [c for c in grid.cells.values() if c.occupant]
        if s.rows[0] != t.rows[0]:
            if t.rows[0] == max(c.rows[0] for c in occupants) and t.rows[0] > 0:
                return ("gap", t.rows[0])
            spanned = [c for c in occupants if lo <= c.cols[0] <= hi]
        else:
            in_row = [c for c in occupants if c.rows[0] == s.rows[0]]
            spanned = [c for c in in_row if lo < c.cols[0] < hi] or [
                c for c in in_row if c.cols[0] in (lo, hi)
            ]
        return ("gap", max(c.rows[1] for c in spanned) + 1)

    @property
    def same_row(self) -> bool:
        return (
            self.grid.cells[self.e.src.section].rows[0]
            == self.grid.cells[self.e.tgt.section].rows[0]
        )

    def own(self, sid: str, axis: str) -> Position:
        span = self.grid.lateral(sid, axis)
        return (
            ("band", span[0]) if span[0] == span[1] else ("bandset", span[0], span[1])
        )

    def pattern(self, text: str) -> list[Run]:
        """Runs from ``text``'s tokens; a token ending ``^`` travels toward
        lower coordinates, ``v`` toward higher, ``*`` by the sign of the
        connection's own port difference on its travel axis, whatever its
        ends' bands."""
        return [self.at(token) for token in text.split() if token[0] != "="]

    def travels(self, text: str) -> list[int | None]:
        own = {"x": self.e.sign_y, "y": self.e.sign_x}
        return [
            {"^": -1, "v": 1, "*": own[token[0]] or None}.get(token[-1])
            for token in text.split()
            if token[0] != "="
        ]

    def end(self, text: str) -> Position | None:
        """Where the last run ends when the route ends off its target's
        port: a closing ``=<token>`` names the run position it stops at (a
        merge junction standing in that strip)."""
        last = text.split()[-1]
        return self.at(last[1:])[1] if last[0] == "=" else None


def _end_position(grid: Grid, end: End, axis: str) -> Position:
    """Along position, for a run of *axis*, of the route end at *end*."""
    if axis == _NORMAL_AXIS[end.side]:
        cell = grid.cells[end.section]
        if end.side in (PortSide.LEFT, PortSide.RIGHT):
            if grid.packed(end.section):
                return ("band", cell.cols[0])
            return (
                ("gap", cell.cols[1] + 1)
                if end.side is PortSide.RIGHT
                else ("gap", cell.cols[0])
            )
        return (
            ("gap", cell.rows[1] + 1)
            if end.side is PortSide.BOTTOM
            else ("gap", cell.rows[0])
        )
    span = grid.along(end.section, axis)
    return ("band", span[0]) if span[0] == span[1] else ("bandset", span[0], span[1])


@dataclass(frozen=True)
class RunLegs:
    """One run of a connection's run sequence: its axis and lateral position,
    the along positions it starts and ends at, the screen sign it travels
    (+1 toward higher coordinates) and the legs it passes, in travel order;
    *stop* where it is the last and stops off its target's port, at the strip
    its merge junction stands in."""

    axis: str
    lateral: Position
    start: Position
    end: Position
    sign: int
    legs: tuple[Leg, ...]
    stop: bool = False
    level: bool = False
    """A source port's lead into a riser that lands straight on a target
    port its own ports share the coordinate along it with: the lead has no
    length, so the route draws from its riser."""


def run_legs(
    grid: Grid,
    e: EdgeInput,
    runs: list[Run],
    travels: list[int | None],
    end: Position | None = None,
) -> tuple[RunLegs, ...]:
    """Each run's legs, merged where neighbouring bands share one facing
    pair; the last run stops at *end* where given, else at the target's
    port."""
    out: list[RunLegs] = []
    for i, (axis, pos) in enumerate(runs):
        p0 = runs[i - 1][1] if i > 0 else _end_position(grid, e.src, axis)
        if i + 1 < len(runs):
            p1 = runs[i + 1][1]
        else:
            p1 = end if end is not None else _end_position(grid, e.tgt, axis)
        bands = _bands_between(p0, p1)
        step = _numeric(p1) - _numeric(p0)
        sign = travels[i] or (
            (1 if step > 0 else -1) if step else (e.sign_y if axis == "x" else e.sign_x)
        )
        if not bands and p0 == p1 and p0[0] == "gap" and 0 < i < len(runs) - 1:
            # A jog in one gap joins two runs that grid position alone puts
            # on one lateral; where placed boxes keep them apart it passes
            # the two bands beside the gap (fold_jogs drops it otherwise).
            bands = [p0[1] - 1, p0[1]][:: 1 if sign > 0 else -1]
        if axis == "x":
            travel = Direction.D if sign > 0 else Direction.U
        else:
            travel = Direction.R if sign > 0 else Direction.L
        legs: list[Leg] = []
        for band in bands:
            f = grid.facing(axis, pos, band)
            if isinstance(f, str):
                leg = Leg(LegKind.BESIDE, (band, band), beside=f)
            else:
                leg = Leg(
                    LegKind.CORRIDOR,
                    (band, band),
                    key=CorridorKey(axis, f[0], f[1], travel),
                )
            legs.append(leg)
        out.append(
            RunLegs(
                axis,
                pos,
                p0,
                p1,
                _screen_sign(e, i, len(runs), axis, step, travels[i]),
                _merged(legs)[0],
                end is not None and i + 1 == len(runs),
                i == 0
                and len(runs) == 2
                and end is None
                and runs[1][0] == _NORMAL_AXIS[e.tgt.side]
                and (e.sign_x if axis == "y" else e.sign_y) == 0,
            )
        )
    return tuple(out)


def port_run(side: PortSide) -> tuple[str, int]:
    """The axis of a run that leaves or reaches a port on *side* straight
    on, and the screen sign of leaving it."""
    outward = 1 if side in (PortSide.RIGHT, PortSide.BOTTOM) else -1
    return _NORMAL_AXIS[side], outward


def _screen_sign(
    e: EdgeInput, i: int, n: int, axis: str, step: float, travel: int | None
) -> int:
    """The screen sign run *i* of *n* travels: its template's travel where
    stated, else its step, else, for a run that stays in one grid position,
    that of leaving or reaching its port straight on."""
    if travel:
        return travel
    if step:
        return 1 if step > 0 else -1
    if i == 0 and port_run(e.src.side)[0] == axis:
        return port_run(e.src.side)[1]
    if i == n - 1 and port_run(e.tgt.side)[0] == axis:
        return -port_run(e.tgt.side)[1]
    return e.sign_y if axis == "x" else e.sign_x


def _merged(legs: Iterable[Leg]) -> tuple[tuple[Leg, ...], tuple[int, ...]]:
    """*legs* with neighbours of one kind, key and box merged, and the index
    each lands at."""
    out: list[Leg] = []
    index: list[int] = []
    for leg in legs:
        prev = out[-1] if out else None
        if prev is not None and (prev.kind, prev.key, prev.beside) == (
            leg.kind,
            leg.key,
            leg.beside,
        ):
            out[-1] = Leg(prev.kind, (prev.span[0], leg.span[1]), prev.key, prev.beside)
        else:
            out.append(leg)
        index.append(len(out) - 1)
    return tuple(out), tuple(index)


def flat_legs(
    runs: Sequence[RunLegs],
) -> tuple[tuple[Leg, ...], tuple[tuple[int, ...], ...]]:
    """The legs of a run sequence as one connection states them, and per run
    the index of each of its legs among them."""
    legs, index = _merged(leg for run in runs for leg in run.legs)
    out: list[tuple[int, ...]] = []
    at = 0
    for run in runs:
        out.append(index[at : at + len(run.legs)])
        at += len(run.legs)
    return legs, tuple(out)


# ---------------------------------------------------------------------------
# Run sequences per family
# ---------------------------------------------------------------------------

_Pattern = Callable[[_Runs], str]


class _Any(Enum):
    ANY = "*"


_ANY = _Any.ANY

_L, _R, _T, _B = PortSide.LEFT, PortSide.RIGHT, PortSide.TOP, PortSide.BOTTOM
_U_RIGHT_TO_LEFT = "y#S x>S y=B x<T y#T"
_RISE_RIGHT_TO_LEFT = "y#S x>S^ y=B x<T y#T"
_WRAP_RIGHT_TO_LEFT = "y#S x>S y~S x<T y#T"
_OVER_RIGHT_TO_RIGHT = "y#S x>S y<T x>T y#T"


def _straight_or_jog(r: _Runs) -> str:
    """A vertical hop runs straight where its ports share x, else jogs in the
    row gap between its sections."""
    return "x#S" if r.e.sign_x == 0 else "x#S y~S x#T"


def _perp_entry(r: _Runs) -> str:
    """A side exit into a TOP or BOTTOM entry: its lead, then a riser beside
    the source travelling toward the target, then a jog in the gap beyond
    the port's own edge.  A riser already in the landing column (a straight
    drop, or ports sharing x) drops straight in with no jog."""
    lead = "x>S*" if r.e.src.side is PortSide.RIGHT else "x<S*"
    if r.e.path.level is CorridorLevel.STRAIGHT_DROP or r.e.sign_x == 0:
        return f"y#S {lead}"
    jog = "y<T" if r.e.tgt.side is PortSide.TOP else "y>T"
    return f"y#S {lead} {jog} x#T"


def _straight(r: _Runs) -> str:
    return f"{_NORMAL_AXIS[r.e.src.side]}#S"


def _around_stack(r: _Runs) -> str:
    """A TB hop round its source's stacked column passes it on the side its
    approach record states: "above" is the screen-negative lateral side."""
    beside = "x<S" if r.e.approach == "above" else "x>S"
    if r.e.src.side is PortSide.TOP:
        return f"x#S y<S {beside} y>T x#T"
    return f"x#S y>S {beside} y<T x#T"


def _top_exit_to_left_entry(r: _Runs) -> str:
    """A top exit into a left entry crosses over its source, then reaches
    the entry over the top, or, where its approach record sends it below,
    drops beside its source and runs under the row to rise beside it."""
    if r.e.approach == "below":
        return "x#S y<S x>S y>S x<T y#T"
    return "x#S y<S x<T y#T"


def _lead(r: _Runs) -> str:
    """The riser a side exit's lead turns into, beside its source."""
    return "x>S" if r.e.src.side is PortSide.RIGHT else "x<S"


def _around_below_right(r: _Runs) -> str:
    return f"y#S {_lead(r)} y>S x>T y#T"


def _far_side_left_wrap(r: _Runs) -> str:
    """A left exit wrapping to a far-side left entry passes its source's row
    on the screen side its approach record states."""
    beside = "y<S" if r.e.approach == "above" else "y>S"
    return f"y#S x<S {beside} x<T y#T"


def _packed_drop(lead: str, tail: str) -> _Pattern:
    """A drop between two packed cells of one column threads the gap beside
    the source in its row and the gap before the target in the target's."""

    def pattern(r: _Runs) -> str:
        s, t = (r.grid.cells[x.section] for x in (r.e.src, r.e.tgt))
        both = r.grid.packed(r.e.src.section) and r.grid.packed(r.e.tgt.section)
        if both and s.cols == t.cols and s.rows != t.rows:
            return f"y#S {lead}|x<T {tail}"
        return f"y#S {lead} {tail}"

    return pattern


def _own_track_u(r: _Runs) -> str:
    """A U hop leaving on its own track runs below the sections of the row
    its source is filed on when its target shares that row, else level with
    its source."""
    if r.same_row:
        return "y_S x<T y#T"
    return "y#S x<T y#T"


def _left_exit_drop(r: _Runs) -> str:
    """A left exit into a left entry drops beside the leftmost of its two
    ends' columns."""
    s, t = (r.grid.cells[x.section] for x in (r.e.src, r.e.tgt))
    return f"y#S x<{'S' if s.cols[0] < t.cols[0] else 'T'} y#T"


_P = Callable[[_Runs], str] | str
_FamilyKey = tuple[
    RouteFamilyId,
    CorridorShape | _Any | None,
    CorridorLevel | _Any | None,
    PortSide | None,
    PortSide | None,
]

_F = RouteFamilyId
_C = CorridorShape
_V = CorridorLevel
_TEMPLATES: Mapping[_FamilyKey, _P] = MappingProxyType(
    {
        (_F.SAME_Y_STRAIGHT, _ANY, _ANY, None, None): _straight,
        (_F.STANDARD_L_SHAPE, _ANY, _ANY, _R, _L): "y#S x>S y#T",
        (_F.STANDARD_L_SHAPE, _ANY, _ANY, _L, _R): "y#S x<S y#T",
        (_F.BYPASS_FAMILY, _ANY, None, _R, _L): _U_RIGHT_TO_LEFT,
        (_F.BYPASS_FAMILY, _ANY, _V.RISE, _R, _L): _RISE_RIGHT_TO_LEFT,
        (_F.BYPASS_FAMILY, _ANY, _V.OWN_TRACK, _R, _L): _own_track_u,
        (_F.BYPASS_FAMILY, _ANY, None, _L, _R): "y#S x<S y=B x>T y#T",
        (_F.MERGE_TRUNK, None, None, _R, _L): _U_RIGHT_TO_LEFT,
        (_F.MERGE_TRUNK, None, _V.RISE, _R, _L): _RISE_RIGHT_TO_LEFT,
        (_F.MERGE_BRANCH, _ANY, None, _R, None): "y#S x>Sv =y=B",
        (_F.MERGE_BRANCH, _ANY, None, _L, None): "y#S x<Sv =y=B",
        (_F.MERGE_BRANCH, _ANY, _V.RISE, _R, None): "y#S x>S^ =y=B",
        (_F.MERGE_BRANCH, _ANY, _V.RISE, _L, None): "y#S x<S^ =y=B",
        (_F.MERGE_ENTRY_CORRIDOR, _ANY, None, _R, _L): "y#S x>S y>S x<T y#T",
        (_F.LEFT_ENTRY_WRAP, _C.WRAP, None, _R, _L): _WRAP_RIGHT_TO_LEFT,
        (_F.LEFT_ENTRY_WRAP, _C.WRAP, None, _T, _L): "y<S x>S y~S x<T y#T",
        (_F.BYPASS_LEFT_ENTRY, _ANY, None, _R, _L): _WRAP_RIGHT_TO_LEFT,
        (_F.BYPASS_LEFT_EXIT_AROUND_BELOW, _ANY, None, _L, _L): _far_side_left_wrap,
        (_F.RIGHT_ENTRY_WRAP, None, None, _R, _R): "y#S x>S y<S x>T y#T",
        (_F.RIGHT_ENTRY_WRAP, _C.STAGED_WRAP, None, _R, _R): "y#S x>S y>S x>T y#T",
        (_F.RIGHT_ENTRY_WRAP, _C.DROP_IN, None, _R, _R): "y#S x>T y#T",
        (_F.BYPASS_RIGHT_ENTRY_CROSS_ROW, _C.GAP_ABOVE, None, _R, _R): (
            _OVER_RIGHT_TO_RIGHT
        ),
        (_F.BYPASS_RIGHT_ENTRY_CROSS_ROW, _C.GAP_ABOVE, None, _L, _R): (
            "y#S x<S y>S x>S y<T x>T y#T"
        ),
        (_F.RIGHT_ENTRY_CROSS_ROW_WRAP, _C.DROP_IN, None, _R, _R): "y#S x>S y#T",
        (_F.RIGHT_ENTRY_CROSS_ROW_WRAP, _C.LEFT_EXIT_STEP, None, _L, _R): (
            "y#S x>T y#T"
        ),
        (_F.TOP_ENTRY_L_SHAPE, _C.NO_RISER, None, _B, _T): _straight_or_jog,
        **{
            (family, _C.NO_RISER, _ANY, side, None): _perp_entry
            for family in (
                _F.TOP_ENTRY_L_SHAPE,
                _F.BOTTOM_ENTRY_L_SHAPE,
                _F.MERGE_ENTRY_PERPENDICULAR,
                _F.MERGE_TRUNK,
            )
            for side in (_R, _L)
        },
        (_F.TOP_ENTRY_L_SHAPE, _C.RISER_RIGHT, None, _R, _T): "y#S x>T y<T x#T",
        (_F.BOTTOM_ENTRY_L_SHAPE, _C.NO_RISER, _V.OWN_TRACK, _R, _B): ("y>S x#T"),
        (_F.BOTTOM_ENTRY_L_SHAPE, _C.NO_RISER, None, _T, _B): _straight_or_jog,
        (_F.BOTTOM_ENTRY_L_SHAPE, _C.NO_RISER, None, _B, _B): "x#S",
        (_F.BOTTOM_ENTRY_L_SHAPE, _C.RISER_RIGHT, None, _R, _B): ("y#S x>T y>T x#T"),
        (_F.TB_BOTTOM_EXIT, _ANY, None, _B, _T): _straight_or_jog,
        (_F.TB_BOTTOM_EXIT, _ANY, None, _B, _B): "x#S",
        (_F.TB_BOTTOM_EXIT, _ANY, None, _T, _T): "x#S",
        (_F.PERP_EXIT, _C.STRAIGHT_IN, None, _B, _T): _straight_or_jog,
        (_F.TB_PERP_EXIT_OVER, _ANY, None, _T, _L): "x#S y<S x<T y#T",
        (_F.TB_PERP_EXIT_OVER, _C.STRAIGHT_IN, None, _T, _T): "x#S y<S x#T",
        (_F.TB_PERP_EXIT_OVER, _C.STRAIGHT_IN, None, _B, _B): "x#S y>S x#T",
        (_F.TOP_ENTRY_L_SHAPE, _C.NO_RISER, None, _T, _T): "x#S",
        (_F.BOTTOM_EXIT_JUNCTION_VIA_GAP, _ANY, None, _T, _L): _top_exit_to_left_entry,
        (_F.BOTTOM_EXIT_JUNCTION_VIA_GAP, _ANY, None, _T, _B): "x#S y<S x>S y>T",
        (_F.TB_BOTTOM_EXIT_AROUND_STACK, _ANY, None, _B, _T): _around_stack,
        (_F.MERGE_ENTRY, _ANY, None, _R, _L): _packed_drop("x>S", "y#T"),
        (_F.PERP_EXIT, _C.STRAIGHT_IN, None, _T, _T): "x#S y<S x#T",
        (_F.PERP_EXIT, _C.STRAIGHT_IN, None, _B, _B): "x#S y>S x#T",
        (_F.PERP_EXIT, _C.ALIGNED_DROP, None, None, None): "x#S",
        (_F.TB_PERP_EXIT_OVER, _ANY, None, _B, _L): "x#S y>S x<T y#T",
        (_F.NEAR_VERTICAL_JUNCTION, _ANY, None, _R, _R): "y#S x>S y#T",
        (_F.NEAR_VERTICAL_JUNCTION, _ANY, None, _L, _L): "y#S x<S y#T",
        (_F.LEFT_ENTRY_WRAP, _C.GAP_ABOVE, None, _R, _L): "y#S x>S y<T x<T y#T",
        (_F.BYPASS_PACKED_CELL_SAME_ROW, _C.OVER_TOP, None, _R, _L): (
            "y#S x>S y<S x<T y#T"
        ),
        (_F.BYPASS_L_SHAPE, _ANY, None, _R, _L): _packed_drop("x>S", "y#T"),
        (_F.SERPENTINE_LEFT, _ANY, None, _L, _L): "y#S x<S y#T",
        (_F.PERP_EXIT, None, None, _B, None): "x#S y>S x~S y#T",
        (_F.PERP_EXIT, None, None, _T, None): "x#S y<S x~S y#T",
        (_F.PERP_EXIT, _C.ENTRY_SIDE_CROSSING, None, _T, _B): ("x#S y<S x~S y>T x#T"),
        (_F.PERP_EXIT, _C.ENTRY_SIDE_CROSSING, None, _B, _T): ("x#S y>S x~S y<T x#T"),
        (_F.TB_PERP_EXIT_OVER, _C.ENTRY_SIDE_CROSSING, None, _B, _T): (
            "x#S y>S x~S y<T x#T"
        ),
        (_F.TB_PERP_EXIT_OVER, _ANY, None, _T, _R): "x#S y<S x>T y#T",
        (_F.TB_PERP_EXIT_OVER, _ANY, None, _B, _R): "x#S y>S x>T y#T",
        (_F.BOTTOM_EXIT_JUNCTION, _ANY, None, _B, _R): "x#S y#T",
        (_F.BOTTOM_EXIT_JUNCTION, _ANY, None, _B, _L): "x#S y>S",
        (_F.BOTTOM_EXIT_JUNCTION_RIGHT_LANDINGS, _ANY, None, _B, _R): (
            "x#S y>S x>T y#T"
        ),
        (_F.BOTTOM_EXIT_JUNCTION_VIA_GAP, _ANY, None, _B, _L): "x#S y>S x<T y#T",
        (_F.PERP_EXIT_FAR_SIDE_WRAP, _ANY, None, _B, _L): "x#S y>S x<T y#T",
        (_F.TB_BOTTOM_EXIT, _ANY, None, _T, _B): _straight_or_jog,
        (_F.TB_BOTTOM_EXIT_AROUND_STACK, _ANY, None, _T, _B): _around_stack,
        (_F.MERGE_TRUNK, None, None, _R, _R): "y#S x>S y>S x>T y#T",
        (_F.MERGE_TRUNK, None, None, _L, _R): "y#S x<S y>S x>T y#T",
        (_F.MERGE_TRUNK_AROUND_BELOW, _ANY, None, _R, _L): "y#S x>S y>S x<T y#T",
        (_F.MERGE_ENTRY_AROUND_BELOW, _ANY, None, _R, _L): "y#S x>S y>T x<T y#T",
        (_F.BYPASS_FAMILY, _ANY, None, _R, _R): "y#S x>S y=B x>T y#T",
        **{
            (_F.BYPASS_RIGHT_ENTRY_CROSS_ROW, _C.AROUND_BELOW, None, side, _R): (
                _around_below_right
            )
            for side in (_L, _R)
        },
        (_F.MERGE_ENTRY, _ANY, None, _L, _R): "y#S x<S y#T",
        (_F.BYPASS_CELLMATE_GAP_DROP, _C.U_BYPASS, None, _R, _L): (
            "y#S x>S y>S x<T y#T"
        ),
        (_F.BYPASS_CELLMATE_GAP_DROP, _C.CELLMATE_GAP, None, _R, _L): ("y#S x>S y#T"),
        (_F.BYPASS_PACKED_CELL_SAME_ROW, _C.BELOW, None, _R, _L): (
            "y#S x>S y>S x<T y#T"
        ),
        (_F.LEFT_EXIT_FAR_SIDE_WRAP, _ANY, None, _L, _L): _far_side_left_wrap,
        (_F.LEFT_ENTRY_WRAP, _C.BELOW_PAST_STACK, None, _R, _L): (
            "y#S x>S y>T x<T y#T"
        ),
        (_F.RIGHT_ENTRY_PLOUGH_BYPASS, _ANY, None, _R, _R): _OVER_RIGHT_TO_RIGHT,
        (_F.TOP_ENTRY_L_SHAPE, _C.SIDE_FAN_TRAVERSE, None, _R, _T): "y#S x#T",
        (_F.LEFT_ENTRY_WRAP, _C.BAND_HOP, None, _R, _L): (
            "y#S x>S y>S x<S y<T x<T y#T"
        ),
        (_F.LEFT_ENTRY_WRAP, _C.LEFT_EXIT_DROP, None, _L, _L): _left_exit_drop,
        (_F.BYPASS_PACKED_CELL_SAME_ROW, _C.HANDOFF, None, _R, _L): (
            "y#S x>S y>S x<T y#T"
        ),
    }
)


def _template(e: EdgeInput) -> _P | None:
    """*e*'s run pattern: the most specific entry for its family, keyed by
    shape and level (:data:`_ANY` for any) and port sides (``None`` for any).
    A merge junction stands on its entry port's track, so its hop into the
    port runs straight on whatever family placement first named it."""
    if e.edge[0].startswith(MERGE_JUNCTION_PREFIX):
        return _straight
    family = e.path.family
    shapes: tuple[CorridorShape | _Any | None, ...] = (e.path.shape, _ANY)
    levels: tuple[CorridorLevel | _Any | None, ...] = (e.path.level, _ANY)
    for src_side, tgt_side in (
        (e.src.side, e.tgt.side),
        (e.src.side, None),
        (None, None),
    ):
        for shape in shapes:
            for level in levels:
                found = _TEMPLATES.get((family, shape, level, src_side, tgt_side))
                if found is not None:
                    return found
    return None


def edge_runs(grid: Grid, e: EdgeInput) -> tuple[RunLegs, ...] | None:
    """*e*'s runs in travel order, or ``None`` where its family has no
    template."""
    pattern = _template(e)
    if pattern is None:
        return None
    runs = _Runs(grid, e)
    text = pattern if isinstance(pattern, str) else pattern(runs)
    return run_legs(grid, e, runs.pattern(text), runs.travels(text), runs.end(text))


def edge_legs(grid: Grid, e: EdgeInput) -> tuple[Leg, ...] | None:
    """*e*'s legs in travel order, or ``None`` where its family has no
    template."""
    runs = edge_runs(grid, e)
    return None if runs is None else flat_legs(runs)[0]


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def grid_of(graph: MetroGraph) -> Grid:
    """The grid of *graph*'s placed sections."""
    cells = {
        sid: (
            (s.grid_col, s.grid_col + max(1, s.grid_col_span) - 1),
            (s.grid_row, s.grid_row + max(1, s.grid_row_span) - 1),
            s.draws_box,
        )
        for sid, s in graph.sections.items()
        if s.grid_col >= 0 and s.grid_row >= 0
    }
    return Grid(cells, packs_of(graph))


def boxes_of(graph: MetroGraph) -> Mapping[str, Box]:
    """Each section's placed footprint, the one box extent the record reads:
    its box, topped by the header badge that protrudes above it."""
    return MappingProxyType(
        {
            sid: (
                s.bbox_x,
                section_header_top(s),
                s.bbox_x + s.bbox_w,
                s.bbox_y + s.bbox_h,
            )
            for sid, s in graph.sections.items()
        }
    )


def packs_of(graph: MetroGraph) -> dict[tuple[int, int], tuple[str, ...]]:
    """Each packed cell's members in the order they stand side by side."""
    return {
        cell: packed_section_visual_order(graph.sections, members)
        for cell, members in graph.cell_packs.items()
    }


def _end_port(graph: MetroGraph, node: str, merge_ep: str | None) -> str | None:
    """The port a route end is, or hangs off: a fork junction's exit port, a
    merge junction's entry port."""
    if node in graph.ports:
        return node
    if node.startswith(FORK_JUNCTION_PREFIX):
        port = node[len(FORK_JUNCTION_PREFIX) :]
        return port if port in graph.ports else None
    if merge_ep is not None:
        return merge_ep
    return next(
        (e.target for e in graph.edges_from(node) if e.target in graph.ports), None
    )


def _trunk_section(graph: MetroGraph, source: str | None) -> str | None:
    """The section a merge trunk leaving *source* (a fork junction) leaves."""
    if source is None:
        return None
    port = _end_port(graph, source, None)
    return None if port is None else graph.ports[port].section_id


def _sign(delta: float, zero: bool) -> int:
    return 0 if zero else (1 if delta > 0 else -1)


def edge_inputs(
    ctx: _RoutingCtx, paths: Mapping[EdgeKey, CorridorPath], grid: Grid
) -> Iterator[EdgeInput]:
    """The stated inputs of every connection with a decided path whose two
    ends are ports (or hang off them) of sections on *grid*."""
    graph = ctx.graph
    trunks = {
        key[1]: key[0]
        for key, path in paths.items()
        if path.family is RouteFamilyId.MERGE_TRUNK
    }
    for edge in graph.edges:
        key = (edge.source, edge.target, edge.line_id)
        path = paths.get(key)
        if path is None:
            continue
        src, tgt = graph.edge_endpoints(edge)
        facts = _build_inter_facts(edge, src, tgt, ctx)
        merge_ep = facts.merge_ep.id if facts.merge_ep is not None else None
        ends = [_end_port(graph, node, merge_ep) for node in (edge.source, edge.target)]
        if ends[0] is None or ends[1] is None:
            continue
        a, b = (graph.ports[p] for p in (ends[0], ends[1]))
        if a.section_id not in grid.cells or b.section_id not in grid.cells:
            continue
        yield EdgeInput(
            key,
            path,
            End(a.section_id, a.side),
            End(b.section_id, b.side),
            _sign(facts.dx, facts.same_x),
            _sign(facts.dy, facts.same_y),
            _recorded_approach(graph, edge),
            _trunk_section(graph, trunks.get(edge.target)),
        )


def corridor_membership(
    ctx: _RoutingCtx, paths: Mapping[EdgeKey, CorridorPath]
) -> CorridorMembership:
    """The corridor membership of the decided *paths*, in the corridor
    stage's routing context *ctx*.

    Reads the decided paths, grid cells, packs, port sides and the sign of
    each connection's own port difference, never a box extent.  A connection
    whose family has no run template states no legs.
    """
    grid = grid_of(ctx.graph)
    legs: dict[EdgeKey, tuple[Leg, ...]] = {}
    for e in edge_inputs(ctx, paths, grid):
        sequence = edge_legs(grid, e)
        if sequence is not None:
            legs[e.edge] = sequence
    return invert_legs(legs)
