"""Every realised gap claim is drawn inside the band its reservation realises.

A row-gap or column-gap ``RouteReservation`` allocates a corridor band for the
specific emitted path segments its claims name.  The drawn geometry has to
consume that allocation: each claim's own polyline points, read through the
claim's ``(path_rank, segment_rank .. segment_end_rank + 1)`` identity, must
lie inside ``[region_start + negative_side_clearance, region_end -
positive_side_clearance]``.  A claimed corridor drawn outside that band was
positioned by a geometry-derived fallback instead of its reservation, which is
exactly what the reservation ledger exists to forbid.

Every claim in the corpus is held to that bound except those listed in
``DRAWN_PASS_OUT_OF_BAND_CLAIMS``, whose measured overhang is pinned by
``test_drawn_pass_exemptions_are_the_measured_overhang``; adding an exception
is a decision to be argued for. The slack is a
:func:`~nf_metro.layout.route_reservations.measured_distance`, so a run drawn
flush against a band edge scores as flush rather than as overrunning it by the
floating-point residue from subtracting two canvas coordinates.
"""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest
from conftest import (
    ROUTE_EMISSION_ABORT_FIXTURES,
    curve_abort_softened,
    is_curve_abort_fixture,
)
from corpus_sweep import corpus_check, corpus_observed_render, per_map_cache
from route_plan_records import realised_reservation

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout.constants import COORD_TOLERANCE, COORD_TOLERANCE_FINE
from nf_metro.layout.phases.guards import LayoutInvariantError
from nf_metro.layout.route_plan import build_route_plan_query
from nf_metro.layout.route_reservations import (
    ColumnGapRegion,
    RowGapRegion,
    drawn_corridor_containment,
)
from nf_metro.layout.routing.exit_turns import ExitTurnInvariantError
from nf_metro.render.svg import ObservedRenderPlan, build_observed_render_plan

_ROOT = Path(__file__).parents[1]


def _corpus() -> list[Path]:
    paths = sorted((_ROOT / "examples").rglob("*.mmd"))
    paths += sorted((_ROOT / "tests" / "fixtures").rglob("*.mmd"))
    paths += sorted((_ROOT / "tests" / "fixtures").rglob("*.metro"))
    return paths


_CORPUS = _corpus()

# Fixtures that never reach a route plan at all, so none of them can be held to
# a claim-consumption bound. Their failure to render is not itself a finding
# here, but only the first three groups are meant to stay that way: an entry
# that is a defect rather than a category names the defect, so the allow-list
# cannot quietly absorb a new one.
# Maps pinned to the abort each raises here, so a change of failure is a named
# one.
PINNED_ABORTS: dict[str, tuple[type[Exception], str]] = {
    # The exit-turn planner reads the record, and planned differs from drawn
    # at the straight continuation.
    "tests/fixtures/regressions/perp_entry_column_straight_drop.mmd": (
        ExitTurnInvariantError,
        "straight continuation changed source lane",
    ),
    # l4 crosses a section to reach sec2's BOTTOM entry instead of looping
    # round to enter from outside, which the guard refuses loudly.
    "tests/fixtures/regressions/perp_entry_column_opposite_side_fan.mmd": (
        LayoutInvariantError,
        r"_guard_no_route_through_section\] render: line 'l4'",
    ),
}

KNOWN_NOT_RENDERING = frozenset(
    {
        # Frozen fuzz seeds: tests/test_hash_seed_determinism.py holds each one
        # to its exact set of defect classes and to a hash of the exception it
        # raises, so the abort is pinned there rather than unexamined.
        "tests/fixtures/hash_seed_determinism/seed_15.mmd",
        "tests/fixtures/hash_seed_determinism/seed_41.mmd",
        "tests/fixtures/hash_seed_determinism/seed_77.mmd",
        # Deliberately invalid authoring, exercised by their own tests for the
        # authoring error each one raises.
        "tests/fixtures/invalid/backward_feed_rl.mmd",
        "tests/fixtures/invalid/merge_trunk_rightward_source.mmd",
        "tests/fixtures/invalid/mixed_entry_opposing.mmd",
        "tests/fixtures/invalid/mixed_entry_perpendicular.mmd",
        # Raw Nextflow DAG output, which needs convert_nextflow_dag before it
        # is a metro source at all.
        "tests/fixtures/nextflow/duplicate_processes.mmd",
        "tests/fixtures/nextflow/feedback_loop.mmd",
        "tests/fixtures/nextflow/feedback_self_loop.mmd",
        "tests/fixtures/nextflow/flat_pipeline.mmd",
        "tests/fixtures/nextflow/unquoted_labels.mmd",
        "tests/fixtures/nextflow/variant_calling.mmd",
        "tests/fixtures/nextflow/with_subworkflows.mmd",
        # Defects, not a category: each aborts in routing on a second owner of a
        # member-plan-owned coordinate.
        *ROUTE_EMISSION_ABORT_FIXTURES,
        # The TB twin of the port-stop fork trips the curve invariant, held by
        # a strict xfail in tests/test_departure_lane_order.py.
        "tests/fixtures/regressions/departure_order_fork_port_stop_tb.mmd",
        # Bridges a crossing gap onto a station.
        "tests/fixtures/regressions/cohort_line_split_branches.mmd",
    }
)


# Claims drawn outside their band by no more than one ``COORD_TOLERANCE``, which
# is this codebase's definition of two coordinates being equal, so they satisfy
# the bound below.  They are enumerated by identity all the same: "zero beyond
# tolerance" is only worth something if the population sitting just inside the
# tolerance cannot grow without anyone noticing.  Adding one here is a decision
# to be argued for, not a side effect.
WITHIN_TOLERANCE_OVERHANGS: frozenset[tuple[str, int, int]] = frozenset(
    {
        ("examples/genomeassembly.mmd", 39, 3),
    }
)

# Claims exempt from the in-band bound below, and from nothing else: a riser
# the engine's drawn pass seats outside its reserved band on a map that fails
# the curve invariant, so the overhang is that pass's own geometry rather than
# a claim a plan positioned.
DRAWN_PASS_OUT_OF_BAND_CLAIMS: frozenset[tuple[str, int, int]] = frozenset()

# How far outside its band each exempt claim is drawn.  The exemption covers
# exactly this overhang, so a claim that drifts further out reddens
# ``test_drawn_pass_exemptions_are_the_measured_overhang`` instead of hiding
# behind the exemption.
DRAWN_PASS_OUT_OF_BAND_OVERHANG_PX = 2.0


def _observed_render(path: Path) -> ObservedRenderPlan | None:
    """*path*'s observed render plan, ``None`` if building it raises.

    A curve-abort fixture renders with the curve abort softened, which no
    other check shares.
    """
    if not is_curve_abort_fixture(path):
        return corpus_observed_render(path)
    try:
        with warnings.catch_warnings(), curve_abort_softened():
            warnings.simplefilter("ignore")
            graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
            return build_observed_render_plan(graph, resolve_theme(graph))
    except Exception:  # noqa: BLE001 - erroring fixtures have their own tests
        return None


@per_map_cache
def _claim_overhangs(path: Path) -> dict[tuple[int, int], tuple[float, str]] | None:
    """*path*'s claims drawn outside their band, or ``None`` if it cannot render.

    Keyed by the claim's own ``(path_rank, segment_rank)`` so a bound names the
    leg, valued by how far outside it is drawn and the geometry that was
    measured.  Every overhang the ledger's own measurement resolves is reported,
    however small, so a caller can hold the ones within tolerance separately from
    the ones beyond it.
    """
    observed = _observed_render(path)
    if observed is None:
        return None

    route_plan = observed.route_plan
    if route_plan is None:
        return {}
    build_route_plan_query(route_plan)
    polylines = observed.plan.route_polylines
    overhangs: dict[tuple[int, int], tuple[float, str]] = {}
    for reservation in route_plan.reservations:
        if not isinstance(reservation.region, RowGapRegion | ColumnGapRegion):
            continue
        realised = realised_reservation(route_plan, reservation.id)
        if realised is None:
            continue
        for claim in reservation.claims:
            drawn = drawn_corridor_containment(
                reservation, realised, polylines, (claim,)
            )
            short = -min(drawn.negative_side_slack, drawn.positive_side_slack)
            if short <= 0.0:
                continue
            overhangs[claim.path_rank, claim.segment_rank] = (
                short,
                f"{reservation.id} claim {claim.member_id} "
                f"(path {claim.path_rank}, segments {claim.segment_rank}.."
                f"{claim.segment_end_rank}): drawn "
                f"[{drawn.drawn_start:.2f}, {drawn.drawn_end:.2f}] outside band "
                f"[{drawn.band_start:.2f}, {drawn.band_end:.2f}] by {short:.2f}px",
            )
    return overhangs


def _out_of_band_claims(path: Path) -> dict[tuple[int, int], str] | None:
    """*path*'s claims drawn further outside their band than tolerance allows."""
    overhangs = _claim_overhangs(path)
    if overhangs is None:
        return None
    return {
        key: message
        for key, (short, message) in overhangs.items()
        if short > COORD_TOLERANCE
    }


@corpus_check(_CORPUS)
def test_realised_gap_claims_are_drawn_in_their_reserved_band(path: Path) -> None:
    rel = str(path.relative_to(_ROOT))
    if rel in PINNED_ABORTS:
        error, match = PINNED_ABORTS[rel]
        with (
            warnings.catch_warnings(),
            curve_abort_softened(is_curve_abort_fixture(path)),
            pytest.raises(error, match=match),
        ):
            warnings.simplefilter("ignore")
            graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
            build_observed_render_plan(graph, resolve_theme(graph))
        return
    violations = _out_of_band_claims(path)
    if violations is None:
        if rel in KNOWN_NOT_RENDERING:
            pytest.skip("fixture does not render")
        pytest.fail(
            f"{rel} raised while building its render plan. A fixture that stops "
            "rendering cannot be held to a claim-consumption bound; either fix "
            "the regression or add it to KNOWN_NOT_RENDERING with the reason it "
            "cannot render."
        )
    violations = {
        key: message
        for key, message in violations.items()
        if (rel, *key) not in DRAWN_PASS_OUT_OF_BAND_CLAIMS
    }
    assert not violations, (
        "a claim drawn outside its reserved band was positioned by a "
        "geometry-derived fallback rather than by its reservation:\n"
        + "\n".join(violations[key] for key in sorted(violations))
    )


@corpus_check(_CORPUS)
def test_claims_drawn_within_one_tolerance_of_their_band_are_the_recorded_ones(
    path: Path,
) -> None:
    """The population sitting just inside the tolerance does not grow unnoticed.

    The bound above is "no claim is drawn more than one ``COORD_TOLERANCE``
    outside its band".  On its own that lets claims accumulate at 0.99 of a
    tolerance without any test reddening, and the guarantee would erode while
    still reading as clean.  This pins the ones that are there by identity.
    """
    rel = str(path.relative_to(_ROOT))
    overhangs = _claim_overhangs(path)
    if overhangs is None:
        pytest.skip("fixture does not render")
    found = {
        (rel, path_rank, segment_rank)
        for (path_rank, segment_rank), (short, _message) in overhangs.items()
        if short <= COORD_TOLERANCE
    }
    expected = {item for item in WITHIN_TOLERANCE_OVERHANGS if item[0] == rel}
    assert found == expected, (
        "the claims drawn within one tolerance of their band are not the ones "
        f"recorded: unrecorded {sorted(found - expected)}, recorded but now "
        f"clean {sorted(expected - found)}. A new one is a claim that stopped "
        "consuming its reservation exactly and got away with it; one that "
        "cleaned up means dropping its WITHIN_TOLERANCE_OVERHANGS entry:\n"
        + "\n".join(
            message
            for (_path_rank, _segment_rank), (short, message) in sorted(
                overhangs.items()
            )
            if short <= COORD_TOLERANCE
        )
    )


@pytest.mark.parametrize(
    ("rel", "path_rank", "segment_rank"), sorted(DRAWN_PASS_OUT_OF_BAND_CLAIMS)
)
def test_drawn_pass_exemptions_are_the_measured_overhang(
    rel: str, path_rank: int, segment_rank: int
) -> None:
    """Each exempt claim is drawn out of band, by exactly the recorded overhang.

    An exemption that no longer fires is stale, and one whose claim has moved
    further out than recorded is growing; both fail here rather than passing
    silently through the skip in the bound above.
    """
    overhangs = _claim_overhangs(_ROOT / rel)
    assert overhangs is not None, f"{rel} does not render"
    assert (path_rank, segment_rank) in overhangs, (
        f"{rel} claim (path {path_rank}, segment {segment_rank}) is drawn in "
        "its band, so its DRAWN_PASS_OUT_OF_BAND_CLAIMS entry is stale"
    )
    short, message = overhangs[path_rank, segment_rank]
    assert short > COORD_TOLERANCE, message
    assert abs(short - DRAWN_PASS_OUT_OF_BAND_OVERHANG_PX) <= COORD_TOLERANCE_FINE, (
        f"drawn {short:.2f}px outside its band, recorded "
        f"{DRAWN_PASS_OUT_OF_BAND_OVERHANG_PX:.2f}px: {message}"
    )


def test_every_recorded_within_tolerance_overhang_names_a_corpus_fixture() -> None:
    """A stale entry would silently excuse a fixture that no longer exists."""
    corpus = {str(item.relative_to(_ROOT)) for item in _CORPUS}
    named = {item[0] for item in WITHIN_TOLERANCE_OVERHANGS}
    assert named <= corpus, named - corpus
