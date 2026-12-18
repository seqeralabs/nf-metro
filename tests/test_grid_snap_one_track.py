"""Stations that already share a column and a Y are one track to the grid snap.

Stage 6.4 rounds each station to its row grid.  Two stations stacked on one
point of a column (a bypass helper pair riding one lane) take one slot, so the
lane does not split into an S-dip.
"""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph
from nf_metro.layout import engine
from nf_metro.layout.routing import route_edges
from nf_metro.parser.model import MetroGraph

WITNESS = (
    Path(__file__).parent
    / "data"
    / "lane_plan_witnesses"
    / "orphaned_half_pitch_station.mmd"
)


def _layout() -> MetroGraph:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return prepare_graph(WITNESS.read_text(), source_dir=str(WITNESS.parent))


def test_coincident_column_stations_snap_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = engine._snap_all_y_to_grid
    split: list[tuple[str, str, float, float]] = []

    def spy(graph: MetroGraph, y_spacing: float) -> None:
        before = {
            sid: (round(st.x, 3), round(st.y, 3))
            for sid, st in graph.stations.items()
            if not st.is_port
        }
        real(graph, y_spacing)
        ids = sorted(before)
        for i, a in enumerate(ids):
            for b in ids[i + 1 :]:
                if before[a] == before[b]:
                    ya, yb = graph.stations[a].y, graph.stations[b].y
                    if abs(ya - yb) > 1e-6:
                        split.append((a, b, ya, yb))

    monkeypatch.setattr(engine, "_snap_all_y_to_grid", spy)
    _layout()

    assert not split


def test_bypassed_lane_rejoins_without_a_dip() -> None:
    graph = _layout()
    s3n1_y = graph.stations["s3n1"].y

    assert graph.stations["s3n3"].y == pytest.approx(graph.stations["s3n2"].y)
    x_from, x_to = graph.stations["s3n1"].x, graph.stations["s3n3"].x
    sec3 = set(graph.sections["sec3"].station_ids)
    for route in route_edges(graph):
        if route.line_id != "l2" or not {route.edge.source, route.edge.target} <= sec3:
            continue
        for x, y in route.points:
            if x_from < x < x_to:
                assert y <= s3n1_y + 0.5, (route.edge.source, route.edge.target, x, y)
