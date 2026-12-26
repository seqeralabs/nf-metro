"""Record routes turning together draw their arcs about one centre.

``check_record_corner_concentricity`` finds each arc centre from the drawn
stroke (where the leg normals at its tangent points meet) and pairs corners by
the drawn legs alone, so a corner sizer that puts one lane a pixel off cannot
vouch for itself.  The guard runs in every render, so every corpus map that
draws passes it; these tests show it is not vacuous.
"""

from __future__ import annotations

import re
import warnings
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import curve_abort_softened

import nf_metro.layout.routing.normalize as normalize
from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout.pass_metrics import active_curve_radius
from nf_metro.layout.phases.guards import FoldThresholdError
from nf_metro.layout.routing.invariants import (
    CurveInvariantError,
    check_record_corner_concentricity,
)
from nf_metro.render.svg import build_render_plan

ROOT = Path(__file__).resolve().parent.parent

PLANT_MAPS = (
    ROOT / "examples" / "topologies" / "same_line_fan_distinct_descent.mmd",
    ROOT / "examples" / "differentialabundance.mmd",
    ROOT / "examples" / "genomeassembly.mmd",
    ROOT / "examples" / "topologies" / "fan_in_merge.mmd",
)


def _spreads(path: Path) -> list:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
        plan = build_render_plan(graph, resolve_theme(graph))
    return check_record_corner_concentricity(
        plan.graph,
        plan.routes,
        plan.route_polylines,
        plan.route_curve_radii,
        active_curve_radius(),
    )


def _outer_lanes_one_pixel_wide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every lane but a cohort's reference drawn 1 px wider than its share of
    the cohort's centre, inside the cohort sizer only."""
    exact: Callable[..., float] = normalize.reference_anchored_radius
    size = normalize._size_cohort

    def planted(shift: float, reference: float, **kwargs: float) -> float:
        return exact(shift, reference, **kwargs) + (1.0 if shift > 0 else 0.0)

    def sized_with_the_plant(*args: object, **kwargs: object) -> bool:
        monkeypatch.setattr(normalize, "reference_anchored_radius", planted)
        try:
            return size(*args, **kwargs)
        finally:
            monkeypatch.setattr(normalize, "reference_anchored_radius", exact)

    monkeypatch.setattr(normalize, "_size_cohort", sized_with_the_plant)


@pytest.mark.parametrize("path", PLANT_MAPS, ids=lambda path: path.stem)
def test_a_lane_sized_one_pixel_off_its_cohort_centre_aborts_the_render(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _spreads(path) == []

    _outer_lanes_one_pixel_wide(monkeypatch)
    # Softening the render curve check leaves this guard the only one that can
    # refuse the planted corners.
    with (
        curve_abort_softened(),
        pytest.raises((CurveInvariantError, FoldThresholdError)) as raised,
    ):
        _spreads(path)

    cause = raised.value
    if isinstance(cause, FoldThresholdError):
        cause = cause.__cause__
    assert isinstance(cause, CurveInvariantError)
    assert str(cause).startswith("non-concentric record corner")
    assert re.search(r"centres stand (1\.[4-9]|[2-9])", str(cause))
