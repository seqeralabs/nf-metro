"""A convergence trunk whose trial lane lies on a member run of its own bundle.

``qc``'s return trunk to Export and ``merge``'s skip to Summarise share the
corridor under Annotate, and both trial lanes land on its floor.  Above
``merge`` the trunk crosses only ``merge``'s rise into Summarise; below it, both
``qc`` descents into the trunk cross ``merge``'s run.  The floor is the box-edge
clearance under Annotate, so the trunk can only take the cheaper side if
``merge`` yields it the floor.
"""

from __future__ import annotations

import itertools
import warnings
from collections.abc import Mapping
from pathlib import Path

import pytest

from nf_metro.api import RenderConfig, prepare_graph, render_graph_result
from nf_metro.layout.constants import (
    COORD_TOLERANCE,
    COORD_TOLERANCE_FINE,
    INTER_ROW_EDGE_CLEARANCE,
    graph_offset_step,
)
from nf_metro.layout.route_plan import DemandAxis
from nf_metro.layout.routing.common import segments_properly_cross
from nf_metro.parser.model import MetroGraph
from nf_metro.render.plan import RenderPlan
from nf_metro.render.svg import build_observed_render_plan
from nf_metro.themes import resolve_theme

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "examples" / "topologies" / "return_trunk_over_member_run.mmd"

LAYOUT_OPTIONS = pytest.mark.parametrize(
    "layout_options",
    [None, {"track_gap": 3}],
    ids=["default", "track_gap_3"],
)


def _render(
    layout_options: Mapping[str, object] | None,
) -> tuple[MetroGraph, RenderPlan]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(
            FIXTURE.read_text(),
            source_dir=str(FIXTURE.parent),
            layout_options=layout_options,
        )
        result = render_graph_result(
            graph, resolve_theme(graph, "light"), RenderConfig()
        )
    return graph, result.plan


def _crossing_count(plan: RenderPlan) -> int:
    polylines = list(zip(plan.routes, plan.route_polylines, strict=True))
    return sum(
        segments_properly_cross(a, b, c, d, reject_collinear_touch=False) is not None
        for (ra, pa), (rb, pb) in itertools.combinations(polylines, 2)
        if ra.line_id != rb.line_id
        for a, b in itertools.pairwise(pa)
        for c, d in itertools.pairwise(pb)
    )


@LAYOUT_OPTIONS
def test_trunk_takes_the_side_its_feeders_cross_least(
    layout_options: Mapping[str, object] | None,
) -> None:
    _graph, plan = _render(layout_options)
    # qc's three legs cross merge's row track; merge's rise crosses the trunk.
    assert _crossing_count(plan) <= 4


@LAYOUT_OPTIONS
def test_corridor_runs_keep_the_box_edge_clearance_under_annotate(
    layout_options: Mapping[str, object] | None,
) -> None:
    graph, plan = _render(layout_options)
    section = graph.sections["annotate"]
    left, right = section.bbox_x, section.bbox_x + section.bbox_w
    bottom = section.bbox_y + section.bbox_h
    under = [
        (route.line_id, a[1])
        for route, points in zip(plan.routes, plan.route_polylines, strict=True)
        for a, b in itertools.pairwise(points)
        if abs(a[1] - b[1]) <= COORD_TOLERANCE
        and a[1] > bottom
        and min(a[0], b[0]) < right
        and max(a[0], b[0]) > left
    ]
    assert {line_id for line_id, _y in under} == {"qc", "merge"}
    assert [
        (line_id, y)
        for line_id, y in under
        if y - bottom < INTER_ROW_EDGE_CLEARANCE - COORD_TOLERANCE
    ] == []


@pytest.mark.parametrize(
    ("relative_path", "trunk_lines"),
    [
        ("tests/data/coincident_trunk/member_yields_stated_trunk.mmd", {"m0"}),
    ],
)
def test_member_yields_only_a_lane_a_plan_states_as_its_trunk(
    relative_path: str,
    trunk_lines: set[str],
) -> None:
    """``m1``'s member run passes the lane ``m0``'s convergence plan states as
    its trunk, so ``m0`` alone rides that lane and every other line's run along
    the trunk stands at least one offset step off it."""
    path = ROOT / relative_path
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
        observed = build_observed_render_plan(graph, resolve_theme(graph, "light"))
    step = graph_offset_step(graph)
    (trunk,) = (
        plan.trunk_axis
        for plan in observed.route_plan.convergence_plans
        if plan.trunk_axis is not None
    )
    assert trunk.axis is DemandAxis.X
    beside: dict[str, float] = {}
    for route in observed.plan.routes:
        for a, b in itertools.pairwise(route.points):
            if (
                abs(a[1] - b[1]) > COORD_TOLERANCE
                or min(a[0], b[0]) >= trunk.extent_end - COORD_TOLERANCE
                or max(a[0], b[0]) <= trunk.extent_start + COORD_TOLERANCE
            ):
                continue
            off = abs(a[1] - trunk.coordinate)
            beside[route.line_id] = min(off, beside.get(route.line_id, off))
    riders = {line for line, off in beside.items() if off <= COORD_TOLERANCE_FINE}
    assert riders == trunk_lines
    assert "m1" in beside
    assert all(
        off >= step - COORD_TOLERANCE_FINE
        for line, off in beside.items()
        if line not in trunk_lines
    )
