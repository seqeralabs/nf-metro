"""The U-shaped bypass route is built via a centreline + the bundle builder.

``_route_bypass`` describes the down -> across -> up loop as a centreline through
the two gap channels and fans it with ``build_tapered_bundle`` rather than
assembling per-line ``points`` by hand, so every lane is a wholesale translation
of one centreline and no arc on the inside of a deep fan draws below the floor
radius.

These tests pin that on the fixtures whose bypasses run the deepest fans
(``funcprofiler_upstream`` fans eight lines, ``bypass_gap2_rightward_overflow``,
``bypass_leftward_overflow`` and ``upward_bypass`` seven) alongside the tapering
cases where the two gaps carry different line counts.  ``bypass_leftward_overflow``
is a reverse-flow (right-to-left) bypass: its trunk leads out leftward, the mirror
of every other fixture, so the concentric order and corner radii must follow the
trunk's travel direction rather than a fixed rightward assumption.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nf_metro.layout.constants import CURVE_RADIUS
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.routing import (
    OffsetRegime,
    compute_station_offsets,
    route_edges,
)
from nf_metro.layout.routing.invariants import (
    assert_render_curve_invariants,
    check_bundle_order_preserved,
    drawn_corner_radii,
)
from nf_metro.parser.mermaid import parse_metro_mermaid

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = REPO_ROOT / "examples"

# Fixtures whose inter-section routing exercises the U-shaped bypass: deep
# uniform fans (where a sub-base inner radius would surface) and tapering loops
# whose two gaps carry different line counts.
BYPASS_FIXTURES = [
    EXAMPLES / "topologies" / "funcprofiler_upstream.mmd",
    EXAMPLES / "topologies" / "bypass_gap2_rightward_overflow.mmd",
    EXAMPLES / "topologies" / "bypass_leftward_overflow.mmd",
    EXAMPLES / "topologies" / "upward_bypass.mmd",
    EXAMPLES / "topologies" / "fan_in_merge.mmd",
    EXAMPLES / "longread_variant_calling.mmd",
    EXAMPLES / "differentialabundance.mmd",
]


def _route(path: Path):
    graph = parse_metro_mermaid(path.read_text())
    compute_layout(graph)
    offsets = compute_station_offsets(graph)
    routes = route_edges(graph, station_offsets=offsets)
    return graph, offsets, routes


def _bypass_routes(routes):
    """Inter-section routes shaped as a U: six waypoints, four corners."""
    return [r for r in routes if r.is_inter_section and len(r.points) == 6]


@pytest.mark.parametrize("path", BYPASS_FIXTURES, ids=lambda p: p.stem)
def test_bypass_corners_are_concentric_and_unflipped(path: Path) -> None:
    graph, offsets, routes = _route(path)
    assert check_bundle_order_preserved(routes) == []
    assert_render_curve_invariants(graph, routes, offsets)


@pytest.mark.parametrize("path", BYPASS_FIXTURES, ids=lambda p: p.stem)
def test_bypass_corner_radii_anchored_at_floor(path: Path) -> None:
    """Every U-shaped bypass corner sits at or above the floor radius.

    The innermost line of each nested corner takes ``CURVE_RADIUS``, so no
    inside-of-turn arc of a deep fan falls below it.
    """
    graph, offsets, routes = _route(path)
    drawn = drawn_corner_radii(graph, routes, offsets)
    bypasses = _bypass_routes(routes)
    assert bypasses, f"{path.stem}: expected at least one U-shaped bypass route"
    offenders = [
        (r.edge.source, r.edge.target, r.line_id, drawn[id(r)])
        for r in bypasses
        if any(radius < CURVE_RADIUS - 0.01 for radius in drawn[id(r)])
    ]
    assert not offenders, f"{path.stem}: bypass corners below the floor: {offenders}"


@pytest.mark.parametrize("path", BYPASS_FIXTURES, ids=lambda p: p.stem)
def test_bypass_routes_are_offset_baked(path: Path) -> None:
    _graph, _offsets, routes = _route(path)
    bypasses = _bypass_routes(routes)
    assert bypasses, f"{path.stem}: expected at least one U-shaped bypass route"
    assert all(r.offset_regime is OffsetRegime.BAKED for r in bypasses)


def test_single_line_bypass_descent_turns_tight() -> None:
    """A line that peels off and descends a gap alone turns at the floor radius.

    The QC line in ``bypass_fan_in_outer_slot`` shares a five-line junction fan
    at its lead-in but descends the gap on its own, so its descent corners
    (lead-in turn and the turn into the below-row traverse) must take the
    single-line floor radius.  Anchoring them on the wider junction fan rather
    than the gap's own one-line channel would sweep the lone line wide.
    """
    path = EXAMPLES / "topologies" / "bypass_fan_in_outer_slot.mmd"
    graph, offsets, routes = _route(path)
    qc = next(r for r in _bypass_routes(routes) if r.line_id == "qc")
    radii = drawn_corner_radii(graph, routes, offsets)[id(qc)]
    # radii[0:2] are the two source-side (gap1 descent) corners.
    assert radii[0] == pytest.approx(CURVE_RADIUS, abs=0.01)
    assert radii[1] == pytest.approx(CURVE_RADIUS, abs=0.01)


def test_fan_in_merge_target_corners_share_arc_centres() -> None:
    """The two target-side bends of a tapered U remain concentric."""
    path = EXAMPLES / "topologies" / "fan_in_merge.mmd"
    graph, offsets, routes = _route(path)
    drawn = drawn_corner_radii(graph, routes, offsets)
    target_routes = {
        route.line_id: route
        for route in _bypass_routes(routes)
        if route.edge.source == "__junction_source__exit_right"
        and route.edge.target in {"sink__entry_left", "__merge_sink__entry_left__main"}
    }

    assert set(target_routes) == {"main", "aux"}
    centres: dict[str, tuple[tuple[float, float], tuple[float, float]]] = {}
    for line_id, route in target_routes.items():
        lower_x, lower_y = route.points[3]
        upper_x, upper_y = route.points[4]
        lower_radius, upper_radius = drawn[id(route)][2:]
        centres[line_id] = (
            (lower_x - lower_radius, lower_y - lower_radius),
            (upper_x + upper_radius, upper_y + upper_radius),
        )

    assert centres["main"][0] == pytest.approx(centres["aux"][0])
    assert centres["main"][1] == pytest.approx(centres["aux"][1])
