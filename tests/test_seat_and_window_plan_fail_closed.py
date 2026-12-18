"""The Stage 4.8 seat and the Stage 6.12 window plan fail closed.

Each test breaks one precondition on a small two-section map with a
reconverging fork and checks the matching error fires.
"""

from __future__ import annotations

import warnings

import pytest

from nf_metro.layout import window_plan
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.lane_plan import LanePlan
from nf_metro.layout.phases import grid_snap
from nf_metro.layout.phases.guards import PhaseInvariantError
from nf_metro.layout.routing import route_edges
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import MetroGraph

MAP = """\
%%metro line: a | A | #ff0000
%%metro line: b | B | #0000ff
graph LR
    subgraph s1 [One]
        x[X]
        y[Y]
        z[Z]
        w[W]
        x -->|a| y
        x -->|b| z
        y -->|a| w
        z -->|b| w
    end
    subgraph s2 [Two]
        v[V]
    end
    w -->|a,b| v
"""


def _laid_out(*, validate: bool = False) -> MetroGraph:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = parse_metro_mermaid(MAP)
        compute_layout(graph, validate=validate)
    return graph


def test_seat_group_left_without_an_anchor_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        grid_snap, "symfan_close_port_ids", lambda graph: frozenset(graph.ports)
    )
    with pytest.raises(PhaseInvariantError, match="has no anchor once"):
        _laid_out()


def test_seated_anchor_off_grid_and_half_grid_raises() -> None:
    graph = _laid_out()
    port_id = "s1__exit_right"
    pitch = 40.0
    seat = grid_snap.RowSeat(
        groups=(
            grid_snap.SeatedRowGroup(
                section_ids=("s1",),
                anchors=(port_id,),
                pitch=pitch,
                origin=graph.stations[port_id].y + pitch / 4,
            ),
        ),
        hold=frozenset(),
    )
    graph._validate_active = True
    with pytest.raises(PhaseInvariantError, match="neither its grid nor"):
        grid_snap.row_seat_refs(graph, seat)


def test_diagonal_without_a_sealed_window_raises() -> None:
    graph = _laid_out()
    assert graph._diagonal_windows
    del graph._diagonal_windows[next(iter(graph._diagonal_windows))]
    with pytest.raises(RuntimeError, match="has no window from the Stage 6.12"):
        route_edges(graph)


def test_window_plan_moving_a_lane_read_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = window_plan.place_window_stations

    def swap_branches(graph: MetroGraph, decided: LanePlan | None) -> None:
        real(graph, decided)
        upper, lower = graph.stations["y"], graph.stations["z"]
        upper.y, lower.y = lower.y, upper.y

    monkeypatch.setattr(window_plan, "place_window_stations", swap_branches)
    with pytest.raises(PhaseInvariantError, match="moved a station across an order"):
        _laid_out(validate=True)
