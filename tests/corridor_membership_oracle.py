"""Drawn corridor legs, read from a render's polylines and section boxes.

The independent side of the corridor membership census
(``test_corridor_membership.py``): it places every drawn axis-aligned run of
an inter-section route on the section grid from the drawn boxes alone, and
names the strip it lies in by the boxes it sees on each side in that band.
It imports nothing from :mod:`nf_metro.layout.corridor_membership`;
packed cell-mates are ordered here from the drawn boxes, not from the
layout's packed visual order.

A position on one grid axis is ``("gap", g)`` between indices ``g - 1`` and
``g``, ``("band", i)`` inside an index no box stands on at that point,
``("bandset", i, j)`` somewhere in indices ``i..j`` no single box tells
apart, or ``("pgap", col, row, k)`` between packed mates ``k - 1`` and ``k``
of one cell (lateral x only).  Indices no section stands on are compressed
away.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

TOL = 0.5
"""Two coordinates closer than this are one: an axis-aligned segment's ends,
a run's end against a box edge."""

LANE_PITCH = 12.0
"""Two parallel drawn runs closer than this laterally, overlapping along,
are lanes of one drawn bundle.  The widest lane step the corpus draws is
the default offset step (6 px) times the radius ratio cap of 2, so lanes of
one bundle never stand further apart than this, while the clearance between
two bundles of one strip is at least a corner radius."""

_OTHER = {"x": "y", "y": "x"}

Position = tuple[Any, ...]
Box = dict[str, Any]


@dataclass(frozen=True)
class DrawnLeg:
    """One drawn run's stretch over consecutive bands with one facing pair.

    ``kind`` is ``"corridor"`` (``key`` holds ``(axis, low, high, travel)``,
    travel ``+1`` toward higher coordinates), ``"beside"`` (``beside`` names
    the box of its own band it runs level with), ``"crossing"`` (a run inside
    a gap crossing, passing no band), ``"diagonal"``, or an unnamed kind
    (``"inside"``, ``"ambiguous"``, ``"unresolved"``): a run the grid cannot
    place.  ``run`` is the drawn run: lateral coordinate and along extent.
    """

    kind: str
    span: tuple[int, int] = (0, 0)
    key: tuple[Any, ...] | None = None
    beside: str | None = None
    run: tuple[str, float, float, float] | None = None


@dataclass(frozen=True)
class DrawnMap:
    """What the oracle reads: each section's grid cell and drawn box, the
    packs, each port's section and side, and each inter-section route."""

    sections: Mapping[str, Mapping[str, Any]]
    packs: Sequence[tuple[tuple[int, int], tuple[str, ...]]]
    ports: Mapping[str, tuple[str, str]]
    routes: Sequence[tuple[tuple[str, str, str], Sequence[tuple[float, float]]]]


def drawn_map(graph: Any, plan: Any) -> DrawnMap:
    """The :class:`DrawnMap` of laid-out *graph* and its render *plan*."""
    sections = {
        s.id: {
            "dir": s.direction,
            "col": s.grid_col,
            "row": s.grid_row,
            "cs": s.grid_col_span,
            "rs": s.grid_row_span,
            "box": (s.bbox_x, s.bbox_y, s.bbox_w, s.bbox_h),
            "drawn": bool(
                s.bbox_w > 0 and s.bbox_h > 0 and (s.draws_box or s.station_ids)
            ),
        }
        for s in plan.graph.sections.values()
    }
    return DrawnMap(
        sections,
        tuple((tuple(k), tuple(v)) for k, v in graph.cell_packs.items()),
        {pid: (p.section_id, p.side.value) for pid, p in graph.ports.items()},
        tuple(
            ((r.edge.source, r.edge.target, r.line_id), tuple(map(tuple, pl)))
            for r, pl in zip(plan.routes, plan.route_polylines)
            if r.is_inter_section
        ),
    )


class Grid:
    """The drawn boxes on the compressed section grid."""

    def __init__(self, dm: DrawnMap) -> None:
        self.box: dict[str, Box] = {}
        cells: dict[str, dict[str, tuple[int, int]]] = {}
        used: dict[str, set[int]] = {"col": set(), "row": set()}
        for sid, s in dm.sections.items():
            if s["col"] < 0:
                continue
            cols = (s["col"], s["col"] + max(1, s["cs"]) - 1)
            rows = (s["row"], s["row"] + max(1, s["rs"]) - 1)
            used["col"].update(range(cols[0], cols[1] + 1))
            used["row"].update(range(rows[0], rows[1] + 1))
            cells[sid] = {"col": cols, "row": rows}
            if not s["drawn"]:
                continue
            x, y, w, h = s["box"]
            self.box[sid] = {
                "x": (x, x + w),
                "y": (y, y + h),
                "col": cols,
                "row": rows,
                "dir": s["dir"],
            }
        remap = {k: {o: n for n, o in enumerate(sorted(v))} for k, v in used.items()}
        for b in (*self.box.values(), *cells.values()):
            b["col"] = (remap["col"][b["col"][0]], remap["col"][b["col"][1]])
            b["row"] = (remap["row"][b["row"][0]], remap["row"][b["row"][1]])
        # Every section's cell, drawn or not: an undrawn section is no
        # occupant, but a route end at its port stands at its cell.
        self.cell: dict[str, dict[str, tuple[int, int]]] = cells
        self.rank: dict[str, tuple[int, int, int, int]] = {}
        for (c, r), members in dm.packs:
            mates = sorted(
                (m for m in members if m in self.box), key=lambda m: self.box[m]["x"][0]
            )
            for i, m in enumerate(mates):
                self.rank[m] = (remap["col"][c], remap["row"][r], i, len(mates))
        self.ncols = len(remap["col"])
        self.nrows = len(remap["row"])

    def idx(self, sid: str, axis: str) -> tuple[int, int]:
        """*sid*'s lateral grid span for a run of *axis*."""
        return self.box[sid]["col" if axis == "x" else "row"]

    def along_idx(self, sid: str, axis: str) -> tuple[int, int]:
        return self.box[sid]["row" if axis == "x" else "col"]

    def count(self, axis: str) -> int:
        return self.ncols if axis == "x" else self.nrows

    def lateral_position(
        self,
        axis: str,
        c: float,
        lo: float,
        hi: float,
        hull: tuple[int, int],
        came_from: float | None = None,
        point: bool = False,
    ) -> Position:
        """Grid position of a run of *axis* at lateral coordinate *c* over the
        along range ``[lo, hi]``; *came_from* is the far end of the approach
        joining the run to its target port, for the run that turns into that
        approach.  *point* places a drawn point, which
        stands where the boxes of each index put it."""
        left = right = None
        touched = None
        for sid, b in self.box.items():
            a0, a1 = b[_OTHER[axis]]
            c0, c1 = b[axis]
            if a1 <= lo + TOL or a0 >= hi - TOL:
                if (abs(a1 - lo) <= TOL or abs(a0 - hi) <= TOL) and c0 < c < c1:
                    touched = sid
                continue
            if c1 <= c + TOL:
                if left is None or c1 > self.box[left][axis][1]:
                    left = sid
            elif c0 >= c - TOL:
                if right is None or c0 < self.box[right][axis][0]:
                    right = sid
            else:
                return ("inside", sid)
        if touched is not None:
            # A run ending on a box's edge, level with it, is in that box's
            # own band (a route end at a port the box draws).
            span = self.idx(touched, axis)
            return ("band", span[0]) if span[0] == span[1] else ("bandset", *span)
        if axis == "x":
            between = self._between_mates(c, left, right)
            if between is not None:
                return between
        g_lo = self.idx(left, axis)[1] + 1 if left else 0
        g_hi = self.idx(right, axis)[0] if right else self.count(axis)
        if g_lo == g_hi:
            return ("gap", g_hi)
        if g_lo > g_hi:
            return ("band", g_hi) if g_lo == g_hi + 1 else ("ambiguous", g_lo, g_hi)
        if point:
            return self._by_extents(axis, c, g_lo, g_hi, hull)
        # The indices between the flanking boxes hold no box along this run:
        # one free strip, and the record names no position inside a strip.
        # The run turning into an approach stands at the end of the strip
        # the approach leaves by, unless a lead turns into it too; any other
        # run at the gap beside the flank it is drawn nearer, so a lead that
        # runs level through free cells passes them as corridor legs up to
        # that gap.
        if left is not None and right is not None:
            if came_from is not None and abs(came_from - c) > TOL:
                return ("gap", g_hi if came_from > c else g_lo)
            low_gap = c - self.box[left][axis][1]
            high_gap = self.box[right][axis][0] - c
            return ("gap", g_lo if low_gap <= high_gap else g_hi)
        if left is not None or right is not None:
            return ("gap", g_lo if left is not None else g_hi)
        return self._by_extents(axis, c, g_lo, g_hi, hull)

    def _by_extents(
        self, axis: str, c: float, g_lo: int, g_hi: int, hull: tuple[int, int]
    ) -> Position:
        """Position of lateral coordinate *c* among indices ``g_lo..g_hi - 1``
        that hold no box beside it: by the extents of the boxes standing on
        each index alone elsewhere along the axis.  A box spanning several
        indices says nothing about where one of them lies."""
        cands = [
            i
            for i in range(g_lo, g_hi)
            if (ext := self.index_extent(axis, i, single_only=True))
            and min(e[0] for e in ext) + TOL < c < max(e[1] for e in ext) - TOL
        ]
        if len(cands) > 1:
            inhull = [i for i in cands if hull[0] <= i <= hull[1]]
            cands = inhull if len(inhull) == 1 else cands
        if len(cands) == 1:
            return ("band", cands[0])
        if cands:
            return ("ambiguous", tuple(cands))
        # Past index i where every box whose span ends on it ends before c:
        # a box spanning several indices places the far edge of its last.
        g = g_lo
        for i in range(g_lo, g_hi):
            ends = [
                b[axis][1] for s, b in self.box.items() if self.idx(s, axis)[1] == i
            ]
            if ends and max(ends) <= c + TOL:
                g = i + 1
        return ("gap", g)

    def _between_mates(
        self, c: float, left: str | None, right: str | None
    ) -> Position | None:
        """``("pgap", col, row, k)`` for a vertical run at *c* standing
        between packed mates ``k - 1`` and ``k`` of the cell a flank belongs
        to.  Mates stand side by side across their whole cell, so a run
        beside one passes between it and its neighbour even where that
        neighbour's box is too short to flank the run."""
        for flank, step in ((left, 1), (right, -1)):
            if flank is None or flank not in self.rank:
                continue
            col, row, k, _ = self.rank[flank]
            mate = next(
                (m for m, r in self.rank.items() if r[:3] == (col, row, k + step)),
                None,
            )
            if mate is None:
                continue
            beyond = (
                self.box[mate]["x"][0] >= c if step > 0 else self.box[mate]["x"][1] <= c
            )
            other = right if step > 0 else left
            if beyond and other in (None, mate):
                return ("pgap", col, row, max(k, k + step))
        return None

    def has_single(self, axis: str, i: int) -> bool:
        return any(self.idx(s, axis) == (i, i) for s in self.box)

    def index_extent(
        self, axis: str, i: int, single_only: bool | None = None
    ) -> list[tuple[float, float]]:
        """Lateral extents of the boxes standing on index *i*: those on it
        alone, else (or with *single_only* False) every box covering it."""
        on = [s for s in self.box if self.idx(s, axis)[0] <= i <= self.idx(s, axis)[1]]
        single = [self.box[s][axis] for s in on if self.idx(s, axis) == (i, i)]
        if single_only is True:
            return single
        if single_only is False:
            return [self.box[s][axis] for s in on]
        return single or [self.box[s][axis] for s in on]

    def jog_bands(self, axis: str, gap: int, a0: float, a1: float) -> list[int]:
        """The bands a run of *axis* from *a0* to *a1* passes although both
        its ends stand in *gap*: each band beside the gap holding a box the
        run's extent reaches along, in travel order.  Boxes of neighbouring
        bands that overlap leave no free gap between them, so a run joining
        two runs of that gap lies beside the boxes of both."""
        lo, hi = sorted((a0, a1))
        other = _OTHER[axis]
        passed = [
            band
            for band in (gap - 1, gap)
            if any(
                self.box[s][other][0] < hi - TOL and self.box[s][other][1] > lo + TOL
                for s in self.occupants(axis, band)
            )
        ]
        return passed if a1 > a0 else passed[::-1]

    def occupants(self, axis: str, band: int) -> list[str]:
        return [
            s
            for s in self.box
            if self.along_idx(s, axis)[0] <= band <= self.along_idx(s, axis)[1]
        ]

    def facing(
        self, axis: str, pos: Position, band: int, coord: float
    ) -> tuple[str, Any, Any]:
        """``("corridor", low, high)`` or ``("beside", sid, None)`` for a run
        of *axis* at lateral *pos* (drawn at *coord*) in along band *band*."""
        occ = self.occupants(axis, band)
        if pos[0] == "bandset":
            pos = ("band", pos[1])
        if pos[0] == "pgap":
            _, c, r, k = pos
            if axis == "x" and band == r:
                mates = sorted(
                    (m for m in occ if self.rank.get(m, (None, None))[:2] == (c, r)),
                    key=lambda m: self.rank[m][2],
                )
                return ("corridor", (mates[k - 1],), (mates[k],))
            pos = ("band", c)
        lat_lo = lambda s: self.idx(s, axis)[0]  # noqa: E731
        lat_hi = lambda s: self.idx(s, axis)[1]  # noqa: E731
        if pos[0] == "gap":
            g = pos[1]
            across = [s for s in occ if lat_lo(s) < g <= lat_hi(s)]
            if across:
                return ("beside", across[0], None)
            lows = [s for s in occ if lat_hi(s) < g]
            highs = [s for s in occ if lat_lo(s) >= g]
            return (
                "corridor",
                self._bound(axis, lows, True),
                self._bound(axis, highs, False),
            )
        i = pos[1]
        inside = [s for s in occ if lat_lo(s) <= i <= lat_hi(s)]
        shadow = [
            s
            for s in inside
            if self.box[s][axis][0] - TOL < coord < self.box[s][axis][1] + TOL
        ]
        if shadow:
            return ("beside", shadow[0], None)
        if inside:
            # Beside the boxes standing on index i in this band: the run sits
            # among them by its drawn coordinate.
            lo_in = [s for s in inside if self.box[s][axis][1] <= coord]
            hi_in = [s for s in inside if self.box[s][axis][0] >= coord]
            lows = lo_in or [s for s in occ if lat_hi(s) < i]
            highs = hi_in or [s for s in occ if lat_lo(s) > i]
            return (
                "corridor",
                self._near(axis, lows, True),
                self._near(axis, highs, False),
            )
        lows = [s for s in occ if lat_hi(s) < i]
        highs = [s for s in occ if lat_lo(s) > i]
        return (
            "corridor",
            self._bound(axis, lows, True),
            self._bound(axis, highs, False),
        )

    def _cell(self, sid: str) -> tuple[str, ...]:
        """The whole pack *sid* stands in, in rank order, faced across."""
        if sid not in self.rank:
            return (sid,)
        c, r, _, _ = self.rank[sid]
        return tuple(
            sorted(
                (m for m in self.rank if self.rank[m][:2] == (c, r)),
                key=lambda m: self.rank[m][2],
            )
        )

    def _near(self, axis: str, cands: list[str], last: bool) -> tuple[str, ...]:
        if not cands:
            return ()
        if last:
            pick = max(cands, key=lambda s: self.box[s][axis][1])
        else:
            pick = min(cands, key=lambda s: self.box[s][axis][0])
        return self._cell(pick) if axis == "y" else (pick,)

    def _bound(self, axis: str, cands: list[str], last: bool) -> tuple[str, ...]:
        if not cands:
            return ()
        reach = lambda s: self.idx(s, axis)[1] if last else -self.idx(s, axis)[0]  # noqa: E731
        best = max(reach(s) for s in cands)
        cell = sorted(
            (s for s in cands if reach(s) == best),
            key=lambda s: self.rank.get(s, (0, 0, 0, 1))[2],
        )
        if axis == "x":
            return (cell[-1] if last else cell[0],)
        return tuple(cell)


def _bands_between(p0: Position, p1: Position) -> list[int]:
    """Along-axis indices a move from *p0* to *p1* passes, in travel order;
    a band set stands at its index nearest the move's other end."""

    def resolve(p: Position, other: Position) -> Position:
        if p[0] != "bandset":
            return p
        o = other[1] if other[0] != "bandset" else (other[1] + other[2]) / 2
        if other[0] == "gap":
            o -= 0.5
        return ("band", p[2] if o > p[2] else p[1])

    def at(p: Position) -> float:
        return p[1] - 0.5 if p[0] == "gap" else p[1]

    a, b = at(resolve(p0, p1)), at(resolve(p1, p0))
    if a == b:
        return [] if p0[0] == "gap" else [int(a)]
    step = 1 if b > a else -1
    i = math.ceil(a) if step > 0 else math.floor(a)
    out = []
    while (i <= b) if step > 0 else (i >= b):
        out.append(int(i))
        i += step
    return out


def _runs_of(poly: Sequence[tuple[float, float]]) -> list[tuple[Any, ...]]:
    """``(axis, lateral, a0, a1)`` per maximal axis-aligned run, travel
    preserved; ``("d", p0, p1)`` per diagonal."""
    out: list[tuple[Any, ...]] = []
    for (x0, y0), (x1, y1) in zip(poly, poly[1:]):
        if abs(x0 - x1) <= TOL and abs(y0 - y1) <= TOL:
            continue
        if abs(x0 - x1) <= TOL:
            seg: tuple[Any, ...] = ("x", x0, y0, y1)
        elif abs(y0 - y1) <= TOL:
            seg = ("y", y0, x0, x1)
        else:
            out.append(("d", (x0, y0), (x1, y1)))
            continue
        if (
            out
            and out[-1][0] == seg[0]
            and abs(out[-1][1] - seg[1]) <= TOL
            and (out[-1][3] - out[-1][2]) * (seg[3] - seg[2]) > 0
        ):
            out[-1] = (seg[0], out[-1][1], out[-1][2], seg[3])
        else:
            out.append(seg)
    return out


def _on_edge(grid: Grid, port: tuple[str, str], pt: tuple[float, float]) -> bool:
    """Whether drawn point *pt* lies on *port*'s side of its section's box."""
    sec, side = port
    if sec not in grid.box:
        return False
    b = grid.box[sec]
    along, across = ("x", "y") if side in ("left", "right") else ("y", "x")
    edge = b[along][0] if side in ("left", "top") else b[along][1]
    lo, hi = b[across]
    p_along, p_across = (pt[0], pt[1]) if along == "x" else (pt[1], pt[0])
    return abs(p_along - edge) <= TOL and lo - TOL <= p_across <= hi + TOL


def _port_of(
    dm: DrawnMap, grid: Grid, node: str, pt: tuple[float, float]
) -> tuple[str, str] | None:
    """The ``(section, side)`` of the port a route end at *node* (drawn at
    *pt*) is: the port itself, the exit port a fork junction hangs off, or
    the entry port of a merge junction drawn on that port's box edge.
    ``None`` for any other end, which stands where it is drawn."""
    if node in dm.ports:
        return dm.ports[node]
    fork, merge = "__junction_", "__merge_"
    if node.startswith(fork) and node[len(fork) :] in dm.ports:
        return dm.ports[node[len(fork) :]]
    if node.startswith(merge):
        entry = node[len(merge) :].rsplit("__", 1)[0]
        if entry in dm.ports and _on_edge(grid, dm.ports[entry], pt):
            return dm.ports[entry]
    return None


def _normal(side: str) -> str:
    """The axis of a run leaving a port of *side* along its normal."""
    return "y" if side in ("left", "right") else "x"


def _through_box(
    grid: Grid, sid: str, axis: str, c: float, a0: float, a1: float
) -> bool:
    """Whether a run of *axis* at *c* from *a0* to *a1* crosses *sid*'s
    drawn box interior."""
    box = grid.box.get(sid)
    if box is None:
        return False
    lo, hi = sorted((a0, a1))
    (l0, l1), (b0, b1) = box[axis], box[_OTHER[axis]]
    return l0 + TOL < c < l1 - TOL and lo < b1 - TOL and hi > b0 + TOL


def _port_lateral(grid: Grid, port: tuple[str, str], axis: str) -> Position | None:
    """Lateral position of a run leaving *port* along its normal: the port
    section's own band (packed mates side by side excepted)."""
    sec, side = port
    if sec not in grid.cell or axis != _normal(side):
        return None
    span = grid.cell[sec]["row" if axis == "y" else "col"]
    if axis == "x" and sec in grid.rank and grid.rank[sec][3] > 1:
        return None
    return ("band", span[0]) if span[0] == span[1] else ("bandset", span[0], span[1])


def _port_along(grid: Grid, port: tuple[str, str], axis: str) -> Position:
    """Along position, for a run of *axis*, of a route end at *port*."""
    sec, side = port
    if sec not in grid.cell:
        return ("unanchored",)
    b = grid.cell[sec]
    if axis == _normal(side):
        span = b["col"] if side in ("left", "right") else b["row"]
        if side in ("left", "right") and sec in grid.rank and grid.rank[sec][3] > 1:
            return ("band", span[0])
        return ("gap", span[1] + 1) if side in ("right", "bottom") else ("gap", span[0])
    span = b["row"] if axis == "x" else b["col"]
    return ("band", span[0]) if span[0] == span[1] else ("ambiguous_anchor", sec)


def _hull(
    grid: Grid, ends: Sequence[tuple[str, str] | None]
) -> dict[str, tuple[int, int]]:
    secs = [p[0] for p in ends if p is not None and p[0] in grid.cell]
    if not secs:
        return {"col": (0, 0), "row": (0, 0)}
    return {
        k: (
            min(grid.cell[s][k][0] for s in secs),
            max(grid.cell[s][k][1] for s in secs),
        )
        for k in ("col", "row")
    }


def _point_position(
    grid: Grid, axis: str, pt: tuple[float, float], hull: dict[str, tuple[int, int]]
) -> Position:
    """Along position, for a run of *axis*, of drawn point *pt*."""
    other = _OTHER[axis]
    lateral, along = (pt[1], pt[0]) if axis == "x" else (pt[0], pt[1])
    return grid.lateral_position(
        other,
        lateral,
        along - TOL,
        along + TOL,
        hull["row" if axis == "x" else "col"],
        point=True,
    )


@dataclass(frozen=True)
class DrawnRun:
    """One drawn axis-aligned run of a route (``axis`` ``"x"`` for a
    vertical run) or a diagonal (``axis`` ``"d"``, ``a0``/``a1`` unused),
    with the legs it passes.  ``lateral`` is its grid position across, ``p0``
    and ``p1`` the along positions of its start and end; ``None`` where the
    grid cannot place them."""

    axis: str
    c: float
    a0: float
    a1: float
    lateral: Position | None
    p0: Position | None
    p1: Position | None
    legs: tuple[DrawnLeg, ...]


def edge_runs(
    grid: Grid,
    poly: Sequence[tuple[float, float]],
    src: tuple[str, str] | None,
    tgt: tuple[str, str] | None,
    trunks: Sequence[Sequence[tuple[float, float]]] = (),
) -> list[DrawnRun]:
    """The drawn runs of one route polyline whose ends are at ports *src* and
    *tgt* (``None`` for an end standing where it is drawn).  *trunks* are the
    other routes its line draws to its target: a last run that ends, off its
    port, on a run of one of them in line with it is one run with that, so
    it stands where the whole does."""
    rs = _runs_of(poly)
    hull = _hull(grid, (src, tgt))
    lat: list[Position | None] = []
    for i, r in enumerate(rs):
        if r[0] == "d":
            lat.append(None)
            continue
        axis, c, a0, a1 = r
        if i == len(rs) - 1 and tgt is None:
            for on in (run for trunk in trunks for run in _runs_of(trunk)):
                if (
                    on[0] == axis
                    and abs(on[1] - c) <= TOL
                    and min(on[2:]) - TOL <= a1 <= max(on[2:]) + TOL
                ):
                    a0, a1 = min(a0, a1, *on[2:]), max(a0, a1, *on[2:])
                    break
        port = tgt if i == len(rs) - 1 and tgt is not None else src if i == 0 else None
        pos = _port_lateral(grid, port, axis) if port is not None else None
        if port is not None and _through_box(grid, port[0], axis, c, a0, a1):
            pos = ("inside", port[0])
        h = hull["col"] if axis == "x" else hull["row"]
        came = None
        if 1 < i == len(rs) - 2 and tgt is not None and rs[-1][0] not in ("d", axis):
            came = rs[-1][3]
        lat.append(
            pos or grid.lateral_position(axis, c, min(a0, a1), max(a0, a1), h, came)
        )

    def along(i: int, at_start: bool) -> Position:
        axis = rs[i][0]
        nb = i - 1 if at_start else i + 1
        if 0 <= nb < len(rs):
            if rs[nb][0] == "d":
                return _point_position(
                    grid, axis, rs[nb][2] if at_start else rs[nb][1], hull
                )
            if rs[nb][0] != axis:
                pos = lat[nb]
                assert pos is not None
                return pos
            return ("same_axis",)
        end = src if at_start else tgt
        if end is None:
            return _point_position(grid, axis, poly[0] if at_start else poly[-1], hull)
        return _port_along(grid, end, axis)

    out: list[DrawnRun] = []
    for i, r in enumerate(rs):
        if r[0] == "d":
            out.append(
                DrawnRun("d", 0.0, 0.0, 0.0, None, None, None, (DrawnLeg("diagonal"),))
            )
            continue
        axis, c, a0, a1 = r
        run = (axis, c, min(a0, a1), max(a0, a1))
        pos = lat[i]
        assert pos is not None
        if pos[0] in ("inside", "ambiguous"):
            out.append(
                DrawnRun(axis, c, a0, a1, pos, None, None, (DrawnLeg(pos[0], run=run),))
            )
            continue
        p0, p1 = along(i, True), along(i, False)
        placed = ("gap", "band", "pgap", "bandset")
        if p0[0] not in placed or p1[0] not in placed:
            out.append(
                DrawnRun(
                    axis, c, a0, a1, pos, p0, p1, (DrawnLeg("unresolved", run=run),)
                )
            )
            continue
        bands = _bands_between(p0, p1)
        if not bands and p0 == p1 and p0[0] == "gap" and 0 < i < len(rs) - 1:
            bands = grid.jog_bands(axis, p0[1], a0, a1)
        if not bands:
            out.append(
                DrawnRun(axis, c, a0, a1, pos, p0, p1, (DrawnLeg("crossing", run=run),))
            )
            continue
        travel = 1 if a1 > a0 else -1
        legs: list[DrawnLeg] = []
        for band in bands:
            f = grid.facing(axis, pos, band, c)
            leg = (
                DrawnLeg("beside", (band, band), beside=f[1], run=run)
                if f[0] == "beside"
                else DrawnLeg(
                    "corridor", (band, band), (axis, f[1], f[2], travel), run=run
                )
            )
            prev = legs[-1] if legs else None
            if prev is not None and (prev.kind, prev.key, prev.beside) == (
                leg.kind,
                leg.key,
                leg.beside,
            ):
                legs[-1] = DrawnLeg(
                    prev.kind, (prev.span[0], band), prev.key, prev.beside, prev.run
                )
            else:
                legs.append(leg)
        out.append(DrawnRun(axis, c, a0, a1, pos, p0, p1, tuple(legs)))
    return out


def edge_legs(
    grid: Grid,
    poly: Sequence[tuple[float, float]],
    src: tuple[str, str] | None,
    tgt: tuple[str, str] | None,
    trunks: Sequence[Sequence[tuple[float, float]]] = (),
) -> list[DrawnLeg]:
    """The drawn legs of one route polyline whose ends are at ports *src* and
    *tgt* (``None`` for an end standing where it is drawn), beside the other
    routes *trunks* its line draws to its target."""
    return [leg for run in edge_runs(grid, poly, src, tgt, trunks) for leg in run.legs]


def drawn_legs(dm: DrawnMap) -> dict[tuple[str, str, str], list[DrawnLeg]]:
    """Every inter-section route's drawn legs, by edge key."""
    grid = Grid(dm)
    return {
        key: edge_legs(
            grid,
            poly,
            _port_of(dm, grid, key[0], poly[0]),
            _port_of(dm, grid, key[1], poly[-1]),
            [other for mate, other in dm.routes if mate != key and mate[1:] == key[1:]],
        )
        for key, poly in dm.routes
    }
