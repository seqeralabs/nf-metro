"""The order a bundle's lines land in at an entry port.

Concentric turns keep each line on its own side of travel, so a bundle lands
in the order it leaves its source.
"""

from __future__ import annotations

import warnings
from pathlib import Path

from conftest import render_map_file

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.render import build_render_plan

FIXTURE = (
    Path(__file__).parent
    / "fixtures"
    / "regressions"
    / "cohort_top_exit_landing_order.mmd"
)
SHAPES = Path(__file__).parent / "data" / "landing_deal"
FIXTURE_PORT = "sec1__entry_left"


def test_the_bundle_lands_in_exit_order() -> None:
    """Three lines leave ``sec0``'s TOP exit and turn right into ``sec1``'s
    LEFT entry, so they land top to bottom in their exit order, l0, l1, l2;
    the port's own lane order would put l2 above l1."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(FIXTURE.read_text(), source_dir=str(FIXTURE.parent))
        plan = build_render_plan(graph, resolve_theme(graph))
    landings = {
        route.line_id: points[-1][1]
        for route, points in zip(plan.routes, plan.route_polylines, strict=True)
        if route.edge.target == FIXTURE_PORT
    }

    assert sorted(landings, key=landings.__getitem__) == ["l0", "l1", "l2"]


def test_the_fixture_renders() -> None:
    render_map_file(FIXTURE)


def test_a_bundle_arriving_against_its_entry_side_renders() -> None:
    render_map_file(SHAPES / "arrives_against_entry_over_the_top.mmd")
