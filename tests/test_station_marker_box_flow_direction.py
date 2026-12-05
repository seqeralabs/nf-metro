"""A station's reported marker box matches the glyph drawn for it.

``station_marker_box`` feeds the manifest node boxes, the station group's
``data-node-*`` attributes and the canvas reach, so for every vertical-flow
(TB and BT) section it has to describe the wide across-flow pill that
``_render_station_into`` draws.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from nf_metro.layout.engine import compute_layout
from nf_metro.parser.mermaid import parse_metro_mermaid_file
from nf_metro.render.svg import render_svg
from nf_metro.themes import DEFAULT_DARK_THEME

REPO_ROOT = Path(__file__).resolve().parent.parent
SVG = "{http://www.w3.org/2000/svg}"

FIXTURES = [
    "examples/topologies/bt_entry_same_line_bypass_on_chain.mmd",
    "examples/topologies/bt_to_tb.mmd",
    "tests/fixtures/tb_exit_terminal_on_carrier.mmd",
]


def _reported_and_drawn(relative: str) -> list[tuple[str, tuple, tuple]]:
    graph = parse_metro_mermaid_file(REPO_ROOT / relative)
    compute_layout(graph)
    root = ET.fromstring(render_svg(graph, DEFAULT_DARK_THEME))
    found = []
    for group in root.iter(f"{SVG}g"):
        if not group.get("data-node-id"):
            continue
        glyph = group.find(f"{SVG}rect[@data-station-id]")
        if glyph is None:
            continue
        x, y, w, h = (float(glyph.get(k)) for k in ("x", "y", "width", "height"))
        reported = tuple(
            float(group.get(f"data-node-{k}")) for k in ("cx", "cy", "w", "h")
        )
        found.append(
            (group.get("data-node-id"), reported, (x + w / 2, y + h / 2, w, h))
        )
    return found


@pytest.mark.parametrize("relative", FIXTURES)
def test_reported_marker_box_is_the_drawn_glyph(relative: str) -> None:
    pairs = _reported_and_drawn(relative)
    assert pairs
    for station_id, reported, drawn in pairs:
        assert reported == pytest.approx(drawn), station_id


def test_bt_fixture_has_a_multi_line_station_to_measure() -> None:
    pairs = dict(
        (sid, drawn) for sid, _reported, drawn in _reported_and_drawn(FIXTURES[0])
    )
    _cx, _cy, width, height = pairs["call"]
    assert width > height
