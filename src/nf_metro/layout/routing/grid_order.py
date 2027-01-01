"""Grid order: what the corridor choice reads where a coordinate crosses a gap.

A gap's width is not decided when the choice is made: the corridor stage
widens gaps after it
(:func:`~nf_metro.layout.envelope_settlement.widen_gaps_for_seats`), moving
whole bands.  So the choice never compares two coordinates placed from
different bands by their pixel distance.  Along an axis, band ``k`` is slot
``2k`` and the gap before it slot ``2k - 1``; each coordinate takes the slot of
where placement put it, and two coordinates compare by slot.  Only two
coordinates carried by one band compare in pixels, because every widening moves
them together.

Every coordinate a crossing test reads states where it was placed from
(:class:`Run`).  While :func:`deciding` is in force a crossing test without one
raises, so a forgotten statement fails loudly instead of reading a pixel.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import IntEnum
from typing import TYPE_CHECKING

from nf_metro.layout.constants import COORD_TOLERANCE_FINE
from nf_metro.layout.geometry import section_column_span, section_row_span
from nf_metro.parser.model import Section

if TYPE_CHECKING:
    from nf_metro.parser.model import MetroGraph, Station


class Order(IntEnum):
    """Where one coordinate lies from another along an axis."""

    BEFORE = -1
    SAME = 0
    AFTER = 1


class MissingProvenance(RuntimeError):
    """A crossing test ran inside the corridor choice without stating where
    its coordinates were placed from."""


@dataclass(frozen=True, slots=True)
class At:
    """The coordinate is *station*'s own."""

    station: Station


@dataclass(frozen=True, slots=True)
class Off:
    """The coordinate is offset from *station* (a corner, descent, riser or
    lane beside it) or from a section's box edge: it lies in that band while
    inside the band's boxes, else in the gap beside them."""

    station: Station | Section


@dataclass(frozen=True, slots=True)
class InGap:
    """The coordinate was placed in the gap before band *band*."""

    band: int


@dataclass(frozen=True, slots=True)
class InBand:
    """The coordinate was placed in band *band* (a channel crossing it)."""

    band: int


Placed = At | Off | InGap | InBand


@dataclass(frozen=True, slots=True)
class Run:
    """Where a straight run was placed from: *at* for its fixed coordinate,
    *start* and *end* for the two ends of its extent."""

    at: Placed
    start: Placed
    end: Placed


@dataclass(slots=True)
class _Scope:
    graph: MetroGraph
    memo: dict[tuple[object, ...], object] = field(default_factory=dict)


_SCOPE: ContextVar[_Scope | None] = ContextVar("grid_order_scope", default=None)


@contextmanager
def deciding(graph: MetroGraph) -> Iterator[None]:
    """The corridor choice runs: crossing tests must state provenance."""
    token = _SCOPE.set(_Scope(graph))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def choosing() -> bool:
    """Whether the corridor choice is running: a row gap then always holds
    its run, because placement widens it to (the 7rp-7a ruling)."""
    return _SCOPE.get() is not None


def is_deciding(graph: MetroGraph) -> bool:
    scope = _SCOPE.get()
    return scope is not None and scope.graph is graph


def require(graph: MetroGraph, run: Run | None, test: str) -> Run | None:
    """*run*, or raise when the choice is running and *run* is missing."""
    if run is None and is_deciding(graph):
        raise MissingProvenance(f"{test} called by the corridor choice without a Run")
    return run


def _memo(graph: MetroGraph, key: tuple[object, ...], make):  # noqa: ANN001, ANN202
    scope = _SCOPE.get()
    if scope is None or scope.graph is not graph:
        return make()
    if key not in scope.memo:
        scope.memo[key] = make()
    return scope.memo[key]


def span(section: Section, axis: str) -> tuple[int, int]:
    return (section_row_span if axis == "y" else section_column_span)(section)


def _lo(section: Section, axis: str) -> float:
    return section.bbox_y if axis == "y" else section.bbox_x


def _hi(section: Section, axis: str) -> float:
    return _lo(section, axis) + (section.bbox_h if axis == "y" else section.bbox_w)


def coord(station: Station, axis: str) -> float:
    return station.y if axis == "y" else station.x


def _band_edges(graph: MetroGraph, axis: str) -> dict[int, tuple[float, float]]:
    """Per band, the near edge of the boxes starting in it and the far edge of
    the boxes ending in it (every row or column): the band's extent."""

    def make() -> dict[int, tuple[float, float]]:
        near: dict[int, float] = {}
        far: dict[int, float] = {}
        for section in graph.sections.values():
            if section.bbox_w <= 0 or section.bbox_h <= 0:
                continue
            a, b = span(section, axis)
            near[a] = min(near.get(a, _lo(section, axis)), _lo(section, axis))
            far[b] = max(far.get(b, _hi(section, axis)), _hi(section, axis))
        return {
            k: (near.get(k, far.get(k, 0.0)), far.get(k, near.get(k, 0.0)))
            for k in set(near) | set(far)
        }

    return _memo(graph, ("edges", axis), make)


def _slot_in(graph: MetroGraph, axis: str, section: Section, v: float) -> int:
    """The slot of *v*, a coordinate carried by *section*'s bands: a band of
    its span while inside that band's boxes, else the gap beside them.  Every
    compare here is between coordinates carried by one band."""
    edges = _band_edges(graph, axis)
    c0, c1 = span(section, axis)
    if v < edges.get(c0, (v, v))[0] - COORD_TOLERANCE_FINE:
        return 2 * c0 - 1
    if v > edges.get(c1, (v, v))[1] + COORD_TOLERANCE_FINE:
        return 2 * c1 + 1
    for k in range(c0, c1):
        if v <= edges.get(k, (v, v))[1] + COORD_TOLERANCE_FINE:
            return 2 * k
        if v < edges.get(k + 1, (v, v))[0] - COORD_TOLERANCE_FINE:
            return 2 * k + 1
    return 2 * c1


def carrier(graph: MetroGraph, station: Station, axis: str) -> Section | None:
    """The section whose move along *axis* carries *station*: its own, or for
    a junction the one placement derives it from
    (:func:`~nf_metro.layout.phases.junctions.junction_carrier`)."""
    if station.id in graph.junctions:
        from nf_metro.layout.phases.junctions import junction_carrier

        def make() -> str | None:
            return junction_carrier(graph, station.id, axis)

        sid = _memo(graph, ("carrier", station.id, axis), make)
        if sid is None:
            from nf_metro.layout.routing.common import resolve_section

            return resolve_section(graph, station)
        return graph.sections.get(sid)
    return graph.sections.get(station.section_id or "")


def key(graph: MetroGraph, axis: str, station: Station) -> tuple[int, int] | None:
    """*station*'s grid order along *axis*: its slot, then, inside a gap, 0
    when the band before the gap carries it and 1 when the band after does."""
    section = carrier(graph, station, axis)
    if section is None:
        return None
    s = _slot_in(graph, axis, section, coord(station, axis))
    return s, (1 if s % 2 and 2 * span(section, axis)[0] > s else 0)


def key_at(
    graph: MetroGraph, axis: str, station: Station, v: float
) -> tuple[int, int] | None:
    """:func:`key` of *station* standing at *v* along *axis*."""
    section = carrier(graph, station, axis)
    if section is None:
        return None
    s = _slot_in(graph, axis, section, v)
    return s, (1 if s % 2 and 2 * span(section, axis)[0] > s else 0)


def placed_key(
    graph: MetroGraph, axis: str, placed: Placed, v: float
) -> tuple[int, int] | None:
    """The grid order of coordinate *v* placed as *placed* states."""
    if isinstance(placed, InGap):
        return 2 * placed.band - 1, 0
    if isinstance(placed, InBand):
        return 2 * placed.band, 0
    if isinstance(placed, At):
        return key(graph, axis, placed.station)
    origin = placed.station
    section: Section | None
    if isinstance(origin, Section):
        section = origin
    elif origin.id in graph.junctions:
        return key(graph, axis, origin)
    else:
        section = carrier(graph, origin, axis)
    if section is None:
        return None
    s = _slot_in(graph, axis, section, v)
    return s, (1 if s % 2 and 2 * span(section, axis)[0] > s else 0)


def levelled(graph: MetroGraph, axis: str, a: Station, b: Station) -> bool:
    """Whether placement set *a* and *b*, carried by different bands, on one y:
    a fold's side exit it levelled with the side entry it feeds
    (:attr:`~nf_metro.parser.model.Port.levelled_with`).  A widening after the
    choice may part them; the choice still reads what placement decided."""
    if axis != "y":
        return False
    for exit_, entry in ((a, b), (b, a)):
        port = graph.ports.get(exit_.id)
        if port is not None and port.levelled_with == entry.id:
            return True
    return False


def order(
    graph: MetroGraph,
    axis: str,
    a: Station,
    b: Station,
    tol: float = COORD_TOLERANCE_FINE,
) -> Order:
    """Where *b* lies from *a* along *axis*: by grid order, or in pixels
    (within *tol*) when one band carries both."""
    if levelled(graph, axis, a, b):
        return Order.SAME
    ka, kb = key(graph, axis, a), key(graph, axis, b)
    if ka is not None and kb is not None and ka != kb:
        return Order.AFTER if kb > ka else Order.BEFORE
    d = coord(b, axis) - coord(a, axis)
    if abs(d) < tol:
        return Order.SAME
    return Order.AFTER if d > 0 else Order.BEFORE


def one_band(graph: MetroGraph, axis: str, a: Station, b: Station) -> bool:
    """Whether one band carries both *a* and *b* along *axis*, so their pixel
    distance is what every gap width leaves it."""
    if levelled(graph, axis, a, b):
        return True
    ka, kb = key(graph, axis, a), key(graph, axis, b)
    return ka is None or kb is None or ka == kb


def _meets_axis(
    graph: MetroGraph, section: Section, axis: str, placed: Placed, v: float
) -> bool | None:
    """Whether coordinate *v* (placed as *placed* states) lies in *section*'s
    span along *axis*: ``False`` outside it, ``True`` in a gap or band the
    section spans, ``None`` inside the section's one band when a station of
    that band carries *v* (pixels inside that band decide).  A channel placed
    in a gap or band (:class:`InGap`, :class:`InBand`) is carried by no band's
    boxes, so it meets every box of the band it lies in."""
    k = placed_key(graph, axis, placed, v)
    if k is None:
        return None
    c0, c1 = span(section, axis)
    if k[0] < 2 * c0 or k[0] > 2 * c1:
        return False
    if c0 == c1 and isinstance(placed, (At, Off)):
        return None
    return True


def _extent_axis(
    graph: MetroGraph,
    section: Section,
    axis: str,
    ka: tuple[int, int] | None,
    kb: tuple[int, int] | None,
) -> bool | None:
    """Whether an extent with ends of grid order *ka*, *kb* overlaps
    *section*'s span along *axis*: ``False`` when it ends before or starts
    after it, ``True`` when it passes through it, else ``None`` (pixels)."""
    if ka is None or kb is None:
        return None
    lo, hi = min(ka, kb), max(ka, kb)
    c0, c1 = span(section, axis)
    if hi[0] < 2 * c0 or lo[0] > 2 * c1:
        return False
    if lo[0] < 2 * c0 and hi[0] > 2 * c1:
        return True
    return None


def run_meets(
    graph: MetroGraph,
    section: Section,
    fixed_axis: str,
    run: Run,
    v: float,
    e0: float,
    e1: float,
) -> tuple[bool | None, bool | None]:
    """How *run* (fixed coordinate *v* along *fixed_axis*, extent ``e0..e1``
    along the other axis) stands against *section* by grid order, per axis:
    ``(fixed, extent)``, each ``False`` (cannot meet), ``True`` (meets along
    that axis whatever the pixels) or ``None`` (pixels inside one band)."""
    other = "x" if fixed_axis == "y" else "y"
    fixed = _meets_axis(graph, section, fixed_axis, run.at, v)
    extent = _extent_axis(
        graph,
        section,
        other,
        placed_key(graph, other, run.start, e0),
        placed_key(graph, other, run.end, e1),
    )
    return fixed, extent


def past_far_edge(
    graph: MetroGraph, axis: str, placed: Placed, v: float, section: Section
) -> bool:
    """Whether *v* (placed as *placed* states) lies past *section*'s far edge
    along *axis*: by grid order, or in pixels when *v* is carried by the
    section's last band."""
    k = placed_key(graph, axis, placed, v)
    last = 2 * span(section, axis)[1]
    if k is not None and k[0] != last:
        return k[0] > last
    return v >= _hi(section, axis) - COORD_TOLERANCE_FINE


def inter_row_channel_placed(graph: MetroGraph, src: Station, tgt: Station) -> Placed:
    """Where :func:`~nf_metro.layout.routing.common.inter_row_channel_y`
    places its channel: the gap between two adjacent rows, else the occupied
    row strictly between them nearest their middle, else beside the target."""
    from nf_metro.layout.routing.common import resolve_section

    a, b = resolve_section(graph, src), resolve_section(graph, tgt)
    if a is None or b is None or a.grid_row == b.grid_row:
        return Off(tgt)
    lo, hi = sorted((a.grid_row, b.grid_row))
    if hi - lo == 1:
        return InGap(hi)
    rows = sorted(
        {
            k
            for section in graph.sections.values()
            if section.bbox_w > 0 and section.bbox_h > 0
            for k in range(span(section, "y")[0], span(section, "y")[1] + 1)
            if lo < k < hi
        },
        key=lambda k: (abs(2 * k - lo - hi), k),
    )
    return InBand(rows[0]) if rows else InGap(hi)


def placed_order(
    graph: MetroGraph, axis: str, placed: Placed, v: float, station: Station
) -> Order:
    """Where *station* lies from coordinate *v* (placed as *placed* states)
    along *axis*: by grid order, or in pixels when one band carries both."""
    kv, ks = placed_key(graph, axis, placed, v), key(graph, axis, station)
    if kv is not None and ks is not None and kv != ks:
        return Order.AFTER if ks > kv else Order.BEFORE
    d = coord(station, axis) - v
    if d == 0:
        return Order.SAME
    return Order.AFTER if d > 0 else Order.BEFORE


def reaches(
    graph: MetroGraph,
    axis: str,
    placed: Placed,
    v: float,
    station: Station,
    sign: float,
    need: float,
) -> bool:
    """Whether *v* (placed as *placed* states) lies at least *need* past
    *station* along *sign*: by grid order when a gap lies between them (the
    gap is widened to hold the run), else in pixels."""
    kv, ks = placed_key(graph, axis, placed, v), key(graph, axis, station)
    if kv is not None and ks is not None and kv != ks:
        return (kv > ks) if sign > 0 else (kv < ks)
    return (v - coord(station, axis)) * sign >= need
