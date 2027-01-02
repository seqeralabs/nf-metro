"""A user-set ``fold_threshold`` either renders or fails with an authoring
error, never an internal routing self-check (#1088).

A ``--fold-threshold`` / ``%%metro fold_threshold`` (equivalently
``max_station_columns``) below a map's natural width compresses the section
grid.  On sufficiently compacted geometry the router cannot separate parallel
bundles, realise a planned convergence, size concentric corners, or seat a
section header clear of a route.
When the requested threshold compressed the section grid relative to its
unbounded layout, the render chokepoint reframes such an abort as
:class:`FoldThresholdError` (a ``ValueError`` the CLI surfaces cleanly), naming
the directive and recommending a wider threshold, rather than letting an
internal ``CurveInvariantError`` / ``SectionHeaderClashError`` reach the user.
"""

from __future__ import annotations

import glob
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph
from nf_metro.errors import PlanError
from nf_metro.layout import FoldThresholdError
from nf_metro.layout.corridor_membership import RecordError
from nf_metro.layout.corridor_order import SeatError
from nf_metro.layout.routing.centrelines import SeamError
from nf_metro.render import render_svg
from nf_metro.render.svg import _FOLD_REFRAMED_ABORTS, build_render_plan
from nf_metro.themes import THEMES, resolve_theme

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def _find(name: str) -> Path:
    hits = glob.glob(str(EXAMPLES / "**" / f"{name}.mmd"), recursive=True)
    assert hits, f"fixture {name}.mmd not found under {EXAMPLES}"
    return Path(hits[0])


def _prepare_at(name: str, fold: int | None):
    opts = {"fold_threshold": fold} if fold is not None else {}
    path = _find(name)
    return prepare_graph(
        path.read_text(), layout_options=opts, source_dir=str(path.parent)
    )


def _render_at(name: str, fold: int | None) -> None:
    # Mirror the CLI render path: parse (records fold compression), apply layout
    # options, compute coordinates, then render.  The abort is geometry-driven,
    # so the full layout must run before render for it to surface.
    render_svg(_prepare_at(name, fold), THEMES["default"])


# (fixture, aggressive fold) - each renders at its default width but, folded to
# one station column, is genuinely infeasible: parallel branches collapse onto a
# shared channel (collinear overlay) or a section header cannot clear a route.
# Both internal abort paths (CurveInvariantError, SectionHeaderClashError) are
# represented; off_track_input_above_consumer is the header-clash case.
COMPRESSED_ABORTS = [
    ("off_track_input_above_consumer", 1),
    ("upward_bypass", 1),
    ("funcprofiler_upstream", 1),
]

COMPRESSED_RENDERS = [
    ("fold_fan_across", 1),
    ("fold_stacked_branch", 1),
    ("mixed_bundle_column", 1),
    ("reconverge_reversed_fold", 1),
]


@pytest.mark.parametrize("name, fold", COMPRESSED_ABORTS)
def test_aggressive_fold_raises_authoring_error_not_internal(
    name: str, fold: int
) -> None:
    with pytest.raises(FoldThresholdError) as exc:
        _render_at(name, fold)
    assert "fold" in str(exc.value).lower()
    assert isinstance(exc.value, ValueError)
    assert not isinstance(exc.value, _FOLD_REFRAMED_ABORTS)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "#2094 7rp-8: upward_bypass's seat holds at fold 1 and the render is "
        "refused on bundle order instead; no committed map draws at its default "
        "width and is refused folded on its seat alone without being a regression"
    ),
)
def test_a_seat_the_folded_record_cannot_hold_is_the_folds_fault() -> None:
    with pytest.raises(FoldThresholdError) as exc:
        _render_at("upward_bypass", 1)
    assert isinstance(exc.value.__cause__, SeatError)


_RECORD_ABORTS = (SeatError, SeamError, RecordError)


def _record_abort(error_type: type[Exception]) -> Exception:
    named = (
        {"rule": "planted", "subject": ("planted",)}
        if issubclass(error_type, PlanError)
        else {}
    )
    return error_type("planted record abort", **named)


def _plant_label_probe_abort(monkeypatch, failure: Exception) -> None:
    def abort(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr("nf_metro.layout.routing.observe_route_edges_centred", abort)


def _plant_render_abort(monkeypatch, failure: Exception) -> None:
    def abort(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr("nf_metro.render.svg._build_render_plan_scaled", abort)


@pytest.mark.parametrize("error_type", _RECORD_ABORTS)
def test_a_record_abort_in_the_layout_probe_is_reframed_only_on_a_folded_grid(
    monkeypatch, error_type
) -> None:
    failure = _record_abort(error_type)
    _plant_label_probe_abort(monkeypatch, failure)

    with pytest.raises(FoldThresholdError) as folded:
        _prepare_at("mixed_bundle_column", 1)
    assert folded.value.__cause__ is failure

    with pytest.raises(error_type) as natural:
        _prepare_at("mixed_bundle_column", None)
    assert natural.value is failure


@pytest.mark.parametrize("error_type", _RECORD_ABORTS)
def test_a_record_abort_in_the_render_is_reframed_only_on_a_folded_grid(
    monkeypatch, error_type
) -> None:
    folded_graph = _prepare_at("mixed_bundle_column", 1)
    natural_graph = _prepare_at("mixed_bundle_column", None)
    failure = _record_abort(error_type)
    _plant_render_abort(monkeypatch, failure)

    with pytest.raises(FoldThresholdError) as folded:
        build_render_plan(folded_graph, THEMES["default"])
    assert folded.value.__cause__ is failure

    with pytest.raises(error_type) as natural:
        build_render_plan(natural_graph, THEMES["default"])
    assert natural.value is failure


@pytest.mark.parametrize("name, fold", COMPRESSED_ABORTS)
def test_same_fixtures_render_at_default_fold(name: str, fold: int) -> None:
    # Sanity: the abort is purely fold-induced - each renders at its default
    # width with no fold set.
    _render_at(name, None)


@pytest.mark.parametrize("name, fold", COMPRESSED_RENDERS)
def test_aggressive_fold_renders_when_planned_geometry_fits(
    name: str, fold: int
) -> None:
    """A compact grid is valid when its complete planned geometry fits."""
    _render_at(name, fold)


def test_uncompressed_layout_does_not_reframe() -> None:
    # A fold at or above the natural width does not compress the grid, so an
    # abort there (there is none on this clean fixture) would surface as the
    # internal error, never reframed.  Rendering must simply succeed.
    _render_at("variant_calling", 99)
    _render_at("rnaseq_auto", 99)


@pytest.mark.parametrize("name", ("fold_stacked_branch", "reconverge_reversed_fold"))
def test_a_junction_branch_leaves_on_its_feeding_exits_side(name: str) -> None:
    """Folded to one column, ``integration``'s LEFT exit feeds a fan-out
    junction whose ``protein`` branch reaches ``tech_qc``'s RIGHT entry a row
    below.  The branch leaves westward like the exit feeding it and never
    turns back east toward ``integration``."""
    path = _find(name)
    graph = prepare_graph(
        path.read_text(),
        layout_options={"fold_threshold": 1},
        source_dir=str(path.parent),
    )
    plan = build_render_plan(graph, resolve_theme(graph, "light"))
    (points,) = (
        points
        for route, points in zip(plan.routes, plan.route_polylines)
        if route.line_id == "protein"
        and route.edge.source in graph.junction_ids
        and route.edge.target.startswith("tech_qc__entry_right")
    )
    xs = [x for x, _y in points]
    assert xs[1] < xs[0]
    assert max(xs) == xs[0]
