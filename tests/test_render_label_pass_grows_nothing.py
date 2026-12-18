"""The render's label pass draws labels into boxes layout already sized.

Every box holds its labels' room before routing: a vertical box from Stage 1.1,
a horizontal box's x from Stage 6.12, a rail panel from its lay, and every box's
y from the Stage 6.13 and 6.15a content owners.  So the label pass the render
runs grows no box and carries no port off a box edge.  The witnesses cover
each way a label pass could otherwise grow a box: a label beside a TB or BT
pill, an angled label, a tilted rail label, a label at its box's top or bottom
edge, and a wrapped label.
"""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest

import nf_metro.render.svg as svg
from nf_metro.api import render_string

ROOT = Path(__file__).parents[1]

WITNESSES = (
    "examples/rnaseq_sections.mmd",
    "examples/topologies/fold_left_exit_right_entry.mmd",
    "tests/fixtures/regressions/approach_order_feeders_not_interleaved.mmd",
    "examples/topologies/bt_perp_left_entry_right_exit.mmd",
    "examples/diagonal_labels.mmd",
    "tests/fixtures/bubble_label_clears_diagonal.mmd",
    "examples/rail_mode.mmd",
    "examples/sarek_metro.mmd",
    "examples/longread_variant_calling.mmd",
    "examples/topologies/convergent_offrow_exit_climb.mmd",
    "examples/topologies/straddling_fanout_junction.mmd",
    "examples/topologies/wide_label_fan.mmd",
)

TOLERANCE = 0.01


@pytest.mark.parametrize("path", WITNESSES, ids=lambda p: Path(p).stem)
def test_the_render_label_pass_grows_no_box_and_carries_no_port(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    grown: list[str] = []
    carried: list[str] = []
    place = svg.place_labels

    def spy_place(graph, *args, **kwargs):
        before = {
            sid: (s.bbox_x, s.bbox_y, s.bbox_x + s.bbox_w, s.bbox_y + s.bbox_h)
            for sid, s in graph.sections.items()
        }
        placements = place(graph, *args, **kwargs)
        for sid, (x0, y0, x1, y1) in before.items():
            s = graph.sections[sid]
            growth = max(
                x0 - s.bbox_x,
                y0 - s.bbox_y,
                s.bbox_x + s.bbox_w - x1,
                s.bbox_y + s.bbox_h - y1,
            )
            if growth > TOLERANCE:
                grown.append(f"{sid} +{growth:.2f}px")
        return placements

    monkeypatch.setattr(svg, "place_labels", spy_place)
    carry = getattr(svg, "carry_ports_with_section_edges", None)
    if carry is not None:

        def spy_carry(graph, edges):
            moved = carry(graph, edges)
            carried.extend(moved)
            return moved

        monkeypatch.setattr(svg, "carry_ports_with_section_edges", spy_carry)

    source = ROOT / path
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        render_string(source.read_text(), source_dir=str(source.parent))
    assert not grown, f"the label pass grew {sorted(set(grown))}"
    assert not carried, f"the label pass carried {sorted(set(carried))}"
