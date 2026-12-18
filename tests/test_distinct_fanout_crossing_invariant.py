"""Tests for the distinct-line fan-out divergence invariant.

When distinct lines leave one section through a shared exit junction and drop to
different columns on another row, they should descend as one concentric bundle
and split only where each line peels into its target.  The near line peeling
onto the wrong side of the descent, or a lead-in Y order out of phase with the
descent X order, makes the two colours cross in open space instead of running
parallel (issue #719).

Covers:

* Corpus: ``test_strict_render_gate.py`` holds every shipped map to this
  check on the drawn routes.
* Meaningfulness: a crossing planted at the routed-geometry boundary fires the
  checker, independent of the production phase that prevents it.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from nf_metro.layout.engine import compute_layout
from nf_metro.layout.routing import compute_station_offsets, route_edges
from nf_metro.layout.routing.invariants import (
    check_no_distinct_line_fanout_crossing,
)
from nf_metro.parser.mermaid import parse_metro_mermaid_file

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = REPO_ROOT / "examples"
EXAMPLE_TOPOLOGIES = EXAMPLES / "topologies"


def _route(path: Path):
    graph = parse_metro_mermaid_file(path)
    compute_layout(graph)
    offsets = compute_station_offsets(graph)
    routes = route_edges(graph, station_offsets=offsets)
    return graph, routes, offsets


def test_checker_fires_when_clean_divergence_routes_cross() -> None:
    """A crossing planted at the routed-geometry boundary is rejected."""
    graph, routes, offsets = _route(EXAMPLE_TOPOLOGIES / "dogleg_twoline_fanout.mmd")
    assert not check_no_distinct_line_fanout_crossing(graph, routes, offsets)

    corrupted = [replace(route, points=list(route.points)) for route in routes]
    near = next(
        route
        for route in corrupted
        if route.line_id == "to_src" and route.edge.source in graph.junction_ids
    )
    far = next(
        route
        for route in corrupted
        if route.line_id == "to_new" and route.edge.source in graph.junction_ids
    )
    crossing_x = near.points[1][0]
    turn_x = (far.points[0][0] + crossing_x) / 2
    far.points[1] = (turn_x, far.points[1][1])
    far.points[2] = (turn_x, far.points[2][1])

    violations = check_no_distinct_line_fanout_crossing(graph, corrupted, offsets)
    assert violations, "expected the planted distinct fan-out crossing"
    assert any(
        {violation.line_a, violation.line_b} == {"to_src", "to_new"}
        for violation in violations
    )
