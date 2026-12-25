"""Tests for the same-line parallel-run invariant.

A single metro line that fans out from one source to several targets (or
converges on one port from several feeds) must travel the span its branches
share as ONE trunk, splitting only where each branch turns off.  When the
branches instead descend in adjacent offset slots they render as two parallel
same-colour tracks that read as two distinct routes.

Covers:

* Happy-path: every gallery fixture and example routes with no same-line
  parallel descent.
* Targeted: ``variantbenchmarking`` / ``variantbenchmarking_auto`` (the
  reported defect) route their ``test`` and ``truth`` fans as single trunks.
* Meaningfulness: a descent planted one pitch beside its same-line mate
  fires the checker on the reported fixtures, so the invariant genuinely
  encodes the bug.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nf_metro.layout.constants import OFFSET_STEP
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.routing import compute_station_offsets, route_edges
from nf_metro.layout.routing.invariants import (
    check_no_same_line_parallel_descents,
)
from nf_metro.parser.mermaid import parse_metro_mermaid_file

REPO_ROOT = Path(__file__).resolve().parent.parent
TOPOLOGIES = REPO_ROOT / "tests" / "fixtures" / "topologies"
EXAMPLES = REPO_ROOT / "examples"


def _gather_fixtures() -> list[Path]:
    paths: list[Path] = []
    paths.extend(sorted(TOPOLOGIES.glob("*.mmd")))
    paths.extend(sorted(EXAMPLES.glob("*.mmd")))
    return paths


def _route(path: Path):
    graph = parse_metro_mermaid_file(path)
    compute_layout(graph)
    offsets = compute_station_offsets(graph)
    routes = route_edges(graph, station_offsets=offsets)
    return graph, routes, offsets


@pytest.mark.parametrize(
    "path", _gather_fixtures(), ids=lambda p: p.relative_to(REPO_ROOT).as_posix()
)
def test_no_same_line_parallel_descents_in_gallery(path: Path) -> None:
    """Every shipped topology and example routes without a same-line line
    descending as two parallel adjacent tracks."""
    graph, routes, offsets = _route(path)
    violations = check_no_same_line_parallel_descents(graph, routes, offsets)
    assert not violations, "\n".join(v.message() for v in violations)


@pytest.mark.parametrize(
    "fixture",
    ["variantbenchmarking.mmd", "variantbenchmarking_auto.mmd"],
)
def test_variantbenchmarking_fans_are_single_trunks(fixture: str) -> None:
    """The reported fan-out/fan-in duplications route as single trunks."""
    graph, routes, offsets = _route(EXAMPLES / fixture)
    violations = check_no_same_line_parallel_descents(graph, routes, offsets)
    assert not violations, "\n".join(v.message() for v in violations)


def _shift_vertical(route, index: int, dx: float) -> None:
    """Move *route*'s vertical segment *index* sideways by *dx*."""
    points = list(route.points)
    (x0, y0), (x1, y1) = points[index], points[index + 1]
    assert x0 == x1 and y0 != y1, f"segment {index} is not vertical"
    points[index] = (x0 + dx, y0)
    points[index + 1] = (x1 + dx, y1)
    route.points = points


@pytest.mark.parametrize(
    "fixture",
    ["variantbenchmarking.mmd", "variantbenchmarking_auto.mmd"],
)
def test_checker_fires_on_a_planted_parallel_descent(fixture: str) -> None:
    """``test`` fans out of the filtering junction down one descent to
    Benchmarking and the truth set; moving the truth-set branch one bundle
    pitch aside draws the doubled track the invariant exists to catch, proving
    the check is not vacuous."""
    graph, routes, offsets = _route(EXAMPLES / fixture)
    assert not check_no_same_line_parallel_descents(graph, routes, offsets)
    (feed,) = [
        route
        for route in routes
        if route.edge.source == "__junction_filtering__exit_right"
        and route.edge.target.startswith("ensembl_truth__")
        and route.line_id == "test"
    ]
    _shift_vertical(feed, 1, -OFFSET_STEP)
    violations = check_no_same_line_parallel_descents(graph, routes, offsets)
    assert [violation.line_id for violation in violations] == ["test"]
