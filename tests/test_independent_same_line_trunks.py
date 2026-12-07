"""Independent bundles that overlap in one trunk channel keep their own tracks.

In ``departure_order_shared_run_no_record`` two bundles run under Zone 1: L0
and L3 from Zone 0 into Zone 2, and L1 and L3 from Zone 1 into Zone 3.  Their
trunks overlap where one bundle drops out of Zone 1 and the other climbs into
Zone 2.  The two L3 trunks are separate paths of one line (no shared source or
target), so they are not a fan to coincide; every one of the four trunks takes
its own track.
"""

from __future__ import annotations

import itertools
import warnings
from pathlib import Path

from nf_metro.api import RenderConfig, prepare_graph, render_graph_result
from nf_metro.layout.constants import COORD_TOLERANCE, OFFSET_STEP
from nf_metro.layout.routing.common import RoutedPath
from nf_metro.layout.routing.normalize import _coincident_trunk_slots, _HTrunk
from nf_metro.parser.model import Edge
from nf_metro.themes import resolve_theme

ROOT = Path(__file__).resolve().parent.parent
REGRESSIONS = ROOT / "tests" / "fixtures" / "regressions"
FIXTURE = REGRESSIONS / "departure_order_shared_run_no_record.mmd"


def _trunk(line: str, source: str, target: str, x_lo: float, x_hi: float) -> _HTrunk:
    return _HTrunk(
        route=RoutedPath(
            edge=Edge(source, target, line),
            line_id=line,
            points=[(x_lo, 20.0), (x_lo, 100.0), (x_hi, 100.0), (x_hi, 20.0)],
        ),
        idx=1,
        y=100.0,
        x_lo=x_lo,
        x_hi=x_hi,
        dips_down=True,
        sign_x=1,
    )


def test_same_line_trunks_coincide_only_when_they_share_an_end() -> None:
    fan = [_trunk("a", "j", "p", 0.0, 300.0), _trunk("a", "j", "q", 0.0, 200.0)]
    independent = [
        _trunk("a", "j", "p", 0.0, 300.0),
        _trunk("a", "k", "q", 250.0, 600.0),
    ]
    assert len(_coincident_trunk_slots(fan)) == 1
    assert len(_coincident_trunk_slots(independent)) == 2


def _bottom_trunks() -> dict[tuple[str, str, str], tuple[float, float, float]]:
    """``(line, source, target) -> (y, x_lo, x_hi)`` of each drawn route's
    lowest horizontal run below the sections."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(FIXTURE.read_text(), source_dir=str(FIXTURE.parent))
        plan = render_graph_result(
            graph, resolve_theme(graph, "light"), RenderConfig()
        ).plan
    floor = max(s.bbox_y + s.bbox_h for s in graph.sections.values())
    out = {}
    for route, points in zip(plan.routes, plan.route_polylines, strict=True):
        runs = [
            (a[1], min(a[0], b[0]), max(a[0], b[0]))
            for a, b in itertools.pairwise(points)
            if abs(a[1] - b[1]) <= COORD_TOLERANCE and a[1] > floor
        ]
        if runs:
            out[(route.line_id, route.edge.source, route.edge.target)] = max(runs)
    return out


def test_overlapping_bundles_under_zone_1_take_distinct_tracks() -> None:
    trunks = _bottom_trunks()
    assert len(trunks) == 4
    assert sum(1 for line, _s, _t in trunks if line == "m3") == 2
    for (ya, lo_a, hi_a), (yb, lo_b, hi_b) in itertools.combinations(
        trunks.values(), 2
    ):
        assert min(hi_a, hi_b) - max(lo_a, lo_b) > COORD_TOLERANCE
        assert abs(ya - yb) >= OFFSET_STEP - COORD_TOLERANCE
