"""A run over the topmost row hugs what stands beneath it
(``_guard_topmost_row_top_entry_hugs_section``) and is drawn below the
canvas-top title band (``_guard_runs_stand_below_the_title_band``)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

import nf_metro.layout.routing as routing
import nf_metro.layout.routing.common as routing_common
import nf_metro.render.svg as svg
from nf_metro.api import prepare_graph
from nf_metro.layout.constants import GUARD_TOLERANCE, OFFSET_STEP
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.pass_metrics import active_curve_radius, inter_row_edge_clearance
from nf_metro.layout.phases import guards
from nf_metro.layout.phases.guards import PhaseInvariantError
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import MetroGraph, PortSide
from nf_metro.themes import resolve_theme

TOPOLOGIES = Path(__file__).resolve().parent.parent / "examples" / "topologies"

TOP_ENTRY = """\
%%metro title: Cross-Column Top Entry
%%metro line: l1 | Line 1 | #0570b0

graph LR
    subgraph producer [Producer]
        %%metro exit: right | l1
        p1[Step P1]
        p2[Step P2]
        p1 -->|l1| p2
    end

    subgraph consumer [Consumer]
        %%metro entry: top | l1
        c1[Step C1]
        c2[Step C2]
        c1 -->|l1| c2
    end

    p2 -->|l1| c1
"""


def _settled(text: str) -> tuple[MetroGraph, list[routing.RoutedPath]]:
    graph = parse_metro_mermaid(text)
    compute_layout(graph, validate=True)
    offsets = routing.compute_station_offsets(graph)
    return graph, routing.route_edges(graph, station_offsets=offsets)


def _over_the_top(
    graph: MetroGraph, routes: list[routing.RoutedPath], side: PortSide
) -> int:
    """Index of the run entering a ``side`` port after climbing over its row."""
    for index, route in enumerate(routes):
        port = graph.ports.get(route.edge.target)
        section = graph.sections.get(graph.stations[route.edge.target].section_id or "")
        if port is None or section is None or port.side is not side:
            continue
        if min(y for _, y in route.points) < section.bbox_y:
            return index
    raise AssertionError(f"no over-the-top run into a {side} port")


def _run_at(
    routes: list[routing.RoutedPath], index: int, level: float
) -> list[routing.RoutedPath]:
    """*routes* with the top stretch of run *index* moved to ``y = level``."""
    route = routes[index]
    top = min(y for _, y in route.points)
    moved = [(x, level if y == top else y) for x, y in route.points]
    return [*routes[:index], replace(route, points=moved), *routes[index + 1 :]]


def _passed_over(
    graph: MetroGraph, route: routing.RoutedPath
) -> list[tuple[float, float]]:
    """``(box top, crown)`` of each section the run's top stretch passes over."""
    top = min(y for _, y in route.points)
    xs = [x for x, y in route.points if y == top]
    return [
        (section.bbox_y, guards._section_crown(graph, section))
        for section in graph.sections.values()
        if section.bbox_h > 0
        and min(xs) <= section.bbox_x + section.bbox_w
        and max(xs) >= section.bbox_x
        and section.bbox_y > top
    ]


def _limit(crown: float) -> float:
    return crown - inter_row_edge_clearance() - active_curve_radius()


def _check(graph: MetroGraph, routes: list[routing.RoutedPath]) -> None:
    guards._guard_topmost_row_top_entry_hugs_section(graph, "test", routes=routes)


def test_a_run_over_a_titled_box_is_measured_from_the_title() -> None:
    graph, routes = _settled(TOP_ENTRY)
    index = _over_the_top(graph, routes, PortSide.TOP)
    passed = _passed_over(graph, routes[index])
    assert passed and all(crown < top for top, crown in passed)
    limit = _limit(min(crown for _, crown in passed))

    _check(graph, routes)
    _check(graph, _run_at(routes, index, limit))
    with pytest.raises(PhaseInvariantError, match="over what stands beneath it"):
        _check(graph, _run_at(routes, index, limit - GUARD_TOLERANCE - OFFSET_STEP))


def test_a_run_over_a_box_with_no_title_above_is_measured_from_the_box(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph, routes = _settled(TOP_ENTRY)
    index = _over_the_top(graph, routes, PortSide.TOP)
    monkeypatch.setattr(
        routing_common, "section_header_extent", lambda graph, section: None
    )
    passed = _passed_over(graph, routes[index])
    assert passed and all(crown == top for top, crown in passed)
    limit = _limit(min(top for top, _ in passed))

    _check(graph, _run_at(routes, index, limit))
    with pytest.raises(PhaseInvariantError, match="over what stands beneath it"):
        _check(graph, _run_at(routes, index, limit - GUARD_TOLERANCE - OFFSET_STEP))


def test_a_run_into_a_right_entry_is_held_to_the_same_limit() -> None:
    graph, routes = _settled((TOPOLOGIES / "same_side_culdesac.mmd").read_text())
    index = _over_the_top(graph, routes, PortSide.RIGHT)
    passed = _passed_over(graph, routes[index])
    assert passed
    limit = _limit(min(crown for _, crown in passed))

    _check(graph, routes)
    with pytest.raises(PhaseInvariantError, match="over what stands beneath it"):
        _check(graph, _run_at(routes, index, limit - GUARD_TOLERANCE - OFFSET_STEP))


def _drawn_band_checks(*, bare: bool, lift: float = 0.0) -> list[tuple[float, float]]:
    """``(highest drawn run y, band)`` of each title-band check a render of
    :data:`TOP_ENTRY` makes, with the canvas placed ``lift`` px too high."""
    seen: list[tuple[float, float]] = []
    check = svg._guard_runs_stand_below_the_title_band
    place = svg._canvas_placement

    def keep(
        graph: MetroGraph,
        routes: list[routing.RoutedPath],
        polylines: list[list[tuple[float, float]]],
        band: float,
    ) -> None:
        seen.append((min(y for points in polylines for _, y in points), band))
        check(graph, routes, polylines, band)

    def lifted(*args: object, **kwargs: object) -> tuple[float, float]:
        dx, dy = place(*args, **kwargs)  # type: ignore[arg-type]
        return dx, dy - lift

    graph = prepare_graph(TOP_ENTRY, bare=bare)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(svg, "_guard_runs_stand_below_the_title_band", keep)
        patch.setattr(svg, "_canvas_placement", lifted)
        svg.build_render_plan(graph, resolve_theme(graph), bare=bare)
    return seen


def test_a_run_drawn_in_the_title_band_is_reported() -> None:
    ((top, band),) = _drawn_band_checks(bare=False)
    assert 0.0 < band <= top

    with pytest.raises(svg.TitleBandRunError, match="inside the canvas-top"):
        _drawn_band_checks(bare=False, lift=top - band + OFFSET_STEP)


def test_a_bare_render_draws_no_band_for_a_run_to_enter() -> None:
    ((_, drawn_band),) = _drawn_band_checks(bare=False)
    ((top, band),) = _drawn_band_checks(bare=True)
    assert band == 0.0

    ((raised, _),) = _drawn_band_checks(bare=True, lift=top - OFFSET_STEP)
    assert raised < drawn_band
