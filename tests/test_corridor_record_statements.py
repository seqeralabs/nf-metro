"""What the corridor record states about a connection holds on the drawing,
whatever placement the corridor stage read it from."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import nf_metro.render.svg as svg
from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout.constants import COORD_TOLERANCE, OFFSET_STEP
from nf_metro.layout.corridor_order import SeatError
from nf_metro.parser.model import MetroGraph
from nf_metro.render.plan import RenderPlan
from nf_metro.render.svg import build_render_plan

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures" / "run_patterns"

# Rows 0 and 1 hold one short section each beside a tall one of row 0, whose
# exit faces the entry of the section two rows below it in its own column.
STACKED_DROP = """\
%%metro line: main | Main | #e63946
%%metro grid: k1 | 0,1
%%metro grid: k2 | 1,0
%%metro grid: k3 | 2,0
%%metro grid: k4 | 2,2

graph LR
    subgraph k1 [K1]
        k1a[a] -->|main| k1b[b]
    end
    subgraph k2 [K2]
        k2a[a] -->|main| k2b[b]
    end
    subgraph k3 [K3]
        %%metro direction: TB
        %%metro exit: bottom | main
        k3a[a] -->|main| k3b[b]
        k3b -->|main| k3c[c]
        k3c -->|main| k3d[d]
        k3d -->|main| k3e[e]
    end
    subgraph k4 [K4]
        %%metro direction: RL
        %%metro entry: top | main
        k4a[a] -->|main| k4b[b]
    end
    k1b -->|main| k2a
    k2b -->|main| k3a
    k3e -->|main| k4a
"""


def _drawn(text: str) -> RenderPlan:
    graph = prepare_graph(text)
    return build_render_plan(graph, resolve_theme(graph))


def _lines(plan: RenderPlan) -> dict[tuple[str, str, str], list[tuple[float, float]]]:
    return {
        (route.edge.source, route.edge.target, route.line_id): list(points)
        for route, points in zip(plan.routes, plan.route_polylines, strict=True)
    }


def test_a_line_enters_against_the_flow_on_the_lane_it_runs_on_inside() -> None:
    """Archive flows upward and is entered at its top: each line is one stroke
    across the port, and the two lines never cross on the way there."""
    path = FIXTURES / "top_entry_against_upward_flow.mmd"
    lines = _lines(_drawn(path.read_text()))
    landing = {}
    for line_id in ("a", "b"):
        outside = lines["process__exit_bottom", "archive__entry_top", line_id]
        inside = lines["archive__entry_top", "v1", line_id]
        assert outside[-1] == pytest.approx(inside[0]), line_id
        landing[line_id] = (outside[1][1], outside[-1][0])
    upper, lower = sorted(landing.values())
    assert upper[1] > lower[1]


def test_a_riser_to_a_stacked_target_travels_as_the_rows_lie() -> None:
    """The target stands two rows above its source in one column, so the line
    rises beside the source and turns into the gap under the target."""
    path = FIXTURES / "bottom_entry_above_its_source.mmd"
    plan = _drawn(path.read_text())
    points = _lines(plan)[
        "__junction_src_sec__exit_right", "tgt_sec__entry_bottom", "a"
    ]
    source, target = (plan.graph.sections[s] for s in ("src_sec", "tgt_sec"))
    assert source.bbox_y > target.bbox_y + target.bbox_h
    assert all(b[1] <= a[1] + COORD_TOLERANCE for a, b in zip(points, points[1:]))


def test_an_exit_facing_a_lower_row_drops_straight_into_it() -> None:
    """An exit at the foot of a section and an entry at the head of the one
    below it in the same column are joined by one drop, however far the rows
    were from settled when the path was chosen."""
    lines = _lines(_drawn(STACKED_DROP))
    points = lines["k3__exit_bottom", "k4__entry_top", "main"]
    assert len({round(x, 3) for x, _y in points}) == 1


def test_a_builder_drawn_run_stands_on_its_record_seat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bundle out of the source junction is drawn by its family's builder,
    not the record, and its neighbours are spaced against its record seats: a
    lane the builder draws off its seat is refused."""
    path = ROOT / "examples" / "topologies" / "top_entry_bundle_offset_seam.mmd"
    key = ("__junction_src__exit_right", "other__entry_left", "b")

    graph = prepare_graph(path.read_text())
    plan = build_render_plan(graph, resolve_theme(graph))
    assert _lines(plan)[key][0][1] == pytest.approx(124.0)

    judge = svg._assert_settled_geometry_is_drawable

    def off_seat(graph: MetroGraph, settled: Any) -> None:
        for route in settled.routes:
            if (route.edge.source, route.edge.target, route.line_id) == key:
                route.points = [(x, y + OFFSET_STEP / 2) for x, y in route.points]
        judge(graph, settled)

    monkeypatch.setattr(svg, "_assert_settled_geometry_is_drawable", off_seat)
    graph = prepare_graph(path.read_text())
    with pytest.raises(SeatError) as refused:
        build_render_plan(graph, resolve_theme(graph))
    assert refused.value.rule == "seats hold"
    assert refused.value.subject == tuple(sorted(key))
    assert "is drawn off its record seat" in refused.value.message
