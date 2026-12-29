"""The lanes a map's corridor runs are drawn on: entry slots, counter-running
lines, and the sections and corridors a run stays clear of or inside."""

from __future__ import annotations

import warnings
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from conftest import curve_abort_softened, is_curve_abort_fixture, render_map_file
from hash_seed_oracle import observe_across_hash_seeds

from nf_metro.api import prepare_graph, render_string, resolve_theme
from nf_metro.layout.routing.common import graph_offset_step
from nf_metro.parser.model import PermissiveGuardWarning
from nf_metro.render import svg

ROOT = Path(__file__).parents[1]
REGRESSIONS = ROOT / "tests" / "fixtures" / "regressions"
DATA = ROOT / "tests" / "data"


def _observed(path: Path) -> Any:
    with warnings.catch_warnings(), curve_abort_softened(is_curve_abort_fixture(path)):
        warnings.simplefilter("ignore")
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
        return svg.build_observed_render_plan(graph, resolve_theme(graph))


@pytest.mark.parametrize(
    "path",
    [
        REGRESSIONS / "cohort_pinned_lane_forced_crossing.mmd",
        REGRESSIONS / "cohort_reverse_frame_seating.mmd",
        REGRESSIONS / "cohort_pinned_member_past_fixed_lane.mmd",
        REGRESSIONS / "cohort_corner_turn_order.mmd",
        DATA / "cohort_region_floor_lift.mmd",
        DATA / "cohort_region_exit_riser.mmd",
    ],
    ids=lambda path: path.stem,
)
def test_contended_corridor_map_renders(path: Path) -> None:
    """Lanes that turn together, cross or share a row gap with fixed runs hold
    the render's curve invariants."""
    render_map_file(path)


def test_a_junction_fed_gap_renders_at_heavy_stroke() -> None:
    path = REGRESSIONS / "cohort_junction_fed_gap_boundary.mmd"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        render_string(
            path.read_text(),
            layout_options={
                "compact_offsets": False,
                "stroke_scale": 1.5,
                "line_order": "span",
            },
            source_dir=str(path.parent),
        )


def test_no_run_crosses_a_section_it_does_not_serve() -> None:
    """Red's run from its junction to ``upper_right`` passes beside ``middle``
    and under it, not through it."""
    observed = _observed(DATA / "cohort_region_beside_section.mmd")
    graph = observed.plan.graph
    crossings = []
    for route in observed.plan.routes:
        ends = {
            graph.stations[station_id].section_id
            for station_id in (route.edge.source, route.edge.target)
        }
        for section in graph.sections.values():
            if section.id in ends:
                continue
            box = (
                (section.bbox_x, section.bbox_x + section.bbox_w),
                (section.bbox_y, section.bbox_y + section.bbox_h),
            )
            for start, end in pairwise(route.points):
                axis = 1 if start[1] == end[1] else 0
                across, along = box[axis], box[1 - axis]
                run = sorted((start[1 - axis], end[1 - axis]))
                if (
                    across[0] < start[axis] < across[1]
                    and min(run[1], along[1]) - max(run[0], along[0]) > 1.0
                ):
                    crossings.append((route.edge.source, route.line_id, section.id))
    assert not crossings


@pytest.mark.parametrize(
    "fixture",
    [
        "entry_slot_overlay_from_exit_forward.mmd",
        "entry_slot_overlay_tied_feeders.mmd",
    ],
)
def test_feeders_land_on_distinct_entry_slots(fixture: str) -> None:
    """Each line lands on one slot of a port, and no two lines share one."""
    observed = _observed(REGRESSIONS / fixture)
    slots: dict[str, dict[str, set[float]]] = {}
    for route in observed.plan.routes:
        port = observed.plan.graph.ports.get(route.edge.target)
        if port is None or not port.is_entry:
            continue
        slots.setdefault(port.id, {}).setdefault(route.line_id, set()).add(
            round(route.points[-1][1], 3)
        )
    assert any(len(lines) > 1 for lines in slots.values())
    for port_id, lines in slots.items():
        landed = [slot for line_slots in lines.values() for slot in line_slots]
        assert all(len(line_slots) == 1 for line_slots in lines.values()), port_id
        assert len(landed) == len(set(landed)), port_id


@pytest.mark.parametrize("stroke_scale", [1.0, 2.0])
def test_a_trunk_stays_inside_its_reserved_corridor(stroke_scale: float) -> None:
    """A trunk's own covered continuation is drawn with it, so it does not push
    the trunk out of the row-gap corridor its reservation realises."""
    path = ROOT / "examples" / "topologies"
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        render_string(
            (path / "merge_feeder_shared_channel_gap.mmd").read_text(),
            layout_options={"stroke_scale": stroke_scale},
            source_dir=str(path),
        )
    assert not [
        str(item.message)
        for item in seen
        if issubclass(item.category, PermissiveGuardWarning)
    ]


def _top_entry_drops(routes: Any, port_id: str) -> dict[str, tuple[float, int]]:
    """Each line's drop X into *port_id* and the travel sign of its run there."""
    drops = {}
    for route in routes:
        if route.edge.target != port_id:
            continue
        (run_start, run_end), (drop_start, drop_end) = zip(
            route.points[-3:-1], route.points[-2:], strict=True
        )
        assert run_start[1] == run_end[1]
        assert drop_start[0] == drop_end[0]
        drops[route.line_id] = (
            drop_start[0],
            1 if run_end[0] > run_start[0] else -1,
        )
    return drops


def test_opposing_bypass_lines_hold_separated_direction_qualified_lanes() -> None:
    """Opposite-running bypasses into one top entry keep their own lanes.

    ``ribo`` arrives running right and ``rnaseq`` running left.  Counter-running
    lines never share a bundle, so each drops into the port on its own lane, one
    pitch apart, in the order its travel direction earns.
    """
    observed = _observed(
        ROOT / "examples" / "topologies" / "opposing_bypass_corridor.mmd"
    )
    drops = _top_entry_drops(observed.plan.routes, "orf_calling__entry_top")

    assert drops == {"ribo": (688.0, 1), "rnaseq": (692.0, -1)}
    assert drops["rnaseq"][0] - drops["ribo"][0] == graph_offset_step(
        observed.plan.graph
    )


def test_interleaved_fixed_lane_hash_seed_stable() -> None:
    observations = observe_across_hash_seeds(
        ROOT / "examples" / "topologies" / "entry_cohort_interleaved_fixed_lane.mmd",
        ("0", "1"),
    )

    assert all(item["exception"] is None for item in observations.values()), (
        observations
    )
    assert len({item["svg_sha256"] for item in observations.values()}) == 1
