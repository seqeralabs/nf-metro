"""Witnesses and mutants of the corridor order record, and its turns.

A map witness is a curated map whose record orders every pair as drawn and
whose record a mutant of one rule element (``corridor_order_mutants``) makes
order a pair otherwise.  Each witness's record inputs, read at its corridor
stage, are turned through the quarter turns and mirrors of the lane plan's
rotation tests: under a turn the record turns with them, and under a mirror
every chain's relation reverses.  The corridor stage itself is not rebuilt
on a turned placement: its run templates are stated in the grid's own axes.
Rule elements no clean curated map decides alone are witnessed on data.
"""

from __future__ import annotations

import os
import random
import subprocess
import sys
from collections import Counter
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from corpus_sweep import CORRIDOR_REDECISIONS
from corridor_order_mutants import MUTANTS
from test_corridor_order import ROOT, record_rows, record_seats
from test_corridor_rules import LADDER
from test_lane_plan import LANE_TURN_EXCEPTIONS, ORDER_TURN_EXCEPTIONS, TURNS, _Turn

import nf_metro.layout.corridor_order as order_module
from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout.corridor_membership import (
    Box,
    CorridorKey,
    End,
    HeaderBox,
    Leg,
    Position,
    RunLegs,
    header_box_id,
)
from nf_metro.layout.corridor_order import (
    CorridorOrders,
    Entry,
    LegEnd,
    OrderInputs,
    PinLane,
    SeatError,
    Vote,
    _Rule,
    corridor_entries,
    headers_passed_clear,
    orders_of,
    turn_together_of,
    without_headers,
)
from nf_metro.layout.corridor_order import End as OrderEnd
from nf_metro.layout.corridor_rules import CorridorRule, CorridorWhy, VoteKind
from nf_metro.layout.routing.common import Direction
from nf_metro.render.svg import build_render_plan

EXAMPLES = ROOT / "examples"
TOPOLOGIES = EXAMPLES / "topologies"
FIXTURES = ROOT / "tests" / "fixtures"

WITNESSES = {
    "turn-together": [
        EXAMPLES / "guide" / "03_fan_out.mmd",
        TOPOLOGIES / "bottom_entry_fan_side_targets.mmd",
        TOPOLOGIES / "right_entry_over_top_tall_upstream.mmd",
        TOPOLOGIES / "bt_perp_left_entry_right_exit.mmd",
        EXAMPLES / "guide" / "03b_fan_in_merge.mmd",
        EXAMPLES / "longread_variant_calling.mmd",
        TOPOLOGIES / "orbit_perp_exit_back_row_entry.mmd",
        TOPOLOGIES / "bt_entry_bundle_bypass.mmd",
    ],
    "straight-together": [
        FIXTURES
        / "curve_invariant_repros"
        / "bt_bottom_entry_source_beyond_channel.mmd",
        ROOT / "tests" / "data" / "gate_witnesses" / "f8401050.mmd",
    ],
    "turn-inside": [
        TOPOLOGIES / "stacked_right_ports_coincident.mmd",
        EXAMPLES / "longread_variant_calling.mmd",
        FIXTURES / "opposing_entry_partial_port_line.mmd",
        FIXTURES / "regressions" / "cohort_reverse_frame_seating.mmd",
    ],
    "turn-along-counter": [TOPOLOGIES / "dogleg_exempt_distinct.mmd"],
    "meet-run-end": [
        FIXTURES
        / "run_patterns"
        / "fork_top_exit_to_right_entries_below_and_level.mmd",
        ROOT / "tests" / "data" / "canvas_placement" / "f8500191.mmd",
        FIXTURES / "curve_invariant_repros" / "rl_return_row_convergence.mmd",
    ],
    "T1": [
        TOPOLOGIES / "member_channel_runway_candidate_outside_band.mmd",
        TOPOLOGIES / "exit_run_three_drop_columns.mmd",
    ],
    "Toff": [TOPOLOGIES / "opposing_bypass_corridor.mmd"],
    "T2": [TOPOLOGIES / "convergence_fold_diamond.mmd"],
    "T4": [FIXTURES / "regressions" / "cohort_junction_fed_gap_boundary.mmd"],
    "chain-carry": [FIXTURES / "regressions" / "entry_trunk_row_bow.mmd"],
    "block-side": [TOPOLOGIES / "merge_offrow_continuation.mmd"],
    "items-overlap": [
        FIXTURES / "regressions" / "cohort_pinned_lane_forced_crossing.mmd"
    ],
    "position-coordinate": [
        FIXTURES / "regressions" / "entry_slot_overlay_from_exit_forward.mmd"
    ],
}
"""Per mutant, maps whose record it changes: the gate's per-orientation map
witnesses for turn-together (LR, TB, BT flows and band orders)."""

READING_ORDER_MAPS = (
    EXAMPLES / "genomeassembly.mmd",
    EXAMPLES / "genomeassembly_staggered.mmd",
    TOPOLOGIES / "corridor_narrow_gap_fallback.mmd",
    TOPOLOGIES / "around_section_below.mmd",
    TOPOLOGIES / "around_below_ep_col_gt0.mmd",
    FIXTURES / "target_entry_runway_bypass.mmd",
    FIXTURES / "genomeassembly_organellar.mmd",
    FIXTURES / "group_band_over_row_corridor.mmd",
    FIXTURES / "regressions" / "cross_column_perp_entry_overflow.mmd",
    FIXTURES / "regressions" / "approach_order_feeders_not_interleaved.mmd",
)
MAP_WITNESSES = sorted(
    {p for paths in WITNESSES.values() for p in paths}
    | {
        EXAMPLES / "genomeassembly.mmd",
        TOPOLOGIES / "corridor_narrow_gap_fallback.mmd",
        FIXTURES / "regressions" / "cross_column_perp_entry_overflow.mmd",
    }
)


def _inputs(path: Path) -> OrderInputs:
    rows = record_rows(path)
    assert rows is not None
    inputs = CORRIDOR_REDECISIONS[path].order_inputs
    assert inputs is not None
    return inputs


@pytest.mark.parametrize(
    ("name", "path"),
    [(name, p) for name, paths in WITNESSES.items() for p in paths],
    ids=lambda v: v if isinstance(v, str) else v.stem,
)
def test_a_mutant_changes_its_witness_record(name: str, path: Path) -> None:
    """The witness's record orders every pair as drawn, and the record
    seated from the mutant's orders is another, or cannot be seated."""
    inputs = _inputs(path)
    assert record_rows(path) == frozenset()
    with MUTANTS[name]():
        mutant = orders_of(inputs)
    try:
        stated = record_seats(path, mutant)
    except SeatError:
        return
    assert stated != record_seats(path)


def test_the_straight_on_key_change_carries_a_chain() -> None:
    """The chain-carry witness links two corridors where its lines change
    key straight on, at no turn."""
    entries = corridor_entries(
        _inputs(FIXTURES / "regressions" / "entry_trunk_row_bow.mmd")
    )
    rule = _Rule(entries, {}, lambda _edge: 0, lambda *_args: 0)
    items = rule.items()
    cos = rule.cooccurrences(items)
    chains = rule.chains(cos, items)
    by_end = {(e.edge, e.leg, at): e for e in entries for at in (True, False)}
    straight = [
        corner
        for _k1, _k2, corner in chains.links
        if (end := by_end.get((corner.edge, corner.leg, corner.at_start)))
        and (end.start if corner.at_start else end.end).side == 0
    ]
    assert straight


def test_a_cycle_crossing_does_not_depend_on_the_hash_seed() -> None:
    """A cycle break is recorded under one key of its channel whatever order
    a set of its items iterates in."""
    path = TOPOLOGIES / "convergent_offrow_exit_climb.mmd"
    script = (
        "import warnings; warnings.simplefilter('ignore')\n"
        "from nf_metro.parser.mermaid import parse_metro_mermaid\n"
        "from nf_metro.layout.engine import compute_layout\n"
        "from pathlib import Path\n"
        f"g = parse_metro_mermaid(Path({str(path)!r}).read_text())\n"
        "compute_layout(g)\n"
        "cycles = [c for c in g._corridor_plan.record.crossings if c.corner is None]\n"
        "assert cycles\n"
        "print(repr(cycles))\n"
    )
    outputs = set()
    for seed in ("0", "1", "3"):
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=True,
            env={
                **os.environ,
                "PYTHONHASHSEED": seed,
                "PYTHONPATH": str(ROOT / "src"),
            },
        )
        outputs.add(result.stdout)
    assert len(outputs) == 1


# ---- turns of the record's inputs


class _Unturnable(Exception):
    pass


def _sizes(inputs: OrderInputs) -> dict[str, int]:
    """Bands per grid axis (``X`` columns, ``Y`` rows), past every
    position the inputs name."""
    size = {"X": 0, "Y": 0}

    def note(pos: Position, axis: str) -> None:
        if pos[0] == "band":
            size[axis] = max(size[axis], int(pos[1]) + 1)
        elif pos[0] == "gap":
            size[axis] = max(size[axis], int(pos[1]))
        elif pos[0] == "bandset":
            size[axis] = max(size[axis], int(pos[2]) + 1)
        else:
            raise _Unturnable(pos[0])

    for _e, runs in inputs.runs:
        for run in runs:
            lateral, along = ("X", "Y") if run.axis == "x" else ("Y", "X")
            note(run.lateral, lateral)
            note(run.start, along)
            note(run.end, along)
            for leg in run.legs:
                size[along] = max(size[along], *(b + 1 for b in leg.span))
    for c0, r0, c1, r1 in inputs.bands.values():
        size["X"] = max(size["X"], c0 + 1, c1 + 1)
        size["Y"] = max(size["Y"], r0 + 1, r1 + 1)
    return size


class _GridTurn:
    """A turn carried onto grid positions, keys, runs and record inputs."""

    def __init__(self, turn: _Turn, size: dict[str, int]) -> None:
        self.turn = turn
        self.size = size
        self.image: dict[str, tuple[str, int]] = {}
        for axis, unit in (("X", (1.0, 0.0)), ("Y", (0.0, 1.0))):
            x, y = turn.vec(*unit)
            self.image[axis] = ("X", round(x)) if round(x) else ("Y", round(y))

    def index(self, axis: str, i: int, gap: bool) -> int:
        if self.image[axis][1] > 0:
            return i
        n = self.size[axis]
        return n - i if gap else n - 1 - i

    def position(self, pos: Position, axis: str) -> Position:
        if pos[0] == "gap":
            return ("gap", self.index(axis, int(pos[1]), True))
        if pos[0] == "band":
            return ("band", self.index(axis, int(pos[1]), False))
        i, j = (self.index(axis, int(b), False) for b in pos[1:])
        return ("bandset", min(i, j), max(i, j))

    def run_axis(self, axis: str) -> str:
        lateral = "X" if axis == "x" else "Y"
        return "x" if self.image[lateral][0] == "X" else "y"

    def key(self, key: CorridorKey) -> CorridorKey:
        lateral = "X" if key.axis == "x" else "Y"
        low, high = (
            (key.low, key.high) if self.image[lateral][1] > 0 else (key.high, key.low)
        )
        travel = self.turn.travel(key.travel)
        assert travel is not None
        return CorridorKey(self.run_axis(key.axis), low, high, travel)

    def run(self, run: RunLegs) -> RunLegs:
        lateral, along = ("X", "Y") if run.axis == "x" else ("Y", "X")
        legs = tuple(
            Leg(
                leg.kind,
                (
                    self.index(along, leg.span[0], False),
                    self.index(along, leg.span[1], False),
                ),
                None if leg.key is None else self.key(leg.key),
                leg.beside,
            )
            for leg in run.legs
        )
        side = self.image[lateral][1]
        return replace(
            run,
            axis=self.run_axis(run.axis),
            lateral=self.position(run.lateral, lateral),
            start=self.position(run.start, along),
            end=self.position(run.end, along),
            sign=run.sign * self.image[along][1],
            legs=legs,
            rests=run.rests * side,
            across=tuple((sid, at * side, step) for sid, at, step in run.across),
        )

    def box(self, box: Box) -> Box:
        """A header box turns with the side of its section it stands on."""
        (ax, ay), (bx, by) = self.turn.vec(*box[:2]), self.turn.vec(*box[2:])
        turned = (min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))
        if not isinstance(box, HeaderBox):
            return turned
        lateral = "X" if box.axis == "x" else "Y"
        return HeaderBox(
            turned, self.run_axis(box.axis), box.side * self.image[lateral][1]
        )

    def band(self, cell: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        """A section's grid cell ``(first column, first row, last column, last
        row)`` turned: each axis's span lands on the axis it turns onto."""
        turned: dict[str, tuple[int, int]] = {}
        for axis, (lo, hi) in (("X", cell[0::2]), ("Y", cell[1::2])):
            i, j = self.index(axis, lo, False), self.index(axis, hi, False)
            turned[self.image[axis][0]] = (min(i, j), max(i, j))
        return (turned["X"][0], turned["Y"][0], turned["X"][1], turned["Y"][1])

    def lanes(self, lanes: Mapping[PinLane, float]) -> dict[PinLane, float]:
        """A pinned lane is a coordinate on its run's lateral axis, so it turns
        as a point at its station's other coordinate; a station's own
        coordinates turn as one point."""
        turned: dict[PinLane, float] = {}
        for (node, line, axis), value in lanes.items():
            x, y = lanes[(node, "@", "x")], lanes[(node, "@", "y")]
            if line == "@":
                turned[(node, line, axis)] = self.turn.vec(x, y)[axis == "y"]
                continue
            new_axis = self.run_axis(axis)
            point = self.turn.vec(*((value, y) if axis == "x" else (x, value)))
            turned[(node, line, new_axis)] = point[new_axis == "y"]
        return turned

    def inputs(self, inputs: OrderInputs) -> OrderInputs:
        flip = -1 if self.turn.reflect else 1
        return replace(
            inputs,
            boxes={sid: self.box(box) for sid, box in inputs.boxes.items()},
            bands={sid: self.band(cell) for sid, cell in inputs.bands.items()},
            lanes=self.lanes(inputs.lanes),
            runs=tuple(
                (
                    replace(
                        e,
                        src=End(e.src.section, self.turn.side(e.src.side)),
                        tgt=End(e.tgt.section, self.turn.side(e.tgt.side)),
                    ),
                    tuple(self.run(run) for run in runs),
                )
                for e, runs in inputs.runs
            ),
            coordinates={
                node: self.turn.vec(*xy) for node, xy in inputs.coordinates.items()
            },
            node_orders={
                node: {lid: flip * place for lid, place in order.items()}
                for node, order in inputs.node_orders.items()
            },
        )


def _decisions(inputs: OrderInputs) -> dict[tuple[Any, ...], int]:
    """Each co-occurrence's chain relation, by its two entries."""
    entries = corridor_entries(inputs)
    rule = _Rule(
        entries,
        inputs.priority,
        inputs.source_rank.__getitem__,
        turn_together_of(inputs.node_orders),
    )
    items = rule.items()
    cos = rule.cooccurrences(items)
    chains = rule.chains(cos, items)
    decision, _margin, _why = rule.decide(
        chains.root, rule.votes(cos, chains.linked, items)
    )

    def name(e: Entry) -> tuple[Any, ...]:
        return (e.edge, e.ordinal)

    return {
        (name(entries[x]), name(entries[y])): decision[chains.root[k]]
        for k, (x, y) in enumerate(cos)
    }


_REVERSED = {
    Direction.U: Direction.D,
    Direction.D: Direction.U,
    Direction.L: Direction.R,
    Direction.R: Direction.L,
}


def _turned_record(orders: CorridorOrders, grid: _GridTurn) -> dict[str, Any]:
    """*orders* turned: a strip whose lateral axis the turn reverses has its
    other block on its low side."""

    def strip(s: tuple[str, Any, Any]) -> tuple[str, Any, Any]:
        key = grid.key(CorridorKey(s[0], s[1], s[2], Direction.R))
        return (key.axis, key.low, key.high)

    def low(s: tuple[str, Any, Any], travel: Direction) -> Direction | None:
        if grid.image["X" if s[0] == "x" else "Y"][1] < 0:
            travel = _REVERSED[travel]
        return grid.turn.travel(travel)

    return {
        "orders": {
            grid.key(key): [(item.line, item.entries[0].edge) for item in items]
            for key, items in orders.orders.items()
        },
        "low": {strip(s): low(s, travel) for s, travel in orders.low_travel.items()},
        "crossings": Counter(
            (grid.key(c.key), c.lines, c.corner) for c in orders.crossings
        ),
    }


def _record(orders: CorridorOrders) -> dict[str, Any]:
    return {
        "orders": {
            key: [(item.line, item.entries[0].edge) for item in items]
            for key, items in orders.orders.items()
        },
        "low": dict(orders.low_travel),
        "crossings": Counter((c.key, c.lines, c.corner) for c in orders.crossings),
    }


@pytest.mark.parametrize("turn", TURNS, ids=lambda t: t.name)
@pytest.mark.parametrize("path", MAP_WITNESSES, ids=lambda p: p.stem)
def test_a_turned_witness_turns_its_record(path: Path, turn: _Turn) -> None:
    """Turned positions, sides, travels and node coordinates turn every
    chain's relation with them (reversing it under a mirror), and under a
    quarter turn the whole record."""
    if (path.stem, turn.name) in ORDER_TURN_EXCEPTIONS | LANE_TURN_EXCEPTIONS:
        pytest.skip("the turned lane plan is not the turned record")
    inputs = _inputs(path)
    grid = _GridTurn(turn, _sizes(inputs))
    image = grid.inputs(inputs)
    flip = -1 if turn.reflect else 1
    assert _decisions(image) == {k: flip * d for k, d in _decisions(inputs).items()}
    if not turn.reflect:
        assert _record(orders_of(image)) == _turned_record(orders_of(inputs), grid)


@pytest.mark.parametrize("turn", TURNS, ids=lambda t: t.name)
def test_a_turned_header_is_read_on_the_side_it_stands(turn: _Turn) -> None:
    """A strip open past a box ends at that box's header, or at its own edge
    where the header owes nothing, on whichever side and axis a turn stands
    the header; and a run passes clear of the headers it did before."""
    inputs = _inputs(EXAMPLES / "longread_variant_calling.mmd")
    grid = _GridTurn(turn, _sizes(inputs))
    image = grid.inputs(inputs)
    read = 0
    for sid in sorted(s for s in inputs.boxes if header_box_id(s) in inputs.boxes):
        key = grid.key(CorridorKey("y", (), (sid,), Direction.R))
        for bare in (frozenset[str](), frozenset({sid})):
            plain = without_headers(("y", (), (sid,)), inputs.boxes, bare)[sid]
            turned = without_headers((key.axis, key.low, key.high), image.boxes, bare)[
                sid
            ]
            assert turned == pytest.approx(grid.box(plain))
            read += plain != inputs.boxes[sid]
    assert read
    assert headers_passed_clear(
        corridor_entries(image), image.boxes, image.coordinates, image.lanes
    ) == headers_passed_clear(
        corridor_entries(inputs), inputs.boxes, inputs.coordinates, inputs.lanes
    )


# ---- data witnesses: the tiers, items, cycle break and position model


def _vote(k: int, rel: int, join: bool, rank: int, leg: int = 0) -> Vote:
    edge = ("s", "t", "a")
    end = LegEnd(edge, leg, True)
    return Vote(
        k, rel, join, rank, end, VoteKind.TURN_INSIDE, runs=frozenset({(edge, leg)})
    )


@pytest.mark.parametrize(
    ("votes", "decision", "rule", "mutant"),
    [
        pytest.param(
            [_vote(0, 1, False, 0, 1)] * 2 + [_vote(0, -1, True, 0)],
            1,
            CorridorRule.MAJORITY,
            "T1",
        ),
        pytest.param(
            [_vote(0, 1, False, 0), _vote(0, -1, True, 1)],
            1,
            CorridorRule.TURN_OFF_TIE,
            "Toff",
        ),
        pytest.param(
            [_vote(0, 1, False, 0, 1), _vote(0, -1, True, 1)],
            -1,
            CorridorRule.JOIN_TIE,
            "T2",
        ),
        pytest.param(
            [_vote(0, 1, False, 1), _vote(0, -1, False, 0)],
            -1,
            CorridorRule.FIRST_SECTION_TIE,
            "T3",
        ),
        pytest.param(
            [_vote(0, 1, False, 0), _vote(0, -1, False, 0)._replace(placed=True)],
            -1,
            CorridorRule.PLACED_TIE,
            "Tplaced",
        ),
    ],
)
def test_a_tier_decides_a_tie_of_the_tiers_before_it(
    votes: list[Any], decision: int, rule: CorridorRule, mutant: str
) -> None:
    keyed = {i: vote for i, vote in enumerate(votes)}
    decided, _margin, why = _Rule.decide([0], keyed)
    assert decided == {0: decision}
    assert (why[0].rule, why[0].over) == (rule, LADDER[: LADDER.index(rule)])
    with MUTANTS[mutant]():
        assert _Rule.decide([0], keyed)[0] != {0: decision}


_KEY = CorridorKey("y", ("upper",), ("lower",), Direction.R)


def _entry(line: str, start: int, end: int, edge: int = 0) -> Entry:
    def at(rank: int) -> OrderEnd:
        return OrderEnd((rank, None, None), 0)

    return Entry(
        (f"s{edge}{line}", f"t{edge}{line}", line),
        0,
        0,
        0,
        _KEY,
        (start, end),
        at(2 * start),
        at(2 * end + 2),
        at(2 * start),
        at(2 * end + 2),
    )


def test_a_line_holds_one_lane_where_its_entries_overlap() -> None:
    overlapping = [_entry("a", 0, 2), _entry("a", 1, 3, edge=1)]
    disjoint = [_entry("a", 0, 0, edge=2), _entry("a", 2, 2, edge=3)]
    rule = _Rule(overlapping + disjoint, {}, lambda _e: 0, lambda *_a: 0)
    assert rule.items() == [(_KEY, "a", 0)] * 2 + [(_KEY, "a", 0)] * 2
    assert _Rule(disjoint, {}, lambda _e: 0, lambda *_a: 0).items() == [
        (_KEY, "a", 0),
        (_KEY, "a", 1),
    ]
    with MUTANTS["items-disjoint"]():
        assert _Rule(disjoint, {}, lambda _e: 0, lambda *_a: 0).items() == [
            (_KEY, "a", 0),
            (_KEY, "a", 0),
        ]


def test_a_tie_of_every_tier_goes_by_declaration_order() -> None:
    """Two lines sharing a corridor with no vote between them lie in the
    order they are declared in."""
    entries = [_entry("a", 0, 3), _entry("b", 0, 3)]

    def order() -> list[str]:
        found = order_module.decide_orders(
            entries, {"b": 0, "a": 1}, lambda _e: 0, None
        )  # type: ignore[arg-type]
        return [item.line for item in found.orders[_KEY]]

    assert order() == ["b", "a"]
    with MUTANTS["T4"]():
        assert order() == ["a", "b"]


def test_a_cycle_breaks_at_its_lightest_relation() -> None:
    """Relations b before a (1), c before b (3) and a before c (2) cycle:
    the merge places first the item whose relations from those left weigh
    least, and records the break as a crossing at no corner."""
    entries = [_entry(line, 0, 3) for line in "abc"]
    weights = {("a", "b"): 1, ("a", "c"): -2, ("b", "c"): 3}

    def votes(self: _Rule, cos: Any, linked: Any, item: Any) -> dict[Any, Any]:
        return {
            k: _vote(k, weights[(self.entries[x].line, self.entries[y].line)], False, 0)
            for k, (x, y) in enumerate(cos)
        }

    priority = {"c": 0, "b": 1, "a": 2}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(_Rule, "votes", votes)
        found = order_module.decide_orders(entries, priority, lambda _e: 0, None)  # type: ignore[arg-type]
        with MUTANTS["cycle-weight"]():
            unweighted = order_module.decide_orders(
                entries,
                priority,
                lambda _e: 0,
                None,  # type: ignore[arg-type]
            )
    assert [item.line for item in found.orders[_KEY]] == ["a", "c", "b"]
    assert [item.line for item in unweighted.orders[_KEY]] != ["a", "c", "b"]
    assert [c for c in found.crossings if c.corner is None] == [
        order_module.CorridorCrossing(
            _KEY,
            ("a", "b", "c"),
            None,
            why=CorridorWhy(CorridorRule.CYCLE, ("a", "b", "c")),
        )
    ]
    (cycle,) = [c for c in found.crossings if c.corner is None]
    assert cycle.why == CorridorWhy(CorridorRule.CYCLE, ("a", "b", "c"))


def test_a_chain_weighs_once_however_often_its_pair_cooccurs() -> None:
    """Relations b before a (2), a before c (3) and c before b (4) cycle,
    with b's two overlapping entries one item, so b co-occurs twice with
    each other line.  Weighed once per chain, a's incoming relations weigh
    least and a goes first; weighed per co-occurrence, b's relations double
    and c goes first."""
    entries = [
        _entry("a", 0, 3),
        _entry("b", 0, 3),
        _entry("b", 0, 3, edge=1),
        _entry("c", 0, 3),
    ]
    weights = {("a", "b"): 2, ("a", "c"): -3, ("b", "c"): 4}

    def votes(self: _Rule, cos: Any, linked: Any, item: Any) -> dict[Any, Any]:
        out: dict[Any, Any] = {}
        for k, (x, y) in enumerate(cos):
            pair = (self.entries[x].line, self.entries[y].line)
            out.setdefault(pair, _vote(k, weights[pair], False, 0))
        return out

    def order() -> list[str]:
        found = order_module.decide_orders(entries, {}, lambda _e: 0, None)  # type: ignore[arg-type]
        return [item.line for item in found.orders[_KEY]]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(_Rule, "votes", votes)
        once = order()
        with MUTANTS["chain-weight"]():
            per_cooccurrence = order()
    assert once == ["a", "c", "b"]
    assert per_cooccurrence == ["c", "b", "a"]


def test_the_position_model_orders_bands_and_gaps() -> None:
    compare = order_module.compare
    assert compare((1, 5.0, None), (2, None, None)) == -1
    assert compare((2, None, None), (3, 0.0, None)) == -1
    assert compare((3, 4.0, None), (3, 4.0, None)) == 0
    assert compare((3, 4.0, None), (3, 5.0, None)) == -1
    assert compare((4, None, None), (4, None, None)) == 0
    assert compare((3, None, 1), (3, None, 2)) == -1
    assert compare((3, 4.0, None), (3, None, 1)) is None
    with MUTANTS["position-undecidable"]():
        assert order_module.compare((3, 4.0, None), (3, None, 1)) is not None


def _decided(orders: CorridorOrders) -> tuple[Any, ...]:
    return (
        {
            key: [
                (item.line, frozenset(item.entries), _why(item.why)) for item in items
            ]
            for key, items in orders.orders.items()
        },
        dict(orders.low_travel),
        {strip: _why(why) for strip, why in orders.low_why.items()},
        Counter((c, _why(c.why)) for c in orders.crossings),
    )


def _why(why: CorridorWhy | None) -> tuple[Any, ...] | None:
    """*why*, and every decision it rests on, whatever order votes were cast
    in."""
    return why and (
        why.rule,
        why.read,
        frozenset(why.votes),
        why.over,
        tuple(_why(by) for by in why.by),
    )


@pytest.mark.parametrize("path", READING_ORDER_MAPS, ids=lambda p: p.stem)
def test_no_decision_follows_the_order_leg_pairs_are_read_in(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every order decision a render of the map takes, taken again with the
    pairs of legs that lie beside each other read in four other orders,
    gives the same orders, low sides and crossings, each at the same corner
    with the same leg ends, and each named by the same rule reading the same
    votes and resting on the same decisions in the same order."""
    decide = order_module.decide_orders
    pairs = _Rule.cooccurrences
    seed: list[int] = []

    def shuffled(self: _Rule, item: Any) -> list[tuple[int, int]]:
        found = pairs(self, item)
        if seed:
            random.Random(seed[0]).shuffle(found)
        return found

    calls = 0

    def checked(*args: Any, **kwargs: Any) -> CorridorOrders:
        nonlocal calls
        calls += 1
        stated = decide(*args, **kwargs)
        for n in range(4):
            seed[:] = [n]
            try:
                assert _decided(decide(*args, **kwargs)) == _decided(stated)
            finally:
                seed.clear()
        return stated

    monkeypatch.setattr(_Rule, "cooccurrences", shuffled)
    monkeypatch.setattr(order_module, "decide_orders", checked)
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    build_render_plan(graph, resolve_theme(graph))
    assert calls
