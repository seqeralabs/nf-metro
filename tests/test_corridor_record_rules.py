"""Corridor record seating rules, each shown on the map it decides and
refused by a planted mutant of the rule.

Each test asserts what the finished map draws because of one rule, then
breaks that rule in the corridor stage and asserts the drawing fails the
same assertion, which makes the assertion the rule's rather than the map's.
"""

from __future__ import annotations

import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import nf_metro.layout.corridor_order as corridor_order
import nf_metro.layout.envelope_settlement as envelope_settlement
from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout.constants import EDGE_TO_BUNDLE_CLEARANCE
from nf_metro.render.svg import build_render_plan

ROOT = Path(__file__).resolve().parent.parent
RL_RETURN = (
    ROOT
    / "tests"
    / "fixtures"
    / "curve_invariant_repros"
    / "rl_return_row_convergence.mmd"
)
GENOMEASSEMBLY = ROOT / "examples" / "genomeassembly.mmd"
PARTIAL_RISES = ROOT / "tests" / "data" / "row_level" / "partial_rises_onto_trunk.mmd"

Edge = tuple[str, str, str]


def _drawn(path: Path) -> tuple[Any, dict[Edge, list[tuple[float, float]]]]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
        plan = build_render_plan(graph, resolve_theme(graph))
    routes = {
        (route.edge.source, route.edge.target, route.line_id): list(points)
        for route, points in zip(plan.routes, plan.route_polylines, strict=True)
    }
    return plan.graph, routes


def _holds_with_and_without(
    monkeypatch: pytest.MonkeyPatch,
    holds: Callable[[], bool],
    plant: Callable[[pytest.MonkeyPatch], None],
) -> None:
    assert holds()
    with monkeypatch.context() as planted:
        plant(planted)
        assert not holds(), "the planted rule break left the drawing unchanged"


def _lowest_run(points: list[tuple[float, float]]) -> float:
    return max(
        y0 for (_x0, y0), (_x1, y1) in zip(points, points[1:]) if abs(y0 - y1) < 0.5
    )


def test_a_run_turning_one_way_at_both_ends_is_not_led_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``partial_rises_onto_trunk``'s l2 and l3 drop out of sec0 and rise into
    sec3: both ends turn the same way, so they pass in the row gap under
    sec0 instead of joining a lane a whole row further down."""

    def holds() -> bool:
        graph, routes = _drawn(PARTIAL_RISES)
        source_row = graph.sections["sec0"].grid_row
        below = min(
            section.bbox_y
            for section in graph.sections.values()
            if section.grid_row > source_row
        )
        return all(
            _lowest_run(
                routes[("__junction_sec0__exit_right", "sec3__entry_left", line)]
            )
            < below
            for line in ("l2", "l3")
        )

    _holds_with_and_without(
        monkeypatch,
        holds,
        lambda planted: planted.setattr(
            corridor_order._Seating, "led_out", lambda self, a, b: False
        ),
    )


def test_lanes_on_opposite_flanks_share_no_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``rl_return_row_convergence``'s Other leaves Tr Calling on the left and
    rises beside it, one column clearance off its box; lanes resting against
    the gap's other flank do not draw it into their block across the row."""

    def holds() -> bool:
        graph, routes = _drawn(RL_RETURN)
        points = routes[("tr_calling__exit_left", "reports__entry_right", "other")]
        (rise_x,) = {
            x0
            for (x0, y0), (x1, y1) in zip(points, points[1:])
            if abs(x0 - x1) < 0.5 and abs(y0 - y1) > 0.5
        }
        box = graph.sections["tr_calling"]
        return box.bbox_x - rise_x == pytest.approx(EDGE_TO_BUNDLE_CLEARANCE)

    _holds_with_and_without(
        monkeypatch,
        holds,
        lambda planted: planted.setattr(
            corridor_order._Seating, "rests", lambda self, lane: 0
        ),
    )


def test_each_detour_keeps_its_own_track(monkeypatch: pytest.MonkeyPatch) -> None:
    """genomeassembly's assemblies detours from Raw Assembly drop under the
    sections they go round and come back up: each passes on its own track,
    nearer the more sections it rejoins short of, rather than all on the
    track the longest needs."""
    source = "__junction_raw_asm__exit_right"
    targets = (
        "__merge_polishing__entry_left__assemblies",
        "__merge_scaffolding__entry_left__assemblies",
        "__merge_genome_statistics__entry_left__assemblies",
    )

    def holds() -> bool:
        _graph, routes = _drawn(GENOMEASSEMBLY)
        depths = [
            _lowest_run(routes[(source, target, "assemblies")]) for target in targets
        ]
        return depths == sorted(set(depths))

    _holds_with_and_without(
        monkeypatch,
        holds,
        lambda planted: planted.setattr(
            corridor_order, "detours_short_of", lambda a, span_a, span_b: False
        ),
    )


def test_every_leg_of_a_detour_lane_turns_as_its_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A turn is one stroke of its line, counted once however many legs make
    it, save that a lane holding a detour keeps its own track: every leg of
    such a lane in that corridor turns as that lane, the legs that are not
    detours with it."""
    seen: list[tuple[str, int | None, tuple[str, int | None]]] = []
    votes = corridor_order._Rule.votes

    def spy(self: Any, cos: Any, linked: Any, item: Any) -> Any:
        result = votes(self, cos, linked, item)
        detour_items = {it for it, e in zip(item, self.entries) if e.detour}
        for it, e in zip(item, self.entries):
            if it in detour_items and not e.detour:
                seen.append((it[1], it[2], self.turner(e)))
        return result

    def holds() -> bool:
        seen.clear()
        with monkeypatch.context() as spying:
            spying.setattr(corridor_order._Rule, "votes", spy)
            _drawn(RL_RETURN)
        assert seen, "rl_return no longer draws a detour lane with another leg"
        return all(turner == (line, lane) for line, lane, turner in seen)

    def per_leg_turner(self: Any, e: Any) -> tuple[str, int | None]:
        i = self.index[(e.edge, e.ordinal)]
        line, lane = self.lane[i]
        return line, lane if self.entries[i].detour else None

    _holds_with_and_without(
        monkeypatch,
        holds,
        lambda planted: planted.setattr(corridor_order._Rule, "turner", per_leg_turner),
    )


@pytest.mark.parametrize(
    "path",
    (
        ROOT / "examples" / "topologies" / "convergence_fold_diamond.mmd",
        GENOMEASSEMBLY,
    ),
    ids=lambda path: path.stem,
)
def test_one_widening_per_boundary_leaves_no_gap_short(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The corridor stage widens each boundary once, in grid order, by what its
    seat groups are short of: a widening moves no limit another boundary of
    its axis was measured on, so afterwards no boundary is short at all.
    Half the widening leaves a gap short, or a group with no layout."""

    def residuals() -> tuple[list[float], list[float]]:
        calls: list[tuple[Any, ...]] = []
        widenings: list[float] = []
        need = corridor_order.gap_need

        def recording(
            seats: Any, boxes: Any, lanes: Any, axis: str, after: Any
        ) -> float:
            calls.append((seats, boxes, lanes, axis, after))
            amount = need(seats, boxes, lanes, axis, after)
            widenings.append(amount)
            return amount

        with monkeypatch.context() as spying:
            spying.setattr(corridor_order, "gap_need", recording)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                prepare_graph(path.read_text(), source_dir=str(path.parent))
        return widenings, [need(*call) for call in calls]

    widenings, left = residuals()
    assert any(amount > 0 for amount in widenings), path.stem
    assert all(amount <= 0.01 for amount in left), left

    quantised = envelope_settlement.quantised_allocation
    with monkeypatch.context() as planted:
        planted.setattr(
            envelope_settlement,
            "quantised_allocation",
            lambda amount: quantised(amount / 2),
        )
        try:
            _widenings, short = residuals()
        except corridor_order.SeatError:
            return
    assert any(amount > 0.01 for amount in short)
