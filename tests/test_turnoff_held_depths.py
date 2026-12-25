"""A destination-tail bundle may leave a depth open only where a line turned off.

``check_peeloff_concentric`` lets a tail bundle hold the depth of a line that
crossed it at its turn-off (``turnoff_held_depths``), and only when the record
names that crossing.  ``rl_return_row_convergence`` draws such a turn-off; each
mutant below breaks one condition of the allowance on the drawn routes or the
record, and the check must refuse every one.
"""

from __future__ import annotations

import copy
import dataclasses
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import nf_metro.layout.routing.invariants as invariants
from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout.routing.common import (
    NO_LANDING_ORDERS,
    iter_eligible_destination_tail_bundles,
)
from nf_metro.render.svg import build_render_plan

ROOT = Path(__file__).resolve().parent.parent
MAP = (
    ROOT
    / "tests"
    / "fixtures"
    / "curve_invariant_repros"
    / "rl_return_row_convergence.mmd"
)


@dataclasses.dataclass(frozen=True)
class _Case:
    graph: Any
    routes: list
    curve_radius: float | None
    landing_orders: Any
    trunks: dict
    held: tuple[float, ...]


@pytest.fixture(scope="module")
def cases() -> list[_Case]:
    real = invariants.check_peeloff_concentric
    found: list[_Case] = []

    def spy(graph, routes, curve_radius=None, landing_orders=NO_LANDING_ORDERS):
        result = real(graph, routes, curve_radius, landing_orders)
        step = invariants.graph_offset_step(graph)
        radius = curve_radius or invariants.active_curve_radius()
        for _bundle, trunks, _kind in iter_eligible_destination_tail_bundles(
            routes, graph, step, radius
        ):
            held = invariants.turnoff_held_depths(graph, routes, trunks)
            if held:
                found.append(
                    _Case(
                        graph,
                        list(routes),
                        curve_radius,
                        landing_orders,
                        trunks,
                        tuple(held),
                    )
                )
        return result

    with pytest.MonkeyPatch.context() as patch, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        patch.setattr(invariants, "check_peeloff_concentric", spy)
        graph = prepare_graph(MAP.read_text(), source_dir=str(MAP.parent))
        build_render_plan(graph, resolve_theme(graph))
    assert found, "the map no longer draws a depth held by a turned-off line"
    return found


def _check(case: _Case, routes: list, graph: Any = None) -> list:
    return invariants.check_peeloff_concentric(
        case.graph if graph is None else graph,
        routes,
        case.curve_radius,
        case.landing_orders,
    )


def _with_points(routes: list, replaced: dict[int, list]) -> list:
    out = []
    for route in routes:
        if id(route) in replaced:
            moved = copy.copy(route)
            moved.points = replaced[id(route)]
            route = moved
        out.append(route)
    return out


def _turnoffs(case: _Case) -> Iterator[tuple[Any, int, int, list]]:
    """Each drawn turn-off at a held depth: the turning route, the index of its
    run at that depth, the side it turns to, and the members it crosses."""
    for depth in case.held:
        for route in case.routes:
            if route.line_id in case.trunks or not route.is_inter_section:
                continue
            points = route.points
            for k in range(1, len(points) - 2):
                (_xa, ya), (xb, yb), (xc, yc) = points[k : k + 3]
                level = abs(ya - depth) <= 0.5 and abs(yb - depth) <= 0.5
                if not level or abs(xb - xc) > 0.5:
                    continue
                side = 1 if yc > ya else -1
                crossed = [t for t in case.trunks.values() if (t.y - ya) * side > 0]
                if crossed and all(t.x_lo < xb < t.x_hi for t in crossed):
                    yield route, k, side, crossed


def _with_crossings(case: _Case, rewrite: Callable[[Any], Any | None]) -> Any:
    plan = case.graph._corridor_plan
    record = plan.record
    crossings = tuple(
        kept
        for kept in (rewrite(crossing) for crossing in record.orders.crossings)
        if kept is not None
    )
    graph = copy.copy(case.graph)
    graph._corridor_plan = dataclasses.replace(
        plan,
        record=dataclasses.replace(
            record, orders=dataclasses.replace(record.orders, crossings=crossings)
        ),
    )
    return graph


def _names(crossing: Any, route: Any) -> bool:
    return crossing.corner is not None and tuple(crossing.corner.edge) == (
        route.edge.source,
        route.edge.target,
        route.line_id,
    )


def _crosses_mid_run(case: _Case) -> Iterator[tuple[list, Any]]:
    step = invariants.graph_offset_step(case.graph)
    for route, k, side, crossed in _turnoffs(case):
        points = route.points
        (xa, ya), (xb, _yb) = points[k], points[k + 1]
        far = max(crossed, key=lambda t: (t.y - ya) * side)
        out_y, mid = far.y + side * step, (xa + xb) / 2
        moved = [
            *points[: k + 1],
            (mid, ya),
            (mid, out_y),
            (xb, out_y),
            *points[k + 2 :],
        ]
        yield _with_points(case.routes, {id(route): moved}), None


def _crosses_three_times(case: _Case) -> Iterator[tuple[list, Any]]:
    step = invariants.graph_offset_step(case.graph)
    for route, k, side, crossed in _turnoffs(case):
        points = route.points
        (xa, ya), (xb, _yb) = points[k], points[k + 1]
        far = max(crossed, key=lambda t: (t.y - ya) * side)
        out_y, mid = far.y + side * step, (xa + xb) / 2
        moved = [
            *points[: k + 1],
            (mid, ya),
            (mid, out_y),
            (mid + 8, out_y),
            (mid + 8, ya),
            (xb, ya),
            *points[k + 2 :],
        ]
        yield _with_points(case.routes, {id(route): moved}), None


def _unforced_turnoff(case: _Case) -> Iterator[tuple[list, Any]]:
    for route, k, side, crossed in _turnoffs(case):
        points = route.points
        (xa, ya), (xb, _yb) = points[k], points[k + 1]
        start = (
            min(t.x_lo for t in crossed) - 20
            if xb > xa
            else max(t.x_hi for t in crossed) + 20
        )
        moved = [
            (start - 10, ya + side * 60),
            (start, ya + side * 60),
            (start, ya),
            *points[k + 1 :],
        ]
        yield _with_points(case.routes, {id(route): moved}), None


def _pair_not_in_record(case: _Case) -> Iterator[tuple[list, Any]]:
    for route, _k, _side, _crossed in _turnoffs(case):
        graph = _with_crossings(
            case,
            lambda c, route=route: (
                None if _names(c, route) and route.line_id in c.lines else c
            ),
        )
        yield case.routes, graph


def _record_names_another_pair(case: _Case) -> Iterator[tuple[list, Any]]:
    for route, _k, _side, _crossed in _turnoffs(case):
        graph = _with_crossings(
            case,
            lambda c, route=route: (
                dataclasses.replace(
                    c,
                    lines=tuple(
                        line if line == route.line_id else "zz" for line in c.lines
                    ),
                )
                if _names(c, route)
                else c
            ),
        )
        yield case.routes, graph


def _flip_at_port(case: _Case) -> Iterator[tuple[list, Any]]:
    members = sorted(case.trunks.values(), key=lambda t: t.y)
    a, c = members[0].route, members[-1].route
    pa, pc = list(a.points), list(c.points)
    pa[-1], pa[-2] = (pa[-1][0], c.points[-1][1]), (pa[-2][0], c.points[-2][1])
    pc[-1], pc[-2] = (pc[-1][0], a.points[-1][1]), (pc[-2][0], a.points[-2][1])
    yield _with_points(case.routes, {id(a): pa, id(c): pc}), None


MUTANTS: dict[str, Callable[[_Case], Iterator[tuple[list, Any]]]] = {
    "crosses mid-run, not at the turn-off": _crosses_mid_run,
    "crosses and comes back": _crosses_three_times,
    "turn-off crossing not forced": _unforced_turnoff,
    "pair not in the record": _pair_not_in_record,
    "record names another pair": _record_names_another_pair,
    "members flipped at the port": _flip_at_port,
}


def test_the_drawn_turnoff_is_allowed(cases: list[_Case]) -> None:
    assert all(_check(case, case.routes) == [] for case in cases)


@pytest.mark.parametrize("mutant", MUTANTS, ids=list(MUTANTS))
def test_each_broken_condition_is_refused(cases: list[_Case], mutant: str) -> None:
    built = [item for case in cases for item in MUTANTS[mutant](case)]
    assert built, mutant
    for case in cases:
        for routes, graph in MUTANTS[mutant](case):
            assert _check(case, routes, graph), mutant
