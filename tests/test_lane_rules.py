"""The deciding-rule vocabulary of the lane and port-order plans.

Every rule the two plans apply is a member of :class:`LaneRule` or
:class:`OrderRule`, stated once, in the member's docstring.  A lane enters a
lane book only with the rule that set it, and the book hands back that rule
with every later move.
"""

from __future__ import annotations

import ast
import re
import warnings
from dataclasses import replace
from enum import Enum
from pathlib import Path

import pytest

import nf_metro.layout.lane_plan as lane_plan_module
from nf_metro.api import prepare_graph
from nf_metro.layout.lane_rules import LaneRule, LaneWhy, Step
from nf_metro.layout.port_order_plan import OrderRule

SRC = Path(lane_plan_module.__file__).parent
ROOT = Path(__file__).resolve().parents[1]


def _member_docstrings(path: Path, enum_name: str) -> dict[str, str]:
    """Each member of *enum_name* in *path* with the string literal after it."""
    tree = ast.parse(path.read_text())
    (cls,) = [
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == enum_name
    ]
    out: dict[str, str] = {}
    body = cls.body
    for stmt, after in zip(body, [*body[1:], None]):
        if not isinstance(stmt, ast.Assign):
            continue
        (target,) = stmt.targets
        assert isinstance(target, ast.Name)
        if (
            isinstance(after, ast.Expr)
            and isinstance(after.value, ast.Constant)
            and isinstance(after.value.value, str)
        ):
            out[target.id] = after.value.value
        else:
            out[target.id] = ""
    return out


RULE_ENUMS = [
    (SRC / "lane_rules.py", "LaneRule", LaneRule),
    (SRC / "port_order_plan.py", "OrderRule", OrderRule),
]


@pytest.mark.parametrize(("path", "name", "enum"), RULE_ENUMS, ids=lambda v: str(v))
def test_every_rule_member_states_its_rule(
    path: Path, name: str, enum: type[Enum]
) -> None:
    docs = _member_docstrings(path, name)
    assert set(docs) == {member.name for member in enum}
    assert [m for m, doc in docs.items() if len(doc.split()) < 6] == []


def _sentences(text: str) -> list[str]:
    """*text*'s statements: the drawing rules served and the facts read are
    citations, which members may share."""
    flat = " ".join(text.split()).split(" Reads: ")[0]
    return [
        s
        for s in re.split(r"(?<=[.;:])\s+", flat)
        if len(s.split()) >= 5 and not s.startswith("Serves drawing")
    ]


def test_no_rule_is_stated_twice() -> None:
    """A member's statement is the only one: neither plan's module docstring
    repeats a sentence of it, and no two members share one."""
    modules = " ".join(
        " ".join((ast.get_docstring(ast.parse(p.read_text())) or "").split())
        for p in (SRC / "lane_plan.py", SRC / "port_order_plan.py")
    )
    seen: dict[str, str] = {}
    repeated = []
    for path, name, _enum in RULE_ENUMS:
        for member, doc in _member_docstrings(path, name).items():
            for sentence in _sentences(doc):
                if sentence in modules:
                    repeated.append((member, "module docstring", sentence))
                if sentence in seen:
                    repeated.append((member, seen[sentence], sentence))
                seen[sentence] = member
    assert repeated == []


def test_a_why_ends_on_its_last_move() -> None:
    base = LaneWhy(LaneRule.FILL_PAST, ("a",), 2)
    assert base.final == 2
    moved = LaneWhy(
        LaneRule.FILL_PAST,
        ("a",),
        2,
        (Step(LaneRule.STEP_CLEAR, 3), Step(LaneRule.CLOSE_UP, 1)),
    )
    assert moved.final == 1


def test_a_move_to_the_lane_held_is_no_move() -> None:
    why = LaneWhy(LaneRule.FILL_PAST, ("a",), 2)
    assert why.moved(Step(LaneRule.STEP_CLEAR, 2)) is why
    stepped = why.moved(Step(LaneRule.STEP_CLEAR, 3))
    assert stepped.moved(Step(LaneRule.STEP_CLEAR, 4)).then == (
        Step(LaneRule.STEP_CLEAR, 4),
    )
    assert stepped.moved(Step(LaneRule.CLOSE_UP, 1)).then == (
        Step(LaneRule.STEP_CLEAR, 3),
        Step(LaneRule.CLOSE_UP, 1),
    )


def _book() -> lane_plan_module._Book[str]:
    book: lane_plan_module._Book[str] = lane_plan_module._Book()
    book.put("a", LaneWhy(LaneRule.RUN_FLOOR, ("a",), 0))
    book.put("b", LaneWhy(LaneRule.FILL_PAST, ("a",), 1))
    return book


def test_a_lane_book_takes_no_lane_without_its_rule() -> None:
    book = _book()
    with pytest.raises(TypeError):
        book["c"] = 2  # type: ignore[index]
    with pytest.raises(TypeError):
        book.put("c", 2)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        book.move("a", 3)  # type: ignore[arg-type]
    assert not hasattr(book, "__setitem__")
    assert not hasattr(book, "__delitem__")


def test_a_lane_book_reads_as_its_lanes() -> None:
    book = _book()
    assert book == {"a": 0, "b": 1}
    assert dict(book.items()) == {"a": 0, "b": 1}
    assert list(book.values()) == [0, 1]
    assert book.get("b") == 1 and book.get("c") is None and "a" in book
    assert book.why("b") == LaneWhy(LaneRule.FILL_PAST, ("a",), 1)


def test_a_lane_book_keeps_each_move_with_its_rule() -> None:
    book = _book()
    book.move("b", Step(LaneRule.CLOSE_UP, 4))
    assert book["b"] == 4
    assert book.why("b").then == (Step(LaneRule.CLOSE_UP, 4),)
    copied = book.copy()
    copied.move("a", Step(LaneRule.STEP_CLEAR, 7))
    assert copied.why("b") is book.why("b")
    assert book["a"] == 0 and copied["a"] == 7
    copied.drop("a")
    assert "a" not in copied and "a" in book


def test_a_lane_book_records_a_rule_agreeing_with_the_held_lane() -> None:
    book = _book()
    agreed = LaneWhy(LaneRule.SEAM_PIN, ("x", "e"), 1)
    book.fix("b", agreed)
    assert book["b"] == 1
    assert book.why("b").rule is LaneRule.FILL_PAST
    assert list(book.why("b").decisions()) == [
        LaneWhy(LaneRule.FILL_PAST, ("a",), 1, also=(agreed,)),
        agreed,
    ]
    with pytest.raises(ValueError):
        book.fix("a", LaneWhy(LaneRule.SEAM_PIN, ("x", "e"), 5))
    book.fix("c", agreed)
    assert book.why("c") is agreed


def test_a_decision_never_agrees_with_itself() -> None:
    """A rule fixing the lane it already decided adds no agreement, and an
    agreement that held agreements of its own lists them beside it."""
    book = _book()
    held = book.why("b")
    book.fix("b", held)
    assert book.why("b") == held
    first = LaneWhy(LaneRule.SEAM_PIN, ("x",), 1)
    second = LaneWhy(LaneRule.FAN_SLOT, ("y",), 1, also=(first,))
    book.fix("b", second)
    assert book.why("b").also == (replace(second, also=()), first)
    assert [d.rule for d in book.why("b").decisions()] == [
        LaneRule.FILL_PAST,
        LaneRule.FAN_SLOT,
        LaneRule.SEAM_PIN,
    ]


def test_a_why_lists_what_it_replaced() -> None:
    dropped = LaneWhy(LaneRule.PART_KEEP, ("s",), 0)
    why = LaneWhy(LaneRule.BUNDLED_PART, ("b",), 2, over=dropped)
    assert list(why.decisions()) == [why, dropped]


def test_the_planner_holds_every_lane_in_a_lane_book() -> None:
    """Every lane store the planner fills is a lane book, so every lane it
    seals came with its rule."""
    planners: list[lane_plan_module._Tracks] = []

    class Kept(lane_plan_module._Tracks):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            planners.append(self)

    path = ROOT / "examples" / "rnaseq_sections.mmd"
    with pytest.MonkeyPatch.context() as mp, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        mp.setattr(lane_plan_module, "_Tracks", Kept)
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    planner = planners[-1]
    assert isinstance(planner.lanes, lane_plan_module._Book)
    assert planner.seam_lanes
    assert all(
        isinstance(b, lane_plan_module._Book) for b in planner.seam_lanes.values()
    )
    tracks = graph._lane_plan.tracks
    assert set(tracks.lanes) <= set(tracks.why)
    assert {k: w.final for k, w in tracks.why.items() if k in tracks.lanes} == dict(
        tracks.lanes
    )
