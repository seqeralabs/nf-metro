"""The rule kernel: :func:`decide`, and the plan-time check of rule 5."""

from __future__ import annotations

import warnings
from dataclasses import replace
from pathlib import Path

import pytest

from nf_metro.layout.engine import compute_layout
from nf_metro.layout.lane_plan import (
    LANE_PLAN_STAGE,
    ForcedCrossing,
    LanePlan,
    recorded_lane_plan,
    seal_lane_plan,
    seam_order_breaches,
)
from nf_metro.layout.phases.guards import PhaseInvariantError
from nf_metro.layout.routing.invariants import CHECK_REGISTRY
from nf_metro.layout.rules import Hard, Rank, Rule, decide
from nf_metro.parser.mermaid import parse_metro_mermaid_file
from nf_metro.parser.model import LayoutGeometryWarning, MetroGraph

ROOT = Path(__file__).resolve().parents[1]
MAP = ROOT / "examples" / "cross_track_interchange.mmd"
EXIT, ENTRY = "prep__exit_right", "calling__entry_left"

_EVEN = Hard(Rule.NO_AVOIDABLE_CROSSING, lambda n: n % 2 == 0)
_SMALL = Rank("smallest", lambda n: n)
_TENS = Rank("fewest tens", lambda n: n // 10)


def test_rules_are_numbered_without_gaps() -> None:
    assert [int(rule) for rule in Rule] == list(range(1, len(Rule) + 1))


def test_decide_ranks_only_candidates_keeping_every_hard_rule() -> None:
    decision = decide([3, 14, 8, 21], [_EVEN], [_SMALL])
    assert (decision.choice, decision.decided_by) == (8, _SMALL)


def test_decide_names_the_first_criterion_that_separates_the_winner() -> None:
    decision = decide([12, 4, 26], [], [_TENS, _SMALL])
    assert (decision.choice, decision.decided_by) == (4, _TENS)
    decision = decide([14, 12, 16], [], [_TENS, _SMALL])
    assert (decision.choice, decision.decided_by) == (12, _SMALL)


def test_a_lone_candidate_is_decided_by_no_criterion() -> None:
    assert decide([2, 3], [_EVEN], [_SMALL]).decided_by is None


def test_no_candidate_keeping_the_hard_rules_decides_nothing() -> None:
    assert decide([1, 3], [_EVEN], [_SMALL]).choice is None


def test_rule_tags_on_checks_are_rules() -> None:
    tagged = {spec.name: spec.rule for spec in CHECK_REGISTRY if spec.rule}
    assert tagged["check_seam_approach_equals_departure"] is (
        Rule.BUNDLE_ORDER_ACROSS_SEAM
    )
    assert all(isinstance(rule, Rule) for rule in tagged.values())


def _laid() -> tuple[MetroGraph, LanePlan]:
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


def test_a_planned_seam_keeps_its_bundle_order() -> None:
    graph, plan = _laid()
    assert seam_order_breaches(graph, plan) == []


def test_a_seam_that_reverses_its_bundle_breaks_rule_5() -> None:
    graph, plan = _laid()
    (breach,) = seam_order_breaches(graph, _entry_reversed(plan))
    assert breach.startswith(f"{EXIT} -> {ENTRY} swaps")


def test_a_recorded_crossing_at_the_entry_excuses_the_swap() -> None:
    graph, plan = _laid()
    reversed_plan = _entry_reversed(plan)
    lines = reversed_plan.port_orders.orders[ENTRY].lines
    assert lines is not None
    section = graph.ports[ENTRY].section_id
    crossing = ForcedCrossing(section, None, lines, ENTRY)
    excused = replace(
        reversed_plan,
        tracks=replace(plan.tracks, forced=(*plan.tracks.forced, crossing)),
    )
    assert seam_order_breaches(graph, excused) == []


@pytest.mark.parametrize("permissive", [False, True])
def test_sealing_a_plan_that_breaks_rule_5(permissive: bool) -> None:
    graph, plan = _laid()
    graph.permissive = permissive
    graph._stages_completed.append(LANE_PLAN_STAGE)
    if permissive:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            seal_lane_plan(graph, _entry_reversed(plan))
        assert any(
            issubclass(w.category, LayoutGeometryWarning) and "rule 5" in str(w.message)
            for w in caught
        )
    else:
        with pytest.raises(PhaseInvariantError, match="rule 5"):
            seal_lane_plan(graph, _entry_reversed(plan))
