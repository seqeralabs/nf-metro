"""Tests for the bundle-corner concentricity invariant.

Covers:

* Happy-path: every gallery fixture and example routes without a
  non-concentric wholesale bundle corner.
* Route-level positive/negative: hand-built bundles exercise the
  wholesale-vs-transition discriminator and the arc-centre test, so the
  invariant is shown to catch a real pinch rather than passing by accident.

The correctness check here is the one the corner-radius *source* ratchet
(``tests/test_corner_radius_ratchet.py``) explicitly cannot perform.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from nf_metro.layout.constants import CURVE_RADIUS, OFFSET_STEP
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.routing import (
    OffsetRegime,
    compute_station_offsets,
    route_edges,
)
from nf_metro.layout.routing.common import RoutedPath
from nf_metro.layout.routing.core import observe_route_edges
from nf_metro.layout.routing.invariants import (
    check_concentric_bundle_corners,
    check_fanout_lane_continuity,
    check_standard_source_bundle_corner_inputs,
)
from nf_metro.layout.routing.normalize import _size_concentric_cohorts
from nf_metro.parser.mermaid import parse_metro_mermaid_file
from nf_metro.parser.model import Edge

REPO_ROOT = Path(__file__).resolve().parent.parent
TOPOLOGIES = REPO_ROOT / "tests" / "fixtures" / "topologies"
FIXTURES = REPO_ROOT / "tests" / "fixtures"
EXAMPLES = REPO_ROOT / "examples"


def _gather_fixtures() -> list[Path]:
    paths: list[Path] = []
    paths.extend(sorted(TOPOLOGIES.glob("*.mmd")))
    paths.extend(sorted(FIXTURES.glob("*.mmd")))
    paths.extend(sorted(EXAMPLES.glob("*.mmd")))
    paths.extend(sorted((EXAMPLES / "topologies").glob("*.mmd")))
    return paths


@pytest.mark.parametrize(
    "path", _gather_fixtures(), ids=lambda p: p.relative_to(REPO_ROOT).as_posix()
)
def test_no_non_concentric_bundle_corners_in_gallery(path: Path) -> None:
    """Every shipped fixture must route with concentric wholesale corners.

    A handler that sizes a wholesale-translated bundle corner with a base
    or hand-signed radius (instead of the geometry-derived concentric one)
    surfaces here as a failing fixture, even when that radius traces to an
    approved helper and so slips past the source ratchet.
    """
    graph = parse_metro_mermaid_file(path)
    compute_layout(graph)
    offsets = compute_station_offsets(graph)
    routes = route_edges(graph, station_offsets=offsets)
    violations = check_concentric_bundle_corners(graph, routes, offsets)
    assert violations == [], (
        f"{path.name}: {len(violations)} non-concentric corner(s); "
        f"first: {violations[0].message() if violations else ''}"
    )
    standard_violations = check_standard_source_bundle_corner_inputs(routes, offsets)
    assert standard_violations == [], (
        f"{path.name}: {len(standard_violations)} non-standard source corner(s); "
        f"first: {standard_violations[0].message() if standard_violations else ''}"
    )


def test_source_seam_turns_are_concentric_across_destinations() -> None:
    """One planned exit bundle keeps one arc centre as its members split."""
    path = EXAMPLES / "topologies" / "merge_trunk_over_low_section.mmd"
    graph = parse_metro_mermaid_file(path)
    compute_layout(graph)
    offsets = compute_station_offsets(graph)
    routes = route_edges(graph, station_offsets=offsets)

    assert check_concentric_bundle_corners(graph, routes, offsets) == []
    source_turns = {
        route.line_id: route.curve_radii[route.exit_turn_segment_rank - 1]
        for route in routes
        if route.edge.source == "__junction_ingest__exit_right"
        and route.exit_turn_segment_rank is not None
        and route.curve_radii is not None
    }
    assert source_turns == {"flow": 14.0, "side": 10.0}


def test_cross_system_landing_corners_are_concentric_across_route_shapes() -> None:
    """One target landing cohort keeps one centre across distinct systems."""
    path = EXAMPLES / "topologies" / "convergent_offrow_exit_climb.mmd"
    graph = parse_metro_mermaid_file(path)
    compute_layout(graph)
    offsets = compute_station_offsets(graph)
    routes = route_edges(graph, station_offsets=offsets)
    landing = {
        route.line_id: route
        for route in routes
        if route.edge.target == "cnv_calling__entry_left"
        and route.line_id in {"other", "snvvcf"}
    }

    assert {line_id: len(route.points) for line_id, route in landing.items()} == {
        "other": 6,
        "snvvcf": 4,
    }
    centres = {}
    for line_id, route in landing.items():
        assert route.curve_radii is not None
        corner_x, corner_y = route.points[-2]
        radius = route.curve_radii[-1]
        centres[line_id] = (corner_x + radius, corner_y - radius)
    assert centres["other"] == pytest.approx((760.0, 372.0))
    assert centres["snvvcf"] == pytest.approx(centres["other"])
    assert {
        line_id: route.concentric_corner_offsets_by_segment[len(route.points) - 2][0]
        for line_id, route in landing.items()
    } == {"other": -4.0, "snvvcf": 0.0}
    assert {
        line_id: route.concentric_corner_bases_by_segment[len(route.points) - 2][0]
        for line_id, route in landing.items()
    } == {"other": 10.0, "snvvcf": 10.0}
    assert check_concentric_bundle_corners(graph, routes, offsets) == []


def test_short_planned_source_leads_share_a_clamp_safe_reference_radius() -> None:
    """A compact planned fan keeps one centre without moving its frozen axes.

    ``main`` and ``report`` leave ``__junction_fetch_ortho__exit_right`` on the
    lanes the lane plan gives them there and both turn down; the line on the
    upper lane is outside the turn, so it takes the larger radius, turns one
    lane further on, and shares the inner line's arc centre.
    """
    path = FIXTURES / "route_reservations" / "reportho.metro"
    graph = parse_metro_mermaid_file(path)
    compute_layout(graph)
    offsets = compute_station_offsets(graph)
    observation = observe_route_edges(graph, station_offsets=offsets)
    source_turns = {
        route.line_id: route
        for route in observation.routes
        if route.edge.source == "__junction_fetch_ortho__exit_right"
        and route.line_id in {"main", "report"}
    }
    outer, inner = sorted(
        source_turns, key=lambda line: source_turns[line].points[0][1]
    )
    assert all(
        route.points[2][1] > route.points[1][1] for route in source_turns.values()
    )

    radii = {}
    centres = {}
    for line_id, route in source_turns.items():
        assert route.curve_radii is not None
        radius = route.curve_radii[0]
        radii[line_id] = radius
        centres[line_id] = (
            route.points[1][0] - radius,
            route.points[1][1] + radius,
        )
    assert radii == {outer: 14.0, inner: 10.0}
    assert centres[outer] == pytest.approx(centres[inner])
    assert {
        line_id: route.concentric_corner_offsets_by_segment[1][0]
        for line_id, route in source_turns.items()
    } == {outer: 4.0, inner: 0.0}
    assert {
        line_id: route.concentric_corner_bases_by_segment[1][0]
        for line_id, route in source_turns.items()
    } == {outer: 10.0, inner: 10.0}
    lane_gap = source_turns[inner].points[0][1] - source_turns[outer].points[0][1]
    assert source_turns[outer].points[1][0] - source_turns[inner].points[1][0] == (
        pytest.approx(lane_gap)
    )
    incoming = {
        route.line_id: route
        for route in observation.routes
        if route.edge.target == "__junction_fetch_ortho__exit_right"
        and route.line_id in {"main", "report"}
    }
    assert all(
        incoming[line_id].points[-1] == source_turns[line_id].points[0]
        for line_id in source_turns
    )
    assert check_fanout_lane_continuity(observation.routes, graph) == []
    main = source_turns["main"]
    main_plan = next(
        plan
        for plan in observation.plan.member_geometry_plans
        if str(plan.id) == main.member_geometry_plan_id
    )
    assert tuple(main.points) == main_plan.points
    assert tuple(main.curve_radii or ()) == main_plan.curve_radii
    assert main.concentric_corner_offsets_by_segment == dict(
        main_plan.concentric_corner_offsets_by_segment
    )
    assert main.concentric_corner_bases_by_segment == dict(
        main_plan.concentric_corner_bases_by_segment
    )
    assert source_turns["report"].member_geometry_plan_id is None
    assert check_concentric_bundle_corners(graph, observation.routes, offsets) == []

    source_turns["main"].curve_radii[0] += 1.0
    assert check_concentric_bundle_corners(graph, observation.routes, offsets)

    moved = source_turns[inner]
    outer_y = source_turns[outer].points[0][1]
    moved.points[0] = (moved.points[0][0], outer_y)
    moved.points[1] = (moved.points[1][0], outer_y)
    assert check_fanout_lane_continuity(observation.routes, graph)


def test_unowned_short_leads_share_a_clamp_safe_radius() -> None:
    routes = [
        _route(
            "main",
            [(1073.5, 270.0), (1081.5, 270.0), (1081.5, 295.2), (1115.5, 295.2)],
            [10.0, 14.0],
            source="junction",
            target="main-target",
        ),
        _route(
            "report",
            [(1075.5, 266.0), (1085.5, 266.0), (1085.5, 492.0), (1105.5, 492.0)],
            [14.0, 10.0],
            source="junction",
            target="report-target",
        ),
    ]

    _size_concentric_cohorts(routes, CURVE_RADIUS, {}, OFFSET_STEP)

    assert [route.curve_radii[0] for route in routes if route.curve_radii] == [
        pytest.approx(6.0),
        pytest.approx(10.0),
    ]
    assert check_concentric_bundle_corners(None, routes, {}) == []


# ---------------------------------------------------------------------------
# Route-level positive/negative tests
# ---------------------------------------------------------------------------


def _route(
    line_id: str,
    points: list[tuple[float, float]],
    radii: list[float] | None = None,
    *,
    source: str = "__src__",
    target: str = "__tgt__",
    route_system_id: str | None = None,
) -> RoutedPath:
    """A bundled ``RoutedPath`` (shared src/tgt) with baked geometry."""
    return RoutedPath(
        edge=Edge(source=source, target=target, line_id=line_id),
        line_id=line_id,
        points=points,
        is_inter_section=True,
        offset_regime=OffsetRegime.BAKED,
        curve_radii=radii,
        route_system_id=route_system_id,
    )


# A down->right corner offset wholesale by (3, -3): the concentric radii are
# 10 (inner) and 7 (outer) so both arc centres land at (10, 90).
_CONCENTRIC_A = _route("a", [(0.0, 0.0), (0.0, 100.0), (50.0, 100.0)], [10.0])
_CONCENTRIC_B = _route("b", [(3.0, 0.0), (3.0, 97.0), (50.0, 97.0)], [7.0])


def test_concentric_wholesale_corner_passes() -> None:
    """A wholesale-translated corner with correctly nested radii is clean."""
    assert (
        check_concentric_bundle_corners(None, [_CONCENTRIC_A, _CONCENTRIC_B], {}) == []
    )


def test_non_concentric_wholesale_corner_is_caught() -> None:
    """The same geometry with a base (un-nested) outer radius pinches."""
    bad_b = _route("b", [(3.0, 0.0), (3.0, 97.0), (50.0, 97.0)], [10.0])
    violations = check_concentric_bundle_corners(None, [_CONCENTRIC_A, bad_b], {})
    assert len(violations) == 1
    assert violations[0].centre_spread > 1.0


def test_same_edge_corner_matches_across_different_waypoint_counts() -> None:
    """A semantic edge cohort does not require equal waypoint structure."""
    a = _route("a", [(0.0, 0.0), (0.0, 100.0), (50.0, 100.0)], [10.0])
    b = _route(
        "b",
        [(3.0, 0.0), (3.0, 40.0), (3.0, 97.0), (50.0, 97.0)],
        [0.0, 10.0],
    )

    violations = check_concentric_bundle_corners(None, [a, b], {})

    assert len(violations) == 1
    assert violations[0].edge_source == "__src__"
    assert violations[0].edge_target == "__tgt__"
    assert violations[0].centre_spread == pytest.approx(3.0 * 2**0.5)


def test_shared_target_corner_matches_across_route_systems() -> None:
    """A semantic landing cohort can span independently owned route systems."""
    a = _route(
        "a",
        [(0.0, 0.0), (0.0, 100.0), (50.0, 100.0)],
        [10.0],
        source="__source_a__",
        target="__landing__",
        route_system_id="system-a",
    )
    b = _route(
        "b",
        [(3.0, 0.0), (3.0, 97.0), (50.0, 97.0)],
        [10.0],
        source="__source_b__",
        target="__landing__",
        route_system_id="system-b",
    )

    violations = check_concentric_bundle_corners(None, [a, b], {})

    assert len(violations) == 1
    assert violations[0].edge_source == "target seam"
    assert violations[0].edge_target == "__landing__"
    assert violations[0].centre_spread == pytest.approx(3.0 * 2**0.5)


def test_non_concentric_source_seam_corner_is_caught_across_destinations() -> None:
    """A planned source bundle is one corner cohort across distinct targets."""
    a = _route("a", [(0.0, 0.0), (0.0, 100.0), (50.0, 100.0)], [10.0])
    b = _route(
        "b",
        [(3.0, 0.0), (3.0, 97.0), (50.0, 97.0)],
        [10.0],
        target="__other__",
    )
    for route in (a, b):
        route.exit_turn_plan_id = "plan"
        route.exit_turn_segment_rank = 1
    violations = check_concentric_bundle_corners(None, [a, b], {})
    assert len(violations) == 1
    assert violations[0].edge_source == "__src__"
    assert violations[0].edge_target == "source seam"


def test_planned_source_bundle_requires_standard_corner_inputs() -> None:
    """Missing source-turn radius metadata fails closed at the render guard."""
    a = _route("a", [(0.0, 0.0), (0.0, 100.0), (50.0, 100.0)], [10.0])
    b = _route("b", [(3.0, 0.0), (3.0, 97.0), (50.0, 97.0)], [7.0])
    for route, offset in ((a, 0.0), (b, 3.0)):
        route.exit_turn_plan_id = "plan"
        route.exit_turn_segment_rank = 1
        route.concentric_corner_offsets_by_segment = {1: (offset, None)}
        route.concentric_corner_bases_by_segment = {1: (10.0, None)}
    assert check_standard_source_bundle_corner_inputs([a, b], {}) == []

    b.concentric_corner_offsets_by_segment.clear()
    violations = check_standard_source_bundle_corner_inputs([a, b], {})
    assert len(violations) == 1
    assert "no complete standard radius calculation" in violations[0].message()


def test_transition_corner_with_one_pinned_leg_is_skipped() -> None:
    """A converging corner (vertical legs offset, horizontals coincident) is
    a transition, not a wholesale translation, so non-concentric is allowed.
    """
    a = _route(
        "a",
        [(0.0, 0.0), (0.0, 100.0), (50.0, 100.0)],
        [10.0],
        source="__source_a__",
        target="__landing__",
        route_system_id="system-a",
    )
    # b's vertical leg is offset 3px but both horizontals share y=100.
    b = _route(
        "b",
        [(3.0, 0.0), (3.0, 100.0), (50.0, 100.0)],
        [10.0],
        source="__source_b__",
        target="__landing__",
        route_system_id="system-b",
    )
    assert check_concentric_bundle_corners(None, [a, b], {}) == []


def test_diagonal_leg_is_not_a_corner() -> None:
    """A 45-degree diagonal leg carries no orthogonal corner to nest."""
    a = _route("a", [(0.0, 0.0), (100.0, 0.0), (130.0, 117.0), (180.0, 117.0)])
    b = _route("b", [(0.0, 3.0), (97.0, 3.0), (127.0, 120.0), (180.0, 120.0)])
    assert check_concentric_bundle_corners(None, [a, b], {}) == []


def test_single_line_bundle_is_skipped() -> None:
    """One line has no bundle-mate to be concentric with."""
    assert check_concentric_bundle_corners(None, [_CONCENTRIC_A], {}) == []


def _diagonal_lane(line_id: str, offset: float) -> RoutedPath:
    """A lane turning 45 degrees up, shifted *offset* outward of the turn."""
    corner = (100.0 + math.tan(math.radians(22.5)) * offset, 100.0 + offset)
    end = (
        corner[0] + 100 * math.cos(math.radians(45)),
        corner[1] - 100 * math.sin(math.radians(45)),
    )
    return _route(line_id, [(0.0, 100.0 + offset), corner, end], [10.0], source=line_id)


def test_separate_bundles_on_one_bisector_turn_apart() -> None:
    from nf_metro.layout.routing.normalize import _concentric_corner_cohorts

    routes = [
        _diagonal_lane("a1", 0.0),
        _diagonal_lane("a2", OFFSET_STEP),
        _diagonal_lane("b1", 10 * OFFSET_STEP),
        _diagonal_lane("b2", 11 * OFFSET_STEP),
    ]
    cohorts = _concentric_corner_cohorts(routes, {}, True, OFFSET_STEP)
    assert sorted(sorted(m.route.line_id for m in c.members) for c in cohorts) == [
        ["a1", "a2"],
        ["b1", "b2"],
    ]


def test_plan_sizing_leaves_an_unsized_route_unsized() -> None:
    """Plans record an unsized route's radii as ``None``, which later passes
    read as not handler-sized; only the final sizing may give it radii."""
    plan_routes = [_diagonal_lane("a", 0.0), _diagonal_lane("b", OFFSET_STEP)]
    plan_routes[1].curve_radii = None
    _size_concentric_cohorts(
        plan_routes, CURVE_RADIUS, {}, OFFSET_STEP, respect_owned_corners=False
    )
    assert plan_routes[1].curve_radii is None
    assert plan_routes[0].curve_radii == [10.0]

    final_routes = [_diagonal_lane("a", 0.0), _diagonal_lane("b", OFFSET_STEP)]
    final_routes[1].curve_radii = None
    _size_concentric_cohorts(final_routes, CURVE_RADIUS, {}, OFFSET_STEP)
    assert final_routes[1].curve_radii is not None
    assert final_routes[1].curve_radii[0] > CURVE_RADIUS


@pytest.mark.parametrize("radii", [[10.0, 7.0], [10.0, 3.0, 12.0], [0.0, 25.0]])
def test_corner_budget_is_the_largest_radius_resolve_leaves_unclamped(radii) -> None:
    from nf_metro.layout.routing.corners import (
        corner_radius_budget,
        resolve_curve_radius_at,
    )

    points = [(0.0, 0.0), (0.0, 40.0), (30.0, 40.0), (30.0, 90.0), (55.0, 90.0)]
    desired = (radii + [10.0, 10.0, 10.0])[:3]
    for index in range(3):
        budget = corner_radius_budget(points, desired, index)
        at_budget = list(desired)
        at_budget[index] = budget
        assert resolve_curve_radius_at(points, at_budget, index) == pytest.approx(
            budget
        )
        past = list(desired)
        past[index] = budget + 0.5
        assert resolve_curve_radius_at(points, past, index) < budget + 0.5


def test_fan_reanchor_lowers_its_reference_to_the_shortest_leg() -> None:
    """A fan whose innermost lane cannot reach the curve radius seats it at
    its leg budget instead, every lane keeping its concentric offset."""
    from nf_metro.layout.routing.normalize import _reanchor_concentric_corner_fans

    outer = _route("a", [(0.0, 0.0), (0.0, 100.0), (50.0, 100.0)], [10.0])
    inner = _route("b", [(3.0, 0.0), (3.0, 97.0), (11.0, 97.0)], [7.0])
    _reanchor_concentric_corner_fans([outer, inner], {}, CURVE_RADIUS)
    assert inner.curve_radii == [pytest.approx(8.0)]
    assert outer.curve_radii == [pytest.approx(11.0)]


def test_a_route_looping_back_alongside_itself_is_not_a_cohort() -> None:
    """Two corners of one route that happen to sit like neighbouring lanes
    are one line passing twice, not a bundle turning together."""
    from nf_metro.layout.routing.normalize import _concentric_corner_cohorts

    first = (100.0, 0.0)
    bisector = (math.sin(math.radians(22.5)), math.cos(math.radians(22.5)))
    second = (first[0] + 5 * bisector[0], first[1] + 5 * bisector[1])
    diagonal = (50 * math.cos(math.radians(45)), -50 * math.sin(math.radians(45)))
    loop = _route(
        "loop",
        [
            (0.0, 0.0),
            first,
            (first[0] + diagonal[0], first[1] + diagonal[1]),
            (300.0, first[1] + diagonal[1]),
            (300.0, 200.0),
            (-50.0, 200.0),
            (-50.0, second[1]),
            second,
            (second[0] + diagonal[0], second[1] + diagonal[1]),
        ],
    )
    assert _concentric_corner_cohorts([loop], {}, True, OFFSET_STEP) == []


def test_cohort_reference_keeps_the_largest_radius_a_lane_asks_for() -> None:
    """An inner lane already wider than the curve radius keeps its radius and
    the outer lane nests outside it."""
    inner, outer = _diagonal_lane("a", 0.0), _diagonal_lane("b", OFFSET_STEP)
    inner.curve_radii = [20.0]
    _size_concentric_cohorts([inner, outer], CURVE_RADIUS, {}, OFFSET_STEP)
    shift = OFFSET_STEP * math.tan(math.radians(22.5))
    assert inner.curve_radii == [pytest.approx(20.0)]
    assert outer.curve_radii == [pytest.approx(20.0 + shift)]


def test_coincident_corner_budget_counts_an_unsized_neighbour_at_the_base_radius() -> (
    None
):
    """A neighbouring corner a route holds no radius for draws at the base
    radius, so its share of the shared leg caps the coincident reference."""
    from nf_metro.layout.routing.normalize import _unify_coincident_corner_radii

    short = _route(
        "x",
        [(0.0, 0.0), (0.0, 100.0), (25.0, 100.0), (25.0, 200.0)],
        [20.0],
        target="short",
    )
    long = _route(
        "x", [(0.0, -50.0), (0.0, 100.0), (200.0, 100.0)], [20.0], target="long"
    )
    _unify_coincident_corner_radii([short, long])
    assert short.curve_radii == [pytest.approx(25.0 - CURVE_RADIUS)]
    assert long.curve_radii == [pytest.approx(25.0 - CURVE_RADIUS)]
