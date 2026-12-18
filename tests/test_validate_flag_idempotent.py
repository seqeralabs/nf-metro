"""The ``validate`` flag of ``compute_layout`` is observational (#518).

``compute_layout(graph, validate=True)`` must produce *identical* final
station geometry to ``compute_layout(graph, validate=False)``.  The flag is
supposed to add invariant checks only; it must never perturb the layout.

A regression here was caused by ``_run_pass_c_guards`` calling
``route_edges``, whose diagonal-centring pass mutates ``Station.x`` in
place.  Run mid-pipeline under ``validate=True``, that mutation changed the
input to later stages, splitting same-column stations (e.g. ``gatk`` and
``deepvariant`` in ``variant_calling.mmd``).  The fix makes the guard
snapshot/restore station state so it stays non-mutating.

The render path (``render_svg``) runs with ``validate=False``, so the
perturbed geometry never shipped, but it blocked adding tight runtime
column/alignment guards (they fired on the ``validate=True`` artifact).
"""

from __future__ import annotations

import inspect
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from conftest import PROBE_LAYOUT_ABORTS, content_corpus, corpus_params
from test_lane_plan import CURATED, ROOT, Abort, _abort

import nf_metro.layout.lane_plan as lane_plan_module
from nf_metro.convert import convert_nextflow_dag
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.lane_plan import LanePlan
from nf_metro.layout.phases.guards import (
    LayoutInvariantError,
    PhaseInvariantError,
    SettledRouteValidationError,
    assert_render_layout_invariants,
)
from nf_metro.layout.routing import compute_station_offsets, route_edges
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import MetroGraph

CORPUS = content_corpus()
_CORPUS_PATHS = {path for _fid, path, _nf in CORPUS}
SEALED_CORPUS = CORPUS + [
    (f"curated/{p.relative_to(ROOT).with_suffix('')}", p, False)
    for p in CURATED
    if p not in _CORPUS_PATHS
]


def _parsed(path: Path, is_nextflow: bool) -> MetroGraph:
    text = path.read_text()
    if is_nextflow:
        text = convert_nextflow_dag(text)
    graph = parse_metro_mermaid(text)
    graph.source_dir = str(path.parent)
    return graph


def _layout(path: Path, is_nextflow: bool, *, validate: bool) -> MetroGraph:
    graph = _parsed(path, is_nextflow)
    compute_layout(graph, validate=validate)
    return graph


_SETTLED_FINAL = "the settled layout violates final invariants the renderer is"
_DEFECTIVE_CURVES = "render aborted: a routing handler produced defective bundle"
# Per map under tests/fixtures outside the content corpus whose validated
# layout aborts on a guard, its exception type and message start.
VALIDATE_ABORTS: dict[str, Abort] = {
    "curve_invariant_repros/ascent_fan_blocked_turn_order": (
        PhaseInvariantError,
        "final: foreign fan diagonal strikes horizontal label(s): 's4n0' "
        "('gather_fastqc')",
    ),
    "curve_invariant_repros/bt_bottom_entry_rise_from_junction": (
        LayoutInvariantError,
        _SETTLED_FINAL,
    ),
    "curve_invariant_repros/inter_row_corridor_overflow": (
        PhaseInvariantError,
        "after final: exit port 'marking__exit_right' at y=543.6 is off its carrier "
        "row",
    ),
    "curve_invariant_repros/rl_return_row_convergence": (
        LayoutInvariantError,
        _SETTLED_FINAL,
    ),
    "hash_seed_determinism/seed_15": (SettledRouteValidationError, _DEFECTIVE_CURVES),
    "hash_seed_determinism/seed_77": (SettledRouteValidationError, _DEFECTIVE_CURVES),
    "regressions/approach_order_bottom_entry_refused": (
        PhaseInvariantError,
        "final: foreign fan diagonal strikes horizontal label(s): 's4n0' "
        "('assemble_pca')",
    ),
    "regressions/approach_order_carry_crossing": (
        PhaseInvariantError,
        "after final: section 'sec2': exit port 'sec2__exit_right' leaves a 8.0px gap",
    ),
    "regressions/approach_order_carry_sandwich": (
        PhaseInvariantError,
        "final: foreign fan diagonal strikes horizontal label(s): 's1n2' "
        "('merge_export')",
    ),
    "regressions/approach_order_feeders_not_interleaved": (
        PhaseInvariantError,
        "final: foreign fan diagonal strikes horizontal label(s): 's3n1'",
    ),
    "regressions/approach_order_interleaved_feeders": (
        PhaseInvariantError,
        "after final: merge port 'z3__entry_left' line 'm2': arrives from below",
    ),
    "regressions/approach_order_multi_line_feeder": (
        LayoutInvariantError,
        _SETTLED_FINAL,
    ),
    "regressions/approach_order_overridden_later": (
        PhaseInvariantError,
        "final: bypass-V flat run collapsed below the minimum visible length at "
        "section 'sec1'",
    ),
    "regressions/approach_order_tied_risers": (LayoutInvariantError, _SETTLED_FINAL),
    "regressions/cohort_corner_turn_order": (
        PhaseInvariantError,
        "after final: station 'q2x0' borders wider fan port 'z2__entry_left'",
    ),
    "regressions/cohort_grant_beside_seated_runs": (
        SettledRouteValidationError,
        _DEFECTIVE_CURVES,
    ),
    "regressions/cohort_junction_fed_gap_boundary": (
        PhaseInvariantError,
        "after final: entry port 'sec2__entry_left' sits on the flow-END (lo) edge",
    ),
    "regressions/cohort_line_split_branches": (
        LayoutInvariantError,
        _SETTLED_FINAL,
    ),
    "regressions/cohort_pinned_member_past_fixed_lane": (
        LayoutInvariantError,
        _SETTLED_FINAL,
    ),
    "regressions/cohort_top_exit_landing_order": (
        PhaseInvariantError,
        "after final: station 's1n0' borders wider fan port 'sec1__entry_left'",
    ),
    "regressions/cross_column_perp_entry_overflow": (
        PhaseInvariantError,
        "final: foreign fan diagonal strikes horizontal label(s): 'applybqsr'",
    ),
    "regressions/departure_order_carry_replay": (
        PhaseInvariantError,
        "final: line 'l2' on edge 's0n1' -> '__bypass_s0n2__s0n1' strikes through "
        "label",
    ),
    "regressions/departure_order_fork_port_stop": (
        PhaseInvariantError,
        "final: foreign fan diagonal strikes horizontal label(s): 's1n1' ('gather')",
    ),
    "regressions/departure_order_fork_port_stop_tb": (
        PhaseInvariantError,
        "final: foreign fan diagonal strikes horizontal label(s): 's1n0'",
    ),
    "regressions/departure_order_fork_two_feeders": (
        PhaseInvariantError,
        "after final: merge port 'sec2__entry_left' line 'l0': arrives from below",
    ),
    "regressions/departure_order_perpendicular_seam": (
        PhaseInvariantError,
        "final: foreign fan diagonal strikes horizontal label(s): 'q3x2' ('Q3X2')",
    ),
    "regressions/outward_loop_top_left_entry": (LayoutInvariantError, _SETTLED_FINAL),
    "regressions/perp_entry_column_feeder_conflict": (
        PhaseInvariantError,
        "final: bypass-V flat run collapsed below the minimum visible length at "
        "section 'sec3'",
    ),
    "regressions/perp_entry_column_merge_feeder": (
        PhaseInvariantError,
        "after final: station 's1n3' borders wider fan port 'sec1__exit_right'",
    ),
    "regressions/perp_entry_column_opposite_side_fan": (
        SettledRouteValidationError,
        _DEFECTIVE_CURVES,
    ),
    "regressions/perp_entry_column_straight_drop": (
        PhaseInvariantError,
        "after final: station 's4n3' borders wider fan port 'sec4__exit_right'",
    ),
    "regressions/perp_exit_single_feeder_landing": (
        PhaseInvariantError,
        "final: bypass-V flat run collapsed below the minimum visible length at "
        "section 'sec3'",
    ),
    "regressions/riboseq_row_trunk_subrun": (
        PhaseInvariantError,
        "after final: exit port 'psite_id__exit_right' at y=543.6 is off its carrier",
    ),
}

Seal = tuple[frozenset[str], str]


@contextmanager
def _seal_points(
    seen: list[tuple[LanePlan, frozenset[str], str, MetroGraph]],
) -> Iterator[None]:
    real = lane_plan_module.build_lane_plan

    def build(graph: MetroGraph) -> LanePlan:
        plan = real(graph)
        caller = next(
            frame.function
            for frame in inspect.stack(0)[1:]
            if not frame.filename.endswith(
                ("lane_plan.py", "routing/offsets.py", "routing/__init__.py")
            )
        )
        seen.append((plan, frozenset(graph._stages_completed), caller, graph))
        return plan

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(lane_plan_module, "build_lane_plan", build)
        yield


def _sealing_layout(
    path: Path, is_nextflow: bool, *, validate: bool
) -> tuple[MetroGraph | None, Seal | None, Exception | None]:
    """The laid-out graph, the stages done and the caller where its lane plan
    record was built, and the exception its layout raised.  The seal point is
    read even when the layout aborts after sealing."""
    seen: list[tuple[LanePlan, frozenset[str], str, MetroGraph]] = []
    graph = None
    error = None
    with warnings.catch_warnings(), _seal_points(seen):
        warnings.simplefilter("ignore")
        try:
            graph = _parsed(path, is_nextflow)
            compute_layout(graph, validate=validate)
        except Exception as exc:
            error = exc
    seal = next(
        (
            (stages, caller)
            for plan, stages, caller, sealed in seen
            if plan is sealed._lane_plan
        ),
        None,
    )
    return graph, seal, error


def _coords(graph: MetroGraph) -> dict[str, tuple[float, float]]:
    return {sid: (round(s.x, 6), round(s.y, 6)) for sid, s in graph.stations.items()}


@pytest.mark.parametrize(
    "fixture",
    corpus_params(SEALED_CORPUS, unpacked=False),
    ids=[fid for fid, _, _ in SEALED_CORPUS],
)
def test_validate_flag_does_not_change_geometry(fixture):
    """The validated layout places every station where the unvalidated one
    does, and, where both reach the lane plan's seal, seals at the same stage
    and caller: validation reads no record before its layout decides it."""
    fid, path, is_nextflow = fixture

    unvalidated_graph, unvalidated_seal, unvalidated_error = _sealing_layout(
        path, is_nextflow, validate=False
    )
    validated_graph, validated_seal, validated_error = _sealing_layout(
        path, is_nextflow, validate=True
    )
    if unvalidated_seal is not None and validated_seal is not None:
        assert validated_seal == unvalidated_seal, (
            f"{fid}: validate=True sealed the lane plan elsewhere"
        )
    listed = VALIDATE_ABORTS.get(fid.removeprefix("curated/tests/fixtures/"))
    if listed is not None and unvalidated_error is None:
        got = None if validated_error is None else _abort(validated_error)
        assert (
            got is not None and got[0] is listed[0] and got[1].startswith(listed[1])
        ), f"{fid}: listed as aborting validated with {listed}, got {got}"
        return
    probe = PROBE_LAYOUT_ABORTS.get(path.relative_to(ROOT).as_posix())
    if probe is not None:
        got = [
            None if exc is None else _abort(exc)
            for exc in (unvalidated_error, validated_error)
        ]
        assert got[0] == got[1], f"{fid}: validate=True changed the layout's abort"
        assert (
            got[0] is not None
            and got[0][0] is probe[0]
            and got[0][1].startswith(probe[1])
        ), f"{fid}: listed as aborting at its label probe with {probe}, got {got[0]}"
        return
    for exc in (unvalidated_error, validated_error):
        if exc is not None:
            raise exc
    assert unvalidated_graph is not None and validated_graph is not None
    unvalidated = _coords(unvalidated_graph)
    validated = _coords(validated_graph)

    diffs = {
        sid: (unvalidated[sid], validated[sid])
        for sid in unvalidated
        if unvalidated[sid] != validated.get(sid)
    }
    assert not diffs, (
        f"{fid}: validate=True perturbed station geometry vs validate=False; "
        f"the flag must be observational. Differing stations "
        f"(validate=False -> validate=True): {diffs}"
    )


@pytest.mark.parametrize("name", ["variant_calling", "variant_calling_tuned"])
def test_shared_column_survives_validate(name):
    """``gatk``/``deepvariant`` share a column; ``validate=True`` must keep it.

    Pins the exact pair named in #518 so the regression has a focused guard
    independent of the corpus parametrisation above.
    """
    path = Path(__file__).resolve().parent.parent / "examples" / f"{name}.mmd"
    unvalidated = _layout(path, False, validate=False)
    validated = _layout(path, False, validate=True)

    for sid in ("gatk", "deepvariant"):
        assert validated.stations[sid].x == pytest.approx(
            unvalidated.stations[sid].x
        ), f"{name}: {sid}.x diverged under validate=True"
    assert validated.stations["gatk"].x == pytest.approx(
        validated.stations["deepvariant"].x
    ), f"{name}: gatk/deepvariant must share their column under validate=True"


def test_fold_bypass_kept_fix_settles_before_shipping():
    """A kept geometric-bypass fix must settle to its fixed point in both modes.

    Pins the fold + bypass-V + downstream-section shape (#1171) behind a focused
    guard: the two ``validate`` modes agree, and re-running ``compute_layout`` on
    its own output does not move the downstream section.
    """
    path = (
        Path(__file__).resolve().parent.parent
        / "examples"
        / "topologies"
        / "fold_bypass_creep.mmd"
    )
    unvalidated = _layout(path, False, validate=False)
    validated = _layout(path, False, validate=True)
    assert unvalidated.stations["mqc"].y == pytest.approx(
        validated.stations["mqc"].y
    ), "validate flag changed the downstream section's Y in the fold-bypass case"

    settled = unvalidated.stations["mqc"].y
    compute_layout(unvalidated, validate=False)
    assert unvalidated.stations["mqc"].y == pytest.approx(settled), (
        "compute_layout is not a fixed point on its own output: the fold-bypass "
        "downstream section moved on a second pass"
    )


@pytest.mark.parametrize("fixture", CORPUS, ids=[fid for fid, _, _ in CORPUS])
def test_render_layout_chokepoint_is_observational(fixture):
    """``assert_render_layout_invariants`` must not perturb station geometry.

    The render path runs it on the settled geometry; like the ``validate``
    flag it adds checks only and must never move a coordinate.
    """
    fid, path, is_nextflow = fixture
    graph = _layout(path, is_nextflow, validate=False)

    before = _coords(graph)
    offsets = compute_station_offsets(graph)
    routes = route_edges(graph, station_offsets=offsets)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert_render_layout_invariants(graph, routes, offsets, strict=False)
    after = _coords(graph)

    diffs = {
        sid: (before[sid], after[sid]) for sid in before if before[sid] != after[sid]
    }
    assert not diffs, f"{fid}: render-layout chokepoint perturbed geometry: {diffs}"
