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
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypeAlias

from nf_metro.layout.corridor_plan import CorridorShape
from nf_metro.layout.geometry import packed_section_visual_order
from nf_metro.layout.routing.common import Direction
from nf_metro.layout.routing.families import RouteFamilyId
from nf_metro.layout.routing.inter_section_handlers import _build_inter_facts
from nf_metro.layout.routing.offsets import _recorded_approach
from nf_metro.parser.model import FORK_JUNCTION_PREFIX, PortSide

if TYPE_CHECKING:
    from nf_metro.layout.corridor_plan import CorridorPath
    from nf_metro.layout.routing.context import _RoutingCtx
    from nf_metro.layout.routing.reserved_bands import EdgeKey
    from nf_metro.parser.model import MetroGraph

Boundary: TypeAlias = tuple[str, ...]
"""The occupant facing a strip on one side: one section, a whole packed cell
faced across, or :data:`MARGIN`."""

MARGIN: Boundary = ()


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

    def lines(self, key: CorridorKey) -> frozenset[str]:
        """The lines that run through corridor *key*."""
        return frozenset(entry.edge[2] for entry in self.members.get(key, ()))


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
        self.size = {"x": len(remap["col"]), "y": len(remap["row"])}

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
            i = pos[1]
            inside = [
                s
                for s in occ
                if self.lateral(s, axis)[0] <= i <= self.lateral(s, axis)[1]
            ]
            if inside:
                return inside[0]
            lows = [s for s in occ if self.lateral(s, axis)[1] < i]
            highs = [s for s in occ if self.lateral(s, axis)[0] > i]
        return self._bound(axis, lows, True), self._bound(axis, highs, False)


# A run's lateral position, or a run end's along position, on one grid axis:
# ("gap", g) between indices g-1 and g, ("band", i) inside index i,
# ("bandset", i, j) somewhere in indices i..j, ("pgap", col, row, k) between
# packed mates k-1 and k of cell (col, row) (lateral x only).
Position: TypeAlias = tuple[Any, ...]
Run: TypeAlias = tuple[str, Position]

_OTHER = {"x": "y", "y": "x"}
_NORMAL_AXIS = {
    PortSide.LEFT: "y",
    PortSide.RIGHT: "y",
    PortSide.TOP: "x",
    PortSide.BOTTOM: "x",
}


def _numeric(pos: Position) -> float:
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


class _Runs:
    """Positions named relative to a connection's two end sections."""

    def __init__(self, grid: Grid, e: EdgeInput) -> None:
        self.grid = grid
        self.e = e

    def section(self, who: str) -> str:
        return self.e.src.section if who == "S" else self.e.tgt.section

    def at(self, token: str) -> Run:
        """``<axis><rel><who>``: rel ``<`` the gap before, ``>`` the gap after,
        ``#`` the own band of section ``S`` or ``T``, on the run's lateral
        axis."""
        axis, rel, who = token[0], token[1], token[2:].rstrip("^v")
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
        return axis, self.own(self.section(who), axis)

    @property
    def same_row(self) -> bool:
        return (
            self.grid.cells[self.e.src.section].rows
            == self.grid.cells[self.e.tgt.section].rows
        )

    def own(self, sid: str, axis: str) -> Position:
        span = self.grid.lateral(sid, axis)
        return (
            ("band", span[0]) if span[0] == span[1] else ("bandset", span[0], span[1])
        )

    def pattern(self, text: str) -> list[Run]:
        """Runs from ``text``'s tokens; a token ending ``^`` travels toward
        lower coordinates, ``v`` toward higher, whatever its ends' bands."""
        return [self.at(token) for token in text.split()]

    def travels(self, text: str) -> list[int | None]:
        return [{"^": -1, "v": 1}.get(token[-1]) for token in text.split()]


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


def legs_of_runs(
    grid: Grid, e: EdgeInput, runs: list[Run], travels: list[int | None]
) -> tuple[Leg, ...]:
    """The legs a run sequence passes, merged where neighbouring bands share
    one facing pair."""
    legs: list[Leg] = []
    for i, (axis, pos) in enumerate(runs):
        p0 = runs[i - 1][1] if i > 0 else _end_position(grid, e.src, axis)
        p1 = runs[i + 1][1] if i + 1 < len(runs) else _end_position(grid, e.tgt, axis)
        bands = _bands_between(p0, p1)
        step = _numeric(p1) - _numeric(p0)
        sign = travels[i] or (
            (1 if step > 0 else -1) if step else (e.sign_y if axis == "x" else e.sign_x)
        )
        if axis == "x":
            travel = Direction.D if sign > 0 else Direction.U
        else:
            travel = Direction.R if sign > 0 else Direction.L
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
            prev = legs[-1] if legs else None
            if prev is not None and (prev.kind, prev.key, prev.beside) == (
                leg.kind,
                leg.key,
                leg.beside,
            ):
                legs[-1] = Leg(prev.kind, (prev.span[0], band), prev.key, prev.beside)
            else:
                legs.append(leg)
    return tuple(legs)


# ---------------------------------------------------------------------------
# Run sequences per family
# ---------------------------------------------------------------------------

_Pattern = Callable[[_Runs], str]
_ANY = "*"

_L, _R, _T, _B = PortSide.LEFT, PortSide.RIGHT, PortSide.TOP, PortSide.BOTTOM
_U_RIGHT_TO_LEFT = "y#S x>S y>S x<T y#T"
_RISE_RIGHT_TO_LEFT = "y#S x>S^ y>S x<T y#T"
_WRAP_RIGHT_TO_LEFT = "y#S x>S y~S x<T y#T"
_OVER_RIGHT_TO_RIGHT = "y#S x>S y<T x>T y#T"


def _straight_or_jog(r: _Runs) -> str:
    """A vertical hop runs straight where its ports share x, else jogs in the
    row gap between its sections."""
    return "x#S" if r.e.sign_x == 0 else "x#S y~S x#T"


def _straight(r: _Runs) -> str:
    return f"{_NORMAL_AXIS[r.e.src.side]}#S"


def _around_stack(r: _Runs) -> str:
    """A TB hop round its source's stacked column passes it on the side its
    approach record states: "above" is the screen-negative lateral side."""
    beside = "x<S" if r.e.approach == "above" else "x>S"
    return f"x#S y>S {beside} y<T x#T"


def _own_track_u(r: _Runs) -> str:
    """A U hop leaving on its own track runs in the channel below its row
    when its target shares the row, else level with its source."""
    if r.same_row:
        return "y>S x<T y#T"
    return "y#S x<T y#T"


_P = Callable[[_Runs], str] | str
_FamilyKey = tuple[RouteFamilyId, str, str, PortSide | None, PortSide | None]

_F = RouteFamilyId
_C = CorridorShape
_TEMPLATES: Mapping[_FamilyKey, _P] = MappingProxyType(
    {
        (_F.SAME_Y_STRAIGHT, _ANY, _ANY, None, None): _straight,
        (_F.STANDARD_L_SHAPE, _ANY, _ANY, _R, _L): "y#S x>S y#T",
        (_F.STANDARD_L_SHAPE, _ANY, _ANY, _L, _R): "y#S x<S y#T",
        (_F.BYPASS_FAMILY, _ANY, "", _R, _L): _U_RIGHT_TO_LEFT,
        (_F.BYPASS_FAMILY, _ANY, _C.RISE.value, _R, _L): _RISE_RIGHT_TO_LEFT,
        (_F.BYPASS_FAMILY, _ANY, _C.OWN_TRACK.value, _R, _L): _own_track_u,
        (_F.BYPASS_FAMILY, _ANY, "", _L, _R): "y#S x<S y>S x>T y#T",
        (_F.MERGE_TRUNK, "", "", _R, _L): _U_RIGHT_TO_LEFT,
        (_F.MERGE_TRUNK, "", _C.RISE.value, _R, _L): _RISE_RIGHT_TO_LEFT,
        (_F.MERGE_TRUNK, _C.NO_RISER.value, "", _R, _B): "y#S x>S y>T x#T",
        (_F.MERGE_BRANCH, _ANY, "", _R, _L): "y#S x>S y>S",
        (_F.MERGE_BRANCH, _ANY, _C.RISE.value, _R, _L): "y#S x>S y<S",
        (_F.MERGE_ENTRY_CORRIDOR, _ANY, "", _R, _L): _U_RIGHT_TO_LEFT,
        (_F.LEFT_ENTRY_WRAP, _C.WRAP.value, "", _R, _L): _WRAP_RIGHT_TO_LEFT,
        (_F.BYPASS_LEFT_ENTRY, _C.WRAP.value, "", _R, _L): _WRAP_RIGHT_TO_LEFT,
        (_F.BYPASS_LEFT_EXIT_AROUND_BELOW, _ANY, "", _L, _L): "y#S x<S y>S x<T y#T",
        (_F.RIGHT_ENTRY_WRAP, "", "", _R, _R): "y#S x>S y<S x>T y#T",
        (_F.RIGHT_ENTRY_WRAP, _C.STAGED_WRAP.value, "", _R, _R): _OVER_RIGHT_TO_RIGHT,
        (_F.RIGHT_ENTRY_WRAP, _C.DROP_IN.value, "", _R, _R): "y#S x>T y#T",
        (_F.BYPASS_RIGHT_ENTRY_CROSS_ROW, _C.GAP_ABOVE.value, "", _R, _R): (
            _OVER_RIGHT_TO_RIGHT
        ),
        (_F.RIGHT_ENTRY_CROSS_ROW_WRAP, _C.DROP_IN.value, "", _R, _R): "y#S x>S y#T",
        (_F.RIGHT_ENTRY_CROSS_ROW_WRAP, _C.LEFT_EXIT_STEP.value, "", _L, _R): (
            "y#S x>T y#T"
        ),
        (_F.TOP_ENTRY_L_SHAPE, _C.NO_RISER.value, "", _R, _T): "y#S x>S y<T x#T",
        (_F.TOP_ENTRY_L_SHAPE, _C.NO_RISER.value, "", _L, _T): "y#S x<S y<T x#T",
        (_F.TOP_ENTRY_L_SHAPE, _C.NO_RISER.value, "", _B, _T): _straight_or_jog,
        (_F.TOP_ENTRY_L_SHAPE, _C.RISER_RIGHT.value, "", _R, _T): "y#S x>T y<T x#T",
        (_F.MERGE_ENTRY_PERPENDICULAR, _C.NO_RISER.value, "", _R, _T): (
            "y#S x>S y<T x#T"
        ),
        (_F.BOTTOM_ENTRY_L_SHAPE, _C.NO_RISER.value, "", _R, _B): "y#S x>S y>T x#T",
        (_F.BOTTOM_ENTRY_L_SHAPE, _C.NO_RISER.value, _C.OWN_TRACK.value, _R, _B): (
            "y>S x#T"
        ),
        (_F.BOTTOM_ENTRY_L_SHAPE, _C.NO_RISER.value, "", _T, _B): _straight_or_jog,
        (_F.BOTTOM_ENTRY_L_SHAPE, _C.NO_RISER.value, "", _B, _B): "x#S",
        (_F.BOTTOM_ENTRY_L_SHAPE, _C.RISER_RIGHT.value, "", _R, _B): (
            "y#S x>T y>T x#T"
        ),
        (_F.TB_BOTTOM_EXIT, _ANY, "", _B, _T): _straight_or_jog,
        (_F.TB_BOTTOM_EXIT, _ANY, "", _B, _B): "x#S",
        (_F.TB_BOTTOM_EXIT, _ANY, "", _T, _T): "x#S",
        (_F.PERP_EXIT, _C.STRAIGHT_IN.value, "", _B, _T): _straight_or_jog,
        (_F.TB_PERP_EXIT_OVER, _ANY, "", _T, _L): "x#S y<S x<T y#T",
        (_F.BOTTOM_EXIT_JUNCTION_VIA_GAP, _ANY, "", _T, _L): "x#S y<S x<T y#T",
        (_F.TB_BOTTOM_EXIT_AROUND_STACK, _ANY, "", _B, _T): _around_stack,
        (_F.MERGE_ENTRY, _ANY, "", _R, _L): "y#S x>S y#T",
        (_F.PERP_EXIT, _C.STRAIGHT_IN.value, "", _T, _T): "x#S y<S x#T",
        (_F.PERP_EXIT, _C.STRAIGHT_IN.value, "", _B, _B): "x#S y>S x#T",
        (_F.PERP_EXIT, _C.ALIGNED_DROP.value, "", None, None): "x#S",
        (_F.TB_PERP_EXIT_OVER, _ANY, "", _B, _L): "x#S y>S x<T y#T",
        (_F.NEAR_VERTICAL_JUNCTION, _ANY, "", _R, _R): "y#S x>S y#T",
        (_F.NEAR_VERTICAL_JUNCTION, _ANY, "", _L, _L): "y#S x<S y#T",
        (_F.MERGE_BRANCH, _ANY, "", _L, _R): "y#S x<S y>S",
        (_F.LEFT_ENTRY_WRAP, _C.GAP_ABOVE.value, "", _R, _L): "y#S x>S y<T x<T y#T",
        (_F.BYPASS_PACKED_CELL_SAME_ROW, _C.OVER_TOP.value, "", _R, _L): (
            "y#S x>S y<S x<T y#T"
        ),
        (_F.BYPASS_L_SHAPE, _ANY, "", _R, _L): "y#S x>S y#T",
        (_F.SERPENTINE_LEFT, _ANY, "", _L, _L): "y#S x<S y#T",
    }
)


def _template(e: EdgeInput) -> _P | None:
    shape = e.path.shape.value if e.path.shape is not None else ""
    level = e.path.level.value if e.path.level is not None else ""
    for key in (
        (e.path.family, shape, level, e.src.side, e.tgt.side),
        (e.path.family, _ANY, level, e.src.side, e.tgt.side),
        (e.path.family, _ANY, _ANY, e.src.side, e.tgt.side),
        (e.path.family, shape, level, None, None),
        (e.path.family, _ANY, _ANY, None, None),
    ):
        found = _TEMPLATES.get(key)
        if found is not None:
            return found
    return None


def edge_legs(grid: Grid, e: EdgeInput) -> tuple[Leg, ...] | None:
    """*e*'s legs in travel order, or ``None`` where its family has no
    template."""
    pattern = _template(e)
    if pattern is None:
        return None
    runs = _Runs(grid, e)
    text = pattern if isinstance(pattern, str) else pattern(runs)
    return legs_of_runs(grid, e, runs.pattern(text), runs.travels(text))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _grid_of(graph: MetroGraph) -> Grid:
    cells = {
        sid: (
            (s.grid_col, s.grid_col + max(1, s.grid_col_span) - 1),
            (s.grid_row, s.grid_row + max(1, s.grid_row_span) - 1),
            s.draws_box,
        )
        for sid, s in graph.sections.items()
        if s.grid_col >= 0 and s.grid_row >= 0
    }
    packs = {
        cell: packed_section_visual_order(graph.sections, members)
        for cell, members in graph.cell_packs.items()
    }
    return Grid(cells, packs)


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


def _sign(delta: float, zero: bool) -> int:
    return 0 if zero else (1 if delta > 0 else -1)


def corridor_membership(
    ctx: _RoutingCtx, paths: Mapping[EdgeKey, CorridorPath]
) -> CorridorMembership:
    """The corridor membership of the decided *paths*, in the corridor
    stage's routing context *ctx*.

    Reads the decided paths, grid cells, packs, port sides and the sign of
    each connection's own port difference, never a box extent.  A connection
    whose family has no run template states no legs.
    """
    graph = ctx.graph
    grid = _grid_of(graph)
    legs: dict[EdgeKey, tuple[Leg, ...]] = {}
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
        e = EdgeInput(
            key,
            path,
            End(a.section_id, a.side),
            End(b.section_id, b.side),
            _sign(facts.dx, facts.same_x),
            _sign(facts.dy, facts.same_y),
            _recorded_approach(graph, edge),
        )
        sequence = edge_legs(grid, e)
        if sequence is not None:
            legs[key] = sequence
    return invert_legs(legs)
