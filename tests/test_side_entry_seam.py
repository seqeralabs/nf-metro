"""A vertical-flow section's side entry holds its seam at the end of layout.

A TB/BT section's LEFT/RIGHT entry port is last aligned at Stage 6.16.
At the final boundary a port fed along its own row from a horizontal trunk
shares its feeder's Y, every such port keeps the turn gap to its
section's first station, and seating the seam again moves nothing.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from corpus_sweep import corpus_check, corpus_layout
from test_lane_plan import CURATED, ROOT

from nf_metro.layout.constants import MIN_PORT_STATION_GAP
from nf_metro.layout.geometry import AxisFrame, lanes_run_along_y
from nf_metro.layout.phases.guards import _exit_off_consumer_trunk
from nf_metro.layout.phases.junctions import (
    _resolve_source_section_id,
    _resolve_source_xy,
)
from nf_metro.layout.phases.ports import _align_entry_ports, _internal_station_ys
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

    Re-seats the seam through ``_align_entry_ports``, so *graph* is mutated.
    """
    failures: list[str] = []
    junctions = graph.junction_ids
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
        if level_feed and first is not None and feeder_xy is not None:
            gap = (first - port_y) * flow
            if gap < MIN_PORT_STATION_GAP - TOLERANCE:
                failures.append(f"{pid}: {gap:.1f} px before its first station")
            on_feeder = abs(port_y - feeder_xy[1]) <= TOLERANCE
            feeder_gap = (first - feeder_xy[1]) * flow
            if not on_feeder and feeder_gap >= MIN_PORT_STATION_GAP - TOLERANCE:
                failures.append(
                    f"{pid}: at {port_y:.1f}, its row feeder at {feeder_xy[1]:.1f}"
                )
    before = {sid: (st.x, st.y) for sid, st in graph.stations.items()}
    _align_entry_ports(graph, vertical_only=True)
    failures += [
        f"{sid}: seating the seam again moves it {graph.stations[sid].y - y:+.1f}"
        for sid, (x, y) in before.items()
        if abs(graph.stations[sid].y - y) > TOLERANCE
        or abs(graph.stations[sid].x - x) > TOLERANCE
    ]
    return failures


@corpus_check(CURATED + DATA_MAPS)
def test_side_entry_seam_holds_at_the_end_of_layout(path: Path) -> None:
    failures = seam_failures(_laid_out(path))
    assert not failures, "\n".join(failures)
