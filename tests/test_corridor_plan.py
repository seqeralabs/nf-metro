"""The corridor plan: each connection's corridor path, decided once per layout.

A layout decides in two stages: the lane plan at the close of 6.12 and, at
the corridor stage that closes each positioning pass, every inter-section
connection's corridor path.  These tests pin that nothing reads a path before
its stage, that each pass decides once from its finished placement, that the
render routes the placement the paths were decided from, and that dispatch
and every handler take the corridor the path holds rather than choosing again.
"""

from __future__ import annotations

import ast
import warnings
from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import replace
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple

import pytest
from conftest import vertical_legs
from corpus_sweep import CORRIDOR_REDECISIONS, corpus_check, corpus_observed_render

from nf_metro.layout import engine as engine_module
from nf_metro.layout.corridor_plan import (
    CorridorLevel,
    CorridorPlan,
    CorridorPlanNotDecided,
    CorridorShape,
    start_corridor_plan,
)
from nf_metro.layout.geometric_bypass import _evaluate
from nf_metro.layout.pass_metrics import graph_radius_context
from nf_metro.layout.phases._common import _section_interior_crossings
from nf_metro.layout.phases.guards import _ensure_pass_c_inputs
from nf_metro.layout.phases.off_track import _line_crossed_file_icon_sinks
from nf_metro.layout.routing import inter_section_handlers as handlers
from nf_metro.layout.routing.common import Direction, _v_segment_crosses_other_section
from nf_metro.layout.routing.context import build_active_routing_context
from nf_metro.layout.routing.families import RouteFamilyId
from nf_metro.layout.routing.offsets import compute_station_offsets
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import MetroGraph

ROOT = Path(__file__).resolve().parent.parent
TOPOLOGIES = ROOT / "examples" / "topologies"
FIXTURES = ROOT / "tests" / "fixtures"


def _lay_out(path: Path) -> MetroGraph:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = parse_metro_mermaid(path.read_text())
        engine_module.compute_layout(graph)
    return graph


@cache
def _laid_out_once(path: Path) -> MetroGraph:
    return _lay_out(path)


def _laid_out(path: Path) -> MetroGraph:
    """A copy of *path*'s layout, which each test may rebind the plan of."""
    return deepcopy(_laid_out_once(path))


def _unlaid(path: Path = ROOT / "examples" / "rnaseq_sections.mmd") -> MetroGraph:
    return parse_metro_mermaid(path.read_text())


# ---- one owner per decision

_LAYOUT = ROOT / "src" / "nf_metro" / "layout"

_DECIDER_ONLY: dict[str, frozenset[str]] = {
    "_match_inter_section_rule": frozenset({"corridor_paths"}),
    "canonical_family_id": frozenset({"owns_residual"}),
    "_fan_column_is_shared": frozenset({"fan_turns"}),
    "_right_entry_cross_row_shape": frozenset({"<module>"}),
    "_left_entry_shape": frozenset({"<module>", "_packed_cell_same_row_shape"}),
    "_left_entry_kind": frozenset({"_left_entry_shape", "_takes_left_entry_corridor"}),
    "_packed_cell_same_row_shape": frozenset({"<module>"}),
    "_cellmate_gap_shape": frozenset({"<module>"}),
    "_right_entry_wrap_shape": frozenset({"<module>"}),
    "_perp_exit_drops_aligned": frozenset({"<module>"}),
    "_perp_exit_over_shape": frozenset({"<module>"}),
    "_perp_entry_riser_shape": frozenset({"choose_riser", "_merge_entry_riser_shape"}),
    "_below_shape": frozenset({"_left_entry_shape", "_merge_below_shape"}),
    "_merge_trunk_lacks_left_channel": frozenset({"<module>"}),
    "_left_exit_right_entry_step_is_clear": frozenset({"_right_entry_cross_row_shape"}),
    "_right_entry_drop_in_is_clear": frozenset(
        {
            "_right_entry_cross_row_shape",
            "_right_entry_corridor_drop_in_is_clear",
            "check_right_entry_drop_in_when_clear",
        }
    ),
    "_right_entry_corridor_drop_in_is_clear": frozenset(
        {"_right_entry_wrap_shape", "check_right_entry_corridor_descent_no_jog"}
    ),
    "_right_entry_gap_above_is_clear": frozenset({"_right_entry_cross_row_shape"}),
    "_left_entry_gap_above_is_clear": frozenset({"_left_entry_kind"}),
    "_left_entry_band_hop_is_clear": frozenset({"_left_entry_kind"}),
    "_corridor_is_viable": frozenset(
        {"_left_entry_kind", "_merge_entry_route_kind", "_fan_has_corridor_sibling"}
    ),
    "_packed_cell_handoff_is_clear": frozenset({"_packed_cell_same_row_shape"}),
    "_left_entry_over_top_is_clear": frozenset({"_packed_cell_same_row_shape"}),
    "_top_entry_side_fan_traverse_is_clear": frozenset({"_perp_entry_riser_shape"}),
    "_entry_wrap_riser_shape": frozenset({"_perp_entry_riser_shape"}),
    "_descent_rightward_clearable_pierce": frozenset({"_below_shape"}),
    "bypass_route": frozenset({"<module>", "_takes_left_entry_corridor"}),
    "merge_entry_route": frozenset({"_takes_merge_entry_kind"}),
    "bottom_exit_junction_route": frozenset({"<module>"}),
    "_bypass_runs_on_own_track": frozenset({"_bypass_level"}),
    "_bypass_level": frozenset(
        {"<module>", "_u_level", "_merge_trunk_level", "_packed_cell_same_row_shape"}
    ),
    "_merge_branch_level": frozenset({"<module>"}),
    "_perp_entry_source_beyond_channel": frozenset({"_perp_entry_level"}),
    "_perp_entry_level": frozenset(
        {"choose_level", "_perpendicular_entry_stair_level"}
    ),
}
"""Each corridor decision's classifier or predicate, with every function that
may name it: the decider and its choosers (``<module>`` for the rule and
chooser tables), the named invariant oracles, and the stated residual
``_fan_has_corridor_sibling``, which asks a sibling's corridor for a seat
anchor."""


def _referrers(names: frozenset[str]) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {name: set() for name in names}
    for path in _LAYOUT.rglob("*.py"):
        if "inactive" in path.parts:
            continue
        scope: list[str] = []

        def visit(node: ast.AST) -> None:
            is_def = isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            if is_def:
                scope.append(node.name)
            name = (
                node.id
                if isinstance(node, ast.Name)
                else node.attr
                if isinstance(node, ast.Attribute)
                else None
            )
            if name in found:
                found[name].add(scope[-1] if scope else "<module>")
            for child in ast.iter_child_nodes(node):
                visit(child)
            if is_def:
                scope.pop()

        visit(ast.parse(path.read_text()))
    return found


def test_each_corridor_decision_is_made_by_the_decider_only() -> None:
    referrers = _referrers(frozenset(_DECIDER_ONLY))
    assert {
        name: sorted(seen - _DECIDER_ONLY[name])
        for name, seen in referrers.items()
        if not seen <= _DECIDER_ONLY[name]
    } == {}


# ---- lifetime


def test_a_path_read_before_the_corridor_stage_raises() -> None:
    graph = _unlaid()
    with graph_radius_context(graph):
        ctx = build_active_routing_context(graph, None)
    edge = next(
        e
        for e in graph.edges
        if handlers.is_inter_section_edge(e, *graph.edge_endpoints(e), ctx)
    )
    with pytest.raises(CorridorPlanNotDecided):
        handlers.classify_inter_section_family(edge, *graph.edge_endpoints(edge), ctx)


@pytest.mark.parametrize(
    "probe",
    [
        lambda g: _line_crossed_file_icon_sinks(g),
        lambda g: _section_interior_crossings(
            g, own=True, inset=0.0, routes=None, offsets=None
        ),
        lambda g: _evaluate(g),
        lambda g: _ensure_pass_c_inputs(g, None, None, validate_final_geometry=True),
    ],
    ids=["file-icon-sinks", "section-interior", "geometric-bypass", "final-guards"],
)
def test_a_routing_probe_does_not_swallow_an_undecided_read(
    probe: Callable[[MetroGraph], object],
) -> None:
    """A probe that tolerates a routing failure raises a read before the
    corridor stage: that read is a stage-order defect, not a failure."""
    graph = _laid_out(ROOT / "examples" / "rnaseq_sections.mmd")
    start_corridor_plan(graph)
    with pytest.raises(CorridorPlanNotDecided):
        probe(graph)


def test_a_new_pass_forgets_the_previous_passs_paths() -> None:
    graph = _laid_out(ROOT / "examples" / "rnaseq_sections.mmd")
    plan = graph._corridor_plan
    assert plan is not None
    trial = deepcopy(graph)
    assert trial._corridor_plan is plan
    start_corridor_plan(trial)
    assert trial._corridor_plan is None
    assert graph._corridor_plan is plan


def test_each_pass_decides_its_paths_once_after_its_placement() -> None:
    """Every positioning pass decides its own paths, after its last stage:
    no stage completes in a pass once its paths are decided."""
    passes: list[list[int]] = []
    real_layout = engine_module._layout_once
    real_decide = handlers.decide_corridor_paths

    def layout_once(graph: MetroGraph, **kwargs: object) -> None:
        passes.append([])
        real_layout(graph, **kwargs)  # type: ignore[arg-type]
        passes[-1].append(len(graph._stages_completed))

    def decide(graph: MetroGraph) -> None:
        assert graph._corridor_plan is None
        passes[-1].append(len(graph._stages_completed))
        real_decide(graph)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(engine_module, "_layout_once", layout_once)
        mp.setattr(handlers, "decide_corridor_paths", decide)
        _lay_out(ROOT / "examples" / "inactive_lines.mmd")

    assert len(passes) > 1
    assert all(len(seen) == 2 and seen[0] == seen[1] for seen in passes), passes


_PINNED = [
    TOPOLOGIES / "convergence_stacked_sink.mmd",
    ROOT / "examples" / "diagonal_labels.mmd",
    TOPOLOGIES / "packed_cell_cellmate_bypass_entry_y.mmd",
    TOPOLOGIES / "packed_cell_cellmate_bypass_cross_row.mmd",
    TOPOLOGIES / "bottom_entry_two_feeders_own_lanes.mmd",
    TOPOLOGIES / "route_around_far_column_top_entry.mmd",
    TOPOLOGIES / "corridor_narrow_gap_fallback.mmd",
    TOPOLOGIES / "riboseq_fold_two_dir_entry.mmd",
    FIXTURES / "curve_invariant_repros" / "stacked_wrap_fan_nesting.mmd",
]


@pytest.mark.parametrize("path", _PINNED, ids=lambda p: p.stem)
def test_the_decider_reads_no_path(path: Path) -> None:
    """Deciding again from the finished layout with no plan in place decides
    the same paths: the decider never reads one."""
    graph = _laid_out(path)
    plan = graph._corridor_plan
    assert plan is not None and plan.paths
    graph._corridor_plan = None
    handlers.decide_corridor_paths(graph)
    assert graph._corridor_plan is not None
    assert graph._corridor_plan.paths == plan.paths


# ---- the render routes the placement the paths were decided from

_RENDERED = (
    *sorted((ROOT / "examples").rglob("*.mmd")),
    *sorted(FIXTURES.rglob("*.mmd")),
    *sorted(FIXTURES.rglob("*.metro")),
)


@corpus_check(_RENDERED)
def test_the_render_draws_and_redecides_every_path(path: Path) -> None:
    """Every routing context the render builds decides each connection's path
    again as the corridor stage did, and the render draws each connection in
    its path's family."""
    observed = corpus_observed_render(path)
    found = CORRIDOR_REDECISIONS[path]
    if found.plan is None:
        pytest.skip("no corridor plan routed")
    assert found.differing == []
    if observed is None:
        return
    drawn = {
        (m.source.station_id, m.target.station_id, m.line_id): m.family_id
        for m in observed.route_plan.members
        if m.family_id is not None
    }
    assert {
        key: (path.family, drawn[key])
        for key, path in found.plan.paths.items()
        if key in drawn and drawn[key] is not path.family
    } == {}


# ---- every corridor choice is the path's


def _horizontal_ys(points: Sequence[tuple[float, float]]) -> list[float]:
    return [
        a[1]
        for a, b in zip(points, points[1:])
        if abs(a[1] - b[1]) < 0.5 and abs(a[0] - b[0]) > 0.5
    ]


class _Drawn(NamedTuple):
    points: Sequence[tuple[float, float]]
    graph: MetroGraph
    box: tuple[float, float, float, float]
    """The target section's box: left, top, right, bottom."""


_DECIDED = object()


def _route_with(
    path: Path,
    key: str,
    shape: CorridorShape | None | object = _DECIDED,
    fan_turns: dict[Direction, CorridorShape] | None = None,
    level: CorridorLevel | None | object = _DECIDED,
) -> _Drawn:
    """The route *key* draws when its path holds *shape* (and *fan_turns*,
    and *level*)."""
    graph = _laid_out(path)
    source, target, line_id = key.split("|")
    plan = graph._corridor_plan
    assert plan is not None
    decided = plan.paths[(source, target, line_id)]
    overridden = decided
    if shape is not _DECIDED:
        overridden = replace(overridden, shape=shape)
    if level is not _DECIDED:
        overridden = replace(overridden, level=level)
    if fan_turns is not None:
        overridden = replace(overridden, fan_turns=MappingProxyType(fan_turns))
    graph._corridor_plan = CorridorPlan(
        {**plan.paths, (source, target, line_id): overridden}
    )
    with graph_radius_context(graph):
        ctx = build_active_routing_context(graph, compute_station_offsets(graph))
        edge = ctx.edge_by_key[(source, target, line_id)]
        src, tgt = graph.edge_endpoints(edge)
        route = handlers._route_inter_section(
            edge, src, tgt, ctx, planned_family_id=decided.family
        )
    assert route is not None and tgt.section_id is not None
    sec = graph.sections[tgt.section_id]
    box = (sec.bbox_x, sec.bbox_y, sec.bbox_x + sec.bbox_w, sec.bbox_y + sec.bbox_h)
    return _Drawn(route.points, graph, box)


def _traverse_ys(d: _Drawn) -> list[float]:
    """The Y of every horizontal run after the lead-out from the source."""
    return _horizontal_ys(d.points)[1:]


def _runs_above(d: _Drawn) -> bool:
    ys = _traverse_ys(d)
    return any(y < d.box[1] for y in ys) and not any(y > d.box[3] for y in ys)


def _runs_below(d: _Drawn) -> bool:
    ys = _traverse_ys(d)
    return any(y > d.box[3] for y in ys) and not any(y < d.box[1] for y in ys)


def _one_vertical(d: _Drawn) -> bool:
    return len(vertical_legs(d.points)) == 1


def _two_verticals(d: _Drawn) -> bool:
    return len(vertical_legs(d.points)) == 2


def _enters_from_below(d: _Drawn) -> bool:
    return d.points[-2][1] > d.box[3]


def _drops_in_from_above(d: _Drawn) -> bool:
    return d.points[-2][1] < d.box[1]


def _rises_right_of(d: _Drawn) -> bool:
    return any(x > d.box[2] for x, _lo, _hi in vertical_legs(d.points))


def _rises_left_of(d: _Drawn) -> bool:
    return any(x < d.box[0] for x, _lo, _hi in vertical_legs(d.points))


def _descent_clears_boxes(d: _Drawn) -> bool:
    x, lo, hi = vertical_legs(d.points)[0]
    return not _v_segment_crosses_other_section(d.graph, x, lo, hi, set())


def _descent_pierces_a_box(d: _Drawn) -> bool:
    return not _descent_clears_boxes(d)


def _traverses_at_its_source(d: _Drawn) -> bool:
    return _one_vertical(d) and abs(d.points[1][1] - d.points[0][1]) < 0.5


def _staircase(d: _Drawn) -> bool:
    return _two_verticals(d)


_CHOICES = [
    pytest.param(
        TOPOLOGIES / "convergence_stacked_sink.mmd",
        "aux__exit_right|repeats__entry_right|main",
        (CorridorShape.GAP_ABOVE, _runs_above),
        (CorridorShape.AROUND_BELOW, _runs_below),
        id="right-entry-from-above",
    ),
    pytest.param(
        ROOT / "examples" / "diagonal_labels.mmd",
        "preprocessing__exit_right|variant_calling__entry_left|germline",
        (CorridorShape.WRAP, _runs_above),
        (CorridorShape.BELOW, _runs_below),
        id="left-entry-from-right",
    ),
    pytest.param(
        TOPOLOGIES / "packed_cell_cellmate_bypass_entry_y.mmd",
        "__junction_alignment__exit_right|quantification__entry_left|riboseq",
        (CorridorShape.OVER_TOP, _runs_above),
        (CorridorShape.BELOW, _runs_below),
        id="packed-same-row",
    ),
    pytest.param(
        TOPOLOGIES / "packed_cell_cellmate_bypass_cross_row.mmd",
        "__junction_quant__exit_right|sink__entry_left|b",
        (CorridorShape.CELLMATE_GAP, _one_vertical),
        (CorridorShape.U_BYPASS, _two_verticals),
        id="cellmate-gap",
    ),
    pytest.param(
        TOPOLOGIES / "convergence_stacked_sink.mmd",
        "__junction_prep__exit_right|merge_pt__entry_right|main",
        (CorridorShape.STAGED_WRAP, _two_verticals),
        (CorridorShape.DROP_IN, _one_vertical),
        id="right-entry-wrap",
    ),
    pytest.param(
        TOPOLOGIES / "bottom_entry_two_feeders_own_lanes.mmd",
        "trim__exit_top|normalize__entry_bottom|bam",
        (CorridorShape.ENTRY_SIDE_CROSSING, _enters_from_below),
        (CorridorShape.STRAIGHT_IN, _drops_in_from_above),
        id="perp-exit-over",
    ),
    pytest.param(
        TOPOLOGIES / "route_around_far_column_top_entry.mmd",
        "novel_transcripts__exit_right|orf_calling__entry_top|rnaseq",
        (CorridorShape.RISER_RIGHT, _rises_right_of),
        (CorridorShape.RISER_LEFT, _rises_left_of),
        id="perp-entry-riser",
    ),
    pytest.param(
        TOPOLOGIES / "riboseq_fold_two_dir_entry.mmd",
        "__junction_quantification__exit_right|orf_calling__entry_top|ribo",
        (CorridorShape.SIDE_FAN_TRAVERSE, _traverses_at_its_source),
        (CorridorShape.NO_RISER, _staircase),
        id="perp-entry-side-fan",
    ),
    pytest.param(
        TOPOLOGIES / "corridor_narrow_gap_fallback.mmd",
        "source__exit_right|target__entry_left|b",
        (CorridorShape.BELOW_PAST_STACK, _descent_clears_boxes),
        (CorridorShape.BELOW, _descent_pierces_a_box),
        id="loop-below-descent",
    ),
]


@pytest.mark.parametrize(("path", "key", "decided", "other"), _CHOICES)
def test_each_corridor_choice_is_the_paths(
    path: Path,
    key: str,
    decided: tuple[CorridorShape, Callable[[_Drawn], bool]],
    other: tuple[CorridorShape, Callable[[_Drawn], bool]],
) -> None:
    """The layout decides *decided*'s corridor; a path holding the other one
    makes the handler draw that one instead, because the handler takes its
    corridor from the path rather than choosing it."""
    graph = _laid_out(path)
    plan = graph._corridor_plan
    assert plan is not None
    assert plan.paths[tuple(key.split("|"))].shape is decided[0]
    for shape, holds in (decided, other):
        assert holds(_route_with(path, key, shape)), shape


def _route_vertical_count(n: int) -> Callable[[_Drawn], bool]:
    return lambda d: len(vertical_legs(d.points)) == n


_LEVEL_CHOICES = [
    pytest.param(
        ROOT / "examples" / "showcase" / "seqinspector.mmd",
        "__junction_fastq_files__exit_right|multiqc__entry_left|fastq_files",
        (CorridorLevel.OWN_TRACK, _route_vertical_count(1)),
        (None, _route_vertical_count(2)),
        id="bypass-own-track",
    ),
    pytest.param(
        FIXTURES
        / "curve_invariant_repros"
        / "bt_bottom_entry_source_beyond_channel.mmd",
        "z2__exit_right|z3__entry_bottom|m0",
        (CorridorLevel.OWN_TRACK, _route_vertical_count(1)),
        (None, _route_vertical_count(2)),
        id="perp-entry-own-track",
    ),
    pytest.param(
        ROOT / "examples" / "topologies" / "left_exit_fan_perp_entry_landing.mmd",
        "a__exit_left|b__entry_top|g",
        (CorridorLevel.STRAIGHT_DROP, _route_vertical_count(1)),
        (None, _route_vertical_count(2)),
        id="perp-entry-straight-drop",
    ),
]


@pytest.mark.parametrize(("path", "key", "decided", "other"), _LEVEL_CHOICES)
def test_each_level_is_the_paths(
    path: Path,
    key: str,
    decided: tuple[CorridorLevel | None, Callable[[_Drawn], bool]],
    other: tuple[CorridorLevel | None, Callable[[_Drawn], bool]],
) -> None:
    """The layout decides the level a hop leaves its source on; a path holding
    the other level makes the handler draw that one instead."""
    graph = _laid_out(path)
    plan = graph._corridor_plan
    assert plan is not None
    assert plan.paths[tuple(key.split("|"))].level is decided[0]
    for level, holds in (decided, other):
        assert holds(_route_with(path, key, level=level)), level


def test_a_trunk_rises_to_its_channel_where_its_path_says() -> None:
    """A U-shaped trunk leaving below its channel takes its first channel as a
    rise because its path holds :attr:`CorridorLevel.RISE`, not because its
    handler compares the trunk with the source."""
    path = FIXTURES / "regressions" / "cohort_pinned_member_past_fixed_lane.mmd"
    key = ("__junction_z1__exit_right", "__merge_z3__entry_left__m1", "m1")
    graph = _laid_out(path)
    plan = graph._corridor_plan
    assert plan is not None
    assert plan.paths[key].level is CorridorLevel.RISE
    with graph_radius_context(graph):
        ctx = build_active_routing_context(graph, compute_station_offsets(graph))
        edge = ctx.edge_by_key[key]
        facts = handlers._build_inter_facts(edge, *graph.edge_endpoints(edge), ctx)
        shape = facts.merge_trunk_shape

        def first_channel(level: CorridorLevel | None) -> Direction:
            return handlers._bypass_geometry_at(facts, shape, level).gap1_vertical

        assert first_channel(CorridorLevel.RISE) is Direction.U
        assert first_channel(None) is Direction.D


_FAN_BRANCH = (
    FIXTURES / "curve_invariant_repros" / "stacked_wrap_fan_nesting.mmd",
    "__junction_t__exit_right|u__entry_left|a",
)


def test_a_fan_branch_turns_where_its_path_says() -> None:
    """A junction fan branch the layout turns through its fan's shared corner
    column turns beside its source when its path says so instead."""
    path, key = _FAN_BRANCH
    graph = _laid_out(path)
    plan = graph._corridor_plan
    assert plan is not None
    decided = plan.paths[tuple(key.split("|"))]
    assert decided.fan_turns is not None
    assert decided.fan_turns[Direction.R] is CorridorShape.FAN_CORNER
    source_x = graph.stations[key.split("|")[0]].x

    def riser_x(turn: CorridorShape) -> float:
        drawn = _route_with(
            path, key, decided.shape, {**decided.fan_turns, Direction.R: turn}
        )
        return vertical_legs(drawn.points)[0][0] - source_x

    assert riser_x(CorridorShape.FAN_CORNER) > riser_x(CorridorShape.BESIDE_SOURCE) > 0


def test_dispatch_reads_the_paths_family() -> None:
    graph = _laid_out(ROOT / "examples" / "rnaseq_sections.mmd")
    plan = graph._corridor_plan
    assert plan is not None
    with graph_radius_context(graph):
        ctx = build_active_routing_context(graph, compute_station_offsets(graph))
    key, decided = next(iter(plan.paths.items()))
    other = next(f for f in RouteFamilyId if f is not decided.family)
    graph._corridor_plan = CorridorPlan(
        {**plan.paths, key: replace(decided, family=other)}
    )
    edge = ctx.edge_by_key[key]
    assert (
        handlers.classify_inter_section_family(edge, *graph.edge_endpoints(edge), ctx)
        is other
    )
