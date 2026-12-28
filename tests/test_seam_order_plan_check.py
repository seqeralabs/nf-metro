"""Drawing rule 5 checked on the lane plan: bundle order never changes across
a section boundary except by a recorded crossing."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

import nf_metro.layout.lane_plan as lane_plan
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.lane_plan import (
    ForcedCrossing,
    LanePlan,
    recorded_lane_plan,
    seam_order_breaches,
)
from nf_metro.layout.lane_rules import LaneRule
from nf_metro.layout.phases.guards import PhaseInvariantError
from nf_metro.parser.mermaid import parse_metro_mermaid_file
from nf_metro.parser.model import MetroGraph

MAP = Path(__file__).resolve().parents[1] / "examples" / "cross_track_interchange.mmd"
EXIT, ENTRY = "prep__exit_right", "calling__entry_left"


@pytest.fixture(scope="module")
def laid() -> tuple[MetroGraph, LanePlan]:
    graph = parse_metro_mermaid_file(MAP)
    compute_layout(graph)
    plan = recorded_lane_plan(graph)
    assert plan is not None
    return graph, plan


def _entry_reversed(plan: LanePlan) -> LanePlan:
    orders = dict(plan.port_orders.orders)
    entry = orders[ENTRY]
    assert entry.lines is not None and len(entry.lines) > 1
    orders[ENTRY] = replace(entry, lines=entry.lines[::-1])
    return replace(plan, port_orders=replace(plan.port_orders, orders=orders))


def test_a_planned_seam_keeps_its_bundle_order(
    laid: tuple[MetroGraph, LanePlan],
) -> None:
    graph, plan = laid
    assert seam_order_breaches(graph, plan) == []


def test_a_seam_that_reverses_its_bundle_is_a_breach(
    laid: tuple[MetroGraph, LanePlan],
) -> None:
    graph, plan = laid
    (breach,) = seam_order_breaches(graph, _entry_reversed(plan))
    assert breach.startswith(f"{EXIT} -> {ENTRY} swaps")


def test_a_recorded_crossing_at_the_entry_excuses_the_swap(
    laid: tuple[MetroGraph, LanePlan],
) -> None:
    graph, plan = laid
    reversed_plan = _entry_reversed(plan)
    lines = reversed_plan.port_orders.orders[ENTRY].lines
    assert lines is not None
    crossing = ForcedCrossing(
        graph.ports[ENTRY].section_id,
        None,
        lines,
        ENTRY,
        rule=LaneRule.SEAM_OPPOSED_CROSSING,
    )
    excused = replace(
        reversed_plan,
        tracks=replace(plan.tracks, forced=(*plan.tracks.forced, crossing)),
    )
    assert seam_order_breaches(graph, excused) == []


@pytest.mark.parametrize("validate", [True, False])
def test_a_validated_layout_raises_on_a_breach(
    monkeypatch: pytest.MonkeyPatch, validate: bool
) -> None:
    monkeypatch.setattr(
        lane_plan, "seam_order_breaches", lambda graph, plan: ["a -> b swaps"]
    )
    graph = parse_metro_mermaid_file(MAP)
    if validate:
        with pytest.raises(PhaseInvariantError, match="drawing rule 5"):
            compute_layout(graph, validate=True)
    else:
        compute_layout(graph, validate=False)
