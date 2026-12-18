"""A vertical-flow section's side entry holds its seam at the end of layout.

A TB/BT section's LEFT/RIGHT entry port levelled with a same-row feeder is
derived from that feeder at every stage close.  At the final boundary a port
fed along its own row from a horizontal trunk shares its feeder's Y, every such
port keeps the turn gap to its section's first station, and deriving the seam
again moves nothing.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from corpus_sweep import corpus_check, corpus_layout
from test_lane_plan import CURATED, ROOT

from nf_metro.layout.constants import MIN_PORT_STATION_GAP
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.geometry import AxisFrame, lanes_run_along_y
from nf_metro.layout.pass_metrics import active_curve_radius
from nf_metro.layout.phases.guards import PhaseInvariantError, _exit_off_consumer_trunk
from nf_metro.layout.phases.junctions import (
    _resolve_source_section_id,
    _resolve_source_xy,
)
from nf_metro.layout.phases.ports import (
    _internal_station_ys,
    derive_side_entry_ports,
)
from nf_metro.parser.mermaid import parse_metro_mermaid_file
from nf_metro.parser.model import MetroGraph, PortSide

TOLERANCE = 0.5
DATA_MAPS = sorted((ROOT / "tests" / "data").rglob("*.mmd"))


def _laid_out(path: Path) -> MetroGraph:
    try:
        return corpus_layout(path)
    except Exception as exc:
        pytest.skip(f"no layout: {type(exc).__name__}")


def seam_failures(graph: MetroGraph) -> list[str]:
    """Each side entry's seam defect on *graph*.

    A seam mirrored across opposed vertical flows holds the feeder's whole exit
    runway, a corner radius plus a straight, before the consumer's first
    station; a level-fed entry holds the straight.

    Derives the seam again through ``derive_side_entry_ports``, so *graph* is
    mutated.
    """
    failures: list[str] = []
    junctions = graph.junction_ids
    mirror_gap = active_curve_radius() + MIN_PORT_STATION_GAP
    for pid, port in graph.ports.items():
        if not port.is_entry or port.side not in (PortSide.LEFT, PortSide.RIGHT):
            continue
        section = graph.sections.get(port.section_id)
        if (
            section is None
            or graph.is_rail_section(section.id)
            or lanes_run_along_y(section.direction)
        ):
            continue
        port_y = graph.stations[pid].y
        feeder = next(
            (
                e.source
                for e in graph.edges_to(pid)
                if graph.station_for_edge_source(e).is_port or e.source in junctions
            ),
            None,
        )
        if feeder is None:
            continue
        feeder_section = graph.sections.get(
            _resolve_source_section_id(graph, feeder, junctions) or ""
        )
        feeder_xy = _resolve_source_xy(graph, feeder, junctions)
        feeder_port = graph.ports.get(feeder)
        level_feed = (
            feeder_section is not None
            and feeder_xy is not None
            and feeder_section.grid_row == section.grid_row
            and not (
                feeder_port is not None
                and not feeder_port.is_entry
                and _exit_off_consumer_trunk(feeder_port, feeder_section)
            )
        )
        ys = _internal_station_ys(graph, section)
        flow = AxisFrame.flow_sign(section.direction)
        first = (min(ys) if flow > 0 else max(ys)) if ys else None
        if first is None:
            continue
        need = (
            mirror_gap
            if pid in graph._side_entry_mirrors
            else MIN_PORT_STATION_GAP
            if level_feed
            else None
        )
        gap = (first - port_y) * flow
        if need is not None and gap < need - TOLERANCE:
            failures.append(
                f"{pid}: {gap:.1f} px before its first station, short of {need:.1f}"
            )
        if level_feed and feeder_xy is not None:
            on_feeder = abs(port_y - feeder_xy[1]) <= TOLERANCE
            feeder_gap = (first - feeder_xy[1]) * flow
            if not on_feeder and feeder_gap >= MIN_PORT_STATION_GAP - TOLERANCE:
                failures.append(
                    f"{pid}: at {port_y:.1f}, its row feeder at {feeder_xy[1]:.1f}"
                )
    before = {sid: (st.x, st.y) for sid, st in graph.stations.items()}
    derive_side_entry_ports(graph)
    failures += [
        f"{sid}: deriving the seam again moves it {graph.stations[sid].y - y:+.1f}"
        for sid, (x, y) in before.items()
        if abs(graph.stations[sid].y - y) > TOLERANCE
        or abs(graph.stations[sid].x - x) > TOLERANCE
    ]
    return failures


@corpus_check(CURATED + DATA_MAPS)
def test_side_entry_seam_holds_at_the_end_of_layout(path: Path) -> None:
    failures = seam_failures(_laid_out(path))
    assert not failures, "\n".join(failures)


SEAM_GROWTH_MAPS = (
    ROOT / "examples" / "topologies" / "bt_side_entry_clamp.mmd",
    ROOT
    / "tests"
    / "data"
    / "row_connector_lane_step"
    / "shared_port_level_feeder.mmd",
)


def _validated(path: Path) -> MetroGraph:
    graph = parse_metro_mermaid_file(path)
    compute_layout(graph, validate=True)
    return graph


@pytest.mark.parametrize("path", SEAM_GROWTH_MAPS, ids=lambda p: p.stem)
def test_a_levelled_side_entry_needs_no_box_growth_after_the_close(
    path: Path,
) -> None:
    """Every box a levelled side entry grows is grown by the Stage 4.8 close,
    so a validated layout passes every later stage close's seam derivation."""
    graph = _validated(path)
    assert graph._side_entry_sources
    assert not seam_failures(graph)


def test_a_side_entry_leaving_its_box_after_the_close_fails_closed() -> None:
    """A feeder moved past its levelled entry's box after Stage 4.8 raises
    rather than growing the box."""
    graph = _validated(SEAM_GROWTH_MAPS[0])
    port_id, feeder_id = next(iter(graph._side_entry_sources.items()))
    section = graph.sections[graph.ports[port_id].section_id]
    feeder = graph.stations[feeder_id]
    feeder.y = section.bbox_y + section.bbox_h + 100.0
    with pytest.raises(PhaseInvariantError, match="after Stage 4.8"):
        derive_side_entry_ports(graph)


def test_a_mirrored_consumer_off_its_feeders_level_fails_closed() -> None:
    """The Stage 3.2 mirror owns the consumer's level: a consumer moved off its
    feeder's trailing level raises rather than being carried back."""
    graph = _validated(ROOT / "examples" / "topologies" / "bt_to_tb.mmd")
    port_id = next(iter(graph._side_entry_mirrors))
    consumer = next(
        graph.stations[e.target]
        for e in graph.edges_from(port_id)
        if not graph.stations[e.target].is_port
    )
    consumer.y += 10.0
    with pytest.raises(PhaseInvariantError, match="trailing level"):
        derive_side_entry_ports(graph)
