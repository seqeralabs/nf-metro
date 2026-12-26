"""Route reservations preserve corridor ownership and signed final evidence."""

from __future__ import annotations

import copy
import json
import warnings
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from layout_metrics import compute_metrics
from route_plan_records import realised_reservation

import nf_metro.layout.route_reservations as route_reservations
from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout.constants import (
    BUNDLE_TO_BUNDLE_CLEARANCE,
    COORD_TOLERANCE,
    CURVE_RADIUS,
    OFFSET_STEP,
    graph_offset_step,
)
from nf_metro.layout.geometry import cotravelling_lane_clearance
from nf_metro.layout.route_plan import (
    BindingKind,
    DemandAxis,
    ExitTurnDisposition,
    ReservationDecisionKind,
    SharedReferenceId,
    build_route_plan_query,
)
from nf_metro.layout.route_reservations import (
    CanvasRegion,
    CanvasSide,
    ColumnGapRegion,
    CorridorKind,
    CorridorMeasurementScope,
    CorridorOrientation,
    ReservationCoordinateTranslation,
    RowGapRegion,
    realise_reservation,
)
from nf_metro.layout.routing import (
    compute_station_offsets,
    observe_route_edges,
    route_edges,
)
from nf_metro.layout.routing.common import Direction, apply_route_offsets
from nf_metro.layout.routing.families import RouteFamilyId
from nf_metro.layout.routing.reserved_bands import (
    build_reserved_corridors,
    seat_bundle_in_claimed_bands,
)
from nf_metro.manifest import read_manifest
from nf_metro.render.plan import freeze_render_value
from nf_metro.render.svg import (
    build_observed_render_plan,
    build_render_plan,
    emit_render_plan,
)

ROOT = Path(__file__).parents[1]
TOPOLOGIES = ROOT / "examples" / "topologies"
REPORT_HO = ROOT / "tests" / "fixtures" / "route_reservations" / "reportho.metro"
RESERVATION_CORPUS = tuple(
    TOPOLOGIES / name
    for name in (
        "inter_row_wrap_clearance.mmd",
        "cross_row_gap_wrap.mmd",
        "merge_bottom_row_bypass.mmd",
        "corridor_narrow_gap_fallback.mmd",
        "fan_bypass_shared_band.mmd",
        "packed_cell_right_exit_left_entry_wrap.mmd",
        "opposing_bypass_corridor.mmd",
        "opposing_return_row_pair.mmd",
        "lr_to_tb_top_near_vertical.mmd",
        "disjoint_sameline_trunks.mmd",
    )
) + (ROOT / "tests" / "fixtures" / "regressions" / "stacked_collector_fanin.mmd",)

# A record run with a box on one side only of every gap its strips lie in,
# and a leg lying in no gap at all, files no claim: the record's seats hold it.
EXPECTED_RESERVATION_CLAIMS = {
    "inter_row_wrap_clearance.mmd": (
        (21, 1),
        (21, 2),
        (21, 3),
        (22, 1),
        (22, 2),
        (22, 3),
        (23, 1),
        (23, 2),
        (23, 3),
    ),
    "cross_row_gap_wrap.mmd": ((21, 1), (21, 2), (23, 1), (23, 2)),
    "merge_bottom_row_bypass.mmd": ((10, 1), (14, 1)),
    "corridor_narrow_gap_fallback.mmd": (
        (12, 1),
        (12, 2),
        (12, 3),
        (13, 1),
        (13, 2),
        (13, 3),
        (14, 1),
        (14, 3),
    ),
    "fan_bypass_shared_band.mmd": ((9, 1), (9, 2)),
    "packed_cell_right_exit_left_entry_wrap.mmd": (
        (53, 1),
        (55, 1),
        (57, 1),
        (59, 1),
        (65, 2),
        (65, 3),
        (66, 2),
        (67, 1),
        (67, 2),
        (69, 1),
        (69, 2),
        (69, 3),
        (69, 4),
        (70, 1),
        (70, 2),
        (70, 3),
    ),
    "opposing_bypass_corridor.mmd": (
        (20, 1),
        (20, 2),
        (22, 1),
        (22, 2),
        (23, 1),
        (23, 2),
        (24, 1),
        (24, 2),
    ),
    "opposing_return_row_pair.mmd": (
        (10, 1),
        (10, 2),
        (11, 1),
        (11, 2),
    ),
    "lr_to_tb_top_near_vertical.mmd": ((4, 1), (4, 2)),
    "disjoint_sameline_trunks.mmd": (
        (17, 1),
        (17, 2),
        (17, 3),
        (19, 1),
        (19, 2),
        (19, 3),
        (21, 1),
        (21, 2),
        (21, 3),
        (22, 1),
        (22, 2),
        (22, 3),
    ),
    "stacked_collector_fanin.mmd": (
        *((rank, 1) for rank in (198, 200, 202, 212, 213, 214)),
        *((rank, 2) for rank in (198, 200, 202, 204, 206, *range(208, 218))),
        *((rank, 3) for rank in (198, 200, 202, 204, 206, *range(208, 218))),
    ),
}


def _observe(path: Path):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
        observation = observe_route_edges(
            graph, station_offsets=compute_station_offsets(graph)
        )
    return graph, observation.routes, observation.plan


def _assert_runs_in_the_canvas_margin(graph, reservation) -> None:
    """A canvas corridor's claims lie beyond every placed section's extreme.

    A run merely outside the sections it happens to pass beside is an interior
    corridor, so the comparison is against the whole map's content: without it a
    canvas record cannot be told apart from a misfiled gap record.
    """
    placed = tuple(
        section
        for section in graph.sections.values()
        if section.bbox_w > 0 and section.bbox_h > 0
    )
    assert placed
    side = reservation.region.side
    if side is CanvasSide.TOP:
        limit, beyond = min(item.bbox_y for item in placed), -1.0
    elif side is CanvasSide.BOTTOM:
        limit, beyond = max(item.bbox_y + item.bbox_h for item in placed), 1.0
    elif side is CanvasSide.LEFT:
        limit, beyond = min(item.bbox_x for item in placed), -1.0
    else:
        limit, beyond = max(item.bbox_x + item.bbox_w for item in placed), 1.0
    for claim in reservation.claims:
        assert (claim.allocation_coordinate - limit) * beyond > 0, (
            f"{side.value} canvas claim at {claim.allocation_coordinate} "
            f"is inside the content extreme {limit}"
        )


def _reservation_order(plan, reservation):
    system_rank = {item.id: rank for rank, item in enumerate(plan.systems)}
    member_rank = {item.id: rank for rank, item in enumerate(plan.members)}
    region = reservation.region
    if isinstance(region, RowGapRegion):
        region_key = region.kind.value, region.upper_row, region.lower_row
    elif isinstance(region, ColumnGapRegion):
        region_key = region.kind.value, region.left_column, region.right_column
    else:
        region_key = region.kind.value, list(CanvasSide).index(region.side), -1
    return (
        list(CorridorOrientation).index(reservation.orientation),
        region_key,
        reservation.span.min_column,
        reservation.span.max_column,
        reservation.span.min_row,
        reservation.span.max_row,
        system_rank[reservation.system_id],
        min(member_rank[item] for item in reservation.claimant_member_ids),
        reservation.id,
    )


def test_reportho_preserves_the_full_authored_corridor() -> None:
    """The report trunk is one run under the whole top row to report's riser.

    Every feeder of the report line joins one horizontal run in the row gap,
    held the row-gap clearance below fetch_ortho's bottom and above report's
    header, which ends in the column gap before report and never passes under
    it.  Nothing stands under columns 1-4, so the gap is open below and the
    run is checked on the drawing rather than through a reservation.
    """
    graph, routes, plan = _observe(REPORT_HO)
    build_route_plan_query(plan)
    report_routes = {
        route.edge.source: route.points
        for route in routes
        if route.line_id == "report"
        and route.edge.target == "__merge_report__entry_left__report"
    }
    assert set(report_routes) == {
        f"__junction_{name}__exit_right"
        for name in ("input", "fetch_ortho", "merge_ids", "score_orthologs")
    }
    fetch_ortho = graph.sections["fetch_ortho"]
    report = graph.sections["report"]
    gap_top = fetch_ortho.bbox_y + fetch_ortho.bbox_h
    runs = {
        source: [
            (start, end)
            for start, end in zip(points, points[1:])
            if start[1] == end[1] and gap_top < start[1] < report.bbox_y
        ]
        for source, points in report_routes.items()
    }
    ((trunk_start, trunk_end),) = runs["__junction_input__exit_right"]
    trunk_y = trunk_start[1]
    assert {
        start[1] for source_runs in runs.values() for start, _end in source_runs
    } == {trunk_y}

    negative, positive, _keepouts = route_reservations._clearances(
        CorridorOrientation.HORIZONTAL, RowGapRegion(0, 1)
    )
    assert trunk_y - gap_top == pytest.approx(negative)
    assert report.bbox_y - trunk_y == pytest.approx(positive)
    assert trunk_start[0] < fetch_ortho.bbox_x
    score_orthologs = graph.sections["score_orthologs"]
    assert score_orthologs.bbox_x + score_orthologs.bbox_w < trunk_end[0]
    assert trunk_end[0] < report.bbox_x
    riser = report_routes["__junction_score_orthologs__exit_right"][-1]
    assert riser[0] == trunk_end[0]


def test_reportho_plans_its_source_turns_on_distinct_axes() -> None:
    _graph, _routes, plan = _observe(REPORT_HO)
    exit_turn_plan = next(
        item
        for item in plan.exit_turn_plans
        if item.source_id == "__junction_score_orthologs__exit_right"
    )

    assert exit_turn_plan.disposition is ExitTurnDisposition.PLANNED
    assert exit_turn_plan.legacy_reason is None
    coordinates = [axis.coordinate for axis in exit_turn_plan.axes]
    assert len(coordinates) == len(set(coordinates)) >= 2


def test_reportho_ownership_does_not_depend_on_resolved_section_pairs() -> None:
    """A corridor is bounded by the box beside it, not by the sections it links.

    The samplesheets channel between fetch_seqs and merge_ids carries no
    connector of merge_ids, which still bounds it.
    """
    graph, _routes, plan = _observe(REPORT_HO)
    (reservation,) = (
        item for item in plan.reservations if item.region == ColumnGapRegion(2, 3)
    )
    assert graph.route_topology is not None
    connector_by_id = {
        connector.id: connector for connector in graph.route_topology.connectors
    }
    linked = {
        section
        for item in reservation.connector_ids
        for section in (
            connector_by_id[item].source_section,
            connector_by_id[item].target_section,
        )
    }
    physical_section_pairs = {
        (
            graph.stations[edge.source].section_id,
            graph.stations[edge.target].section_id,
        )
        for edge in graph.edges
    }
    assert "merge_ids" not in linked
    assert not any(
        {"merge_ids", section} <= set(pair)
        for pair in physical_section_pairs
        for section in linked
    )
    realised = realised_reservation(plan, reservation.id)
    assert realised is not None
    assert "merge_ids" in {
        item.removeprefix("section-left:") for item in realised.positive_blocker_ids
    }


@pytest.mark.parametrize(
    ("name", "kind", "region_type"),
    (
        (
            "inter_row_wrap_clearance.mmd",
            CorridorKind.DIRECT_INTER_ROW_BAND,
            RowGapRegion,
        ),
        ("route_around_intervening.mmd", CorridorKind.BYPASS_BAND, CanvasRegion),
        ("cross_col_top_entry.mmd", CorridorKind.OVER_TOP_BAND, CanvasRegion),
        (
            "merge_bottom_row_bypass.mmd",
            CorridorKind.INTER_COLUMN_CHANNEL,
            ColumnGapRegion,
        ),
    ),
)
def test_supported_corridor_families_publish_complete_records(
    name: str, kind: CorridorKind, region_type: type
) -> None:
    graph, _routes, plan = _observe(TOPOLOGIES / name)
    query = build_route_plan_query(plan)
    reservation = next(
        item
        for item in plan.reservations
        if item.kind is kind and isinstance(item.region, region_type)
    )

    if isinstance(reservation.region, CanvasRegion):
        _assert_runs_in_the_canvas_margin(graph, reservation)
    assert reservation.connector_ids
    assert reservation.claimant_member_ids
    assert reservation.claims
    assert reservation.route_family_ids
    assert reservation.keep_out_classes
    assert reservation.provenance
    if reservation.record_legs:
        assert reservation.minimum_width == pytest.approx(
            (reservation.lane_count - 1) * graph_offset_step(graph)
        )
    else:
        assert reservation.minimum_width > 0
    references = {item.id: item for item in plan.shared_references}
    assert references[reservation.reference_id].claimant_member_ids == (
        reservation.claimant_member_ids
    )
    (demand_id,) = reservation.demand_ids
    demand = query.demand(demand_id)
    assert demand.span == reservation.span
    assert demand.lane_count == reservation.lane_count
    assert demand.minimum_size == reservation.minimum_width
    assert query.reservation(reservation.id) is reservation
    assert reservation in plan.reservations


def test_narrow_corridor_retains_the_original_demand() -> None:
    """A wrap run whose topology gap is too narrow keeps its full demand.

    The measurement never shrinks the band to whatever fits, so the record
    reports the shortfall instead of certifying a corridor narrower than the
    bundle occupies.  The gap is narrowed under a settled wrap corridor by
    raising the box below it.
    """
    graph, _routes, plan = _observe(TOPOLOGIES / "around_section_below.mmd")
    (reservation,) = (
        item
        for item in plan.reservations
        if RouteFamilyId.LEFT_ENTRY_WRAP in item.route_family_ids
        and isinstance(item.region, RowGapRegion)
        and item.measurement_scope is CorridorMeasurementScope.TOPOLOGY_SPAN
    )
    settled = realised_reservation(plan, reservation.id)
    assert settled is not None
    assert settled.capacity_slack == pytest.approx(0.0)
    assert settled.positive_blocker_ids == ("section-header:middle",)

    shortfall = 3 * OFFSET_STEP
    graph.sections["middle"].bbox_y -= shortfall
    narrowed = realise_reservation(graph, reservation)
    assert narrowed is not None

    assert narrowed.available_width == pytest.approx(
        settled.available_width - shortfall
    )
    assert narrowed.required_width == pytest.approx(reservation.minimum_width)
    assert narrowed.capacity_slack == pytest.approx(-shortfall)
    (diagnostic,) = route_reservations._diagnostics(plan.reservations, (narrowed,))
    assert diagnostic.reservation_id == reservation.id


@pytest.mark.parametrize(
    "name",
    (
        "route_around_intervening.mmd",
        "packed_cell_cellmate_bypass.mmd",
    ),
)
def test_native_canvas_detours_do_not_manufacture_topology_gap_intent(
    name: str,
) -> None:
    graph, _routes, plan = _observe(TOPOLOGIES / name)
    bypasses = tuple(
        item
        for item in plan.reservations
        if item.route_family_ids == (RouteFamilyId.BYPASS_FAMILY,)
        and isinstance(item.region, CanvasRegion)
    )

    assert bypasses
    assert all(
        item.measurement_scope is CorridorMeasurementScope.OBSERVED_RUN
        for item in bypasses
    )
    for reservation in bypasses:
        _assert_runs_in_the_canvas_margin(graph, reservation)


@pytest.mark.parametrize(
    "name",
    (
        "merge_around_below_leftmost.mmd",
        "merge_leftmost_sink_branch.mmd",
    ),
)
def test_canvas_left_merge_risers_do_not_claim_a_nearest_column_gap(
    name: str,
) -> None:
    _graph, _routes, plan = _observe(TOPOLOGIES / name)

    assert any(
        item.route_family_ids == (RouteFamilyId.MERGE_TRUNK_AROUND_BELOW,)
        and item.region == CanvasRegion(CanvasSide.LEFT)
        and item.measurement_scope is CorridorMeasurementScope.OBSERVED_RUN
        for item in plan.reservations
    )
    realised_by_id = {item.reservation_id: item for item in plan.realised_reservations}
    assert all(
        realised_by_id[item.id].negative_side_slack >= 0
        and realised_by_id[item.id].positive_side_slack >= 0
        for item in plan.reservations
        if item.route_family_ids == (RouteFamilyId.MERGE_TRUNK_AROUND_BELOW,)
        and isinstance(item.region, ColumnGapRegion)
        and item.measurement_scope is CorridorMeasurementScope.TOPOLOGY_SPAN
    )


def test_plain_l_shape_does_not_publish_a_horizontal_wrap_band() -> None:
    _graph, _routes, plain_plan = _observe(
        TOPOLOGIES / "fanout_line_reused_nonadjacent_leg.mmd"
    )
    _graph, _routes, wrap_plan = _observe(TOPOLOGIES / "inter_row_wrap_clearance.mmd")

    assert all(
        not isinstance(item.region, RowGapRegion) for item in plain_plan.reservations
    )
    assert any(
        item.kind is CorridorKind.DIRECT_INTER_ROW_BAND
        and isinstance(item.region, RowGapRegion)
        for item in wrap_plan.reservations
    )


def test_coincident_concurrent_approaches_share_one_physical_lane() -> None:
    """The three ``main`` approaches through the column 0/1 gap are filed one
    per record strip, and all of them stand on one coordinate in one lane."""
    _graph, _routes, plan = _observe(TOPOLOGIES / "multi_input_convergence.mmd")
    reservations = [
        item
        for item in plan.reservations
        if item.kind is CorridorKind.INTER_COLUMN_CHANNEL
        and isinstance(item.region, ColumnGapRegion)
        and item.region.right_column == 1
    ]
    members = {member.id: member for member in plan.members}
    claims = [claim for item in reservations for claim in item.claims]

    assert len(claims) == 3
    assert all(item.lane_count == 1 for item in reservations)
    assert len({claim.allocation_coordinate for claim in claims}) == 1
    assert {members[claim.member_id].line_id for claim in claims} == {"main"}


def test_stacked_collector_reuses_three_lanes_across_twelve_claims() -> None:
    """Twelve claims share one three-line channel in the column 0/1 gap.

    They are recorded as more than one reservation because the evidence that
    bounds them differs -- a topology span for the claims whose span has a
    section on each side of the boundary, the observed run for the rest -- so
    what the ledger holds is several records of one physical bundle.
    """
    path = ROOT / "tests" / "fixtures" / "regressions" / "stacked_collector_fanin.mmd"
    graph, _routes, plan = _observe(path)
    channel = tuple(
        item
        for item in plan.reservations
        if item.kind is CorridorKind.INTER_COLUMN_CHANNEL
        and isinstance(item.region, ColumnGapRegion)
        and (item.region.left_column, item.region.right_column) == (0, 1)
    )
    assert sum(len(item.claims) for item in channel) == 12
    for reservation in channel:
        assert reservation.lane_count == 3
        assert reservation.bundle_width == pytest.approx(8.0)
        assert {
            round(claim.allocation_coordinate, 1) for claim in reservation.claims
        } == {464.0, 468.0, 472.0}
        realised = realise_reservation(graph, reservation)
        assert realised is not None
        assert realised.available_width > 0
        assert realised.capacity_slack >= -0.01


def test_asymmetric_grid_spans_select_provenance_on_the_canonical_axes() -> None:
    path = ROOT / "tests" / "fixtures" / "regressions" / "stacked_collector_fanin.mmd"
    graph, _routes, plan = _observe(path)
    asymmetric_sections = {
        section.id
        for section in graph.sections.values()
        if section.grid_row_span != section.grid_col_span
    }
    assert asymmetric_sections

    for reservation in plan.reservations:
        expected = {
            section.id
            for section in graph.sections.values()
            if reservation.span.min_column
            <= section.grid_col + section.grid_col_span - 1
            and section.grid_col <= reservation.span.max_column
            and reservation.span.min_row <= section.grid_row + section.grid_row_span - 1
            and section.grid_row <= reservation.span.max_row
        }
        actual = {
            item.subject_id
            for item in reservation.provenance
            if item.kind is ReservationDecisionKind.SECTION_GRID
        }
        assert actual == expected


@pytest.mark.parametrize(
    "path",
    (
        ROOT / "examples" / "showcase" / "seqinspector.mmd",
        TOPOLOGIES / "bottom_row_climb_clear_corridor.mmd",
        TOPOLOGIES / "convergent_offrow_exit_climb.mmd",
        TOPOLOGIES / "exit_corner_offset_dogleg.mmd",
    ),
    ids=lambda path: path.name,
)
def test_claim_ranges_reference_the_exact_final_point_pairs(path: Path) -> None:
    graph, routes, plan = _observe(path)
    offsets = compute_station_offsets(graph)

    for reservation in plan.reservations:
        for claim in reservation.claims:
            points = apply_route_offsets(routes[claim.path_rank], offsets)
            assert claim.segment_end_rank < len(points) - 1
            start = points[claim.segment_rank]
            end = points[claim.segment_end_rank + 1]
            if reservation.orientation is CorridorOrientation.HORIZONTAL:
                expected_start, expected_end = sorted((start[0], end[0]))
                expected_coordinate = start[1]
            else:
                expected_start, expected_end = sorted((start[1], end[1]))
                expected_coordinate = start[0]
            assert claim.longitudinal_start == pytest.approx(expected_start)
            assert claim.longitudinal_end == pytest.approx(expected_end)
            assert claim.allocation_coordinate == pytest.approx(expected_coordinate)


def test_opposing_routes_remain_separate_directional_claims() -> None:
    _graph, _routes, plan = _observe(TOPOLOGIES / "opposing_return_row_pair.mmd")
    row_claims = tuple(
        item for item in plan.reservations if isinstance(item.region, RowGapRegion)
    )
    assert {item.direction for item in row_claims} == {Direction.R, Direction.L}
    assert all(item.lane_count == 1 for item in row_claims)
    assert len({item.id for item in row_claims}) == len(row_claims)


def test_large_valid_slack_is_not_reported_as_waste() -> None:
    """The widest corridor's return climb stands beside its section, at its
    clearance on the positive side, so all its slack lies on the other side;
    slack that large is valid room and no diagnostic calls it waste."""
    _graph, _routes, plan = _observe(TOPOLOGIES / "opposing_return_row_pair.mmd")
    realised = max(plan.realised_reservations, key=lambda item: item.capacity_slack)
    assert realised.capacity_slack == pytest.approx(228.0)
    assert realised.negative_side_slack > 0
    assert realised.positive_side_slack == pytest.approx(0.0)
    assert all(
        item.reservation_id != realised.reservation_id
        for item in plan.reservation_diagnostics
    )


def test_disjoint_bypass_descents_read_their_observed_gap_allocation() -> None:
    graph, routes, plan = _observe(TOPOLOGIES / "disjoint_sameline_trunks.mmd")
    corridors = build_reserved_corridors(graph, plan)
    descent_routes = tuple(
        route for route in routes if route.edge.source == "secC__exit_right"
    )
    assert {route.line_id for route in descent_routes} == {"a", "b"}

    built_columns = {"a": 556.0, "b": 560.0}
    lanes = [
        (
            (route.edge.source, route.edge.target, route.line_id),
            built_columns[route.line_id],
        )
        for route in descent_routes
    ]
    bands = {
        route.line_id: corridors.for_segment(
            route.edge.source, route.edge.target, route.line_id, 1
        )
        for route in descent_routes
    }

    assert all(band is not None for band in bands.values())
    assert {line_id: band.allocation for line_id, band in bands.items()} == {
        "a": 552.0,
        "b": 556.0,
    }
    assert seat_bundle_in_claimed_bands(
        corridors, lanes, rank=1, consume_allocations=True
    ) == pytest.approx(-4.0)

    claimant_ids = tuple(
        member.id for member in plan.members if member.edge.source == "secC__exit_right"
    )
    translated = build_reserved_corridors(
        graph,
        plan,
        (
            ReservationCoordinateTranslation(
                DemandAxis.X,
                0.0,
                12.0,
                fully_owned_member_ids=claimant_ids,
            ),
        ),
    )
    translated_bands = {
        route.line_id: translated.for_segment(
            route.edge.source, route.edge.target, route.line_id, 1
        )
        for route in descent_routes
    }
    assert all(band is not None for band in translated_bands.values())
    assert {line_id: band.allocation for line_id, band in translated_bands.items()} == {
        "a": 564.0,
        "b": 568.0,
    }


def test_reservation_corpus_has_one_linked_record_per_observed_claim() -> None:
    for path in RESERVATION_CORPUS:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
            observed = build_observed_render_plan(graph, resolve_theme(graph))
        routes = observed.plan.routes
        plan = observed.route_plan
        build_route_plan_query(plan)
        bindings = {item.member_id: item for item in plan.bindings}
        reservation_reference_ids = {item.reference_id for item in plan.reservations}
        reservation_demand_ids = {
            demand_id for item in plan.reservations for demand_id in item.demand_ids
        }
        assert sum(
            item.id in reservation_reference_ids for item in plan.shared_references
        ) == len(plan.reservations), path
        assert sum(item.id in reservation_demand_ids for item in plan.demands) == len(
            plan.reservations
        ), path
        assert plan.reservations, path
        assert tuple(plan.reservations) == tuple(
            sorted(
                plan.reservations,
                key=lambda item: _reservation_order(plan, item),
            )
        ), path
        realised_ids = {item.reservation_id for item in plan.realised_reservations}
        claims = tuple(
            (claim.path_id, claim.segment_rank)
            for reservation in plan.reservations
            for claim in reservation.claims
        )
        path_id_by_rank = {
            binding.path_rank: binding.path_id
            for binding in plan.bindings
            if binding.kind is BindingKind.EMITTED
        }
        expected_claims = {
            (path_id_by_rank[path_rank], segment_rank)
            for path_rank, segment_rank in EXPECTED_RESERVATION_CLAIMS[path.name]
        }
        assert len(claims) == len(set(claims)), path
        assert set(claims) == expected_claims, path
        for reservation in plan.reservations:
            assert reservation.lane_count == len(reservation.lanes), path
            assert sorted(
                index for lane in reservation.lanes for index in lane.claim_indices
            ) == list(range(len(reservation.claims))), path
            assert len(
                {
                    (item.path_rank, item.segment_rank, item.segment_end_rank)
                    for item in reservation.claims
                }
            ) == len(reservation.claims), path
            # The published claim records the demand settlement consumed; the
            # drawn segment is the outcome, which the router may seat anywhere
            # inside the reservation's band.  The two therefore agree on
            # identity and overlap, not on exact coordinates.
            for claim in reservation.claims:
                assert claim.path_rank < len(routes), path
                start = routes[claim.path_rank].points[claim.segment_rank]
                end = routes[claim.path_rank].points[claim.segment_end_rank + 1]
                horizontal = reservation.orientation is CorridorOrientation.HORIZONTAL
                travel = 0 if horizontal else 1
                drawn_lo = min(start[travel], end[travel])
                drawn_hi = max(start[travel], end[travel])
                assert drawn_lo < claim.longitudinal_end, path
                assert drawn_hi > claim.longitudinal_start, path
                binding = bindings[claim.member_id]
                assert binding.kind is BindingKind.EMITTED, path
                assert binding.path_id == claim.path_id, path
                assert binding.path_rank == claim.path_rank, path
            assert reservation.id in realised_ids, path
        assert tuple(
            item.reservation_id for item in plan.realised_reservations
        ) == tuple(item.id for item in plan.reservations if item.id in realised_ids), (
            path
        )
        assert tuple(
            item.reservation_id for item in plan.reservation_diagnostics
        ) == tuple(
            item.id
            for item in plan.reservations
            if any(
                diagnostic.reservation_id == item.id
                for diagnostic in plan.reservation_diagnostics
            )
        ), path


@pytest.mark.parametrize(
    "name",
    (
        "fan_bypass_shared_band.mmd",
        "cross_row_gap_wrap.mmd",
        "merge_bottom_row_bypass.mmd",
        "bottom_row_climb_clear_corridor.mmd",
    ),
)
def test_observed_run_blockers_intersect_the_exact_final_run(name: str) -> None:
    path = TOPOLOGIES / name
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    observed = build_observed_render_plan(graph, resolve_theme(graph))
    build_route_plan_query(observed.route_plan)

    assert len(observed.route_plan.realised_reservations) == len(
        observed.route_plan.reservations
    )
    for reservation in observed.route_plan.reservations:
        if reservation.measurement_scope is not CorridorMeasurementScope.OBSERVED_RUN:
            continue
        realised = realised_reservation(observed.route_plan, reservation.id)
        assert realised is not None
        for blocker_id in (
            *realised.negative_blocker_ids,
            *realised.positive_blocker_ids,
        ):
            if blocker_id.startswith("canvas:"):
                continue
            section = graph.sections[blocker_id.split(":", 1)[1]]
            if realised.longitudinal_axis.value == "x":
                section_start = section.bbox_x
                section_end = section.bbox_x + section.bbox_w
            else:
                section_start = section.bbox_y
                section_end = section.bbox_y + section.bbox_h
            assert min(realised.longitudinal_end, section_end) > max(
                realised.longitudinal_start, section_start
            )


@pytest.mark.parametrize(
    "path",
    RESERVATION_CORPUS + (TOPOLOGIES / "fan_in_merge.mmd", REPORT_HO),
    ids=lambda path: path.name,
)
def test_observed_render_plan_is_byte_and_metric_neutral(path: Path) -> None:
    source = path.read_text()
    source_dir = str(path.parent)
    plain_graph = prepare_graph(source, source_dir=source_dir)
    observed_graph = prepare_graph(source, source_dir=source_dir)
    if path == REPORT_HO:
        plain_graph.permissive = True
        observed_graph.permissive = True
    plain_plan = build_render_plan(plain_graph, resolve_theme(plain_graph))
    observed = build_observed_render_plan(observed_graph, resolve_theme(observed_graph))

    assert freeze_render_value(observed.plan) == freeze_render_value(plain_plan)
    plain_svg = emit_render_plan(plain_plan)
    observed_svg = emit_render_plan(observed.plan)
    assert observed_svg == plain_svg
    assert read_manifest(observed_svg) == read_manifest(plain_svg)
    assert json.dumps(
        compute_metrics(observed_graph, plan=observed.plan), sort_keys=True
    ) == json.dumps(compute_metrics(plain_graph, plan=plain_plan), sort_keys=True)
    assert observed.route_plan.reservations
    assert len(observed.route_plan.realised_reservations) == len(
        observed.route_plan.reservations
    )


@pytest.mark.parametrize(
    "path",
    RESERVATION_CORPUS + (REPORT_HO,),
    ids=lambda path: path.name,
)
def test_observer_toggle_preserves_settled_graph_and_raw_routes(path: Path) -> None:
    source = path.read_text()
    source_dir = str(path.parent)
    observed_graph = prepare_graph(source, source_dir=source_dir)
    graph_before = copy.deepcopy(observed_graph)
    offsets = compute_station_offsets(observed_graph)
    observation = observe_route_edges(observed_graph, station_offsets=offsets)
    assert observed_graph == graph_before

    plain_graph = prepare_graph(source, source_dir=source_dir)
    plain_routes = route_edges(
        plain_graph, station_offsets=compute_station_offsets(plain_graph)
    )
    assert observed_graph == plain_graph
    assert freeze_render_value(observation.routes) == freeze_render_value(plain_routes)


def test_query_rejects_a_reservation_with_an_unknown_reference() -> None:
    _graph, _routes, plan = _observe(REPORT_HO)
    reservation = plan.reservations[0]
    malformed = replace(
        reservation, reference_id=SharedReferenceId("missing-reference")
    )
    malformed_plan = replace(
        plan,
        reservations=tuple(
            malformed if item.id == reservation.id else item
            for item in plan.reservations
        ),
    )

    with pytest.raises(ValueError, match="unknown shared reference"):
        build_route_plan_query(malformed_plan)


@pytest.mark.parametrize(
    ("same_line", "counter_running", "expected"),
    [
        (True, False, 0.0),
        (False, False, OFFSET_STEP),
        (True, True, CURVE_RADIUS + COORD_TOLERANCE),
        (False, True, BUNDLE_TO_BUNDLE_CLEARANCE),
    ],
)
def test_cotravelling_lanes_ask_for_the_clearance_their_pairing_needs(
    same_line: bool, counter_running: bool, expected: float
) -> None:
    """The four pairings of one corridor's lanes, and what each owes the other.

    Two tracks of one line travelling the same way are fused deliberately and
    ask for nothing; distinct lines going the same way nest one step apart; a
    line's own return leg has to clear the turn it came out of; two distinct
    lines running against each other are separate bundles.
    """
    assert cotravelling_lane_clearance(
        same_line=same_line,
        counter_running=counter_running,
        curve_radius=CURVE_RADIUS,
    ) == pytest.approx(expected)


# Two single-lane row-gap corridors of different lines crossing one boundary,
# drawn exactly the clearance their pairing owes apart.
CONFINED_PEERS = TOPOLOGIES / "reversed_section_junction_reseat.mmd"


def test_a_boundary_is_sized_for_the_corridors_confined_with_each_other() -> None:
    """A corridor's boundary carries the peers drawn beside it, not just itself.

    Both corridors here hold one lane, so their own bundles ask for nothing;
    what the boundary owes is the room to draw the two of them clear of one
    another.  Each is charged that room, so the boundary is asked for a width
    that holds both rather than either alone.
    """
    _graph, _routes, plan = _observe(CONFINED_PEERS)
    corridors = [
        item
        for item in plan.reservations
        if isinstance(item.region, RowGapRegion) and item.region.lower_row == 1
    ]
    assert len(corridors) == 2, "fixture no longer confines two row corridors"
    line_of = {member.id: member.line_id for member in plan.members}
    lines = {line_of[claim.member_id] for item in corridors for claim in item.claims}
    directions = {item.direction for item in corridors}
    assert len(lines) == 2

    owed = cotravelling_lane_clearance(
        same_line=False,
        counter_running=len(directions) == 2,
        curve_radius=CURVE_RADIUS,
    )
    assert owed > 0
    coordinates = sorted(
        claim.allocation_coordinate for item in corridors for claim in item.claims
    )
    assert coordinates[1] - coordinates[0] == pytest.approx(owed)
    for corridor in corridors:
        assert corridor.bundle_width == pytest.approx(0.0)
        assert corridor.peer_width == pytest.approx(owed)
        assert corridor.minimum_width == pytest.approx(
            corridor.negative_side_clearance + corridor.positive_side_clearance + owed
        )


# A row corridor whose run ends at a station inside the box that would
# otherwise bound it from below.
LANDING_BOX = ROOT / "tests" / "fixtures" / "tb_exit_terminal_on_carrier.mmd"


def test_a_box_a_corridors_run_ends_inside_does_not_bound_its_boundary() -> None:
    """A box the run has entered offers no clearance the run can be held off.

    Two corridors cross this fixture's row 0/1 boundary, and ``quantification``
    sits below it in the path of both.  The one whose run stops at a station
    inside that box reads past it to ``te``; the one that merely spans the
    boundary is bounded by it.  Contrasting the pair is what shows the exclusion
    doing the work rather than the box being out of reach.
    """
    graph, _routes, plan = _observe(LANDING_BOX)
    build_route_plan_query(plan)
    corridors = {
        item.measurement_scope: item
        for item in plan.reservations
        if isinstance(item.region, RowGapRegion) and item.region.lower_row == 1
    }
    landed = corridors[CorridorMeasurementScope.OBSERVED_RUN]
    passing = corridors[CorridorMeasurementScope.RECORD_STRIP]
    assert landed.landing_section_ids == ("quantification",)
    assert passing.landing_section_ids == ()
    assert graph.sections["quantification"].bbox_y < graph.sections["te"].bbox_y

    landed_realised = realised_reservation(plan, landed.id)
    passing_realised = realised_reservation(plan, passing.id)
    assert landed_realised is not None and passing_realised is not None
    assert passing_realised.positive_blocker_ids == ("section-header:quantification",)
    assert landed_realised.positive_blocker_ids == ("section-header:te",)
    assert landed_realised.region_end == pytest.approx(graph.sections["te"].bbox_y)


# A fan plan that emits its runs from a junction standing in the row gap the
# second leg turns along.
LAUNCH_ANCHORED = TOPOLOGIES / "bottom_exit_stacked_right_entry_fan.mmd"


def test_a_launch_station_bounds_the_boundary_its_runs_turn_into() -> None:
    """A fork the plan launches from is an edge no widening of the far side moves.

    The plan owes its fork a lead-in before the run may turn along the corridor,
    so the band the reservation states starts where that runway ends rather than
    at the box edge below it.
    """
    graph, _routes, plan = _observe(LAUNCH_ANCHORED)
    build_route_plan_query(plan)
    corridor = next(
        item
        for item in plan.reservations
        if isinstance(item.region, RowGapRegion) and item.launch_anchors
    )
    (anchor,) = corridor.launch_anchors
    assert anchor.station_id == "__junction_source__exit_bottom"

    realised = realised_reservation(plan, corridor.id)
    assert realised is not None
    assert realised.negative_blocker_ids == (f"launch-anchor:{anchor.station_id}",)
    assert realised.region_start == pytest.approx(
        graph.stations[anchor.station_id].y
        + anchor.runway
        - corridor.negative_side_clearance
    )


def test_a_reservation_lands_only_in_a_box_every_claim_ends_inside() -> None:
    """One reservation states one measurement for all its claims, so a box
    only one claim's run ends inside still bounds the boundary for the claims
    that pass it: the reservation's landing set is the intersection of its
    claims' sets, never their union."""

    def claims(*landings: tuple[str, ...]) -> tuple:
        return tuple(SimpleNamespace(landing_section_ids=item) for item in landings)

    shared = route_reservations._shared_landing_sections
    assert shared(claims(("report",), (), ())) == ()
    assert shared(claims(("report",), ("report",))) == ("report",)
    assert shared(claims(("a", "report"), ("report", "z"))) == ("report",)


def test_a_run_after_a_diagonal_keeps_its_own_point_indices() -> None:
    """A claim names the polyline points its run spans, so a diagonal leg
    before it shifts its indices rather than vanishing from the count."""
    segments = route_reservations._maximal_axis_segments(
        [(0.0, 0.0), (10.0, 10.0), (30.0, 10.0), (50.0, 10.0), (50.0, 40.0)]
    )
    assert [
        (item.rank, item.end_rank, item.orientation, item.span_start, item.span_end)
        for item in segments
    ] == [
        (1, 2, CorridorOrientation.HORIZONTAL, 10.0, 50.0),
        (3, 3, CorridorOrientation.VERTICAL, 10.0, 40.0),
    ]
    assert segments[0].coordinate == 10.0
    assert segments[1].coordinate == 50.0
