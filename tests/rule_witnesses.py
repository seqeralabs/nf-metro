"""One witness per plan rule: a committed map the rule decides, the relation
its docstring states as drawn there, and a break of the rule that the
relation catches.

``draws`` asserts the relation between named nodes and lines of the map.
``plant`` breaks the rule in the planner.  A broken run fails ``draws``
(``kill_by`` ``"drawn"``, or ``"direction"`` where the break turns the rule
round, removing it drawing the same) or is refused: by the routing bundle
guard naming the pair the rule orders (``"guard"``), or by a plan or routing
error naming the rule's subject (``"refused"``).  Where no break moves the
drawing, the broken run fails ``records`` instead (``"record"``).

The corridor rules and vote kinds are witnessed in
:mod:`corridor_rule_witnesses`.
"""

from __future__ import annotations

import builtins
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from corridor_record import entries
from lane_witnesses import fan_slots
from rule_drawing import Drawn, crossing_pairs

import nf_metro.layout.lane_plan as lp
import nf_metro.layout.port_order_plan as po
from nf_metro.layout.corridor_rules import CorridorRule, VoteKind
from nf_metro.layout.lane_rules import LaneRule, LaneWhy, Step
from nf_metro.layout.level_runs import LevelRuns
from nf_metro.parser.model import is_bypass_v

ROOT = Path(__file__).resolve().parent.parent
TOPOLOGIES = ROOT / "examples" / "topologies"
FIXTURES = ROOT / "tests" / "fixtures"
REGRESSIONS = FIXTURES / "regressions"
REPROS = FIXTURES / "curve_invariant_repros"

Rule = LaneRule | po.OrderRule | CorridorRule | VoteKind
Plant = Callable[[pytest.MonkeyPatch], None]


@dataclass(frozen=True)
class Says:
    """The corridor record entries at each named place are exactly these."""

    places: tuple[tuple[str, tuple[str, ...]], ...]

    def __call__(self, d: Drawn) -> None:
        found = entries(d.record)
        for name, values in self.places:
            assert found.get(name) == sorted(values), (name, found.get(name))


@dataclass(frozen=True)
class Shown:
    """A map on which part of a rule is shown, with the break that refutes it
    there."""

    path: Path | str
    """A committed map, or the source text of one a test holds."""
    records: Callable[[Drawn], None] | None = None
    """Asserts the plan record names the rule where ``draws`` looks; ``None``
    for a member no entry names, or whose entries no committed map records."""
    draws: Callable[[Drawn], None] | None = None
    plant: Plant | None = None
    """``None`` only for another map of a lane or order rule, which only the
    unbroken planner draws."""
    kill_by: str = "drawn"
    guard: str | None = None
    """What the guard or error that refuses the broken run says."""
    subject: tuple[str, ...] = ()
    """The lines, or the edge, the refusing error names."""


@dataclass(frozen=True)
class Witness(Shown):
    """A rule's own map; ``also`` shows further parts of the rule."""

    member: Rule = field(kw_only=True)
    note: str = field(default="", kw_only=True)
    also: tuple[Shown, ...] = field(default=(), kw_only=True)


@dataclass(frozen=True)
class Unwitnessed:
    member: Rule
    verdict: str
    """``DEAD``, ``NO_WITNESS_YET`` or ``FAIL_CLOSED``."""
    reason: str
    owner: str
    """The issue or #2094 step that owes the witness or the ruling."""


WITNESSES: list[Witness] = []


def _witness(
    member: Rule,
    path: Path,
    *,
    plant: Plant,
    records: Callable[[Drawn], None] | None = None,
    kill_by: str = "drawn",
    guard: str | None = None,
    note: str = "",
    also: tuple[Shown, ...] = (),
) -> Callable[[Callable[[Drawn], None]], Callable[[Drawn], None]]:
    def register(draws: Callable[[Drawn], None]) -> Callable[[Drawn], None]:
        WITNESSES.append(
            Witness(
                path,
                records,
                draws,
                plant,
                kill_by,
                guard,
                member=member,
                note=note,
                also=also,
            )
        )
        return draws

    return register


# ---- record assertions


def _each(*checks: Callable[[Drawn], None]) -> Callable[[Drawn], None]:
    def check(d: Drawn) -> None:
        for one in checks:
            one(d)

    return check


def _decides(member: LaneRule, node: str, line: str) -> Callable[[Drawn], None]:
    def check(d: Drawn) -> None:
        why = d.why(node, line)
        assert member in (why.rule, *(step.rule for step in why.then)), why

    return check


def _forces(member: LaneRule, port: str) -> Callable[[Drawn], None]:
    def check(d: Drawn) -> None:
        assert member in {f.rule for f in d.forced(port)}

    return check


def _orders(member: po.OrderRule, port: str) -> Callable[[Drawn], None]:
    def check(d: Drawn) -> None:
        assert d.plan.port_orders.orders[port].rule is member

    return check


def _pairs(member: po.OrderRule, port: str, a: str, b: str) -> Callable[[Drawn], None]:
    def check(d: Drawn) -> None:
        order = d.plan.port_orders.orders[port]
        lines = d.port_lines(port)
        i = lines.index(a)
        assert lines[i + 1] == b
        assert order.pairs[i].rule is member

    return check


# ---- breaking a rule


def _swap(owner: Any, name: str, make: Callable[[Any], Any]) -> Plant:
    """Replace ``owner.name`` with *make* of it."""
    return lambda mp: mp.setattr(owner, name, make(getattr(owner, name)))


def _gut(owner: Any, name: str, stand_in: Any) -> Plant:
    return lambda mp: mp.setattr(owner, name, stand_in)


def _rewrite_lanes(
    rewrite: Callable[[lp._Book[Any], Any, LaneWhy], LaneWhy],
) -> Plant:
    """Pass every decision entering a lane book through *rewrite*."""

    def make(put: Callable[..., None]) -> Callable[..., None]:
        def rewriting(self: lp._Book[Any], key: Any, why: LaneWhy) -> None:
            put(self, key, rewrite(self, key, why))

        return rewriting

    return _swap(lp._Book, "put", make)


def _never_moves(member: LaneRule) -> Plant:
    def make(moved: Callable[..., LaneWhy]) -> Callable[..., LaneWhy]:
        def unmoved(self: LaneWhy, step: Step) -> LaneWhy:
            return self if step.rule is member else moved(self, step)

        return unmoved

    return _swap(LaneWhy, "moved", make)


def _no_part_pins(member: LaneRule) -> Plant:
    def make(part_pins: Callable[..., Any]) -> Callable[..., Any]:
        def without(self: Any, run: Any, fixed: Any) -> Any:
            found = part_pins(self, run, fixed)
            return {k: w for k, w in found.items() if w.rule is not member}

        return without

    return _swap(lp._Tracks, "_part_pins", make)


def _keeping_own_lanes(member: LaneRule) -> Plant:
    """A perpendicular port *member* would set keeps its lines' own lanes."""

    def make(carry: Callable[..., Any]) -> Callable[..., Any]:
        def own_lanes(
            self: Any, port_id: str, draw: int, order: po.PortOrder | None
        ) -> Any:
            drawn = carry(self, port_id, draw, order)
            if drawn.rule is not member:
                return drawn
            lanes = {lid: self.lanes[(port_id, lid)] for lid in drawn.lanes}
            if self.graph.ports[port_id].is_entry:
                least = min(lanes.values())
                lanes = {lid: k - least for lid, k in lanes.items()}
            return lp._Drawn(lanes, LaneRule.PERPENDICULAR_OWN, ())

        return own_lanes

    return _swap(lp._Tracks, "_carry", make)


def _reverse_mates(owner: Any, name: str, at: int) -> Plant:
    """Reverse each ``(a, b)`` pair passed as argument *at* of ``owner.name``."""

    def make(method: Callable[..., Any]) -> Callable[..., Any]:
        def turned(self: Any, *args: Any) -> Any:
            changed = list(args)
            changed[at] = [(b, a) for a, b in changed[at]]
            return method(self, *changed)

        return turned

    return _swap(owner, name, make)


# ---- lane rules: level runs and the lines that ride them


def _every_node_its_own_run(mp: pytest.MonkeyPatch) -> None:
    level_runs = lp.level_runs

    def singletons(nodes: Any, edges: Any, lateral: Any, tol: float) -> LevelRuns:
        found = level_runs(nodes, edges, lateral, tol)
        return LevelRuns(
            {n: [n] for n in nodes},
            {n: n for n in nodes},
            dict(found.level_run_of),
            set(),
        )

    mp.setattr(lp, "level_runs", singletons)


@_witness(
    LaneRule.LEVEL_RUNS,
    TOPOLOGIES / "compact_gap_peer_conflict.mmd",
    plant=_every_node_its_own_run,
)
def _a_level_run_holds_one_lane_per_line(d: Drawn) -> None:
    assert d.off("p4", "beta") == d.off("p1", "beta")


def _helper_a_lane_over(book: Any, key: Any, why: LaneWhy) -> LaneWhy:
    if (
        isinstance(key, tuple)
        and is_bypass_v(key[0])
        and why.rule is not LaneRule.LOOP_RIDER
    ):
        return replace(why, lane=why.final + 1, then=())
    return why


@_witness(
    LaneRule.HELPER_ON_STRAIGHT,
    TOPOLOGIES / "co_row_feeders_shared_diagonal.mmd",
    plant=_rewrite_lanes(_helper_a_lane_over),
)
def _a_helper_on_a_straight_keeps_its_station_lane(d: Drawn) -> None:
    assert d.off("__bypass_s0n1__s0n0", "l1") == d.off("s0n0", "l1")
    assert d.off("__bypass_s0n1__s0n0_2", "l3") == d.off("s0n0", "l3")


@_witness(
    LaneRule.LOOP_RIDER,
    REGRESSIONS / "source_seat_off_foreign_peel_lane.mmd",
    records=_decides(LaneRule.LOOP_RIDER, "__bypass_fastqc__gather", "trim"),
    plant=_gut(lp._Tracks, "_loop_riders", lambda self, *a: {}),
)
def _a_loop_leg_holds_its_source_lane(d: Drawn) -> None:
    assert d.off("__bypass_fastqc__gather", "trim") == d.off("gather", "trim")


# ---- lane rules: entries, seams and fans


@_witness(
    LaneRule.SEAM_PIN,
    REPROS / "backward_right_entry_lane_handover.mmd",
    records=_decides(LaneRule.SEAM_PIN, "merge", "level"),
    plant=_gut(lp._Tracks, "_pins", lambda self, entry_id: {}),
)
def _a_straight_seam_is_crossed_without_a_jog(d: Drawn) -> None:
    assert d.lateral("merge", "level") == d.lateral("level_src__exit_left", "level")


def _no_fan_slots(init: Callable[..., None]) -> Callable[..., None]:
    def unslotted(self: Any, *args: Any) -> None:
        init(self, *args)
        self.fan_slots.clear()

    return unslotted


@_witness(
    LaneRule.FAN_SLOT,
    REGRESSIONS / "born_exit_tied_heads_fan_order.mmd",
    records=_decides(LaneRule.FAN_SLOT, "s1", "a"),
    plant=_swap(lp._Tracks, "__init__", _no_fan_slots),
)
def _a_carrier_slot_fixes_its_line(d: Drawn) -> None:
    slots = fan_slots(d.source)
    apart = slots["s1", "a"] - slots["s1", "c"]
    assert d.off("s1", "a") - d.off("s1", "c") == apart * d.step


def _fill_in_reverse_order(fill: Callable[..., Any]) -> Callable[..., Any]:
    def reversed_order(order: Any, pins: Any, bundles: Any = ()) -> Any:
        return fill(list(order)[::-1], pins, bundles)

    return reversed_order


def _lines_before_a_pin_fill_below_it_nearest_first(d: Drawn) -> None:
    pin = d.off("target__entry_right", "direct")
    assert d.off("target__entry_right", "feed_b") == pin - d.step
    assert d.off("target__entry_right", "feed_a") == pin - 2 * d.step


@_witness(
    LaneRule.SEAM_FILL,
    ROOT / "examples" / "variantprioritization.mmd",
    records=_each(
        _decides(LaneRule.SEAM_FILL, "run_cpsr__entry_left", "germline"),
        _decides(LaneRule.SEAM_FILL, "run_pcgr__entry_left", "reference"),
    ),
    plant=_swap(lp, "_fill_round_pins", _fill_in_reverse_order),
    also=(
        Shown(
            FIXTURES / "opposing_entry_partial_port_line.mmd",
            _each(
                _decides(LaneRule.SEAM_FILL, "target__entry_right", "feed_a"),
                _decides(LaneRule.SEAM_FILL, "target__entry_right", "feed_b"),
            ),
            _lines_before_a_pin_fill_below_it_nearest_first,
        ),
    ),
)
def _a_filled_line_takes_the_next_lane_on_its_side(d: Drawn) -> None:
    before = d.off("run_cpsr__entry_left", "germline")
    assert before == d.off("run_cpsr__entry_left", "reference") - d.step
    after = d.off("run_pcgr__entry_left", "reference")
    assert after == d.off("run_pcgr__entry_left", "somatic") + d.step


def _assert_crossings_are_recorded(d: Drawn, port: str) -> None:
    """The lines drawn crossing at *port* are those its records name: no pair
    crosses unrecorded, and every record is drawn."""
    drawn = d.crossings(port)
    recorded = [crossing_pairs(f) for f in d.forced(port)]
    assert drawn <= set().union(*recorded), (drawn, recorded)
    assert all(pairs & drawn for pairs in recorded), (drawn, recorded)


def _crossing_witness(
    member: LaneRule, path: Path, port: str, plant: Plant, **kw: Any
) -> None:
    _witness(member, path, records=_forces(member, port), plant=plant, **kw)(
        lambda d: _assert_crossings_are_recorded(d, port)
    )


_crossing_witness(
    LaneRule.SEAM_OPPOSED_CROSSING,
    REGRESSIONS / "approach_order_carry_sandwich.mmd",
    "sec3__entry_left",
    _gut(lp, "_opposed", lambda bundles: ()),
    kill_by="guard",
    guard=(
        r"bundle '__junction_sec0__exit_top'->'sec3__entry_left'.*"
        r"line 'l0' on LEFT of line 'l1'"
    ),
    note=(
        "The crossing is drawn whatever the entry's order: the rule moves no "
        "lane, and its record is what the bundle guard admits the crossing by."
    ),
)

_crossing_witness(
    LaneRule.SEAM_PIN_CROSSING,
    TOPOLOGIES / "return_trunk_over_member_run.mmd",
    "export__entry_left",
    _gut(lp._Tracks, "_record_pinned_crossings", lambda self, *a: None),
)
_crossing_witness(
    LaneRule.TURN_CROSSING,
    REGRESSIONS / "cohort_grant_beside_seated_runs.mmd",
    "sec4__entry_bottom",
    _gut(lp._Tracks, "_turn_crossings", lambda self, *a: None),
)
_crossing_witness(
    LaneRule.INTERLEAVE_CROSSING,
    REGRESSIONS / "cohort_reverse_frame_seating.mmd",
    "sec2__entry_left",
    _gut(lp._Tracks, "_record_interleaves", lambda self, entry_id: None),
)
_crossing_witness(
    LaneRule.CORRIDOR_JOIN_CROSSING,
    REGRESSIONS / "entry_trunk_row_bow.mmd",
    "tgt__entry_left",
    _gut(lp._Tracks, "_record_corridor_joins", lambda self, entry_id: None),
)


@_witness(
    LaneRule.FAN_SEAM,
    TOPOLOGIES / "fan_seam_straight_carrier.mmd",
    records=_decides(LaneRule.FAN_SEAM, "second__exit_right", "c"),
    plant=_gut(lp._Tracks, "_fan_seam_pins", lambda self, members, fixed: {}),
)
def _a_fan_seam_runs_straight(d: Drawn) -> None:
    for line in ("c", "d"):
        assert d.lateral("second__exit_right", line) == d.lateral(
            "sink__entry_left", line
        )


# ---- lane rules: perpendicular ports


@_witness(
    LaneRule.PERPENDICULAR_SEAM,
    TOPOLOGIES / "bt_entry_bypass_steps_off_at_port.mmd",
    records=_decides(LaneRule.PERPENDICULAR_SEAM, "qc__entry_left", "rna"),
    plant=_gut(lp._Tracks, "perpendicular_seams", lambda self: {}),
)
def _a_perpendicular_seam_holds_the_flow_port_offset(d: Drawn) -> None:
    assert d.off("qc__entry_left", "rna") == d.off("prep__exit_right", "rna")


@_witness(
    LaneRule.PERPENDICULAR_COLUMN,
    TOPOLOGIES / "bottom_entry_two_feeders_own_lanes.mmd",
    records=_decides(LaneRule.PERPENDICULAR_COLUMN, "normalize__entry_bottom", "bam"),
    plant=_keeping_own_lanes(LaneRule.PERPENDICULAR_COLUMN),
)
def _a_port_carries_its_column_lanes(d: Drawn) -> None:
    for line in ("bam", "counts"):
        assert d.off("normalize__entry_bottom", line) == d.off("quant", line)


@_witness(
    LaneRule.PERPENDICULAR_ORDER,
    REGRESSIONS / "departure_order_fork_port_stop.mmd",
    records=_decides(LaneRule.PERPENDICULAR_ORDER, "sec1__exit_right", "l2"),
    plant=_keeping_own_lanes(LaneRule.PERPENDICULAR_ORDER),
)
def _an_exit_keeps_the_gaps_of_the_entry_it_feeds(d: Drawn) -> None:
    for line in ("l2", "l3"):
        assert d.off("sec1__exit_right", line) - d.off(
            "sec1__exit_right", "l4"
        ) == d.off("sec2__entry_left", line) - d.off("sec2__entry_left", "l4")


def _merge_each_turn_reversed(after: Callable[..., Any]) -> Callable[..., Any]:
    def turned(self: Any, turn: Any, sign: float) -> list[str]:
        return after(self, turn, sign)[::-1]

    return turned


@_witness(
    LaneRule.PERPENDICULAR_TURN_MERGE,
    TOPOLOGIES / "born_line_turns_off_first_perp_entry.mmd",
    records=_decides(LaneRule.PERPENDICULAR_TURN_MERGE, "dst__entry_left", "l1"),
    plant=_swap(lp._Tracks, "_after_turn", _merge_each_turn_reversed),
    kill_by="guard",
    guard=r"bundle 'dst__entry_left'->'stats'.*line 'l1' on LEFT of line 'l2'",
    note=(
        "The break turns the rule round: merging no turns at all draws the same "
        "on every map the rule decides."
    ),
)
def _a_perpendicular_entry_lines_up_each_turn(d: Drawn) -> None:
    entry = d.off("dst__entry_left", "l1") - d.off("dst__entry_left", "l2")
    assert entry == d.off("stats", "l1") - d.off("stats", "l2")


@_witness(
    LaneRule.PERPENDICULAR_DROP,
    REGRESSIONS / "perp_entry_column_straight_drop.mmd",
    records=_decides(LaneRule.PERPENDICULAR_DROP, "sec4__entry_top", "l1"),
    plant=_gut(lp._Tracks, "_drops", lambda self, *a: []),
)
def _an_entry_takes_its_drop_lane(d: Drawn) -> None:
    assert d.off("sec4__entry_top", "l1") == d.off("sec3__exit_bottom", "l1")


# ---- lane rules: section and run orders


@_witness(
    LaneRule.SECTION_ORDER,
    TOPOLOGIES / "tb_lr_exit_left.mmd",
    plant=_swap(
        lp._Tracks,
        "_merge",
        lambda merge: lambda self, lines, chains, sid: merge(self, lines, [], sid),
    ),
)
def _a_section_takes_its_entry_order(d: Drawn) -> None:
    assert d.order("r1") == d.order("work__exit_left")


@_witness(
    LaneRule.BORN_SIDE,
    REGRESSIONS / "born_line_runs_on_level_fed_from_below.mmd",
    plant=_gut(lp._Tracks, "_born_order", lambda self, sec, order, born: list(order)),
)
def _a_born_line_lies_on_the_side_it_turns_off_to(d: Drawn) -> None:
    for mate in ("l1", "l2"):
        assert frozenset(("l0", mate)) not in d.crossings("dst__entry_left")


@_witness(
    LaneRule.PEEL_ORDER,
    TOPOLOGIES / "same_destination_vertical_convergence.mmd",
    plant=_gut(lp._Tracks, "_peel_chains", lambda self, sid, born: []),
)
def _born_lines_peel_off_their_fan_uncrossed(d: Drawn) -> None:
    assert frozenset(("lower", "scaffold")) not in d.crossings("s0__exit_right")


@_witness(
    LaneRule.PARTING_ORDER,
    TOPOLOGIES / "disjoint_sameline_trunks.mmd",
    plant=_gut(lp._Tracks, "_forward_chains", lambda self, sid, born, order: []),
)
def _born_lines_for_one_side_order_by_how_far_they_go(d: Drawn) -> None:
    consumers = {"a": "c_node", "b": "b_node", "c": "d_node"}
    by_reach = sorted(consumers, key=lambda m: d.graph.stations[consumers[m]].x)
    assert d.order("secA__exit_right") == by_reach


@_witness(
    LaneRule.FAN_LANDING,
    REGRESSIONS / "born_exit_tied_heads_fan_order.mmd",
    plant=_gut(
        lp._Tracks, "_fan_landing", lambda self, chain, heads, side, sense: list(chain)
    ),
    kill_by="guard",
    guard=(
        r"bundle '__junction_z0__exit_right'->'z2__entry_left'.*"
        r"line 'c' on LEFT of line 'a'"
    ),
    note=(
        "The carrier fixes the landing slots, so tied lines leaving in another "
        "order flip within their bundle, which the bundle guard refuses."
    ),
)
def _tied_lines_leave_in_their_landing_slots(d: Drawn) -> None:
    exit_gap = d.off("z0__exit_right", "a") - d.off("z0__exit_right", "c")
    landing_gap = d.off("z2__entry_left", "a") - d.off("z2__entry_left", "c")
    assert exit_gap * landing_gap > 0


@_witness(
    LaneRule.ARRIVAL,
    TOPOLOGIES / "co_row_feeders_shared_diagonal.mmd",
    plant=_gut(
        lp._Tracks,
        "_arrival",
        lambda self, run, lid: lp._Arrival(0.0, None, None, None),
    ),
)
def _lines_sort_by_where_they_arrive_from(d: Drawn) -> None:
    fed_from_below = d.graph.stations["s0n0"].y > d.graph.stations["s0n1"].y
    assert (d.off("s0n1", "l0") > d.off("s0n1", "l2")) == fed_from_below


@_witness(
    LaneRule.TURNED_IN,
    TOPOLOGIES / "lr_perp_top_exit_perp_entry_diverging.mmd",
    plant=_gut(lp, "_TURNED_IN", 1.0),
)
def _a_turned_in_line_stays_near_its_level(d: Drawn) -> None:
    from_above = d.graph.stations["d"].y < d.graph.stations["e"].y
    assert (d.off("e", "main") < d.off("e", "branch")) == from_above


@_witness(
    LaneRule.NEST,
    REGRESSIONS / "cohort_top_exit_landing_order.mmd",
    plant=_gut(lp, "_nest_by_source", lambda order, arrival, nest, rank: list(order)),
)
def _the_line_from_farther_upstream_nests_outside(d: Drawn) -> None:
    near, far = d.graph.stations["s1n1"], d.graph.stations["sec1__entry_left"]
    assert near.y == far.y < d.graph.stations["s1n2"].y
    assert far.x < near.x
    assert d.off("s1n2", "l1") > d.off("s1n2", "l2")


def _no_parting_rank(mp: pytest.MonkeyPatch) -> None:
    """``_arrival``'s parting branch, told apart by its own outside step, is
    answered as for a run on which no other line carries on."""
    marker = 0.0123
    bypassed: list[float] = []
    bypass_side = lp._Tracks._bypass_side
    arrival = lp._Tracks._arrival

    def seen_bypass(self: Any, *args: Any) -> float | None:
        found = bypass_side(self, *args)
        if found is not None:
            bypassed.append(found)
        return found

    def unparted(self: Any, run: Any, lid: str) -> Any:
        bypassed.clear()
        found = arrival(self, run, lid)
        side = abs(found.key) - marker
        if bypassed or abs(side - round(side, 1)) > 1e-9:
            return found
        return arrival(self, replace(run, present=[lid]), lid)

    mp.setattr(lp, "_OUTSIDE", marker)
    mp.setattr(lp._Tracks, "_bypass_side", seen_bypass)
    mp.setattr(lp._Tracks, "_arrival", unparted)


@_witness(
    LaneRule.PARTING_RANK,
    ROOT / "examples" / "rnaseq_sections.mmd",
    plant=_no_parting_rank,
)
def _a_parting_line_lies_outside_on_its_leave_side(d: Drawn) -> None:
    level = d.graph.stations["umi_tools_dedup"].y
    assert d.graph.stations["_h1"].y > level
    assert d.graph.stations["bowtie2_align"].y > level
    assert d.off("umi_tools_dedup", "hisat2") > d.off(
        "umi_tools_dedup", "bowtie2_salmon"
    )


@_witness(
    LaneRule.LATER_PART_BUNDLES,
    TOPOLOGIES / "funcprofiler_upstream.mmd",
    plant=_reverse_mates(lp._Tracks, "_keep_bundles", 2),
    kill_by="direction",
    note=(
        "Passing no mates draws the same on every map the rule decides.  No "
        "committed map records its forced crossing."
    ),
)
def _a_later_part_keeps_the_entering_bundle(d: Drawn) -> None:
    bundle = {
        e.line_id
        for e in d.graph.edges
        if (e.source, e.target) == ("merge", "input__exit_right")
    }
    assert len(bundle) > 1
    assert [m for m in d.order("input__exit_right") if m in bundle] == [
        m for m in d.order("merge") if m in bundle
    ]


@_witness(
    LaneRule.CARRIED_ORDER,
    REGRESSIONS / "cohort_pinned_member_past_fixed_lane.mmd",
    plant=_swap(
        lp._Tracks,
        "_carried_orders",
        lambda carried: (
            lambda self, sid: {
                port: [chain[::-1] for chain in chains]
                for port, chains in carried(self, sid).items()
            }
        ),
    ),
    kill_by="direction",
    note="Carrying no orders draws the same on every map the rule decides.",
)
def _an_exit_carries_its_upstream_exit_order(d: Drawn) -> None:
    shared = {"m1", "m2"}
    assert [m for m in d.order("z2__exit_right") if m in shared] == [
        m for m in d.order("z1__exit_right") if m in shared
    ]


# ---- lane rules: pins and fills


@_witness(
    LaneRule.PART_KEEP,
    TOPOLOGIES / "source_sibling_vs_fork_peel_lane.mmd",
    records=_decides(LaneRule.PART_KEEP, "align", "main"),
    plant=_no_part_pins(LaneRule.PART_KEEP),
)
def _a_later_part_keeps_the_lane_ridden_in(d: Drawn) -> None:
    assert d.off("align", "main") == d.off("trim", "main")


@_witness(
    LaneRule.BUNDLE_KEEP,
    TOPOLOGIES / "top_descent_over_left_entry.mmd",
    records=_decides(LaneRule.BUNDLE_KEEP, "t2", "gg"),
    plant=_no_part_pins(LaneRule.BUNDLE_KEEP),
)
def _a_whole_bundle_keeps_its_lanes(d: Drawn) -> None:
    for line in ("gg", "rr"):
        assert d.off("t2", line) == d.off("t1", line)


def _mirror_fill_past(book: Any, key: Any, why: LaneWhy) -> LaneWhy:
    if isinstance(key, str) and why.rule is LaneRule.FILL_PAST:
        return replace(why, lane=min(book.values()) - 1)
    return why


@_witness(
    LaneRule.FILL_PAST,
    TOPOLOGIES / "source_vs_terminal_peel_lane.mmd",
    records=_decides(LaneRule.FILL_PAST, "trim", "main"),
    plant=_rewrite_lanes(_mirror_fill_past),
)
def _a_free_line_lies_one_past_the_line_before(d: Drawn) -> None:
    """``ref``, the line before, fills the run's floor, and an end pin then
    moves it."""
    floor = min(map(list(d.graph.lines).index, d.graph.station_lines("trim")))
    assert d.off("trim", "main") == (floor + 1) * d.step


@_witness(
    LaneRule.HAND_OVER,
    REGRESSIONS / "fanout_repeat_same_row_continuation.mmd",
    records=_decides(LaneRule.HAND_OVER, "s_in", "hub"),
    plant=_gut(lp._Tracks, "_partner_lane", lambda self, *a: None),
)
def _a_line_takes_over_the_lane_it_hands_to(d: Drawn) -> None:
    assert d.off("s_in", "hub") == d.off("s_hub", "far")


def _run_floor_a_lane_up(book: Any, key: Any, why: LaneWhy) -> LaneWhy:
    if isinstance(key, str) and why.rule is LaneRule.RUN_FLOOR:
        return replace(why, lane=why.lane + 1)
    return why


def _assert_on_lowest_slot(d: Drawn, node: str, line: str) -> None:
    """*line* lies on the lowest section slot among *node*'s lines."""
    slot = list(d.graph.lines).index
    assert d.off(node, line) == min(map(slot, d.graph.station_lines(node))) * d.step


@_witness(
    LaneRule.RUN_FLOOR,
    TOPOLOGIES / "tb_convergence_straight_drop.mmd",
    records=_each(
        _decides(LaneRule.RUN_FLOOR, "side", "b"),
        _decides(LaneRule.RUN_FLOOR, "merge", "a"),
    ),
    plant=_rewrite_lanes(_run_floor_a_lane_up),
    also=(
        Shown(
            TOPOLOGIES / "co_row_feeders_shared_diagonal.mmd",
            _decides(LaneRule.RUN_FLOOR, "s0n1", "l2"),
            lambda d: _assert_on_lowest_slot(d, "s0n1", "l2"),
        ),
    ),
)
def _a_run_takes_its_lowest_section_slot(d: Drawn) -> None:
    _assert_on_lowest_slot(d, "side", "b")
    _assert_on_lowest_slot(d, "merge", "a")


@_witness(
    LaneRule.PINNED_FLOOR,
    REGRESSIONS / "entry_slot_overlay_tied_feeders.mmd",
    plant=_gut(lp._Tracks, "_pinned_floor", lambda self, order, fixed: 0),
)
def _the_floor_drops_to_fit_a_free_line_below_its_pin(d: Drawn) -> None:
    assert d.off("z1__exit_right", "m0") - d.off("z1__exit_right", "m2") == d.step


@_witness(
    LaneRule.BELOW_PIN,
    REGRESSIONS / "entry_slot_overlay_tied_feeders.mmd",
    records=_decides(LaneRule.BELOW_PIN, "z1__exit_right", "m2"),
    plant=_never_moves(LaneRule.BELOW_PIN),
)
def _a_free_line_stays_below_the_next_pin(d: Drawn) -> None:
    assert d.off("z1__exit_right", "m2") < d.off("z1__exit_right", "m0")


@_witness(
    LaneRule.BUNDLED_PART,
    REPROS / "hub_fan_mixed_drop_bundles.mmd",
    records=_decides(LaneRule.BUNDLED_PART, "sink", "c"),
    plant=_reverse_mates(lp._Tracks, "_fill_bundled", 5),
    kill_by="direction",
    note="Passing no mates draws the same on every map the rule decides.",
)
def _a_bundled_free_line_takes_its_section_slot(d: Drawn) -> None:
    declared = list(d.graph.lines)
    for line in ("c", "d", "e", "f", "g"):
        assert d.off("sink", line) == declared.index(line) * d.step


@_witness(
    LaneRule.STEP_CLEAR,
    REGRESSIONS / "source_seat_off_foreign_peel_lane.mmd",
    records=_decides(LaneRule.STEP_CLEAR, "gather", "report"),
    plant=_never_moves(LaneRule.STEP_CLEAR),
)
def _coexisting_lines_hold_distinct_lanes(d: Drawn) -> None:
    assert d.off("gather", "report") != d.off("gather", "trim")


@_witness(
    LaneRule.BREEZE,
    REPROS / "trunk_lane_taken_by_turning_line.mmd",
    records=_decides(LaneRule.BREEZE, "s3n0", "l4"),
    plant=_gut(lp._Tracks, "_breezes", lambda self, *a: False),
)
def _a_stopping_line_leaves_a_lane_beside_a_passing_one(d: Drawn) -> None:
    assert abs(d.off("s3n0", "l4") - d.off("s3n0", "l0")) > d.step


@_witness(
    LaneRule.END_PIN,
    TOPOLOGIES / "source_vs_terminal_peel_lane.mmd",
    records=_each(
        _decides(LaneRule.END_PIN, "genome", "ref"),
        _decides(LaneRule.END_PIN, "trim", "ref"),
    ),
    plant=_gut(
        lp._Tracks, "_end_pinned_lanes", lambda self, run, lanes, fixed: lp._Book()
    ),
)
def _an_end_pinned_line_lies_one_past_its_end(d: Drawn) -> None:
    assert d.source.sections["analysis"].lane_ends["ref"] < 0
    assert d.off("genome", "ref") == 0
    assert d.off("trim", "ref") == d.off("trim", "main") - d.step


@_witness(
    LaneRule.CLOSE_UP,
    TOPOLOGIES / "born_line_level_past_departing_bundle.mmd",
    records=_decides(LaneRule.CLOSE_UP, "bam", "l1"),
    plant=_gut(
        lp._Tracks,
        "_close_up",
        lambda self, members, lanes, ends, fixed: (lanes, ends),
    ),
)
def _a_station_holds_no_unridden_lane(d: Drawn) -> None:
    lowest, middle, highest = (d.off("bam", m) for m in d.order("bam"))
    assert (middle - lowest, highest - middle) == (d.step, d.step)


def _born_beside_nothing(mp: pytest.MonkeyPatch) -> None:
    mp.setattr(lp._Tracks, "_born_side", lambda self, run, lid, fixed: (0, ()))
    mp.setattr(lp._Tracks, "_arrival_mates", lambda self, joins, side, fixed: (0, ()))


def _the_born_line_takes_the_first_lane_below(d: Drawn) -> None:
    assert d.off("humann3", "multiqc") == d.off("humann3", "humann3") - d.step


def _the_born_line_takes_the_first_lane_above(d: Drawn) -> None:
    mates = (d.off("sec1__exit_right", m) for m in ("l0", "l3"))
    assert d.off("sec1__exit_right", "l1") == max(mates) + d.step


def _a_lane_is_left_for_the_later_line_below(d: Drawn) -> None:
    mate = d.off("feed", "wrap")
    assert d.off("feed", "straight") == mate - 2 * d.step
    assert d.off("feed", "lower") == mate - d.step


@_witness(
    LaneRule.SEAMED_SIDE,
    TOPOLOGIES / "born_line_turns_off_first_perp_entry.mmd",
    records=_decides(LaneRule.SEAMED_SIDE, "m2", "l0"),
    plant=_born_beside_nothing,
    also=(
        Shown(
            TOPOLOGIES / "funcprofiler_upstream.mmd",
            _decides(LaneRule.SEAMED_SIDE, "humann3", "multiqc"),
            _the_born_line_takes_the_first_lane_below,
        ),
        Shown(
            REGRESSIONS / "cohort_reverse_frame_seating.mmd",
            _decides(LaneRule.SEAMED_SIDE, "sec1__exit_right", "l1"),
            _the_born_line_takes_the_first_lane_above,
        ),
        Shown(
            TOPOLOGIES / "terminated_exit_lane_compaction.mmd",
            _each(
                _decides(LaneRule.SEAMED_SIDE, "feed", "lower"),
                _decides(LaneRule.SEAMED_SIDE, "feed", "straight"),
            ),
            _a_lane_is_left_for_the_later_line_below,
        ),
    ),
)
def _a_born_line_lies_beside_on_the_side_it_heads_for(d: Drawn) -> None:
    assert d.off("m2", "l0") == min(d.off("m2", "l1"), d.off("m2", "l2")) - d.step
    for mate in ("l1", "l2"):
        assert frozenset(("l0", mate)) not in d.crossings("dst__entry_left")


def _rails_upside_down(book: Any, key: Any, why: LaneWhy) -> LaneWhy:
    return replace(why, lane=-why.lane) if why.rule is LaneRule.RAIL else why


@_witness(
    LaneRule.RAIL,
    TOPOLOGIES / "rail_horizontal_labels.mmd",
    records=_decides(LaneRule.RAIL, "hub", "b"),
    plant=_rewrite_lanes(_rails_upside_down),
)
def _a_station_lines_up_in_rail_order(d: Drawn) -> None:
    a_on_top = d.graph.stations["x"].y < d.graph.stations["y"].y
    assert (d.off("hub", "a") < d.off("hub", "b")) == a_on_top


def _junction_a_lane_over(book: Any, key: Any, why: LaneWhy) -> LaneWhy:
    if why.rule is LaneRule.JUNCTION:
        return replace(why, lane=why.lane + 1)
    return why


@_witness(
    LaneRule.JUNCTION,
    FIXTURES / "ambiguous_exit_continuation.mmd",
    records=_decides(LaneRule.JUNCTION, "__junction_s1__exit_right", "a"),
    plant=_rewrite_lanes(_junction_a_lane_over),
)
def _a_junction_holds_its_source_lane(d: Drawn) -> None:
    for line in ("a", "b"):
        assert d.off("__junction_s1__exit_right", line) == d.off("s1__exit_right", line)


# ---- order rules


def _priority_first(
    iterable: Iterable[Any],
    *,
    key: Callable[[Any], Any] | None = None,
    reverse: bool = False,
) -> list[Any]:
    """``sorted``, taking an entry sort key's priority field before the rest."""

    def reordered(item: Any) -> Any:
        assert key is not None
        match key(item):
            case ((int() as rank, tuple() as refined, int() as priority), str() as lid):
                return ((priority, rank, refined), lid)
            case value:
                return value

    return builtins.sorted(
        iterable, key=None if key is None else reordered, reverse=reverse
    )


@_witness(
    po.OrderRule.SORT_KEY,
    REGRESSIONS / "approach_order_junction_gap.mmd",
    records=_orders(po.OrderRule.SORT_KEY, "sec3__entry_left"),
    plant=lambda mp: mp.setattr(po, "sorted", _priority_first, raising=False),
)
def _the_sources_decide_before_line_priority(d: Drawn) -> None:
    declared = list(d.graph.lines)
    assert declared.index("l0") < declared.index("l2")
    l2_above = (
        d.graph.stations["sec1__exit_right"].y < d.graph.stations["sec2__exit_right"].y
    )
    assert (d.off("sec3__entry_left", "l2") < d.off("sec3__entry_left", "l0")) == (
        l2_above
    )


@_witness(
    po.OrderRule.LATERAL,
    TOPOLOGIES / "wide_fan_in.mmd",
    records=_pairs(po.OrderRule.LATERAL, "sink__entry_left", "beta", "gamma"),
    plant=_swap(
        po,
        "_tolerance_ranks",
        lambda ranks: lambda values: {k: -v for k, v in ranks(values).items()},
    ),
)
def _lines_cross_an_edge_in_their_sources_order(d: Drawn) -> None:
    beta_above = (
        d.graph.stations["src_b__exit_right"].y
        < d.graph.stations["src_c__exit_right"].y
    )
    assert (
        d.off("sink__entry_left", "beta") < d.off("sink__entry_left", "gamma")
    ) == beta_above


def _placed_the_other_way(mp: pytest.MonkeyPatch) -> None:
    def negated(value: float, ndigits: int | None = None) -> float:
        rounded = builtins.round(value, ndigits)
        return -rounded if ndigits == 1 else rounded

    mp.setattr(po, "round", negated, raising=False)


@_witness(
    po.OrderRule.PLACED,
    REGRESSIONS / "outward_loop_bottom_left_entry.mmd",
    records=_pairs(po.OrderRule.PLACED, "b__entry_left", "m3", "m0"),
    plant=_placed_the_other_way,
)
def _level_sources_order_by_where_they_are_placed(d: Drawn) -> None:
    m3_above = d.graph.stations["d__exit_left"].y < d.graph.stations["a__exit_bottom"].y
    assert (d.off("b__entry_left", "m3") < d.off("b__entry_left", "m0")) == m3_above


@_witness(
    po.OrderRule.JOINS,
    TOPOLOGIES / "junction_fanout_convergence.mmd",
    records=_pairs(po.OrderRule.JOINS, "joint__entry_left", "b", "a"),
    plant=_swap(
        po.PortOrderBuilder,
        "joining_side",
        lambda side: lambda self, *args: -side(self, *args),
    ),
)
def _the_later_joiner_nests_inside(d: Drawn) -> None:
    b_joins_later = (
        d.graph.stations["stepB__exit_right"].x
        > d.graph.stations["stepA__exit_right"].x
    )
    assert (
        d.off("joint__entry_left", "b") < d.off("joint__entry_left", "a")
    ) == b_joins_later


@_witness(
    po.OrderRule.BUNDLE,
    REGRESSIONS / "departure_order_fork_port_stop.mmd",
    records=_pairs(po.OrderRule.BUNDLE, "sec2__entry_left", "l0", "l3"),
    plant=_gut(
        po.PortOrderBuilder,
        "_keep_feeding_bundles",
        lambda self, lines, sources, ordered: (ordered, []),
    ),
    kill_by="guard",
    guard=(
        r"bundle '__junction_sec0__exit_right'->'sec2__entry_left'.*"
        r"line 'l0' on RIGHT of line 'l3'"
    ),
    note=(
        "An entry order against its feeding bundle's flips that bundle at the "
        "seam, which the bundle guard refuses."
    ),
)
def _an_entry_keeps_its_feeding_bundle_order(d: Drawn) -> None:
    assert (d.off("sec2__entry_left", "l0") < d.off("sec2__entry_left", "l3")) == (
        d.off("sec0__exit_right", "l0") < d.off("sec0__exit_right", "l3")
    )


@_witness(
    po.OrderRule.PARTING,
    TOPOLOGIES / "bypass_fan_in_outer_slot.mmd",
    records=_pairs(po.OrderRule.PARTING, "integrate__entry_left", "atac", "qc"),
    plant=_gut(
        po.PortOrderBuilder,
        "_depart",
        lambda self, entry_id, ordered, *a: (ordered, frozenset()),
    ),
)
def _a_parting_line_lies_outermost_on_its_side(d: Drawn) -> None:
    assert d.graph.stations["report"].y > d.graph.stations["integrate__entry_left"].y
    assert d.order("integrate__entry_left")[-1] == "qc"


def _exit_read_the_wrong_way(order: Callable[..., Any]) -> Callable[..., Any]:
    def backwards(self: Any, port_id: str) -> Any:
        held = order(self, port_id)
        return None if held is None else (held[0][::-1], held[1][::-1])

    return backwards


@_witness(
    po.OrderRule.EXIT_LANES,
    TOPOLOGIES / "bt_exit_top_above_2line.mmd",
    records=_orders(po.OrderRule.EXIT_LANES, "work__exit_top"),
    plant=_swap(lp._Tracks, "exit_order", _exit_read_the_wrong_way),
)
def _an_exit_order_is_its_drawn_lanes(d: Drawn) -> None:
    assert list(d.port_lines("work__exit_top")) == d.order("work__exit_top")
    assert d.order("dst_sec__entry_bottom") == d.order("work__exit_top")


def _no_seam_lanes(init: Callable[..., None]) -> Callable[..., None]:
    def unseamed(
        self: Any, graph: Any, exit_order: Any, seam_order: Callable[..., Any]
    ) -> None:
        def discard(entry_id: str, order: Any) -> None:
            seam_order(entry_id, order)

        init(self, graph, exit_order, discard)

    return unseamed


@_witness(
    po.OrderRule.SEAM_LANES,
    TOPOLOGIES / "return_trunk_over_member_run.mmd",
    records=_orders(po.OrderRule.SEAM_LANES, "export__entry_left"),
    plant=_swap(po.PortOrderBuilder, "__init__", _no_seam_lanes),
)
def _a_seamed_entry_order_is_its_drawn_lanes(d: Drawn) -> None:
    assert list(d.port_lines("export__entry_left")) == d.order("export__entry_left")


UNWITNESSED: list[Unwitnessed] = [
    Unwitnessed(
        LaneRule.LOOP_LED_ORDER,
        "NO_WITNESS_YET",
        "The only loop maps found to feed a perpendicular exit two shared lines "
        "also draw other defects.",
        "#2320",
    ),
    Unwitnessed(
        LaneRule.MERGE_CYCLE_CROSSING,
        "NO_WITNESS_YET",
        "Only the bundles entering a later part can cycle, and the hand-built "
        "sections that record it draw two edges of one line along each other.",
        "#2320",
    ),
    Unwitnessed(
        LaneRule.PERPENDICULAR_OWN,
        "NO_WITNESS_YET",
        "No committed map records it: it draws a perpendicular port that no one "
        "column sets and whose order is undecided.",
        "7go-4",
    ),
    Unwitnessed(
        po.OrderRule.UPSTREAM_RANK,
        "NO_WITNESS_YET",
        "Needs two unbundled exit ports, of one grid cell or level in one band, "
        "feeding one entry.",
        "7go-4",
    ),
    Unwitnessed(
        po.OrderRule.PRIORITY,
        "NO_WITNESS_YET",
        "No committed map records it, though an API-built graph does: a parsed "
        "map needs two unbundled exit ports, of one grid cell or level in one "
        "band, feeding one entry.",
        "7go-4",
    ),
    Unwitnessed(
        po.OrderRule.LINE_ID,
        "NO_WITNESS_YET",
        "It names two lines on one lane of an exit's order; nothing shows that "
        "two lines can or cannot share one.",
        "7go-4",
    ),
    Unwitnessed(
        po.OrderRule.CYCLE,
        "NO_WITNESS_YET",
        "A map whose two feeders oppose one another at an entry aborts on an "
        "avoidable crossing; the lines are to be reordered where they start "
        "(#1792, 7go-4).",
        "#1792",
    ),
    Unwitnessed(
        po.OrderRule.UNDECIDED,
        "FAIL_CLOSED",
        "A port whose order lacks an input; a laid-out map supplies every input.",
        "7go-4",
    ),
]
