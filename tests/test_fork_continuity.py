"""Every route leaving a fork junction starts exactly where its line's feed ends.

A fork's feed and branches are drawn as separate routes, so a branch that
starts behind the feed's end draws back over it, and one that starts beside it
leaves the line broken or turning without a corner.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

import pytest
from corpus_sweep import corpus_check, corpus_observed_render

from nf_metro.layout.constants import COORD_TOLERANCE_FINE
from nf_metro.parser.model import FORK_JUNCTION_PREFIX

ROOT = Path(__file__).resolve().parent.parent
CURATED = tuple(
    p
    for folder in ("examples", "tests/fixtures")
    for p in sorted((ROOT / folder).rglob("*.mmd"))
    if "invalid" not in p.parts
)


@corpus_check(CURATED)
def test_a_forks_branches_start_where_its_feed_ends(path: Path) -> None:
    observed = corpus_observed_render(path)
    if observed is None:
        pytest.skip("the map does not render")
    drawn = list(zip(observed.plan.routes, observed.plan.route_polylines, strict=True))
    feed_ends = defaultdict(list)
    for route, points in drawn:
        if route.edge.target.startswith(FORK_JUNCTION_PREFIX):
            feed_ends[route.edge.target, route.line_id].append(points[-1])
    apart = [
        (route.edge.source, route.edge.target, route.line_id, end, points[0])
        for route, points in drawn
        for end in feed_ends[route.edge.source, route.line_id]
        if end != pytest.approx(points[0], abs=COORD_TOLERANCE_FINE)
    ]
    assert not apart
