"""The geometry rules every hand edit obeys, and the routing that keeps them.

Free edit lets a user put things where the layout engine would not, but the
result must still read as a metro map.  Every route an edit touches is built
by the connectors below and then passed through :func:`enforce`:

1. Map angles: each segment is horizontal, vertical, at 45 degrees, or an
   S-transition between parallel runs that crosses no more than the map's
   transition run (the engine's own diagonal style).
2. No doubling back: no zero-length segments, spikes, or climbs that reverse.
3. Minimal disturbance: a moved end reshapes the route only up to the nearest
   point it can attach to, never its far end.
4. Bundles stay bundles: lanes moved together are rebuilt as parallel offsets
   of one path, so they keep their order and spacing on diagonals too.
5. Fans stay symmetric: a route an edit reshaped leaves (or joins) a shared
   node with its transition at the same distance from it as its siblings'.

Which nodes anchor a route and which ride along with it, section carrying,
grid snapping and box containment are applied by :mod:`nf_metro.edits.apply`
and the editor; :func:`crossed_stations` reports the rule no edit should
break silently, a line drawn through a station it does not serve.
"""

from __future__ import annotations

import contextlib
import contextvars
import math
from collections.abc import Iterator, Sequence

from nf_metro.edits.model import Point
from nf_metro.layout.constants import DIAGONAL_RUN
from nf_metro.layout.geometry import point_to_polyline_distance

# The map's transition run: an S-curve between two parallel runs crosses
# this far along them, whatever its rise, which is how the engine draws them.
_transition_run: contextvars.ContextVar[float] = contextvars.ContextVar(
    "transition_run", default=DIAGONAL_RUN
)
# The furthest an S-curve steps across, as (across x, across y), on the
# route being reshaped.  Inside a section the engine draws S-curves of any
# step; between sections it draws a step of more than one row (or column)
# as a riser, a run straight across with a turn at each end, so a route
# between sections takes that limit.
_NO_LIMIT = (math.inf, math.inf)
_max_rise: contextvars.ContextVar[tuple[float, float]] = contextvars.ContextVar(
    "max_rise", default=_NO_LIMIT
)
_between_sections_rise: contextvars.ContextVar[tuple[float, float]] = (
    contextvars.ContextVar("between_sections_rise", default=_NO_LIMIT)
)
# The axis a connector built inside steps across: 1 (y) in the plain frame,
# 0 (x) where a vertical run is built in a swapped frame.
_step_axis: contextvars.ContextVar[int] = contextvars.ContextVar("step_axis", default=1)


@contextlib.contextmanager
def map_style(
    transition_run: float, between_sections_rise: tuple[float, float] = _NO_LIMIT
) -> Iterator[None]:
    """Use the map's transition run and riser thresholds for connectors inside."""
    tokens = (
        _transition_run.set(transition_run),
        _between_sections_rise.set(between_sections_rise),
    )
    try:
        yield
    finally:
        _transition_run.reset(tokens[0])
        _between_sections_rise.reset(tokens[1])


@contextlib.contextmanager
def route_style(between_sections: bool) -> Iterator[None]:
    """Build connectors inside for a route within or between sections."""
    limit = _between_sections_rise.get() if between_sections else _NO_LIMIT
    token = _max_rise.set(limit)
    try:
        yield
    finally:
        _max_rise.reset(token)


@contextlib.contextmanager
def _swapped_frame(swapped: bool) -> Iterator[None]:
    token = _step_axis.set(0 if swapped else 1)
    try:
        yield
    finally:
        _step_axis.reset(token)


def _rise_limit(axis: int) -> float:
    return _max_rise.get()[axis] + _AXIS_EPS


# A segment whose end points differ by less than this along one axis runs
# along the other axis.
_AXIS_EPS = 0.01

# Straight run (px) a turn keeps on each side, so its corner has room to round.
MIN_TURN_ROOM = 12.0
_MIN_JOG_RUN = MIN_TURN_ROOM

# Distance (px) from a station centre within which a passing line is drawn
# through its marker.
_STATION_CLEARANCE = 6.0


def moved_endpoint(
    points: Sequence[Point], at_start: bool, dx: float, dy: float
) -> list[Point]:
    """Return *points* with one end translated by (dx, dy), kept octilinear.

    Along its own axis the end segment just stretches.  Across it, the vertex
    before the end slides along the segment before it, so both segments keep
    their angles; failing that, the end segment becomes an octilinear
    connector (see :func:`_jogged`).
    """
    pts = list(reversed(points)) if at_start else list(points)
    end, inner = pts[-1], pts[-2]
    vertical = abs(end[0] - inner[0]) < _AXIS_EPS
    horizontal = abs(end[1] - inner[1]) < _AXIS_EPS
    moved = (end[0] + dx, end[1] + dy)
    if horizontal or vertical:
        swap = vertical and not horizontal

        def flip(p: Point) -> Point:
            return (p[1], p[0]) if swap else p

        framed = [flip(p) for p in pts[:-1]]
        with _swapped_frame(swap):
            rerouted = _simple_reroute(framed, flip(moved))
            joined = rerouted or _moved_horizontal_end(framed, flip(moved))
        result = [flip(p) for p in joined]
    else:
        result = [*pts[:-1], moved]
    return list(reversed(result)) if at_start else result


def _simple_reroute(head: list[Point], moved: Point) -> list[Point] | None:
    """Redraw a short route between its fixed far end and *moved* afresh.

    A route that is one diagonal between horizontal end runs is just a
    connector between its ends, so a moved end gets a new straight run or
    centred S-curve rather than a patched one.  Any other shape (a riser, a
    corridor) keeps its far end untouched and is patched at the moved end.
    """
    if len(head) != 3:
        return None
    fixed, a, b = head
    diagonal = abs(a[0] - b[0]) >= _AXIS_EPS and abs(a[1] - b[1]) >= _AXIS_EPS
    if abs(fixed[1] - a[1]) >= _AXIS_EPS or not diagonal:
        return None
    if abs(moved[1] - fixed[1]) < _AXIS_EPS:
        return [fixed, moved]
    return _jogged(fixed, moved, keep_start=a[0])


def _moved_horizontal_end(head: list[Point], moved: Point) -> list[Point]:
    """Reattach a horizontal end segment from ``head[-1]`` to *moved*.

    When the segment before it would have to reverse to reach the moved end
    (the end has moved past where that climb or drop began), the climb and
    its corner are dropped and the end attaches further along the route, so
    the line never loops back on itself.
    """
    inner = head[-1]
    rise = moved[1] - inner[1]
    if abs(rise) < _AXIS_EPS:
        return [*head, moved]
    if len(head) >= 2:
        before = head[-2]
        ux, uy = inner[0] - before[0], inner[1] - before[1]
        if abs(uy) >= _AXIS_EPS:
            t = rise / uy
            slid = (inner[0] + t * ux, moved[1])
            run_ok = (moved[0] - slid[0]) * (moved[0] - inner[0]) > 0
            if t > -1 + _AXIS_EPS and run_ok:
                short = abs((1 + t) * uy) < 2 * MIN_TURN_ROOM
                if short and _levels_onto_run(head, moved):
                    return _moved_horizontal_end(head[:-2], moved)
                return [*head[:-1], slid, moved]
            if t <= -1 + _AXIS_EPS and len(head) >= 3:
                return _moved_horizontal_end(head[:-2], moved)
    jog = _jogged(inner, moved)
    return [*head, *jog[1:]] if jog is not None else [*head, moved]


def _levels_onto_run(head: list[Point], moved: Point) -> bool:
    """Whether *head*'s last climb can be dropped for *moved* to join the run
    before it.

    ``head`` must end ``riser, run, climb`` with the riser left a turn's room
    either side once shortened, and *moved* on the run's side of its start.
    """
    if len(head) < 4:
        return False
    top, start, end = head[-4], head[-3], head[-2]
    return (
        _axis(top, start) == "v"
        and _axis(start, end) == "h"
        and abs(top[1] - moved[1]) >= 2 * MIN_TURN_ROOM
        and (moved[0] - start[0]) * (end[0] - start[0]) > 0
    )


def _jogged(
    fixed: Point,
    moved: Point,
    *,
    near_fixed: bool = False,
    keep_start: float | None = None,
) -> list[Point] | None:
    """A connector between two horizontal route ends, in the map's style.

    An S-curve whose transition crosses the map's transition run (or the
    whole run less a turn's room, when shorter): kept where a redrawn
    connector had it (*keep_start*) while it still fits, else tucked
    against the fixed end (*near_fixed*) or centred.  A step across of more
    than one row (between sections), or no room at all, takes a riser
    instead.  None only when the ends are level.
    """
    (fx, fy), (mx, my) = fixed, moved
    run, rise = mx - fx, my - fy
    if abs(rise) < _AXIS_EPS:
        return None
    sx = 1.0 if run > 0 else -1.0
    room = abs(run) - 2 * _MIN_JOG_RUN
    if room <= _AXIS_EPS or abs(rise) > _rise_limit(_step_axis.get()):
        xm = fx + sx * _MIN_JOG_RUN if near_fixed and room > 0 else (fx + mx) / 2
        return [fixed, (xm, fy), (xm, my), moved]
    extent = min(_transition_run.get(), room)
    first = fx + sx * _MIN_JOG_RUN
    last = mx - sx * (_MIN_JOG_RUN + extent)
    if (
        keep_start is not None
        and (keep_start - first) * sx >= 0 >= (keep_start - last) * sx
    ):
        start = keep_start
    elif near_fixed:
        start = first
    else:
        start = (fx + mx) / 2 - sx * extent / 2
    return [fixed, (start, fy), (start + sx * extent, my), moved]


def normal_offset(a: Point, b: Point, offset: Sequence[float]) -> Point:
    """The part of *offset* across the segment from *a* to *b*."""
    ux, uy = b[0] - a[0], b[1] - a[1]
    length = math.hypot(ux, uy) or 1.0
    nx, ny = -uy / length, ux / length
    along = float(offset[0]) * nx + float(offset[1]) * ny
    return (nx * along, ny * along)


def shifted_segment(
    pts: list[Point],
    index: int,
    off: Point,
    free_ends: tuple[bool, bool],
) -> list[Point] | None:
    """*pts* with segment *index* moved by *off*, kept octilinear.

    Each end of the segment slides along its neighbouring segment, or rides
    along when it is a free route end.  An end that can do neither (a fixed
    station, or a neighbour that would reverse) is left through a 45-degree
    jog when one fits within the segment, and otherwise reconnects to the
    next fixed point with an octilinear connector that replaces the segment.
    None when both ends would need reconnecting.
    """
    a, b = pts[index], pts[index + 1]
    u = (b[0] - a[0], b[1] - a[1])
    moved_a = (a[0] + off[0], a[1] + off[1])
    moved_b = (b[0] + off[0], b[1] + off[1])
    last = len(pts) - 1

    head: list[Point] | None = None
    head_anchor: tuple[Point, list[Point]] | None = None
    if index == 0 and free_ends[0]:
        head = [moved_a]
    elif index > 0 and (slid := _slid(pts[index - 1], a, moved_a, u)) is not None:
        head = [*pts[:index], *slid]
    elif index == 0:
        head = _jog_from(a, u, off)
        head_anchor = (a, [])
    else:
        head_anchor = (pts[index - 1], list(pts[: index - 1]))

    tail: list[Point] | None = None
    tail_anchor: tuple[Point, list[Point]] | None = None
    if index + 1 == last and free_ends[1]:
        tail = [moved_b]
    elif (
        index + 1 < last and (slid := _slid(pts[index + 2], b, moved_b, u)) is not None
    ):
        tail = [*slid, *pts[index + 2 :]]
    elif index + 1 == last:
        tail = _jog_from(b, (-u[0], -u[1]), off)[::-1]
        tail_anchor = (b, [])
    else:
        tail_anchor = (pts[index + 2], list(pts[index + 3 :]))

    if head is not None and tail is not None:
        run = (tail[0][0] - head[-1][0]) * u[0] + (tail[0][1] - head[-1][1]) * u[1]
        if run >= _MIN_JOG_RUN * math.hypot(*u) or not (head_anchor or tail_anchor):
            return [*head, *tail]
        if head_anchor and tail_anchor:
            return None
        if head_anchor:
            head = None
        else:
            tail = None
    if head is None and tail is None:
        return None
    frame = _run_direction(pts, index, u)
    if head is None:
        assert head_anchor is not None and tail is not None
        anchor, prefix = head_anchor
        joint = _connector(anchor, tail[0], frame)
        return None if joint is None else [*prefix, *joint[:-1], *tail]
    assert tail_anchor is not None
    anchor, suffix = tail_anchor
    joint = _connector(anchor, head[-1], frame)
    return None if joint is None else [*head[:-1], *joint[::-1], *suffix]


def _run_direction(pts: list[Point], index: int, u: Point) -> Point:
    """The axis a reconnection runs along: the segment's own, or for a
    diagonal transition, that of the runs either side of it."""
    if abs(u[0]) < _AXIS_EPS or abs(u[1]) < _AXIS_EPS:
        return u
    for a, b in ((index - 1, index), (index + 1, index + 2)):
        if 0 <= a and b < len(pts):
            w = (pts[b][0] - pts[a][0], pts[b][1] - pts[a][1])
            if abs(w[0]) < _AXIS_EPS or abs(w[1]) < _AXIS_EPS:
                return w
    return u


def _connector(fixed: Point, moved: Point, u: Point) -> list[Point] | None:
    """An octilinear connector from *fixed* to *moved* along *u*'s axis.

    Its turn sits just off the fixed end, so the moved run stays long and the
    step back onto the fixed line does not land on a station further along.
    """
    if abs(u[1]) < _AXIS_EPS:
        path = _jogged(fixed, moved, near_fixed=True)
        return path if path is not None else [fixed, moved]
    if abs(u[0]) < _AXIS_EPS:
        with _swapped_frame(True):
            path = _jogged((fixed[1], fixed[0]), (moved[1], moved[0]), near_fixed=True)
        if path is None:
            return [fixed, moved]
        return [(x, y) for y, x in path]
    return None


def _slid(other: Point, vertex: Point, moved: Point, u: Point) -> list[Point] | None:
    """Slide *vertex* along its segment from *other* onto the moved line.

    Empty when the slide lands on *other*, so the segment folds away.  A
    square leg may pass *other* and run the other way, which only turns its
    step the other way; a diagonal one may not.
    """
    w = (vertex[0] - other[0], vertex[1] - other[1])
    denom = u[0] * w[1] - u[1] * w[0]
    if abs(denom) < 1e-9:
        return [moved]
    t = ((other[0] - moved[0]) * w[1] - (other[1] - moved[1]) * w[0]) / denom
    p = (moved[0] + t * u[0], moved[1] + t * u[1])
    if math.dist(p, other) < _AXIS_EPS:
        return []
    square = abs(u[0] * w[0] + u[1] * w[1]) < _AXIS_EPS * math.hypot(*u) * math.hypot(
        *w
    )
    if not square and (p[0] - other[0]) * w[0] + (p[1] - other[1]) * w[1] <= 0:
        return None
    return [p]


def _jog_from(fixed: Point, u: Point, off: Point) -> list[Point]:
    """A fixed end, a short run along *u*, then a step across *off*.

    The step is a 45-degree transition, or a square riser when *u* runs
    along an axis and the step crosses further than the route's S-curves
    may.
    """
    length = math.hypot(*u) or 1.0
    ux, uy = u[0] / length, u[1] / length
    step = math.hypot(*off)
    a = (fixed[0] + ux * _MIN_JOG_RUN, fixed[1] + uy * _MIN_JOG_RUN)
    axis = _axis(fixed, (fixed[0] + u[0], fixed[1] + u[1]))
    if axis is not None and step > _rise_limit(1 if axis == "h" else 0):
        return [fixed, a, (a[0] + off[0], a[1] + off[1])]
    b = (a[0] + ux * step + off[0], a[1] + uy * step + off[1])
    return [fixed, a, b]


def is_octilinear(a: Point, b: Point) -> bool:
    """Whether the segment from *a* to *b* runs at a multiple of 45 degrees."""
    dx, dy = abs(b[0] - a[0]), abs(b[1] - a[1])
    return dx < _AXIS_EPS or dy < _AXIS_EPS or abs(dx - dy) < _AXIS_EPS


def _axis(a: Point, b: Point) -> str | None:
    if abs(a[1] - b[1]) < _AXIS_EPS:
        return "h"
    if abs(a[0] - b[0]) < _AXIS_EPS:
        return "v"
    return None


def allowed_segment(
    a: Point, b: Point, before: Point | None, after: Point | None
) -> bool:
    """Rule 1 for the segment from *a* to *b*, given its neighbouring vertices.

    Besides the eight directions, a transition is allowed between runs along
    one axis when it crosses no more than the transition run along that axis.
    """
    if is_octilinear(a, b):
        return True
    axes = {
        _axis(p, q)
        for p, q in ((before, a), (b, after))
        if p is not None and q is not None
    }
    reach = _transition_run.get() + _AXIS_EPS
    if axes == {"h"}:
        return abs(b[0] - a[0]) <= reach and abs(b[1] - a[1]) <= _rise_limit(1)
    if axes == {"v"}:
        return abs(b[1] - a[1]) <= reach and abs(b[0] - a[0]) <= _rise_limit(0)
    return False


def normalize(
    points: Sequence[Point], keep: frozenset[tuple[Point, Point]] = frozenset()
) -> list[Point]:
    """Rules 1 and 2 for one route: map angles, no repeats, no spikes.

    Repeated and collinear vertices are merged, a vertex the line turns
    straight back through is removed, and any segment off the eight
    directions and the map's transitions is replaced by a connector along its
    dominant axis,
    unless it is one of the engine's own segments in *keep*, which an edit
    elsewhere on the route leaves as drawn.
    """
    pts: list[Point] = []
    for p in points:
        if not pts or math.dist(pts[-1], p) >= _AXIS_EPS:
            pts.append(p)
    out: list[Point] = pts[:1]
    for i, (a, b) in enumerate(zip(pts, pts[1:], strict=False)):
        before = pts[i - 1] if i > 0 else None
        after = pts[i + 2] if i + 2 < len(pts) else None
        if (a, b) in keep or allowed_segment(a, b, before, after):
            out.append(b)
            continue
        if abs(b[0] - a[0]) >= abs(b[1] - a[1]):
            joint = _jogged(a, b) or [a, b]
        else:
            with _swapped_frame(True):
                flipped = _jogged((a[1], a[0]), (b[1], b[0]))
            flipped = flipped or [
                (a[1], a[0]),
                (b[1], b[0]),
            ]
            joint = [(x, y) for y, x in flipped]
        out.extend(joint[1:])
    return _drop_straight_and_spikes(out)


def _drop_straight_and_spikes(pts: list[Point]) -> list[Point]:
    changed = True
    while changed and len(pts) > 2:
        changed = False
        for i in range(1, len(pts) - 1):
            a, b, c = pts[i - 1], pts[i], pts[i + 1]
            u = (b[0] - a[0], b[1] - a[1])
            v = (c[0] - b[0], c[1] - b[1])
            cross = u[0] * v[1] - u[1] * v[0]
            if abs(cross) < _AXIS_EPS * max(math.hypot(*u), math.hypot(*v), 1.0):
                del pts[i]
                changed = True
                break
    return pts


def offset_polyline(points: Sequence[Point], d: float) -> list[Point]:
    """The polyline running parallel to *points* at distance *d* to its left.

    Each segment shifts along its normal and neighbouring shifted segments
    meet at their intersection, so the spacing holds on diagonals as well as
    straights.
    """
    if len(points) < 2:
        return list(points)
    normals = []
    for a, b in zip(points, points[1:], strict=False):
        length = math.dist(a, b) or 1.0
        normals.append(((a[1] - b[1]) / length, (b[0] - a[0]) / length))
    out = [(points[0][0] + d * normals[0][0], points[0][1] + d * normals[0][1])]
    for i in range(1, len(points) - 1):
        (ax, ay), (bx, by) = normals[i - 1], normals[i]
        p = points[i]
        u = (p[0] - points[i - 1][0], p[1] - points[i - 1][1])
        v = (points[i + 1][0] - p[0], points[i + 1][1] - p[1])
        denom = u[0] * v[1] - u[1] * v[0]
        q1 = (p[0] + d * ax, p[1] + d * ay)
        if abs(denom) < 1e-9:
            out.append(q1)
            continue
        q2 = (p[0] + d * bx, p[1] + d * by)
        t = ((q2[0] - q1[0]) * v[1] - (q2[1] - q1[1]) * v[0]) / denom
        out.append((q1[0] + t * u[0], q1[1] + t * u[1]))
    last = normals[-1]
    out.append((points[-1][0] + d * last[0], points[-1][1] + d * last[1]))
    return out


def lateral_offset(reference: Sequence[Point], lane: Sequence[Point]) -> float:
    """How far *lane* starts to the left of *reference*, across its first run."""
    (ax, ay), (bx, by) = reference[0], reference[1]
    length = math.dist(reference[0], reference[1]) or 1.0
    nx, ny = (ay - by) / length, (bx - ax) / length
    return (lane[0][0] - ax) * nx + (lane[0][1] - ay) * ny


def crossed_stations(
    points: Sequence[Point],
    stations: Sequence[tuple[str, Point]],
) -> list[str]:
    """Ids of the *stations* whose marker the route *points* is drawn through."""
    return [
        station_id
        for station_id, centre in stations
        if point_to_polyline_distance(centre, points) < _STATION_CLEARANCE
    ]


def transition_at(points: Sequence[Point], start: bool) -> tuple[int, float] | None:
    """The run axis and offset of the transition next to one end of a route.

    That is a run straight off the end, a diagonal, then a run parallel to
    the first (a riser is a corridor, not a transition); the offset is how
    far along the axis the transition sits from the end.  None when the route
    does not leave its end that way.
    """
    pts = list(points) if start else list(reversed(points))
    if len(pts) < 4:
        return None
    for axis in (0, 1):
        other = 1 - axis
        first_run = abs(pts[0][other] - pts[1][other]) < _AXIS_EPS
        second_run = abs(pts[2][other] - pts[3][other]) < _AXIS_EPS
        diagonal = (
            abs(pts[1][other] - pts[2][other]) >= _AXIS_EPS
            and abs(pts[1][axis] - pts[2][axis]) >= _AXIS_EPS
        )
        if first_run and second_run and diagonal:
            return axis, pts[1][axis] - pts[0][axis]
    return None


def aligned_transition(
    points: Sequence[Point], start: bool, offset: float
) -> list[Point] | None:
    """*points* with the transition next to one end moved to *offset* from it.

    The transition keeps its shape and slides along its runs; None when it
    would not keep a turn's room before the route's next corner.
    """
    found = transition_at(points, start)
    if found is None:
        return None
    axis, current = found
    shift = offset - current
    pts = list(points) if start else list(reversed(points))
    moved = [list(p) for p in pts]
    moved[1][axis] += shift
    moved[2][axis] += shift
    direction = 1.0 if pts[1][axis] >= pts[0][axis] else -1.0
    if (moved[1][axis] - pts[0][axis]) * direction < _MIN_JOG_RUN:
        return None
    if (pts[3][axis] - moved[2][axis]) * direction < _MIN_JOG_RUN:
        return None
    out = [(p[0], p[1]) for p in moved]
    return out if start else list(reversed(out))
