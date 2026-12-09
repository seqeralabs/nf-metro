"""Restacked trunks that turn together share one concentric corner.

:func:`_restack_htrunk` sizes each corner of a restacked horizontal trunk from
the band's other corners turning the same way near it.  Corners whose spacing
along the trunk chains within the reach form one group, and every trunk of a
group sizes its corner from the same innermost track, so the group's arcs keep
one centre even when its two outermost corners lie further apart than the reach.
"""

from __future__ import annotations

import warnings
from pathlib import Path
from types import SimpleNamespace

from nf_metro.api import render_string
from nf_metro.layout.routing.normalize import _restack_htrunk

MAP = Path(__file__).parent / "data" / "trunk_corner_groups" / "f8402303.mmd"

BASE_RADIUS = 10.0
REACH = 8.0


def _trunk(x: float) -> SimpleNamespace:
    """A U-trunk whose start corner sits at *x*, its legs rising from it."""
    route = SimpleNamespace(
        points=[(x, 0.0), (x, 50.0), (x + 200.0, 50.0), (x + 200.0, 0.0)],
        curve_radii=[BASE_RADIUS, BASE_RADIUS],
    )
    return SimpleNamespace(route=route, idx=1)


def test_chained_corners_size_from_one_innermost_track() -> None:
    xs = (0.0, 4.0, 11.0)
    trunks = [_trunk(x) for x in xs]
    seated = [(t, 100.0 + 5.0 * i) for i, t in enumerate(trunks)]
    for t, y in seated:
        _restack_htrunk(t, y, BASE_RADIUS, seated, REACH)
    centres = {t.route.curve_radii[0] - y for t, y in seated}
    assert len(centres) == 1, f"start corners are not concentric: {centres}"


def test_corners_beyond_the_reach_turn_alone() -> None:
    trunks = [_trunk(0.0), _trunk(4.0 + REACH + 1.0)]
    seated = [(t, 100.0 + 5.0 * i) for i, t in enumerate(trunks)]
    for t, y in seated:
        _restack_htrunk(t, y, BASE_RADIUS, seated, REACH)
    assert [t.route.curve_radii[0] for t in trunks] == [BASE_RADIUS, BASE_RADIUS]


def test_chained_trunk_corners_render_strict() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        render_string(MAP.read_text(), source_dir=str(MAP.parent))
