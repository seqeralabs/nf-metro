"""Constructive bundle builder.

The single entry point for fanning a multi-line bundle around corners.  A
caller describes only the bundle's **centreline** -- a polyline of axis-aligned
vertices -- plus each line's signed perpendicular offset from it, and
:func:`build_concentric_bundle` emits each line as a rigid parallel offset of
that centreline.  Each line is the same centreline shifted by a constant
perpendicular distance, so the lines keep a constant side-of-travel order and
cannot flip.  Corner radii are not decided here: the render sizes every corner
of the final geometry with :func:`~nf_metro.layout.routing.corners.corner_radii`.
"""

from __future__ import annotations

from nf_metro.layout.constants import COORD_TOLERANCE
from nf_metro.layout.routing.common import OffsetRegime, RoutedPath
from nf_metro.parser.model import Edge

_Vec = tuple[float, float]


def _axis_unit(a: _Vec, b: _Vec) -> _Vec:
    """Axis-aligned unit travel vector from *a* to *b*.

    Raises ``ValueError`` for a diagonal leg: the builder only fans
    axis-aligned centrelines, where a parallel offset is itself axis-aligned.
    """
    dx, dy = b[0] - a[0], b[1] - a[1]
    if abs(dx) > COORD_TOLERANCE and abs(dy) > COORD_TOLERANCE:
        raise ValueError(
            f"centreline leg {a}->{b} is diagonal; build_concentric_bundle "
            "fans axis-aligned centrelines only"
        )
    if abs(dx) >= abs(dy):
        return (1.0 if dx >= 0 else -1.0, 0.0)
    return (0.0, 1.0 if dy >= 0 else -1.0)


def _right_normal(t: _Vec) -> _Vec:
    """Right-hand normal of travel *t* in screen coords (y grows downward)."""
    return (-t[1], t[0])


def build_concentric_bundle(
    members: list[tuple[Edge, str, float]],
    centerline: list[_Vec],
    *,
    is_inter_section: bool = True,
    normalize_exempt: bool = True,
) -> list[RoutedPath]:
    """Fan a bundle of lines along a shared axis-aligned *centerline*.

    Parameters
    ----------
    members
        ``(edge, line_id, signed_offset)`` per line.  ``signed_offset`` is the
        line's perpendicular displacement from the centreline (right-hand
        normal positive).  Centre the bundle on the centreline so each line's
        endpoints land on the offsets the rest of the layout expects.
    centerline
        ``>= 2`` axis-aligned vertices; each consecutive pair must differ in
        exactly one axis.

    Returns
    -------
    One :class:`RoutedPath` per member, each a parallel offset of *centerline*.
    Each is :attr:`OffsetRegime.BAKED`: the per-line offset is in the points,
    not left to the renderer's heuristic.
    """
    n_legs = len(centerline) - 1
    return _fan_bundle(
        [(edge, line_id, [s] * n_legs) for edge, line_id, s in members],
        centerline,
        is_inter_section=is_inter_section,
        normalize_exempt=normalize_exempt,
    )


def build_tapered_bundle(
    members: list[tuple[Edge, str, float, float]],
    centerline: list[_Vec],
    transition_leg: int,
    *,
    is_inter_section: bool = True,
    normalize_exempt: bool = True,
) -> list[RoutedPath]:
    """Fan a *tapering* bundle: a per-line source offset and target offset.

    A rigid bundle keeps one perpendicular offset on every leg; a tapering one
    carries a wider spread on its source side than its target side (or vice
    versa), so it cannot.  Each line holds two offsets -- ``src_offset`` on the
    legs before *transition_leg*, ``tgt_offset`` on the legs at and after it --
    and the offset switches at the single vertex where ``transition_leg``
    begins.

    Parameters
    ----------
    members
        ``(edge, line_id, src_offset, tgt_offset)`` per line.  ``src_offset ==
        tgt_offset`` for every line reduces to the rigid bundle, equivalent to
        :func:`build_concentric_bundle`.
    centerline
        ``>= 2`` axis-aligned vertices; each consecutive pair differs in exactly
        one axis.
    transition_leg
        Index of the first leg that carries ``tgt_offset`` (``1`` for the common
        inter-section L-shape: the source-side leg fans by ``src_offset``, the
        channel and target-side legs by ``tgt_offset``).
    """
    n_legs = len(centerline) - 1

    def per_leg(src: float, tgt: float) -> list[float]:
        return [src if leg < transition_leg else tgt for leg in range(n_legs)]

    return _fan_bundle(
        [(edge, line_id, per_leg(src, tgt)) for edge, line_id, src, tgt in members],
        centerline,
        is_inter_section=is_inter_section,
        normalize_exempt=normalize_exempt,
    )


def build_offset_bundle(
    members: list[tuple[Edge, str, list[float]]],
    centerline: list[_Vec],
    *,
    is_inter_section: bool = True,
    normalize_exempt: bool = True,
) -> list[RoutedPath]:
    """Fan a bundle whose per-leg offsets are given explicitly, leg by leg.

    The most general builder.  :func:`build_concentric_bundle` holds one offset
    on every leg and :func:`build_tapered_bundle` switches between two at a
    single transition; a shape that fans by a *different* amount on more than two
    legs -- an H-V-H staircase that departs a shared port at offset zero, fans
    out only in its vertical channel, then lands at a third offset -- needs all
    of its per-leg offsets stated directly.

    Parameters
    ----------
    members
        ``(edge, line_id, leg_offsets)`` per line, ``leg_offsets`` one signed
        perpendicular offset per centreline leg (``len(centerline) - 1`` of
        them).
    centerline
        ``>= 2`` axis-aligned vertices; each consecutive pair differs in exactly
        one axis.
    """
    return _fan_bundle(
        [(edge, line_id, list(offs)) for edge, line_id, offs in members],
        centerline,
        is_inter_section=is_inter_section,
        normalize_exempt=normalize_exempt,
    )


def _fan_bundle(
    members: list[tuple[Edge, str, list[float]]],
    centerline: list[_Vec],
    *,
    is_inter_section: bool,
    normalize_exempt: bool,
) -> list[RoutedPath]:
    """Emit one route per member from explicit per-leg offsets.

    ``members`` is ``(edge, line_id, leg_offsets)`` with one signed
    perpendicular offset per centreline leg.  A constant offset across all legs
    is a rigid bundle; an offset that switches between legs tapers.

    All three public builders funnel through here, so this is the single point
    that enforces the centreline contract: a fanned bundle needs at least one
    leg to offset along, i.e. a ``>= 2``-vertex centreline.
    """
    if len(centerline) < 2:
        raise ValueError("centerline needs at least two vertices")
    normals = [
        _right_normal(_axis_unit(centerline[i], centerline[i + 1]))
        for i in range(len(centerline) - 1)
    ]

    routes: list[RoutedPath] = []
    for edge, line_id, offs in members:
        points: list[_Vec] = []
        for vi, (cx, cy) in enumerate(centerline):
            if vi == 0:
                o, (nx, ny) = offs[0], normals[0]
                px, py = cx + o * nx, cy + o * ny
            elif vi == len(centerline) - 1:
                o, (nx, ny) = offs[-1], normals[-1]
                px, py = cx + o * nx, cy + o * ny
            else:
                # Interior corner: the incoming and outgoing legs meet here.
                # One leg is horizontal (its normal shifts Y) and one vertical
                # (its normal shifts X), so each axis takes the shift from the
                # leg that bends it.
                o_in, o_out = offs[vi - 1], offs[vi]
                n_in, n_out = normals[vi - 1], normals[vi]
                px = cx + o_in * n_in[0] + o_out * n_out[0]
                py = cy + o_in * n_in[1] + o_out * n_out[1]
            points.append((px, py))

        routes.append(
            RoutedPath(
                edge=edge,
                line_id=line_id,
                points=points,
                is_inter_section=is_inter_section,
                normalize_exempt=normalize_exempt,
                offset_regime=OffsetRegime.BAKED,
            )
        )
    return routes
