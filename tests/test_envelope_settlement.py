"""Row and column envelopes settle monotonically around route reservations."""

from __future__ import annotations

import warnings
from collections.abc import Iterator, Mapping
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import NamedTuple
from unittest import mock

import pytest
from conftest import laid_out
from route_plan_records import realised_reservation

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout import envelope_settlement, route_reservations
from nf_metro.layout.constants import (
    CANVAS_EDGE_CLEARANCE,
    CLEARANCE_FLOOR_LINE_WIDTH,
    COORD_TOLERANCE,
    CURVE_RADIUS,
    DIRECTIONAL_MARKER_HALF_EXTENT,
    INTER_ROW_EDGE_CLEARANCE,
    SECTION_Y_GAP,
)
from nf_metro.layout.envelope_settlement import (
    BoundaryClearanceDemand,
    EnvelopeSettlement,
    SettlementAxis,
    SettlementShortfall,
    measure_boundary_clearance_requirements,
    quantised_allocation,
    settle_route_envelopes,
)
from nf_metro.layout.geometry import cotravelling_lane_clearance, shift_section
from nf_metro.layout.pass_metrics import (
    canvas_edge_clearance,
    graph_layout_context,
    metrics_context,
)
from nf_metro.layout.phases.bbox import measure_row_gap_clearance
from nf_metro.layout.phases.guards import (
    LayoutInvariantError,
    PermissiveGuardWarning,
    PhaseInvariantError,
    assert_canvas_corridors_hold_their_claims,
    assert_reservations_are_settled,
)
from nf_metro.layout.phases.junctions import reanchor_junctions
from nf_metro.layout.route_plan import (
    EmissionMemberId,
    ExitTurnDisposition,
    GridSpan,
    build_route_plan_query,
)
from nf_metro.layout.route_reservations import (
    CanvasRegion,
    CanvasSide,
    ColumnGapRegion,
    CorridorMeasurementScope,
    CorridorOrientation,
    RowGapRegion,
    canvas_edge_slack,
    measured_distance,
    realise_reservation,
    reservation_ids_by_claimant_member,
)
from nf_metro.layout.routing import compute_station_offsets, observe_route_edges
from nf_metro.layout.routing.common import (
    _inter_row_band_fits,
    apply_route_offsets,
)
from nf_metro.render import svg as render_svg_module
from nf_metro.render.svg import (
    _assert_settlement_decisions_frozen,
    _attach_published_reservation_attribution,
    _settled_render_graph,
    build_observed_render_plan,
)
from nf_metro.themes import THEMES

ROOT = Path(__file__).parents[1]
TOPOLOGIES = ROOT / "examples" / "topologies"
REPORT_HO = ROOT / "tests" / "fixtures" / "route_reservations" / "reportho.metro"
REGRESSIONS = ROOT / "tests" / "fixtures" / "regressions"
CANVAS_DATA = ROOT / "tests" / "data" / "canvas_placement"
ORGANELLAR = ROOT / "tests" / "fixtures" / "genomeassembly_organellar.mmd"


class DrawnMap(NamedTuple):
    """A map and the layout options it is drawn under."""

    path: Path
    options: Mapping[str, object]

    @property
    def name(self) -> str:
        settings = ",".join(f"{key}={value}" for key, value in self.options.items())
        return f"{self.path.name}[{settings}]"


MapSource = Path | DrawnMap

# A map whose observed ledger starves a corridor filed outside the corridor
# record: drawn at three times the stroke weight, its row 1/2 bypass band is 2px
# short, so settlement has real work to do on the layout as it stands.
BYPASS_BAND_DEFICIT = DrawnMap(ORGANELLAR, {"stroke_scale": 3.0})

# A split bypass whose row 1/2 band and column 2/3 channel are both filed
# outside the corridor record, so each can be starved for settlement to restore.
COLUMN_DEFICIT = CANVAS_DATA / "bypass_split_rl_fan_target_before.mmd"

# A map whose convergence owes row boundary 4 a same-destination corner runway
# that the box above it leaves short, and whose ``scaffolding`` section
# straddles that boundary.
SHORT_OVERLAP = TOPOLOGIES / "same_destination_short_overlap.mmd"

# Fixtures whose observed ledger carries a capacity deficit, so settlement
# translates.
DEFICIT_CORPUS = (BYPASS_BAND_DEFICIT,)

# Fixtures whose corridors the corridor stage widens for the record's seats
# before anything is routed, so their ledger reaches settlement owing nothing.
# Settlement's postconditions have to hold on them as exact no-ops.
SEATED_CORPUS = (
    TOPOLOGIES / "convergence_fold_diamond.mmd",
    TOPOLOGIES / "convergence_sink_fold.mmd",
    TOPOLOGIES / "fold_split_targets.mmd",
    TOPOLOGIES / "off_track_input_above_consumer.mmd",
    TOPOLOGIES / "right_entry_over_top_tall_upstream.mmd",
    TOPOLOGIES / "same_line_fan_distinct_descent.mmd",
    ROOT / "examples" / "differentialabundance.mmd",
    ROOT / "tests" / "fixtures" / "da_pipeline.mmd",
    ROOT / "tests" / "fixtures" / "tb_exit_terminal_on_carrier.mmd",
    TOPOLOGIES / "junction_entry_lane_step.mmd",
    TOPOLOGIES / "complex_multipath.mmd",
)

SETTLEMENT_CORPUS = DEFICIT_CORPUS + SEATED_CORPUS

# Real plans whose settlement translates, each named by the demand it pays.  A
# natural witness is the layout as it stands; a starved one has each boundary it
# names narrowed, in order, until the tightest corridor filed against it is short
# by ``STARVED_BY``.  Only a boundary holding no record claim is starved: the
# corridor stage owns every record claim's width, and settlement refuses a
# record claim that is short.
#
# ``column``: the split bypass's column 2/3 channel, starved with its row 1/2
# band so that the column phase translates after the row phase has translated
# too.  ``shared-boundary``: two corridors in one row gap, starved
# together.  ``straddled``: a row 1/2 boundary two sections straddle.
# ``corner-runway``: the convergence clearance requirement, which names no
# corridor.
SETTLING_WITNESSES: dict[
    str, tuple[MapSource, tuple[tuple[SettlementAxis, int], ...]]
] = {
    "bypass-band": (BYPASS_BAND_DEFICIT, ()),
    "column": (
        COLUMN_DEFICIT,
        ((SettlementAxis.ROW, 2), (SettlementAxis.COLUMN, 3)),
    ),
    "shared-boundary": (
        TOPOLOGIES / "reversed_section_junction_reseat.mmd",
        ((SettlementAxis.ROW, 1),),
    ),
    "straddled": (ORGANELLAR, ((SettlementAxis.ROW, 2),)),
    "corner-runway": (SHORT_OVERLAP, ()),
}

# The witnesses whose every translation is driven by a corridor claim.
CLAIM_WITNESSES = ("bypass-band", "column", "shared-boundary", "straddled")

STARVED_BY = 4.0

# Offsets a whole map is moved by to check the allocation reads the deficit and
# not the coordinates it is measured at.  None is a whole pixel and none is
# representable in binary64, so the difference of two moved coordinates lands
# beside the difference of the two unmoved ones; the magnitudes span sub-pixel to
# four figures in both directions, because the error a subtraction leaves scales
# with its operands and not with its answer.
ORIGIN_OFFSETS = (0.1, 0.3, 1.0 / 3.0, 7.7, 1000.1, -0.1, -7.7)

# Fixtures whose settlement allocates and which a uniform translation moves
# rigidly, the router redrawing every route in the same shape at the new origin.
# The bypass band's 2px deficit is a whole number of pixels, so a residue on
# either side of it is a whole quantum of difference in what is allocated.
ORIGIN_CORPUS = (BYPASS_BAND_DEFICIT,)

# Every map with a left-canvas channel: each draws its leftmost line 6px off the
# canvas edge, which a turn-radius clearance would call 4px short.  The margin
# each corridor keeps against the edge is measured, not its total room: a canvas
# corridor's other side faces content, and room banked there does not keep ink
# inside the viewport.
CANVAS_CLEARANCE_CORPUS = (
    ROOT / "examples" / "diagonal_labels.mmd",
    ROOT / "examples" / "genomic_pipeline.mmd",
    TOPOLOGIES / "fanout_bundle_plus_spurs.mmd",
    TOPOLOGIES / "inter_row_wrap_clearance.mmd",
    ROOT / "tests" / "fixtures" / "diagonal_single_trunk_off_track.mmd",
    REGRESSIONS / "cross_column_perp_entry_overflow.mmd",
    REGRESSIONS / "stacked_collector_fanin.mmd",
    ROOT / "tests" / "fixtures" / "target_entry_runway_bypass.mmd",
)

# Witnesses where a section straddles a boundary settlement widens, so the
# translation cannot own it and has to hold it in place: ``scaffolding`` spans
# rows 2-5 across the corner runway's row 4 boundary, and ``genome_statistics``
# and ``scaffolding`` span rows 0-3 across the organellar map's row 2 boundary.
SPANNING_WITNESSES = ("corner-runway", "straddled")

# Fixtures with no positive deficit anywhere: settlement must not touch them.
SETTLED_CORPUS = (
    ROOT / "examples" / "rnaseq_sections.mmd",
    ROOT / "examples" / "rnaseq_auto.mmd",
    ROOT / "examples" / "hlatyping.mmd",
    ROOT / "examples" / "epitopeprediction.mmd",
)

LEDGER_REROUTE_CORPUS = (
    (ROOT / "examples" / "rnaseq_sections.mmd", 0),
    (ROOT / "examples" / "genomeassembly.mmd", 0),
    (ROOT / "examples" / "variantbenchmarking.mmd", 0),
    (ROOT / "examples" / "differentialabundance_default.mmd", 0),
    (TOPOLOGIES / "merge_around_below_leftmost.mmd", 0),
    (TOPOLOGIES / "junction_entry_align.mmd", 0),
    (TOPOLOGIES / "bypass_left_entry_from_right.mmd", 0),
    (ROOT / "examples" / "genomeassembly_staggered.mmd", 0),
    (BYPASS_BAND_DEFICIT, 1),
    (SHORT_OVERLAP, 2),
)

# One fixture per supported flow direction, so the single axis-based
# implementation is exercised under rotation and reflection.
DIRECTION_CORPUS = {
    "LR": ROOT / "examples" / "rnaseq_sections.mmd",
    "RL": TOPOLOGIES / "manual_rl_row_nonconsumer_bypass.mmd",
    "TB": ROOT / "tests" / "fixtures" / "tb_exit_terminal_on_carrier.mmd",
    "BT": TOPOLOGIES / "bt_perp_left_entry_right_exit.mmd",
}

# One fixture per flow direction holding a boundary whose corridors are all
# filed outside the corridor record, so a deficit injected there is one
# settlement owns: a record claim's width is the corridor stage's, and
# settlement refuses one short.
DIRECTION_DEFICIT_CORPUS = {
    "LR": TOPOLOGIES / "divergent_fanout_split.mmd",
    "RL": TOPOLOGIES / "manual_rl_row_nonconsumer_bypass.mmd",
    "TB": TOPOLOGIES / "lr_to_tb_top_cross_col.mmd",
    "BT": ROOT
    / "tests"
    / "fixtures"
    / "curve_invariant_repros"
    / "bt_bottom_entry_bundle_rises_from_junction.mmd",
}


_metric_scope = ExitStack()


@pytest.fixture(autouse=True)
def _release_metric_scope() -> Iterator[None]:
    yield
    _metric_scope.close()


def _laid(source: MapSource):
    """*source* parsed and laid out, under its drawing options where it names any.

    The metrics it was laid out with stay bound until the test ends, as a render
    binds them around every stage: a corridor measured under other metrics is
    measured against keep-outs the map was never laid out to clear.
    """
    path, options = source if isinstance(source, DrawnMap) else (source, None)
    graph = prepare_graph(
        path.read_text(), source_dir=str(path.parent), layout_options=options
    )
    _metric_scope.enter_context(graph_layout_context(graph))
    return graph


def _observe_drawn(path: MapSource):
    """*path*'s graph and plan, plus the polylines its observation would draw."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = _laid(path)
        offsets = compute_station_offsets(graph)
        observation = observe_route_edges(graph, station_offsets=offsets)
    polylines = [apply_route_offsets(route, offsets) for route in observation.routes]
    return graph, observation.plan, polylines


def _observe(path: MapSource):
    graph, plan, _polylines = _observe_drawn(path)
    return graph, plan


def _observe_moved(path: MapSource, delta: float):
    """*path* laid out, moved bodily by *delta* on both axes, then routed.

    Every section moves by the one amount, so no pair of boxes changes its
    separation and every boundary owes exactly what it owed: the arrangement is
    the same one, described at a different canvas origin.  Junctions are a
    function of the ports they join rather than independent data, so they are
    re-derived after the move the way the render path re-derives them before each
    route, not carried across it.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = _laid(path)
        for section in graph.sections.values():
            shift_section(graph, section, dx=delta, dy=delta)
        reanchor_junctions(graph)
        offsets = compute_station_offsets(graph)
        observation = observe_route_edges(graph, station_offsets=offsets)
    polylines = [apply_route_offsets(route, offsets) for route in observation.routes]
    return graph, observation.plan, polylines


def _boundary_key(region) -> tuple[SettlementAxis, int] | None:
    """The settlement axis and boundary a gap *region* is filed against."""
    if isinstance(region, RowGapRegion):
        return SettlementAxis.ROW, region.lower_row
    if isinstance(region, ColumnGapRegion):
        return SettlementAxis.COLUMN, region.right_column
    return None


def _starve(graph, plan, axis: SettlementAxis, boundary: int) -> None:
    """Narrow *boundary* until its tightest corridor is ``STARVED_BY`` short."""
    residents = [
        item
        for item in plan.reservations
        if _boundary_key(item.region) == (axis, boundary)
    ]
    assert residents
    assert not any(item.record_legs for item in residents)
    slacks = [realise_reservation(graph, item) for item in residents]
    assert all(item is not None for item in slacks)
    _narrow(
        graph,
        axis,
        boundary,
        min(item.capacity_slack for item in slacks if item is not None) + STARVED_BY,
    )


def _witness(name: str):
    """A settling witness's graph and observed plan, with the clearance the
    render hands settlement beside the ledger: the boundary requirements the
    observation published."""
    path, starved = SETTLING_WITNESSES[name]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = _laid(path)
        plan = observe_route_edges(
            graph,
            station_offsets=compute_station_offsets(graph),
            allow_convergence_clearance_requirements=True,
        ).plan
    for axis, boundary in starved:
        _starve(graph, plan, axis, boundary)
    clearance = partial(
        measure_boundary_clearance_requirements,
        requirements=plan.boundary_clearance_requirements,
    )
    return graph, plan, clearance


def _allocations(graph, plan) -> dict[tuple[SettlementAxis, int], float]:
    """What settling *plan* on *graph* widens each boundary by.

    Both demand kinds are supplied, as the render path supplies them: a boundary
    reached only through the clearance its facing boxes owe would otherwise go
    unmeasured here, and its deficit is stated by the same arithmetic.
    """
    return {
        (item.axis, item.boundary): item.amount
        for item in settle_route_envelopes(
            graph, plan, clearance=_clearance()
        ).translations
    }


def _rendered_plan(path: MapSource, *, permissive: bool = False):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = _laid(path)
        graph.permissive = permissive
        return build_observed_render_plan(graph, resolve_theme(graph))


@pytest.mark.parametrize(("path", "expected_ledger_reroutes"), LEDGER_REROUTE_CORPUS)
def test_settlement_reroutes_its_ledger_only_on_a_translation(
    path: MapSource, expected_ledger_reroutes: int
) -> None:
    original = render_svg_module.observe_route_edges_centred
    ledger_reroutes = 0

    def observe(*args, **kwargs):
        nonlocal ledger_reroutes
        if kwargs.get("reservations") is not None:
            ledger_reroutes += 1
        return original(*args, **kwargs)

    with mock.patch.object(render_svg_module, "observe_route_edges_centred", observe):
        _rendered_plan(path)

    assert ledger_reroutes == expected_ledger_reroutes


def _settled(path: MapSource):
    """The geometry a render of *path* draws, and the plan drawn on it."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = _laid(path)
        graph.permissive = True
        theme = resolve_theme(graph)
        route_plan = build_observed_render_plan(graph, theme).route_plan
        return _settled_render_graph(graph, theme), route_plan


def _capacity_deficits(plan) -> dict[str, float]:
    """Reservation id -> negative capacity slack, for gap-region corridors."""
    build_route_plan_query(plan)
    deficits: dict[str, float] = {}
    for reservation in plan.reservations:
        if not isinstance(reservation.region, RowGapRegion | ColumnGapRegion):
            continue
        realised = realised_reservation(plan, reservation.id)
        if realised is not None and realised.capacity_slack < -0.01:
            deficits[str(reservation.id)] = realised.capacity_slack
    return deficits


def _geometry(graph) -> dict[str, tuple[float, ...]]:
    return {
        **{
            f"section:{key}": (
                section.bbox_x,
                section.bbox_y,
                section.bbox_w,
                section.bbox_h,
            )
            for key, section in graph.sections.items()
        },
        **{
            f"station:{key}": (station.x, station.y)
            for key, station in graph.stations.items()
        },
        **{f"port:{key}": (port.x, port.y) for key, port in graph.ports.items()},
    }


def _section_local_geometry(graph) -> dict[str, tuple]:
    """Each section's size and its content's position within it.

    Rounded to a hundredth of a pixel: a rigid translation of a whole row is
    exact in intent but not bit-exact once the same offset is added to and then
    subtracted from two different coordinates.
    """
    return {
        key: (
            round(section.bbox_w, 2),
            round(section.bbox_h, 2),
            tuple(
                (
                    round(graph.stations[item].x - section.bbox_x, 2),
                    round(graph.stations[item].y - section.bbox_y, 2),
                )
                for item in sorted(section.station_ids)
                if item in graph.stations
            ),
        )
        for key, section in graph.sections.items()
    }


def _row_gaps(graph) -> dict[tuple[int, int], float]:
    """Vertical separation between each adjacent pair of grid rows."""
    return _axis_gaps(graph, SettlementAxis.ROW)


def _column_gaps(graph) -> dict[tuple[int, int], float]:
    return _axis_gaps(graph, SettlementAxis.COLUMN)


def _axis_gaps(graph, axis: SettlementAxis) -> dict[tuple[int, int], float]:
    starts: dict[int, list[float]] = {}
    ends: dict[int, list[float]] = {}
    for section in graph.sections.values():
        if section.bbox_w <= 0 or section.bbox_h <= 0:
            continue
        if axis is SettlementAxis.ROW:
            index = section.grid_row
            last = section.grid_row + section.grid_row_span - 1
            lo, hi = section.bbox_y, section.bbox_y + section.bbox_h
        else:
            index = section.grid_col
            last = section.grid_col + section.grid_col_span - 1
            lo, hi = section.bbox_x, section.bbox_x + section.bbox_w
        starts.setdefault(index, []).append(lo)
        ends.setdefault(last, []).append(hi)
    gaps: dict[tuple[int, int], float] = {}
    for index in sorted(starts):
        if index - 1 not in ends:
            continue
        gaps[(index - 1, index)] = min(starts[index]) - max(ends[index - 1])
    return gaps


def test_a_gap_is_its_width_not_the_coordinates_it_lies_between() -> None:
    """The arithmetic behind the property below, at the numbers that expose it.

    ``differentialabundance``'s ``functional`` / ``plots`` row gap runs from 458.8
    to 534.8 and owes 90.0, so it is short by exactly 14.  Neither edge is
    representable in binary64, and subtracting them reports the gap 6e-14 narrow
    and therefore the deficit 6e-14 wide -- on the far side of an integer from
    where a whole quantum lands, which is the difference between the boundary
    being widened by 14px and by 15px.
    """
    required = 90.0
    assert 534.8 - 458.8 != 76.0
    assert measured_distance(458.8, 534.8) == 76.0

    assert required - (534.8 - 458.8) == 14.000000000000057
    assert required - measured_distance(458.8, 534.8) == 14.0

    assert quantised_allocation(14.000000000000057) == 15.0
    assert quantised_allocation(14.0) == 14.0
    assert quantised_allocation(1.0) == 2.0


@pytest.mark.parametrize("delta", ORIGIN_OFFSETS)
@pytest.mark.parametrize("path", ORIGIN_CORPUS, ids=lambda item: item.name)
def test_the_allocation_is_a_function_of_the_deficit_not_the_canvas_origin(
    path: MapSource, delta: float
) -> None:
    """One map at two canvas origins allocates its boundaries identically.

    A deficit is what a boundary owes less the gap it has, and the gap is the
    distance between two box edges.  Taken as a bare subtraction that carries an
    error set by the magnitude of the two coordinates rather than by the distance
    between them, so one arrangement measured at two origins states two
    deficits, and :func:`quantised_allocation` rounding the wider of them up
    spends a whole pixel of map on 1e-13 of arithmetic.  A boundary's width
    follows from the layout, and a canvas origin is not part of the layout.

    Holding this together with ``amount >= deficit`` is why the resolution
    belongs to the measurement rather than to the ceiling: the ceiling allocates
    no less than the deficit it is handed, which is the ownership lemma's
    premise, and the deficit it is handed is the one the geometry states.
    """
    reference_graph, reference_plan, reference_polylines = _observe_moved(path, 0.0)
    reference = _allocations(reference_graph, reference_plan)
    assert reference, "fixture must carry a deficit for settlement to allocate"

    graph, plan, polylines = _observe_moved(path, delta)
    assert len(polylines) == len(reference_polylines)
    for before, after in zip(reference_polylines, polylines, strict=True):
        # The premise: the router drew the same shape at the new origin. Where it
        # did not, whatever settlement then allocates says nothing about the
        # quantiser, so this has to be established rather than assumed.
        assert len(after) == len(before)
        moved = {
            (round(x2 - x1 - delta, 6), round(y2 - y1 - delta, 6))
            for (x1, y1), (x2, y2) in zip(before, after, strict=True)
        }
        assert moved == {(0.0, 0.0)}, f"{path.name} routes differently at {delta}"

    assert _allocations(graph, plan) == reference


@pytest.mark.parametrize("name", tuple(SETTLING_WITNESSES))
def test_settlement_meets_the_demands_it_was_handed(name: str) -> None:
    """Settlement's own contract, measured against its own input.

    The ledger a settled re-route publishes is a different set of claims --
    corridors appear and vanish across a translation -- so measuring there
    answers a different question than "did settlement satisfy what it was
    given".  This measures the input ledger on the geometry settlement left.
    """
    graph, plan, clearance = _witness(name)
    settlement = settle_route_envelopes(graph, plan, clearance=clearance)
    assert settlement.translations
    assert settlement.shortfalls == ()
    assert clearance(graph) == ()
    for reservation in plan.reservations:
        if _boundary_key(reservation.region) is None:
            continue
        realised = realise_reservation(
            graph,
            reservation,
            coordinate_translations=settlement.coordinate_translations,
        )
        assert realised is None or realised.capacity_slack >= -0.01


@pytest.mark.parametrize("path", SETTLEMENT_CORPUS, ids=lambda item: item.name)
def test_the_rerouted_ledger_is_also_free_of_deficits(path: MapSource) -> None:
    """A separate, weaker statement than the contract above: the claims the
    settled geometry goes on to publish are satisfied too."""
    observed = _rendered_plan(path)
    assert _capacity_deficits(observed.route_plan) == {}


def test_the_column_phase_settles_a_column_deficit() -> None:
    """A starved column gap is settled by translating the column that bounds it.

    Each column deficit is answered by a translation of its own right-hand
    column, and a row translation could not have widened it, writing only y.
    """
    graph, plan, _clearance_owed = _witness("column")
    column_deficits = {}
    for item in plan.reservations:
        if not isinstance(item.region, ColumnGapRegion):
            continue
        realised = realise_reservation(graph, item)
        if realised is not None and realised.capacity_slack < -0.01:
            column_deficits[item.id] = item
    assert column_deficits, "fixture must starve a column gap"

    settlement = settle_route_envelopes(graph, plan)
    assert settlement.shortfalls == ()
    translated_columns = {
        item.boundary
        for item in settlement.translations
        if item.axis is SettlementAxis.COLUMN
    }
    assert translated_columns >= {
        item.region.right_column
        for item in column_deficits.values()
        if isinstance(item.region, ColumnGapRegion)
    }
    for reservation in column_deficits.values():
        realised = realise_reservation(
            graph,
            reservation,
            coordinate_translations=settlement.coordinate_translations,
        )
        assert realised is not None
        assert realised.capacity_slack >= -0.01


GROUP_BAND_MAP = ROOT / "tests" / "fixtures" / "group_band_over_row_corridor.mmd"


def test_a_group_caption_band_does_not_eat_a_settled_row_corridor() -> None:
    """A ``below`` band grows the bottom edge that bounds the corridor under it.

    ``source`` sits in row 0 above ``middle`` in row 1 with a 78px inter-row
    bundle between them, and its two captions claim 14.35px of the box, so the
    band and the corridor compete for the same pixels.
    """
    graph, plan = _settled(GROUP_BAND_MAP)
    source, middle = graph.sections["source"], graph.sections["middle"]
    assert source.bbox_h > 100.0, "the band has to have grown the box"

    build_route_plan_query(plan)
    reservation = next(
        item
        for item in plan.reservations
        if isinstance(item.region, RowGapRegion) and item.region.upper_row == 0
    )
    realised = realised_reservation(plan, reservation.id)
    assert realised is not None
    assert realised.capacity_slack >= 0.0
    assert middle.bbox_y - (source.bbox_y + source.bbox_h) >= reservation.minimum_width


def test_a_group_band_is_drawn_in_the_box_layout_reserved() -> None:
    """Layout sizes ``source`` for its caption bands, so the strict render
    draws the box layout left and no corridor is starved by it."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(
            GROUP_BAND_MAP.read_text(), source_dir=str(GROUP_BAND_MAP.parent)
        )
        graph.strict = True
        theme = resolve_theme(graph)
        drawn = _settled_render_graph(graph, theme)
        plan = build_observed_render_plan(graph, theme).route_plan

    assert drawn.sections["source"].bbox_h == pytest.approx(
        graph.sections["source"].bbox_h, abs=0.01
    )
    assert _capacity_deficits(plan) == {}


# One fixture per way an arrangement can pin a section's grid placement, which
# is the only thing an author can pin: no directive fixes a canvas coordinate or
# a maximum separation, so the ownership lemma below has to hold for all of them.
PIN_CLASS_CORPUS = {
    "explicit-grid": ROOT / "examples" / "rnaseq_sections.mmd",
    "row-span": ROOT / "examples" / "differentialabundance.mmd",
    "column-span": ROOT / "tests" / "fixtures" / "target_entry_runway_bypass.mmd",
    "column-span-tb": ROOT / "tests" / "fixtures" / "tb_exit_terminal_on_carrier.mmd",
    "inferred-span": ROOT / "tests" / "fixtures" / "da_pipeline.mmd",
    "fold-rows": TOPOLOGIES / "convergence_fold_diamond.mmd",
    "fold-targets": TOPOLOGIES / "fold_split_targets.mmd",
    **{f"flow-{name}": path for name, path in DIRECTION_CORPUS.items()},
}

LEMMA_CORPUS = {
    **PIN_CLASS_CORPUS,
    **{f"settling-{path.name}": path for path in SETTLEMENT_CORPUS},
    **{f"witness-{path.name}": path for path, _ in SETTLING_WITNESSES.values()},
    # The one member of ``SETTLED_CORPUS`` that publishes a corridor: the other
    # two share none, so the rule has nothing to say about them.
    "settled-rnaseq_auto.mmd": ROOT / "examples" / "rnaseq_auto.mmd",
}


SECTION_EDGE_BLOCKERS = frozenset(
    {
        route_reservations.SECTION_BOTTOM_BLOCKER,
        route_reservations.SECTION_HEADER_BLOCKER,
        route_reservations.SECTION_LEFT_BLOCKER,
        route_reservations.SECTION_RIGHT_BLOCKER,
    }
)


def _blocker_sections(ids: tuple[str, ...]) -> set[str]:
    """The sections named by *ids*; a launch anchor names a station instead."""
    return {
        item.split(":", 1)[1]
        for item in ids
        if item.split(":", 1)[0] in SECTION_EDGE_BLOCKERS
    }


def _axis_for(region) -> tuple:
    """The settlement axis object and boundary index for a gap *region*."""
    if isinstance(region, RowGapRegion):
        return envelope_settlement.ROW_AXIS, region.lower_row
    return envelope_settlement.COLUMN_AXIS, region.right_column


LEMMA_TRANSLATION = 8.0
"""A translation large enough to separate an exact widening from a rounded one."""


@pytest.mark.parametrize("path", LEMMA_CORPUS.values(), ids=tuple(LEMMA_CORPUS))
def test_a_boundary_translation_widens_its_corridor_by_exactly_its_amount(
    path: MapSource,
) -> None:
    """Why widening a boundary can never fail, whatever the author pinned.

    This is the geometric consequence the ownership rule exists for, so it is
    measured rather than argued from the two index comparisons agreeing: widen
    the boundary a corridor is filed against and re-measure the corridor.  Its
    near edge is a box ending above the boundary, which stays; its far edge is a
    box starting at or beyond it, which travels the full amount.  A layout where
    that is not exact is one where a pin has put a bounding box on the wrong side
    of its own boundary, and no amount of widening would reach the corridor.
    """
    graph, plan = _observe(path)
    build_route_plan_query(plan)
    checked = 0
    for reservation in plan.reservations:
        if not isinstance(reservation.region, RowGapRegion | ColumnGapRegion):
            continue
        held = realised_reservation(plan, reservation.id)
        if held is None:
            continue
        axis, boundary = _axis_for(reservation.region)
        ownership = envelope_settlement.translation_ownership(graph, axis, boundary)
        state = envelope_settlement._coordinate_state(graph)
        envelope_settlement.apply_translation(graph, axis, ownership, LEMMA_TRANSLATION)
        widened = realise_reservation(graph, reservation)
        envelope_settlement._restore_coordinate_state(graph, state)
        assert widened is not None, (path, reservation.description)
        assert widened.available_width == pytest.approx(
            held.available_width + LEMMA_TRANSLATION, abs=0.01
        ), (path, reservation.description)
        checked += 1
    assert checked, path


@pytest.mark.parametrize("name", CLAIM_WITNESSES)
def test_each_translation_widens_the_corridor_it_records_by_its_amount(
    name: str,
) -> None:
    """The postcondition of one settlement step, on the moves settlement chose.

    Replaying the recorded translations in the order the sweep applied them and
    re-measuring the corridor each one names between the two states is the only
    way to see a step in isolation: the final geometry carries every later move
    as well.
    """
    graph, plan, _clearance_owed = _witness(name)
    settlement = settle_route_envelopes(graph, plan)
    assert settlement.translations, name

    replayed, replayed_plan, _clearance_owed = _witness(name)
    by_id = {item.id: item for item in replayed_plan.reservations}
    projection: list = []
    for translation in settlement.translations:
        axis = (
            envelope_settlement.ROW_AXIS
            if translation.axis is SettlementAxis.ROW
            else envelope_settlement.COLUMN_AXIS
        )
        reservation = by_id[translation.reservation_id]
        before = realise_reservation(
            replayed, reservation, coordinate_translations=tuple(projection)
        )
        envelope_settlement.apply_translation(
            replayed,
            axis,
            envelope_settlement.translation_ownership(
                replayed, axis, translation.boundary
            ),
            translation.amount,
        )
        projection.append(
            envelope_settlement._reservation_coordinate_translation(
                translation, replayed_plan
            )
        )
        after = realise_reservation(
            replayed, reservation, coordinate_translations=tuple(projection)
        )
        assert before is not None and after is not None
        assert after.available_width - before.available_width == pytest.approx(
            translation.amount, abs=0.01
        ), (name, translation.message)


def _sections_wholly_before(graph, axis, boundary: int) -> set[str]:
    """Sections ending strictly above *boundary*, by this test's own reckoning."""
    return {
        key
        for key, section in graph.sections.items()
        if axis.start_index(section) + axis.span(section) <= boundary
    }


def _sections_wholly_after(graph, axis, boundary: int) -> set[str]:
    return {
        key
        for key, section in graph.sections.items()
        if axis.start_index(section) >= boundary
    }


@pytest.mark.parametrize("path", LEMMA_CORPUS.values(), ids=tuple(LEMMA_CORPUS))
def test_each_corridor_blocker_lies_wholly_on_the_side_it_bounds(
    path: MapSource,
) -> None:
    """A boundary is bounded by boxes that clear it, never by ones occupying it.

    The two sets are re-derived here from the grid indices alone rather than read
    back from the measurement, so a box straddling the boundary being counted as
    a blocker is a difference this can see.  A straddling box's far edge lies past
    the boundary and its header before it, so counting it would state a clearance
    the boundary does not offer.
    """
    graph, plan = _observe(path)
    build_route_plan_query(plan)
    checked = 0
    for reservation in plan.reservations:
        if not isinstance(reservation.region, RowGapRegion | ColumnGapRegion):
            continue
        realised = realised_reservation(plan, reservation.id)
        if realised is None:
            continue
        axis, boundary = _axis_for(reservation.region)
        before = _sections_wholly_before(graph, axis, boundary)
        after = _sections_wholly_after(graph, axis, boundary)
        negative = _blocker_sections(realised.negative_blocker_ids)
        positive = _blocker_sections(realised.positive_blocker_ids)

        assert negative <= before, (path, reservation.description)
        assert positive <= after, (path, reservation.description)
        checked += 1
    assert checked, path


def test_one_translation_settles_every_claim_on_its_boundary() -> None:
    """Two corridors starved at one boundary are one widening, not two.

    ``reversed_section_junction_reseat`` files two inter-row bands in row gap
    0/1, both outside the record and both with no room to spare, so narrowing
    the gap starves the two of them by the same 4px.  One translation of row 1
    onward, sized to that shortfall rather than to the sum of the two, settles
    both.
    """
    graph, plan, _clearance_owed = _witness("shared-boundary")
    starved = {}
    for item in plan.reservations:
        if _boundary_key(item.region) is None:
            continue
        realised = realise_reservation(graph, item)
        if realised is not None and realised.capacity_slack < -0.01:
            starved[item.id] = realised.capacity_slack
    assert len(starved) == 2
    assert sorted(starved.values()) == pytest.approx([-STARVED_BY, -STARVED_BY])

    settlement = settle_route_envelopes(graph, plan)
    (translation,) = settlement.translations
    assert translation.axis is SettlementAxis.ROW
    assert translation.boundary == 1
    assert translation.amount == pytest.approx(STARVED_BY)
    assert set(translation.reservation_ids) == set(starved)

    for reservation_id in starved:
        reservation = next(
            item for item in plan.reservations if item.id == reservation_id
        )
        realised = realise_reservation(
            graph,
            reservation,
            coordinate_translations=settlement.coordinate_translations,
        )
        assert realised is not None
        assert realised.capacity_slack >= -0.01


def test_a_boundary_is_charged_for_the_unfiled_leg_drawn_in_it() -> None:
    """A stroke takes room whether or not a claim names it.

    ``merge_around_below_leftmost`` draws a merge trunk and that trunk's own
    return leg in row gap 0/1.  The return leg's connector begins and ends in row
    0, so it crosses no boundary and the region search files it against none; it
    is drawn in the gap regardless, and reading the boundary as holding one stroke
    leaves it hugging the box edge above with no clearance the gap can be widened
    to give it.
    """
    path = TOPOLOGIES / "merge_around_below_leftmost.mmd"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
        graph.strict = True
        theme = resolve_theme(graph)
        drawn = _settled_render_graph(graph, theme)
        observed = build_observed_render_plan(graph, theme)

    upper = max(
        section.bbox_y + section.bbox_h
        for section in drawn.sections.values()
        if section.grid_row == 0
    )
    lower = min(
        section.bbox_y for section in drawn.sections.values() if section.grid_row == 1
    )
    lanes = sorted(
        {
            first[1]
            for points in observed.plan.route_polylines
            for first, second in zip(points, points[1:])
            if abs(first[1] - second[1]) <= COORD_TOLERANCE
            and abs(first[0] - second[0]) > COORD_TOLERANCE
            and upper < first[1] < lower
        }
    )
    assert len(lanes) == 2, lanes
    assert lanes[0] - upper == pytest.approx(INTER_ROW_EDGE_CLEARANCE)
    assert lanes[1] - lanes[0] >= cotravelling_lane_clearance(
        same_line=True, counter_running=True, curve_radius=CURVE_RADIUS
    )

    reservation = next(
        item
        for item in observed.route_plan.reservations
        if isinstance(item.region, RowGapRegion) and item.region.upper_row == 0
    )
    assert reservation.minimum_width == pytest.approx(
        reservation.negative_side_clearance
        + reservation.bundle_width
        + reservation.peer_width
        + reservation.positive_side_clearance
    )
    assert lower - lanes[1] >= reservation.positive_side_clearance
    assert lower - upper >= (
        reservation.minimum_width - reservation.peer_width + lanes[1] - lanes[0]
    )


@pytest.mark.parametrize("path", LEMMA_CORPUS.values(), ids=tuple(LEMMA_CORPUS))
def test_settlement_never_declines_a_demand_or_raises(path: MapSource) -> None:
    """The ratchet on the lemma: an unmet demand or a stage failure would mean
    an arrangement settlement cannot widen, which the ownership rule forbids."""
    graph, plan = _observe(path)
    settlement = settle_route_envelopes(graph, plan)
    assert settlement.shortfalls == ()
    for translation in settlement.translations:
        assert translation.amount >= 0.0


def test_the_column_phase_leaves_every_row_corridor_the_width_it_had() -> None:
    """A column translation writes only x, and a row corridor is measured
    between two y edges, so the column phase reaches one only by changing which
    sections its run overlaps.  Asserting each corridor is measurable and equal,
    rather than asserting no corridor narrowed, is what makes a corridor the
    column phase dropped a failure instead of a vacuous pass.  The witness
    translates a row before its column, so the row phase's result is exposed to
    the column phase.
    """
    graph, plan, _clearance_owed = _witness("column")
    row_reservations = tuple(
        item for item in plan.reservations if isinstance(item.region, RowGapRegion)
    )
    column_reservations = tuple(
        item for item in plan.reservations if isinstance(item.region, ColumnGapRegion)
    )
    assert row_reservations and column_reservations

    row_translations, row_coordinate = envelope_settlement._settle_axis(
        graph, plan, row_reservations, envelope_settlement.ROW_AXIS
    )
    assert row_translations
    before = {
        item.id: realise_reservation(
            graph, item, coordinate_translations=tuple(row_coordinate)
        )
        for item in row_reservations
    }
    assert all(value is not None for value in before.values())

    column_translations, column_coordinate = envelope_settlement._settle_axis(
        graph,
        plan,
        column_reservations,
        envelope_settlement.COLUMN_AXIS,
        tuple(row_coordinate),
    )
    assert column_translations
    for reservation in row_reservations:
        after = realise_reservation(
            graph, reservation, coordinate_translations=tuple(column_coordinate)
        )
        assert after is not None, reservation.description
        assert after.available_width == pytest.approx(
            before[reservation.id].available_width
        ), reservation.description


def test_reportho_report_trunk_keeps_its_authored_inter_row_corridor() -> None:
    """The report feeders share one trunk lane needing 78px between rows.

    The trunk runs under the whole top row with nothing below columns 1-4, so it
    lies in an open strip that the corridor record seats and the ledger files
    no reservation for; the corridor is read off the settled drawing instead,
    the lane held the row-gap clearance below ``fetch_ortho`` and above
    ``report``'s header.  Rendered permissively because this map also puts two
    opposing channels in one column gap without separating them, which is a
    lane-placement defect with plenty of measured corridor to spare rather than
    a corridor width this stage owns.  Every reservation the settled geometry
    publishes is checked below.
    """
    observed = _rendered_plan(REPORT_HO, permissive=True)
    drawn = observed.plan
    fetch_ortho = drawn.graph.sections["fetch_ortho"]
    report = drawn.graph.sections["report"]
    gap_top = fetch_ortho.bbox_y + fetch_ortho.bbox_h
    trunk = {
        start[1]
        for route, points in zip(drawn.routes, drawn.route_polylines, strict=True)
        if route.line_id == "report"
        for start, end in zip(points, points[1:])
        if abs(start[1] - end[1]) <= COORD_TOLERANCE
        and abs(start[0] - end[0]) > COORD_TOLERANCE
        and gap_top < start[1] < report.bbox_y
    }
    assert len(trunk) == 1, trunk
    (trunk_y,) = trunk
    negative, positive, _keepouts = route_reservations._clearances(
        CorridorOrientation.HORIZONTAL, RowGapRegion(0, 1)
    )
    assert negative + positive == 78
    assert trunk_y - gap_top == pytest.approx(negative)
    assert report.bbox_y - trunk_y >= positive - COORD_TOLERANCE
    assert _capacity_deficits(observed.route_plan) == {}


@pytest.mark.parametrize("path", SETTLEMENT_CORPUS, ids=lambda item: item.name)
def test_settlement_run_twice_is_an_exact_geometry_no_op(path: MapSource) -> None:
    """Settlement reaches a fixpoint in one directional pass."""
    graph, plan = _observe(path)
    settle_route_envelopes(graph, plan)
    settled = _geometry(graph)
    second = settle_route_envelopes(graph, plan)
    assert second.translations == ()
    assert _geometry(graph) == settled


@pytest.mark.parametrize("path", SETTLEMENT_CORPUS, ids=lambda item: item.name)
def test_the_whole_route_settle_route_pipeline_reaches_a_fixpoint(
    path: MapSource,
) -> None:
    """Re-running the render's own geometry steps on their output changes nothing.

    Running settlement twice against one ledger only shows that the sweep has no
    second move to make.  The stage that has to be idempotent is the whole
    render boundary -- observe a plan, settle against it, re-route to consume it
    -- because that is what a caller re-entering a settled graph exercises, and
    the re-route publishes a ledger the first pass never saw.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = _laid(path)
        graph.permissive = True
        theme = resolve_theme(graph)
        once = _settled_render_graph(graph, theme)
        twice = _settled_render_graph(once, theme)
    assert _geometry(twice) == _geometry(once)


@pytest.mark.parametrize("path", SETTLED_CORPUS, ids=lambda item: item.name)
def test_settlement_leaves_a_deficit_free_layout_untouched(path: Path) -> None:
    graph, plan = _observe(path)
    before = _geometry(graph)
    settlement = settle_route_envelopes(graph, plan)
    assert settlement.translations == ()
    assert _geometry(graph) == before


@pytest.mark.parametrize("path", SETTLEMENT_CORPUS, ids=lambda item: item.name)
def test_settlement_never_narrows_a_row_or_column_gap(path: MapSource) -> None:
    graph, plan = _observe(path)
    before_rows, before_columns = _row_gaps(graph), _column_gaps(graph)
    settle_route_envelopes(graph, plan)
    for key, gap in _row_gaps(graph).items():
        assert gap >= before_rows[key] - 0.01, f"row gap {key} narrowed"
    for key, gap in _column_gaps(graph).items():
        assert gap >= before_columns[key] - 0.01, f"column gap {key} narrowed"


@pytest.mark.parametrize("name", SPANNING_WITNESSES)
def test_a_straddling_section_is_named_and_held_by_the_translation(
    name: str,
) -> None:
    """A boundary translation owns the sections starting at or beyond it.

    A section straddling the boundary starts above it, so the translation
    cannot carry it without narrowing the gap above; it stays, and the record
    names it rather than leaving its exclusion implicit.
    """
    graph, plan, clearance = _witness(name)
    before = {key: section.bbox_y for key, section in graph.sections.items()}
    settlement = settle_route_envelopes(graph, plan, clearance=clearance)
    straddling = tuple(
        item for item in settlement.translations if item.spanning_section_ids
    )
    assert straddling, "fixture no longer straddles a settled boundary"
    for translation in straddling:
        assert translation.axis is SettlementAxis.ROW
        for section_id in translation.spanning_section_ids:
            section = graph.sections[section_id]
            assert section.grid_row < translation.boundary
            assert section.grid_row + section.grid_row_span > translation.boundary
            assert section_id not in translation.section_ids
            assert section.bbox_y == before[section_id]
        for section_id in translation.section_ids:
            assert graph.sections[section_id].grid_row >= translation.boundary


def test_a_held_straddling_section_bounds_nothing_the_translation_settled() -> None:
    """What makes holding a straddling section sound.

    The widening cannot reach a corridor the held section bounds, so a
    translation that claims to settle such a corridor is making a false record.
    """
    graph, plan, _clearance_owed = _witness("straddled")
    settlement = settle_route_envelopes(graph, plan)
    reservation_by_id = {item.id: item for item in plan.reservations}
    checked = 0
    for translation in settlement.translations:
        if not translation.spanning_section_ids:
            continue
        for reservation_id in translation.reservation_ids:
            realised = realise_reservation(
                graph,
                reservation_by_id[reservation_id],
                coordinate_translations=settlement.coordinate_translations,
            )
            assert realised is not None
            bounding = {
                blocker.partition(":")[2]
                for blocker in (
                    realised.negative_blocker_ids + realised.positive_blocker_ids
                )
            }
            assert not bounding & set(translation.spanning_section_ids)
            checked += 1
    assert checked, "fixture no longer settles a corridor across a straddled boundary"


def test_a_straddling_section_that_bounds_its_corridor_is_rejected() -> None:
    """The unsound arrangement is rejected rather than recorded as a success.

    Widening a boundary buys a corridor nothing when a section straddling that
    boundary is what bounds the corridor.  The sweep's own measurement rejects
    that arrangement before translating, because a straddling section is
    measured on both sides of the boundary; this covers the case only the final
    geometry reveals, where a column translation moved the horizontal intervals
    a row corridor's blockers are selected by.
    """
    graph, plan, _clearance_owed = _witness("straddled")
    settlement = settle_route_envelopes(graph, plan)
    translation = next(
        item for item in settlement.translations if item.spanning_section_ids
    )
    reservation = next(
        item for item in plan.reservations if item.id in translation.reservation_ids
    )
    realised = realise_reservation(
        graph, reservation, coordinate_translations=settlement.coordinate_translations
    )
    assert realised is not None
    held = translation.spanning_section_ids[0]

    def bound_by_the_straddling_section(target, item, **kwargs):
        return replace(realised, positive_blocker_ids=(f"section-header:{held}",))

    with mock.patch.object(
        envelope_settlement,
        "realise_reservation",
        side_effect=bound_by_the_straddling_section,
    ):
        with pytest.raises(PhaseInvariantError, match="straddle that boundary"):
            envelope_settlement._assert_spanning_sections_bound_nothing_settled(
                graph,
                plan,
                (translation,),
                settlement.coordinate_translations,
            )


def test_settlement_rejects_a_translation_that_narrows_a_separation() -> None:
    """The monotone claim is checked, not assumed.

    Every facing pair of boxes is re-measured after the sweep, so a
    translation that closed a satisfied gap fails instead of shipping.
    """
    path = DEFICIT_CORPUS[0]
    graph, plan = _observe(path)
    before = _geometry(graph)
    real_shift = envelope_settlement.shift_section

    def shift_the_wrong_way(target, section, dx=0.0, dy=0.0):
        real_shift(target, section, dx=-dx, dy=-dy)

    with mock.patch.object(
        envelope_settlement, "shift_section", side_effect=shift_the_wrong_way
    ):
        with pytest.raises(PhaseInvariantError, match="narrowed the row separation"):
            settle_route_envelopes(graph, plan)
    assert _geometry(graph) == before


@pytest.mark.parametrize("path", SETTLEMENT_CORPUS, ids=lambda item: item.name)
def test_the_column_phase_never_narrows_a_row_corridor(path: MapSource) -> None:
    """Why the row phase needs no recheck after the columns settle.

    A column translation writes only x, so it cannot move an edge a row corridor
    is measured between; it reaches one only by changing which sections the
    corridor's run overlaps.  Measured on the settled geometry, no row corridor
    comes out narrower than the row phase left it.
    """
    graph, plan = _observe(path)
    row_reservations = tuple(
        item for item in plan.reservations if isinstance(item.region, RowGapRegion)
    )
    assert row_reservations, "fixture publishes no row corridor"
    settlement = settle_route_envelopes(graph, plan)
    row_translations = tuple(
        item for item in settlement.translations if item.axis is SettlementAxis.ROW
    )
    for reservation in row_reservations:
        after = realise_reservation(
            graph,
            reservation,
            coordinate_translations=settlement.coordinate_translations,
        )
        row_only = realise_reservation(
            graph,
            reservation,
            coordinate_translations=tuple(
                envelope_settlement._reservation_coordinate_translation(item, plan)
                for item in row_translations
            ),
        )
        if after is None or row_only is None:
            continue
        assert after.available_width >= row_only.available_width - 0.01


def test_a_column_phase_that_narrows_a_row_corridor_is_rejected() -> None:
    """The one case the independence argument does not cover fails loudly.

    A section spanning across a translated column boundary stays put while a
    run crossing that boundary lengthens, so it can end up inside a corridor
    that cleared it.  Settlement refuses that layout rather than re-settling
    against a constraint set its own column phase moved.
    """
    graph, plan = _observe(DEFICIT_CORPUS[0])
    reservation = next(
        item for item in plan.reservations if isinstance(item.region, RowGapRegion)
    )
    with pytest.raises(PhaseInvariantError, match="narrowed the row corridor"):
        envelope_settlement._assert_the_column_phase_left_the_row_phase_standing(
            {reservation.id: 96.0}, {reservation.id: 48.0}
        )


@pytest.mark.parametrize("path", SETTLEMENT_CORPUS, ids=lambda item: item.name)
def test_settlement_preserves_frozen_local_geometry(path: MapSource) -> None:
    """Only whole-row and whole-column offsets move; nothing moves inside a
    section, and no bbox is resized."""
    graph, plan = _observe(path)
    before = _section_local_geometry(graph)
    settle_route_envelopes(graph, plan)
    assert _section_local_geometry(graph) == before


def test_settlement_freezes_semantic_ownership_but_adopts_reservation_ids() -> None:
    path = ROOT / "examples" / "rnaseq_sections.mmd"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
        offsets = compute_station_offsets(graph)
        observation = observe_route_edges(graph, station_offsets=offsets)

    frozen_routes = deepcopy(observation.routes)
    route_mutations = {
        "route_system_id": "settlement-mutated-system",
        "emission_member_id": "settlement-mutated-member",
        "route_system_disposition": "settlement-mutated-disposition",
        "route_plan_ids": ("settlement-mutated-plan",),
        "route_system_owned_segment_ranks": (len(frozen_routes[0].points),),
    }
    for attribute, value in route_mutations.items():
        realised_routes = deepcopy(observation.routes)
        owned_route = next(
            route for route in realised_routes if route.route_system_id is not None
        )
        setattr(owned_route, attribute, value)
        with pytest.raises(
            LayoutInvariantError,
            match="changed route topology or geometry ownership",
        ):
            _assert_settlement_decisions_frozen(
                frozen_routes,
                observation.plan,
                realised_routes,
                observation.plan,
            )

    realised_routes = deepcopy(observation.routes)
    geometry_plan = observation.plan.member_geometry_plans[0]
    realised_plan = replace(
        observation.plan,
        member_geometry_plans=(
            replace(geometry_plan, member_id="settlement-mutated-member"),
            *observation.plan.member_geometry_plans[1:],
        ),
    )
    with pytest.raises(
        LayoutInvariantError,
        match="changed route-system planning decisions",
    ):
        _assert_settlement_decisions_frozen(
            frozen_routes,
            observation.plan,
            realised_routes,
            realised_plan,
        )

    planned, *other_exit_turns = observation.plan.exit_turn_plans
    assert planned.disposition is ExitTurnDisposition.PLANNED
    declined = replace(
        planned,
        disposition=ExitTurnDisposition.LEGACY,
        legacy_reason="settlement-declined",
        reference_id=None,
    )
    redeclined = replace(declined, legacy_reason="settlement-redeclined")
    for frozen_verdict, realised_verdict in (
        (planned, declined),
        (declined, redeclined),
    ):
        with pytest.raises(
            LayoutInvariantError,
            match="changed route-system planning decisions",
        ):
            _assert_settlement_decisions_frozen(
                frozen_routes,
                replace(
                    observation.plan,
                    exit_turn_plans=(frozen_verdict, *other_exit_turns),
                ),
                observation.routes,
                replace(
                    observation.plan,
                    exit_turn_plans=(realised_verdict, *other_exit_turns),
                ),
            )

    for route in realised_routes:
        if route.route_system_id is not None:
            route.route_reservation_ids = ("rerouted-reservation",)
    _assert_settlement_decisions_frozen(
        frozen_routes,
        observation.plan,
        realised_routes,
        observation.plan,
    )
    _attach_published_reservation_attribution(realised_routes, observation.plan)

    reservations_by_member = reservation_ids_by_claimant_member(
        observation.plan.reservations
    )
    for route in realised_routes:
        if route.route_system_id is not None:
            assert route.route_reservation_ids == tuple(
                reservations_by_member.get(
                    EmissionMemberId(route.emission_member_id or ""), ()
                )
            )


@pytest.mark.parametrize(
    "path",
    tuple(DIRECTION_DEFICIT_CORPUS.values()),
    ids=tuple(DIRECTION_DEFICIT_CORPUS),
)
def test_one_axis_based_implementation_covers_every_flow_direction(path: Path) -> None:
    """Narrowing a satisfied corridor is recovered whatever the flow direction.

    Settlement keys on grid rows and columns, never on a section's flow
    direction, so injecting the same deficit into an LR, RL, TB, or BT layout
    must be answered by the same pass.
    """
    graph, plan = _observe(path)
    build_route_plan_query(plan)
    # Every corridor at one boundary shares its translation, so squeeze by the
    # tightest of them: any more and a second corridor drives the deficit.
    by_boundary: dict[tuple[SettlementAxis, int], list] = {}
    for reservation in plan.reservations:
        key = _boundary_key(reservation.region)
        if key is None:
            continue
        realised = realised_reservation(plan, reservation.id)
        if realised is not None:
            by_boundary.setdefault(key, []).append((reservation, realised))

    (axis, boundary), residents = max(
        (
            item
            for item in by_boundary.items()
            if not any(res.record_legs for res, _got in item[1])
        ),
        key=lambda item: min(got.capacity_slack for _res, got in item[1]),
    )
    target, tightest = min(residents, key=lambda pair: pair[1].capacity_slack)
    shortfall = 4.0
    _narrow(graph, axis, boundary, tightest.capacity_slack + shortfall)

    settlement = settle_route_envelopes(graph, plan)
    injected = [
        item
        for item in settlement.translations
        if (item.axis, item.boundary) == (axis, boundary)
    ]
    assert len(injected) == 1
    assert injected[0].amount == pytest.approx(shortfall, abs=1.0)
    recovered = realise_reservation(graph, target)
    assert recovered is not None
    assert recovered.capacity_slack >= 0.0


def test_a_section_straddling_a_boundary_bounds_neither_side_of_it() -> None:
    """A straddling section occupies a boundary rather than bounding it.

    Its bottom edge lies below the boundary and its header above, so neither
    edge is a clearance the boundary offers.  Counting it on both sides
    manufactures a width measured from a box to itself, which is negative by
    that box's own height.
    """
    path = ROOT / "tests" / "fixtures" / "genomeassembly_organellar.mmd"
    graph, _plan = _observe(path)
    straddling = {
        key
        for key, section in graph.sections.items()
        if section.grid_row <= 1 < section.grid_row + section.grid_row_span - 1
    }
    assert straddling, "fixture no longer straddles the row 1/2 boundary"
    measurement = route_reservations._row_region_measurement(
        graph,
        RowGapRegion(1, 2),
        CorridorMeasurementScope.TOPOLOGY_SPAN,
        GridSpan(0, 4, 0, 3),
        0.0,
        10_000.0,
    )
    named = {
        blocker.partition(":")[2]
        for blocker in (
            measurement.negative_blocker_ids + measurement.positive_blocker_ids
        )
    }
    assert not named & straddling
    assert measurement.end > measurement.start


def test_a_boundary_every_section_straddles_is_not_a_corridor_region() -> None:
    """A boundary with no section wholly on one side has no width to offer.

    The measurement raises rather than inventing one, which is what tells the
    region search to look for the region the corridor actually runs in.
    """
    path = ROOT / "tests" / "fixtures" / "genomeassembly_organellar.mmd"
    graph, _plan = _observe(path)
    with pytest.raises(ValueError, match="no settled blocker"):
        route_reservations._row_region_measurement(
            graph,
            RowGapRegion(0, 1),
            CorridorMeasurementScope.TOPOLOGY_SPAN,
            GridSpan(0, 4, 0, 3),
            0.0,
            10_000.0,
        )


def test_every_corridor_the_organellar_map_publishes_is_allocatable() -> None:
    """Five sections straddle this map's row 0/1 boundary at once.

    Every row and column corridor it publishes names a boundary with sides to
    measure, and every one of them fits, so settlement declines nothing.
    """
    path = ROOT / "tests" / "fixtures" / "genomeassembly_organellar.mmd"
    graph, plan = _observe(path)
    settlement = settle_route_envelopes(graph, plan)
    assert settlement.shortfalls == ()
    checked = 0
    for reservation in plan.reservations:
        if not isinstance(reservation.region, RowGapRegion | ColumnGapRegion):
            continue
        realised = realise_reservation(
            graph,
            reservation,
            coordinate_translations=settlement.coordinate_translations,
        )
        assert realised is not None
        assert realised.available_width > 0
        assert realised.capacity_slack >= -0.01
        checked += 1
    assert checked


@pytest.mark.parametrize(
    "path",
    (
        TOPOLOGIES / "merge_right_entry.mmd",
        ROOT / "tests" / "fixtures" / "genomeassembly_organellar.mmd",
        ROOT / "examples" / "genomeassembly_staggered.mmd",
    ),
    ids=lambda path: path.name,
)
def test_planned_convergence_reroutes_strictly_with_settled_column_bands(
    path: Path,
) -> None:
    """Settled column-band reroutes preserve strict reservation invariants."""
    _rendered_plan(path)


# Route systems that require shared convergence settlement. Each one's
# corridors reach their required width, which is the evidence that what limits
# them is a channel decision rather than envelope allocation.
SHARED_SETTLEMENT_CANDIDATES = (
    TOPOLOGIES / "exit_run_three_drop_columns.mmd",
    TOPOLOGIES / "merge_trunk_out_of_range_section.mmd",
    ROOT / "tests" / "fixtures" / "ambiguous_exit_continuation.mmd",
    TOPOLOGIES / "merge_bottom_row_bypass.mmd",
    TOPOLOGIES / "merge_feeder_shared_channel_gap.mmd",
    TOPOLOGIES / "funcprofiler_upstream.mmd",
    TOPOLOGIES / "merge_right_entry.mmd",
    ROOT / "examples" / "genomeassembly.mmd",
)


@pytest.mark.parametrize(
    "path", SHARED_SETTLEMENT_CANDIDATES, ids=lambda item: item.name
)
def test_shared_settlement_candidates_are_not_short_of_corridor(path: Path) -> None:
    observed = _rendered_plan(path, permissive=True)
    assert _capacity_deficits(observed.route_plan) == {}


@pytest.mark.parametrize("path", SETTLEMENT_CORPUS, ids=lambda item: item.name)
def test_a_failed_settlement_leaves_the_graph_as_it_found_it(path: MapSource) -> None:
    """Settlement writes many sections in sequence; a failure rolls all of it
    back rather than leaving a part-translated graph."""
    graph, plan = _observe(path)
    before = _geometry(graph)
    boom = RuntimeError("settlement failed")

    def explode(*_args, **_kwargs):
        raise boom

    with mock.patch.object(envelope_settlement, "realise_reservation", explode):
        with pytest.raises(RuntimeError) as caught:
            settle_route_envelopes(graph, plan)
    assert caught.value is boom
    assert _geometry(graph) == before


@pytest.mark.parametrize("name", tuple(SETTLING_WITNESSES))
def test_settlement_rolls_back_a_failure_that_lands_mid_translation(
    name: str,
) -> None:
    graph, plan, clearance = _witness(name)
    before = _geometry(graph)
    moved: list[float] = []
    real = envelope_settlement.shift_section

    def move_then_fail(*args, **kwargs):
        real(*args, **kwargs)
        moved.append(1.0)
        raise RuntimeError("settlement failed")

    with mock.patch.object(envelope_settlement, "shift_section", move_then_fail):
        with pytest.raises(RuntimeError):
            settle_route_envelopes(graph, plan, clearance=clearance)
    assert moved, "the fixture never reached a translation, so nothing was rolled back"
    assert _geometry(graph) == before


@pytest.mark.parametrize(
    "path", SETTLEMENT_CORPUS + SETTLED_CORPUS, ids=lambda item: item.name
)
def test_one_pass_settles_everything_one_ledger_asks_for(path: MapSource) -> None:
    """Settlement allocates against fixed demand, so it needs no second pass.

    A second productive pass against the same ledger would mean the first left
    a deficit it owned, which is the property the single-pass sweep exists to
    rule out.
    """
    graph, plan = _observe(path)
    first = settle_route_envelopes(graph, plan)
    second = settle_route_envelopes(graph, plan)
    assert second.translations == ()
    assert {item.reservation_id for item in second.shortfalls} == {
        item.reservation_id for item in first.shortfalls
    }


@pytest.mark.parametrize("name", tuple(SETTLING_WITNESSES))
def test_settlement_does_not_chase_the_ledger_the_reroute_publishes(
    name: str,
) -> None:
    """Re-routing settled geometry yields a different ledger; that is exactly
    why settlement must not iterate against it."""
    graph, plan, clearance = _witness(name)
    before = {item.id for item in plan.reservations}
    assert settle_route_envelopes(graph, plan, clearance=clearance).translations
    rerouted = observe_route_edges(
        graph, station_offsets=compute_station_offsets(graph)
    ).plan
    after = {item.id for item in rerouted.reservations}
    assert before or after
    # The ledgers may differ; what must not happen is settlement treating the
    # new one as more work to do against the old geometry.
    assert settle_route_envelopes(graph, plan, clearance=clearance).translations == ()


# The convergence-planning fixtures whose systems press hardest on settlement:
# each one reserves corridors the sweep has to widen before the planner can seat
# its trunks.  They are named individually so that a fixture whose planner starts
# declining a system is identified here rather than only in the corpus-wide guard
# in `tests/test_convergence_planner.py`.
SETTLED_CONVERGENCE_SYSTEMS = (
    TOPOLOGIES / "exit_run_three_drop_columns.mmd",
    TOPOLOGIES / "merge_trunk_out_of_range_section.mmd",
    ROOT / "tests" / "fixtures" / "ambiguous_exit_continuation.mmd",
    TOPOLOGIES / "merge_bottom_row_bypass.mmd",
    TOPOLOGIES / "merge_feeder_shared_channel_gap.mmd",
    TOPOLOGIES / "funcprofiler_upstream.mmd",
    TOPOLOGIES / "merge_right_entry.mmd",
    ROOT / "examples" / "genomeassembly.mmd",
    ROOT / "tests" / "fixtures" / "genomeassembly_organellar.mmd",
    REGRESSIONS / "cross_column_perp_entry_overflow.mmd",
)


def test_a_convergence_shortfall_widens_the_boundary_it_names() -> None:
    """A convergence too short for its corners is paid for by settlement.

    ``same_destination_short_overlap`` lands its convergence on ``target``
    across row boundary 4 with too little runway for its corners.  Only an
    observation allowed to publish a clearance requirement states it; one
    translation owned by the convergence then widens that boundary, and the
    render draws the widened layout with the move recorded and nothing owed.
    """
    path = SHORT_OVERLAP
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    offsets = compute_station_offsets(graph)
    strict = render_svg_module.observe_route_edges_centred(
        graph, station_offsets=offsets
    )
    assert strict.plan.boundary_clearance_requirements == ()
    observed = render_svg_module.observe_route_edges_centred(
        graph,
        station_offsets=offsets,
        allow_convergence_clearance_requirements=True,
    )
    (requirement,) = observed.plan.boundary_clearance_requirements
    assert requirement.axis is SettlementAxis.ROW
    assert requirement.boundary == 4
    (demand,) = measure_boundary_clearance_requirements(graph, (requirement,))

    isolated = settle_route_envelopes(
        graph,
        replace(observed.plan, reservations=()),
        clearance=partial(
            measure_boundary_clearance_requirements, requirements=(requirement,)
        ),
    )
    (move,) = isolated.translations
    assert (move.axis, move.boundary) == (SettlementAxis.ROW, 4)
    assert move.amount == quantised_allocation(demand.deficit)
    assert move.clearance is not None
    assert move.clearance.owner_id == requirement.owner_id
    assert measure_boundary_clearance_requirements(graph, (requirement,)) == ()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        render_graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
        rendered = build_observed_render_plan(render_graph, resolve_theme(render_graph))
    assert not rendered.route_plan.boundary_clearance_requirements
    (recorded,) = (
        item
        for item in rendered.route_plan.diagnostics
        if item.code == "envelope-settlement-translation"
        and "row boundary 4 widened" in item.message
    )
    assert f"widened by {move.amount:.2f}px" in recorded.message
    assert not any(issubclass(item.category, PermissiveGuardWarning) for item in caught)
    settled_graph = _settled_render_graph(render_graph, resolve_theme(render_graph))
    assert measure_boundary_clearance_requirements(settled_graph, (requirement,)) == ()


@pytest.mark.parametrize(
    "path", SETTLED_CONVERGENCE_SYSTEMS, ids=lambda item: item.name
)
def test_the_settled_geometry_carries_only_convergences_the_planner_owns(
    path: Path,
) -> None:
    """Settlement hands the emission stage a plan with every convergence decided.

    A convergence plan holding a ``legacy_reason`` is one whose geometry the
    planner declined to state, which would leave settlement allocating corridors
    for runs nothing had committed to drawing.
    """
    _graph, plan = _settled(path)
    assert plan.convergence_plans
    assert all(item.legacy_reason is None for item in plan.convergence_plans)
    assert all(
        item.blocking is False
        for item in _rendered_plan(path, permissive=True).route_plan.diagnostics
        if item.code == "envelope-settlement-translation"
    )


def _widest_slack_row_reservation(graph, plan):
    """The row reservation with the most spare width, and its boundary.

    Every corridor at one boundary shares its translation, so squeezing the
    roomiest boundary by the least-roomy resident's slack is what makes exactly
    one claim short.
    """
    by_boundary: dict[int, list] = {}
    for reservation in plan.reservations:
        if not isinstance(reservation.region, RowGapRegion):
            continue
        realised = realise_reservation(graph, reservation)
        if realised is not None:
            by_boundary.setdefault(reservation.region.lower_row, []).append(
                (reservation, realised)
            )
    boundary, residents = max(
        by_boundary.items(),
        key=lambda item: min(got.capacity_slack for _res, got in item[1]),
    )
    target, _ = min(residents, key=lambda pair: pair[1].capacity_slack)
    return target, boundary


def test_a_corridor_narrower_than_its_reservation_fails_the_strict_path() -> None:
    """A route drawn through a violated hard clearance is rejected, and the
    rejection names everything needed to act on it: who claimed the corridor,
    the span it claimed, what bounds it, and both widths."""
    graph, plan, polylines = _observe_drawn(TOPOLOGIES / "convergence_fold_diamond.mmd")
    settlement = settle_route_envelopes(graph, plan)
    target, boundary = _widest_slack_row_reservation(graph, plan)
    realised = realise_reservation(graph, target)
    assert realised is not None
    _narrow(graph, SettlementAxis.ROW, boundary, realised.capacity_slack + 4.0)

    squeezed = realise_reservation(graph, target)
    assert squeezed is not None and squeezed.capacity_slack < 0
    with pytest.raises(LayoutInvariantError) as caught:
        assert_reservations_are_settled(graph, plan, settlement, polylines, strict=True)

    message = str(caught.value)
    for claimant in target.claimant_member_ids:
        assert claimant in message
    assert f"columns {target.span.min_column}-{target.span.max_column}" in message
    assert f"rows {target.span.min_row}-{target.span.max_row}" in message
    for blocker in squeezed.negative_blocker_ids + squeezed.positive_blocker_ids:
        assert blocker in message
    assert f"{squeezed.required_width:.1f}px" in message
    assert f"{squeezed.available_width:.1f}px" in message


def test_a_canvas_corridor_narrower_than_it_claims_fails_the_strict_path() -> None:
    """A canvas margin is widenable too, so its deficit is a rejection.

    Growing the demand past the margin stands in for an arrangement that starves
    it: the guard has to refuse the render rather than warn and draw it.
    """
    path = TOPOLOGIES / "route_around_intervening.mmd"
    plan = _rendered_plan(path, permissive=True).route_plan
    target = next(
        item for item in plan.reservations if isinstance(item.region, CanvasRegion)
    )
    realised = next(
        item for item in plan.realised_reservations if item.reservation_id == target.id
    )
    assert realised.capacity_slack >= 0.0
    assert_canvas_corridors_hold_their_claims(plan, strict=True)

    starved = replace(
        realised,
        required_width=realised.available_width + 4.0,
        capacity_slack=-4.0,
    )
    with pytest.raises(LayoutInvariantError, match="less clearance than it reserved"):
        assert_canvas_corridors_hold_their_claims(
            replace(plan, realised_reservations=(starved,)), strict=True
        )


@pytest.mark.parametrize("name", sorted(THEMES))
def test_the_canvas_edge_clearance_bounds_every_theme(name: str) -> None:
    """No built-in theme draws a stroke the canvas-margin demand fails to cover."""
    theme = THEMES[name]
    with metrics_context(line_width=theme.line_width, chevron_size=theme.chevron_size):
        assert canvas_edge_clearance() >= theme.chevron_size + theme.line_width / 2


def test_a_coarsened_stroke_widens_the_canvas_margin_it_reserves() -> None:
    """``stroke_scale`` multiplies the stroke, so the margin it needs multiplies.

    The chevron's arms are drawn at a fixed size, so only the half-stroke term of
    the clearance tracks the scale.  Reading the unscaled constant would leave a
    coarsened render short by half the extra stroke weight.
    """
    assert canvas_edge_clearance() == pytest.approx(CANVAS_EDGE_CLEARANCE)
    with metrics_context(stroke_scale=2.0):
        assert canvas_edge_clearance() == pytest.approx(
            DIRECTIONAL_MARKER_HALF_EXTENT + CLEARANCE_FLOOR_LINE_WIDTH
        )
        assert canvas_edge_clearance() - CANVAS_EDGE_CLEARANCE == pytest.approx(
            CLEARANCE_FLOOR_LINE_WIDTH / 2
        )


def test_a_short_canvas_margin_fails_the_strict_path_at_full_capacity() -> None:
    """A corridor with every pixel it reserved can be drawn hard against the edge.

    Total capacity is spent across both of a canvas corridor's sides, so a
    corridor banking its whole surplus on the content side measures as having
    exactly the room it asked for while its ink is drawn through the canvas
    margin.  The margin is what a stroke and a direction chevron are clipped
    against, so it is the number the strict path refuses.
    """
    path = ROOT / "tests" / "fixtures" / "target_entry_runway_bypass.mmd"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
        plan = build_observed_render_plan(graph, resolve_theme(graph)).route_plan
    reservation = next(
        item
        for item in plan.reservations
        if isinstance(item.region, CanvasRegion) and item.region.side is CanvasSide.LEFT
    )
    realised = next(
        item
        for item in plan.realised_reservations
        if item.reservation_id == reservation.id
    )
    hugging = replace(
        realised,
        negative_side_slack=-4.0,
        positive_side_slack=realised.positive_side_slack + 4.0,
    )
    assert hugging.capacity_slack >= 0.0
    assert canvas_edge_slack(reservation.region, hugging) == pytest.approx(-4.0)

    with pytest.raises(LayoutInvariantError) as caught:
        assert_canvas_corridors_hold_their_claims(
            replace(plan, realised_reservations=(hugging,)), strict=True
        )
    message = str(caught.value)
    assert "less clearance than it reserved" in message
    assert "left canvas margin" in message
    assert "-4.0px" in message


@pytest.mark.parametrize(
    ("path", "side"),
    (
        (TOPOLOGIES / "bt_to_lr.mmd", CanvasSide.TOP),
        (TOPOLOGIES / "cross_col_top_entry.mmd", CanvasSide.TOP),
        (TOPOLOGIES / "lr_perp_top_exit_side_entry.mmd", CanvasSide.TOP),
        (TOPOLOGIES / "bypass_leftward_far_side_entry.mmd", CanvasSide.BOTTOM),
        (TOPOLOGIES / "stacked_left_exit_drop.mmd", CanvasSide.LEFT),
        (
            TOPOLOGIES / "bottom_exit_stacked_right_entry_fan.mmd",
            CanvasSide.RIGHT,
        ),
    ),
    ids=lambda item: item.name if isinstance(item, Path) else item.value,
)
def test_every_canvas_corridor_holds_its_content_side(
    path: Path, side: CanvasSide
) -> None:
    """The realised claim measures the content drawn beside its own run."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
        plan = build_observed_render_plan(graph, resolve_theme(graph)).route_plan
    build_route_plan_query(plan)
    reservation = next(
        item
        for item in plan.reservations
        if isinstance(item.region, CanvasRegion) and item.region.side is side
    )
    realised = realised_reservation(plan, reservation.id)
    assert realised is not None
    edge_is_negative = side in {CanvasSide.TOP, CanvasSide.LEFT}
    content_side_slack = (
        realised.positive_side_slack
        if edge_is_negative
        else realised.negative_side_slack
    )
    assert content_side_slack >= -COORD_TOLERANCE
    assert canvas_edge_slack(reservation.region, realised) >= -0.01
    assert not [
        item
        for item in plan.reservation_diagnostics
        if item.reservation_id == reservation.id and item.code == "reservation-deficit"
    ]


@pytest.mark.parametrize(
    ("fixture", "expected_blocker"),
    (
        ("lr_perp_top_exit_side_entry.mmd", "section-top:mid"),
        ("tb_bottom_exit_fork_diamond.mmd", "section-header:feed"),
    ),
)
def test_a_top_canvas_corridor_is_bounded_by_content_over_its_own_run(
    fixture: str, expected_blocker: str
) -> None:
    """A header only bounds the longitudinal interval occupied by its ink."""
    path = TOPOLOGIES / fixture
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
        plan = build_observed_render_plan(graph, resolve_theme(graph)).route_plan
    reservation = next(
        item
        for item in plan.reservations
        if isinstance(item.region, CanvasRegion) and item.region.side is CanvasSide.TOP
    )
    realised = next(
        item
        for item in plan.realised_reservations
        if item.reservation_id == reservation.id
    )
    assert realised.positive_blocker_ids == (expected_blocker,)


def test_a_short_canvas_content_side_fails_the_strict_path() -> None:
    """A content blocker is as hard a boundary as the canvas edge."""
    path = TOPOLOGIES / "bt_to_lr.mmd"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
        plan = build_observed_render_plan(graph, resolve_theme(graph)).route_plan
    reservation = next(
        item
        for item in plan.reservations
        if isinstance(item.region, CanvasRegion) and item.region.side is CanvasSide.TOP
    )
    realised = next(
        item
        for item in plan.realised_reservations
        if item.reservation_id == reservation.id
    )
    short = replace(
        realised,
        capacity_slack=max(realised.capacity_slack, 0.0),
        negative_side_slack=max(realised.negative_side_slack, 0.0),
        positive_side_slack=-4.0,
    )

    with pytest.raises(LayoutInvariantError, match="content"):
        assert_canvas_corridors_hold_their_claims(
            replace(plan, realised_reservations=(short,)), strict=True
        )


def test_a_canvas_edge_clearance_is_what_is_drawn_beside_the_edge() -> None:
    """The margin a canvas corridor needs is its stroke plus a chevron.

    A turn beside the canvas inscribes its arc inboard of the centreline, so
    demanding a turn radius there charges the corridor for room nothing occupies
    -- which flagged seven corpus maps whose runs sit 6px off a canvas edge they
    never cross.
    """
    assert CANVAS_EDGE_CLEARANCE < CURVE_RADIUS

    for path in CANVAS_CLEARANCE_CORPUS:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
            graph.permissive = True
            theme = resolve_theme(graph)
            plan = build_observed_render_plan(graph, theme).route_plan
        build_route_plan_query(plan)
        checked = 0
        for reservation in plan.reservations:
            if not isinstance(reservation.region, CanvasRegion):
                continue
            realised = realised_reservation(plan, reservation.id)
            if realised is None:
                continue
            checked += 1
            assert canvas_edge_slack(reservation.region, realised) >= -0.01, (
                path,
                reservation.description,
            )
        assert checked, path


def test_an_unmet_handed_demand_fails_the_strict_path() -> None:
    """Settlement's own postcondition is enforced, not just reported: a demand
    it was handed and did not meet stops the render rather than being drawn."""
    graph, plan, polylines = _observe_drawn(ROOT / "examples" / "rnaseq_sections.mmd")
    reservation = next(
        item
        for item in plan.reservations
        if isinstance(item.region, RowGapRegion | ColumnGapRegion)
    )
    shortfall = SettlementShortfall(
        reservation.id, reservation.claimant_member_ids, 64.0, 12.0
    )
    settlement = EnvelopeSettlement((), (shortfall,))

    with pytest.raises(LayoutInvariantError) as caught:
        assert_reservations_are_settled(graph, plan, settlement, polylines, strict=True)
    message = str(caught.value)
    for claimant in reservation.claimant_member_ids:
        assert claimant in message
    assert "64.00px" in message
    assert "12.00px" in message

    with warnings.catch_warnings(record=True) as caught_warnings:
        warnings.simplefilter("always")
        assert_reservations_are_settled(
            graph, plan, settlement, polylines, strict=False
        )
    assert any(shortfall.message in str(item.message) for item in caught_warnings)


@pytest.mark.parametrize("path", SETTLEMENT_CORPUS, ids=lambda item: item.name)
def test_a_reserved_inter_row_corridor_never_forces_the_router_to_improvise(
    path: MapSource,
) -> None:
    """The router's narrow-band fallback biases a run against the header badge
    it cannot clear.  A corridor that owns a reservation must never leave the
    router in that position, so the band it measures has to fit outright."""
    observed = _rendered_plan(path, permissive=True)
    build_route_plan_query(observed.route_plan)
    checked = 0
    for reservation in observed.route_plan.reservations:
        if not isinstance(reservation.region, RowGapRegion):
            continue
        realised = realised_reservation(observed.route_plan, reservation.id)
        if realised is None:
            continue
        checked += 1
        assert _inter_row_band_fits(realised.region_start, realised.region_end)
    assert checked


def _narrow(graph, axis: SettlementAxis, boundary: int, amount: float) -> None:
    """Translate everything from *boundary* onward back toward the content
    above or left of it, eating the corridor settlement then has to restore."""
    for section in graph.sections.values():
        index = section.grid_row if axis is SettlementAxis.ROW else section.grid_col
        if index < boundary:
            continue
        if axis is SettlementAxis.ROW:
            section.bbox_y -= amount
        else:
            section.bbox_x -= amount
        for station_id in section.station_ids:
            for item in (graph.stations.get(station_id), graph.ports.get(station_id)):
                if item is None:
                    continue
                if axis is SettlementAxis.ROW:
                    item.y -= amount
                else:
                    item.x -= amount


def _added_diagnostics(published, held):
    return published.diagnostics[len(held.diagnostics) :]


def test_a_corridor_the_reroute_resizes_is_named_rather_than_invisible() -> None:
    """The demand a re-route changes without adding or dropping a corridor.

    Kind, boundary, span and lane count are all the same on both sides, so the
    only thing separating the two ledgers is the width each asks for.  A widening
    sized against the first is not the widening the second wants, which is the
    difference this has to carry.
    """
    path = TOPOLOGIES / "convergence_fold_diamond.mmd"
    _graph, frozen = _observe(path)
    target = next(
        item
        for item in frozen.reservations
        if isinstance(item.region, RowGapRegion | ColumnGapRegion)
    )
    widened = replace(
        target,
        peer_width=target.peer_width + 8.0,
        minimum_width=target.minimum_width + 8.0,
    )
    routed = replace(
        frozen,
        reservations=tuple(
            widened if item.id == target.id else item for item in frozen.reservations
        ),
    )

    unchanged = envelope_settlement.attach_reroute_ledger_delta(frozen, frozen, frozen)
    assert _added_diagnostics(unchanged, frozen) == ()

    published = envelope_settlement.attach_reroute_ledger_delta(frozen, frozen, routed)
    (added,) = _added_diagnostics(published, frozen)
    assert added.code == "reroute-ledger-demand-rewidened"
    assert not added.blocking
    assert target.description in added.message
    assert f"{widened.minimum_width:.2f}px" in added.message
    assert f"{target.minimum_width:.2f}px" in added.message


# --- the clearance a boundary owes, as settlement's second demand -------------

LABEL_WRAP_ROW_GAP = TOPOLOGIES / "render_labelwrap_row_gap.mmd"

# Fixtures that wrap a station label in the box above row boundary 1, with no
# corridor reserved across that boundary.
WRAP_GROWN_CLEARANCE_CORPUS = (
    TOPOLOGIES / "manual_rl_row_nonconsumer_bypass.mmd",
    TOPOLOGIES / "packed_cell_cellmate_bypass.mmd",
    TOPOLOGIES / "packed_cell_cellmate_bypass_adjacent.mmd",
)

# The clearance postconditions, checked over those plus a fixture whose render
# raises no clearance demand at all, so they hold on a no-op as well as a payment.
CLEARANCE_CORPUS = (LABEL_WRAP_ROW_GAP, *WRAP_GROWN_CLEARANCE_CORPUS)


def _clearance(section_y_gap: float = SECTION_Y_GAP):
    return partial(measure_row_gap_clearance, section_y_gap=section_y_gap)


def _cols_overlap(first, second) -> bool:
    first_end = first.grid_col + first.grid_col_span - 1
    second_end = second.grid_col + second.grid_col_span - 1
    return not (first_end < second.grid_col or second_end < first.grid_col)


def _facing_across_row_boundary(graph, boundary: int):
    """The (upper, lower) box pairs whose columns overlap across *boundary*.

    Only a pair sharing column space owes the boundary anything: two boxes in
    different columns can sit closer vertically without interfering.
    """
    upper = [
        s
        for s in graph.sections.values()
        if s.grid_row + s.grid_row_span - 1 == boundary - 1 and s.bbox_h > 0
    ]
    lower = [
        s for s in graph.sections.values() if s.grid_row == boundary and s.bbox_h > 0
    ]
    return [(u, low) for u in upper for low in lower if _cols_overlap(u, low)]


def _row_boundary_clearance(graph, boundary: int) -> float:
    """The tightest drawn clearance across *boundary*, over the facing pairs."""
    return min(
        low.bbox_y - (u.bbox_y + u.bbox_h)
        for u, low in _facing_across_row_boundary(graph, boundary)
    )


@pytest.mark.parametrize(
    "path", WRAP_GROWN_CLEARANCE_CORPUS, ids=lambda item: item.name
)
def test_a_wrapped_label_is_paid_for_at_placement(path: Path) -> None:
    """The room a wrapped label takes above row boundary 1 is the box's from
    placement, so the boundary owes the render nothing.

    Each fixture wraps a station label in the box above row boundary 1, and no
    route crosses that boundary, so the ledger holds no row-gap reservation
    there.  Placement sizes the box for the wrapped label, so at layout end the
    boundary already clears 82px with no clearance demand, and the render
    makes no settlement move for it.

    The wrap itself is asserted: without it the box never needs the room and
    every assertion below would hold vacuously.
    """
    observed = _rendered_plan(path)
    stations = observed.plan.graph.stations
    assert [
        place
        for place in observed.plan.labels
        if "\n" in place.text and "\n" not in stations[place.station_id].label
    ], "no label wrapped, so the box never needed room for one"

    laid = laid_out(path)
    assert measure_row_gap_clearance(laid, SECTION_Y_GAP) == ()
    assert _row_boundary_clearance(laid, 1) == pytest.approx(82.0)

    route_plan = observed.route_plan
    assert [
        item
        for item in route_plan.reservations
        if isinstance(item.region, RowGapRegion)
    ] == []
    assert [
        item
        for item in route_plan.diagnostics
        if item.code == "envelope-settlement-translation"
    ] == []


def test_the_clearance_demand_states_what_a_grown_box_ate() -> None:
    """The measurement half, exercised on geometry that carries the shortfall.

    Growing the upper box's bottom edge by hand is the same input a render-time
    label wrap produces, and lets the demand be read without a render.
    """
    graph, _plan = _observe(LABEL_WRAP_ROW_GAP)
    assert measure_row_gap_clearance(graph, SECTION_Y_GAP) == ()

    upper = max(
        (pair[0] for pair in _facing_across_row_boundary(graph, 1)),
        key=lambda item: item.bbox_y + item.bbox_h,
    )
    held = _row_boundary_clearance(graph, 1)
    upper.bbox_h += held - SECTION_Y_GAP + 12.0

    (demand,) = measure_row_gap_clearance(graph, SECTION_Y_GAP)
    assert demand.axis is SettlementAxis.ROW
    assert demand.boundary == 1
    assert demand.required == SECTION_Y_GAP
    assert demand.deficit == pytest.approx(12.0)
    assert demand.blocker_section_ids == (upper.id,)
    assert "clearance row boundary 1 owes the box above it" in demand.description


@pytest.mark.parametrize("path", CLEARANCE_CORPUS, ids=lambda item: item.name)
def test_no_row_boundary_the_render_draws_still_owes_clearance(path: Path) -> None:
    """Settlement's postcondition for its second demand, on the drawn geometry."""
    settled, _plan = _settled(path)
    assert measure_row_gap_clearance(settled, SECTION_Y_GAP) == ()


def test_a_boundary_owing_both_demands_is_widened_once_by_the_larger() -> None:
    """Two demands at one coordinate are one translation, not two.

    A corridor deficit and a clearance deficit at the same boundary are paid by
    the same move, so the amount is the maximum of the two and never their sum --
    which is what makes settlement the single owner rather than one more owner.
    The witness's starved boundary has boxes facing across it, so the clearance
    stated there is one they can owe.
    """
    _path, ((axis, boundary),) = SETTLING_WITNESSES["shared-boundary"]
    assert axis is SettlementAxis.ROW

    def settle_with(extra: float | None):
        graph, plan, _clearance_owed = _witness("shared-boundary")
        assert _facing_across_row_boundary(graph, boundary)
        clearance = None
        if extra is not None:
            # Measured against live geometry, like the real one, so paying it
            # closes it rather than restating a figure the sweep cannot satisfy.
            wanted = _row_boundary_clearance(graph, boundary) + extra

            def clearance(live, boundary=boundary, wanted=wanted):
                deficit = wanted - _row_boundary_clearance(live, boundary)
                if deficit <= 0:
                    return ()
                return (
                    BoundaryClearanceDemand(
                        SettlementAxis.ROW,
                        boundary,
                        wanted,
                        deficit,
                        (),
                        f"a stated clearance at row boundary {boundary}",
                    ),
                )

        return settle_route_envelopes(graph, plan, clearance=clearance)

    def at_lowest_boundary(settlement):
        return min(settlement.translations, key=lambda item: item.boundary)

    corridor_only = at_lowest_boundary(settle_with(None))
    assert corridor_only.boundary == boundary
    corridor_deficit = corridor_only.amount

    # A clearance demand smaller than the corridor's changes nothing.
    smaller = at_lowest_boundary(settle_with(corridor_deficit / 4))
    assert smaller.boundary == corridor_only.boundary
    assert smaller.amount == corridor_deficit
    assert smaller.clearance is None

    # A larger one takes over the same single translation, and is not added to it.
    larger = at_lowest_boundary(settle_with(corridor_deficit + 12.0))
    assert larger.boundary == corridor_only.boundary
    assert larger.clearance is not None
    assert larger.amount == pytest.approx(corridor_deficit + 12.0)
    assert larger.amount < 2 * corridor_deficit + 12.0
    assert larger.reservation_ids == corridor_only.reservation_ids


def test_a_clearance_demand_settlement_cannot_close_is_refused() -> None:
    """The postcondition is checked, not assumed from the ownership lemma."""
    graph, plan = _observe(LABEL_WRAP_ROW_GAP)
    before = _geometry(graph)

    def insatiable(_graph):
        return (
            BoundaryClearanceDemand(
                SettlementAxis.ROW, 1, SECTION_Y_GAP, 8.0, (), "an unpayable clearance"
            ),
        )

    with pytest.raises(PhaseInvariantError, match="left a boundary owing clearance"):
        settle_route_envelopes(graph, plan, clearance=insatiable)
    assert _geometry(graph) == before


@pytest.mark.parametrize("path", CLEARANCE_CORPUS, ids=lambda item: item.name)
def test_settling_a_clearance_demand_twice_is_an_exact_no_op(path: Path) -> None:
    graph, plan = _observe(path)
    settle_route_envelopes(graph, plan, clearance=_clearance())
    settled = _geometry(graph)
    second = settle_route_envelopes(graph, plan, clearance=_clearance())
    assert second.translations == ()
    assert _geometry(graph) == settled


@pytest.mark.parametrize("path", CLEARANCE_CORPUS, ids=lambda item: item.name)
def test_a_clearance_translation_never_narrows_a_separation(path: Path) -> None:
    graph, plan = _observe(path)
    before_rows, before_columns = _row_gaps(graph), _column_gaps(graph)
    settle_route_envelopes(graph, plan, clearance=_clearance())
    for key, gap in _row_gaps(graph).items():
        assert gap >= before_rows[key] - 0.01, f"row gap {key} narrowed"
    for key, gap in _column_gaps(graph).items():
        assert gap >= before_columns[key] - 0.01, f"column gap {key} narrowed"


def test_a_user_theme_past_every_built_in_widens_the_canvas_clearance() -> None:
    """A theme drawing wider lines or larger chevrons than any built-in is
    covered by the clearance it lays out with."""
    with metrics_context(line_width=6.0, chevron_size=8.0):
        assert canvas_edge_clearance() == pytest.approx(8.0 + 6.0 / 2)
        with metrics_context(stroke_scale=2.0):
            assert canvas_edge_clearance() == pytest.approx(8.0 + 6.0)


def test_settlement_never_pays_a_record_claim() -> None:
    """A record claim short of its width is a corridor-stage failure, not a
    deficit settlement may translate a boundary to cover: planting a shortfall
    on one raises instead of widening the gap."""
    graph, plan = _observe(TOPOLOGIES / "convergence_fold_diamond.mmd")
    record = next(
        item
        for item in plan.reservations
        if isinstance(item.region, RowGapRegion) and item.record_legs
    )
    realised = realise_reservation(graph, record)
    assert realised is not None and realised.capacity_slack >= 0.0
    owed = realised.capacity_slack + 4.0
    short = replace(
        record,
        negative_side_clearance=record.negative_side_clearance + owed,
        minimum_width=record.minimum_width + owed,
    )

    with pytest.raises(PhaseInvariantError, match="owes a record claim nothing"):
        envelope_settlement._settle_axis(
            graph, plan, (short,), envelope_settlement.ROW_AXIS
        )
