"""Feeders landing on a perpendicular entry's column.

A TOP/BOTTOM entry on a horizontal-flow section is crossed on one column per
line, by its feeder and by the drop that turns from it into the trunk: each
line rises into the port on the column its in-section run departs from, and
no two lines share one.
"""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.render.svg import build_render_plan

ROOT = Path(__file__).resolve().parent.parent

LANDING_CASES = [
    (
        ROOT
        / "tests"
        / "fixtures"
        / "regressions"
        / "perp_entry_column_two_feeders.mmd",
        "sec4__entry_bottom",
    ),
    (
        ROOT
        / "tests"
        / "fixtures"
        / "regressions"
        / "perp_exit_single_feeder_landing.mmd",
        "sec4__entry_bottom",
    ),
]

Point = tuple[float, float]


def _last_vertical_x(points: list[Point]) -> float:
    (x0, y0), (x1, y1) = points[-2], points[-1]
    assert abs(x0 - x1) < 0.5 < abs(y0 - y1), points
    return x1


def _first_vertical_x(points: list[Point]) -> float:
    (x0, y0), (x1, y1) = points[0], points[1]
    assert abs(x0 - x1) < 0.5 < abs(y0 - y1), points
    return x0


@pytest.mark.parametrize(
    ("path", "port"), LANDING_CASES, ids=[case[0].stem for case in LANDING_CASES]
)
def test_each_line_rises_into_the_port_on_its_own_departure_column(
    path: Path, port: str
) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
        plan = build_render_plan(graph, resolve_theme(graph))
    drawn = list(zip(plan.routes, plan.route_polylines, strict=True))
    arriving: dict[str, set[float]] = {}
    departing: dict[str, set[float]] = {}
    for route, points in drawn:
        line_points = [(float(x), float(y)) for x, y in points]
        if route.edge.target.startswith(port):
            arriving.setdefault(route.line_id, set()).add(
                round(_last_vertical_x(line_points), 1)
            )
        if route.edge.source.startswith(port):
            departing.setdefault(route.line_id, set()).add(
                round(_first_vertical_x(line_points), 1)
            )

    assert arriving and arriving.keys() == departing.keys()
    for line, columns in arriving.items():
        assert len(columns) == 1, (line, columns)
        assert columns == departing[line], (line, columns, departing[line])
    shared = [column for columns in arriving.values() for column in columns]
    assert len(shared) == len(set(shared)), arriving
