"""Section obstruction boundaries that post-emission normalisation reads."""

from __future__ import annotations

from nf_metro.layout.routing.common import (
    _v_segment_crosses_other_section,
)
from nf_metro.parser.model import MetroGraph, Section


def test_vertical_section_obstruction_preserves_open_segment_endpoints() -> None:
    graph = MetroGraph(
        sections={
            "blocker": Section(
                id="blocker",
                name="Blocker",
                bbox_x=100.0,
                bbox_y=10.0,
                bbox_w=20.0,
                bbox_h=10.0,
            )
        }
    )

    assert not _v_segment_crosses_other_section(graph, 110.0, 0.0, 10.0, set())
    assert _v_segment_crosses_other_section(graph, 99.0, 0.0, 15.0, set(), margin=1.0)
    assert not _v_segment_crosses_other_section(
        graph,
        99.0,
        0.0,
        15.0,
        set(),
        margin=1.0,
        include_margin_boundary=False,
    )
