"""Every plan rule, shown on a map it decides and refused by a break of the
rule, and every member accounted for.

See :mod:`rule_witnesses` for the rows.
"""

from __future__ import annotations

import functools
import re

import pytest
from rule_drawing import draw
from rule_witnesses import ROOT, UNWITNESSED, WITNESSES, Witness

import nf_metro.layout.lane_rules as lane_rules_module
from nf_metro.layout.lane_rules import LaneRule
from nf_metro.layout.port_order_plan import OrderRule
from nf_metro.layout.routing.invariants import CurveInvariantError

_unbroken = functools.cache(draw)

STATEMENT_ONLY = frozenset(
    LaneRule[name]
    for name in re.findall(
        r"``([A-Z_]+)``", " ".join((lane_rules_module.__doc__ or "").split())
    )
)
"""The members the lane rules' module docstring says no entry names."""


@pytest.mark.parametrize("witness", WITNESSES, ids=lambda w: w.member.name)
def test_rule(witness: Witness, monkeypatch: pytest.MonkeyPatch) -> None:
    unbroken = _unbroken(witness.path)
    if witness.records is not None:
        witness.records(unbroken)
    witness.draws(unbroken)
    if witness.also is not None:
        second = _unbroken(witness.also.path)
        witness.also.records(second)
        witness.also.draws(second)
    with monkeypatch.context() as planted:
        witness.plant(planted)
        if witness.kill_by == "guard":
            with pytest.raises(CurveInvariantError, match=f"(?s){witness.guard}"):
                draw(witness.path)
            return
        broken = draw(witness.path)
    with pytest.raises(AssertionError):
        witness.draws(broken)


def test_every_rule_is_witnessed_or_listed_as_unwitnessed() -> None:
    witnessed = [w.member for w in WITNESSES]
    listed = [u.member for u in UNWITNESSED]
    assert sorted(m.value for m in witnessed + listed) == sorted(
        m.value for m in (*LaneRule, *OrderRule)
    )


def test_the_unwitnessed_rules_are_these() -> None:
    assert {u.member for u in UNWITNESSED} == {
        LaneRule.LOOP_LED_ORDER,
        LaneRule.MERGE_CYCLE_CROSSING,
        LaneRule.PERPENDICULAR_OWN,
        OrderRule.CYCLE,
        OrderRule.LINE_ID,
        OrderRule.PRIORITY,
        OrderRule.UNDECIDED,
        OrderRule.UPSTREAM_RANK,
    }


def test_every_unwitnessed_rule_has_a_verdict_and_an_owner() -> None:
    for entry in UNWITNESSED:
        assert entry.verdict in {"DEAD", "NO_WITNESS_YET", "FAIL_CLOSED"}
        assert entry.reason
        assert re.fullmatch(r"#\d+|7[a-z]{2}-[0-9a-z]+", entry.owner), entry.owner


def test_every_witness_is_a_committed_map_read_as_its_rule_says() -> None:
    """A rule some entry names is shown with its record; a direction or guard
    kill says why it is not a drawn one."""
    for witness in WITNESSES:
        also = [witness.also.path] if witness.also is not None else []
        for path in (witness.path, *also):
            assert path.relative_to(ROOT).parts[0] in {"examples", "tests"}
            assert path.is_file(), path
        assert witness.kill_by in {"drawn", "guard", "direction"}
        assert (witness.guard is not None) == (witness.kill_by == "guard")
        assert witness.note or witness.kill_by == "drawn"
    unrecorded = {w.member for w in WITNESSES if w.records is None}
    statements = {w.member for w in WITNESSES if w.member in STATEMENT_ONLY}
    assert unrecorded == statements | {LaneRule.LATER_PART_BUNDLES}
