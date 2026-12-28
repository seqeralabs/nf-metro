"""The lane plan record: sealed once per layout, total, deterministic, unread.

:mod:`nf_metro.layout.lane_plan` decides every port's line order, every same-
band entry approach, the far-side approaches and every in-section lane once per
layout, at the close of stage 6.12. These tests hold the record's contract: one
record per layout, read only after it is decided and replayed for the rest of
it; total
on every curated map; independent of the hash seed; pinned per curated map;
read only by its named consumers; a rotated or reflected placement plans the
rotated or reflected record; no seam changes a bundle's order, outside the
listed seams where a straight-seam entry reverses one, or steps a line that
crosses it straight; the planner's seam lanes are the track plan's, outside a
listed entry; and a line born on an exit's level run leaves the exit on its
consumers' side, or, heading with its bundle for one entry, on the side it
turns off that entry to.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import os
import subprocess
import sys
import warnings
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import lru_cache
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import PROBE_LAYOUT_ABORTS
from corpus_sweep import corpus_check, per_map_cache
from lane_witnesses import READING_RULES, read_cycles, witness_failures
from test_u_turn_corridors import PARTNERED

import nf_metro.layout.lane_plan as lane_plan_module
import nf_metro.layout.port_order_plan as port_order_plan_module
import nf_metro.layout.window_plan as window_plan_module
from nf_metro.api import render_string
from nf_metro.errors import PlanMisuseError
from nf_metro.layout import engine as engine_module
from nf_metro.layout import fan_ordering
from nf_metro.layout.constants import (
    SAME_COORD_TOLERANCE,
    SAME_Y_TOLERANCE,
    graph_offset_step,
)
from nf_metro.layout.geometry import (
    packed_section_visual_rank,
    perpendicular_port_sides,
)
from nf_metro.layout.lane_plan import LANE_PLAN_STAGE, LanePlan
from nf_metro.layout.lane_rules import LaneRule, LaneWhy
from nf_metro.layout.port_order_plan import (
    Approach,
    ApproachKind,
    OrderRule,
    PairWhy,
    SideRule,
    _lateral,
    port_travel,
)
from nf_metro.layout.route_topology import fanout_junction_ids
from nf_metro.layout.routing import inter_section_handlers as handlers_module
from nf_metro.layout.routing import offsets as offsets_module
from nf_metro.layout.routing.common import (
    EXIT_SIDE_DIRECTION,
    Direction,
    resolve_section_colrow,
    right_normal_axis_sign,
)
from nf_metro.layout.routing.context import _section_lane_frame
from nf_metro.layout.routing.offsets import (
    compute_station_offsets,
)
from nf_metro.layout.routing.orientation import (
    direction_vector,
    lateral_axis,
)
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import Edge, MetroGraph, PortSide, is_bypass_v

ROOT = Path(__file__).resolve().parents[1]
TOPOLOGIES = ROOT / "examples" / "topologies"
FIXTURES = ROOT / "tests" / "fixtures"

CURATED = sorted(
    p
    for p in [*(ROOT / "examples").rglob("*.mmd"), *FIXTURES.rglob("*.mmd")]
    if "invalid" not in p.parts
)

# Fixtures whose laid-out placement the rotation tests turn exactly; together
# they exercise every record rule (see the ``test_rotation_fixtures_cover_*``
# tests).
ROTATION_FIXTURES = [
    TOPOLOGIES / "bottom_entry_two_feeders_own_lanes.mmd",
    TOPOLOGIES / "bt_infer_ports.mmd",
    TOPOLOGIES / "disconnected_components_fold.mmd",
    TOPOLOGIES / "entry_cohort_interleaved_fixed_lane.mmd",
    TOPOLOGIES / "junction_entry_lane_step.mmd",
    TOPOLOGIES / "born_line_turns_off_first_perp_entry.mmd",
    TOPOLOGIES / "born_line_level_past_departing_bundle.mmd",
    TOPOLOGIES / "lr_perp_top_exit_perp_entry_diverging.mmd",
    TOPOLOGIES / "right_entry_wrap_bundle.mmd",
    TOPOLOGIES / "tb_right_entry_stack.mmd",
    FIXTURES / "regressions" / "stacked_collector_fanin.mmd",
    TOPOLOGIES / "wide_fan_out.mmd",
    ROOT / "examples" / "live" / "pipeline.mmd",
    TOPOLOGIES / "bypass_fan_in_outer_slot.mmd",
    TOPOLOGIES / "merge_right_entry.mmd",
    ROOT / "tests" / "data" / "canvas_placement" / "f8401577.mmd",
    FIXTURES / "regressions" / "departure_order_carry_replay.mmd",
    TOPOLOGIES / "terminated_exit_lane_compaction.mmd",
    FIXTURES / "regressions" / "departure_order_level_exit_feeder.mmd",
    FIXTURES / "regressions" / "entry_slot_overlay_from_exit_forward.mmd",
    FIXTURES / "curve_invariant_repros" / "trunk_lane_taken_by_turning_line.mmd",
    FIXTURES / "curve_invariant_repros" / "backward_right_entry_lane_handover.mmd",
    FIXTURES / "regressions" / "approach_order_multi_line_feeder.mmd",
    FIXTURES / "regressions" / "approach_order_carry_sandwich.mmd",
    ROOT / "tests" / "data" / "canvas_placement" / "f8401678.mmd",
    TOPOLOGIES / "peeloff_extra_line_consumer.mmd",
    FIXTURES / "regressions" / "born_exit_tied_heads_fan_order.mmd",
]


@dataclass
class _Run:
    graph: MetroGraph | None
    plans: list[LanePlan] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    planner: lane_plan_module._Tracks | None = None
    """The planner behind the last record built."""
    error: Abort | None = None
    """Why the map did not lay out, when it did not."""
    corridor_stages: list[tuple[bool, bool]] = field(default_factory=list)
    """Per corridor stage: whether it found the paths undecided, and whether
    it left the sealed lane record, object and digest alike, as it found it."""


@contextmanager
def _keeping_planners(
    keep: Callable[[lane_plan_module._Tracks], None],
) -> Iterator[None]:
    """Hand *keep* every planner a lane plan build makes: the builder state
    behind each record."""
    real = lane_plan_module._Tracks

    class Kept(real):  # type: ignore[valid-type, misc]
        def __init__(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            super().__init__(*args, **kwargs)
            keep(self)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(lane_plan_module, "_Tracks", Kept)
        yield


@contextmanager
def _recording_builds(run: _Run) -> Iterator[None]:
    real = lane_plan_module.build_lane_plan

    def spy(graph: MetroGraph) -> LanePlan:
        try:
            plan = real(graph)
        except Exception as exc:
            run.failures.append(f"{type(exc).__name__}: {exc}")
            raise
        run.plans.append(plan)
        return plan

    def keep(planner: lane_plan_module._Tracks) -> None:
        run.planner = planner

    real_decide = handlers_module.decide_corridor_paths

    def sealed(graph: MetroGraph) -> tuple[int, str | None]:
        plan = graph._lane_plan
        if plan is None:
            return id(None), None
        payload = json.dumps(_record_payload(plan), separators=(",", ":"))
        return id(plan), hashlib.sha256(payload.encode()).hexdigest()

    def decide(graph: MetroGraph) -> None:
        undecided = graph._corridor_plan is None
        before = sealed(graph)
        real_decide(graph)
        run.corridor_stages.append((undecided, sealed(graph) == before))

    with pytest.MonkeyPatch.context() as mp, _keeping_planners(keep):
        mp.setattr(lane_plan_module, "build_lane_plan", spy)
        mp.setattr(handlers_module, "decide_corridor_paths", decide)
        yield


Abort = tuple[type[BaseException], str]
"""An abort as an abort list names it: its exception type and the start of
its message's first line."""


def _abort(exc: BaseException) -> Abort:
    return type(exc), (str(exc).splitlines() or [""])[0]


@per_map_cache(copy_result=False)
def _laid_out(path: Path) -> _Run:
    """:func:`_lay_out` of *path*, shared by every reader of the map."""
    return _lay_out(path)


def _lay_out(path: Path) -> _Run:
    """Lay *path* out, keeping every record built; ``graph`` is ``None`` and
    ``error`` names why when the map does not parse or its layout aborts."""
    run = _Run(None)
    with warnings.catch_warnings(), _recording_builds(run):
        warnings.simplefilter("ignore")
        try:
            graph = parse_metro_mermaid(path.read_text())
        except Exception as exc:
            run.error = _abort(exc)
            return run
        graph.source_dir = str(path.parent)
        try:
            engine_module.compute_layout(graph)
        except Exception as exc:
            run.error = _abort(exc)
            return run
    run.graph = graph
    return run


def _plan(graph: MetroGraph) -> LanePlan:
    return lane_plan_module.build_lane_plan(graph)


def _planned(graph: MetroGraph) -> tuple[LanePlan, lane_plan_module._Tracks]:
    """*graph*'s lane plan and the planner that decided it."""
    planners: list[lane_plan_module._Tracks] = []
    with _keeping_planners(planners.append):
        plan = _plan(graph)
    return plan, planners[-1]


def _perpendicular_seams(
    planner: lane_plan_module._Tracks, plan: LanePlan
) -> dict[str, Mapping[str, int]]:
    """Each perpendicular port the plan carries straight across its seam: its
    offsets are the ones the seam asks for."""
    return {
        port_id: offsets
        for port_id, seamed in planner.perpendicular_seams().items()
        if plan.tracks.perpendicular.get(port_id)
        == (offsets := {lid: s.lane for lid, s in seamed.items()})
    }


def recorded_seam_pins(plan: LanePlan | None) -> dict[tuple[str, str], str]:
    """Each ``(entry, line)`` a straight seam pins in *plan*, with the exit
    across the seam: the seam pin set its lane, agreed with the rule that
    did, or was dropped for it."""
    if plan is None:
        return {}
    return {
        (node, lid): decision.read[0]
        for (node, lid), why in plan.tracks.why.items()
        for decision in why.decisions()
        if decision.rule is LaneRule.SEAM_PIN and decision.read[1] == node
    }


def _no_exits(_port_id: str) -> None:
    return None


def _no_seams(_port_id: str, _order: tuple[str, ...] | None) -> None:
    return None


# ---- totality, lifetime and determinism


def _every_sealed_record_is_total(path: Path) -> None:
    run = _laid_out(path)

    assert run.failures == []
    if run.graph is None:
        return
    plan = run.graph._lane_plan
    if plan is None:
        assert not run.plans
        return
    graph = run.graph
    planner = run.planner
    assert plan is run.plans[-1] and planner is not None
    assert set(plan.port_orders.orders) == set(graph.ports)
    assert set(planner.travels) == set(graph.ports) == set(planner.senses)
    for order in plan.port_orders:
        if order.decided:
            assert order.lines is not None
            assert sorted(order.lines) == graph.station_lines(order.port_id)
        else:
            assert order.missing
    for (entry_id, source_id), approach in plan.port_orders.approaches.items():
        assert graph.ports[entry_id].is_entry
        assert (approach.kind is ApproachKind.LEVEL) == (approach.side == 0)
        assert (approach.rule is SideRule.LEVEL) == (approach.side == 0)
        assert source_id in {
            node
            for lid in graph.station_lines(entry_id)
            for node, _via in port_order_plan_module.PortOrderBuilder(
                graph, _no_exits, _no_seams
            ).upstream_sources(entry_id, lid)
        }
    for port_id, turns in planner.turns.items():
        assert graph.ports[port_id].is_entry
        assert {lid for turn in turns for lid in turn.lines} <= set(
            graph.station_lines(port_id)
        )
    in_sections = {
        (node, lid)
        for node, station in graph.stations.items()
        if station.section_id in graph.sections
        for lid in graph.station_lines(node)
    }
    fed_junctions = {
        (junction, edge.line_id)
        for junction in graph.junction_ids
        for edge in graph.edges_to(junction)
        if (edge.source, edge.line_id) in in_sections
    }
    perpendicular = {
        (node, lid)
        for node, lid in in_sections
        if node in graph.ports and _perpendicular(graph, node)
    }
    assert set(plan.tracks.lanes) == (in_sections - perpendicular) | fed_junctions
    assert {
        (port_id, lid)
        for port_id, offsets in plan.tracks.perpendicular.items()
        for lid in offsets
    } == perpendicular
    for port_id, offsets in plan.tracks.perpendicular.items():
        assert len(set(offsets.values())) == len(offsets)
    for entry_id, lanes in planner.seam_lanes.items():
        assert not _perpendicular(graph, entry_id) and graph.ports[entry_id].is_entry
        assert sorted(lanes) == graph.station_lines(entry_id)
        assert len(set(lanes.values())) == len(lanes)
    for (entry_id, lid), exit_id in recorded_seam_pins(plan).items():
        assert lid in planner.seam_lanes[entry_id]
        assert lid in graph.station_lines(exit_id)
        assert not graph.ports[exit_id].is_entry
    for port_id in _perpendicular_seams(planner, plan):
        assert _perpendicular(graph, port_id)


def _perpendicular(graph: MetroGraph, port_id: str) -> bool:
    port = graph.ports[port_id]
    return port.side in perpendicular_port_sides(graph.section_for_port(port).direction)


def _level_edges(
    graph: MetroGraph, section_id: str
) -> list[tuple[Edge, float, float, float]]:
    """In-section edges whose ends share the lane coordinate, each with its
    flow span and lane coordinate."""
    frame = _section_lane_frame(graph, graph.sections[section_id])
    out = []
    for edge in graph.edges:
        a, b = graph.stations[edge.source], graph.stations[edge.target]
        if a.section_id != section_id or b.section_id != section_id:
            continue
        lateral = frame.secondary.get(a)
        if abs(frame.secondary.get(b) - lateral) > SAME_Y_TOLERANCE:
            continue
        lo, hi = sorted((frame.primary.get(a), frame.primary.get(b)))
        out.append((edge, lo, hi, lateral))
    return out


def _no_two_coexisting_lines_share_a_lane(path: Path) -> None:
    """Two lines running side by side along one level stretch of a section
    hold different lanes there."""
    graph = _laid_out(path).graph
    if graph is None or graph._lane_plan is None:
        return
    lanes = graph._lane_plan.tracks.lanes
    clashes = []
    for section_id in graph.sections:
        edges = _level_edges(graph, section_id)
        for i, (e, lo, hi, lateral) in enumerate(edges):
            for f, f_lo, f_hi, f_lateral in edges[i + 1 :]:
                if (
                    e.line_id == f.line_id
                    or abs(lateral - f_lateral) > SAME_Y_TOLERANCE
                    or min(hi, f_hi) - max(lo, f_lo) <= SAME_Y_TOLERANCE
                ):
                    continue
                for node_e, node_f in ((e.source, f.source), (e.target, f.target)):
                    if (node_e, e.line_id) not in lanes or (
                        node_f,
                        f.line_id,
                    ) not in lanes:
                        continue
                    if lanes[(node_e, e.line_id)] == lanes[(node_f, f.line_id)]:
                        clashes.append((node_e, e.line_id, node_f, f.line_id))
    assert clashes == []


# ---- seams and born lines


def _reached(graph: MetroGraph, node: str, line_id: str) -> set[str]:
    """The non-junction nodes *line_id* reaches from *node* through junctions."""
    found: set[str] = set()
    seen: set[str] = set()
    frontier = [e.target for e in graph.edges_from(node) if e.line_id == line_id]
    while frontier:
        target = frontier.pop()
        if target in seen:
            continue
        seen.add(target)
        if target in graph.junction_ids:
            frontier.extend(
                e.target for e in graph.edges_from(target) if e.line_id == line_id
            )
        else:
            found.add(target)
    return found


def _seam_bundles(graph: MetroGraph) -> dict[tuple[str, str], list[str]]:
    """Per (exit, entry) seam, the lines crossing it."""
    bundles: dict[tuple[str, str], list[str]] = {}
    for exit_id in sorted(graph.ports):
        if graph.ports[exit_id].is_entry:
            continue
        for lid in graph.station_lines(exit_id):
            for node in sorted(_reached(graph, exit_id, lid)):
                if node in graph.ports and graph.ports[node].is_entry:
                    bundles.setdefault((exit_id, node), []).append(lid)
    return bundles


def _reordered_bundles(
    graph: MetroGraph,
) -> dict[tuple[str, str], tuple[list[str], list[str]]]:
    """Per (exit, entry) seam whose bundle the entry orders otherwise than
    the exit: the bundle's lines in the exit's order, then the entry's."""
    assert graph._lane_plan is not None
    orders = graph._lane_plan.port_orders.orders
    out = {}
    for (exit_id, entry_id), carried in _seam_bundles(graph).items():
        left, right = orders[exit_id].lines, orders[entry_id].lines
        if len(carried) < 2 or left is None or right is None:
            continue
        leaving = [lid for lid in left if lid in carried]
        arriving = [lid for lid in right if lid in carried]
        if leaving != arriving:
            out[(exit_id, entry_id)] = (leaving, arriving)
    return out


def _recorded_conflicts(graph: MetroGraph) -> dict[str, set[str]]:
    """Per entry, the lines its feeding bundles order oppositely, as the
    record states them."""
    plan = graph._lane_plan
    assert plan is not None
    out: dict[str, set[str]] = {}
    for forced in plan.tracks.forced:
        if forced.port is not None and forced.across is None:
            out.setdefault(forced.port, set()).update(forced.lines)
    return out


def _no_seam_changes_a_bundle_order(path: Path) -> None:
    """Every line an exit carries into an entry crosses that seam in the
    order it leaves the exit: travel-frame orders keep each line's side
    through every turn, so the entry's order of a bundle is its exit's,
    except between lines another bundle into the entry orders oppositely,
    which the record states as a forced crossing at the entry."""
    graph = _laid_out(path).graph
    if graph is None or graph._lane_plan is None:
        return
    conflicts = _recorded_conflicts(graph)
    changed = []
    for (exit_id, entry_id), (leaving, arriving) in _reordered_bundles(graph).items():
        swapped = {lid for lid, other in zip(leaving, arriving) if lid != other}
        if not swapped <= conflicts.get(entry_id, set()):
            changed.append((exit_id, entry_id))
    assert changed == []


@pytest.mark.parametrize(
    ("rel", "entry_id"),
    [
        ("tests/fixtures/hash_seed_determinism/seed_15.mmd", "s10__entry_right"),
        (
            "tests/fixtures/regressions/approach_order_carry_sandwich.mmd",
            "sec3__entry_left",
        ),
    ],
    ids=str,
)
def test_opposite_bundles_into_an_entry_are_a_forced_crossing(
    rel: str, entry_id: str
) -> None:
    """Two bundles into one entry carrying the same lines in opposite orders
    cross whatever the entry's order: the record names the entry and the
    lines."""
    graph = _laid_out(ROOT / rel).graph
    assert graph is not None and graph._lane_plan is not None
    orders = graph._lane_plan.port_orders.orders
    feeding = [
        [lid for lid in orders[exit_id].lines or () if lid in carried]
        for (exit_id, entry), carried in _seam_bundles(graph).items()
        if entry == entry_id
    ]
    stated = _recorded_conflicts(graph)[entry_id]
    assert any(
        [lid for lid in a if lid in stated] == [lid for lid in b if lid in stated][::-1]
        for i, a in enumerate(feeding)
        for b in feeding[i + 1 :]
    )


def _pinned(**pins: int) -> lane_plan_module._Book[str]:
    book: lane_plan_module._Book[str] = lane_plan_module._Book()
    for lid, lane in pins.items():
        book.put(lid, LaneWhy(LaneRule.SEAM_PIN, ("x", "e"), lane))
    return book


def test_a_free_line_between_adjacent_pins_keeps_its_bundle() -> None:
    """A free line ordered between two pins with no lane free between them
    passes the pin it shares no bundle with, and names the pin it would have
    passed."""
    fill = lane_plan_module._fill_round_pins
    below = fill(["a", "f", "b"], _pinned(a=0, b=1), [["f", "b"]])
    assert below == {"a": 0, "b": 1, "f": -1}
    assert below.why("f") == LaneWhy(LaneRule.SEAM_FILL, ("a", "b"), -1)
    assert below.why("b").rule is LaneRule.SEAM_PIN
    past = fill(["a", "f", "b"], _pinned(a=0, b=1), [["a", "f"]])
    assert past == {"a": 0, "b": 1, "f": 2}
    assert past.why("f") == LaneWhy(LaneRule.SEAM_FILL, ("a",), 2)
    between = fill(["a", "c", "f", "b"], _pinned(a=0, c=2, b=3), [["a", "f", "b"]])
    assert between == {"a": 0, "c": 2, "b": 3, "f": 1}
    assert between.why("f") == LaneWhy(LaneRule.SEAM_FILL, ("c", "b"), 1)
    assert fill(["a", "f", "b"], _pinned(a=0, b=1), [["a", "f"], ["f", "b"]]) == {
        "a": 0,
        "b": 1,
        "f": 2,
    }
    first = fill(["f", "g", "a"], _pinned(a=0))
    assert first.why("f") == LaneWhy(LaneRule.SEAM_FILL, ("a",), -2)
    assert first.why("g") == LaneWhy(LaneRule.SEAM_FILL, ("a",), -1)


def test_an_undecided_seam_entry_fills_in_declaration_order() -> None:
    """A seam-pinned entry whose order is undecided fills its lines round
    the pins in their declaration order, not their ids'."""
    graph = _laid_out(
        FIXTURES / "regressions" / "approach_order_multi_line_feeder.mmd"
    ).graph
    assert graph is not None and graph._lane_plan is not None
    entry_id = "z2__entry_left"
    tracks = lane_plan_module._Tracks(graph, lane_plan_module._Frames(graph))
    for section_id in sorted(graph.sections):
        tracks.section(section_id)
    filled: list[list[str]] = []
    real = lane_plan_module._fill_round_pins

    def spy(order, pins, bundles=()):  # type: ignore[no-untyped-def]
        filled.append(list(order))
        return real(order, pins, bundles)

    declared = ["m2", "m1", "m0"]
    tracks.builder.priority = {lid: i for i, lid in enumerate(declared)}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(lane_plan_module, "_fill_round_pins", spy)
        tracks.seam_order(entry_id, None)
    ascending = declared if tracks.senses[entry_id] > 0 else declared[::-1]
    assert filled == [ascending]


def _planned_lateral(
    graph: MetroGraph, plan: LanePlan, port_id: str, line_id: str
) -> float:
    """*line_id*'s planned coordinate across its port's section lanes."""
    frame = _section_lane_frame(graph, graph.section_for_port(graph.ports[port_id]))
    lane = plan.tracks.lanes[(port_id, line_id)]
    return frame.secondary.get(graph.stations[port_id]) + (
        frame.secondary_sign * lane * graph_offset_step(graph)
    )


def _boxes_between(graph: MetroGraph, exit_id: str, entry_id: str) -> bool:
    """Whether a section box stands across the straight run between two ports."""
    a, b = graph.stations[exit_id], graph.stations[entry_id]
    horizontal = abs(a.y - b.y) <= SAME_Y_TOLERANCE
    lo, hi = sorted((a.x, b.x) if horizontal else (a.y, b.y))
    across = a.y if horizontal else a.x
    for section in graph.sections.values():
        if section.bbox_w <= 0 or section.bbox_h <= 0:
            continue
        s0, s1 = (
            (section.bbox_x, section.bbox_x + section.bbox_w)
            if horizontal
            else (section.bbox_y, section.bbox_y + section.bbox_h)
        )
        c0, c1 = (
            (section.bbox_y, section.bbox_y + section.bbox_h)
            if horizontal
            else (section.bbox_x, section.bbox_x + section.bbox_w)
        )
        if c0 < across < c1 and min(s1, hi) - max(s0, lo) > SAME_Y_TOLERANCE:
            return True
    return False


def _straight_seams(graph: MetroGraph) -> list[tuple[str, str, str]]:
    """``(exit, entry, line)`` for every line joining two facing flow-side
    ports on one lane coordinate, through junctions only, past no section."""
    out: list[tuple[str, str, str]] = []
    for (exit_id, entry_id), lines in sorted(_seam_bundles(graph).items()):
        if _perpendicular(graph, exit_id) or _perpendicular(graph, entry_id):
            continue
        exit_port, entry_port = graph.ports[exit_id], graph.ports[entry_id]
        if EXIT_SIDE_DIRECTION[exit_port.side] is not port_travel(entry_port):
            continue
        a, b = graph.stations[exit_id], graph.stations[entry_id]
        frame = _section_lane_frame(graph, graph.section_for_port(entry_port))
        if abs(frame.secondary.get(a) - frame.secondary.get(b)) > SAME_Y_TOLERANCE:
            continue
        if _boxes_between(graph, exit_id, entry_id):
            continue
        out.extend((exit_id, entry_id, lid) for lid in lines)
    return out


def _a_straight_seam_keeps_its_lines_level(path: Path) -> None:
    """A line crossing a straight seam leaves its exit and reaches the entry
    on one coordinate, unless the exit's lane falls between the entry's lanes
    or another exit also feeds the line straight in: no out-and-back step."""
    graph = _laid_out(path).graph
    if graph is None or graph._lane_plan is None:
        return
    plan = graph._lane_plan
    step = graph_offset_step(graph)
    seams = _straight_seams(graph)
    sources: dict[tuple[str, str], set[str]] = {}
    for exit_id, entry_id, lid in seams:
        sources.setdefault((entry_id, lid), set()).add(exit_id)
    stepped = []
    for exit_id, entry_id, lid in seams:
        here = _planned_lateral(graph, plan, exit_id, lid)
        there = _planned_lateral(graph, plan, entry_id, lid)
        on_grid = (here - there) / step
        if abs(on_grid - round(on_grid)) > 0.05 or len(sources[(entry_id, lid)]) > 1:
            continue
        if abs(here - there) > SAME_Y_TOLERANCE:
            stepped.append((exit_id, entry_id, lid))
    assert stepped == []


def test_a_seam_line_riding_only_the_entry_port_keeps_its_lane() -> None:
    """``l2`` crosses the straight seam into sec2 and leaves its entry port
    straight down to ``s2n2``: no station of the entry's run holds it, so the
    run closing up its stations' lanes leaves it on its exit lane."""
    path = ROOT / "tests/fixtures/regressions/perp_entry_column_merge_feeder.mmd"
    graph = _laid_out(path).graph
    assert graph is not None and graph._lane_plan is not None
    lanes = graph._lane_plan.tracks.lanes
    assert lanes[("sec2__entry_left", "l2")] == lanes[("sec1__exit_right", "l2")]


def test_a_later_part_keeps_the_lanes_its_lines_carry_level_into_it() -> None:
    """In sec1 ``l1`` turns off at ``s1n0``; ``l0`` and ``l2`` carry on level
    down the run, so its later part keeps their lanes rather than closing up
    the lane ``l1`` leaves: no step mid-straight, and the map renders."""
    path = ROOT / "tests/fixtures/regressions/departure_order_fork_port_stop.mmd"
    graph = _laid_out(path).graph
    assert graph is not None and graph._lane_plan is not None
    lanes = graph._lane_plan.tracks.lanes
    for lid in ("l0", "l2"):
        assert lanes[("s1n2", lid)] == lanes[("s1n0", lid)], lid
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert render_string(path.read_text(), source_dir=str(path.parent))


def _seam_lane_disagreements(run: _Run) -> list[str]:
    """Entries whose seam lanes are not their track lanes, or whose seam
    order is not read from their track lanes."""
    assert run.graph is not None and run.planner is not None
    plan = run.graph._lane_plan
    assert plan is not None
    out = []
    for entry_id, lanes in sorted(run.planner.seam_lanes.items()):
        tracked = {lid: plan.tracks.lanes[(entry_id, lid)] for lid in lanes}
        by_lane = sorted(lanes, key=lambda lid: (tracked[lid], lid))
        if run.planner.senses[entry_id] < 0:
            by_lane.reverse()
        if tracked != lanes or plan.port_orders.orders[entry_id].lines != tuple(
            by_lane
        ):
            out.append(entry_id)
    return out


# Seam-pinned entries whose seam lanes are not their track lanes.
SEAM_LANE_EXCEPTIONS: frozenset[tuple[str, str]] = frozenset()


def _the_seam_lanes_are_the_track_lanes(path: Path) -> None:
    """Every seam lane the planner fixes at an entry is the track plan's lane
    there, and an entry its seam lanes order reads that order across its
    track lanes."""
    run = _laid_out(path)
    if run.graph is None or run.graph._lane_plan is None:
        return
    disagree = [
        entry_id
        for entry_id in _seam_lane_disagreements(run)
        if (_rel(path), entry_id) not in SEAM_LANE_EXCEPTIONS
    ]
    assert disagree == []


@pytest.mark.parametrize(("rel", "entry_id"), sorted(SEAM_LANE_EXCEPTIONS), ids=str)
def test_seam_lane_exceptions_are_live(rel: str, entry_id: str) -> None:
    run = _laid_out(ROOT / rel)
    assert run.graph is not None and run.graph._lane_plan is not None
    assert run.planner is not None
    plan = run.graph._lane_plan
    seam = run.planner.seam_lanes[entry_id]
    by_seam = sorted(seam, key=lambda lid: (seam[lid], lid))
    if run.planner.senses[entry_id] < 0:
        by_seam.reverse()
    assert entry_id in _seam_lane_disagreements(run)
    assert plan.port_orders.orders[entry_id].lines == tuple(by_seam)
    assert any(plan.tracks.lanes[(entry_id, lid)] != lane for lid, lane in seam.items())


def _cell_lateral(graph: MetroGraph, node: str, ref: str, travel: Direction) -> float:
    def centre(node_id: str) -> tuple[float, float]:
        section = graph.sections[graph.stations[node_id].section_id or ""]
        return (
            section.grid_col + section.grid_col_span / 2,
            section.grid_row + section.grid_row_span / 2,
        )

    return _lateral(centre(node), centre(ref), travel)


def _consumer_sides(
    graph: MetroGraph, plan: LanePlan, exit_id: str, line_id: str
) -> set[float] | None:
    """Where *line_id* heads for past *exit_id*, per consumer, across the
    exit's travel: for an entry on the exit's band (one the record holds an
    approach from the exit to), that approach's lateral read along the
    exit's travel; for any other consumer, its grid cell's lateral, reversed
    for a far-side approach.  ``None`` when an on-band entry is perpendicular
    or travels across the exit's travel, or an off-band consumer's cell is
    level with the exit's."""
    travel = EXIT_SIDE_DIRECTION[graph.ports[exit_id].side]
    tx, ty = direction_vector(travel)
    sides = set()
    for node in _reached(graph, exit_id, line_id):
        section = graph.sections.get(graph.stations[node].section_id or "")
        if section is None or section.grid_col < 0:
            continue
        approach = plan.port_orders.approaches.get((node, exit_id))
        if approach is None:
            lateral = _cell_lateral(graph, node, exit_id, travel)
            if abs(lateral) <= SAME_Y_TOLERANCE:
                return None
            far = (node, exit_id, line_id) in plan.far_sides
            sides.add(-lateral if far else lateral)
            continue
        if _perpendicular(graph, node):
            return None
        if approach.kind is ApproachKind.LEVEL:
            sides.add(0.0)
            continue
        ex, ey = direction_vector(port_travel(graph.ports[node]))
        parallel = ex * tx + ey * ty
        if abs(parallel) < 0.5:
            return None
        sides.add(approach.lateral * parallel)
    return sides


def _level_run(graph: MetroGraph, section_id: str, node: str) -> set[str]:
    """The nodes of *section_id* joined to *node* by level edges."""
    joined: dict[str, set[str]] = {}
    for edge, *_span in _level_edges(graph, section_id):
        joined.setdefault(edge.source, set()).add(edge.target)
        joined.setdefault(edge.target, set()).add(edge.source)
    run, frontier = {node}, [node]
    while frontier:
        for other in joined.get(frontier.pop(), ()):
            if other not in run:
                run.add(other)
                frontier.append(other)
    return run


def _born_on(graph: MetroGraph, run: set[str], line_id: str) -> bool:
    """Whether *line_id* starts in its section at a node of *run*."""
    return any(
        line_id in graph.station_lines(node)
        and not any(
            e.line_id == line_id
            and graph.stations[e.source].section_id == graph.stations[node].section_id
            for e in graph.edges_to(node)
        )
        for node in run
    )


def _a_born_line_leaves_on_its_consumers_side(path: Path) -> None:
    """A line born on an exit's level run, beside lines that entered the
    section, leaves the exit on the side, across its travel, where every one
    of its consumers lies from every one of theirs: off the exit's band by
    grid cell, on it by the side its approach record states.  A run holding
    a seam-pinned entry places its born lines by the seam-pinned run's rule
    instead."""
    graph, planner = _laid_out(path).graph, _laid_out(path).planner
    if graph is None or graph._lane_plan is None:
        return
    assert planner is not None
    plan = graph._lane_plan
    orders = plan.port_orders.orders
    wrong = []
    for section_id, section in sorted(graph.sections.items()):
        if section.grid_col < 0 or section.grid_row < 0:
            continue
        entered = {
            lid
            for port_id in section.entry_ports
            if port_id in graph.ports
            for lid in graph.station_lines(port_id)
        }
        for exit_id in section.exit_ports:
            if exit_id not in graph.ports or _perpendicular(graph, exit_id):
                continue
            lines = orders[exit_id].lines
            run = _level_run(graph, section_id, exit_id)
            if lines is None or any(n in planner.seam_lanes for n in run):
                continue
            sides = {lid: _consumer_sides(graph, plan, exit_id, lid) for lid in lines}
            for born in lines:
                mine = sides[born]
                if born in entered or not mine or not _born_on(graph, run, born):
                    continue
                for kept in lines:
                    theirs = sides[kept]
                    if kept not in entered or not theirs:
                        continue
                    if min(mine) > max(theirs) + SAME_Y_TOLERANCE:
                        right = True
                    elif max(mine) < min(theirs) - SAME_Y_TOLERANCE:
                        right = False
                    else:
                        continue
                    if (lines.index(born) > lines.index(kept)) != right:
                        wrong.append((exit_id, born, kept))
    assert wrong == []


_UNDECIDED = "undecided"


def _turn_off(
    graph: MetroGraph, entry_id: str, line_id: str
) -> tuple[float, int] | str | None:
    """Where *line_id*, walked from *entry_id* one in-section edge at a time,
    first steps off the line through the port along its travel: how far along
    that travel it turns (at the consumer it turns into from a perpendicular
    entry, else at the last node on that line), and to which side (``+1`` the
    traveller's right).  A line ending on that line turns off level, side
    ``0``, at the node it ends at.  ``None`` where it never steps off and
    leaves the section; ``_UNDECIDED`` where it forks first, or turns off a
    perpendicular entry at a consumer level with the port."""
    port = graph.ports[entry_id]
    vx, vy = direction_vector(port_travel(port))
    here = graph.stations[entry_id]
    node, seen = entry_id, set()
    while node not in seen:
        seen.add(node)
        onward = [e.target for e in graph.edges_from(node) if e.line_id == line_id]
        if not onward:
            end = graph.stations[node]
            return (end.x - here.x) * vx + (end.y - here.y) * vy, 0
        targets = {t for t in onward if graph.stations[t].section_id == port.section_id}
        if len(targets) != 1:
            return None if not targets else _UNDECIDED
        last, node = graph.stations[node], targets.pop()
        at = graph.stations[node]
        dx, dy = at.x - here.x, at.y - here.y
        across = dy * vx - dx * vy
        if abs(across) > SAME_Y_TOLERANCE:
            turn = at if _perpendicular(graph, entry_id) else last
            along = (turn.x - here.x) * vx + (turn.y - here.y) * vy
            return along, 1 if across > 0 else -1
        if _perpendicular(graph, entry_id):
            return _UNDECIDED
    return None


def _side_of(mine: tuple[float, int] | None, theirs: tuple[float, int] | None) -> int:
    """The side a line turning off at *mine* lies of one turning off at
    *theirs* so the two do not cross: the side the nearer one turns to, a
    line that runs on (``None``) never being nearer, so two turning to
    opposite sides give *mine*'s own side whichever is nearer; ``0`` where
    the nearer one turns off level (it ends there), neither turns to a side,
    or they turn off level with each other."""
    if mine is None and theirs is None:
        return 0
    if mine is None:
        assert theirs is not None
        return -theirs[1]
    if theirs is None:
        return mine[1]
    (at, side), (their_at, their_side) = mine, theirs
    if abs(at - their_at) <= SAME_COORD_TOLERANCE:
        return 0
    return side if at < their_at else -their_side


def _feeding_nodes(graph: MetroGraph, entry_id: str) -> set[str]:
    """The non-junction nodes feeding *entry_id*, read back through
    junctions."""
    found: set[str] = set()
    seen: set[str] = set()
    frontier = [e.source for e in graph.edges_to(entry_id)]
    while frontier:
        node = frontier.pop()
        if node in seen:
            continue
        seen.add(node)
        if node in graph.junction_ids:
            frontier.extend(e.source for e in graph.edges_to(node))
        else:
            found.add(node)
    return found


def _born_turn_sides(
    graph: MetroGraph, plan: LanePlan
) -> tuple[int, list[tuple[str, str, int]]]:
    """Per born line leaving a flow-side exit beside lines that entered its
    section and no other line, all of them heading for one entry and nothing
    else, the exit alone feeding it: where the entry's turn-offs give it one
    side of every such line, whether the exit's order (read across its
    travel) puts it there.  The count of sides held, and those not."""
    orders = plan.port_orders.orders
    checked, wrong = 0, []
    for section_id, section in sorted(graph.sections.items()):
        entered = {
            lid
            for port_id in section.entry_ports
            if port_id in graph.ports
            for lid in graph.station_lines(port_id)
        }
        for exit_id in sorted(section.exit_ports):
            if exit_id not in graph.ports or _perpendicular(graph, exit_id):
                continue
            lines = orders[exit_id].lines
            if lines is None:
                continue
            kept = [m for m in lines if m in entered]
            run = _level_run(graph, section_id, exit_id)
            for born in lines:
                if (
                    born in entered
                    or not kept
                    or set(lines) != {born, *kept}
                    or not _born_on(graph, run, born)
                ):
                    continue
                ends = {frozenset(_reached(graph, exit_id, m)) for m in (born, *kept)}
                if len(ends) != 1 or len(end := ends.pop()) != 1:
                    continue
                (entry_id,) = end
                if (
                    entry_id not in graph.ports
                    or not graph.ports[entry_id].is_entry
                    or _feeding_nodes(graph, entry_id) != {exit_id}
                ):
                    continue
                found = {m: _turn_off(graph, entry_id, m) for m in (born, *kept)}
                off = {m: v for m, v in found.items() if not isinstance(v, str)}
                if len(off) < len(found):
                    continue
                sides = {_side_of(off[born], off[m]) for m in kept}
                if len(sides) != 1 or 0 in sides:
                    continue
                side = sides.pop()
                checked += 1
                at = lines.index(born)
                places = [lines.index(m) for m in kept]
                if (side > 0 and at < max(places)) or (side < 0 and at > min(places)):
                    wrong.append((exit_id, born, side))
    return checked, wrong


def _a_born_line_takes_the_side_it_turns_off_to(path: Path) -> None:
    """A line born on an exit's level run, leaving it beside lines that
    entered the section for one entry they all reach, leaves the exit on the
    side of them it turns off the entry's travel to, where it turns off
    nearer than they do or they run on, and on the other side where they
    turn off nearer: so it crosses none of them where they part."""
    graph = _laid_out(path).graph
    if graph is None or graph._lane_plan is None:
        return
    assert _born_turn_sides(graph, graph._lane_plan)[1] == []


def _origin(graph: MetroGraph, node: str, line_id: str) -> str:
    seen: set[str] = set()
    while node in graph.junction_ids and node not in seen:
        seen.add(node)
        ups = [e.source for e in graph.edges_to(node) if e.line_id == line_id]
        if len(ups) != 1:
            return node
        node = ups[0]
    return node


def _screen_side(graph: MetroGraph, entry_id: str, side: int) -> str:
    travel = port_travel(graph.ports[entry_id])
    if side == 0:
        return "flat"
    return "below" if side * right_normal_axis_sign(travel) > 0 else "above"


@contextmanager
def _layouts(kinds: list[str], builds: list[int]) -> Iterator[None]:
    """Record each layout's kind and, per record decided, its layout's
    index."""
    real_layout = engine_module._layout_once
    real_build = lane_plan_module.build_lane_plan
    real_sinks = engine_module._line_crossed_file_icon_sinks
    pending_off_track = [False]

    def layout_once(graph: MetroGraph, **kwargs: object) -> None:
        names = {frame.function for frame in inspect.stack()}
        if not kinds:
            kinds.append("first")
        elif "apply_geometric_bypass" in names:
            kinds.append("bypass")
        elif "_apply_label_strike_clearance" in names:
            kinds.append("strike")
        elif pending_off_track[0]:
            kinds.append("off-track")
        else:
            kinds.append("other")
        pending_off_track[0] = False
        real_layout(graph, **kwargs)  # type: ignore[arg-type]

    def sinks(graph: MetroGraph) -> object:
        found = real_sinks(graph)
        pending_off_track[0] = bool(found)
        return found

    def build(graph: MetroGraph) -> LanePlan:
        builds.append(len(kinds) - 1)
        return real_build(graph)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(engine_module, "_layout_once", layout_once)
        mp.setattr(engine_module, "_line_crossed_file_icon_sinks", sinks)
        mp.setattr(lane_plan_module, "build_lane_plan", build)
        yield


@pytest.mark.parametrize(
    ("path", "relayout"),
    [
        (ROOT / "examples" / "inactive_lines.mmd", "bypass"),
        (TOPOLOGIES / "out_of_section_retag_fan.mmd", "off-track"),
        (TOPOLOGIES / "offtrack_output_peel_before_successor.mmd", "strike"),
    ],
    ids=["bypass", "off-track", "strike"],
)
def test_each_layout_seals_one_record(path: Path, relayout: str) -> None:
    kinds: list[str] = []
    builds: list[int] = []
    with warnings.catch_warnings(), _layouts(kinds, builds):
        warnings.simplefilter("ignore")
        graph = parse_metro_mermaid(path.read_text())
        engine_module.compute_layout(graph)

    assert relayout in kinds
    assert len(builds) == len(set(builds)) == len(kinds)
    assert builds == sorted(builds)


def test_a_layout_replays_its_record() -> None:
    graph = _laid_out(ROOT / "examples" / "rnaseq_sections.mmd").graph
    assert graph is not None
    sealed = graph._lane_plan
    builds: list[int] = []
    with _layouts([], builds):
        compute_station_offsets(graph)

    assert builds == []
    assert graph._lane_plan is sealed


def test_every_lane_read_follows_the_decision() -> None:
    """Each lane read takes the decided record: the Stage 6.12 window plan's
    between the decision and the seal, every other one after the seal."""
    seen: list[tuple[bool, bool]] = []
    in_window_plan = False
    real = offsets_module.planned_offsets
    real_window_plan = window_plan_module.place_window_stations

    def spy(graph: MetroGraph, plan: LanePlan, step: float) -> dict:
        after = LANE_PLAN_STAGE in graph._stages_completed
        seen.append((after or in_window_plan, graph._lane_plan is plan))
        return real(graph, plan, step)

    def window_plan(graph: MetroGraph, decided: LanePlan | None) -> None:
        nonlocal in_window_plan
        in_window_plan = True
        try:
            real_window_plan(graph, decided)
        finally:
            in_window_plan = False

    with warnings.catch_warnings(), pytest.MonkeyPatch.context() as mp:
        warnings.simplefilter("ignore")
        mp.setattr(offsets_module, "planned_offsets", spy)
        mp.setattr(window_plan_module, "place_window_stations", window_plan)
        graph = parse_metro_mermaid(
            (ROOT / "examples" / "rnaseq_sections.mmd").read_text()
        )
        engine_module.compute_layout(graph)

    assert seen
    assert all(decided and read for decided, read in seen)


@pytest.mark.parametrize(
    "path",
    [*ROTATION_FIXTURES[:4], *ROTATION_FIXTURES[-5:-1]],
    ids=lambda p: p.stem,
)
def test_the_record_does_not_depend_on_the_hash_seed(path: Path) -> None:
    script = (
        "import warnings; warnings.simplefilter('ignore')\n"
        "from nf_metro.parser.mermaid import parse_metro_mermaid\n"
        "from nf_metro.layout.engine import compute_layout\n"
        "from pathlib import Path\n"
        f"g = parse_metro_mermaid(Path({str(path)!r}).read_text())\n"
        "compute_layout(g)\n"
        "from dataclasses import replace\n"
        "p = g._lane_plan\n"
        "print(repr(p and replace(p, far_sides=sorted(p.far_sides))))\n"
    )
    outputs = set()
    for seed in ("0", "1", "4242"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )
        outputs.add(result.stdout)
    assert len(outputs) == 1


# ---- the pinned record

RECORD_DIGESTS = ROOT / "tests" / "data" / "lane_plan_digests.json"


def _rel(path: Path) -> str:
    return str(path.relative_to(ROOT))


def _record_payload(plan: LanePlan) -> list[object]:
    tracks = plan.tracks
    return [
        sorted([node, lid, lane] for (node, lid), lane in tracks.lanes.items()),
        [
            [port_id, None if order.lines is None else list(order.lines)]
            for port_id, order in sorted(plan.port_orders.orders.items())
        ],
        [[f.section_id, f.run, f.port, list(f.lines)] for f in tracks.forced],
        sorted(
            [port_id, lid, offset]
            for port_id, offsets in tracks.perpendicular.items()
            for lid, offset in offsets.items()
        ),
    ] + ([sorted(tracks.rail_origins.items())] if tracks.rail_origins else [])


def _map_digest(run: _Run) -> str | None:
    """Digest of every record *run*'s layouts sealed, in order: lanes, port
    orders, forced crossings and perpendicular offsets.  ``None`` when
    the map's layout aborts or seals no record."""
    if run.graph is None or run.graph._lane_plan is None:
        return None
    payload = json.dumps([_record_payload(p) for p in run.plans], separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


@lru_cache(maxsize=1)
def _pinned_digests() -> dict[str, str | None]:
    return dict(json.loads(RECORD_DIGESTS.read_text()))


def _write_record_digests() -> None:
    digests = {_rel(p): _map_digest(_lay_out(p)) for p in CURATED}
    RECORD_DIGESTS.write_text(json.dumps(digests, indent=1, sort_keys=True) + "\n")


def _the_record_matches_its_pinned_digest(path: Path) -> None:
    """Each curated map seals the records pinned in ``RECORD_DIGESTS``, so a
    change to any track or port-order rule shows as the maps it moves.

    Regenerate the pin, only when that change is intended, with
    ``python tests/test_lane_plan.py``; the digests do not depend on the hash
    seed."""
    assert _map_digest(_laid_out(path)) == _pinned_digests().get(_rel(path), "absent")


def _the_corridor_stage_leaves_the_record_unchanged(path: Path) -> None:
    """Each corridor stage reads the sealed lane record and never writes it:
    the record object and its digest are the ones it found, and it finds its
    own pass's paths undecided."""
    run = _laid_out(path)
    if run.graph is None or run.graph._lane_plan is None:
        return
    assert run.corridor_stages
    assert all(undecided and kept for undecided, kept in run.corridor_stages)


def test_the_pinned_digests_name_every_curated_map() -> None:
    assert set(_pinned_digests()) == {_rel(p) for p in CURATED}


# ---- read by its named consumers


def _src_modules() -> Iterator[tuple[str, ast.Module]]:
    src = ROOT / "src" / "nf_metro"
    for path in sorted(src.rglob("*.py")):
        yield str(path.relative_to(src)), ast.parse(path.read_text())


# Every module outside the record that imports from it, and what: the record's
# lifetime hooks, its reader, the dispatch, exit-turn and invariant consumers,
# the graph field's type, and explain, which prints each decision's rule.
RECORD_USES = {
    "explain.py": {
        "ForcedCrossing",
        "LanePlan",
        "LaneRule",
        "LaneWhy",
        "PortOrder",
        "Step",
        "recorded_lane_plan",
    },
    "layout/engine.py": {
        "build_lane_plan",
        "decide_lane_plan",
        "seal_lane_plan",
        "seam_order_breaches",
        "start_layout",
    },
    "layout/window_plan.py": {"LanePlan", "reading_decided_lane_plan"},
    "layout/phases/guards.py": {
        "ApproachKind",
        "LANE_PLAN_STAGE",
        "approach_source",
        "fan_seam_lane",
        "recorded_lane_plan",
    },
    "layout/routing/offsets.py": {
        "Approach",
        "approach_source",
        "lane_plan_of",
        "planned_offsets",
        "recorded_lane_plan",
        "port_travel",
    },
    "layout/routing/inter_section_handlers.py": {
        "Approach",
        "approach_source",
        "port_travel",
        "recorded_lane_plan",
    },
    "layout/routing/normalize.py": {"draw_sign", "run_port"},
    "layout/routing/member_geometry.py": {"recorded_lane_plan"},
    "layout/routing/common.py": {"entry_crossing_lines"},
    "layout/routing/invariants.py": {
        "entry_crossed_pairs",
        "entry_crossing_lines",
        "recorded_crossing_pairs",
    },
    "layout/routing/corridor_cohort_integration.py": {"recorded_crossing_pairs"},
    "layout/corridor_order.py": {
        "LanePlan",
        "STALL",
        "lane_plan_of",
        "merge_relations",
        "reaches",
    },
    "parser/model.py": {"LanePlan"},
}
RECORD_MODULES = {
    "layout/lane_plan.py",
    "layout/lane_rules.py",
    "layout/port_order_plan.py",
}


def test_only_the_named_consumers_read_the_record() -> None:
    found: list[str] = []
    for name, tree in _src_modules():
        if name in RECORD_MODULES:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "_lane_plan":
                found.append(f"{name}:{node.lineno} ._lane_plan")
            if isinstance(node, ast.ImportFrom) and node.module in (
                "nf_metro.layout.lane_plan",
                "nf_metro.layout.lane_rules",
                "nf_metro.layout.port_order_plan",
            ):
                names = {alias.name for alias in node.names}
                if names - RECORD_USES.get(name, set()):
                    found.append(f"{name}:{node.lineno} imports {sorted(names)}")
            if isinstance(node, ast.Import) and any(
                alias.name.endswith(("lane_plan", "lane_rules", "port_order_plan"))
                for alias in node.names
            ):
                found.append(f"{name}:{node.lineno} imports the record module")
    assert found == []


def test_model_declares_the_record_field_only() -> None:
    model = dict(_src_modules())["parser/model.py"]
    reads = [
        node
        for node in ast.walk(model)
        if isinstance(node, ast.Attribute) and node.attr == "_lane_plan"
    ]
    assert reads == []


# ---- rotation and reflection

_VECTOR_OF_DIRECTION = {"LR": (1, 0), "RL": (-1, 0), "TB": (0, 1), "BT": (0, -1)}
_VECTOR_OF_SIDE = {
    PortSide.LEFT: (-1, 0),
    PortSide.RIGHT: (1, 0),
    PortSide.TOP: (0, -1),
    PortSide.BOTTOM: (0, 1),
}
_VECTOR_OF_TRAVEL = {d: direction_vector(d) for d in Direction}


@dataclass(frozen=True)
class _Turn:
    turns: int
    reflect: bool

    @property
    def name(self) -> str:
        return f"{'m' if self.reflect else 'r'}{90 * self.turns}"

    def vec(self, x: float, y: float) -> tuple[float, float]:
        if self.reflect:
            x = -x
        for _ in range(self.turns):
            x, y = -y, x
        return x, y

    def rect(self, x: float, y: float, w: float, h: float) -> tuple[float, ...]:
        corners = [self.vec(x, y), self.vec(x + w, y + h)]
        xs, ys = sorted(c[0] for c in corners), sorted(c[1] for c in corners)
        return xs[0], ys[0], xs[1] - xs[0], ys[1] - ys[0]

    def direction(self, flow: str) -> str:
        image = self.vec(*_VECTOR_OF_DIRECTION[flow])
        return next(k for k, v in _VECTOR_OF_DIRECTION.items() if v == image)

    def side(self, side: PortSide) -> PortSide:
        image = self.vec(*_VECTOR_OF_SIDE[side])
        return next(k for k, v in _VECTOR_OF_SIDE.items() if v == image)

    def travel(self, travel: Direction | None) -> Direction | None:
        if travel is None:
            return None
        image = self.vec(*_VECTOR_OF_TRAVEL[travel])
        return next(k for k, v in _VECTOR_OF_TRAVEL.items() if v == image)


TURNS = [_Turn(t, False) for t in (1, 2, 3)] + [_Turn(t, True) for t in range(4)]


def _turned(graph: MetroGraph, turn: _Turn) -> MetroGraph:
    """*graph* with its placement, grid, directions and port sides turned."""
    image = deepcopy(graph)
    for station in image.stations.values():
        station.x, station.y = turn.vec(station.x, station.y)
    cells = {}
    for section in image.sections.values():
        section.bbox_x, section.bbox_y, section.bbox_w, section.bbox_h = turn.rect(
            section.bbox_x, section.bbox_y, section.bbox_w, section.bbox_h
        )
        section.direction = turn.direction(section.direction)
        if section.grid_col >= 0 and section.grid_row >= 0:
            cells[section.id] = turn.rect(
                section.grid_col,
                section.grid_row,
                section.grid_col_span,
                section.grid_row_span,
            )
    col0 = min((c[0] for c in cells.values()), default=0)
    row0 = min((c[1] for c in cells.values()), default=0)
    for sid, (cx, cy, cw, ch) in cells.items():
        section = image.sections[sid]
        section.grid_col, section.grid_row = round(cx - col0), round(cy - row0)
        section.grid_col_span, section.grid_row_span = round(cw), round(ch)
    for port in image.ports.values():
        port.side = turn.side(port.side)
    return image


def _convention_side(entry_travel: Direction) -> int:
    below = _lateral((0.0, 1.0), (0.0, 0.0), entry_travel)
    return -1 if below < 0 else 1


_CONVENTIONS = {
    SideRule.SCREEN_BELOW: _convention_side,
    SideRule.TURN_ROUND: lambda _travel: 1,
}


def _lane_direction(graph: MetroGraph, section_id: str) -> tuple[float, float]:
    frame = _section_lane_frame(graph, graph.sections[section_id])
    if frame.secondary.name == "x":
        return (frame.secondary_sign, 0.0)
    return (0.0, frame.secondary_sign)


def _keeps_lane_frames(graph: MetroGraph, image: MetroGraph, turn: _Turn) -> bool:
    """Whether *turn* carries every section's lane direction onto the image
    section's."""
    return all(
        turn.vec(*_lane_direction(graph, sid)) == _lane_direction(image, sid)
        for sid in graph.sections
    )


@contextmanager
def _lateral_orders(found: set[str]) -> Iterator[None]:
    """Collect into *found* every port whose order the ranks of its lines'
    laterals alone decide: each line on its own rank, in rank order."""
    builder_cls = port_order_plan_module.PortOrderBuilder
    real_plan_port = builder_cls._plan_port
    real_ranks = port_order_plan_module._tolerance_ranks
    ranked: list[dict[str, int] | None] = []

    def plan_port(self, port_id, port):  # type: ignore[no-untyped-def]
        ranked.append(None)
        order, label = real_plan_port(self, port_id, port)
        ranks = ranked.pop()
        if (
            ranks is not None
            and len(set(ranks.values())) == len(ranks)
            and order.lines == tuple(sorted(ranks, key=ranks.__getitem__))
        ):
            found.add(port_id)
        return order, label

    def tolerance_ranks(values):  # type: ignore[no-untyped-def]
        ranks = real_ranks(values)
        ranked[-1] = ranks
        return ranks

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(builder_cls, "_plan_port", plan_port)
        mp.setattr(port_order_plan_module, "_tolerance_ranks", tolerance_ranks)
        yield


@dataclass(frozen=True)
class _RotationCase:
    graph: MetroGraph
    plan: LanePlan
    planner: lane_plan_module._Tracks
    lateral: frozenset[str]
    """Ports whose order their lines' lateral ranks alone decide."""


@lru_cache(maxsize=None)
def _rotation_case(path: Path) -> _RotationCase:
    graph = _laid_out(path).graph
    assert graph is not None and not any(len(m) >= 2 for m in graph.cell_packs.values())
    lateral: set[str] = set()
    with _lateral_orders(lateral):
        plan, planner = _planned(graph)
    return _RotationCase(graph, plan, planner, frozenset(lateral))


# Rotations that mirror some section's lane frame (see
# ``test_a_turned_placement_plans_the_turned_record``): the exit orders read
# from that section's lanes reverse, and with them the entry orders they feed.
ORDER_TURN_EXCEPTIONS = frozenset(
    {
        ("approach_order_multi_line_feeder", "r270"),
        ("born_exit_tied_heads_fan_order", "r180"),
        ("born_line_level_past_departing_bundle", "r180"),
        ("born_line_turns_off_first_perp_entry", "r180"),
        ("bottom_entry_two_feeders_own_lanes", "r180"),
        ("departure_order_carry_replay", "r90"),
        ("lr_perp_top_exit_perp_entry_diverging", "r180"),
        ("right_entry_wrap_bundle", "r180"),
        ("stacked_collector_fanin", "r180"),
        ("tb_right_entry_stack", "r180"),
        ("wide_fan_out", "r180"),
    }
)


# Quarter turns under which a born line takes its side from an approach whose
# side is a screen convention the turn does not carry (``_CONVENTIONS``): an
# exit's approach to a consumer on its band.  The record's lanes there are not
# the turned lanes, and neither are the orders read from them.
LANE_TURN_EXCEPTIONS = frozenset(
    {
        ("bottom_entry_two_feeders_own_lanes", "r90"),
        ("bottom_entry_two_feeders_own_lanes", "r270"),
    }
)


@contextmanager
def _approaches_read(found: dict[tuple[str, str], Approach]) -> Iterator[None]:
    """Record every approach the record's builder decides."""
    real = port_order_plan_module.PortOrderBuilder.approach

    def approach(self, entry_id, source_id):  # type: ignore[no-untyped-def]
        value = real(self, entry_id, source_id)
        found[(entry_id, source_id)] = value
        return value

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(port_order_plan_module.PortOrderBuilder, "approach", approach)
        yield


def _conventions_kept(reference: LanePlan, image: LanePlan, turn: _Turn) -> bool:
    """Whether *turn* carries every side-convention approach's side as it
    carries every other side."""
    flip = -1 if turn.reflect else 1
    return all(
        image.port_orders.approaches[key].side == flip * ref.side
        for key, ref in reference.port_orders.approaches.items()
        if ref.rule in _CONVENTIONS
    )


@pytest.mark.parametrize(
    ("path", "turn"),
    [(p, t) for p in ROTATION_FIXTURES for t in TURNS],
    ids=lambda v: v.stem if isinstance(v, Path) else v.name,
)
def test_a_turned_placement_plans_the_turned_record(path: Path, turn: _Turn) -> None:
    """Every rule reads its inputs in a travel frame, so turning the placement
    turns the record.

    Every turn keeps each approach's kind, rule and reach, and turns each
    port's order travel and each perpendicular turn.  It
    flips each approach side under a reflection, except the two side
    conventions dispatch draws: a turn-round U-turn loops on the traveller's
    right in every frame, and the screen-below side is the traveller's right
    except across leftward travel.

    Lanes are decided in each section's lane frame, which is the drawing's
    convention rather than one frame turned: an RL section's lanes run as an
    LR section's reflected, TB and BT sections' as an LR section's turned a
    quarter, except that a TB section entered from the right, receiving a
    reversed bundle or joined to no other section runs its lanes toward +x.  A
    turn that carries every section's lane direction onto the image
    section's plans the same lanes, the same straight-seam pins and entry
    lanes, and each perpendicular seam's offsets, which are read across the
    seam's travel, flipped under a reflection; except the turns in
    ``LANE_TURN_EXCEPTIONS``, where a born line's side comes from a side
    convention the turn does not carry.

    A fork branch's side is read from its exit's lanes, so it turns with them
    only where the turn carries every lane direction.  A run
    diverting round the stack in a vertical-flow section's trailing-exit column
    is recorded under its own rule, an idiom only vertical-flow sections draw,
    so a turn onto or off one keeps its kind, its reach and the side the
    reference's rule gives it, but not the rule.

    Where the turn carries every convention side as well, it keeps the far
    sides and turns each order: a rotation keeps it; a
    reflection reverses a lateral-decided order, and, where the turn carries
    every lane direction, an order read from the lanes or the seam pins.  The
    turns in ``ORDER_TURN_EXCEPTIONS`` mirror some section's lane frame, and
    those in ``LANE_TURN_EXCEPTIONS`` turn some lanes differently, so neither
    is held to the orders."""
    case = _rotation_case(path)
    graph, reference, ref_planner = case.graph, case.plan, case.planner
    image_graph = _turned(graph, turn)
    image, image_planner = _planned(image_graph)
    flip = -1 if turn.reflect else 1
    keeps_frames = _keeps_lane_frames(graph, image_graph, turn)

    for key, ref in reference.port_orders.approaches.items():
        got = image.port_orders.approaches[key]
        if SideRule.STACK_DETOUR in (got.rule, ref.rule):
            assert (got.kind, got.reach) == (ref.kind, ref.reach), key
        else:
            assert (got.kind, got.rule, got.reach) == (ref.kind, ref.rule, ref.reach), (
                key
            )
        if ref.rule in _CONVENTIONS:
            travel = port_travel(image_graph.ports[key[0]])
            assert got.side == _CONVENTIONS[ref.rule](travel), key
        elif ref.rule is SideRule.FORK_NEST and not keeps_frames:
            continue
        else:
            assert got.side == flip * ref.side, key

    for port_id, travel in ref_planner.travels.items():
        assert image_planner.travels[port_id] is turn.travel(travel), port_id
    for port_id, turns in ref_planner.turns.items():
        assert [(t.consumer_id, t.lines, turn.travel(t.turn)) for t in turns] == [
            (t.consumer_id, t.lines, t.turn) for t in image_planner.turns[port_id]
        ]
    if keeps_frames and (path.stem, turn.name) not in LANE_TURN_EXCEPTIONS:
        assert image.tracks.lanes == reference.tracks.lanes
        assert image_planner.seam_lanes == ref_planner.seam_lanes
        assert image.tracks.why == reference.tracks.why
        assert _perpendicular_seams(image_planner, image) == {
            port_id: {lid: flip * v for lid, v in offsets.items()}
            for port_id, offsets in _perpendicular_seams(ref_planner, reference).items()
        }
        for port_id, offsets in reference.tracks.perpendicular.items():
            turned = image.tracks.perpendicular[port_id]
            assert len({turned[lid] - flip * v for lid, v in offsets.items()}) == 1

    if not _conventions_kept(reference, image, turn):
        return
    assert image.far_sides == reference.far_sides
    if (path.stem, turn.name) in ORDER_TURN_EXCEPTIONS | LANE_TURN_EXCEPTIONS:
        return
    for port_id, ref_order in reference.port_orders.orders.items():
        image_order = image.port_orders.orders[port_id]
        seamed = port_id in ref_planner.seam_lanes
        if not turn.reflect:
            assert image_order.lines == ref_order.lines, port_id
        elif ref_order.lines is not None and (
            (port_id in case.lateral and not seamed)
            or (keeps_frames and (seamed or not ref_order.is_entry))
        ):
            assert image_order.lines == tuple(reversed(ref_order.lines)), port_id


@pytest.mark.parametrize(
    ("stem", "turn_name"), sorted(ORDER_TURN_EXCEPTIONS), ids=lambda v: v
)
def test_order_turn_exceptions_are_live(stem: str, turn_name: str) -> None:
    path = next(p for p in ROTATION_FIXTURES if p.stem == stem)
    turn = next(t for t in TURNS if t.name == turn_name)
    case = _rotation_case(path)
    graph, reference = case.graph, case.plan
    image_graph = _turned(graph, turn)
    image = _plan(image_graph)

    assert not turn.reflect
    assert _conventions_kept(reference, image, turn)
    assert not _keeps_lane_frames(graph, image_graph, turn)
    assert any(
        image.port_orders.orders[port_id].lines != ref_order.lines
        for port_id, ref_order in reference.port_orders.orders.items()
    )


@pytest.mark.parametrize(
    ("stem", "turn_name"), sorted(LANE_TURN_EXCEPTIONS), ids=lambda v: v
)
def test_lane_turn_exceptions_are_live(stem: str, turn_name: str) -> None:
    path = next(p for p in ROTATION_FIXTURES if p.stem == stem)
    turn = next(t for t in TURNS if t.name == turn_name)
    graph = _rotation_case(path).graph
    image_graph = _turned(graph, turn)
    read: dict[tuple[str, str], Approach] = {}
    turned: dict[tuple[str, str], Approach] = {}
    with _approaches_read(read):
        reference = _plan(graph)
    with _approaches_read(turned):
        image = _plan(image_graph)

    flip = -1 if turn.reflect else 1
    assert _keeps_lane_frames(graph, image_graph, turn)
    assert image.tracks.lanes != reference.tracks.lanes
    assert any(
        not image_graph.ports[key[0]].is_entry
        and approach.rule in _CONVENTIONS
        and turned[key].side != flip * approach.side
        for key, approach in read.items()
    )


BORN_TURN_FIXTURES = [
    *(
        TOPOLOGIES / f"born_line_{stem}.mmd"
        for stem in (
            "turns_off_first_perp_entry",
            "turns_off_first_perp_entry_declared_last",
            "level_past_departing_bundle",
            "steps_off_level_bundle_declared_last",
        )
    ),
    FIXTURES / "regressions" / "born_line_runs_on_level_fed_from_below.mmd",
]


@pytest.mark.parametrize(
    ("path", "turn"),
    [(p, t) for p in BORN_TURN_FIXTURES for t in [None, *TURNS]],
    ids=lambda v: v.stem if isinstance(v, Path) else getattr(v, "name", "r0"),
)
def test_a_born_line_takes_the_side_it_turns_off_to(
    path: Path, turn: _Turn | None
) -> None:
    """A born line heading with the bundle it leaves its section beside for
    one entry takes the side of it that the entry's turn-offs give it, in
    every turn and reflection of the placement: through a perpendicular entry
    the line turning off first lies on the turn's side, through a flow-side
    one a line running on level lies away from the bundle stepping off, and
    a line stepping off lies on its side of a bundle running on.  Fed from
    below, Merge's entry is no straight seam, so the section order alone
    decides it."""
    graph = _laid_out(path).graph
    assert graph is not None
    if turn is not None:
        graph = _turned(graph, turn)
    checked, wrong = _born_turn_sides(graph, _plan(graph))
    assert checked == 1
    assert wrong == []


def _assert_turn_offs_decide_nothing(
    graph: MetroGraph, turn: _Turn | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*graph*, in *turn*, plans as if no turn-off gave a born line a side."""
    if turn is not None:
        graph = _turned(graph, turn)
    planned = _plan(graph).port_orders.orders
    monkeypatch.setattr(_TRACKS, "_turn_side", lambda *_args: 0)
    assert _plan(graph).port_orders.orders == planned


def _laid_out_text(text: str) -> MetroGraph:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = parse_metro_mermaid(text)
        engine_module.compute_layout(graph)
    return graph


_ENTRY_FED_TWICE = """\
%%metro line: l0 | Red | #e6194b
%%metro line: l1 | Green | #3cb44b
%%metro line: l2 | Blue | #4363d8
%%metro line: l3 | Orange | #f58231
%%metro grid: src | 0,0
%%metro grid: mid | 1,0
%%metro grid: dst | 0,1

graph LR
    subgraph src [Source]
        a[a]
    end
    subgraph side [Side]
        b[b]
    end
    subgraph mid [Merge]
        %%metro exit: right | l0, l1, l2
        m2[m2]
        m3[m3]
        m2 -->|l0,l1,l2| m3
    end
    subgraph dst [Count]
        %%metro direction: BT
        %%metro entry: left | l0, l1, l2, l3
        stats[stats]
        bam[bam]
        stats -->|l1,l2| bam
    end
    a -->|l1,l2| m2
    m3 -->|l0| bam
    m3 -->|l1,l2| stats
    b -->|l3| bam
"""

_BORN_LINES_SHARE_AN_EXIT = """\
%%metro line: l0 | Red | #e6194b
%%metro line: l1 | Green | #3cb44b
%%metro line: l2 | Blue | #4363d8
%%metro line: l3 | Orange | #f58231
%%metro line: l4 | Purple | #911eb4

graph LR
    subgraph src [Source]
        a[a]
    end
    subgraph mid [Merge]
        m0[m0]
        m1[m1]
        m3[m3]
        m4[m4]
        m0 -->|l4| m1
        m1 -->|l1| m3
        m1 -->|l3| m4
    end
    subgraph dst [Count]
        %%metro entry: bottom | l0, l2, l4
        d0[d0]
        d2[d2]
        d3[d3]
        d4[d4]
        d0 -->|l2| d2
        d3 -->|l2| d4
    end
    a -->|l4| m0
    m4 -->|l0| d4
    m4 -->|l2| d0
    m4 -->|l4| d2
"""

_PAIRINGS_DISAGREE = """\
%%metro line: l0 | Red | #e6194b
%%metro line: l1 | Green | #3cb44b
%%metro line: l2 | Blue | #4363d8
%%metro line: l3 | Orange | #f58231
%%metro grid: src | 0,0
%%metro grid: mid | 1,0
%%metro grid: dst | 1,1

graph LR
    subgraph src [Source]
        a[a]
    end
    subgraph mid [Merge]
        %%metro exit: right | l0, l1, l2, l3
        m2[m2]
        m3[m3]
        m2 -->|l0,l1,l2,l3| m3
    end
    subgraph dst [Count]
        %%metro entry: left | l0, l1, l2, l3
        stats[stats]
        qc[qc]
        bam[bam]
        stats -->|l0,l1,l2| qc
        qc -->|l1,l2| bam
    end
    a -->|l1,l2,l3| m2
    m3 -->|l3| bam
    m3 -->|l0,l1,l2| stats
"""


@pytest.mark.parametrize("turn", [None, *TURNS], ids=lambda v: getattr(v, "name", "r0"))
def test_turn_offs_give_no_side_at_an_entry_another_bundle_feeds(
    turn: _Turn | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A born line heading with its bundle for one entry that a second bundle
    also feeds takes no side from where it turns off that entry: the entry
    merges the two bundles, so the side it lies of its own bundle there says
    nothing of the side it lies of the other's.  The plan is the one the
    turn-offs never decide."""
    _assert_turn_offs_decide_nothing(
        _laid_out_text(_ENTRY_FED_TWICE), turn, monkeypatch
    )


@pytest.mark.parametrize("turn", [None, *TURNS], ids=lambda v: getattr(v, "name", "r0"))
def test_turn_offs_give_no_side_at_an_exit_two_born_lines_share(
    turn: _Turn | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two born lines leaving one exit with the bundle they are born beside,
    all heading for one entry, take no side of it from where they turn off
    that entry: each takes its own side of the bundle, so the turn-offs of a
    part of the exit's lines say nothing of where the whole bundle turns
    off.  The plan is the one the turn-offs never decide."""
    _assert_turn_offs_decide_nothing(
        _laid_out_text(_BORN_LINES_SHARE_AN_EXIT), turn, monkeypatch
    )


@pytest.mark.parametrize("turn", [None, *TURNS], ids=lambda v: getattr(v, "name", "r0"))
def test_turn_offs_give_no_side_of_lines_turning_off_where_it_ends(
    turn: _Turn | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A born line heading with its bundle for one entry, ending on the
    entry's level at the station where the bundle steps off it, takes no
    side of the bundle from where they turn off: the bundle leaves it there
    to either side without crossing it.  The plan is the one the turn-offs
    never decide."""
    path = FIXTURES / "regressions" / "born_line_ends_where_bundle_turns_off.mmd"
    graph = _laid_out(path).graph
    assert graph is not None
    _assert_turn_offs_decide_nothing(graph, turn, monkeypatch)


@pytest.mark.parametrize("turn", [None, *TURNS], ids=lambda v: getattr(v, "name", "r0"))
def test_turn_offs_give_no_side_where_pairings_disagree(
    turn: _Turn | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A born line ending where two of its bundle step off, after a third
    steps off at the entry, pairs away from the third and to no side of the
    other two: the pairings disagree, so it takes no side.  The plan is the
    one the turn-offs never decide."""
    _assert_turn_offs_decide_nothing(
        _laid_out_text(_PAIRINGS_DISAGREE), turn, monkeypatch
    )


@pytest.mark.parametrize(
    ("mine", "theirs", "side"),
    [
        ((50.0, 1), (120.0, 1), 1),
        ((120.0, 1), (50.0, 1), -1),
        ((50.0, 1), (float("inf"), 0), 1),
        ((float("inf"), 0), (50.0, -1), 1),
        ((50.0, 0), (120.0, 1), 0),
        ((120.0, 0), (50.0, 1), -1),
        ((50.0, 1), (50.0, 1), 0),
        ((50.0, 1), (120.0, -1), 1),
        ((120.0, 1), (50.0, -1), 1),
    ],
    ids=[
        "nearer",
        "farther",
        "other_runs_on",
        "runs_on",
        "ends_nearer",
        "ends_farther",
        "level",
        "opposite_nearer",
        "opposite_farther",
    ],
)
def test_a_pairing_of_turn_offs_gives_the_side_that_crosses_neither(
    mine: tuple[float, int], theirs: tuple[float, int], side: int
) -> None:
    """The side a line turning off at *mine* takes of one turning off at
    *theirs*: the nearer one's turn, a line ending nearer giving none, and
    its own turn either way where the two turn to opposite sides."""
    assert lane_plan_module._turn_order(mine, theirs) == side


def test_rotation_fixtures_cover_every_rule() -> None:
    """The fixtures above exercise every rule the record states."""
    fired: set[str] = set()
    builder_cls = port_order_plan_module.PortOrderBuilder
    real = {
        name: getattr(builder_cls, name)
        for name in (
            "joining_side",
            "cell_lateral",
            "own_band",
            "_round_own_side",
            "_keep_feeding_bundles",
        )
    }

    def joining_side(self, ref, lateral, here, travel, kind):  # type: ignore[no-untyped-def]
        value = real["joining_side"](self, ref, lateral, here, travel, kind)
        if value:
            fired.add("nest" if kind is ApproachKind.U_TURN else "joining side")
        return value

    def cell_lateral(self, node_id, ref_id, travel):  # type: ignore[no-untyped-def]
        value = real["cell_lateral"](self, node_id, ref_id, travel)
        a, b = self.cell_centre(node_id), self.cell_centre(ref_id)
        if value == 0.0 and abs(_lateral(a, b, travel)) > 0:
            fired.add("shared band")
        return value

    def own_band(self, node_id):  # type: ignore[no-untyped-def]
        value = real["own_band"](self, node_id)
        if value is not None:
            fired.add("own band")
        return value

    def round_own_side(self, refs, laterals, kinds, here, travel):  # type: ignore[no-untyped-def]
        before = dict(laterals)
        real["_round_own_side"](self, refs, laterals, kinds, here, travel)
        if before != laterals:
            fired.add("round own side")

    def keep_feeding_bundles(self, lines, sources, ordered):  # type: ignore[no-untyped-def]
        value = real["_keep_feeding_bundles"](self, lines, sources, ordered)
        if value[0] != list(ordered):
            fired.add("bundle merge")
        return value

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(builder_cls, "joining_side", joining_side)
        mp.setattr(builder_cls, "cell_lateral", cell_lateral)
        mp.setattr(builder_cls, "own_band", own_band)
        mp.setattr(builder_cls, "_round_own_side", round_own_side)
        mp.setattr(builder_cls, "_keep_feeding_bundles", keep_feeding_bundles)
        for path in ROTATION_FIXTURES:
            graph = _rotation_case(path).graph
            plan, planner = _planned(graph)
            for port_id, turns in planner.turns.items():
                if sum(t.turn is not None for t in turns) >= 2:
                    fired.add("multi-consumer turns")
                default = planner.travels[port_id] is not port_travel(
                    graph.ports[port_id]
                )
                if len(turns) == 1 and turns[0].turn is not None and default:
                    fired.add("single-consumer turn")
            for approach in plan.port_orders.approaches.values():
                fired.add(approach.rule.value)
            if plan.far_sides:
                fired.add("far side")

    assert fired >= {
        "joining side",
        "nest",
        "shared band",
        "own band",
        "round own side",
        "bundle merge",
        "multi-consumer turns",
        "single-consumer turn",
        SideRule.TURN_ROUND.value,
        SideRule.SCREEN_BELOW.value,
        SideRule.CORRIDOR.value,
        "far side",
    }


def _track_rule_spies(fired: set[str]) -> list[tuple[object, str, object]]:
    """Spies on the track plan's rules, each naming the rule it saw change a
    decision into *fired*."""
    tracks_cls = lane_plan_module._Tracks
    real_tracks = {
        name: getattr(tracks_cls, name)
        for name in (
            "_runs",
            "_part_pins",
            "_carried_orders",
            "_fill_bundled",
            "_spans",
            "_coexist",
            "_partner_lane",
            "_arrival",
            "_keep_bundles",
        )
    }
    real_nest = lane_plan_module._nest_by_source
    real_travel = lane_plan_module._travel_order

    def runs(self, section_id):  # type: ignore[no-untyped-def]
        value = real_tracks["_runs"](self, section_id)
        if value.later_parts:
            fired.add("run split")
        return value

    def part_pins(self, run, fixed):  # type: ignore[no-untyped-def]
        value = real_tracks["_part_pins"](self, run, fixed)
        if fixed:
            fired.add("fan carriers")
        if value:
            fired.add("part pins")
        return value

    def carried_orders(self, section_id):  # type: ignore[no-untyped-def]
        value = real_tracks["_carried_orders"](self, section_id)
        if value:
            fired.add("carried order")
        return value

    def fill_bundled(self, *args):  # type: ignore[no-untyped-def]
        fired.add("bundled fill")
        return real_tracks["_fill_bundled"](self, *args)

    def spans(self, section_id, nodes, lines):  # type: ignore[no-untyped-def]
        value = real_tracks["_spans"](self, section_id, nodes, lines)
        if any(len(pieces) > 1 for pieces in value.values()):
            fired.add("pieces")
        return value

    def coexist(self, lid, span, other, other_span, section_id, nodes):  # type: ignore[no-untyped-def]
        value = real_tracks["_coexist"](
            self, lid, span, other, other_span, section_id, nodes
        )
        touch = min(span[1], other_span[1]) - max(span[0], other_span[0])
        if not value and abs(touch) <= SAME_Y_TOLERANCE:
            fired.add("hand-over")
        return value

    def partner_lane(self, *args):  # type: ignore[no-untyped-def]
        value = real_tracks["_partner_lane"](self, *args)
        if value is not None:
            fired.add("partner lane")
        return value

    def arrival(self, run, lid):  # type: ignore[no-untyped-def]
        found = real_tracks["_arrival"](self, run, lid)
        if found.key != round(found.key, 1):
            turned = abs(found.key) < lane_plan_module._SIDED
            fired.add("turned in" if turned else "parting")
        return found

    def keep_bundles(self, run, order, chains):  # type: ignore[no-untyped-def]
        value = real_tracks["_keep_bundles"](self, run, order, chains)
        if value != list(order):
            fired.add("bundle kept into part")
        return value

    def nest_by_source(order, *args):  # type: ignore[no-untyped-def]
        value = real_nest(order, *args)
        if value != list(order):
            fired.add("nested by source")
        return value

    def travel_order(line_id, carriers, ins):  # type: ignore[no-untyped-def]
        value = real_travel(line_id, carriers, ins)
        if value != carriers:
            fired.add("travel order")
        return value

    return [
        *(
            (tracks_cls, name, spy)
            for name, spy in (
                ("_runs", runs),
                ("_part_pins", part_pins),
                ("_carried_orders", carried_orders),
                ("_fill_bundled", fill_bundled),
                ("_spans", spans),
                ("_coexist", coexist),
                ("_partner_lane", partner_lane),
                ("_arrival", arrival),
                ("_keep_bundles", keep_bundles),
            )
        ),
        (lane_plan_module, "_nest_by_source", nest_by_source),
        (lane_plan_module, "_travel_order", travel_order),
    ]


def test_rotation_fixtures_cover_every_track_rule() -> None:
    """The fixtures above exercise every rule the track plan states."""
    fired: set[str] = set()
    with pytest.MonkeyPatch.context() as mp:
        for owner, name, spy in _track_rule_spies(fired):
            mp.setattr(owner, name, spy)
        for path in ROTATION_FIXTURES:
            _plan(_rotation_case(path).graph)

    assert fired >= {
        "run split",
        "part pins",
        "fan carriers",
        "carried order",
        "bundled fill",
        "pieces",
        "hand-over",
        "partner lane",
        "turned in",
        "parting",
        "nested by source",
        "travel order",
        "bundle kept into part",
    }


def _lanes_run_along_x(graph: MetroGraph, section_id: str) -> bool:
    frame = _section_lane_frame(graph, graph.sections[section_id])
    return frame.secondary.name == "x"


_TRACKS = lane_plan_module._Tracks

# (owner, name, rule, when): *rule* fired when ``when(value, *args)`` holds of
# a call to ``owner.name``.
BORN_AND_SEAM_SPIES = [
    (_TRACKS, "_born_order", "born placed", lambda v, _s, _sec, o, _b: v != list(o)),
    (_TRACKS, "_joined_side", "joined side", lambda v, *_a: v != 0),
    (_TRACKS, "_turn_side", "turn side", lambda v, *_a: v != 0),
    (_TRACKS, "_peel_chains", "peel chain", lambda v, *_a: bool(v)),
    (
        _TRACKS,
        "_peel_chains",
        "turned peel",
        lambda v, s, sid, _b: bool(v) and _lanes_run_along_x(s.graph, sid),
    ),
    (_TRACKS, "_forward_chains", "forward chain", lambda v, *_a: bool(v)),
    (_TRACKS, "_fan_landing", "fan landing", lambda v, _s, c, *_a: v != list(c)),
    (_TRACKS, "_pins", "seam pin", lambda v, *_a: bool(v)),
    (
        _TRACKS,
        "_pins",
        "negative pin",
        lambda v, *_a: any(k < 0 for k, _ in v.values()),
    ),
    (_TRACKS, "_pin_fits_bundles", "pin kept beside a bundle", lambda v, *_a: v),
    (
        lane_plan_module,
        "_fill_round_pins",
        "filled below a pin",
        lambda v, _order, pins, *_b: min(v.values()) < min(pins.values()),
    ),
    (
        lane_plan_module,
        "_fill_round_pins",
        "free line kept beside its bundle",
        lambda v, order, pins, *_b: (
            [lid for lid in sorted(v, key=v.__getitem__)] != list(order)
        ),
    ),
    (lane_plan_module, "_opposed", "opposed bundles", lambda v, *_a: bool(v)),
    (_TRACKS, "_pinned_floor", "floor below zero", lambda v, *_a: v < 0),
    (_TRACKS, "_born_side", "born side", lambda v, *_a: v[0] != 0),
    (_TRACKS, "_fork_side", "fork side", lambda v, *_a: v is not None and v[0] != 0),
    (_TRACKS, "_heading", "level heading", lambda v, *_a: v == 0.0),
    (_TRACKS, "_arrival_mates", "arrival side", lambda v, *_a: v[0] != 0),
    (_TRACKS, "_born_below", "born order kept below", lambda v, *_a: v > 0),
    (_TRACKS, "_born_lane", "born fill", lambda _v, *_a: True),
    (_TRACKS, "_breezes", "breeze", lambda v, *_a: v),
    (_TRACKS, "perpendicular_seams", "perpendicular seam", lambda v, *_a: bool(v)),
    (_TRACKS, "_carry", "perpendicular carry", lambda v, *_a: len(v.lanes) > 1),
    (_TRACKS, "_turn_merge", "turn merge", lambda v, *_a: len(v.lanes) > 1),
    (
        port_order_plan_module.PortOrderBuilder,
        "_depart",
        "bypass parts outermost",
        lambda v, _b, _e, ordered, *_a: v[0] != ordered,
    ),
]


def _firing(real: object, rule: str, when: object, fired: set[str]) -> object:
    def wrapped(*args):  # type: ignore[no-untyped-def]
        value = real(*args)  # type: ignore[operator]
        if when(value, *args):  # type: ignore[operator]
            fired.add(rule)
        return value

    return wrapped


def test_rotation_fixtures_cover_every_born_line_and_seam_rule() -> None:
    """The fixtures above, and their quarter turns, exercise every born-line
    and seam rule."""
    fired: set[str] = set()
    with pytest.MonkeyPatch.context() as mp:
        for owner, name, rule, when in BORN_AND_SEAM_SPIES:
            mp.setattr(owner, name, _firing(getattr(owner, name), rule, when, fired))
        for path in ROTATION_FIXTURES:
            graph = _rotation_case(path).graph
            _plan(graph)
            _plan(_turned(graph, TURNS[0]))

    assert fired >= {rule for _owner, _name, rule, _when in BORN_AND_SEAM_SPIES}


# ---- perpendicular ports, entry departures


def _column(graph: MetroGraph, port_id: str) -> tuple[str, dict[str, int]] | None:
    """The one in-section node every line of perpendicular *port_id* turns
    into (an entry) or out of (an exit), with each line's lane there."""
    plan = graph._lane_plan
    assert plan is not None
    port = graph.ports[port_id]
    ends = {
        (e.target if port.is_entry else e.source, e.line_id)
        for e in (
            graph.edges_from(port_id) if port.is_entry else graph.edges_to(port_id)
        )
        if graph.stations[e.target if port.is_entry else e.source].section_id
        == port.section_id
    }
    nodes = {node for node, _lid in ends}
    lines = graph.station_lines(port_id)
    if len(nodes) != 1 or {lid for _node, lid in ends} != set(lines):
        return None
    node = nodes.pop()
    if any((node, lid) not in plan.tracks.lanes for lid in lines):
        return None
    return node, {lid: plan.tracks.lanes[(node, lid)] for lid in lines}


def _a_perpendicular_port_carries_its_column(path: Path) -> None:
    """A perpendicular port whose lines all turn into, or out of, one column
    holds that column's lanes across its travel, gaps kept, so the turn is
    concentric; an entry's innermost line lies on the port's coordinate, or
    the column's lane zero when the column holds none below its lines."""
    graph, planner = _laid_out(path).graph, _laid_out(path).planner
    if graph is None or graph._lane_plan is None:
        return
    assert planner is not None
    plan = graph._lane_plan
    seams = _perpendicular_seams(planner, plan)
    bad = []
    for port_id, offsets in sorted(plan.tracks.perpendicular.items()):
        column = _column(graph, port_id)
        consumers = [t for t in planner.turns.get(port_id, ())]
        if column is None or len(consumers) > 1:
            continue
        _node, lanes = column
        if len(set(lanes.values())) != len(lanes):
            continue
        sense = planner.senses[port_id]
        shifts = {offsets[lid] - sense * lane for lid, lane in lanes.items()}
        if len(shifts) != 1:
            bad.append((port_id, "not concentric"))
            continue
        if graph.ports[port_id].is_entry and port_id not in seams:
            anchor = 0 if min(lanes.values()) > 0 else None
            if anchor is None and 0 not in offsets.values():
                bad.append((port_id, "innermost off the port"))
            if anchor == 0 and shifts != {0}:
                bad.append((port_id, "lane zero off the port"))
    assert bad == []


def _a_multi_consumer_perpendicular_entry_keeps_each_turn_side(path: Path) -> None:
    """A perpendicular entry feeding several in-section consumers lays its
    lines side by side, each consumer's lines in the order they hold after
    turning into it, read across that turn."""
    graph, planner = _laid_out(path).graph, _laid_out(path).planner
    if graph is None or graph._lane_plan is None:
        return
    assert planner is not None
    plan = graph._lane_plan
    bad = []
    for port_id, turns in sorted(planner.turns.items()):
        if len(turns) < 2 or port_id not in plan.tracks.perpendicular:
            continue
        offsets = plan.tracks.perpendicular[port_id]
        values = sorted(offsets.values())
        if values != list(range(values[0], values[0] + len(values))):
            bad.append((port_id, "gap"))
        section = graph.section_for_port(graph.ports[port_id])
        sign = _section_lane_frame(graph, section).secondary_sign
        for turn in turns:
            if turn.turn is None or len(turn.lines) < 2:
                continue
            lanes = {
                lid: plan.tracks.lanes[(turn.consumer_id, lid)] for lid in turn.lines
            }
            across = right_normal_axis_sign(turn.turn) * sign
            after = sorted(turn.lines, key=lambda lid: across * lanes[lid])
            if sorted(turn.lines, key=offsets.__getitem__) != after:
                bad.append((port_id, turn.consumer_id))
    assert bad == []


def test_a_multi_consumer_perpendicular_entry_keeps_each_turn_over_its_order() -> None:
    """Handed its port order reversed, which laid side by side would cross
    both of its consumers' turns, cross_column_perp_entry_overflow's
    reporting entry still lays each consumer's lines in the order they hold
    after turning into it."""
    run = _laid_out(FIXTURES / "regressions" / "cross_column_perp_entry_overflow.mmd")
    graph = run.graph
    assert graph is not None and graph._lane_plan is not None
    assert run.planner is not None
    plan = graph._lane_plan
    entry_id = "reporting__entry_top"
    order = plan.port_orders.orders[entry_id]
    assert order.lines is not None
    reversed_order = replace(order, lines=order.lines[::-1])
    section = graph.section_for_port(graph.ports[entry_id])
    sign = _section_lane_frame(graph, section).secondary_sign
    turns = run.planner.turns[entry_id]
    chains: list[list[str]] = []
    for turn in turns:
        assert turn.turn is not None
        lanes = {lid: plan.tracks.lanes[(turn.consumer_id, lid)] for lid in turn.lines}
        across = right_normal_axis_sign(turn.turn) * sign
        chains.append(sorted(turn.lines, key=lambda lid: across * lanes[lid]))
    assert len(chains) == 2 and all(len(chain) >= 2 for chain in chains)

    def keeps(offsets: Mapping[str, int], chain: list[str]) -> bool:
        return sorted(chain, key=offsets.__getitem__) == chain

    side_by_side = {lid: i for i, lid in enumerate(reversed_order.lines or ())}
    assert not any(keeps(side_by_side, chain) for chain in chains)
    tracks = lane_plan_module._Tracks(graph, lane_plan_module._Frames(graph))
    for section_id in sorted(graph.sections):
        tracks.section(section_id)
    merged = tracks._turn_merge(entry_id, turns, 1, reversed_order)
    across_ports = tracks._perpendicular_offsets(
        {**plan.port_orders.orders, entry_id: reversed_order}
    )
    offsets = {lid: why.final for lid, why in across_ports[entry_id].items()}
    for chain in chains:
        assert keeps(merged.lanes, chain)
        assert keeps(offsets, chain)


def test_contradictory_entry_orders_are_refused() -> None:
    tracks = SimpleNamespace(builder=SimpleNamespace(priority={"a": 0, "b": 1}))
    with pytest.raises(PlanMisuseError, match="section 'sec'"):
        lane_plan_module._Tracks._merge(
            tracks, ["a", "b"], [["a", "b"], ["b", "a"]], "sec"
        )


def _parting_side(graph: MetroGraph, entry_id: str, line_id: str) -> int | None:
    """``0`` when *line_id* runs from flow-side *entry_id* only to consumers
    level with it, ``+1`` / ``-1`` when only to consumers on the traveller's
    right / left, ``None`` otherwise."""
    port = graph.ports[entry_id]
    travel = port_travel(port)
    here = graph.stations[entry_id]
    laterals = [
        _lateral(
            (graph.stations[e.target].x, graph.stations[e.target].y),
            (here.x, here.y),
            travel,
        )
        for e in graph.edges_from(entry_id)
        if e.line_id == line_id
        and graph.stations[e.target].section_id == port.section_id
    ]
    sides = {0 if abs(v) <= 0.1 else (1 if v > 0 else -1) for v in laterals}
    return sides.pop() if len(sides) == 1 else None


def _a_bypass_parting_at_its_entry_lies_outermost(path: Path) -> None:
    """Where an entry's lines part at the port, some running on level and
    others leaving at once, a line arriving by a same-band bypass on the side
    it leaves to, in no feeding bundle with another of the entry's lines,
    lies outside every line that runs on level."""
    graph = _laid_out(path).graph
    if graph is None or graph._lane_plan is None:
        return
    plan = graph._lane_plan
    bad = []
    for entry_id, order in sorted(plan.port_orders.orders.items()):
        if not order.is_entry or order.lines is None or len(order.lines) < 2:
            continue
        if _perpendicular(graph, entry_id):
            continue
        sides = {lid: _parting_side(graph, entry_id, lid) for lid in order.lines}
        if (
            None in sides.values()
            or 0 not in sides.values()
            or set(sides.values()) == {0}
        ):
            continue
        builder = port_order_plan_module.PortOrderBuilder(graph, _no_exits, _no_seams)
        feeding: dict[str, set[str]] = {}
        for lid in order.lines:
            for node, _via in builder.upstream_sources(entry_id, lid):
                feeding.setdefault(node, set()).add(lid)
        bundled = {
            lid
            for node, lines in feeding.items()
            if node in graph.ports and len(lines) >= 2
            for lid in lines
        }
        level = [order.lines.index(lid) for lid, side in sides.items() if side == 0]
        for lid, side in sides.items():
            if side == 0 or lid in bundled:
                continue
            approaches = [
                a
                for (entry, source), a in plan.port_orders.approaches.items()
                if entry == entry_id and lid in feeding.get(source, ())
            ]
            if not any(
                a.kind is ApproachKind.BYPASS and a.side == side for a in approaches
            ):
                continue
            at = order.lines.index(lid)
            if (side is not None and side > 0 and at < max(level)) or (
                side is not None and side < 0 and at > min(level)
            ):
                bad.append((entry_id, lid))
    assert bad == []


def _corridor_sides(path: Path) -> int:
    """Check every CORRIDOR approach of *path*'s record; return how many."""
    graph = _laid_out(path).graph
    if graph is None or graph._lane_plan is None:
        return 0
    seen = 0
    for (
        entry_id,
        source_id,
    ), approach in graph._lane_plan.port_orders.approaches.items():
        if approach.rule is not SideRule.CORRIDOR:
            continue
        entry, source = graph.ports[entry_id], graph.ports[source_id]
        assert approach.kind is ApproachKind.U_TURN
        assert not source.is_entry
        assert lateral_axis(EXIT_SIDE_DIRECTION[source.side]) == lateral_axis(
            port_travel(entry)
        )
        seen += 1
    return seen


def _a_corridor_side_is_a_same_axis_u_turn(path: Path) -> None:
    """Only a U-turn from an exit heading along or against its entry's travel
    takes a corridor."""
    _corridor_sides(path)


def test_a_corridor_side_is_a_same_axis_u_turn() -> None:
    assert _corridor_sides(TOPOLOGIES / "samerow_left_exit_far_left_entry.mmd") > 0


def _linked_bypass_u_turns_take_opposite_screen_sides(path: Path) -> None:
    """Bypass U-turns sharing a line and travelling opposite ways over
    overlapping spans of one band are recorded on opposite screen sides."""
    run = _laid_out(path)
    graph = run.graph
    if graph is None or graph._lane_plan is None or run.planner is None:
        return
    approaches = graph._lane_plan.port_orders.approaches
    hops = [
        hop
        for key, hop in (run.planner.builder.ranked_hops or {}).items()
        if key in approaches
    ]

    def screen(hop: port_order_plan_module._CorridorHop) -> int:
        travel = port_travel(graph.ports[hop.key[0]])
        return approaches[hop.key].side * right_normal_axis_sign(travel)

    shared = [
        (a.key, b.key)
        for a, b in combinations(hops, 2)
        if port_order_plan_module._runs_opposite(a, b) and screen(a) == screen(b)
    ]
    assert shared == []


@pytest.mark.parametrize(
    "turn", [None, *TURNS], ids=lambda t: "r0" if t is None else t.name
)
def test_a_corridor_linked_to_a_turn_round_follows_it(turn: _Turn | None) -> None:
    """A bypass U-turn linked to a turn-round partner takes the screen side
    opposite it in every frame, so a reflection keeps its CORRIDOR side rather
    than flipping it; f8404063's shorter corridor is the partner's side."""
    stem, ranked, partner = PARTNERED[0]
    path = ROOT / "tests" / "data" / "canvas_placement" / f"{stem}.mmd"
    graph = _laid_out(path).graph
    assert graph is not None
    if turn is not None:
        graph = _turned(graph, turn)
    plan, planner = _planned(graph)
    approaches = plan.port_orders.approaches
    assert (approaches[partner].side, approaches[partner].rule) == (
        1,
        SideRule.TURN_ROUND,
    )
    assert (approaches[ranked].side, approaches[ranked].rule) == (1, SideRule.CORRIDOR)
    builder = planner.builder
    hop = builder.corridor_hop(ranked)
    assert hop is not None and hop.held is None
    assert port_order_plan_module._runs_opposite(hop, builder.turn_rounds()[partner])
    if turn is None:
        assert hop.left.detour < hop.right.detour


@pytest.mark.parametrize(
    "turn", [None, *TURNS], ids=lambda t: "r0" if t is None else t.name
)
def test_a_corridor_group_beats_its_mirror(turn: _Turn | None) -> None:
    """A group of linked bypass U-turns, none held and none linked to a
    turn-round partner, is recorded CORRIDOR only where its total detour or
    its corridors in free room beat the mirror assignment, every hop on its
    other side.  A group tying its mirror on both was decided by the
    turn-round convention, which no turn flips, so it is recorded TURN_ROUND;
    f8401678's two linked U-turns tie their mirror in every frame."""
    path = ROOT / "tests" / "data" / "canvas_placement" / "f8401678.mmd"
    graph = _laid_out(path).graph
    assert graph is not None
    if turn is not None:
        graph = _turned(graph, turn)
    plan, planner = _planned(graph)
    approaches = plan.port_orders.approaches
    builder = planner.builder
    partners = [t for t in builder.turn_rounds().values() if t.held is not None]

    def score(
        group: list[port_order_plan_module._CorridorHop], sides: list[int]
    ) -> tuple[float, int]:
        pairs = list(zip(group, sides))
        return (
            sum(hop.corridor(side).detour for hop, side in pairs),
            sum(not hop.corridor(side).room for hop, side in pairs),
        )

    tied = []
    for key in sorted(builder.ranked_hops or {}):
        group = builder.opposite_group(key)
        if (
            group[0].key != key
            or key in builder.turn_round_fallbacks
            or any(hop.held is not None or hop.key not in approaches for hop in group)
            or any(
                port_order_plan_module._runs_opposite(t, h)
                for t in partners
                for h in group
            )
        ):
            continue
        sides = [approaches[hop.key].side for hop in group]
        (won, won_room), (mirror, mirror_room) = (
            score(group, sides),
            score(group, [-side for side in sides]),
        )
        tie = abs(won - mirror) <= SAME_Y_TOLERANCE and won_room == mirror_room
        rule = SideRule.TURN_ROUND if tie else SideRule.CORRIDOR
        assert {approaches[hop.key].rule for hop in group} == {rule}, key
        if tie:
            assert sides == [1] * len(group), key
            tied.append(tuple(hop.key for hop in group))
    assert tied == [
        (
            ("sec1__entry_left", "sec0__exit_left"),
            ("sec2__entry_right", "sec1__exit_right"),
        )
    ]


def _a_fan_carrier_keeps_its_slot(path: Path) -> None:
    """Every section station a fan plan carries holds the carrier's slot."""
    graph = _laid_out(path).graph
    if graph is None or graph._lane_plan is None:
        return
    lanes = graph._lane_plan.tracks.lanes
    moved = [
        (carrier.station_id, slot.line_id)
        for plan in graph.fan_plans
        if plan.owns_geometry
        for carrier in plan.offset_carriers
        if graph.stations[carrier.station_id].section_id in graph.sections
        and carrier.station_id not in graph.junction_ids
        for slot in carrier.assignments
        if (carrier.station_id, slot.line_id) in lanes
        and lanes[(carrier.station_id, slot.line_id)] != slot.slot
    ]
    assert moved == []


def test_the_record_is_immutable_and_survives_deepcopy() -> None:
    graph = _laid_out(TOPOLOGIES / "return_trunk_over_member_run.mmd").graph
    assert graph is not None and graph._lane_plan is not None
    plan = graph._lane_plan
    some_lane = next(iter(plan.tracks.lanes))
    with pytest.raises(TypeError):
        plan.tracks.lanes[some_lane] = 0  # type: ignore[index]
    with pytest.raises(TypeError):
        plan.port_orders.orders["x"] = None  # type: ignore[index]
    with pytest.raises(AttributeError):
        plan.far_sides.add(("x", "y", "z"))  # type: ignore[attr-defined]
    copied = deepcopy(graph)
    assert copied._lane_plan is plan
    assert deepcopy(plan) is plan


def test_the_record_and_dispatch_share_the_same_row_bypass_predicate() -> None:
    """The record's packed-cell same-row bypass eligibility and dispatch's are
    one structural predicate."""
    name = "packed_cell_same_row_bypass"
    callers = set()
    for module, tree in _src_modules():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                called = (
                    func.attr
                    if isinstance(func, ast.Attribute)
                    else getattr(func, "id", None)
                )
                if called == name:
                    callers.add(module)
    assert {
        "layout/port_order_plan.py",
        "layout/routing/inter_section_handlers.py",
    } <= callers


def _the_record_and_dispatch_agree_on_every_fan_out_junction(path: Path) -> None:
    """The record's fan-out test of a hop and dispatch's fan-out junction set
    name the same junctions."""
    graph = _laid_out(path).graph
    if graph is None:
        return
    fanouts = fanout_junction_ids(graph)
    assert {
        j for j in graph.junctions if graph.is_fanout_junction(j) != (j in fanouts)
    } == set()


# ---- screen conventions the record keeps


def _row_top_corridors(path: Path) -> int:
    """Check every ROW_TOP approach of *path*'s record; return how many."""
    graph = _laid_out(path).graph
    if graph is None or graph._lane_plan is None:
        return 0
    seen = 0
    for (entry_id, _), approach in graph._lane_plan.port_orders.approaches.items():
        if approach.rule is SideRule.ROW_TOP:
            port = graph.ports[entry_id]
            assert port.side is PortSide.LEFT
            assert graph.section_for_port(port).direction == "LR"
            assert approach.side == -1
            seen += 1
    return seen


def _the_row_top_corridor_is_dispatch_rule_21_scope(path: Path) -> None:
    """Only a LEFT entry of an LR section takes the row-top corridor: it is the
    packed-cell same-row bypass handler's own scope."""
    _row_top_corridors(path)


def test_the_row_top_corridor_is_dispatch_rule_21_scope() -> None:
    assert (
        _row_top_corridors(TOPOLOGIES / "samerow_bypass_over_top_flat_bundle.mmd") > 0
    )


def test_a_turned_peel_ranks_a_packed_cell_member_in_its_own_cell() -> None:
    """Read in a turned flow frame, a packed section not yet boxed keeps its
    rank inside its own grid cell's pack."""
    graph = _laid_out(TOPOLOGIES / "packed_cell_cellmate_bypass.mmd").graph
    assert graph is not None
    image = deepcopy(graph)
    members = next(m for m in image.cell_packs.values() if len(m) >= 2)
    ranked = []
    for section_id in members:
        section = image.sections[section_id]
        section.bbox_w = 0
        station = next(
            st for st in image.stations.values() if st.section_id == section_id
        )
        col, row = resolve_section_colrow(image, station)
        assert col is not None and row is not None
        rank = packed_section_visual_rank(image, section, col, row)
        ranked.append(rank)
        assert fan_ordering._section_order_coordinate(image, station, 1) == (
            row * (len(image.sections) + 1) + rank
        )
    assert max(ranked) > 0


def test_a_packed_cell_member_sits_at_its_own_slot() -> None:
    graph = _laid_out(TOPOLOGIES / "packed_cell_cellmate_bypass.mmd").graph
    assert graph is not None
    builder = port_order_plan_module.PortOrderBuilder(graph, _no_exits, _no_seams)
    packs = [m for m in graph.cell_packs.values() if len(m) >= 2]
    assert packs
    for members in packs:
        sections = [graph.sections[m] for m in members]
        by_box = sorted(sections, key=lambda s: s.bbox_x)
        centres = [builder.section_centre(s)[0] for s in by_box]
        assert centres == sorted(centres)
        assert len(set(centres)) == len(centres)


def test_screen_below_convention_by_travel() -> None:
    assert _convention_side(Direction.R) == 1
    assert _convention_side(Direction.D) == 1
    assert _convention_side(Direction.U) == 1
    assert _convention_side(Direction.L) == -1


def _loop_sources(graph: MetroGraph, helper: str, line_id: str) -> set[str]:
    """Every node *line_id* reaches back from *helper* through helpers."""
    section_id = graph.stations[helper].section_id
    found: set[str] = set()
    seen: set[str] = set()
    stack = [helper]
    while stack:
        node = stack.pop()
        if not is_bypass_v(node):
            found.add(node)
        elif node not in seen:
            seen.add(node)
            stack.extend(
                e.source
                for e in graph.edges_to(node)
                if e.line_id == line_id
                and graph.stations[e.source].section_id == section_id
            )
    return found


def _loop_keys(graph: MetroGraph) -> dict[tuple[str, str], set[str]]:
    """Each loop-borne ``(node, line)``, helper or loop-only flow-side
    single-line exit port, with its loop sources."""
    keys: dict[tuple[str, str], set[str]] = {}
    for helper in graph.stations:
        if not is_bypass_v(helper):
            continue
        for line_id in graph.station_lines(helper):
            sources = _loop_sources(graph, helper, line_id)
            keys[(helper, line_id)] = sources
            for edge in graph.edges_from(helper):
                port = graph.ports.get(edge.target)
                if (
                    edge.line_id == line_id
                    and port is not None
                    and not port.is_entry
                    and not _perpendicular(graph, edge.target)
                    and graph.station_lines(edge.target) == [line_id]
                    and all(e.source == helper for e in graph.edges_to(edge.target))
                ):
                    keys[(edge.target, line_id)] = sources
    return keys


def _off_source_lane(graph: MetroGraph) -> list[tuple[str, str, int, dict[str, int]]]:
    lanes = graph._lane_plan.tracks.lanes
    return [
        (node, line_id, lanes[(node, line_id)], at_sources)
        for (node, line_id), sources in sorted(_loop_keys(graph).items())
        if (
            at_sources := {
                source: lanes[(source, line_id)]
                for source in sorted(sources)
                if (source, line_id) in lanes
            }
        )
        and set(at_sources.values()) != {lanes[(node, line_id)]}
    ]


# ---- every corpus property, one layout per map


def _hold_every_property(
    path: Path,
    error: Abort | None,
    aborts: Mapping[str, Abort],
    properties: list[Callable[[Path], None]],
    *,
    extras: Mapping[Callable[[Path], None], list[Path]] | None = None,
    expected_failures: Mapping[Callable[[Path], None], Mapping[str, str]] | None = None,
) -> None:
    """Check that the map at *path* lays out, or raises *error* as *aborts*
    lists it, run every property on it, then fail naming each check that
    failed.

    A map ``extras`` lists under some properties is outside the corpus and
    runs those properties only.  ``expected_failures[property][rel]`` lists a
    property known to fail on the map at *rel*, with why: it must fail there,
    and holding is reported."""
    rel = _rel(path)
    failed = []
    listed = aborts.get(rel)
    if listed is None and error is not None:
        failed.append(f"lays out: aborts, unlisted: {error[0].__name__}: {error[1]}")
    elif listed is not None and (
        error is None or error[0] is not listed[0] or not error[1].startswith(listed[1])
    ):
        got = None if error is None else f"{error[0].__name__}: {error[1]}"
        failed.append(
            f"lays out: listed as aborting with {listed[0].__name__}: "
            f"{listed[1]!r}, got {got!r}"
        )
    owners = [p for p, maps in (extras or {}).items() if path in maps]
    for check in owners or properties:
        name = check.__name__.lstrip("_")
        reason = (expected_failures or {}).get(check, {}).get(rel)
        try:
            check(path)
        except Exception as exc:
            if reason is None:
                failed.append(f"{name}: {type(exc).__name__}: {exc}")
        else:
            if reason is not None:
                failed.append(f"{name}: listed as failing ({reason}), but holds")
    if failed:
        pytest.fail("\n\n".join(failed), pytrace=False)


def _corpus(extras: Mapping[Callable[[Path], None], list[Path]]) -> list[Path]:
    return [*CURATED, *sorted({p for maps in extras.values() for p in maps})]


def _every_loop_rides_its_source_lane(path: Path) -> None:
    graph = _laid_out(path).graph
    if graph is None or graph._lane_plan is None:
        return
    assert _off_source_lane(graph) == []


# ---- every decision names its rule


def _every_entry_names_its_rule(path: Path) -> None:
    """Every lane, offset, crossing and port order the record seals carries
    the rule that decided it, and the value its reason ends on is the value
    recorded."""
    graph = _laid_out(path).graph
    if graph is None or graph._lane_plan is None:
        return
    plan = graph._lane_plan
    tracks = plan.tracks
    assert set(tracks.lanes) <= set(tracks.why)
    assert {key for key in tracks.why if key not in tracks.lanes} <= {
        (port_id, lid)
        for port_id in graph.ports
        if _perpendicular(graph, port_id)
        for lid in graph.station_lines(port_id)
    }
    assert {key: tracks.why[key].final for key in tracks.lanes} == dict(tracks.lanes)
    assert {
        port_id: {lid: why.final for lid, why in laid.items()}
        for port_id, laid in tracks.perpendicular_why.items()
    } == {port_id: dict(offsets) for port_id, offsets in tracks.perpendicular.items()}
    for why in [
        *tracks.why.values(),
        *(why for laid in tracks.perpendicular_why.values() for why in laid.values()),
    ]:
        for decision in why.decisions():
            assert isinstance(decision.rule, LaneRule)
            assert all(isinstance(step.rule, LaneRule) for step in decision.then)
    assert dict(tracks.fan_seams) == {
        key: why.final
        for key, why in tracks.why.items()
        if any(d.rule is LaneRule.FAN_SEAM for d in why.decisions())
    }
    for order in plan.port_orders:
        assert isinstance(order.rule, OrderRule)
        if order.lines is None:
            assert order.rule is OrderRule.UNDECIDED and not order.pairs
            continue
        assert order.rule is not OrderRule.UNDECIDED
        assert all(isinstance(pair, PairWhy) for pair in order.pairs)
        if order.rule in (OrderRule.EXIT_LANES, OrderRule.SEAM_LANES):
            assert len(order.lanes) == len(order.lines)


def _no_decision_reads_round_to_itself(path: Path) -> None:
    """Following the nodes each lane and offset reads never leads back to
    it: a perpendicular port's offset is decided apart from its lane."""
    graph = _laid_out(path).graph
    if graph is None or graph._lane_plan is None:
        return
    tracks = graph._lane_plan.tracks
    assert read_cycles(graph, tracks.why, tracks.perpendicular_why) == []


def _every_label_has_its_witness(path: Path) -> None:
    """Each recorded reason's read supports it, by facts the record and the
    laid-out graph state apart from the planner (see ``lane_witnesses``)."""
    graph = _laid_out(path).graph
    if graph is None or graph._lane_plan is None:
        return
    assert witness_failures(graph, graph._lane_plan) == []


RECORD_PROPERTIES: list[Callable[[Path], None]] = [
    _every_sealed_record_is_total,
    _every_entry_names_its_rule,
    _no_decision_reads_round_to_itself,
    _every_label_has_its_witness,
    _the_record_matches_its_pinned_digest,
    _the_corridor_stage_leaves_the_record_unchanged,
    _no_two_coexisting_lines_share_a_lane,
    _no_seam_changes_a_bundle_order,
    _a_straight_seam_keeps_its_lines_level,
    _the_seam_lanes_are_the_track_lanes,
    _a_born_line_leaves_on_its_consumers_side,
    _a_born_line_takes_the_side_it_turns_off_to,
    _a_perpendicular_port_carries_its_column,
    _a_multi_consumer_perpendicular_entry_keeps_each_turn_side,
    _a_bypass_parting_at_its_entry_lies_outermost,
    _a_corridor_side_is_a_same_axis_u_turn,
    _linked_bypass_u_turns_take_opposite_screen_sides,
    _a_fan_carrier_keeps_its_slot,
    _the_record_and_dispatch_agree_on_every_fan_out_junction,
    _the_row_top_corridor_is_dispatch_rule_21_scope,
    _every_loop_rides_its_source_lane,
]
# Per property, maps outside the corpus it alone reads.
RECORD_EXTRAS: dict[Callable[[Path], None], list[Path]] = {
    _linked_bypass_u_turns_take_opposite_screen_sides: [
        ROOT / "tests" / "data" / "canvas_placement" / "f8401678.mmd"
    ],
}

# Per map whose layout aborts, its exception type and message start.
LAYOUT_ABORTS: dict[str, Abort] = {
    **{
        _rel(p): (ValueError, "This looks like raw Nextflow DAG output")
        for p in sorted((FIXTURES / "nextflow").glob("*.mmd"))
    },
    **PROBE_LAYOUT_ABORTS,
}


@corpus_check(_corpus(RECORD_EXTRAS))
def test_every_record_property_holds(path: Path) -> None:
    """The map lays out, or aborts as ``LAYOUT_ABORTS`` lists, and every
    property in ``RECORD_PROPERTIES`` holds of its one layout."""
    _hold_every_property(
        path,
        _laid_out(path).error,
        LAYOUT_ABORTS,
        RECORD_PROPERTIES,
        extras=RECORD_EXTRAS,
    )


def _relabelled(plan: LanePlan, swaps: Mapping[tuple[str, str], LaneRule]) -> LanePlan:
    whys = dict(plan.tracks.why)
    for key, rule in swaps.items():
        whys[key] = replace(whys[key], rule=rule)
    return replace(plan, tracks=replace(plan.tracks, why=whys))


def _laid_plan(name: str) -> tuple[MetroGraph, LanePlan]:
    path = ROOT / "examples" / name
    graph = _laid_out(path).graph
    assert graph is not None and graph._lane_plan is not None
    return graph, graph._lane_plan


def test_a_near_miss_label_fails_its_witness() -> None:
    """Swapping a reason for the rule nearest it is caught at that entry
    and nowhere else: the witnesses tell apart the rules they check."""
    graph, plan = _laid_plan("topologies/bottom_entry_two_feeders_own_lanes.mmd")
    swaps = {
        ("align", "bam"): (LaneRule.FILL_PAST, LaneRule.RUN_FLOOR),
        ("align", "dedup"): (LaneRule.RUN_FLOOR, LaneRule.FILL_PAST),
        ("stats__entry_left", "counts"): (LaneRule.SEAM_PIN, LaneRule.SEAM_FILL),
        ("pca", "bam"): (LaneRule.BUNDLE_KEEP, LaneRule.PART_KEEP),
    }
    assert {key: plan.tracks.why[key].rule for key in swaps} == {
        key: was for key, (was, _now) in swaps.items()
    }
    wrong = _relabelled(plan, {key: now for key, (_was, now) in swaps.items()})
    assert sorted(witness_failures(graph, wrong)) == sorted(
        f"{now.name}: {key} reads {plan.tracks.why[key].read}"
        for key, (_was, now) in swaps.items()
    )

    graph, plan = _laid_plan("rnaseq_sections.mmd")
    swaps = {
        ("genome_align__exit_right", "star_rsem"): LaneRule.BUNDLE_KEEP,
        ("fastp", "star_salmon"): LaneRule.RUN_FLOOR,
    }
    assert [plan.tracks.why[key].rule for key in swaps] == [
        LaneRule.PART_KEEP,
        LaneRule.FILL_PAST,
    ]
    assert sorted(witness_failures(graph, _relabelled(plan, swaps))) == sorted(
        f"{now.name}: {key} reads {plan.tracks.why[key].read}"
        for key, now in swaps.items()
    )

    graph, plan = _laid_plan("topologies/convergence_sink_above.mmd")
    key = ("s1", "upper")
    assert plan.tracks.why[key].rule is LaneRule.SEAM_FILL
    assert witness_failures(graph, _relabelled(plan, {key: LaneRule.SEAM_PIN})) == [
        f"SEAM_PIN: {key} reads {plan.tracks.why[key].read}"
    ]


def test_every_line_a_drop_shifts_reads_the_drops_that_set_the_shift() -> None:
    """One shift moves every line of a perpendicular entry, so each line's
    move reads the exits whose drops set it, whether that line drops or not."""
    graph = _laid_out(
        FIXTURES / "regressions" / "perp_entry_column_straight_drop.mmd"
    ).graph
    assert graph is not None and graph._lane_plan is not None
    laid = graph._lane_plan.tracks.perpendicular_why["sec4__entry_top"]
    assert {
        lid: [s.read for s in why.then if s.rule is LaneRule.PERPENDICULAR_DROP]
        for lid, why in laid.items()
    } == {"l0": [("sec3__exit_bottom",)], "l1": [("sec3__exit_bottom",)]}
    assert LaneRule.PERPENDICULAR_DROP in READING_RULES


def test_a_bundle_pair_and_a_lateral_pair_fail_each_others_witness() -> None:
    graph, plan = _laid_plan("topologies/bottom_entry_two_feeders_own_lanes.mmd")
    orders = dict(plan.port_orders.orders)
    lateral = orders["classify__entry_bottom"]
    bundle = orders["normalize__entry_bottom"]
    assert [p.rule for p in lateral.pairs] == [OrderRule.LATERAL]
    assert [p.rule for p in bundle.pairs] == [OrderRule.BUNDLE]
    orders[lateral.port_id] = replace(
        lateral, pairs=(replace(lateral.pairs[0], rule=OrderRule.BUNDLE),)
    )
    orders[bundle.port_id] = replace(
        bundle, pairs=(replace(bundle.pairs[0], rule=OrderRule.LATERAL),)
    )
    wrong = replace(plan, port_orders=replace(plan.port_orders, orders=orders))
    assert witness_failures(graph, plan) == []
    assert sorted(witness_failures(graph, wrong)) == sorted(
        f"{now.name}: {order.port_id} {a} {b} reads {order.pairs[0].via}"
        for order, now in ((lateral, OrderRule.BUNDLE), (bundle, OrderRule.LATERAL))
        for a, b in [order.lines]
    )


def test_an_offset_keyed_with_its_ports_lane_reads_in_a_circle() -> None:
    """Were a perpendicular port's offset recorded under its lane's key, a
    column node reading the port's lane would read the offset that reads the
    column node: the separate offset record is what keeps the reads
    acyclic."""
    graph, plan = _laid_plan("rnaseq_sections.mmd")
    tracks = plan.tracks
    assert read_cycles(graph, tracks.why, tracks.perpendicular_why) == []
    merged = {
        **tracks.why,
        **{
            (port_id, lid): why
            for port_id, laid in tracks.perpendicular_why.items()
            for lid, why in laid.items()
        },
    }
    cycles = read_cycles(graph, merged, {})
    assert {frozenset(c) for c in cycles} >= {
        frozenset({("qc_report__entry_top", "hisat2"), ("rseqc", "hisat2")})
    }


if __name__ == "__main__":
    _write_record_digests()
