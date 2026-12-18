"""Box sides, travel frames and the lane positions they fix.

A port sits on one side of its section's box, and the lines at it run
perpendicular to that side.  Its lanes lie along the side in the travelling
viewer's left-to-right order, so moving a port to another side, or turning a
section to another flow direction, keeps that order by carrying each lane's
place across its direction of travel.
"""

from __future__ import annotations

from collections.abc import Sequence

from nf_metro.edits.model import Box, Point
from nf_metro.layout.geometry import segment_intersects_bbox
from nf_metro.parser.model import PortSide

OUTWARD: dict[PortSide, Point] = {
    PortSide.LEFT: (-1.0, 0.0),
    PortSide.RIGHT: (1.0, 0.0),
    PortSide.TOP: (0.0, -1.0),
    PortSide.BOTTOM: (0.0, 1.0),
}

FLOW: dict[str, Point] = {
    "LR": (1.0, 0.0),
    "RL": (-1.0, 0.0),
    "TB": (0.0, 1.0),
    "BT": (0.0, -1.0),
}


def side_of(vector: Point) -> PortSide:
    """The side whose outward direction is *vector* (a unit axis vector)."""
    return min(OUTWARD, key=lambda s: -dot(OUTWARD[s], vector))


def axis_of(side: PortSide) -> int:
    """The axis *side* faces along: 0 for x, 1 for y."""
    return 0 if OUTWARD[side][0] else 1


def with_coord(point: Point, axis: int, value: float) -> Point:
    """*point* with its coordinate on *axis* set to *value*."""
    return (value, point[1]) if axis == 0 else (point[0], value)


def edge_coord(box: Box, side: PortSide) -> float:
    """How far out *side* of *box* lies, measured along that side's outward
    direction (so the left edge at x is ``-x``)."""
    out = OUTWARD[side]
    return max(
        dot((x, y), out) for x in (box.x, box.x + box.w) for y in (box.y, box.y + box.h)
    )


def nearest_side(box: Box, point: Point) -> PortSide:
    """The side of *box* nearest to *point*."""
    return min(OUTWARD, key=lambda s: abs(dot(point, OUTWARD[s]) - edge_coord(box, s)))


def onto_side(box: Box, side: PortSide, point: Point) -> Point:
    """*point* moved onto *side* of *box*, clamped to that side's length."""
    x = min(max(point[0], box.x), box.x + box.w)
    y = min(max(point[1], box.y), box.y + box.h)
    axis = axis_of(side)
    return with_coord((x, y), axis, edge_coord(box, side) * OUTWARD[side][axis])


def span_along(box: Box, axis: int) -> tuple[float, float]:
    """*box*'s extent on *axis*."""
    return (box.x, box.x + box.w) if axis == 0 else (box.y, box.y + box.h)


def travel_at(side: PortSide, is_entry: bool) -> Point:
    """The direction lines travel through a port on *side*."""
    ox, oy = OUTWARD[side]
    return (-ox, -oy) if is_entry else (ox, oy)


def left_of(travel: Point) -> Point:
    """The travelling viewer's left, on screen (y down)."""
    return (travel[1], -travel[0])


def right_of(travel: Point) -> Point:
    """The travelling viewer's right, on screen (y down)."""
    return (-travel[1], travel[0])


def dot(a: Point, b: Point) -> float:
    return a[0] * b[0] + a[1] * b[1]


def lane_place(point: Point, centre: Point, travel: Point) -> float:
    """How far *point* lies to the traveller's left of *centre*."""
    return dot((point[0] - centre[0], point[1] - centre[1]), left_of(travel))


def at_lane(centre: Point, place: float, travel: Point) -> Point:
    """The point *place* to the traveller's left of *centre*."""
    lx, ly = left_of(travel)
    return (centre[0] + place * lx, centre[1] + place * ly)


def turned(point: Point, origin: Point, old_flow: Point, new_flow: Point) -> Point:
    """*point* turned about *origin* so travel along *old_flow* runs along
    *new_flow*, keeping what lies to the traveller's left on the left."""
    rel = (point[0] - origin[0], point[1] - origin[1])
    u, v = dot(rel, old_flow), dot(rel, right_of(old_flow))
    nr = right_of(new_flow)
    return (
        origin[0] + u * new_flow[0] + v * nr[0],
        origin[1] + u * new_flow[1] + v * nr[1],
    )


def polyline_hits_boxes(
    points: Sequence[Point], boxes: Sequence[Box], inset: float = 1.0
) -> bool:
    """Whether any segment of *points* enters a box of *boxes* shrunk by *inset*."""
    shrunk = [
        (b.x + inset, b.y + inset, b.x + b.w - inset, b.y + b.h - inset) for b in boxes
    ]
    return any(
        segment_intersects_bbox(a[0], a[1], b[0], b[1], box)
        for a, b in zip(points, points[1:], strict=False)
        for box in shrunk
    )
