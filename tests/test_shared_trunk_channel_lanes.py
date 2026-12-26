"""A route system decides the lanes of a channel two of its trunks would share.

Each convergence plan reads its trunk coordinate from a trial route produced with
no knowledge of its siblings, so two plans of one system taking the same channel
derive the same coordinate.  The decision belongs to the system: it lanes them by
``cotravelling_lane_clearance``, which separates a line from its own return leg by
a turn radius and fuses two trunks running the same way onto one stroke.

The same clearance bounds the other side of the decision.  Runs that co-travel a
corridor toward one local destination are lanes of one bundle, so a trial
coordinate leaving them further apart than their pitch is packed back onto it,
against a sibling trunk or against a frozen member run already in the corridor.
"""

from __future__ import annotations

import warnings
from itertools import combinations
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout.constants import (
    COORD_TOLERANCE,
    CURVE_RADIUS,
    OFFSET_STEP,
    graph_offset_step,
)
from nf_metro.layout.geometry import cotravelling_lane_clearance
from nf_metro.layout.route_plan import (
    ConvergenceDisposition,
    ConvergencePlan,
    ConvergenceTrunkAxis,
    RoutePlan,
    RouteSystemId,
)
from nf_metro.render.svg import build_observed_render_plan

ROOT = Path(__file__).parents[1]

# Fixtures whose route systems carry more than one convergence trunk: one pair
# that counter-runs and has to be laned, and two that co-travel and have to stay
# fused.
SHARED_CHANNEL_FIXTURES = (
    ROOT / "examples" / "topologies" / "merge_around_below_leftmost.mmd",
    ROOT / "examples" / "topologies" / "fan_in_merge.mmd",
    ROOT / "examples" / "guide" / "03b_fan_in_merge.mmd",
)

LANE_CLEARANCE = cotravelling_lane_clearance(
    same_line=True, counter_running=True, curve_radius=CURVE_RADIUS
)


def _published_plan(path: Path) -> RoutePlan:
    """The route plan *path* publishes through the render chokepoint."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
        plan = build_observed_render_plan(graph, resolve_theme(graph)).route_plan
    assert plan is not None
    return plan


def _systems_with_shared_trunks(
    path: Path,
) -> dict[str, list[ConvergencePlan]]:
    """*path*'s route systems that converge more than once, by system."""
    plan = _published_plan(path)
    by_system: dict[str, list[ConvergencePlan]] = {}
    for item in plan.convergence_plans:
        by_system.setdefault(str(item.system_id), []).append(item)
    return {key: items for key, items in by_system.items() if len(items) > 1}


def _overlap(first: ConvergenceTrunkAxis, second: ConvergenceTrunkAxis) -> float:
    return min(first.extent_end, second.extent_end) - max(
        first.extent_start, second.extent_start
    )


@pytest.mark.parametrize(
    "path", SHARED_CHANNEL_FIXTURES, ids=lambda item: Path(item).stem
)
def test_one_system_lanes_the_trunk_channel_its_plans_share(path: Path) -> None:
    systems = _systems_with_shared_trunks(path)
    assert systems, f"{path.name} publishes no system that converges twice"
    for plans in systems.values():
        assert {item.disposition for item in plans} == {
            ConvergenceDisposition.PLANNED
        }, "a shared trunk channel is a decision the system makes, not one it declines"
        axes = [item.trunk_axis for item in plans if item.trunk_axis is not None]
        for first, second in combinations(axes, 2):
            if first.axis is not second.axis or _overlap(first, second) <= (
                COORD_TOLERANCE
            ):
                continue
            separation = abs(first.coordinate - second.coordinate)
            if first.direction is second.direction:
                assert separation <= COORD_TOLERANCE, (
                    "trunks running one way along one channel draw one stroke"
                )
            else:
                assert separation >= LANE_CLEARANCE, (
                    f"a line and its return leg need {LANE_CLEARANCE}px between "
                    f"their lanes, not {separation}px"
                )


def _member_interior_runs(
    plan: RoutePlan, system_id: RouteSystemId
) -> list[tuple[float, float, float]]:
    """Every horizontal run *system_id*'s members hold between two turns."""
    runs: list[tuple[float, float, float]] = []
    for member in plan.member_geometry_plans:
        if member.system_id != system_id:
            continue
        points = member.points
        for rank in range(1, len(points) - 2):
            start, end = points[rank], points[rank + 1]
            before, after = points[rank - 1], points[rank + 2]
            if (
                abs(start[1] - end[1]) > COORD_TOLERANCE
                or abs(start[0] - end[0]) <= COORD_TOLERANCE
                or abs(before[0] - start[0]) > COORD_TOLERANCE
                or abs(after[0] - end[0]) > COORD_TOLERANCE
            ):
                continue
            runs.append((start[1], min(start[0], end[0]), max(start[0], end[0])))
    return runs


def test_distinct_line_trunks_heading_off_one_junction_hold_bundle_pitch() -> None:
    """Two trunks fed by the same junctions travel their gap as one bundle.

    They part only at the far end, where each turns off to its own target, so a
    trial coordinate that leaves them a whole bundle apart reads as two separate
    corridors crossing the map rather than one bundle of two lines.
    """
    plan = _published_plan(
        ROOT / "examples" / "topologies" / "exit_run_three_drop_columns.mmd"
    )
    trunks = {
        item.line_ids: item.trunk_axis
        for item in plan.convergence_plans
        if item.trunk_axis is not None
    }
    sheets, report = trunks[("sheets",)], trunks[("report",)]

    assert sheets.direction is report.direction
    assert abs(sheets.coordinate - report.coordinate) == pytest.approx(OFFSET_STEP)


def test_a_trunk_returning_to_an_entry_port_joins_the_member_run_already_there() -> (
    None
):
    """A trunk and a frozen member both ending at one entry port draw one stroke.

    The member's geometry is settled before the trunk's channel is decided, so
    the coordinate it holds is the one the trunk has to meet rather than a second
    lane for the same line to run in.
    """
    plan = _published_plan(ROOT / "examples" / "topologies" / "merge_right_entry.mmd")
    trunk = next(item for item in plan.convergence_plans if item.trunk_axis is not None)
    axis = trunk.trunk_axis
    assert axis is not None

    shared = [
        run
        for run in _member_interior_runs(plan, trunk.system_id)
        if min(run[2], axis.extent_end) - max(run[1], axis.extent_start) > CURVE_RADIUS
    ]
    assert shared, "the fixture no longer routes a member through the trunk's corridor"
    for coordinate, _lo, _hi in shared:
        assert coordinate == pytest.approx(axis.coordinate)


def test_a_trunk_packs_onto_a_distinct_line_run_at_the_graphs_own_pitch() -> None:
    """A narrowed stroke nests a bundle's lanes closer, and packing follows it.

    At ``stroke_scale: 0.5`` genomeassembly's ``assemblies`` trunk shares its
    corridor and carriers with the frozen ``hic_reads`` member, so the two are
    lanes of one bundle held the graph's own step apart.
    """
    path = ROOT / "examples" / "genomeassembly.mmd"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(
            path.read_text(),
            source_dir=str(path.parent),
            layout_options={"stroke_scale": 0.5},
        )
        plan = build_observed_render_plan(graph, resolve_theme(graph)).route_plan
    assert plan is not None
    step = graph_offset_step(graph)
    assert step != OFFSET_STEP
    trunk = next(
        item.trunk_axis
        for item in plan.convergence_plans
        if item.line_ids == ("assemblies",)
        and item.trunk_axis is not None
        and "scaffolding__entry_left" in item.target_entry_port_ids
    )
    (member_run,) = (
        run
        for member in plan.member_geometry_plans
        if member.edge.line_id == "hic_reads"
        and member.edge.target == "scaffolding__entry_left"
        for run in zip(member.points[1:-2], member.points[2:-1], strict=True)
        if run[0][1] == run[1][1]
    )

    assert member_run[0][1] - trunk.coordinate == pytest.approx(step)
