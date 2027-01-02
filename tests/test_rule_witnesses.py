"""Every plan rule and vote kind, shown on a map it decides and refused by a
break of the rule, and every member accounted for.

See :mod:`rule_witnesses` and :mod:`corridor_rule_witnesses` for the rows.
"""

from __future__ import annotations

import functools
import re
from pathlib import Path

import corridor_rule_witnesses
import pytest
from rule_drawing import Drawn, draw, draw_source
from rule_witnesses import (
    FIXTURES,
    ROOT,
    UNWITNESSED,
    WITNESSES,
    Says,
    Shown,
    Witness,
)
from test_corridor_rules import STATEMENT_ONLY as CORRIDOR_STATEMENT_ONLY

import nf_metro.layout.lane_rules as lane_rules_module
from nf_metro.layout.corridor_order import SeatError
from nf_metro.layout.corridor_rules import CorridorRule, VoteKind
from nf_metro.layout.lane_rules import LaneRule
from nf_metro.layout.port_order_plan import OrderRule
from nf_metro.layout.routing.centrelines import SeamError
from nf_metro.layout.routing.invariants import CurveInvariantError
from nf_metro.parser.model import Edge

REFUSALS = (SeatError, SeamError, ValueError)

_OWNER = re.compile(r"#\d+|7[a-z]{2}-[0-9a-z]+")


def _draw(source: Path | str) -> Drawn:
    if isinstance(source, str):
        return draw_source(source, str(FIXTURES))
    return draw(source)


_unbroken = functools.cache(_draw)

STATEMENT_ONLY = frozenset(
    LaneRule[name]
    for name in re.findall(
        r"``([A-Z_]+)``", " ".join((lane_rules_module.__doc__ or "").split())
    )
)
"""The members the lane rules' module docstring says no entry names."""

ENUMS = (LaneRule, OrderRule, CorridorRule, VoteKind)


def _member_key(member: object) -> tuple[str, str]:
    return type(member).__name__, member.name  # type: ignore[attr-defined]


def _refused_subject(error: BaseException) -> set[str]:
    """What a refusal is about: the subject it states, else the connection
    passed to the innermost call on the way to the raise that takes one."""
    if isinstance(error, SeatError):
        return set(error.subject)
    frame = error.__traceback__
    found: set[str] = set()
    while frame is not None:
        code = frame.tb_frame.f_code
        for name in code.co_varnames[: code.co_argcount + code.co_kwonlyargcount]:
            value = frame.tb_frame.f_locals.get(name)
            if isinstance(value, Edge):
                found = {value.source, value.target, value.line_id}
        frame = frame.tb_next
    return found


def _holds(case: Shown) -> None:
    drawn = _unbroken(case.path)
    if case.records is not None:
        case.records(drawn)
    if case.draws is not None:
        case.draws(drawn)


def _refutes(case: Shown, monkeypatch: pytest.MonkeyPatch) -> None:
    assert case.plant is not None
    with monkeypatch.context() as planted:
        case.plant(planted)
        if case.kill_by == "guard":
            with pytest.raises(CurveInvariantError, match=f"(?s){case.guard}"):
                _draw(case.path)
            return
        if case.kill_by == "refused":
            with pytest.raises(REFUSALS, match=case.guard) as refused:
                _draw(case.path)
            assert set(case.subject) <= _refused_subject(refused.value), (
                _refused_subject(refused.value)
            )
            return
        broken = _draw(case.path)
    claim = case.records if case.kill_by == "record" else case.draws
    assert claim is not None
    with pytest.raises(AssertionError):
        claim(broken)


def _rows(*enums: type) -> list[Witness]:
    return [w for w in WITNESSES if isinstance(w.member, enums)]


def _show_and_refute(witness: Witness, monkeypatch: pytest.MonkeyPatch) -> None:
    for case in (witness, *witness.also):
        _holds(case)
    for case in (witness, *witness.also):
        if case.plant is not None:
            _refutes(case, monkeypatch)


@pytest.mark.parametrize(
    "witness", _rows(LaneRule, OrderRule), ids=lambda w: w.member.name
)
def test_rule(witness: Witness, monkeypatch: pytest.MonkeyPatch) -> None:
    _show_and_refute(witness, monkeypatch)


@pytest.mark.parametrize(
    "witness", _rows(CorridorRule, VoteKind), ids=lambda w: w.member.name
)
def test_corridor_rule(witness: Witness, monkeypatch: pytest.MonkeyPatch) -> None:
    _show_and_refute(witness, monkeypatch)


def test_every_rule_is_witnessed_or_listed_as_unwitnessed() -> None:
    witnessed = [w.member for w in WITNESSES]
    listed = [u.member for u in UNWITNESSED]
    assert sorted(map(_member_key, witnessed + listed)) == sorted(
        _member_key(m) for enum in ENUMS for m in enum
    )


def test_the_unwitnessed_rules_are_these() -> None:
    assert {u.member for u in UNWITNESSED} == {
        CorridorRule.OUTSIDE_PINS,
        LaneRule.LOOP_LED_ORDER,
        LaneRule.MERGE_CYCLE_CROSSING,
        LaneRule.PERPENDICULAR_OWN,
        OrderRule.CYCLE,
        OrderRule.LINE_ID,
        OrderRule.PRIORITY,
        OrderRule.UNDECIDED,
        OrderRule.UPSTREAM_RANK,
    }


def test_every_branch_gap_is_a_witnessed_rule_s_with_an_owner() -> None:
    witnessed = {_member_key(w.member) for w in WITNESSES}
    for gap in corridor_rule_witnesses.BRANCH_GAPS:
        assert _member_key(gap.member) in witnessed, gap.member
        assert gap.branch and gap.reason
        assert _OWNER.fullmatch(gap.owner), gap.owner


def test_every_unwitnessed_rule_has_a_verdict_and_an_owner() -> None:
    for entry in UNWITNESSED:
        assert entry.verdict in {"DEAD", "NO_WITNESS_YET", "FAIL_CLOSED"}
        assert entry.reason
        assert _OWNER.fullmatch(entry.owner), entry.owner


_HELD_SOURCES = {
    CorridorRule.PAST_EACH_OTHER: corridor_rule_witnesses._GAP_CROSSING_FAN,
    CorridorRule.JOG: corridor_rule_witnesses.THREE_PACKED,
}


def test_every_witness_is_a_committed_map_read_as_its_rule_says() -> None:
    """Every map is committed, save PAST_EACH_OTHER's and JOG's, held as source
    text.  A rule a committed map records is shown with that record, and a
    witness whose ``kill_by`` is neither ``drawn`` nor ``refused`` carries a
    note."""
    for witness in WITNESSES:
        for case in (witness, *witness.also):
            if isinstance(case.path, str):
                assert case.path is _HELD_SOURCES[witness.member]
            else:
                assert case.path.relative_to(ROOT).parts[0] in {"examples", "tests"}
                assert case.path.is_file(), case.path
            assert case.kill_by in {"drawn", "guard", "direction", "refused", "record"}
            assert (case.guard is not None) == (case.kill_by in {"guard", "refused"})
            assert bool(case.subject) == (case.kill_by == "refused")
            if case.kill_by in {"drawn", "direction"}:
                assert case.draws is not None, witness.member
            if case.kill_by == "record":
                assert case.records is not None, witness.member
        assert witness.note or witness.kill_by in {"drawn", "refused"}
        if isinstance(witness.member, CorridorRule | VoteKind):
            assert all(case.plant for case in witness.also), witness.member
    unrecorded = {w.member for w in WITNESSES if w.records is None}
    statements = {
        w.member
        for w in WITNESSES
        if w.member in STATEMENT_ONLY
        or w.member in CORRIDOR_STATEMENT_ONLY - {CorridorRule.BLOCK_JOIN}
    }
    assert unrecorded == statements | {LaneRule.LATER_PART_BUNDLES}


def test_every_corridor_witness_records_an_entry_naming_its_member() -> None:
    """Each corridor rule or vote kind witness asserts a record value naming its
    member, except a member no entry names and THROUGH, whose statement an entry
    shows without naming it."""
    unnamed = CORRIDOR_STATEMENT_ONLY | {CorridorRule.THROUGH}
    for witness in WITNESSES:
        member = witness.member
        if not isinstance(member, CorridorRule | VoteKind) or member in unnamed:
            continue
        values = [
            value
            for case in (witness, *witness.also)
            if isinstance(case.records, Says)
            for _name, found in case.records.places
            for value in found
        ]
        assert any(re.search(rf"\b{member.name}\b", v) for v in values), member
