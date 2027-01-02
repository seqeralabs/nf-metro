"""Corridor membership: the corridors each inter-section connection runs through.

A corridor is the free strip, inside one grid band, between two laterally
adjacent occupants of that band.  The band is a grid row for a vertical run and
a grid column for a horizontal one; an occupant is a section that draws its box
or holds stations, and whose cell range covers the band.  A section that draws
no box still holds stations no other line may run through, so it bounds a
strip as a drawn box does, with the same edge margin and the badge band
:func:`boxes_of` gives every section.  Packed cell-mates stand side by side, so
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
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from enum import Enum
from itertools import pairwise
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypeAlias, TypeVar, cast

from nf_metro.errors import PlanError
from nf_metro.layout.constants import SECTION_HEADER_PROTRUSION
from nf_metro.layout.corridor_plan import CorridorLevel, CorridorShape
from nf_metro.layout.geometry import box_growth_sign, packed_section_visual_order
from nf_metro.layout.pass_metrics import bypass_clearance
from nf_metro.layout.routing.common import (
    Direction,
    section_header_extent,
    section_header_top,
)
from nf_metro.layout.routing.families import RouteFamilyId
from nf_metro.layout.routing.grid_order import levelled
from nf_metro.layout.routing.inter_section_handlers import _build_inter_facts
from nf_metro.layout.routing.offsets import _recorded_approach
from nf_metro.parser.model import (
    FORK_JUNCTION_PREFIX,
    MERGE_JUNCTION_PREFIX,
    Port,
    PortSide,
)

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
        leftward: AbstractSet[str] = frozenset(),
    ) -> None:
        """*leftward* names the sections whose box grows leftward."""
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
        self.right_hung = frozenset(
            cell.cols[0]
            for sid, cell in self.cells.items()
            if sid in leftward and cell.cols[0] == cell.cols[1]
        )
        """The columns whose boxes line up on their right edge: those holding
        a box that grows leftward.  Every other column's line up on its left."""

    def passed_in_column(self, pos: Position, beside: str) -> tuple[str, int] | None:
        """The box a run in a gap between packed mates passes where it runs
        beside *beside*, a section alone in its cell in another row of their
        column, with the side it stands on: the edge that column's boxes line
        up on, which one or more mates part the run from."""
        cell = self.cells[beside]
        if pos[0] != "pgap" or cell.cols != (pos[1], pos[1]) or self.packed(beside):
            return None
        return beside, 1 if pos[1] in self.right_hung else -1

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

    def mates(self, sid: str) -> set[str]:
        """The sections packed into one cell with *sid*, itself included,
        which a run level with one of them passes by rank, not by band."""
        pack = self.cells[sid].pack
        if pack is None or pack[3] < 2:
            return set()
        return {
            other
            for other, cell in self.cells.items()
            if cell.pack is not None and cell.pack[:2] == pack[:2]
        }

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

    def across(self, axis: str, gap: int, band: int) -> str | None:
        """The occupant of *band* that spans both sides of *gap*, which a
        run of *axis* standing in that gap would run through."""
        return next(
            (
                s
                for s in self.occupants(axis, band)
                if self.lateral(s, axis)[0] < gap <= self.lateral(s, axis)[1]
            ),
            None,
        )

    def through(self, axis: str, pos: Position, band: int, held: bool) -> list[str]:
        """The occupants of *band* a run of *axis* at *pos* runs through:
        those spanning both sides of its gap or, for a run *held* at a port,
        those standing on every band the port's section stands on.  One
        standing on only some of them leaves the port the rest."""
        if pos[0] == "gap":
            across = self.across(axis, pos[1], band)
            return [] if across is None else [across]
        if not held:
            return []
        lo, hi = pos[1], pos[-1]
        return [
            s
            for s in self.occupants(axis, band)
            if self.lateral(s, axis)[0] <= lo and hi <= self.lateral(s, axis)[1]
        ]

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
            level = [
                s
                for s in occ
                if self.lateral(s, axis)[0] <= col <= self.lateral(s, axis)[1]
            ]
            passed = self.passed_in_column(pos, level[0]) if len(level) == 1 else None
            if axis == "x" and passed is not None:
                # Alone in its cell, the box stands on the edge its column's
                # boxes line up on, which a mate parts the run from: the run
                # lies in the corridor on the box's other side.
                lows = [s for s in occ if self.lateral(s, axis)[1] < col]
                highs = [s for s in occ if self.lateral(s, axis)[0] > col]
                if passed[1] < 0:
                    return self._bound(axis, level, True), self._bound(
                        axis, highs, False
                    )
                return self._bound(axis, lows, True), self._bound(axis, level, False)
            pos = ("band", col)
        if pos[0] == "gap":
            g = pos[1]
            across = self.across(axis, g, band)
            if across is not None:
                return across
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
    onto: EdgeInput | None = None
    """For a merge branch, its merge's trunk connection."""
    landing: int = 0
    """The screen sign from the source's port to where a run crossing outside
    the target's port lies, along that port's own axis."""
    entered: frozenset[tuple[str, PortSide, str]] = frozenset()
    """Each section, side and line the section takes in through an entry port
    on that side."""
    turn: int | None = None
    """For an arm of a fork that turns off the fork's lead beside its source,
    the gap its fan turns in (:func:`fan_turns`)."""
    levelled: bool = False
    """Placement levelled the source port with the target's
    (:attr:`~nf_metro.parser.model.Port.levelled_with`): the source follows
    the target, so a straight run between them lies in the target's band."""


class _Runs:
    """Positions named relative to a connection's two end sections."""

    def __init__(self, grid: Grid, e: EdgeInput) -> None:
        self.grid = grid
        self.e = e

    def section(self, who: str) -> str:
        if who == "M":
            assert self.e.path.carrier is not None
            return self.e.path.carrier
        return self.e.src.section if who == "S" else self.e.tgt.section

    def at(self, token: str) -> Run:
        """``<axis><rel><who>``: rel ``<`` the gap before, ``>`` the gap after,
        ``_`` the gap after the first band, ``)`` (``(``) the gap before the
        next section after (before) it along that axis, ``#`` the own band of
        section ``S`` or ``T``, on the run's lateral axis.  ``<first>|<rest>`` stands
        at *first* across the source's along span and at *rest* elsewhere.
        ``M`` names the carrier (:attr:`CorridorPath.carrier`), and the run
        stated from it is where the route leaves that branch's track
        (:meth:`leaving`)."""
        if "|" in token:
            first, rest = token.split("|")
            lo, hi = self.grid.along(self.e.src.section, token[0])
            return token[0], ("split", self.at(first)[1], self.at(rest)[1], lo, hi)
        axis, rel, who = token[0], token[1], token[2:].rstrip("^v*")
        if rel == "=":
            return axis, self.channel()
        if rel == "~":
            toward = self.e.sign_y if axis == "y" else self.e.sign_x
            toward = toward or {"below": 1}.get(self.e.approach, -1)
            rel = (
                (">" if toward > 0 else "<")
                if who == "S"
                else ("<" if toward > 0 else ">")
            )
        sid = self.section(who)
        if rel in "()":
            beyond = self._next_along(sid, axis, after=rel == ")")
            if beyond is not None:
                return axis, ("gap", beyond)
            rel = ">" if rel == ")" else "<"
        if rel in "<>":
            return axis, self.beside(sid, axis, rel)
        if rel == "_":
            return axis, ("gap", self.grid.lateral(sid, axis)[0] + 1)
        return axis, self.own(self.section(who), axis)

    def beside(self, sid: str, axis: str, rel: str) -> Position:
        """Where a run of *axis* stands beside *sid*, before (``<``) or after
        (``>``) it: the gap between two packed mates, else the grid gap."""
        span = self.grid.lateral(sid, axis)
        pack = self.grid.cells[sid].pack
        if axis == "x" and pack is not None and pack[3] > 1:
            col, row, rank, size = pack
            if rel == "<" and rank > 0:
                return ("pgap", col, row, rank)
            if rel == ">" and rank + 1 < size:
                return ("pgap", col, row, rank + 1)
        return ("gap", span[0] if rel == "<" else span[1] + 1)

    def crossing(self, lead: str, reach: str) -> str:
        """The run joining *lead*, the riser beside the source, to *reach*,
        the one beside the target: in the gap beside the source, so the route
        passes the sections between the two on its way along *reach*.

        It lies beside the target where *reach* would meet one of those: one
        taking another line in from the gap *reach* stands in, or, where
        *reach* stands between packed mates, one spanning their column.  A
        section taking the route's own line in on that side is not met: the
        route is a branch of the run that feeds it.  *lead* passes the
        sections instead, so it must stand in a gap of the grid."""
        axis, rel = reach[0], reach[1]
        across = "y" if axis == "x" else "x"
        stands = self.at(reach)[1]
        near, far = sorted(
            self.grid.lateral(end.section, across) for end in (self.e.src, self.e.tgt)
        )

        def meets(sid: str) -> bool:
            lines = {
                line
                for s, side, line in self.e.entered
                if s == sid and side is self.e.tgt.side
            }
            if self.e.edge[2] in lines:
                return False
            first, last = self.grid.lateral(sid, axis)
            if stands[0] == "pgap":
                return first <= stands[1] <= last
            return bool(lines) and self.beside(sid, axis, rel) == stands

        met = self.at(lead)[1][0] == "gap" and any(
            meets(sid)
            for sid, cell in self.grid.cells.items()
            if cell.occupant
            and near[1] < self.grid.lateral(sid, across)[0]
            and self.grid.lateral(sid, across)[1] < far[0]
        )
        return f"{across}~{'T' if met else 'S'}"

    def _next_along(self, sid: str, axis: str, after: bool) -> int | None:
        """The gap across a run of *axis* on the near side of the first
        section past *sid* in the band *sid* starts in: a column gap in its
        row for a vertical run, a row gap in its column for a horizontal one.
        ``None`` where the band holds none there or *sid* is packed."""
        if self.grid.packed(sid):
            return None
        lo, hi = self.grid.lateral(sid, axis)
        spans = [
            self.grid.lateral(s, axis)
            for s in self.grid.occupants(axis, self.grid.along(sid, axis)[0])
        ]
        if after:
            return min((a for a, _ in spans if a > hi), default=None)
        return max((b + 1 for _, b in spans if b < lo), default=None)

    def open_between(self, first: str, second: str, start: str, stop: str) -> bool:
        """Whether no section stands between column gaps *first* and *second* in
        any row a riser passes from *start* to *stop*: the two gaps are one
        strip along all of it."""
        gaps = (self.at(first)[1], self.at(second)[1])
        if any(gap[0] != "gap" for gap in gaps):
            return False
        lo, hi = sorted(int(gap[1]) for gap in gaps)
        rows = _bands_between(self.at(start)[1], self.at(stop)[1])
        return not any(
            c.occupant
            and c.cols[0] < hi
            and lo <= c.cols[1]
            and any(c.rows[0] <= row <= c.rows[1] for row in rows)
            for c in self.grid.cells.values()
        )

    def passes_row_of_target(self, riser: str) -> bool:
        """Whether a section of the target's row stands in a column between
        *riser*, a column gap, and the target."""
        target = self.grid.cells[self.e.tgt.section]
        pos = self.at(riser)[1]
        if pos[0] != "gap":
            return False
        between = (
            range(pos[1], target.cols[0])
            if pos[1] <= target.cols[0]
            else range(target.cols[1] + 1, pos[1])
        )
        return any(
            c.occupant
            and c.rows[0] <= target.rows[1]
            and target.rows[0] <= c.rows[1]
            and any(c.cols[0] <= col <= c.cols[1] for col in between)
            for c in self.grid.cells.values()
        )

    def channel(self) -> Position:
        """The row gap a U bypass's trunk runs in (``y=B``): from structure
        alone, the rule the bypass channel follows.

        Within one row it passes under the deepest section of that row
        standing between its two columns, or, with none between, the deeper
        of its two ends.  Across rows it passes under every section of its
        column range, except into a target on the bottommost row, which it
        reaches through the gap above that row.  A merge branch drops to the
        crossing its merge's trunk states.
        """
        if self.e.onto is not None:
            trunk = edge_runs(self.grid, self.e.onto)
            for run in trunk[1:-1]:
                if run.axis == "y":
                    return run.lateral
        src, tgt = self.e.trunk or self.e.src.section, self.e.tgt.section
        grid = self.grid
        s, t = grid.cells[src], grid.cells[tgt]
        lo, hi = sorted((s.cols[0], t.cols[0]))
        occupants = [c for c in grid.cells.values() if c.occupant]
        if s.rows[0] != t.rows[0]:
            if t.rows[0] == max(c.rows[0] for c in occupants) and t.rows[0] > 0:
                return ("gap", self._reached(s, t.rows[0]))
            spanned = [c for c in occupants if lo <= c.cols[0] <= hi]
        else:
            in_row = [c for c in occupants if c.rows[0] == s.rows[0]]
            spanned = [c for c in in_row if lo < c.cols[0] < hi] or [
                c for c in in_row if c.cols[0] in (lo, hi)
            ]
        return ("gap", max(c.rows[1] for c in spanned) + 1)

    def _reached(self, s: GridCell, gap: int) -> int:
        """The row gap nearest *gap* that the riser beside source cell *s*
        reaches going down: it stops above the first row holding a section
        that lies across the riser's column gap, since a riser passing that
        row would run through that section."""
        column_gap = s.cols[1] + 1 if self.e.src.side is PortSide.RIGHT else s.cols[0]
        for row in range(s.rows[1] + 1, gap):
            if any(
                c.occupant
                and c.rows[0] <= row <= c.rows[1]
                and c.cols[0] < column_gap <= c.cols[1]
                for c in self.grid.cells.values()
            ):
                return row
        return gap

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

    def held(self, text: str) -> list[End | None]:
        """The route end each run is held level with (``#``), ``None`` for a
        run that stands in a gap."""
        return [
            (self.e.src if token[2] == "S" else self.e.tgt) if token[1] == "#" else None
            for token in text.split()
            if token[0] != "="
        ]

    def leaving(self, text: str) -> frozenset[Run]:
        """The runs *text* names from the carrier (``M``): where the route
        leaves the track it shares with the branch into it."""
        return frozenset(
            self.at(token)
            for token in text.split()
            if token[0] != "=" and token[2:].rstrip("^v*") == "M"
        )

    def travels(self, text: str) -> list[int | None]:
        own = {"x": self.e.sign_y, "y": self.e.sign_x}
        out = [
            {"^": -1, "v": 1, "*": own[token[0]] or None}.get(token[-1])
            for token in text.split()
            if token[0] != "="
        ]
        if len(out) == 5 and out[2] is None and self.packs_stacked:
            across = text.split()[2][0]
            out[2] = (across == "y" and own[across]) or None
        return out

    @property
    def packs_stacked(self) -> bool:
        """Whether the two ends stand in one column on two rows, one of them
        packed: the gaps beside them follow the widths of each row's own
        pack, so the grid does not say which lies first across the page.  A
        run from the one end's gap to the other's travels as the ports lie."""
        s, t = (self.grid.cells[end.section] for end in (self.e.src, self.e.tgt))
        return (
            s.cols == t.cols
            and s.rows != t.rows
            and any(self.grid.packed(e.section) for e in (self.e.src, self.e.tgt))
        )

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
    rests: int = 0
    """The screen side of the one flank its gap lies beside, where its strip
    runs on through free bands to the other: the gaps of those bands share
    the strip, and the run stands in its own, against that flank."""
    across: tuple[tuple[str, int, int], ...] = ()
    """The section standing diagonally across each turn the run makes
    between two gaps, in the cell neither run passes: its id, the screen side
    of the run it lies on, and the step to the other run of the turn."""
    passing: bool = False
    """The run passes beside a section standing on the bands of the port the
    route is held level with either side of it; it keeps that level where its
    strip leaves the level free."""
    walls: tuple[tuple[str, int], ...] = ()
    """The sections of :attr:`across` the run stands clear of, each with its
    side: the seat settles them on the placed boxes."""
    leaves: bool = False
    """The run is a jog in one gap where its route leaves a track it shares
    with another branch of its line: the runs either side of it are two
    runs wherever the placed boxes would let one lateral hold both."""


def _spanned(
    grid: Grid, e: EdgeInput, runs: Sequence[Run], end: Position | None
) -> list[tuple[Position, Position]]:
    """Each of *runs*' along positions: where it starts and where it ends."""
    last = end if end is not None else _end_position(grid, e.tgt, runs[-1][0])
    at = [_end_position(grid, e.src, runs[0][0]), *(pos for _axis, pos in runs)]
    ends = [*(pos for _axis, pos in runs[1:]), last]
    return [(at[0] if i == 0 else runs[i - 1][1], ends[i]) for i in range(len(runs))]


def clear_of_boxes(
    grid: Grid,
    e: EdgeInput,
    runs: Sequence[Run],
    travels: Sequence[int | None],
    held: Sequence[End | None],
    end: Position | None,
) -> tuple[list[Run], list[int | None], frozenset[int]]:
    """*runs* with each one that would run through a section stated round it,
    and the places of those that pass beside a section for a run held at a
    port.

    A run standing in a gap takes the nearest gap clear of every section
    along it.  A run held at a port leaves the port's level in the gap before
    the sections standing on the port's bands, passes beside them, and
    returns in the gap after them unless the next run turns off there.  Its
    own end's section is one of them where the run reaches the port from the
    section's far side."""
    out: list[Run] = []
    signs: list[int | None] = []
    passing: set[int] = set()
    spans = _spanned(grid, e, runs, end)
    mates = grid.mates(e.src.section) | grid.mates(e.tgt.section)
    for i, (axis, pos) in enumerate(runs):
        start, stop = spans[i]
        bands = _bands_between(start, stop)
        through = [
            [
                s
                for s in grid.through(axis, pos, band, held[i] is not None)
                if (axis == "x" or s not in mates)
                and not any(
                    s == at.section and _NORMAL_AXIS[at.side] != axis
                    for at in (e.src, e.tgt)
                )
            ]
            for band in bands
        ]
        hit = [k for k, found in enumerate(through) if found]
        if not hit or e.trunk in through[hit[0]]:
            out.append((axis, pos))
            signs.append(travels[i])
            continue
        off = spans[i - 1][0] if i > 0 else pos
        on = spans[i + 1][1] if i + 1 < len(runs) else pos
        low = {"above": 0, "below": 1}.get(e.approach, 0)

        def cost(gap: int, off: Position = off, on: Position = on) -> tuple[Any, ...]:
            at = _numeric(("gap", gap))
            travel = abs(at - _numeric(off)) + abs(at - _numeric(on))
            return travel, abs(at - _numeric(pos)), gap if low == 0 else -gap

        if held[i] is None:
            reach = max(grid.lateral(s, axis)[1] for s in grid.cells) + 1
            clear = [
                gap
                for gap in range(reach + 1)
                if not any(grid.across(axis, gap, band) for band in bands)
            ]
            out.append((axis, ("gap", min(clear, key=cost))))
            signs.append(travels[i])
            continue
        spanned = [grid.lateral(s, axis) for found in through for s in found]
        beside = (
            "gap",
            min((min(a for a, _ in spanned), max(b for _, b in spanned) + 1), key=cost),
        )
        up = _numeric(stop) >= _numeric(start)
        before = ("gap", bands[hit[0]] + (0 if up else 1))
        after = ("gap", bands[hit[-1]] + (1 if up else 0))
        other = "y" if axis == "x" else "x"
        around: list[Run] = [(axis, beside)]
        if i == 0 or hit[0] > 0:
            around = [(axis, pos), (other, before), *around]
        if i == len(runs) - 1 or hit[-1] < len(bands) - 1:
            around = [*around, (other, after), (axis, pos)]
        passing.add(len(out) + around.index((axis, beside)))
        out.extend(around)
        signs.extend([None] * len(around))
    return out, signs, frozenset(passing)


class RecordError(PlanError):
    """A connection has no run pattern, or its stated runs cannot be drawn
    clear of the sections."""

    default_plan = "corridor membership"


def _across(grid: Grid, axis: str, pos: Position, band: int) -> str | None:
    """The occupant a run of *axis* at *pos* runs through in *band*."""
    if pos[0] == "split":
        _, first, rest, lo, hi = pos
        pos = first if lo <= band <= hi else rest
    return grid.across(axis, pos[1], band) if pos[0] == "gap" else None


def run_legs(
    grid: Grid,
    e: EdgeInput,
    runs: list[Run],
    travels: list[int | None],
    end: Position | None = None,
    passing: AbstractSet[int] = frozenset(),
    leaving: AbstractSet[Run] = frozenset(),
) -> tuple[RunLegs, ...]:
    """Each run's legs, merged where neighbouring bands share one facing
    pair; the last run stops at *end* where given, else at the target's
    port.  A jog among *leaving* is where the route leaves a shared track
    (:attr:`RunLegs.leaves`)."""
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
        jog = not bands and p0 == p1 and p0[0] == "gap" and 0 < i < len(runs) - 1
        leaves = jog and (axis, pos) in leaving
        if jog:
            # A jog in one gap joins two runs that grid position alone puts
            # on one lateral; where placed boxes keep them apart it passes
            # the two bands beside the gap (fold_jogs drops it otherwise).
            # A jog off a shared track passes only the band it leaves: that
            # track stands against the band's sections.
            bands = [p0[1] - 1, p0[1]][:: 1 if sign > 0 else -1][: 1 if leaves else 2]
        if axis == "x":
            travel = Direction.D if sign > 0 else Direction.U
        else:
            travel = Direction.R if sign > 0 else Direction.L
        legs: list[Leg] = []
        walls: list[tuple[str, int]] = []
        for band in bands:
            f = grid.facing(axis, pos, band)
            if (
                isinstance(f, str)
                and f not in (e.src.section, e.tgt.section, e.trunk)
                and f == _across(grid, axis, pos, band)
            ):
                raise RecordError(
                    f"{e.edge} run {i} is stated through {f}, which spans "
                    f"both sides of its gap in band {band}",
                    rule="run legs",
                    subject=(*e.edge, f),
                )
            if isinstance(f, str):
                leg = Leg(LegKind.BESIDE, (band, band), beside=f)
                passed = grid.passed_in_column(pos, f)
                if passed is not None and passed not in walls:
                    walls.append(passed)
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
                _rests(grid, axis, pos, legs),
                passing=i in passing,
                walls=tuple(walls),
                leaves=leaves,
            )
        )
    for i, (a, b) in enumerate(pairwise(tuple(out))):
        if a.lateral[0] != "gap" or b.lateral[0] != "gap" or not (a.legs and b.legs):
            continue
        past_a = b.lateral[1] if a.sign > 0 else b.lateral[1] - 1
        past_b = a.lateral[1] - 1 if b.sign > 0 else a.lateral[1]
        for sid in grid.occupants(a.axis, past_a):
            if grid.lateral(sid, a.axis)[0] <= past_b <= grid.lateral(sid, a.axis)[1]:
                out[i] = replace(out[i], across=(*out[i].across, (sid, -b.sign, 1)))
                out[i + 1] = replace(
                    out[i + 1], across=(*out[i + 1].across, (sid, a.sign, -1))
                )
    return tuple(out)


def _rests(grid: Grid, axis: str, pos: Position, legs: Sequence[Leg]) -> int:
    """:attr:`RunLegs.rests` of a run of *axis* at *pos* passing *legs*."""
    if pos[0] != "gap":
        return 0
    keys = [leg.key for leg in legs if leg.key is not None]
    low = [grid.lateral(s, axis)[1] == pos[1] - 1 for key in keys for s in key.low]
    high = [grid.lateral(s, axis)[0] == pos[1] for key in keys for s in key.high]
    if any(low) and high and not any(high):
        return -1
    if any(high) and low and not any(low):
        return 1
    return 0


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
_OVER_RIGHT_TO_RIGHT = "y#S x>S y<T x>T y#T"


def _wrap(start: str, lead: str, reach: str, land: str, back: str = "") -> _Pattern:
    """A route rounding its source and its target into another row (column):
    out along *start*, down *lead*, across, down *reach* and in on *land*.
    *back* is the travel mark of the run across where the wrap always turns
    back on its lead, however its two ports lie."""

    def pattern(r: _Runs) -> str:
        return f"{start} {lead} {r.crossing(lead, reach)}{back} {reach} {land}"

    return pattern


def _straight_or_jog(r: _Runs) -> str:
    """A vertical hop runs straight where its ports share x, else jogs in the
    row gap between its sections."""
    return "x#S" if r.e.sign_x == 0 else "x#S y~S x#T"


def _perp_entry(r: _Runs) -> str:
    """A side exit into a TOP or BOTTOM entry: its lead, then a riser beside
    the source, then a jog in the gap beyond the port's own edge.  A riser
    already in the landing column (a straight drop, or ports sharing x) drops
    straight in with no jog, toward the port.

    The jog lies outside the target's port, so the riser travels toward there
    whatever the bands of the two ends; a jog that also passes a section of
    the target's row lies outside the whole row, so its riser travels by the
    grid."""
    lead = _lead(r)
    if r.e.path.level is CorridorLevel.STRAIGHT_DROP or r.e.sign_x == 0:
        return f"y#S {lead}*"
    travel = (
        "" if r.passes_row_of_target(lead) else {-1: "^", 1: "v"}.get(r.e.landing, "")
    )
    jog = "y<T" if r.e.tgt.side is PortSide.TOP else "y>T"
    return f"y#S {lead}{travel} {jog} x#T"


def _straight(r: _Runs) -> str:
    return f"{_NORMAL_AXIS[r.e.src.side]}#{'T' if r.e.levelled else 'S'}"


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


def _right_entry_loop(r: _Runs) -> str:
    """A side exit looping round its target to a right entry passes its
    source's row on the screen side its approach record states, over the top
    where it states none."""
    beside = "y>S" if r.e.approach == "below" else "y<S"
    return f"y#S {_lead(r)} {beside} x>T y#T"


def _u_bypass(r: _Runs) -> str:
    """A U hop past sections of its own row leaves that row in the gap before
    the first of them, so it runs on with its bundle until the section that
    turns it aside; a hop to another row leaves beside its source."""
    right = r.e.src.side is PortSide.RIGHT
    beside = ("x)S" if right else "x(S") if r.same_row else _lead(r)
    return f"y#S {beside} y=B {'x<T' if right else 'x>T'} y#T"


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
    lead = "y_S" if r.same_row else "y#S"
    return f"{lead} {'x<T' if r.e.tgt.side is PortSide.LEFT else 'x>T'} y#T"


def _top_exit_turn_in(r: _Runs) -> str:
    """A top exit's fork turns straight into a side entry standing above its
    row that faces it; any other it reaches over the top of its source, on
    the entry's own side of the target."""
    s, t = (r.grid.cells[x.section] for x in (r.e.src, r.e.tgt))
    left = r.e.tgt.side is PortSide.LEFT
    faces = s.cols[1] < t.cols[0] if left else s.cols[0] > t.cols[1]
    if faces and t.rows[1] < s.rows[0]:
        return "x#S y#T"
    return f"x#S y<S {'x<T' if left else 'x>T'} y#T"


def _level_ports(r: _Runs) -> str:
    """A top or bottom exit into an entry on that same side runs straight
    where the two ports share x, else out past its source and across."""
    if r.e.sign_x == 0:
        return "x#S"
    return f"x#S {'y<S' if r.e.src.side is PortSide.TOP else 'y>S'} x#T"


def _staged_wrap_out(r: _Runs) -> str:
    """A top or bottom exit into a right entry leaves past its source's own
    edge.  A target on the row side it leaves from is reached from there,
    beside it; one on the far side is reached through the gap beyond the
    source, which the route drops into beside the source."""
    s, t = (r.grid.cells[x.section] for x in (r.e.src, r.e.tgt))
    if r.e.src.side is PortSide.TOP:
        out, back, far = "y<S", "y>S", t.rows[0] > s.rows[1]
    else:
        out, back, far = "y>S", "y<S", t.rows[1] < s.rows[0]
    return f"x#S {out} {f'x>S {back} ' if far else ''}x>T y#T"


def _top_far_side_wrap(r: _Runs) -> str:
    """A top exit into a side entry on its far side leaves over its source.
    It drops beside the source to a target below; one standing above is
    reached from the gap it left into, which is the gap that drop would
    start and end in."""
    reach = "x<T" if r.e.tgt.side is PortSide.LEFT else "x>T"
    if r.at("y~S") == r.at("y<S"):
        return f"x#S y<S {reach} y#T"
    return f"x#S y<S x~S y~S {reach} y#T"


def _over_and_in(r: _Runs) -> str:
    """A top or bottom exit into a top or bottom entry it does not face runs
    out past its source, beside it, and in past its target.  Where no section
    stands between the two in the rows its riser passes, the target alone
    stands beside that riser, so it lies beside the target."""
    out = "y<S" if r.e.src.side is PortSide.TOP else "y>S"
    reach = "y<T" if r.e.tgt.side is PortSide.TOP else "y>T"
    riser = "x~T" if r.open_between("x~S", "x~T", out, reach) else "x~S"
    return f"x#S {out} {riser} {reach} x#T"


def _outermost_drop(r: _Runs) -> str:
    """A side exit into an entry on that same side drops beside the outermost
    of its two ends' columns on that side."""
    s, t = (r.grid.cells[x.section] for x in (r.e.src, r.e.tgt))
    if r.e.src.side is PortSide.RIGHT:
        return f"y#S x>{'S' if s.cols[1] > t.cols[1] else 'T'} y#T"
    return f"y#S x<{'S' if s.cols[0] < t.cols[0] else 'T'} y#T"


_WRAP_RIGHT_TO_LEFT = _wrap("y#S", "x>S", "x<T", "y#T", back="^")
_WRAP_LEFT_TO_RIGHT = _wrap("y#S", "x<S", "x>T", "y#T", back="v")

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
        **{
            (family, _ANY, _ANY, _R, _L): "y#S x>S y#T"
            for family in (_F.STANDARD_L_SHAPE, _F.SAME_X_VERTICAL_DROP)
        },
        **{
            (family, _ANY, _ANY, side, side): _outermost_drop
            for family in (_F.STANDARD_L_SHAPE, _F.BYPASS_L_SHAPE, _F.MERGE_ENTRY)
            for side in (_L, _R)
        },
        (_F.BYPASS_FAMILY, _ANY, None, _R, _L): _u_bypass,
        (_F.BYPASS_FAMILY, _ANY, _V.RISE, _R, _L): _RISE_RIGHT_TO_LEFT,
        (_F.BYPASS_FAMILY, _ANY, _V.OWN_TRACK, _R, _L): _own_track_u,
        (_F.BYPASS_FAMILY, _ANY, _V.OWN_TRACK, _L, _R): _own_track_u,
        (_F.BYPASS_FAMILY, _ANY, None, _L, _R): _u_bypass,
        (_F.MERGE_TRUNK, None, None, _R, _L): _U_RIGHT_TO_LEFT,
        (_F.MERGE_TRUNK, None, _V.RISE, _R, _L): _RISE_RIGHT_TO_LEFT,
        (_F.MERGE_BRANCH, _ANY, None, _R, None): "y#S x>Sv =y=B",
        (_F.MERGE_BRANCH, _ANY, _V.RISE, _R, None): "y#S x>S^ =y=B",
        (_F.MERGE_ENTRY_CORRIDOR, _ANY, None, _R, _L): "y#S x>S y>S x<T y#T",
        (_F.LEFT_ENTRY_WRAP, _C.WRAP, None, _R, _L): _WRAP_RIGHT_TO_LEFT,
        (_F.LEFT_ENTRY_WRAP, _C.WRAP, None, _T, _L): _wrap(
            "x#S y<S", "x>S", "x<T", "y#T"
        ),
        (_F.BYPASS_LEFT_ENTRY, _ANY, None, _R, _L): _WRAP_RIGHT_TO_LEFT,
        (_F.BYPASS_LEFT_EXIT_AROUND_BELOW, _ANY, None, _L, _L): _far_side_left_wrap,
        (_F.RIGHT_ENTRY_WRAP, None, None, _R, _R): _right_entry_loop,
        (_F.RIGHT_ENTRY_WRAP, None, None, _L, _R): _right_entry_loop,
        (_F.RIGHT_ENTRY_WRAP, _C.STAGED_WRAP, None, _R, _R): "y#S x>S y>S x>T y#T",
        (_F.RIGHT_ENTRY_WRAP, _C.DROP_IN, None, _R, _R): "y#S x>T y#T",
        **{
            (_F.RIGHT_ENTRY_WRAP, shape, None, _L, _R): _WRAP_LEFT_TO_RIGHT
            for shape in (_C.STAGED_WRAP, _C.DROP_IN)
        },
        (_F.BYPASS_RIGHT_ENTRY_CROSS_ROW, _C.GAP_ABOVE, None, _L, _R): (
            _WRAP_LEFT_TO_RIGHT
        ),
        **{
            (family, _C.GAP_ABOVE, None, _R, _R): _OVER_RIGHT_TO_RIGHT
            for family in (
                _F.BYPASS_RIGHT_ENTRY_CROSS_ROW,
                _F.RIGHT_ENTRY_CROSS_ROW_WRAP,
            )
        },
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
        (_F.BOTTOM_ENTRY_L_SHAPE, _C.NO_RISER, None, _B, _B): _level_ports,
        (_F.BOTTOM_ENTRY_L_SHAPE, _C.RISER_LEFT, None, _T, _B): ("x#S y<S x<T y>T x#T"),
        (_F.BOTTOM_ENTRY_L_SHAPE, _C.SIDE_FAN_TRAVERSE, None, _T, _B): (
            _straight_or_jog
        ),
        (_F.TB_BOTTOM_EXIT, _ANY, None, _B, _T): _straight_or_jog,
        (_F.TB_BOTTOM_EXIT, _ANY, None, _B, _R): "x#S y#T",
        (_F.TB_BOTTOM_EXIT, _ANY, None, _B, _B): "x#S",
        (_F.PERP_EXIT, _C.STRAIGHT_IN, None, _B, _T): _straight_or_jog,
        (_F.TB_PERP_EXIT_OVER, _ANY, None, _T, _L): "x#S y<S x<T y#T",
        (_F.TB_PERP_EXIT_OVER, _C.STRAIGHT_IN, None, _T, _T): "x#S y<S x#T",
        (_F.TOP_ENTRY_L_SHAPE, _C.NO_RISER, None, _T, _T): _level_ports,
        (_F.BOTTOM_EXIT_JUNCTION_VIA_GAP, _ANY, None, _T, _L): _top_exit_to_left_entry,
        (_F.BOTTOM_EXIT_JUNCTION_VIA_GAP, _ANY, None, _T, _B): "x#S y<S x>S y>T",
        (_F.TB_BOTTOM_EXIT_AROUND_STACK, _ANY, None, _B, _T): _straight_or_jog,
        (_F.MERGE_ENTRY, _ANY, None, _R, _L): _packed_drop("x>S", "y#T"),
        (_F.PERP_EXIT, _C.STRAIGHT_IN, None, _T, _T): "x#S y<S x#T",
        (_F.PERP_EXIT, _C.ALIGNED_DROP, None, None, None): "x#S",
        (_F.NEAR_VERTICAL_JUNCTION, _ANY, None, _R, _R): "y#S x>S y#T",
        (_F.NEAR_VERTICAL_JUNCTION, _ANY, None, _R, _L): _packed_drop("x>S", "y#T"),
        (_F.LEFT_ENTRY_WRAP, _C.GAP_ABOVE, None, _R, _L): "y#S x>S y<T x<T y#T",
        (_F.BYPASS_PACKED_CELL_SAME_ROW, _C.OVER_TOP, None, _R, _L): (
            "y#S x>S y<S x<T y#T"
        ),
        (_F.BYPASS_L_SHAPE, _ANY, None, _R, _L): _packed_drop("x>S", "y#T"),
        (_F.SERPENTINE_LEFT, _ANY, None, _L, _L): "y#S x<S y#T",
        (_F.PERP_EXIT, None, None, _B, None): "x#S y>S x~S y#T",
        **{
            (family, _C.ENTRY_SIDE_CROSSING, None, src, tgt): _over_and_in
            for family in (_F.PERP_EXIT, _F.TB_PERP_EXIT_OVER)
            for src in (_T, _B)
            for tgt in (_T, _B)
        },
        (_F.BOTTOM_EXIT_JUNCTION, _ANY, None, _B, _R): "x#S y#T",
        (_F.BOTTOM_EXIT_JUNCTION, _ANY, None, _B, _L): "x#S y>S",
        (_F.BOTTOM_EXIT_JUNCTION, _ANY, None, _T, _L): _top_exit_turn_in,
        (_F.BOTTOM_EXIT_JUNCTION, _ANY, None, _T, _R): _top_exit_turn_in,
        (_F.BOTTOM_EXIT_JUNCTION_RIGHT_LANDINGS, _ANY, None, _B, _R): (
            "x#S y>S x>T y#T"
        ),
        (_F.BOTTOM_EXIT_JUNCTION_VIA_GAP, _ANY, None, _B, _L): "x#S y>S x<T y#T",
        (_F.PERP_EXIT_FAR_SIDE_WRAP, _ANY, None, _B, _L): "x#S y>S x<T y#T",
        (_F.TB_BOTTOM_EXIT, _ANY, None, _T, _B): _straight_or_jog,
        (_F.TB_BOTTOM_EXIT_AROUND_STACK, _ANY, None, _T, _B): _straight_or_jog,
        (_F.MERGE_TRUNK, None, None, _R, _R): "y#S x>S y>S x>T y#T",
        (_F.MERGE_TRUNK, None, None, _L, _R): "y#S x<S y>S x>T y#T",
        (_F.MERGE_TRUNK_AROUND_BELOW, _ANY, None, _R, _L): "y#S x>S y>S x<T y#T",
        (_F.MERGE_ENTRY_AROUND_BELOW, _ANY, None, _R, _L): "y#S x>S y>T x<T y#T",
        (_F.BYPASS_FAMILY, _ANY, None, _R, _R): "y#S x>S y=B x>T y#T",
        (_F.BYPASS_FAMILY, _ANY, _V.RISE, _R, _R): "y#S x>S^ y=B x>T y#T",
        **{
            (family, _C.AROUND_BELOW, None, side, _R): _around_below_right
            for family in (
                _F.BYPASS_RIGHT_ENTRY_CROSS_ROW,
                _F.RIGHT_ENTRY_CROSS_ROW_WRAP,
            )
            for side in (_L, _R)
        },
        (_F.MERGE_ENTRY, _ANY, None, _L, _R): "y#S x<S y#T",
        (_F.BYPASS_CELLMATE_GAP_DROP, _C.U_BYPASS, None, _R, _L): (
            "y#S x>S y>S x<T y#T"
        ),
        (_F.BYPASS_CELLMATE_GAP_DROP, _C.CELLMATE_GAP, None, _R, _L): ("y#S x>S y#T"),
        **{
            (_F.BYPASS_PACKED_CELL_SAME_ROW, shape, None, _R, _L): (
                "y#S x>S y>S x<T y#T"
            )
            for shape in (_C.BELOW, _C.WRAP)
        },
        (_F.LEFT_EXIT_FAR_SIDE_WRAP, _ANY, None, _L, _L): _far_side_left_wrap,
        **{
            (_F.LEFT_ENTRY_WRAP, shape, None, _R, _L): "y#S x>S y>T x<T y#T"
            for shape in (_C.BELOW, _C.BELOW_PAST_STACK)
        },
        (_F.RIGHT_ENTRY_PLOUGH_BYPASS, _ANY, _ANY, _R, _R): _OVER_RIGHT_TO_RIGHT,
        (_F.TOP_ENTRY_L_SHAPE, _C.SIDE_FAN_TRAVERSE, None, _R, _T): "y#S x#T",
        (_F.LEFT_ENTRY_WRAP, _C.BAND_HOP, None, _R, _L): "y#S x>S y~T x<T y#T",
        (_F.LEFT_ENTRY_WRAP, _C.LEFT_EXIT_DROP, None, _L, _L): _outermost_drop,
        # A hand-over rides the track of its line's branch into its carrier
        # as far as the gap where that branch turns in, leaves it there
        # (RunLegs.leaves) and passes under the carrier.
        (_F.BYPASS_PACKED_CELL_SAME_ROW, _C.HANDOFF, None, _R, _L): (
            "y#S x>S y>S x<Mv y>S x<T y#T"
        ),
        (_F.BYPASS_PACKED_CELL_SAME_ROW, _C.HANDOFF, _V.OWN_TRACK, _R, _L): (
            "y_S x<Mv y>S x<T y#T"
        ),
        (_F.TOP_ENTRY_L_SHAPE, _C.NO_RISER, _V.OWN_TRACK, _T, _T): "x#S y<S x#T",
        (_F.TOP_ENTRY_L_SHAPE, _C.RISER_LEFT, None, _R, _T): "y#S x<T y<T x#T",
        **{
            (_F.RIGHT_ENTRY_WRAP, _C.STAGED_WRAP, None, side, _R): _staged_wrap_out
            for side in (_T, _B)
        },
        (_F.BYPASS_LEFT_ENTRY, _C.LEFT_EXIT_DROP, None, _L, _L): _outermost_drop,
        (_F.PERP_EXIT_FAR_SIDE_WRAP, _ANY, None, _T, _L): _top_far_side_wrap,
        (_F.PERP_EXIT_FAR_SIDE_WRAP, _ANY, None, _T, _R): _top_far_side_wrap,
        (_F.MERGE_ENTRY_CORRIDOR, _ANY, None, _T, _L): "x#S y<S x>S y>S x<T y#T",
    }
)


_MIRRORED_SIDES = MappingProxyType(
    {"x": MappingProxyType({_L: _R, _R: _L}), "y": MappingProxyType({_T: _B, _B: _T})}
)
_MIRRORED_NAMES: Mapping[str, Mapping[object, object]] = MappingProxyType(
    {
        "x": MappingProxyType(
            {_C.RISER_LEFT: _C.RISER_RIGHT, _C.RISER_RIGHT: _C.RISER_LEFT}
        ),
        "y": MappingProxyType(
            {
                _F.TOP_ENTRY_L_SHAPE: _F.BOTTOM_ENTRY_L_SHAPE,
                _F.BOTTOM_ENTRY_L_SHAPE: _F.TOP_ENTRY_L_SHAPE,
            }
        ),
    }
)
"""The families and shapes named for a side, by the axis whose mirroring
exchanges them; the others keep their name."""
_MIRROR = str.maketrans("<>()", "><)(")
_TURNED = str.maketrans("^v", "v^")


def _mirrored(text: str, axis: str) -> str | None:
    """The run pattern *text* with the two directions of *axis* exchanged:
    the gap a run of that axis stands in, and the travel of a run of the
    other.  ``None`` where it names the bypass channel and *axis* is ``y``:
    the channel lies below its row whichever way the route comes."""
    if axis == "y" and "=B" in text:
        return None
    return " ".join(
        token[0] + token[1:].translate(_MIRROR)
        if token[0] == axis
        else token.translate(_TURNED)
        for token in text.split()
    )


_Name = TypeVar("_Name")


def _stated_template(e: EdgeInput, mirror: str) -> _P | None:
    """The most specific stated entry for *e* mirrored along each axis of
    *mirror*: its family, keyed by shape and level (:data:`_ANY` for any) and
    port sides (``None`` for any)."""

    def seen(name: _Name) -> _Name:
        for axis in mirror:
            name = cast(_Name, _MIRRORED_NAMES[axis].get(name, name))
        return name

    def side(at: PortSide) -> PortSide:
        for axis in mirror:
            at = _MIRRORED_SIDES[axis].get(at, at)
        return at

    family = seen(e.path.family)
    shapes: tuple[CorridorShape | _Any | None, ...] = (seen(e.path.shape), _ANY)
    levels: tuple[CorridorLevel | _Any | None, ...] = (e.path.level, _ANY)
    src, tgt = side(e.src.side), side(e.tgt.side)
    for src_side, tgt_side in ((src, tgt), (src, None), (None, None)):
        for shape in shapes:
            for level in levels:
                found = _TEMPLATES.get((family, shape, level, src_side, tgt_side))
                if found is not None:
                    return found
    return None


def _mirrored_template(e: EdgeInput) -> _P | None:
    """The entry stated for *e*, else the mirror image of the run pattern
    stated for its mirror image, left to right, top to bottom or both."""
    if (stated := _stated_template(e, "")) is not None:
        return stated
    for mirror in ("x", "y", "xy"):
        found = _stated_template(e, mirror)
        text = found if isinstance(found, str) else None
        for axis in mirror:
            text = None if text is None else _mirrored(text, axis)
        if text is not None:
            return text
    return None


def _template(e: EdgeInput) -> _P:
    """*e*'s run pattern (:func:`_mirrored_template`), else, out of a top or
    bottom exit, the run pattern that exit's ports have whatever its fork's
    arms are filed under.  A merge junction stands on its entry port's track,
    so its hop into the port runs straight on whatever family placement first
    named it."""
    if e.edge[0].startswith(MERGE_JUNCTION_PREFIX):
        return _straight
    over = replace(
        e,
        path=replace(
            e.path,
            family=_F.TB_PERP_EXIT_OVER,
            shape=_C.ENTRY_SIDE_CROSSING,
            level=None,
        ),
    )
    for filed in (e, over):
        if (pattern := _mirrored_template(filed)) is not None:
            return pattern
    raise RecordError(
        f"{e.edge} has no run pattern: {e.path.family}, shape {e.path.shape}, "
        f"level {e.path.level}, {e.src.side} to {e.tgt.side}",
        rule="run pattern",
        subject=e.edge,
    )


def _stated_text(grid: Grid, e: EdgeInput) -> tuple[_Runs, str]:
    """*e*'s run pattern as text, and the positions it names."""
    pattern = _template(e)
    runs = _Runs(grid, e)
    return runs, pattern if isinstance(pattern, str) else pattern(runs)


def _lead_turn(grid: Grid, e: EdgeInput) -> tuple[int, bool] | None:
    """Where *e*'s run pattern opens with a lead level with its source's port
    and a riser in a gap past that port: the gap furthest from the source the
    lead reaches before it must turn, and whether the riser is named from the
    source, so it stands wherever the lead turns.

    A riser named from the source may stand as far as the gap before the
    first section past the source in the bands the connection's two ends
    span, its own target among them, and beside the source where the target
    does not stand past it.  A riser named from anything else stands where
    it is named.
    """
    runs, text = _stated_text(grid, e)
    lead, outward = port_run(e.src.side)
    riser = "x" if lead == "y" else "y"
    tokens = [token.rstrip("^v*") for token in text.split()]
    if len(tokens) < 2 or tokens[0] != f"{lead}#S" or tokens[1][0] != riser:
        return None
    lo, hi = grid.lateral(e.src.section, riser)
    beside = hi + 1 if outward > 0 else lo
    if tokens[1][1:] not in ((">S", ")S") if outward > 0 else ("<S", "(S")):
        at = runs.at(tokens[1])[1] if "|" not in tokens[1] else ("split",)
        if at[0] != "gap" or (at[1] - beside) * outward < 0:
            return None
        return at[1], False
    first, last = grid.lateral(e.tgt.section, riser)
    if (first <= hi) if outward > 0 else (last >= lo):
        return beside, True
    ends = [grid.along(end.section, riser) for end in (e.src, e.tgt)]
    bands = min(a for a, _ in ends), max(b for _, b in ends)
    past = [
        grid.lateral(sid, riser)
        for sid, cell in grid.cells.items()
        if cell.occupant
        and grid.along(sid, riser)[0] <= bands[1]
        and bands[0] <= grid.along(sid, riser)[1]
    ]
    if outward > 0:
        return min(a for a, _ in past if a > hi), True
    return max(b + 1 for _, b in past if b < lo), True


def fan_turns(grid: Grid, stated: Iterable[EdgeInput]) -> dict[EdgeKey, int]:
    """Per arm of a fork whose riser off the fork's lead is named from its
    source, the gap its fan turns in.

    The lines of one fork share its lead, so its arms run on together as far
    as every one of them can (:func:`_lead_turn`) and turn in one gap: the
    limit nearest the source.  A line that has its lead alone, out of a fork
    of that one line or out of no fork, turns where its own run pattern
    states."""
    forks: dict[str, list[EdgeInput]] = defaultdict(list)
    for e in stated:
        if e.edge[0].startswith(FORK_JUNCTION_PREFIX):
            forks[e.edge[0]].append(e)
    out: dict[EdgeKey, int] = {}
    for arms in forks.values():
        if len({e.edge[2] for e in arms}) < 2 or grid.packed(arms[0].src.section):
            continue
        turns = {e.edge: turn for e in arms if (turn := _lead_turn(grid, e))}
        if turns:
            nearest = min if port_run(arms[0].src.side)[1] > 0 else max
            gap = nearest(limit for limit, _ in turns.values())
            out.update({edge: gap for edge, (_, free) in turns.items() if free})
    return out


def edge_runs(grid: Grid, e: EdgeInput) -> tuple[RunLegs, ...]:
    """*e*'s runs in travel order."""
    runs, text = _stated_text(grid, e)
    end = runs.end(text)
    stated, travels, held = runs.pattern(text), runs.travels(text), runs.held(text)
    if e.turn is not None:
        stated[1] = (stated[1][0], ("gap", e.turn))
    passing: frozenset[int] = frozenset()
    if e.path.family is not RouteFamilyId.SAME_Y_STRAIGHT:
        stated, travels, passing = clear_of_boxes(grid, e, stated, travels, held, end)
    if len(stated) == 3 and None not in (held[0], held[-1]):
        # The one run between two port levels travels by the ports' own
        # difference, which their bands need not follow.
        travels[1] = (e.sign_y if stated[1][0] == "x" else e.sign_x) or None
    return run_legs(grid, e, stated, travels, end, passing, runs.leaving(text))


def edge_legs(grid: Grid, e: EdgeInput) -> tuple[Leg, ...]:
    """*e*'s legs in travel order."""
    return flat_legs(edge_runs(grid, e))[0]


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def grid_of(graph: MetroGraph) -> Grid:
    """The grid of *graph*'s placed sections.  A section occupies its cells
    where it draws its box or holds stations."""
    cells = {
        sid: (
            (s.grid_col, s.grid_col + max(1, s.grid_col_span) - 1),
            (s.grid_row, s.grid_row + max(1, s.grid_row_span) - 1),
            s.draws_box or bool(s.station_ids),
        )
        for sid, s in graph.sections.items()
        if s.grid_col >= 0 and s.grid_row >= 0
    }
    leftward = frozenset(
        sid
        for sid, s in graph.sections.items()
        if box_growth_sign(s.direction, "x") < 0
    )
    return Grid(cells, packs_of(graph), leftward)


def header_box_id(section_id: str) -> str:
    """The key :func:`boxes_of` gives a section's header box under."""
    return f"{section_id}::header"


class HeaderBox(tuple[float, float, float, float]):
    """A section header's box with the side of its section it stands on:
    ``axis`` names the runs that pass it lengthwise (``"y"`` for a header
    above or below its box) and ``side`` is ``-1`` on the low side of that
    axis, ``1`` on the high.  Its edge on that side is the header's outer
    edge; the opposite one is the section box's own edge."""

    axis: str
    side: int

    def __new__(cls, box: Box, axis: str = "y", side: int = -1) -> HeaderBox:
        self = super().__new__(cls, box)
        self.axis = axis
        self.side = side
        return self

    def at(self, box: Box) -> HeaderBox:
        """This header standing at *box*."""
        return HeaderBox(box, self.axis, self.side)

    @property
    def outer(self) -> float:
        return self[BOX_EDGES[self.axis][self.side > 0]]

    @property
    def edge(self) -> float:
        return self[BOX_EDGES[self.axis][self.side < 0]]

    @property
    def empty(self) -> bool:
        near, far = BOX_EDGES[self.axis]
        return self[near] >= self[far]


BOX_EDGES: Mapping[str, tuple[int, int]] = MappingProxyType({"x": (0, 2), "y": (1, 3)})
"""The indices of a box's low and high edge across a run of each axis."""


def header_of(boxes: Mapping[str, Box], section_id: str) -> HeaderBox | None:
    """*section_id*'s header box among *boxes*, if they hold one."""
    header = boxes.get(header_box_id(section_id))
    if header is not None and not isinstance(header, HeaderBox):
        raise RecordError(
            f"the header box of {section_id} states no side",
            rule="header box",
            subject=(section_id,),
        )
    return header


def box_across(box: Box, near: int, far: int, low: float, high: float) -> Box:
    """*box* with its edges *near* and *far* at *low* and *high*: a header
    keeps the side of its section it stands on."""
    edges = list(box)
    edges[near], edges[far] = low, high
    moved = (edges[0], edges[1], edges[2], edges[3])
    return box.at(moved) if isinstance(box, HeaderBox) else moved


def boxes_of(graph: MetroGraph, full_wrap: bool = False) -> Mapping[str, Box]:
    """Each section's placed footprint, the one box extent the record reads:
    its box, topped by its header where that stands above it, and under
    :func:`header_box_id` that header's own box, standing on the section's.
    With *full_wrap* each header has all the lines its box's width asks for."""
    out: dict[str, Box] = {}
    for sid, s in graph.sections.items():
        out[sid] = (
            s.bbox_x,
            section_header_top(graph, s, full_wrap),
            s.bbox_x + s.bbox_w,
            s.bbox_y + s.bbox_h,
        )
        extent = section_header_extent(graph, s, full_wrap)
        out[header_box_id(sid)] = HeaderBox(
            (s.bbox_x, s.bbox_y, s.bbox_x, s.bbox_y)
            if extent is None
            else (extent[0], extent[2], extent[1], s.bbox_y),
            "y",
            -1,
        )
    return MappingProxyType(out)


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


def _placed(graph: MetroGraph, node: str) -> tuple[float, float]:
    station = graph.stations[node]
    return station.x, station.y


def _landing(graph: MetroGraph, src: Port, tgt: Port) -> int:
    """:attr:`EdgeInput.landing` of a connection between ports *src* and
    *tgt*."""
    axis, outward = port_run(tgt.side)
    along = 1 if axis == "x" else 0
    room = bypass_clearance()
    if tgt.side is PortSide.TOP:
        room += SECTION_HEADER_PROTRUSION
    at = _placed(graph, tgt.id)[along] + outward * room
    step = at - _placed(graph, src.id)[along]
    return (step > 0) - (step < 0)


def edge_inputs(
    ctx: _RoutingCtx, paths: Mapping[EdgeKey, CorridorPath], grid: Grid
) -> Iterator[EdgeInput]:
    """The stated inputs of every connection with a decided path whose two
    ends are ports (or hang off them) of sections on *grid*."""
    trunks: dict[str, EdgeInput] = {}
    stated = list(_port_inputs(ctx, paths, grid))
    turns = fan_turns(grid, stated)
    stated = [replace(e, turn=turns.get(e.edge)) for e in stated]
    for e in stated:
        if e.path.family is RouteFamilyId.MERGE_TRUNK:
            trunks[e.edge[1]] = e
    for e in stated:
        onto = trunks.get(e.edge[1])
        yield e if onto is None or onto is e else replace(e, onto=onto)


def _port_inputs(
    ctx: _RoutingCtx, paths: Mapping[EdgeKey, CorridorPath], grid: Grid
) -> Iterator[EdgeInput]:
    """:func:`edge_inputs`, each connection read alone."""
    graph = ctx.graph
    trunks = {
        key[1]: key[0]
        for key, path in paths.items()
        if path.family is RouteFamilyId.MERGE_TRUNK
    }
    entered = frozenset(
        (port.section_id, port.side, edge.line_id)
        for edge in graph.edges
        for port in (graph.ports.get(edge.target),)
        if port is not None and port.is_entry and port.section_id in grid.cells
    )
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
            landing=facts.stacked or _landing(graph, a, b),
            entered=entered,
            levelled=levelled(graph, "y", src, tgt),
        )


def corridor_membership(
    ctx: _RoutingCtx, paths: Mapping[EdgeKey, CorridorPath]
) -> CorridorMembership:
    """The corridor membership of the decided *paths*, in the corridor
    stage's routing context *ctx*.

    Reads the decided paths, grid cells, packs, port sides and the signs of
    each connection's own port difference, never a box extent.
    """
    grid = grid_of(ctx.graph)
    return invert_legs(
        {e.edge: edge_legs(grid, e) for e in edge_inputs(ctx, paths, grid)}
    )
