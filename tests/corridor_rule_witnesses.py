"""One witness per corridor rule and vote kind, registered beside the lane and
order rules of :mod:`rule_witnesses`.

A leg is named ``"<key> <source>><target>(<line>)"``: the corridor key it is
drawn along and the connection it belongs to, with a fork junction written
``J:`` and a merge junction ``M:``.  A record entry is named and written as
:mod:`corridor_record` writes it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from corridor_record import entries, whys
from rule_drawing import Drawn, Edge, draw
from rule_witnesses import (
    FIXTURES,
    REGRESSIONS,
    REPROS,
    ROOT,
    TOPOLOGIES,
    UNWITNESSED,
    WITNESSES,
    Plant,
    Rule,
    Says,
    Shown,
    Unwitnessed,
    Witness,
    _each,
    _gut,
    _swap,
)
from test_fan_plans import _GAP_CROSSING_FAN
from test_packed_cell_same_line_handoff import THREE_PACKED

import nf_metro.layout.corridor_order as co
from nf_metro.layout.constants import (
    BUNDLE_TO_BUNDLE_CLEARANCE,
    EDGE_TO_BUNDLE_CLEARANCE,
    SAME_COORD_TOLERANCE,
)
from nf_metro.layout.corridor_rules import CorridorRule, CorridorWhy, VoteKind
from nf_metro.layout.pass_metrics import bypass_clearance, graph_layout_context

EXAMPLES = ROOT / "examples"
RUN_PATTERNS = FIXTURES / "run_patterns"
FIXTURE_TOPOLOGIES = FIXTURES / "topologies"

Claim = Callable[[Drawn], None]


def _row(
    member: Rule,
    path: Path | str,
    *,
    plant: Plant,
    records: Claim | None = None,
    draws: Claim | None = None,
    kill_by: str = "drawn",
    guard: str | None = None,
    subject: tuple[str, ...] = (),
    note: str = "",
    also: tuple[Shown, ...] = (),
) -> None:
    WITNESSES.append(
        Witness(
            path,
            records,
            draws,
            plant,
            kill_by,
            guard,
            subject,
            member=member,
            note=note,
            also=also,
        )
    )


def _says(name: str, *values: str) -> Says:
    return Says(((name, values),))


# ---- what a map draws


def _edge(spec: str) -> Edge:
    source, rest = spec.split(">")
    target, line = rest.rstrip(")").split("(")
    return (_long(source), _long(target), line)


def _long(node: str) -> str:
    return node.replace("J:", "__junction_").replace("M:", "__merge_")


def _at_leg(d: Drawn, leg: str) -> list[float]:
    key, edge = leg.split(" ", 1)
    return d.legs(key, _edge(edge))


def _one(d: Drawn, leg: str) -> float:
    (found,) = _at_leg(d, leg)
    return found


_LEFT_SIGN = {"D": 1, "U": -1, "R": -1, "L": 1}


def _travel_left(left: str, right: str) -> Claim:
    """*left* is drawn on *right*'s travel-left."""

    def check(d: Drawn) -> None:
        sign = _LEFT_SIGN[left.split(" ")[0][-1]]
        assert all(
            sign * a > sign * b for a in _at_leg(d, left) for b in _at_leg(d, right)
        ), (_at_leg(d, left), _at_leg(d, right))

    return check


def _below(low: str, high: str) -> Claim:
    """*low* is drawn at smaller coordinates across its strip than *high*."""

    def check(d: Drawn) -> None:
        assert max(_at_leg(d, low)) < min(_at_leg(d, high)), (
            _at_leg(d, low),
            _at_leg(d, high),
        )

    return check


def _apart(a: str, b: str, gap: float) -> Claim:
    def check(d: Drawn) -> None:
        assert abs(_one(d, a) - _one(d, b)) == pytest.approx(gap), (
            _one(d, a),
            _one(d, b),
        )

    return check


def _lies(leg: str, at: float) -> Claim:
    def check(d: Drawn) -> None:
        assert _one(d, leg) == pytest.approx(at), _one(d, leg)

    return check


def _off_box(leg: str, section: str, side: str, gap: float) -> Claim:
    """*leg* runs *gap* outside *section*'s *side* edge."""

    def check(d: Drawn) -> None:
        box = d.graph.sections[section]
        at = {
            "left": box.bbox_x - gap,
            "right": box.bbox_x + box.bbox_w + gap,
            "top": box.bbox_y - gap,
            "bottom": box.bbox_y + box.bbox_h + gap,
        }[side]
        _lies(leg, at)(d)

    return check


def _between_boxes(leg: str, upper: str, lower: str) -> Claim:
    """*leg* runs below *upper*'s box and above *lower*'s."""

    def check(d: Drawn) -> None:
        above, below = d.graph.sections[upper], d.graph.sections[lower]
        assert above.bbox_y + above.bbox_h < _one(d, leg) < below.bbox_y

    return check


def _hug(axis: str) -> float:
    return co.hug_clearance(axis, bypass_clearance())


def _lines_cross(a: str, b: str) -> Claim:
    def check(d: Drawn) -> None:
        assert d.lines_cross(a, b), (a, b)

    return check


def _detour_lane_holds_another_leg(path: Path) -> Claim:
    """Some detour's item on *path*'s map holds a leg that is no detour."""

    def check(_: Drawn) -> None:
        riding: list[Any] = []

        def around(real: Any, self: Any, cos: Any, linked: Any, item: Any) -> Any:
            legs = list(zip(item, self.entries, strict=True))
            detours = {it for it, e in legs if e.detour}
            riding.extend(e.edge for it, e in legs if it in detours and not e.detour)
            return real(self, cos, linked, item)

        with pytest.MonkeyPatch.context() as spying:
            _wrap(co._Rule, "votes", around)(spying)
            draw(path)
        assert riding, "no detour lane holds another leg"

    return check


# ---- breaking a rule


def _wrap(owner: Any, name: str, around: Callable[..., Any]) -> Plant:
    """``owner.name`` replaced by *around*, called with the replaced function
    ahead of its arguments."""

    def make(real: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            return around(real, *args, **kwargs)

        return wrapped

    return _swap(owner, name, make)


def _tier(member: CorridorRule, change: Callable[[Any, list[Any]], Any]) -> Plant:
    """*member*'s tier counts *change* of the votes it selects."""

    def make(tiers: Any) -> Any:
        return tuple(
            (rule, (lambda votes, s=select: change(s, votes)))
            if rule is member
            else (rule, select)
            for rule, select in tiers
        )

    return _swap(co, "TIERS", make)


def _reversed_tier(member: CorridorRule) -> Plant:
    return _tier(
        member,
        lambda select, votes: [v._replace(relation=-v.relation) for v in select(votes)],
    )


def _minority_wins(select: Any, votes: list[Any]) -> list[Any]:
    counted = select(votes)
    if len({v.relation for v in counted}) < 2:
        return counted
    return [v._replace(relation=-v.relation) for v in counted]


def _answer_reversed(owner: Any, method: str, member: CorridorRule) -> Plant:
    def around(real: Any, self: Any, a: Any, b: Any) -> Any:
        found = real(self, a, b)
        if found is not None and found[1].rule is member:
            return not found[0], found[1]
        return found

    return _wrap(owner, method, around)


def _never_apart() -> Plant:
    return _wrap(
        co.Rigid,
        "low_why",
        lambda real, self, a, b: real(replace(self, span={}), a, b),
    )


def _turned_before_apart() -> Plant:
    def around(real: Any, self: Any, a: Any, b: Any) -> Any:
        found = real(replace(self, span={}), a, b)
        if found is not None and found[1].rule is CorridorRule.TURNED:
            return found
        return real(self, a, b)

    return _wrap(co.Rigid, "low_why", around)


def _rest_whatever_flank() -> Plant:
    """Two lanes in different gaps lie by their gaps though they rest against
    one flank."""

    def around(real: Any, self: Any, a: Any, b: Any) -> Any:
        found = real(self, a, b)
        ra, rb = self.rest.get(a), self.rest.get(b)
        if found is None and ra is not None and rb is not None and ra[0] != rb[0]:
            return ra[0] < rb[0], CorridorWhy(CorridorRule.REST)
        return found

    return _wrap(co.Rigid, "low_why", around)


def _only_the_high_block_s_turns_pass() -> Plant:
    """Only a turn of the high block crosses a line running past it."""

    def straight(x: Any) -> Any:
        start, end = replace(x.start, side=0), replace(x.end, side=0)
        return replace(
            x,
            start=start,
            end=end,
            run_start=start if x.start is x.run_start else x.run_start,
            run_end=end if x.end is x.run_end else x.run_end,
        )

    return _wrap(
        co._Seating,
        "passes_corner",
        lambda real, self, low, high: real(self, [straight(x) for x in low], high),
    )


def _low_side(rewrite: Callable[[Any, Any, Any], tuple[Any, Any]]) -> Plant:
    def around(real: Any, self: Any, pairs: Any, *args: Any, **kwargs: Any) -> Any:
        low, why = real(self, pairs, *args, **kwargs)
        return rewrite(pairs, low, why)

    return _wrap(co._Rule, "_low_travel", around)


def _low_reversed(applies: Callable[[Any], bool]) -> Plant:
    def rewrite(pairs: Any, low: Any, why: Any) -> tuple[Any, Any]:
        if applies(why):
            low = next(k.travel for k in pairs[0] if k.travel is not low)
        return low, why

    return _low_side(rewrite)


def _low_decided_by(member: CorridorRule) -> Plant:
    return _low_reversed(lambda why: why.rule is member)


def _forgetting_cancelled_weights(pairs: Any, low: Any, why: Any) -> tuple[Any, Any]:
    if why.rule is CorridorRule.LOW_LEAD:
        kept = tuple(r for r in why.over if r is not CorridorRule.LOW_WEIGHED)
        why = replace(why, over=kept)
    return low, why


def _first_chain_only() -> Plant:
    """An item order weighs the first chain of each relation alone."""

    def around(real: Any, *args: Any) -> Any:
        chains = {key: dict(list(found.items())[:1]) for key, found in args[7].items()}
        return real(*args[:7], chains, *args[8:])

    return _wrap(co, "_item_whys", around)


def _merge_says(member: CorridorRule, instead: Callable[[Any, Any], Any]) -> Plant:
    """Where ``merge_why`` names *member*, it returns ``instead(why, keyed)``,
    *keyed* being the why of the merge key's order."""

    def around(real: Any, *args: Any) -> Any:
        found = real(*args)
        return instead(found, args[7]) if found.rule is member else found

    return _wrap(co, "merge_why", around)


def _relabelled(member: CorridorRule) -> Plant:
    return _merge_says(
        member, lambda found, keyed: replace(found, rule=CorridorRule.LINE_ORDER)
    )


def _merge_keys_inherited() -> Plant:
    """Each item of a merge goes under the least key of every item it
    reaches."""

    def around(real: Any, items: Any, succ: Any, key: Any, **kwargs: Any) -> Any:
        def least(item: Any, seen: frozenset[Any] = frozenset()) -> Any:
            return min(
                (
                    key(item),
                    *(least(n, seen | {item}) for n in succ[item] if n not in seen),
                )
            )

        return real(items, succ, lambda item: (least(item), key(item)), **kwargs)

    return _wrap(co, "merge_relations", around)


def _lightest_relation_breaks_a_cycle() -> Plant:
    def around(real: Any, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("weight") is not None:
            kwargs["weight"] = {k: -v for k, v in kwargs["weight"].items()}
        return real(*args, **kwargs)

    return _wrap(co, "merge_relations", around)


def _no_crossings(member: CorridorRule) -> Plant:
    def around(real: Any, *args: Any, **kwargs: Any) -> Any:
        orders = real(*args, **kwargs)
        kept = tuple(c for c in orders.crossings if c.why.rule is not member)
        return replace(orders, crossings=kept)

    return _wrap(co, "decide_orders", around)


def _backwards(inputs: Any) -> Any:
    """*inputs* with every line's declared priority negated."""
    return replace(
        inputs, priority={line: -rank for line, rank in inputs.priority.items()}
    )


def _priority_reversed(owner: Any, name: str) -> Plant:
    """``owner.name`` reads every line's declared priority backwards."""

    def around(real: Any, self: Any, *args: Any) -> Any:
        inputs = self.inputs
        self.inputs = _backwards(inputs)
        try:
            return real(self, *args)
        finally:
            self.inputs = inputs

    return _wrap(owner, name, around)


def _inputs_priority_reversed() -> Plant:
    def around(real: Any, *args: Any, **kwargs: Any) -> Any:
        return _backwards(real(*args, **kwargs))

    return _wrap(co, "order_inputs", around)


def _last_visit_first() -> Plant:
    return _wrap(
        co._Rule,
        "item_key",
        lambda real, self, it: (*real(self, it)[:2], -it[2]),
    )


def _blocks_swapped(group: Any, at: list[int]) -> Any:
    """*group* with blocks ``i`` and ``i + 1`` exchanged for each ``i`` of
    *at*."""
    order = list(range(len(group.blocks)))
    for i in at:
        order[i], order[i + 1] = order[i + 1], order[i]
    where = {old: new for new, old in enumerate(order)}
    spaced = sorted(
        (
            (*sorted((where[low], where[high])), gap, why)
            for (low, high, gap), why in zip(group.spacings, group.spacing_why)
        ),
        key=lambda row: row[:3],
    )
    return replace(
        group,
        blocks=tuple(group.blocks[k] for k in order),
        spacings=tuple(row[:3] for row in spaced),
        spacing_why=tuple(row[3] for row in spaced),
        seated=tuple(
            sorted(tuple(sorted((where[a], where[b]))) for a, b in group.seated)
        ),
        joins=tuple(
            sorted(
                (*sorted((where[a], where[b])), *rest) for a, b, *rest in group.joins
            )
        ),
    )


def _seat_order_reversed(member: CorridorRule) -> Plant:
    def around(real: Any, self: Any, blocks: Any) -> Any:
        for group in real(self, blocks):
            at: list[int] = []
            for i, why in enumerate(group.order_why):
                if why.rule is member and (not at or i > at[-1] + 1):
                    at.append(i)
            yield _blocks_swapped(group, at) if at else group

    return _wrap(co._Seating, "groups", around)


def _without_own_hug() -> Plant:
    def around(real: Any, self: Any, block: Any, members: Any) -> Any:
        with pytest.MonkeyPatch.context() as inner:
            inner.setattr(co, "hug_clearance", lambda axis, clearance: 0.0)
            return real(self, block, members)

    return _wrap(co._Seating, "own_seat", around)


def _rooms_reversed() -> Plant:
    def around(real: Any, *args: Any) -> Any:
        found = real(*args)
        return None if found is None else not found

    return _wrap(co._Seating, "low_by_room", around)


def _sits(member: CorridorRule, side: Callable[[int], int]) -> Plant:
    """A block that *member* seats takes ``side(found)`` in place of the side
    ``block_seat`` finds."""

    def around(real: Any, block: Any, stretch: Any) -> Any:
        found, why = real(block, stretch)
        return (side(found) if why.rule is member else found), why

    return _wrap(co, "block_seat", around)


def _lane_moved(
    member: CorridorRule,
    moves: Callable[[Any, Any], bool],
    to: Callable[[Any, Any], int],
) -> Plant:
    """Each lane indexed by *member* for which ``moves(lane, earlier_lanes)``
    holds takes the index ``to(lane, block_lanes)``."""

    def around(real: Any, self: Any, ordered: Any, members_of: Any) -> Any:
        for key, block, span in real(self, ordered, members_of):
            lanes = tuple(
                replace(lane, index=to(lane, block.lanes))
                if lane.why.rule is member and moves(lane, block.lanes[:n])
                else lane
                for n, lane in enumerate(block.lanes)
            )
            if lanes != block.lanes:
                moved = replace(block, lanes=lanes)
                self.block_members[id(moved)] = self.block_members[id(block)]
                self.block_place[id(moved)] = self.block_place[id(block)]
                block = moved
            yield key, block, span

    return _wrap(co._Seating, "channel_blocks", around)


def _owes(method: str, member: CorridorRule, gap: float) -> Plant:
    """The spacing *method* sets by *member* is *gap*."""

    def around(real: Any, *args: Any) -> Any:
        owed, why = real(*args)
        return (gap if why.rule is member else owed), why

    return _wrap(co._Seating, method, around)


def _forked_as_unforked() -> Plant:
    return _wrap(
        co._Seating,
        "spacing_why",
        lambda real, self, a, b, gap, fork: real(self, a, b, gap, False),
    )


def _fan_shares_lines() -> Plant:
    """One fan's arms owe nothing whether or not a line has a riser on both
    sides."""

    def around(real: Any, self: Any, a: Any, b: Any) -> bool:
        renamed = [replace(e, edge=(e.edge[0], e.edge[1], f"{e.line}'")) for e in b]
        turns = {e.edge: e.turn for e, _ in self.inputs.runs}
        if not {x.key.travel for x in a}.isdisjoint(y.key.travel for y in b):
            return False
        return len({x.edge[0] for x in (*a, *renamed)}) == 1 and all(
            x.run <= 1 and self.folded[x.edge][x.run].lateral == ("gap", turns[x.edge])
            for x in (*a, *b)
        )

    return _wrap(co._Seating, "one_fan", around)


def _through_unstated() -> Plant:
    def around(real: Any, self: Any, low: int, high: int, why: Any) -> None:
        if why.rule is not CorridorRule.THROUGH:
            real(self, low, high, why)

    return _wrap(co._Stated, "state", around)


def _vote_kind(kind: VoteKind, change: Callable[[Any], Any]) -> Plant:
    def around(real: Any, casts: Any) -> Any:
        vote = real(casts)
        return change(vote) if vote.kind is kind else vote

    return _wrap(co, "_stated", around)


def _turned_round(kind: VoteKind) -> Plant:
    return _vote_kind(kind, lambda vote: vote._replace(relation=-vote.relation))


def _uncast(kind: VoteKind) -> Plant:
    return _vote_kind(kind, lambda vote: vote._replace(relation=0, counts=False))


def _chainless() -> Plant:
    def around(real: Any, self: Any, cos: Any, item: Any) -> Any:
        chains = real(self, cos, item)
        chains.links.clear()
        chains.linked.clear()
        chains.root = list(range(len(cos)))
        return chains

    return _wrap(co._Rule, "chains", around)


def _leg_turner() -> Plant:
    """A leg turns as its own lane unless it is a detour itself."""

    def turner(self: Any, e: Any) -> tuple[str, int | None]:
        i = self.index[(e.edge, e.ordinal)]
        line, lane = self.lane[i]
        return line, lane if self.entries[i].detour else None

    return _gut(co._Rule, "turner", turner)


# ---- order tiers

_SRC_CONT_INSIDE = _says(
    "item x:src|cont:D green<red",
    "MAJORITY votes(TURN_INSIDE+ J:src__exit_right>far__entry_top(green) 2 end)",
)
_SRC_CONT_LEFT = _travel_left(
    "x:src|cont:D J:src__exit_right>far__entry_top(green)",
    "x:src|cont:D J:src__exit_right>mid__entry_left(red)",
)

_row(
    CorridorRule.MAJORITY,
    REGRESSIONS / "approach_order_interleaved_feeders.mmd",
    records=_says(
        "item y:z2|margin:R m0<m1",
        "MAJORITY votes(TURN_INSIDE+ z2__exit_right>z3__entry_left(m0) 0 start, "
        "TURN_INSIDE- J:z1__exit_right>z3__entry_left(m1) 1 start, "
        "TURN_TOGETHER+ J:z0__exit_right>z3__entry_left(m0) 3 end)",
    ),
    draws=_travel_left(
        "y:z2|margin:R J:z0__exit_right>z3__entry_left(m0)",
        "y:z2|margin:R J:z1__exit_right>z3__entry_left(m1)",
    ),
    plant=_tier(CorridorRule.MAJORITY, _minority_wins),
    also=(
        Shown(
            TOPOLOGIES / "same_line_fan_distinct_descent.mmd",
            records=_SRC_CONT_INSIDE,
            draws=_SRC_CONT_LEFT,
            plant=_tier(CorridorRule.MAJORITY, lambda select, votes: list(votes)),
        ),
    ),
)

_row(
    CorridorRule.TOGETHER_TIE,
    REGRESSIONS / "perp_entry_column_two_feeders.mmd",
    records=_says(
        "item x:sec3|margin:D l2<l4",
        "TOGETHER_TIE votes(TURN_TOGETHER+ sec3__exit_right>sec4__entry_bottom(l2) "
        "2 end) over(MAJORITY)",
    ),
    draws=_travel_left(
        "x:sec3|margin:D sec3__exit_right>sec4__entry_bottom(l2)",
        "x:sec3|margin:D J:sec2__exit_right>sec4__entry_bottom(l4)",
    ),
    plant=_reversed_tier(CorridorRule.TOGETHER_TIE),
)

_row(
    CorridorRule.TURN_OFF_TIE,
    TOPOLOGIES / "opposing_bypass_corridor.mmd",
    records=_says(
        "item y:reporting|orf_calling:R rnaseq<ribo",
        "TURN_OFF_TIE votes(TURN_INSIDE+ J:quantification__exit_right>"
        "orf_calling__entry_top(ribo) 1 end) over(MAJORITY, TOGETHER_TIE)",
    ),
    draws=_travel_left(
        "y:reporting|orf_calling:R "
        "J:alignment__exit_right>novel_transcripts__entry_top(rnaseq)",
        "y:reporting|orf_calling:R "
        "J:quantification__exit_right>orf_calling__entry_top(ribo)",
    ),
    plant=_reversed_tier(CorridorRule.TURN_OFF_TIE),
    also=(
        Shown(
            TOPOLOGIES / "fold_split_targets.mmd",
            records=_says(
                "item x:margin|branch_right:D left_path<right_path",
                "JOIN_TIE votes(TURN_INSIDE+ branch_left__exit_bottom>"
                "finish__entry_top(left_path) 1 start) over(MAJORITY, TOGETHER_TIE, "
                "TURN_OFF_TIE)",
            ),
            draws=_travel_left(
                "x:margin|branch_right:D "
                "branch_left__exit_bottom>finish__entry_top(left_path)",
                "x:margin|branch_right:D "
                "J:start__exit_right>branch_right__entry_left(right_path)",
            ),
            plant=_tier(
                CorridorRule.TURN_OFF_TIE,
                lambda select, votes: [
                    v for v in votes if v.kind is VoteKind.TURN_INSIDE and not v.join
                ],
            ),
        ),
    ),
)

_row(
    CorridorRule.JOIN_TIE,
    TOPOLOGIES / "tb_left_exit_step.mmd",
    records=_says(
        "item x:src|align:D c<d",
        "JOIN_TIE votes(TURN_INSIDE+ align__exit_left>post__entry_right(c) 0 start) "
        "over(MAJORITY, TOGETHER_TIE, TURN_OFF_TIE)",
    ),
    draws=_travel_left(
        "x:src|align:D align__exit_left>post__entry_right(c)",
        "x:src|align:D J:src__exit_right>blocker__entry_left(d)",
    ),
    plant=_reversed_tier(CorridorRule.JOIN_TIE),
)

_row(
    CorridorRule.FIRST_SECTION_TIE,
    FIXTURES / "target_entry_runway_bypass.mmd",
    records=_says(
        "low y:feeder_l2|feeder_l1",
        "R LOW_WEIGHED read(l1, l2) by[FIRST_SECTION_TIE votes(TURN_INSIDE+ "
        "J:align__exit_right>branch_b__entry_right(l1) 2 start) over(MAJORITY, "
        "TOGETHER_TIE, TURN_OFF_TIE, JOIN_TIE)]",
    ),
    draws=_below(
        "y:feeder_l2|feeder_l1:R J:align__exit_right>branch_b__entry_right(l1)",
        "y:feeder_l2|feeder_l1:L J:feeder_l2__exit_right>target__entry_left(l2)",
    ),
    plant=_reversed_tier(CorridorRule.FIRST_SECTION_TIE),
)

_SEC_C_D_BELOW = (
    _below(
        "x:secC|secD:D secC__exit_right>secE__entry_left(a)",
        "x:secC|secD:U J:secA__exit_right>secD__entry_left(c)",
    ),
    _below(
        "x:secC|secD:D secC__exit_right>secE__entry_left(b)",
        "x:secC|secD:U J:secA__exit_right>secD__entry_left(c)",
    ),
)
_SEC_C_D_WEIGHED = _says(
    "low x:secC|secD",
    "D LOW_WEIGHED read(a, b, c) by["
    "PLACED_TIE votes(TURN_ALONG_COUNTER+ J:secA__exit_right>secD__entry_left(c) 3 "
    "end, TURN_ALONG_COUNTER+ secC__exit_right>secE__entry_left(a) 0 start) "
    "over(MAJORITY, TOGETHER_TIE, TURN_OFF_TIE, JOIN_TIE, FIRST_SECTION_TIE); "
    "PLACED_TIE votes(TURN_ALONG_COUNTER+ J:secA__exit_right>secD__entry_left(c) 3 "
    "end, TURN_ALONG_COUNTER+ secC__exit_right>secE__entry_left(b) 0 start) "
    "over(MAJORITY, TOGETHER_TIE, TURN_OFF_TIE, JOIN_TIE, FIRST_SECTION_TIE)]",
)

_row(
    CorridorRule.PLACED_TIE,
    TOPOLOGIES / "disjoint_sameline_trunks.mmd",
    records=_SEC_C_D_WEIGHED,
    draws=_each(*_SEC_C_D_BELOW),
    plant=_reversed_tier(CorridorRule.PLACED_TIE),
)

# ---- item orders

_row(
    CorridorRule.WEIGHED,
    TOPOLOGIES / "merge_feeders_three_columns.mmd",
    records=_says(
        "item x:c|d:D main<report",
        "WEIGHED votes(TURN_INSIDE+ J:a__exit_right>M:e__entry_left__report(report) "
        "3 start, TURN_TOGETHER+ J:c__exit_right>e__entry_left(main) 0 start, "
        "TURN_TOGETHER+ J:c__exit_right>e__entry_left(main) 1 end)",
    ),
    plant=_first_chain_only(),
    kill_by="record",
    note="No committed map records chains behind a weighed item order, and the "
    "order it names is the one its first chain states.",
    also=(
        Shown(
            TOPOLOGIES / "stacked_top_entry_flanked_riser_crossline.mmd",
            records=_says(
                "low x:b|d",
                "D LOW_WEIGHED read(main, report, side) over(FIRST_SECTION_TIE) "
                "by[MAJORITY votes(TURN_ALONG_COUNTER+ "
                "b__exit_right>c__entry_top(side) 0 start, TURN_ALONG_COUNTER+ "
                "c__exit_right>d__entry_left(report) 3 end)]",
            ),
            draws=_below(
                "x:b|d:D b__exit_right>c__entry_top(side)",
                "x:b|d:U c__exit_right>d__entry_left(report)",
            ),
            plant=_gut(co, "_TIED_MARGIN", 2.0),
        ),
        Shown(
            TOPOLOGIES / "convergent_offrow_exit_climb.mmd",
            records=_says(
                "low x:structural_variants|jointcalling",
                "U LOW_WEIGHED read(bam, snvvcf, svvcf) over(PLACED_TIE) by[MAJORITY "
                "votes(TURN_ALONG_COUNTER+ "
                "J:phasing__exit_right>jointcalling__entry_left(bam) 2 start, "
                "TURN_ALONG_COUNTER+ "
                "J:structural_variants__exit_right>reports__entry_left(svvcf) 0 end, "
                "TURN_ALONG_COUNTER- "
                "J:phasing__exit_right>jointcalling__entry_left(bam) 2 end, "
                "TURN_ALONG_COUNTER- "
                "J:structural_variants__exit_right>annotation__entry_left(svvcf) "
                "0 start, TURN_INSIDE+ "
                "J:structural_variants__exit_right>annotation__entry_left(svvcf) "
                "0 end)]",
            ),
            plant=_gut(co, "_TIED_MARGIN", 1.0),
            kill_by="record",
        ),
    ),
)

_FEEDER_MARGIN_FORCED = _says(
    "low x:feeder_l2|margin",
    "U LOW_FORCED read(l1 beside l2 for, l1 beside l1 for, l1 beside l3 for)",
)
_FEEDER_MARGIN_BELOW = _below(
    "x:feeder_l2|margin:U J:feeder_l2__exit_right>report__entry_left(l1)",
    "x:feeder_l2|margin:D J:align__exit_right>feeder_l1__entry_right(l1)",
)

_row(
    CorridorRule.APART,
    FIXTURE_TOPOLOGIES / "convergence_shared_terminal_exit_turn.mmd",
    records=_says("item y:margin|s3:R a<a", "APART read([120, 120], [140, 284])"),
    plant=_turned_before_apart(),
    kill_by="record",
    note="Where both hold, APART is named ahead of TURNED.",
    also=(
        Shown(
            FIXTURES / "target_entry_runway_bypass.mmd",
            records=_FEEDER_MARGIN_FORCED,
            draws=_FEEDER_MARGIN_BELOW,
            plant=_never_apart(),
        ),
    ),
)

_row(
    CorridorRule.TURNED,
    TOPOLOGIES / "around_below_ep_col_gt0.mmd",
    records=_says("item x:margin|middle:D a<a", "TURNED"),
    draws=_travel_left(
        "x:margin|middle:D J:source__exit_right>middle__entry_left(a)",
        "x:margin|middle:D J:source__exit_right>target__entry_left(a)",
    ),
    plant=_answer_reversed(co.Rigid, "low_why", CorridorRule.TURNED),
)

_ONE_FLANK = RUN_PATTERNS / "fork_top_exit_to_right_entries_below_right.mmd"
_ONE_FLANK_BY_VISIT = _says("item x:s|margin:D a<a", "VISIT read(a visit 0, a visit 1)")

_row(
    CorridorRule.REST,
    TOPOLOGIES / "target_lane_transition.mmd",
    records=_says(
        "item x:upstream|lower_target:D second<second",
        "REST read(gap 2 flank 0, gap 1 flank -1)",
    ),
    draws=_travel_left(
        "x:upstream|lower_target:D "
        "J:source__exit_right>lower_target__entry_left(second)",
        "x:upstream|lower_target:D "
        "J:upstream__exit_right>upstream_branch__entry_left(second)",
    ),
    plant=_answer_reversed(co.Rigid, "low_why", CorridorRule.REST),
    also=(
        Shown(
            TOPOLOGIES / "rest_blocks_opposite_flanks.mmd",
            records=_says("order d<u", "REST read(gap 1 flank -1, gap 2 flank 0)"),
            draws=_below(
                "x:up|low:D up__exit_right>br__entry_left(d)",
                "x:up|low:U src__exit_right>low__entry_left(u)",
            ),
            plant=_seat_order_reversed(CorridorRule.REST),
        ),
        Shown(
            _ONE_FLANK,
            records=_ONE_FLANK_BY_VISIT,
            plant=_rest_whatever_flank(),
            kill_by="record",
        ),
    ),
)

_HELD = _says("item x:l2|r2:U x<y", "HELD read(y visit 0, c visit 0)")
_row(
    CorridorRule.HELD,
    TOPOLOGIES / "held_behind_feeder_disjoint_lanes.mmd",
    records=_HELD,
    plant=_merge_keys_inherited(),
    kill_by="record",
    note="The two lanes' stretches are disjoint, so the seat draws them alike in "
    "either order.",
    also=(
        Shown(
            TOPOLOGIES / "held_behind_feeder_disjoint_lanes.mmd",
            records=_HELD,
            plant=_merge_says(CorridorRule.HELD, lambda found, keyed: keyed),
            kill_by="record",
        ),
    ),
)

_row(
    CorridorRule.CYCLE,
    REGRESSIONS / "cohort_junction_fed_gap_boundary.mmd",
    records=_says("item x:sec3|sec2:D l2<l1", "CYCLE read(l0, l1, l2, l3)"),
    plant=_lightest_relation_breaks_a_cycle(),
    kill_by="record",
    note="The map draws the same whichever relation of the cycle is broken.",
    also=(
        Shown(
            REGRESSIONS / "cohort_junction_fed_gap_boundary.mmd",
            records=_says(
                "crossing x:sec0|sec1:D l0xl1xl2xl3", "CYCLE read(l0, l1, l2, l3)"
            ),
            plant=_no_crossings(CorridorRule.CYCLE),
            kill_by="record",
        ),
    ),
)

_row(
    CorridorRule.LINE_ORDER,
    TOPOLOGIES / "packed_cell_right_exit_left_entry_wrap.mmd",
    records=_says(
        "item x:assemble|qc:D reference<assembled",
        "LINE_ORDER read(reference visit 0, assembled visit 0)",
    ),
    draws=_travel_left(
        "x:assemble|qc:D J:input__exit_right>annot__entry_left(reference)",
        "x:assemble|qc:D assemble__exit_right>polish__entry_left(assembled)",
    ),
    plant=_inputs_priority_reversed(),
    also=(
        Shown(
            REGRESSIONS / "cohort_grant_beside_seated_runs.mmd",
            records=_says("after l4+l0+l1+l2+l3 l4@0", "LINE_ORDER read(l3, l4)"),
            draws=_below(
                "y:sec2|margin:R J:sec2__exit_bottom>sec4__entry_bottom(l4)",
                "y:sec2|margin:R J:sec2__exit_bottom>sec3__entry_left(l4)",
            ),
            plant=_priority_reversed(co._Seating, "channel_order"),
        ),
        Shown(
            TOPOLOGIES / "packed_cell_consumer_drop_in.mmd",
            records=_says("after main+alt alt@1", "LINE_ORDER read(main, alt)"),
            plant=_priority_reversed(co._Seating, "channel_order"),
            kill_by="record",
        ),
    ),
)

_row(
    CorridorRule.VISIT,
    _ONE_FLANK,
    records=_ONE_FLANK_BY_VISIT,
    plant=_last_visit_first(),
    kill_by="refused",
    guard="travels against its record's sign",
    subject=("__junction_s__exit_top", "u__entry_right", "a"),
)

_row(
    CorridorRule.LANE_SET_TIE,
    RUN_PATTERNS / "fork_bottom_exit_to_top_entry_above_right_and_left_entry_right.mmd",
    records=_says("item x:s|u:U a<a", "LANE_SET_TIE read(a visit 0, a visit 0)"),
    plant=_relabelled(CorridorRule.LANE_SET_TIE),
    kill_by="record",
    note="Record by ruling (7go-4): the row asserts only that the tie is the "
    "recorded reason.",
)

_row(
    CorridorRule.ROOT_TIE,
    RUN_PATTERNS / "fork_top_exit_to_left_entry_above_and_right_below.mmd",
    records=_says("after a a@0", "ROOT_TIE read(a)", "TURNED"),
    plant=_relabelled(CorridorRule.ROOT_TIE),
    kill_by="record",
    note="Record by ruling (7go-4): the row asserts only that the tie is the "
    "recorded reason.",
)

# ---- the low side of a two-way strip

_row(
    CorridorRule.LOW_WEIGHED,
    TOPOLOGIES / "disjoint_sameline_trunks.mmd",
    records=_SEC_C_D_WEIGHED,
    draws=_each(*_SEC_C_D_BELOW),
    plant=_low_decided_by(CorridorRule.LOW_WEIGHED),
)

_row(
    CorridorRule.LOW_FORCED,
    FIXTURE_TOPOLOGIES / "convergence_shared_terminal_exit_turn.mmd",
    records=_says("low y:margin|s3", "R LOW_FORCED read(a beside a for)"),
    draws=_below(
        "y:margin|s3:R J:s1__exit_right>M:s4__entry_left__a(a)",
        "y:margin|s3:L J:s2__exit_right>s3__entry_left(a)",
    ),
    plant=_low_decided_by(CorridorRule.LOW_FORCED),
    also=(
        Shown(
            FIXTURES / "target_entry_runway_bypass.mmd",
            records=_FEEDER_MARGIN_FORCED,
            draws=_FEEDER_MARGIN_BELOW,
            plant=_gut(co, "_FORCED", 0.25),
        ),
    ),
)

_row(
    CorridorRule.LOW_LEAD,
    FIXTURES / "ambiguous_exit_continuation.mmd",
    records=_says("low x:s2|side", "U LOW_LEAD read(a)"),
    draws=_below(
        "x:s2|side:U J:s2__exit_right>M:common__entry_left__a(a)",
        "x:s2|side:D J:s1__exit_right>M:side__entry_left__a(a)",
    ),
    plant=_low_decided_by(CorridorRule.LOW_LEAD),
    also=(
        Shown(
            TOPOLOGIES / "exit_run_three_drop_columns.mmd",
            records=_says("low x:c|d", "U LOW_LEAD read(main) over(LOW_WEIGHED)"),
            plant=_low_side(_forgetting_cancelled_weights),
            kill_by="record",
        ),
        Shown(
            TOPOLOGIES / "low_side_forced_terms_cancel.mmd",
            records=_says("low x:a|b", "U LOW_LEAD read(u1) over(LOW_FORCED)"),
            plant=_low_reversed(lambda why: CorridorRule.LOW_FORCED in why.over),
            kill_by="record",
        ),
    ),
)

# ---- crossings

_row(
    CorridorRule.UNMET_VOTE,
    REGRESSIONS / "cohort_pinned_lane_forced_crossing.mmd",
    records=_says(
        "crossing x:sec1|sec2:U l0xl1",
        "at sec1__exit_right>sec2__entry_left(l1) 0 start UNMET_VOTE "
        "votes(TURN_INSIDE- sec1__exit_right>sec2__entry_left(l1) 0 start)",
    ),
    draws=_lines_cross("l0", "l1"),
    plant=_no_crossings(CorridorRule.UNMET_VOTE),
    kill_by="record",
    note="A crossing is a record of what the map draws; no seat reads it here.",
)

_row(
    CorridorRule.LINK_FLIP,
    EXAMPLES / "genomeassembly_staggered.mmd",
    records=_says(
        "crossing x:margin|scaffolding:D assembliesxhic_reads",
        "at J:raw_asm__exit_right>M:genome_statistics__entry_left__assemblies"
        "(assemblies) 3 end LINK_FLIP read(y:purging|margin:R)",
        "at J:raw_asm__exit_right>scaffolding__entry_left(hic_reads) 3 end UNMET_VOTE "
        "votes(TURN_INSIDE- J:raw_asm__exit_right>scaffolding__entry_left(hic_reads) "
        "3 end)",
        "at J:raw_asm__exit_right>scaffolding__entry_left(hic_reads) 3 end UNMET_VOTE "
        "votes(TURN_INSIDE- J:raw_asm__exit_right>scaffolding__entry_left(hic_reads) "
        "3 end)",
    ),
    draws=_lines_cross("assemblies", "hic_reads"),
    plant=_no_crossings(CorridorRule.LINK_FLIP),
    kill_by="record",
    note="A crossing is a record of what the map draws; no seat reads it here.",
)

_row(
    CorridorRule.LANES_PART,
    EXAMPLES / "genomeassembly_staggered.mmd",
    records=_says(
        "crossing y:polishing|margin:R assembliesxhic_reads",
        "at J:polishing__exit_right>M:genome_statistics__entry_left__assemblies"
        "(assemblies) 2 start UNMET_VOTE votes(TURN_INSIDE- "
        "J:polishing__exit_right>M:genome_statistics__entry_left__assemblies"
        "(assemblies) 2 start)",
        "at J:purging__exit_right>M:scaffolding__entry_left__assemblies(assemblies) 3 "
        "start LANES_PART read(J:purging__exit_right)",
    ),
    draws=_lines_cross("assemblies", "hic_reads"),
    plant=_no_crossings(CorridorRule.LANES_PART),
    kill_by="record",
    note="A crossing is a record of what the map draws; no seat reads it here.",
)

# ---- the order of blocks

_row(
    CorridorRule.CHANNEL_ORDER,
    TOPOLOGIES / "corridor_narrow_gap_fallback.mmd",
    records=_says(
        "order a<a+b",
        "APART read([320, 376], [502, inf])",
        "CHANNEL_ORDER read(a, a) by[MAJORITY votes(TURN_TOGETHER+ "
        "source__exit_right>target__entry_left(a) 0 start, TURN_TOGETHER+ "
        "source__exit_right>target__entry_left(a) 5 end); MAJORITY "
        "votes(TURN_INSIDE+ tall__exit_right>target__entry_left(a) 0 end, "
        "TURN_INSIDE+ tall__exit_right>target__entry_left(a) 0 start)]",
    ),
    draws=_each(
        _below(
            "x:tall|margin:D tall__exit_right>target__entry_left(a)",
            "x:tall|margin:D source__exit_right>target__entry_left(b)",
        ),
        _below(
            "x:tall|margin:D tall__exit_right>target__entry_left(a)",
            "x:tall|margin:D source__exit_right>target__entry_left(a)",
        ),
    ),
    plant=_seat_order_reversed(CorridorRule.CHANNEL_ORDER),
)

_row(
    CorridorRule.LOW_TRAVEL,
    TOPOLOGIES / "dogleg_exempt_sameline.mmd",
    records=_says(
        "order wrap<wrap",
        *(
            f"LOW_TRAVEL read({strip}) by[LOW_WEIGHED read(wrap) by[MAJORITY "
            "votes(TURN_ALONG_COUNTER+ left_tgt__exit_right>new_tgt__entry_left(wrap) "
            "2 end, TURN_ALONG_COUNTER+ right_src__exit_right>left_tgt__entry_left"
            "(wrap) 0 start, TURN_INSIDE+ left_tgt__exit_right>new_tgt__entry_left"
            "(wrap) 1 start)]]"
            for strip in ("x:right_src|new_tgt", "y:margin|right_src")
        ),
    ),
    draws=_below(
        "x:right_src|new_tgt:U right_src__exit_right>left_tgt__entry_left(wrap)",
        "x:right_src|new_tgt:D left_tgt__exit_right>new_tgt__entry_left(wrap)",
    ),
    plant=_seat_order_reversed(CorridorRule.LOW_TRAVEL),
)

_row(
    CorridorRule.NODE_TIE_DECLARED,
    RUN_PATTERNS
    / "fork_bottom_exit_to_bottom_entry_below_and_right_entry_below_left.mmd",
    records=_says(
        "order a<a",
        "NODE_TIE_DECLARED read(J:s__exit_bottom -> t__entry_bottom (a))",
    ),
    draws=_below(
        "y:s|t:R J:s__exit_bottom>t__entry_bottom(a)",
        "y:s|t:L J:s__exit_bottom>u__entry_right(a)",
    ),
    plant=_answer_reversed(
        co._Seating, "low_at_one_node", CorridorRule.NODE_TIE_DECLARED
    ),
)

_row(
    CorridorRule.THROUGH,
    REGRESSIONS / "cohort_junction_fed_gap_boundary.mmd",
    records=_says("spacing l3+l2|l2", "22 CORNER"),
    plant=_through_unstated(),
    kill_by="record",
    note="The statement spaces a pair that are not neighbours; its label reaches "
    "a record only in the over of a JOG between legs travelling opposite ways, "
    "which no map draws.",
)

_row(
    CorridorRule.JOG,
    THREE_PACKED,
    records=_says(
        "order ref<ref",
        "CHANNEL_ORDER read(ref, ref) by[VISIT read(ref visit 0, ref visit 1)]",
        "JOG read(J:input__exit_right -> third__entry_left (ref))",
    ),
    plant=_seat_order_reversed(CorridorRule.JOG),
    kill_by="refused",
    guard="travels against its record's sign",
    subject=("__junction_input__exit_right", "third__entry_left", "ref"),
)

_row(
    CorridorRule.MEETING_TURN,
    TOPOLOGIES / "disjoint_sameline_trunks.mmd",
    records=_says("order a+c<b+a", "MEETING_TURN"),
    draws=_below(
        "y:secB|margin:R J:secA__exit_right>secC__entry_left(a)",
        "y:secD|margin:R secC__exit_right>secE__entry_left(b)",
    ),
    plant=_seat_order_reversed(CorridorRule.MEETING_TURN),
)

_row(
    CorridorRule.PAST_EACH_OTHER,
    _GAP_CROSSING_FAN,
    records=_says("order upper<lower", "PAST_EACH_OTHER"),
    draws=_below(
        "x:source|margin:U J:source__exit_bottom>upper_target__entry_right(upper)",
        "x:lower_target|margin:D "
        "J:source__exit_bottom>lower_target__entry_right(lower)",
    ),
    plant=_seat_order_reversed(CorridorRule.PAST_EACH_OTHER),
)

_row(
    CorridorRule.ROOM,
    TOPOLOGIES / "room_meeting_walled_strips.mmd",
    records=_says(
        "order b<a",
        "CHANNEL_ORDER read(b, a) by[MAJORITY votes(TURN_INSIDE+ "
        "s1__exit_right>t1__entry_left(a) 2 end, TURN_INSIDE+ "
        "s2__exit_right>t2__entry_left(b) 2 start)]",
        "ROOM over(MEETING_TURN)",
    ),
    draws=_below(
        "x:s2|s3:D s2__exit_right>t2__entry_left(b)",
        "x:t0|t1:D s1__exit_right>t1__entry_left(a)",
    ),
    plant=_rooms_reversed(),
)

_row(
    CorridorRule.OWN_SEAT,
    REPROS / "trunk_lane_taken_by_turning_line.mmd",
    records=_says("order l4<l2+l0", "OWN_SEAT over(MEETING_TURN)"),
    draws=_below(
        "y:sec3|margin:R J:sec2__exit_right>sec4__entry_left(l4)",
        "y:sec1|margin:R J:sec0__exit_right>sec2__entry_left(l2)",
    ),
    plant=_gut(co._Seating, "own_seat", lambda self, block, members: 0.0),
    also=(
        Shown(
            TOPOLOGIES / "packed_cell_right_exit_left_entry_wrap.mmd",
            draws=_below(
                "x:margin|polish:D assemble__exit_right>polish__entry_left(assembled)",
                "x:input|prep:D J:input__exit_right>annot__entry_left(reference)",
            ),
            plant=_without_own_hug(),
        ),
    ),
)

_row(
    CorridorRule.SPAN_MIDDLE,
    REGRESSIONS / "cohort_junction_fed_gap_boundary.mmd",
    records=_says("order l2<l1", "SPAN_MIDDLE"),
    plant=_seat_order_reversed(CorridorRule.SPAN_MIDDLE),
    kill_by="record",
    note="No spacing lies between unrelated blocks, so the seat draws them alike "
    "in either order.",
)

# ---- where a block and its lanes sit

_row(
    CorridorRule.PINNED,
    TOPOLOGIES / "straight_drop_below.mmd",
    records=_says("block branch", "side 0 PINNED read(bottom__entry_top)"),
    plant=_wrap(co, "pin_at", lambda real, *args: real(*args) + 4),
    kill_by="refused",
    guard="is diagonal",
    subject=("__junction_top__exit_right", "bottom__entry_top", "branch"),
)

_row(
    CorridorRule.AGAINST,
    TOPOLOGIES / "right_entry_wrap_no_fan.mmd",
    records=_says(
        "block a",
        "side -1 AGAINST read(low, source)",
        "side -1 AGAINST read(low, target)",
        "side 1 AGAINST read(high, target)",
    ),
    draws=_each(
        _off_box(
            "x:source|margin:D source__exit_right>target__entry_right(a)",
            "source",
            "right",
            _hug("x"),
        ),
        _off_box(
            "x:target|margin:D source__exit_right>target__entry_right(a)",
            "target",
            "right",
            _hug("x"),
        ),
        _between_boxes(
            "y:margin|target:R source__exit_right>target__entry_right(a)",
            "source",
            "target",
        ),
    ),
    plant=_sits(CorridorRule.AGAINST, lambda side: -side),
)

_row(
    CorridorRule.HUG,
    TOPOLOGIES / "bypass_left_entry_colspan_intervener.mmd",
    records=_says(
        "block main",
        "side -1 HUG read(low, source)",
        "side 0 CENTRE read(low, neighbour, high, spanner)",
        "side 0 CENTRE read(low, spanner, high, target)",
    ),
    draws=_off_box(
        "x:source|neighbour:D source__exit_right>target__entry_left(main)",
        "source",
        "right",
        _hug("x"),
    ),
    plant=_sits(CorridorRule.HUG, lambda side: 0),
)


def _centred_between_work_and_out(d: Drawn) -> None:
    work, out = d.graph.sections["work"], d.graph.sections["out_sec"]
    _lies(
        "x:work|out_sec:U work__exit_bottom>out_sec__entry_left(a)",
        (work.bbox_x + work.bbox_w + out.bbox_x) / 2,
    )(d)


_row(
    CorridorRule.CENTRE,
    TOPOLOGIES / "tb_perp_exit_side_neighbour.mmd",
    records=_says(
        "block a",
        "side -1 AGAINST read(low, work)",
        "side 0 CENTRE read(low, work, high, out_sec)",
    ),
    draws=_centred_between_work_and_out,
    plant=_sits(CorridorRule.CENTRE, lambda side: -1),
)

_FLOOR_LANE = "lane l1+l1+l2+l2+l4"
_row(
    CorridorRule.LANE_FLOOR,
    REGRESSIONS / "perp_entry_column_two_feeders.mmd",
    records=_says(f"{_FLOOR_LANE} l1@0", "LANE_FLOOR", "LANE_FLOOR"),
    draws=_apart(
        "x:sec2|margin:D J:sec2__exit_right>sec3__entry_left(l1)",
        "x:sec3|margin:D sec3__exit_right>sec4__entry_bottom(l1)",
        0,
    ),
    plant=_lane_moved(
        CorridorRule.LANE_FLOOR,
        lambda lane, before: any(other.line == lane.line for other in before),
        lambda lane, lanes: max(other.index for other in lanes) + 1,
    ),
)

_row(
    CorridorRule.LANE_PAST,
    REGRESSIONS / "perp_entry_column_two_feeders.mmd",
    records=_says(f"{_FLOOR_LANE} l2@1", "LANE_PAST read(l1)", "LANE_PAST read(l1)"),
    draws=_apart(
        "x:sec3|margin:D sec3__exit_right>sec4__entry_bottom(l1)",
        "x:sec3|margin:D sec3__exit_right>sec4__entry_bottom(l2)",
        4,
    ),
    plant=_lane_moved(
        CorridorRule.LANE_PAST,
        lambda lane, before: True,
        lambda lane, lanes: lane.index + 1,
    ),
)

# ---- what two neighbouring blocks owe each other

_row(
    CorridorRule.BUNDLE,
    TOPOLOGIES / "dogleg_exempt_sameline.mmd",
    records=_says("spacing wrap|wrap", "12 BUNDLE", "12 BUNDLE"),
    draws=_apart(
        "x:right_src|new_tgt:U right_src__exit_right>left_tgt__entry_left(wrap)",
        "x:right_src|new_tgt:D left_tgt__exit_right>new_tgt__entry_left(wrap)",
        12,
    ),
    plant=_owes("gap_why", CorridorRule.BUNDLE, BUNDLE_TO_BUNDLE_CLEARANCE + 4),
)

_row(
    CorridorRule.OWN_STROKES,
    REGRESSIONS / "cohort_grant_beside_seated_runs.mmd",
    records=_says("spacing l4+l0+l1+l2+l3|l3", "20 OWN_STROKES read(l3)"),
    draws=_apart(
        "y:sec2|margin:R J:sec2__exit_bottom>M:sec3__entry_left__l3(l3)",
        "y:sec2|margin:R J:__implicit____exit_right>M:sec3__entry_left__l3(l3)",
        20,
    ),
    plant=_owes("gap_why", CorridorRule.OWN_STROKES, BUNDLE_TO_BUNDLE_CLEARANCE),
)

_row(
    CorridorRule.OWN_RETURN,
    TOPOLOGIES / "own_return_wide_radius.mmd",
    records=_says(
        "spacing wrap|wrap", "16 OWN_RETURN read(wrap)", "16 OWN_RETURN read(wrap)"
    ),
    draws=_apart(
        "x:right_src|new_tgt:U right_src__exit_right>left_tgt__entry_left(wrap)",
        "x:right_src|new_tgt:D left_tgt__exit_right>new_tgt__entry_left(wrap)",
        16,
    ),
    plant=_owes("gap_why", CorridorRule.OWN_RETURN, BUNDLE_TO_BUNDLE_CLEARANCE),
)

_row(
    CorridorRule.RUNWAY,
    FIXTURES / "ambiguous_exit_continuation.mmd",
    records=_says("spacing a|a", "20 RUNWAY read(a)"),
    draws=_apart(
        "x:s2|side:U J:s2__exit_right>M:common__entry_left__a(a)",
        "x:s2|side:D J:s1__exit_right>M:side__entry_left__a(a)",
        20,
    ),
    plant=_owes("gap_why", CorridorRule.RUNWAY, BUNDLE_TO_BUNDLE_CLEARANCE),
)

_row(
    CorridorRule.CORNER,
    RUN_PATTERNS
    / "fork_bottom_exit_to_bottom_entry_below_and_right_entry_below_left.mmd",
    records=_says("spacing a|a", "22 CORNER"),
    draws=_apart(
        "y:s|t:R J:s__exit_bottom>t__entry_bottom(a)",
        "y:s|t:L J:s__exit_bottom>u__entry_right(a)",
        22,
    ),
    plant=_owes("spacing_why", CorridorRule.CORNER, BUNDLE_TO_BUNDLE_CLEARANCE),
    also=(
        Shown(
            TOPOLOGIES / "merge_adjacent_feeder.mmd",
            records=_says("spacing side|main", "22 CORNER"),
            draws=_apart(
                "x:middle|sink:U J:source__exit_right>M:sink__entry_left__side(side)",
                "x:middle|sink:D J:middle__exit_right>report__entry_left(main)",
                22,
            ),
            plant=_gut(co._Seating, "passes_corner", lambda self, low, high: False),
        ),
        Shown(
            TOPOLOGIES / "tb_left_exit_step.mmd",
            records=_says("spacing d|a+b+c", "22 CORNER"),
            draws=_apart(
                "x:src|align:D J:src__exit_right>blocker__entry_left(d)",
                "x:src|align:D align__exit_left>post__entry_right(c)",
                22,
            ),
            plant=_only_the_high_block_s_turns_pass(),
        ),
    ),
)

_row(
    CorridorRule.FORK,
    FIXTURE_TOPOLOGIES / "novel_transcripts_repro.mmd",
    records=_says("spacing riboseq+rnaseq|riboseq", "0 FORK"),
    draws=_apart(
        "x:alignment|novel_transcripts:U "
        "J:alignment__exit_right>novel_transcripts__entry_left(rnaseq)",
        "x:alignment|novel_transcripts:D "
        "J:alignment__exit_right>orf_calling__entry_left(riboseq)",
        2,
    ),
    plant=_forked_as_unforked(),
)

_row(
    CorridorRule.ONE_FAN,
    TOPOLOGIES / "junction_entry_lane_step.mmd",
    records=_says("spacing rnaseq|riboseq", "0 ONE_FAN"),
    draws=_apart(
        "x:alignment|te:U "
        "J:alignment__exit_right>novel_transcripts__entry_left(rnaseq)",
        "x:alignment|te:D J:alignment__exit_right>orf_calling__entry_left(riboseq)",
        0,
    ),
    plant=_owes("spacing_why", CorridorRule.ONE_FAN, BUNDLE_TO_BUNDLE_CLEARANCE),
    also=(
        Shown(
            FIXTURES / "target_entry_runway_bypass.mmd",
            records=_says("spacing l2|l2+l1+l3", "22 CORNER"),
            draws=_apart(
                "x:feeder_l2|margin:D J:feeder_l2__exit_right>target__entry_left(l2)",
                "x:feeder_l2|margin:U J:feeder_l2__exit_right>report__entry_left(l2)",
                22,
            ),
            plant=_fan_shares_lines(),
        ),
    ),
)

# ---- statements no entry names


def _two_l0_connections_share_a_lane(d: Drawn) -> None:
    _apart(
        "x:sec1|sec2:U sec1__exit_right>sec2__entry_left(l0)",
        "x:sec1|sec2:U __implicit____exit_right>sec2__entry_left(l0)",
        0,
    )(d)


def _detours_nest(d: Drawn) -> None:
    depths = [
        _lowest_run(d.routes[_edge(f"J:raw_asm__exit_right>M:{target}(assemblies)")])
        for target in (
            "polishing__entry_left__assemblies",
            "scaffolding__entry_left__assemblies",
            "genome_statistics__entry_left__assemblies",
        )
    ]
    assert depths == sorted(set(depths)), depths


def _lowest_run(points: list[tuple[float, float]]) -> float:
    return max(
        y0
        for (_x0, y0), (_x1, y1) in zip(points, points[1:])
        if abs(y0 - y1) < SAME_COORD_TOLERANCE
    )


_row(
    CorridorRule.ITEMS,
    REGRESSIONS / "cohort_pinned_lane_forced_crossing.mmd",
    draws=_two_l0_connections_share_a_lane,
    plant=_gut(co, "parts", lambda a, b, hangs: True),
    also=(
        # The nesting asserted here also rests on the order LANE_SET_TIE breaks
        # the detours in.
        Shown(
            EXAMPLES / "genomeassembly.mmd",
            draws=_detours_nest,
            plant=_gut(co, "detours_short_of", lambda a, span_a, span_b: False),
        ),
    ),
)

_row(
    CorridorRule.CHAINS,
    REGRESSIONS / "perp_entry_column_two_feeders.mmd",
    draws=_each(
        _lies("x:sec3|margin:D sec3__exit_right>sec4__entry_bottom(l1)", 323),
        _lies("x:sec3|margin:D sec3__exit_right>sec4__entry_bottom(l2)", 319),
        _lies("x:sec2|margin:D J:sec2__exit_right>sec3__entry_left(l1)", 323),
        _lies("x:sec2|margin:D J:sec2__exit_right>sec3__entry_left(l2)", 319),
    ),
    plant=_chainless(),
)

_row(
    CorridorRule.LANE_JOIN,
    TOPOLOGIES / "merge_pullaway.mmd",
    draws=_apart(
        "x:wide_src|obstacle:D J:wide_src__exit_right>M:target__entry_left__main(main)",
        "x:sibling_sec|side_dst:U "
        "J:sibling_sec__exit_right>M:target__entry_left__main(main)",
        0,
    ),
    plant=_gut(co._Seating, "lane_joins", lambda self: iter(())),
)


def _passes_under_sec0(d: Drawn) -> None:
    source_row = d.graph.sections["sec0"].grid_row
    below = min(
        section.bbox_y
        for section in d.graph.sections.values()
        if section.grid_row > source_row
    )
    for line in ("l2", "l3"):
        edge = _edge(f"J:sec0__exit_right>sec3__entry_left({line})")
        assert _lowest_run(d.routes[edge]) < below


def _rises_beside_tr_calling(d: Drawn) -> None:
    points = d.routes[_edge("tr_calling__exit_left>reports__entry_right(other)")]
    (rise_x,) = {
        x0
        for (x0, y0), (x1, y1) in zip(points, points[1:])
        if abs(x0 - x1) < SAME_COORD_TOLERANCE and abs(y0 - y1) > SAME_COORD_TOLERANCE
    }
    box = d.graph.sections["tr_calling"]
    assert box.bbox_x - rise_x == pytest.approx(EDGE_TO_BUNDLE_CLEARANCE)


_row(
    CorridorRule.BLOCK_JOIN,
    TOPOLOGIES / "bt_to_lr.mmd",
    records=_says(
        "block a+b",
        "side 0 CENTRE read(low, work, high, out_sec)",
        "side 1 AGAINST read(high, work)",
    ),
    draws=_apart(
        "x:work|out_sec:D work__exit_top>out_sec__entry_left(a)",
        "x:work|out_sec:D work__exit_top>out_sec__entry_left(b)",
        4,
    ),
    plant=_gut(co._Seating, "belong", lambda self, a, b, span_a, span_b: False),
    also=(
        Shown(
            ROOT / "tests" / "data" / "row_level" / "partial_rises_onto_trunk.mmd",
            draws=_passes_under_sec0,
            plant=_gut(co._Seating, "led_out", lambda self, a, b: False),
        ),
        Shown(
            REPROS / "rl_return_row_convergence.mmd",
            draws=_rises_beside_tr_calling,
            plant=_gut(co._Seating, "rests", lambda self, lane: 0),
        ),
    ),
)

_row(
    CorridorRule.JOINED_BUNDLE,
    TOPOLOGIES / "same_destination_short_overlap.mmd",
    draws=_apart(
        "x:scaffolding|target:D scaffolding__exit_right>target__entry_left(audit)",
        "x:scaffolding|target:D J:source__exit_right>target__entry_left(assembly)",
        4,
    ),
    plant=_gut(co._Seating, "join", lambda self, *args: None),
)

# ---- vote kinds


_DETOUR_LANE_MAP = REPROS / "rl_return_row_convergence.mmd"

_row(
    VoteKind.TURN_TOGETHER,
    RUN_PATTERNS / "bottom_exit_to_bottom_entry_below_right.mmd",
    records=_says(
        "item y:t|margin:R a<b",
        "MAJORITY votes(TURN_TOGETHER+ s__exit_bottom>t__entry_bottom(a) 0 start, "
        "TURN_TOGETHER+ s__exit_bottom>t__entry_bottom(a) 2 end)",
    ),
    draws=_travel_left(
        "y:t|margin:R s__exit_bottom>t__entry_bottom(a)",
        "y:t|margin:R s__exit_bottom>t__entry_bottom(b)",
    ),
    plant=_turned_round(VoteKind.TURN_TOGETHER),
    also=(
        Shown(
            _DETOUR_LANE_MAP,
            draws=_each(
                _detour_lane_holds_another_leg(_DETOUR_LANE_MAP),
                _apart(
                    "y:jointcalling|annotation:R "
                    "J:structural_variants__exit_right>"
                    "annotation__entry_right(svvcf)",
                    "y:structural_variants|cnv_calling:L "
                    "J:structural_variants__exit_right>reports__entry_right(svvcf)",
                    0,
                ),
            ),
            plant=_leg_turner(),
        ),
    ),
)

_row(
    VoteKind.TURN_INSIDE,
    TOPOLOGIES / "same_line_fan_distinct_descent.mmd",
    records=_SRC_CONT_INSIDE,
    draws=_SRC_CONT_LEFT,
    plant=_turned_round(VoteKind.TURN_INSIDE),
)

_row(
    VoteKind.TURN_ALONG_COUNTER,
    TOPOLOGIES / "stacked_top_entry_flanked_riser_crossline.mmd",
    records=_says(
        "item y:b|c:L side<report",
        "MAJORITY votes(TURN_ALONG_COUNTER+ b__exit_right>c__entry_top(side) 0 start, "
        "TURN_ALONG_COUNTER+ c__exit_right>d__entry_left(report) 3 end)",
    ),
    draws=_travel_left(
        "y:b|c:L b__exit_right>c__entry_top(side)",
        "y:b|c:L c__exit_right>d__entry_left(report)",
    ),
    plant=_turned_round(VoteKind.TURN_ALONG_COUNTER),
    also=(
        Shown(
            TOPOLOGIES / "merge_adjacent_feeder.mmd",
            records=_says(
                "low x:middle|sink",
                "U LOW_WEIGHED read(main, side) by[MAJORITY votes(TURN_INSIDE+ "
                "J:source__exit_right>M:sink__entry_left__side(side) 2 start)]",
            ),
            plant=_gut(
                co._Rule, "_void_level_meetings", staticmethod(lambda turns: turns)
            ),
            kill_by="record",
        ),
    ),
)

_row(
    VoteKind.MEET_RUN_END,
    TOPOLOGIES / "leftward_up_exit_turn_order.mmd",
    records=_says(
        "item x:source|auxiliary:D shared<feed_b",
        "MAJORITY votes(MEET_RUN_END+ feeder_b__exit_right>source__entry_right"
        "(feed_b) 2 end)",
    ),
    draws=_travel_left(
        "x:source|auxiliary:D auxiliary__exit_left>target__entry_right(shared)",
        "x:source|auxiliary:D feeder_b__exit_right>source__entry_right(feed_b)",
    ),
    plant=_uncast(VoteKind.MEET_RUN_END),
)

_row(
    VoteKind.STRAIGHT_TOGETHER,
    RUN_PATTERNS / "left_exit_to_left_entry_below_right_rl_to_lr.mmd",
    records=_says(
        "item x:margin|s:D b<a",
        "MAJORITY votes(STRAIGHT_TOGETHER+ s__exit_left>t__entry_left(a) 2 end, "
        "TURN_TOGETHER+ s__exit_left>t__entry_left(a) 0 start)",
    ),
    plant=_uncast(VoteKind.STRAIGHT_TOGETHER),
    kill_by="record",
    note="Every entry that counts a straight-together vote counts an agreeing "
    "turn-together one, so the order holds without it.",
)

# ---- members no map witnesses

UNWITNESSED.append(
    Unwitnessed(
        CorridorRule.OUTSIDE_PINS,
        "NO_WITNESS_YET",
        "It needs an unpinned block ordered between two pinned mates of its axis "
        "and travel that share a stretch and leave it no room. On every "
        "construction tried either no pinned block of that axis and travel stood "
        "on both sides of it or the spans did not meet.",
        "#2320",
    )
)


# ---- branches no map takes


@dataclass(frozen=True)
class Decided:
    """One map's corridor record and the inputs it is decided from."""

    record: co.CorridorRecord
    inputs: co.OrderInputs
    ctx: Any
    """The routing context the inputs were read in."""

    def all_whys(self) -> Iterator[tuple[str, CorridorWhy]]:
        """Every why of the record, those another rests on included, with the
        kind of place that names it."""
        for name, _stated, why in whys(self.record):
            pending = [why]
            while pending:
                found = pending.pop()
                pending.extend(found.by)
                yield name.split(" ")[0], found

    def names(self, member: Rule) -> bool:
        return any(
            why.rule is member
            or member in why.over
            or any(vote.kind is member for vote in why.votes)
            for _kind, why in self.all_whys()
        )

    def redecided(self) -> co.CorridorRecord:
        with graph_layout_context(self.ctx.graph):
            orders = co.orders_of(self.inputs)
            seats = co.corridor_seats(
                self.inputs,
                orders,
                pitch=self.ctx.offset_step,
                radius=self.ctx.curve_radius,
                clearance=bypass_clearance(),
            )
        return replace(
            self.record, seats=seats, orders=orders, crossings=orders.crossings
        )

    def moved_by(self, plant: Plant) -> bool:
        """Whether *plant* changes any entry of the record."""
        with pytest.MonkeyPatch.context() as planted:
            plant(planted)
            return entries(self.redecided()) != entries(self.record)


@dataclass(frozen=True)
class BranchGap:
    """A way a rule decides or is labelled that no committed map takes."""

    member: Rule
    branch: str
    reason: str
    owner: str
    taken: Callable[[Decided], bool]
    """Whether a map takes the branch, so that the gap owes a witness."""


def _some(applies: Callable[[str, CorridorWhy], bool]) -> Callable[[Decided], bool]:
    return lambda decided: any(applies(*found) for found in decided.all_whys())


def _moved(plant: Plant) -> Callable[[Decided], bool]:
    return lambda decided: decided.moved_by(plant)


def _runway_read_one_way() -> Plant:
    return _wrap(
        co._Seating,
        "runway_binds",
        lambda real, self, a, b, leave_minus_join: (
            leave_minus_join == 1 and real(self, a, b, leave_minus_join)
        ),
    )


def _turned_back_unforced() -> Plant:
    return _wrap(
        co._Rule,
        "_low_travel",
        lambda real, self, pairs, orders, rels, beside, forced, turned, **kwargs: real(
            self, pairs, orders, rels, beside, forced, (), **kwargs
        ),
    )


def _later_statements_unlisted() -> Plant:
    def state(self: Any, low: int, high: int, why: CorridorWhy) -> None:
        self.before[low].add(high)
        self.why.setdefault((low, high), why)

    return _gut(co._Stated, "state", state)


BRANCH_GAPS = (
    BranchGap(
        CorridorRule.JOG,
        "the jog's spacing binds",
        "A jog's spacing is named only where it exceeds what the two blocks owe "
        "each other anyway, and on every map the pair owes at least as much.",
        "7go-4",
        _some(lambda kind, why: kind == "spacing" and why.rule is CorridorRule.JOG),
    ),
    BranchGap(
        CorridorRule.RUNWAY,
        "the leaver lies low of the joiner",
        "Every map on which the runway term binds has the joiner on the low side.",
        "7go-4",
        _moved(_runway_read_one_way()),
    ),
    BranchGap(
        CorridorRule.CYCLE,
        "an item is placed ahead of one stalled behind it",
        "Every item a cycle places has the stalled lane second, so none lists the "
        "relation it reverses in over.",
        "7go-4",
        _some(
            lambda kind, why: (
                kind == "item" and why.rule is CorridorRule.CYCLE and bool(why.over)
            )
        ),
    ),
    BranchGap(
        CorridorRule.LOW_WEIGHED,
        "forced terms cancel and the weights decide",
        "It needs forced terms of opposite sense in a strip where opposite lanes "
        "also stand beside one another, and every such construction drew a "
        "crossing or made a cycle of sections.",
        "7go-4",
        _some(
            lambda kind, why: (
                why.rule is CorridorRule.LOW_WEIGHED
                and CorridorRule.LOW_FORCED in why.over
            )
        ),
    ),
    BranchGap(
        CorridorRule.LOW_FORCED,
        "a turned-back connection forces the low side",
        "No curated map has a connection turn back through a strip that both "
        "travels run along.",
        "7go-4",
        _moved(_turned_back_unforced()),
    ),
    BranchGap(
        CorridorRule.MAJORITY,
        "the casts of one turn state different kinds",
        "No map casts one turn as two kinds that a tier tells apart.",
        "7go-4",
        _moved(_gut(co, "_KINDS", co._KINDS[::-1])),
    ),
    BranchGap(
        CorridorRule.MEETING_TURN,
        "a later statement of one order is listed in over",
        "No map states the order of two blocks twice.",
        "7go-4",
        _moved(_later_statements_unlisted()),
    ),
    BranchGap(
        CorridorRule.HELD,
        "a merge of blocks or lanes holds a relation",
        "Unreachable: both seat merges raise on a cycle, so neither stalls, and "
        "the two it names are neighbours in the merged order: no third lies on a "
        "path between them, and whatever freed the second went before the first.",
        "7go-4",
        _some(
            lambda kind, why: (
                kind in {"order", "after"} and why.rule is CorridorRule.HELD
            )
        ),
    ),
    BranchGap(
        CorridorRule.WEIGHED,
        "chains stand behind the heavier relation",
        "Any chain ordering the lane pair against the heavier one takes it. A "
        "clean witness needs that chain tied on its votes, and every construction "
        "had no opposing chain or one decided by majority.",
        "7go-4",
        _some(lambda kind, why: why.rule is CorridorRule.WEIGHED and bool(why.over)),
    ),
    BranchGap(
        CorridorRule.NODE_TIE_DECLARED,
        "the turns at the node give both sides",
        "It needs one pair of opposite-travel blocks whose legs at a node turn "
        "off to both sides; every construction turned all one way or none, or "
        "was refused.",
        "7go-4",
        _some(
            lambda kind, why: (
                why.rule is CorridorRule.NODE_TIE_DECLARED
                and CorridorRule.TURNED in why.over
            )
        ),
    ),
)
