"""Restacked trunks whose corners chain within the reach share one concentric corner."""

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


def _restack_all(xs: tuple[float, ...]) -> list[tuple[SimpleNamespace, float]]:
    """Seat a trunk per start-corner X one step deeper each and restack them all."""
    seated = [(_trunk(x), 100.0 + 5.0 * i) for i, x in enumerate(xs)]
    for t, y in seated:
        _restack_htrunk(t, y, BASE_RADIUS, seated, REACH)
    return seated


def test_chained_corners_size_from_one_innermost_track() -> None:
    # Gaps of 4 and 7 each chain within REACH, though 0 to 11 exceeds it.
    xs = (0.0, 4.0, 11.0)
    seated = _restack_all(xs)
    centres = {t.route.curve_radii[0] - y for t, y in seated}
    assert len(centres) == 1, f"start corners are not concentric: {centres}"


def test_corners_beyond_the_reach_turn_alone() -> None:
    seated = _restack_all((0.0, 4.0 + REACH + 1.0))
    assert [t.route.curve_radii[0] for t, _y in seated] == [BASE_RADIUS, BASE_RADIUS]


def test_chained_trunk_corners_render_strict() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        render_string(MAP.read_text(), source_dir=str(MAP.parent))
