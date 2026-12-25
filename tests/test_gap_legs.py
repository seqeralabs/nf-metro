"""The lane plan's gap legs: each inter-column gap's landing legs and the way
they run, read by the exit-turn planner to hand a column standing on a leg
another leg runs against to the gap's joint allocation."""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest
from test_entry_frame_through_junction import STRANDED_BRANCH_MMD, _polylines

import nf_metro.layout.routing.exit_turns as exit_turns_module
from nf_metro.api import render_string
from nf_metro.layout import engine as engine_module
from nf_metro.layout.constants import (
    BUNDLE_TO_BUNDLE_CLEARANCE,
    CURVE_RADIUS,
    OFFSET_STEP,
)
from nf_metro.layout.lane_plan import GapLeg, gap_counter_runners
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import MetroGraph

ENTRY_RUNWAY_SIBLING = """\
%%metro title: Co-row feeders beside an entry runway
%%metro line: l0 | Red | #e6194b
%%metro line: l1 | Green | #3cb44b
%%metro line: l2 | Blue | #4363d8
graph LR
    subgraph sec0 [Trim]
        s0n0 -->|l2| s0n2
    end
    subgraph sec1 [Bin]
        s1n0[summarise]
    end
    subgraph sec2 [Quant]
        s2n0 -->|l0| s2n2
        s2n0 -->|l1| s2n1
        s2n1 -->|l1| s2n2
    end
    s1n2 -->|l0| s2n0
    s0n4 -->|l1| s2n0
    s0n0 -->|l1| s2n2
    s0n4 -->|l2| s1n0
    s0n4 -->|l2| s2n2
"""

MULTI_SOURCE = (
    Path(__file__).resolve().parent / "data" / "landing_deal" / "multi_source.mmd"
).read_text()


def _laid_out(text: str) -> MetroGraph:
    graph = parse_metro_mermaid(text)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        engine_module.compute_layout(graph)
    assert graph._lane_plan is not None
    return graph


def _legs(graph: MetroGraph) -> dict[int, set[tuple[str, str, tuple[str, ...], bool]]]:
    assert graph._lane_plan is not None
    return {
        gap: {(g.entry_id, g.source_id, g.lines, g.down) for g in legs}
        for gap, legs in graph._lane_plan.gap_legs.items()
    }


@pytest.mark.parametrize(
    ("text", "gap", "legs"),
    [
        (
            ENTRY_RUNWAY_SIBLING,
            0,
            {
                ("sec2__entry_left", "sec0__exit_right", ("l1",), True),
                ("sec1__entry_left", "__implicit____exit_right", ("l2",), False),
            },
        ),
        (
            STRANDED_BRANCH_MMD,
            1,
            {
                ("sec2__entry_left", "sec0__exit_right", ("l0", "l2"), False),
                ("sec3__entry_left", "sec1__exit_right", ("l1",), True),
            },
        ),
        (
            MULTI_SOURCE,
            2,
            {
                ("sec3__entry_right", "sec2__exit_right", ("l1", "l3"), True),
                ("sec3__entry_right", "sec1__exit_right", ("l2",), True),
                ("sec4__entry_left", "sec3__exit_right", ("l2",), False),
            },
        ),
    ],
    ids=["entry_runway_sibling", "stranded_branch", "multi_source"],
)
def test_a_gap_records_the_legs_landing_in_it_and_their_way(
    text: str, gap: int, legs: set[tuple[str, str, tuple[str, ...], bool]]
) -> None:
    assert _legs(_laid_out(text))[gap] == legs


RL_RETURN = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "curve_invariant_repros"
    / "rl_return_row_convergence.mmd"
).read_text()


def test_a_connector_from_beyond_the_gaps_other_column_lands_no_leg() -> None:
    recorded = {
        (entry, source)
        for legs in _legs(_laid_out(RL_RETURN)).values()
        for entry, source, _lines, _down in legs
    }
    assert ("cnv_calling__entry_right", "small_variants__exit_right") not in (recorded)
    assert ("annotation__entry_right", "structural_variants__exit_right") not in (
        recorded
    )


def test_a_level_or_off_column_connector_lands_no_leg() -> None:
    recorded = {
        (entry, source)
        for legs in _legs(_laid_out(STRANDED_BRANCH_MMD)).values()
        for entry, source, _lines, _down in legs
    }
    # sec1's level feeder and sec1's level branch into sec2 run straight in.
    assert ("sec1__entry_left", "sec0__exit_right") not in recorded
    assert ("sec2__entry_left", "sec1__exit_right") not in recorded


def test_counter_runners_share_a_row_and_run_the_other_way() -> None:
    graph = _laid_out(MULTI_SOURCE)
    found = gap_counter_runners(graph, "sec4__entry_left", "l2")
    assert found is not None
    gap, against = found
    assert gap == 2
    assert {(g.entry_id, g.lines) for g in against} == {
        ("sec3__entry_right", ("l1", "l3")),
        ("sec3__entry_right", ("l2",)),
    }
    assert all(isinstance(g, GapLeg) and g.down for g in against)
    assert gap_counter_runners(graph, "sec1__entry_left", "l0") is None


def test_a_column_beside_a_counter_runner_waits_for_the_joint_allocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[tuple[str, str | None, tuple[float, ...]]] = []
    real = exit_turns_module.build_exit_turn_execution

    def recording(*args: object, **kwargs: object) -> object:
        execution = real(*args, **kwargs)  # type: ignore[arg-type]
        built.extend(
            (p.source_id, p.legacy_reason, tuple(a.coordinate for a in p.axes))
            for p in execution.plans
            if p.source_id == "__junction___implicit____exit_right"
        )
        return execution

    monkeypatch.setattr(exit_turns_module, "build_exit_turn_execution", recording)
    svg = render_string(ENTRY_RUNWAY_SIBLING)
    assert svg
    first, *later = built
    assert first[1] == exit_turns_module.GAP_ALLOCATION_PENDING
    assert later and later[-1][1] is None
    assert later[-1][2]


def _vertical_x(points: list[tuple[float, float]], lo: float, hi: float) -> float:
    (x,) = {
        x0
        for (x0, _y0), (x1, _y1) in zip(points, points[1:])
        if x0 == x1 and lo < x0 < hi
    }
    return x


def test_a_leg_from_a_junction_inside_the_gap_turns_away_from_it() -> None:
    # __junction_sec1__exit_right stands in the 400..452 gap's left half: its
    # descent turns down a full corner radius past the junction and stands a
    # bundle clearance short of the bundle climbing into sec2.
    graph = _laid_out(STRANDED_BRANCH_MMD)
    polylines = _polylines(STRANDED_BRANCH_MMD)
    junction_x = graph.stations["__junction_sec1__exit_right"].x
    descent = _vertical_x(
        polylines["__junction_sec1__exit_right", "sec3__entry_left", "l1"], 400, 452
    )
    climb = [
        _vertical_x(
            polylines["__junction_sec0__exit_right", "sec2__entry_left", line], 400, 452
        )
        for line in ("l0", "l2")
    ]
    assert descent - junction_x >= CURVE_RADIUS
    assert descent <= min(climb) - BUNDLE_TO_BUNDLE_CLEARANCE


def test_a_lines_counter_running_leg_rides_its_loop_lane() -> None:
    # l2 loops into sec3's RIGHT entry and leaves sec3 up the same sec3..sec4
    # gap into sec4.  l1 and l3 run the loop along the bottom with l2, nested
    # concentric inside it at the graph pitch, and the riser stands on the
    # gap's centre.
    polylines = _polylines(MULTI_SOURCE)
    sections = _laid_out(MULTI_SOURCE).sections
    gap = (
        sections["sec3"].bbox_x + sections["sec3"].bbox_w,
        sections["sec4"].bbox_x,
    )

    def column(source: str, target: str, line: str) -> float:
        return _vertical_x(polylines[source, target, line], *gap)

    loop = column("sec1__exit_right", "sec3__entry_right", "l2")
    riser = column("sec3__exit_right", "sec4__entry_left", "l2")
    nest = sorted(
        column("sec2__exit_right", "sec3__entry_right", line) for line in ("l1", "l3")
    )
    assert [nest[1] - nest[0], loop - nest[1]] == [OFFSET_STEP, OFFSET_STEP]
    assert riser == sum(gap) / 2


def test_a_junction_branching_off_level_twice_keeps_its_bundles_order() -> None:
    # junction_19 sends svvcf off its level to both annotation and reports:
    # its legs are a fan, not one branch, so the gap keeps their order and
    # the map renders.
    svg = render_string(RL_RETURN)
    assert svg.lstrip().startswith("<")
