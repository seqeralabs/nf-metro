"""C3: a fanning junction's same-line bypass branches never run a near-miss pair.

A junction that fans one metro line out to several bypass targets runs the
span those branches share as ONE trunk, splitting only where each branch turns
into its port, or as separate bands at least a bundle clearance apart; never as
two parallel same-colour tracks just over an offset step apart.  The
:class:`FanCorridor` pins one shared below-row bypass band per fanning junction
(the deepest sibling's ``bypass_bottom_y``) for the bypass handler.

Covers ``longread_variant_calling`` and ``convergent_offrow_exit_climb``, whose
SV-VCF bypass fans each run two clear bands.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nf_metro.layout.constants import (
    BUNDLE_TO_BUNDLE_CLEARANCE,
    COORD_TOLERANCE,
    DEFAULT_LINE_WIDTH,
    graph_offset_step,
)
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.routing import compute_station_offsets, route_edges
from nf_metro.layout.routing.common import (
    HTrunkSeg,
    RoutedPath,
    iter_horizontal_trunks,
)
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import MetroGraph

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = REPO_ROOT / "examples"

FIXTURES = [
    "longread_variant_calling.mmd",
    "topologies/convergent_offrow_exit_climb.mmd",
]


def _routes(path: Path) -> tuple[MetroGraph, list[RoutedPath]]:
    graph = parse_metro_mermaid(path.read_text())
    compute_layout(graph)
    offsets = compute_station_offsets(graph)
    return graph, route_edges(graph, station_offsets=offsets)


def _shared_span_legs(
    routes: list[RoutedPath],
) -> dict[tuple[str, str], list[tuple[RoutedPath, int, float]]]:
    """Each ``(source, line)`` group of inter-section horizontal trunks whose
    x-spans overlap (a span the branches genuinely share), as
    ``(route, waypoint index, y)``."""
    legs: dict[tuple[str, str], list[tuple[RoutedPath, int, HTrunkSeg]]] = {}
    for rp in routes:
        if not rp.is_inter_section:
            continue
        for k, seg in iter_horizontal_trunks(rp):
            legs.setdefault((rp.edge.source, rp.line_id), []).append((rp, k, seg))

    groups: dict[tuple[str, str], list[tuple[RoutedPath, int, float]]] = {}
    for key, members in legs.items():
        if len(members) < 2:
            continue
        lo = max(seg.x_lo for _rp, _k, seg in members)
        hi = min(seg.x_hi for _rp, _k, seg in members)
        if hi - lo <= COORD_TOLERANCE:
            continue
        groups[key] = sorted(
            ((rp, k, seg.y) for rp, k, seg in members), key=lambda item: item[2]
        )
    return groups


def _near_miss_bands(routes: list[RoutedPath], step: float) -> list[str]:
    """Shared spans that one line traverses on two bands more than one offset
    step and less than a bundle clearance apart."""
    found = []
    clearance = BUNDLE_TO_BUNDLE_CLEARANCE - COORD_TOLERANCE
    for (source, line), members in _shared_span_legs(routes).items():
        ys = [y for _rp, _k, y in members]
        for upper, lower in zip(ys, ys[1:]):
            gap = lower - upper
            if step + COORD_TOLERANCE < gap < clearance:
                found.append(
                    f"line '{line}' from '{source}' traverses a shared span on "
                    f"bands {gap:.1f}px apart"
                )
    return found


@pytest.mark.parametrize("fixture", FIXTURES)
def test_same_line_bypass_fans_share_one_band(fixture: str) -> None:
    """Same-line bypass fan branches sharing an x-span run it on one band, or
    on bands at least a bundle clearance apart: never a near-miss pair of
    parallel same-colour tracks."""
    graph, routes = _routes(EXAMPLES / fixture)
    step = graph_offset_step(graph, DEFAULT_LINE_WIDTH)
    assert _shared_span_legs(routes)
    assert _near_miss_bands(routes, step) == []


@pytest.mark.parametrize("fixture", FIXTURES)
def test_checker_rejects_a_near_miss_band(fixture: str) -> None:
    """The check is not vacuous: moving one branch of a shared span to a band
    one and a half offset steps from its sibling's is a near miss it names."""
    graph, routes = _routes(EXAMPLES / fixture)
    step = graph_offset_step(graph, DEFAULT_LINE_WIDTH)
    (upper, _k, upper_y), (lower, k, _y) = next(
        iter(_shared_span_legs(routes).values())
    )[:2]
    planted = upper_y + 1.5 * step
    for index in (k, k + 1):
        lower.points[index] = (lower.points[index][0], planted)
    assert _near_miss_bands(routes, step)
