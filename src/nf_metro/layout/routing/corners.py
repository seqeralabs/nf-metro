"""Corner geometry for metro lines.

:func:`corner_radii` decides the drawn radius of every corner in one pass over
the final polylines: corners that turn together nest, the innermost at the
base radius and each lane further out one lane pitch wider, and
:func:`resolve_curve_radii` clamps each to its legs.  The rest of the module
turns a resolved radius into drawn geometry (tangent points, cubic arcs) and
gives routing the lateral lane offsets and runways it seats vertices with.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from typing import NamedTuple

from nf_metro.layout.constants import (
    COORD_TOLERANCE,
    OFFSET_STEP,
)
from nf_metro.layout.pass_metrics import active_curve_radius
from nf_metro.layout.routing.common import Direction, bundle_width

# ---------------------------------------------------------------------------
# Primitive: reversed (inner/outer) offset
# ---------------------------------------------------------------------------


def wholesale_corner_translation(
    point_a: tuple[float, float],
    point_b: tuple[float, float],
    incoming: tuple[float, float],
    outgoing: tuple[float, float],
    tolerance: float = COORD_TOLERANCE,
) -> bool:
    """Whether two matching corners translate both flanking legs equally."""
    delta_x = point_b[0] - point_a[0]
    delta_y = point_b[1] - point_a[1]
    tangent_shift = abs(
        delta_x * (incoming[0] + outgoing[0]) + delta_y * (incoming[1] + outgoing[1])
    )
    incoming_leg_offset = abs(delta_x * outgoing[0] + delta_y * outgoing[1])
    outgoing_leg_offset = abs(delta_x * incoming[0] + delta_y * incoming[1])
    return (
        tangent_shift <= tolerance
        and max(incoming_leg_offset, outgoing_leg_offset) > tolerance
        and abs(incoming_leg_offset - outgoing_leg_offset) <= tolerance
    )


def resolve_curve_radii(
    points: Sequence[tuple[float, float]],
    desired_radii: Sequence[float] | None,
    default_radius: float | None = None,
) -> list[float]:
    """Clamp each corner's desired radius to the legs either side of it.

    A leg between two corners is shared in proportion to their desired radii,
    so concentric neighbours keep their ratio when a short leg squeezes them;
    a route's first and last legs belong wholly to their one corner. A missing
    or short *desired_radii* falls back to *default_radius*.
    """
    if default_radius is None:
        default_radius = active_curve_radius()
    n_corners = len(points) - 2
    desired = list(desired_radii or ())[:n_corners]
    desired += [default_radius] * (n_corners - len(desired))
    resolved: list[float] = []
    for k in range(n_corners):
        radius = desired[k]
        len_in = math.dist(points[k], points[k + 1])
        len_out = math.dist(points[k + 1], points[k + 2])
        if k > 0:
            total = desired[k - 1] + radius
            len_in = len_in * radius / total if total > 0 else len_in / 2
        if k < n_corners - 1:
            total = radius + desired[k + 1]
            len_out = len_out * radius / total if total > 0 else len_out / 2
        resolved.append(min(radius, len_in, len_out))
    return resolved


_HEADING_TOLERANCE = 0.26

Point = tuple[float, float]
_Turn = tuple[tuple[int, int], tuple[int, int]]


def _heading(a: Point, b: Point) -> tuple[int, int]:
    def sign(v: float) -> int:
        return (v > _HEADING_TOLERANCE) - (v < -_HEADING_TOLERANCE)

    return sign(b[0] - a[0]), sign(b[1] - a[1])


class _Groups:
    """Union-find over the corners of one turn."""

    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def find(self, i: int) -> int:
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def join(self, i: int, j: int) -> None:
        self.parent[self.find(i)] = self.find(j)

    def members(self) -> list[list[int]]:
        groups: dict[int, list[int]] = defaultdict(list)
        for i in range(len(self.parent)):
            groups[self.find(i)].append(i)
        return list(groups.values())


def _alongside(
    a: tuple[Point, Point, Point], b: tuple[Point, Point, Point], turn: _Turn
) -> bool:
    """Whether two right-angle corners of one turn translate wholesale with
    every leg longer than half their lane gap, so they run as lanes."""
    h_in, h_out = turn
    if h_in[0] * h_out[0] + h_in[1] * h_out[1] or 0 not in h_in or 0 not in h_out:
        return False
    if not wholesale_corner_translation(a[1], b[1], h_in, h_out):
        return False
    half_gap = abs(a[1][0] - b[1][0]) / 2
    return all(
        math.dist(c[0], c[1]) > half_gap and math.dist(c[1], c[2]) > half_gap
        for c in (a, b)
    )


def corner_radii(
    polylines: Sequence[Sequence[Point]],
    line_ids: Sequence[str],
    base: float,
    pitch: float,
) -> tuple[tuple[float, ...], ...]:
    """The drawn radius of every interior vertex of every polyline.

    Corners that turn the same way nest when they sit within one and a half
    *pitch* of a neighbour, or, for a corner with no such neighbour, when the
    two turn a right angle as wholesale-translated lanes. In a nest the
    innermost corner takes *base* and each corner further out adds one *pitch*
    per lane: one lane per step, or at a right angle the lanes its legs sit
    out, so lanes spread wider than *pitch* stay concentric. A vertex that
    does not turn keeps *base*. Each route's radii are clamped to its leg
    lengths by :func:`resolve_curve_radii`, and every corner one line turns at
    a shared vertex draws the same radius, so its routes trace one stroke.
    """
    corners: dict[_Turn, list[tuple[int, int]]] = defaultdict(list)
    for r, pts in enumerate(polylines):
        for v in range(1, len(pts) - 1):
            h_in, h_out = _heading(pts[v - 1], pts[v]), _heading(pts[v], pts[v + 1])
            if h_in != h_out and (0, 0) not in (h_in, h_out):
                corners[h_in, h_out].append((r, v))
    desired = [[base] * max(len(pts) - 2, 0) for pts in polylines]
    reach = 1.5 * pitch
    for turn, members in corners.items():
        (ix, iy), (ox, oy) = turn
        n_in, n_out = math.hypot(ix, iy), math.hypot(ox, oy)
        inward = (ox / n_out - ix / n_in, oy / n_out - iy / n_in)
        right_angle = not ix * ox + iy * oy
        at = [polylines[r][v] for r, v in members]
        depth = [round(p[0] * inward[0] + p[1] * inward[1], 1) for p in at]
        nest = _Groups(len(members))
        order = sorted(range(len(members)), key=lambda i: at[i][0])
        lone = set(range(len(members)))
        for pos, i in enumerate(order):
            for j in order[pos + 1 :]:
                if at[j][0] - at[i][0] > reach:
                    break
                if abs(at[j][1] - at[i][1]) <= reach:
                    nest.join(i, j)
                    lone -= {i, j}
        corner = [tuple(polylines[r][v - 1 : v + 2]) for r, v in members]
        for i in lone:
            for j in range(len(members)):
                if i != j and _alongside(corner[i], corner[j], turn):  # type: ignore[arg-type]
                    nest.join(i, j)
        for group in nest.members():
            steps = sorted({depth[i] for i in group}, reverse=True)
            out = {steps[0]: 0}
            for inner, outer in zip(steps, steps[1:]):
                lanes = round((inner - outer) / 2 / pitch) if right_angle else 1
                out[outer] = out[inner] + max(1, lanes)
            for i in group:
                r, v = members[i]
                desired[r][v - 1] = base + pitch * out[depth[i]]
    shared: dict[tuple[str, int, int], list[tuple[int, int]]] = defaultdict(list)
    for members in corners.values():
        for r, v in members:
            x, y = polylines[r][v]
            shared[line_ids[r], round(x), round(y)].append((r, v - 1))
    for at_vertex in shared.values():
        widest = max(desired[r][k] for r, k in at_vertex)
        for r, k in at_vertex:
            desired[r][k] = widest
    radii = [
        resolve_curve_radii(list(pts), radii, base)
        for pts, radii in zip(polylines, desired, strict=True)
    ]
    for at_vertex in shared.values():
        drawn = min(radii[r][k] for r, k in at_vertex)
        for r, k in at_vertex:
            radii[r][k] = drawn
    return tuple(tuple(route) for route in radii)


class CornerTangent(NamedTuple):
    """Rounded-corner tangent points for one interior vertex.

    ``before``/``after`` are where the smoothing curve leaves the incoming
    leg and rejoins the outgoing leg; ``corner`` is the vertex the curve
    bends around.  ``curved`` is False for a degenerate vertex (a
    zero-length neighbouring leg), where all three points collapse to the
    vertex itself and no curve is drawn.
    """

    curved: bool
    before: tuple[float, float]
    corner: tuple[float, float]
    after: tuple[float, float]


def curve_tangents(
    points: list[tuple[float, float]],
    resolved: list[float],
) -> list[CornerTangent]:
    """Per-interior-vertex rounded-corner tangent points.

    For each interior vertex ``i`` (``1..len(points)-2``) the smoothing
    curve leaves the incoming leg at ``before`` and rejoins the outgoing leg
    at ``after``, each a distance ``resolved[i-1]`` from the corner along the
    respective unit leg vector.

    This is the single source of tangent geometry shared by the static SVG
    renderer and the animation renderer, so a corner is rounded identically
    in both.  ``resolved`` is the clamped radius list from
    :func:`resolve_curve_radii` (length ``len(points) - 2``).
    """
    tangents: list[CornerTangent] = []
    for i in range(1, len(points) - 1):
        prev, curr, nxt = points[i - 1], points[i], points[i + 1]
        dx1, dy1 = curr[0] - prev[0], curr[1] - prev[1]
        len1 = (dx1**2 + dy1**2) ** 0.5
        dx2, dy2 = nxt[0] - curr[0], nxt[1] - curr[1]
        len2 = (dx2**2 + dy2**2) ** 0.5
        r = resolved[i - 1]
        if len1 > 0 and len2 > 0:
            before = (curr[0] - dx1 / len1 * r, curr[1] - dy1 / len1 * r)
            after = (curr[0] + dx2 / len2 * r, curr[1] + dy2 / len2 * r)
            tangents.append(CornerTangent(True, before, curr, after))
        else:
            tangents.append(CornerTangent(False, curr, curr, curr))
    return tangents


def corner_arc_controls(
    before: tuple[float, float],
    corner: tuple[float, float],
    after: tuple[float, float],
) -> tuple[tuple[float, float], tuple[float, float]]:
    """Cubic control points that draw a rounded corner as a circular arc.

    The arc leaves the incoming leg at *before* and rejoins the outgoing leg at
    *after*, both a tangent arm from *corner*. A circular arc of deflection
    ``phi`` drawn as one cubic puts each control point ``4/3 * tan(phi / 4)``
    radii along its tangent, which is ``k = 4/3 * tan(phi / 4) / tan(phi / 2)``
    of the tangent arm; the radial error is under 0.03% of the radius up to a
    right angle, so concentric lanes drawn this way stay parallel through the
    turn. With ``t = tan(phi / 4)`` the ratio is ``2/3 * (1 - t**2)``, so a
    straight-through corner gets 2/3. A corner with a zero arm is a straight
    run between its tangent points.
    """
    d_in = (corner[0] - before[0], corner[1] - before[1])
    d_out = (after[0] - corner[0], after[1] - corner[1])
    len_in = math.hypot(*d_in)
    len_out = math.hypot(*d_out)
    if len_in <= 0.0 or len_out <= 0.0:
        return before, after
    cos_phi = (d_in[0] * d_out[0] + d_in[1] * d_out[1]) / (len_in * len_out)
    t = math.tan(math.acos(max(-1.0, min(1.0, cos_phi))) / 4)
    k = 2.0 / 3.0 * (1.0 - t * t)
    return (
        (before[0] + d_in[0] * k, before[1] + d_in[1] * k),
        (after[0] - d_out[0] * k, after[1] - d_out[1] * k),
    )


def cubic_point(
    a: tuple[float, float],
    c1: tuple[float, float],
    c2: tuple[float, float],
    b: tuple[float, float],
    t: float,
) -> tuple[float, float]:
    """The point at *t* on the cubic Bezier from *a* to *b* with handles *c1*, *c2*."""
    s = 1.0 - t
    return (
        s**3 * a[0] + 3 * s * s * t * c1[0] + 3 * s * t * t * c2[0] + t**3 * b[0],
        s**3 * a[1] + 3 * s * s * t * c1[1] + 3 * s * t * t * c2[1] + t**3 * b[1],
    )


def cubic_tangent(
    a: tuple[float, float],
    c1: tuple[float, float],
    c2: tuple[float, float],
    b: tuple[float, float],
    t: float,
) -> tuple[float, float]:
    """The (unnormalised) forward tangent at *t* of :func:`cubic_point`'s cubic."""
    s = 1.0 - t
    return (
        s * s * (c1[0] - a[0]) + 2 * s * t * (c2[0] - c1[0]) + t * t * (b[0] - c2[0]),
        s * s * (c1[1] - a[1]) + 2 * s * t * (c2[1] - c1[1]) + t * t * (b[1] - c2[1]),
    )


def flatten_cubic(
    a: tuple[float, float],
    c1: tuple[float, float],
    c2: tuple[float, float],
    b: tuple[float, float],
    steps: int,
) -> list[tuple[float, float]]:
    """The *steps* points at ``k / steps`` (``k = 1 .. steps``) along the cubic
    :func:`cubic_point` draws, ending on *b*."""
    return [cubic_point(a, c1, c2, b, k / steps) for k in range(1, steps + 1)]


def corner_from_arc(
    before: tuple[float, float],
    c1: tuple[float, float],
    c2: tuple[float, float],
    after: tuple[float, float],
) -> tuple[float, float]:
    """The corner vertex a drawn arc was built around.

    Both handles sit the same fraction ``k`` of their leg from the tangent
    points, so together they span ``k`` of the chord; dividing the first
    handle's offset by ``k`` recovers the vertex, a straight-through corner
    included. A zero-arm corner has no handle offset and is drawn straight, so
    it folds to *before*.
    """
    d1 = (c1[0] - before[0], c1[1] - before[1])
    chord = (after[0] - before[0], after[1] - before[1])
    span = (d1[0] + after[0] - c2[0], d1[1] + after[1] - c2[1])
    scale = (chord[0] * chord[0] + chord[1] * chord[1]) / max(
        span[0] * chord[0] + span[1] * chord[1], 1e-12
    )
    return (before[0] + d1[0] * scale, before[1] + d1[1] * scale)


def reversed_offset(offset: float, max_offset: float) -> float:
    """Flip a line's offset within a bundle.

    Maps the outermost line (offset == max_offset) to 0 and the
    innermost line (offset == 0) to max_offset.  Used whenever a
    concentric corner swaps the spatial ordering of lines in a bundle.
    """
    return max_offset - offset


def concentric_corner_radius_at(
    prev: tuple[float, float],
    corner: tuple[float, float],
    nxt: tuple[float, float],
    dx: float,
    base_radius: float,
) -> float:
    """The radius a lane *dx* to the side of a reference lane turning
    *base_radius* needs at a wholesale-translated right-angle corner to share
    its arc centre, the turn read from the corner's own waypoints.

    Routing reads it as the runway a lane's corner needs when it seats a
    vertex; the drawn radius is :func:`corner_radii`'s.
    """

    def unit(a: tuple[float, float], b: tuple[float, float]) -> float:
        sx, sy = b[0] - a[0], b[1] - a[1]
        return math.copysign(1.0, sx) if abs(sx) >= abs(sy) and sx else 0.0

    return base_radius - dx * (unit(corner, nxt) - unit(prev, corner))


def outer_lane_radius(
    n_lines: int,
    base_radius: float | None = None,
    offset_step: float = OFFSET_STEP,
) -> float:
    """Arc radius the widest lane of an *n_lines* concentric turn takes.

    The bundle's lanes nest one *offset_step* apart, so the lane on the outside
    of the turn sweeps ``base_radius`` plus the whole bundle width while the
    innermost sweeps the base radius alone.

    This is the runway a turn needs beside the box or junction it leaves: every
    lane's own run falls short of its own arc by the same amount, so a corner
    seated only *base_radius* clear leaves the whole bundle clamped tighter than
    its concentric spacing intends.  A handler seating a corner column measures
    from here rather than from *base_radius*.
    """
    if base_radius is None:
        base_radius = active_curve_radius()
    return base_radius + bundle_width(n_lines, offset_step)


# ---------------------------------------------------------------------------
# Standard inter-section L-shape (horizontal -> vertical -> horizontal)
# ---------------------------------------------------------------------------


def l_shape_stagger(
    i: int, n: int, vertical: Direction, offset_step: float = OFFSET_STEP
) -> float:
    """Signed lateral offset of line *i* in an *n*-line L-shape vertical channel.

    Where line *i* sits relative to the channel centre.  A centreline builder
    derives every corner radius from the geometry it lays out, so a handler that
    only needs to place the channel (not size a hand-rolled arc) takes this.

    Going DOWN, ``i = 0`` is rightmost (positive delta); going UP it is leftmost
    (negative delta).
    """
    if vertical is Direction.D:
        return ((n - 1) / 2 - i) * offset_step
    return (i - (n - 1) / 2) * offset_step


# ---------------------------------------------------------------------------
# Bypass (two back-to-back L-shapes)
# ---------------------------------------------------------------------------


def bypass_stagger(
    g1_i: int,
    g1_n: int,
    g2_i: int,
    g2_n: int,
    horizontal: Direction,
    offset_step: float = OFFSET_STEP,
    gap1_vertical: Direction = Direction.D,
    gap2_vertical: Direction = Direction.U,
) -> tuple[float, float]:
    """Per-line lateral offsets at a U-shaped bypass's two vertical channels.

    A bypass is two back-to-back L-shapes (corners 1-2 at gap1, corners 3-4 at
    gap2).  The centreline builder derives every corner radius from the geometry,
    so a handler needs only where each line sits in the two channels: this
    returns ``(delta1, delta2)``, the :func:`l_shape_stagger` of each gap.

    Parameters
    ----------
    g1_i, g1_n : int
        Line index and bundle size at gap1.
    g2_i, g2_n : int
        Line index and bundle size at gap2.
    horizontal : Direction
        ``Direction.R`` when the bypass travels rightward (dx > 0),
        ``Direction.L`` when leftward.  Left-going bypasses mirror the
        inside/outside assignment.
    gap1_vertical : Direction
        Vertical direction at gap1.  ``Direction.D`` when the trunk is below the
        source (standard case), ``Direction.U`` when the source is below it.
    gap2_vertical : Direction
        Vertical direction at gap2.  Almost always ``Direction.U``.
    """
    # For left-going bypasses, reverse indices so the outside/inside
    # assignment matches the mirrored corner geometry.
    going_right = horizontal is Direction.R
    g1_idx = g1_i if going_right else g1_n - 1 - g1_i
    g2_idx = g2_i if going_right else g2_n - 1 - g2_i
    delta1 = l_shape_stagger(g1_idx, g1_n, gap1_vertical, offset_step)
    delta2 = l_shape_stagger(g2_idx, g2_n, gap2_vertical, offset_step)
    return delta1, delta2
