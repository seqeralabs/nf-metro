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

import nf_metro.layout.routing.context as routing_context
from nf_metro.layout.constants import (
    BUNDLE_TO_BUNDLE_CLEARANCE,
    COORD_TOLERANCE,
    DEFAULT_LINE_WIDTH,
    graph_offset_step,
)
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.routing import compute_station_offsets, route_edges
from nf_metro.layout.routing.common import iter_horizontal_trunks
from nf_metro.parser.mermaid import parse_metro_mermaid

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = REPO_ROOT / "examples"

FIXTURES = [
    "longread_variant_calling.mmd",
    "topologies/convergent_offrow_exit_climb.mmd",
]


def _same_line_traverse_ys(path: Path) -> list[tuple[str, str, list[float]]]:
    """Sorted traverse Ys of each ``(source, line)`` group of overlapping legs.

    Groups every inter-section horizontal trunk by its source junction and line
    and keeps only groups whose x-spans overlap (a span the branches genuinely
    share).
    """
    graph = parse_metro_mermaid(path.read_text())
    compute_layout(graph)
    offsets = compute_station_offsets(graph)
    routes = route_edges(graph, station_offsets=offsets)

    legs: dict[tuple[str, str], list[tuple[float, float, float]]] = {}
    for rp in routes:
        if not rp.is_inter_section:
            continue
        for _k, seg in iter_horizontal_trunks(rp):
            legs.setdefault((rp.edge.source, rp.line_id), []).append(
                (seg.y, seg.x_lo, seg.x_hi)
            )

    groups: list[tuple[str, str, list[float]]] = []
    for (source, line), members in legs.items():
        if len(members) < 2:
            continue
        lo = max(m[1] for m in members)
        hi = min(m[2] for m in members)
        if hi - lo <= COORD_TOLERANCE:
            continue  # no genuinely shared span
        groups.append((source, line, sorted(m[0] for m in members)))
    return groups


@pytest.mark.parametrize("fixture", FIXTURES)
def test_same_line_bypass_fans_share_one_band(fixture: str) -> None:
    """Same-line bypass fan branches sharing an x-span run it on one band, or
    on bands at least a bundle clearance apart: never a near-miss pair of
    parallel same-colour tracks."""
    graph = parse_metro_mermaid((EXAMPLES / fixture).read_text())
    step = graph_offset_step(graph, DEFAULT_LINE_WIDTH)
    for source, line, ys in _same_line_traverse_ys(EXAMPLES / fixture):
        for upper, lower in zip(ys, ys[1:]):
            gap = lower - upper
            assert (
                gap <= step + COORD_TOLERANCE
                or gap >= BUNDLE_TO_BUNDLE_CLEARANCE - COORD_TOLERANCE
            ), (
                f"{fixture}: line '{line}' from '{source}' traverses a shared span "
                f"on bands {gap:.1f}px apart -- two near-miss same-colour tracks"
            )


@pytest.mark.parametrize("fixture", FIXTURES)
def test_checker_fires_without_bypass_band(
    fixture: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Disabling the corridor's shared bypass band reproduces the doubled
    traverses, proving the invariant is not vacuous."""
    monkeypatch.setattr(routing_context, "_fan_bypass_band", lambda *a, **k: None)
    graph = parse_metro_mermaid((EXAMPLES / fixture).read_text())
    step = graph_offset_step(graph, DEFAULT_LINE_WIDTH)
    groups = _same_line_traverse_ys(EXAMPLES / fixture)
    assert any(ys[-1] - ys[0] > step + COORD_TOLERANCE for _s, _l, ys in groups), (
        f"{fixture}: expected a doubled same-line bypass traverse with the "
        "shared band disabled"
    )
