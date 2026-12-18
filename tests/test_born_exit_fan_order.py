"""Born lines leaving one flow-side exit for one downstream fan take the fan's
order at the exit.

Lines born together in a section, tied on the side they head for, leave
their exit in the order the downstream entry's fan-plan carrier gives them,
so the bundle reaches that entry without exchanging lanes in its last bend.
"""

from __future__ import annotations

import itertools
import warnings
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph, render_string
from nf_metro.layout.constants import graph_offset_step
from nf_metro.layout.geometry import perpendicular_port_sides
from nf_metro.layout.lane_plan import recorded_lane_plan
from nf_metro.layout.port_order_plan import port_travel
from nf_metro.layout.routing.common import right_normal_axis_sign
from nf_metro.layout.routing.context import _section_lane_frame
from nf_metro.parser.model import MetroGraph

REPRO = (
    Path(__file__).parent
    / "fixtures"
    / "regressions"
    / ("born_exit_tied_heads_fan_order.mmd")
)

_COLOURS = {"a": "#3cb44b", "b": "#4363d8", "c": "#f58231"}

# Zone 0 holds the born lines' source, Zone 1 the lone line's consumer level
# with it and Zone 2 the fan's target a row off, on each side and in each
# flow direction.
_GRIDS = {
    "LR": {"z0": (0, 0), "z1": (1, 0), "z2": (1, 1)},
    "LRup": {"z0": (0, 1), "z1": (1, 1), "z2": (1, 0)},
    "RL": {"z0": (1, 0), "z1": (0, 0), "z2": (0, 1)},
    "RLup": {"z0": (1, 1), "z1": (0, 1), "z2": (0, 0)},
}


def _variant(grid: str, declared: str, wired: str) -> str:
    """The three-zone map: *declared* gives the line declaration order and
    *wired* the lines ``s1`` sends to ``t0`` and ``t1``."""
    direction = grid[:2]
    header = "".join(
        f"%%metro line: {lid} | {lid.upper()} | {_COLOURS[lid]}\n" for lid in declared
    )
    header += "".join(
        f"%%metro grid: {zone} | {col},{row}\n"
        for zone, (col, row) in _GRIDS[grid].items()
    )
    to_t0, to_t1 = wired
    zones = "".join(
        f"    subgraph {zone} [{name}]\n"
        f"        %%metro direction: {direction}\n"
        + "".join(f"        {node}[{node.upper()}]\n" for node in nodes)
        + "    end\n"
        for zone, name, nodes in (
            ("z0", "Zone 0", ("s0", "s1")),
            ("z1", "Zone 1", ("u0",)),
            ("z2", "Zone 2", ("t0", "t1")),
        )
    )
    return (
        f"{header}\ngraph LR\n{zones}"
        f"    s0 -->|b| u0\n    s1 -->|{to_t0}| t0\n    s1 -->|{to_t1}| t1\n"
    )


CASES = {
    "repro": REPRO.read_text(),
    **{
        f"{grid}_{declared}_{wired}": _variant(grid, declared, wired)
        for grid, declared, wired in itertools.product(
            _GRIDS, ("abc", "cba"), ("ca", "ac")
        )
    },
}


def _reached(graph: MetroGraph, exit_id: str, line_id: str) -> set[str]:
    """The non-junction nodes *line_id* reaches from *exit_id*."""
    found: set[str] = set()
    frontier = [exit_id]
    while frontier:
        node = frontier.pop()
        for edge in graph.edges_from(node):
            if edge.line_id != line_id:
                continue
            if edge.target in graph.junction_ids:
                frontier.append(edge.target)
            else:
                found.add(edge.target)
    return found


def _fan_order_mismatches(graph: MetroGraph) -> list[str]:
    """Each flow-side exit whose planned order disagrees with the fan-plan
    carrier slots, read in the entry's travel, of lines it hands one entry."""
    plan = recorded_lane_plan(graph)
    assert plan is not None
    slots = {
        (carrier.station_id, slot.line_id): slot.slot
        for fan in graph.fan_plans
        if fan.owns_geometry
        for carrier in fan.offset_carriers
        for slot in carrier.assignments
    }
    step = graph_offset_step(graph)
    out = []
    for exit_id in sorted(graph.ports):
        port = graph.ports[exit_id]
        section = graph.section_for_port(port)
        if port.is_entry or port.side in perpendicular_port_sides(section.direction):
            continue
        order = plan.port_orders.orders[exit_id].lines or ()
        landing: dict[str, list[str]] = {}
        for lid in order:
            for node in _reached(graph, exit_id, lid):
                if (node, lid) in slots:
                    landing.setdefault(node, []).append(lid)
        for entry_id, lines in sorted(landing.items()):
            if len(lines) < 2:
                continue
            entry = graph.ports[entry_id]
            frame = _section_lane_frame(graph, graph.section_for_port(entry))
            normal = right_normal_axis_sign(port_travel(entry))
            fan = sorted(
                lines,
                key=lambda lid: (
                    normal * frame.secondary_sign * slots[(entry_id, lid)] * step
                ),
            )
            if lines != fan:
                out.append(f"{exit_id} plans {lines}, {entry_id}'s fan {fan}")
    return out


@pytest.mark.parametrize("text", CASES.values(), ids=CASES.keys())
def test_born_lines_leave_their_exit_in_the_downstream_fan_order(text: str) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(text)
    assert _fan_order_mismatches(graph) == []
    render_string(text)
