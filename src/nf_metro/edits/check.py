"""Measure how close the engine's own layout comes to a user's hand edits.

Each edit says where the user wanted a target; checking it against a fresh,
unedited render of the same source says whether the current engine puts it
there.
"""
# ruff: noqa: ANN401

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from nf_metro.edits.geometry import engine_values, logo_move_refusal
from nf_metro.edits.model import (
    SCALE_TOLERANCE,
    Box,
    BundleOrderEdit,
    Edit,
    EditsDocument,
    FitCanvasEdit,
    LabelSideEdit,
    LegendSizeEdit,
    LogoScaleEdit,
    MoveLogoEdit,
    Point,
    RouteShapeEdit,
    SectionBboxEdit,
    edit_to_json,
)
from nf_metro.layout.geometry import point_to_polyline_distance
from nf_metro.render.plan import RenderPlan

# An engine position within this distance (px) of the user's is a match.
DEFAULT_TOLERANCE = 2.0

# Spacing (px) of the points sampled along a polyline to measure it.
_SAMPLE_STEP = 4.0


@dataclass(frozen=True)
class EditCheck:
    """One edit measured against the engine's current layout.

    ``distance`` is how far the engine's target is from the user's ``after``
    (in px, for a bundle the number of lanes out of place, for a logo scale
    the difference in scale, for a legend size the larger difference of the
    sides it sets);
    ``baseline_distance`` is how far it was when the user made the edit (from
    ``before``).  ``None`` distance means the target is missing from the map,
    or, with ``skipped`` set, that the map cannot take the edit, for that
    reason.
    """

    edit: Edit
    distance: float | None
    baseline_distance: float
    satisfied: bool
    skipped: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "edit": edit_to_json(self.edit),
            "distance": None if self.distance is None else round(self.distance, 2),
            "baseline_distance": round(self.baseline_distance, 2),
            "satisfied": self.satisfied,
            "skipped": self.skipped,
        }


def _samples(points: Sequence[Point]) -> list[Point]:
    out: list[Point] = []
    for a, b in zip(points, points[1:], strict=False):
        steps = max(1, math.ceil(math.dist(a, b) / _SAMPLE_STEP))
        out.extend(
            (a[0] + (b[0] - a[0]) * k / steps, a[1] + (b[1] - a[1]) * k / steps)
            for k in range(steps)
        )
    out.append(points[-1])
    return out


def polyline_distance(a: Sequence[Point], b: Sequence[Point]) -> float:
    """Return the (sampled) Hausdorff distance between two drawn polylines."""
    if len(a) < 2 or len(b) < 2:
        return math.inf
    return max(
        max(point_to_polyline_distance(p, b) for p in _samples(a)),
        max(point_to_polyline_distance(p, a) for p in _samples(b)),
    )


def _distance(edit: Edit, current: Any, wanted: Any) -> float:
    if isinstance(edit, BundleOrderEdit):
        return float(sum(a != b for a, b in zip(current, wanted, strict=False)))
    if isinstance(edit, LabelSideEdit):
        return float(current != wanted)
    if isinstance(edit, SectionBboxEdit):
        c: Box = current
        return max(
            abs(c.x - wanted.x),
            abs(c.y - wanted.y),
            abs(c.w - wanted.w),
            abs(c.h - wanted.h),
        )
    if isinstance(edit, RouteShapeEdit):
        return polyline_distance(current, wanted)
    if isinstance(edit, LogoScaleEdit):
        return abs(current - wanted)
    if isinstance(edit, LegendSizeEdit):
        pairs = zip(current, wanted)
        return max(
            (abs(c - w) for c, w in pairs if c is not None and w is not None),
            default=0.0,
        )
    return math.dist(current, wanted)


def check_edits(
    document: EditsDocument,
    plan: RenderPlan,
    tolerance: float = DEFAULT_TOLERANCE,
) -> tuple[EditCheck, ...]:
    """Measure every edit of *document* against the engine's *plan*.

    Fitting the canvas is a display choice, not a place the engine should
    put anything, so it is not measured.
    """
    values = engine_values(plan)
    checks: list[EditCheck] = []
    for edit in document.edits:
        if isinstance(edit, FitCanvasEdit):
            continue
        baseline = _distance(edit, edit.before, edit.after)
        current = values.get((edit.op, edit.target))
        if current is None:
            skipped = (
                logo_move_refusal(plan) if isinstance(edit, MoveLogoEdit) else None
            )
            checks.append(EditCheck(edit, None, baseline, False, skipped))
            continue
        distance = _distance(edit, current, edit.after)
        if isinstance(edit, (BundleOrderEdit, LabelSideEdit)):
            limit = 0.0
        elif isinstance(edit, LogoScaleEdit):
            limit = SCALE_TOLERANCE
        else:
            limit = tolerance
        checks.append(EditCheck(edit, distance, baseline, distance <= limit))
    return tuple(checks)
