"""Lane order of sections whose lines cross a determining edge.

A line crossing the edge at slot ``k`` rides lane ``k`` so the bundle runs
parallel by construction.  Fan-out divergence reads its exit edge's peel order;
reconvergence reads its entry edge's primary-feeder order.  The tests lay out
real shipped diagrams and read the resulting lane order.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nf_metro.layout.engine import compute_layout
from nf_metro.layout.routing import compute_station_offsets
from nf_metro.parser.mermaid import parse_metro_mermaid

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_TOPOLOGIES = REPO_ROOT / "examples" / "topologies"


# ---------------------------------------------------------------------------
# Fixture tests: the reduction drives real layout
# ---------------------------------------------------------------------------


def _section_lane_order(path: Path, sec_id: str) -> list[str]:
    """Lines of *sec_id* in lane order (ascending stored offset).

    Reads a representative multi-line station of the section after layout, so
    the order reflects the planned lane offsets.
    """
    graph = parse_metro_mermaid(path.read_text())
    compute_layout(graph)
    offsets = compute_station_offsets(graph)
    for sid, station in graph.stations.items():
        if station.is_port or station.section_id != sec_id:
            continue
        lines = list(graph.station_lines(sid))
        if len(lines) >= 2:
            return sorted(lines, key=lambda lid: offsets.get((sid, lid), 0.0))
    raise AssertionError(f"no multi-line station found in section {sec_id!r}")


@pytest.mark.parametrize(
    ("fixture", "sec_id", "expected"),
    [
        ("dogleg_twoline_fanout.mmd", "left_tgt", ["to_new", "to_src"]),
        ("clear_channel_target_aware_push.mmd", "src", ["rna", "dna"]),
        ("reconverge_reversed_fold.mmd", "preprocessing", ["rna", "atac", "protein"]),
        ("reconverge_reversed_fold.mmd", "integration", ["rna", "atac", "protein"]),
    ],
)
def test_fanout_source_section_leaves_in_peel_order(
    fixture: str, sec_id: str, expected: list[str]
) -> None:
    """A section feeding a shared fan-out leaves its bundle in the peel order
    the lane plan reads off the EXIT edge, so the lines descend without
    crossing."""
    assert _section_lane_order(EXAMPLE_TOPOLOGIES / fixture, sec_id) == expected
