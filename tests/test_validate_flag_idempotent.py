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
from conftest import content_corpus, corpus_params

import nf_metro.layout.lane_plan as lane_plan_module
from nf_metro.convert import convert_nextflow_dag
from nf_metro.layout.engine import compute_layout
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
_ROOT = Path(__file__).resolve().parents[1]
CURATED = sorted(
    p
    for p in [
        *(_ROOT / "examples").rglob("*.mmd"),
        *(_ROOT / "tests" / "fixtures").rglob("*.mmd"),
    ]
    if "invalid" not in p.parts
)
SEALED_CORPUS = CORPUS + [
    (f"curated/{p.relative_to(_ROOT).with_suffix('')}", p, False)
    for p in CURATED
    if p not in {path for _fid, path, _nf in CORPUS}
]


def _layout(path: Path, is_nextflow: bool, *, validate: bool) -> MetroGraph:
    text = path.read_text()
    if is_nextflow:
        text = convert_nextflow_dag(text)
    graph = parse_metro_mermaid(text)
    graph.source_dir = str(path.parent)
    compute_layout(graph, validate=validate)
    return graph


# Per abort, the maps under tests/fixtures outside the content corpus whose
# validated layout raises it on a guard; the seal check runs before the abort
# is raised.
VALIDATE_ABORTS: dict[type[PhaseInvariantError], list[str]] = {
    LayoutInvariantError: [
        "curve_invariant_repros/bt_bottom_entry_rise_from_junction",
        "curve_invariant_repros/rl_return_row_convergence",
        "regressions/approach_order_multi_line_feeder",
        "regressions/approach_order_tied_risers",
        "regressions/cohort_pinned_member_past_fixed_lane",
        "regressions/outward_loop_top_left_entry",
    ],
    PhaseInvariantError: [
        "curve_invariant_repros/ascent_fan_blocked_turn_order",
        "curve_invariant_repros/inter_row_corridor_overflow",
        "curve_invariant_repros/riboseq_band_hop_zero_length_seam",
        "hash_seed_determinism/seed_41",
        "regressions/approach_order_bottom_entry_refused",
        "regressions/approach_order_carry_crossing",
        "regressions/approach_order_carry_sandwich",
        "regressions/approach_order_coincident_corners",
        "regressions/approach_order_feeders_not_interleaved",
        "regressions/approach_order_interleaved_feeders",
        "regressions/approach_order_overridden_later",
        "regressions/cohort_corner_turn_order",
        "regressions/cohort_junction_fed_gap_boundary",
        "regressions/cohort_line_split_branches",
        "regressions/cohort_top_exit_landing_order",
        "regressions/cross_column_perp_entry_overflow",
        "regressions/departure_order_carry_replay",
        "regressions/departure_order_fork_port_stop",
        "regressions/departure_order_fork_port_stop_tb",
        "regressions/departure_order_fork_two_feeders",
        "regressions/departure_order_perpendicular_seam",
        "regressions/perp_entry_column_feeder_conflict",
        "regressions/perp_entry_column_merge_feeder",
        "regressions/perp_entry_column_straight_drop",
        "regressions/perp_exit_single_feeder_landing",
        "regressions/riboseq_row_trunk_subrun",
    ],
    SettledRouteValidationError: [
        "hash_seed_determinism/seed_15",
        "hash_seed_determinism/seed_77",
        "regressions/cohort_grant_beside_seated_runs",
        "regressions/perp_entry_column_opposite_side_fan",
    ],
}
_VALIDATE_ABORT_OF = {
    f"curated/tests/fixtures/{stem}": abort
    for abort, stems in VALIDATE_ABORTS.items()
    for stem in stems
}
SEALED_PARAMS = corpus_params(CORPUS, unpacked=False) + [
    pytest.param(
        entry,
        marks=[
            pytest.mark.xfail(
                raises=_VALIDATE_ABORT_OF[entry[0]],
                strict=True,
                reason="validate=True aborts on a guard",
            )
        ]
        if entry[0] in _VALIDATE_ABORT_OF
        else [],
    )
    for entry in SEALED_CORPUS[len(CORPUS) :]
]

Seal = tuple[frozenset[str], str]


@contextmanager
def _seal_points(
    seen: list[tuple[object, frozenset[str], str, MetroGraph]],
) -> Iterator[None]:
    real = lane_plan_module.build_lane_plan

    def build(graph: MetroGraph) -> object:
        plan = real(graph)
        caller = next(
            frame.function
            for frame in inspect.stack()[1:]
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
    text = path.read_text()
    if is_nextflow:
        text = convert_nextflow_dag(text)
    seen: list[tuple[object, frozenset[str], str, MetroGraph]] = []
    graph = None
    error = None
    with warnings.catch_warnings(), _seal_points(seen):
        warnings.simplefilter("ignore")
        try:
            graph = parse_metro_mermaid(text)
            graph.source_dir = str(path.parent)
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
    SEALED_PARAMS,
    ids=[fid for fid, _, _ in SEALED_CORPUS],
)
def test_validate_flag_does_not_change_geometry(fixture):
    """The validated layout places every station where the unvalidated one
    does, and, where both reach the lane plan's seal, seals at the same stage
    and caller: validation reads no record before its layout decides it."""
    fid, path, is_nextflow = fixture

    unvalidated_graph, unvalidated_seal, error = _sealing_layout(
        path, is_nextflow, validate=False
    )
    validated_graph, validated_seal, validated_error = _sealing_layout(
        path, is_nextflow, validate=True
    )
    if unvalidated_seal is not None and validated_seal is not None:
        assert validated_seal == unvalidated_seal, (
            f"{fid}: validate=True sealed the lane plan elsewhere"
        )
    for exc in (error, validated_error):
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
