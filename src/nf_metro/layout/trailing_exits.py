"""Plan-time facts about a vertical-flow (TB/BT) section's trailing exit.

A trailing exit is the port a TB section's trunk leaves through its BOTTOM
edge, or a BT section's through its TOP.  A run from one straight into a
facing entry further along, or a divergence junction's branch carrying its line
on down the exit's column, may have to divert round a section stacked in a row
between.  Which runs divert is decided here from structure and placement alone,
so section placement, the port-order plan and routing all read one decision;
the side a run diverts on is the port-order plan's approach record for it.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from typing import TYPE_CHECKING

from nf_metro.layout.geometry import (
    flow_entry_side,
    flow_port_sides,
    lanes_run_along_x,
    sections_share_a_column,
)
from nf_metro.layout.route_topology import divergence_junction_exit_ports

if TYPE_CHECKING:
    from nf_metro.parser.model import Edge, MetroGraph, Port, Section


def trailing_exit_section(graph: MetroGraph, port: Port | None) -> Section | None:
    """The vertical-flow section *port* is the trailing (flow-side) exit of."""
    if port is None or port.is_entry:
        return None
    section = graph.sections.get(port.section_id)
    if (
        section is None
        or not lanes_run_along_x(section.direction)
        or port.side is not flow_port_sides(section.direction)[1]
    ):
        return None
    return section


def column_stack_obstructs(graph: MetroGraph, source: Section, tgt_row: int) -> bool:
    """Whether a run down *source*'s grid column to grid row *tgt_row* would
    plough a section stacked in a row between."""
    if source.grid_row < 0 or tgt_row < 0:
        return False
    lo, hi = sorted((source.grid_row, tgt_row))
    return any(
        section.bbox_w > 0
        and section.grid_col == source.grid_col
        and lo < section.grid_row < hi
        for section in graph.sections.values()
    )


def stack_diverted_run(
    graph: MetroGraph, exit_port: Port | None, entry_port: Port | None
) -> bool:
    """Whether a run from trailing exit *exit_port* straight into facing entry
    *entry_port* passes a section stacked in the exit's column
    (:func:`column_stack_obstructs`)."""
    source = trailing_exit_section(graph, exit_port)
    if (
        source is None
        or entry_port is None
        or entry_port.side is not flow_entry_side(source.direction)
    ):
        return False
    target = graph.sections.get(entry_port.section_id)
    return target is not None and column_stack_obstructs(graph, source, target.grid_row)


def stack_diverted_junction_branches(
    graph: MetroGraph, divergence_exit_ports: Mapping[str, str]
) -> dict[str, Edge]:
    """Per trailing-exit junction, the branch that diverts round its column's stack.

    A divergence junction fed through a vertical-flow section's trailing exit
    stands on that exit's column.  A branch into a facing entry further along
    the same column diverts round the stack when the run down the column would
    plough a section between the two (:func:`column_stack_obstructs`).  The
    diversion owns the gap beside the column and the jogs into it outright, so
    a junction is listed only when exactly one branch diverts and every branch
    runs down the column into a facing entry.  *divergence_exit_ports* maps
    each divergence junction to the exit port feeding it.
    """
    result: dict[str, Edge] = {}
    for junction_id, exit_port_id in divergence_exit_ports.items():
        src_sec = trailing_exit_section(graph, graph.ports.get(exit_port_id))
        if src_sec is None:
            continue
        branch = _stack_diverted_branch(graph, junction_id, src_sec)
        if branch is not None:
            result[junction_id] = branch
    return result


def stack_detour_side(
    graph: MetroGraph, section: Section, positive_fan: set[str] | None = None
) -> int:
    """Screen-axis sign of the side *section*'s lanes fan to (the lane sign of
    ``_section_lane_frame``, positive-fan aware): the side a run down its
    trailing exit's column takes round the stack there when nothing else
    decides it, as a row hop's U-bypass passes on its lane-fan side."""
    # Not at module level: routing.common and routing.context import this module.
    from nf_metro.layout.routing.context import _section_lane_frame

    return int(_section_lane_frame(graph, section, positive_fan).secondary_sign)


def stack_detours(graph: MetroGraph) -> dict[tuple[str, str], frozenset[str]]:
    """``(exit, entry)`` of each run diverting round its exit column's stack,
    straight (:func:`stack_diverted_run`) or as a junction branch
    (:func:`stack_diverted_junction_branches`), to the lines it carries."""
    exit_ports = divergence_junction_exit_ports(graph)
    detours: dict[tuple[str, str], set[str]] = defaultdict(set)
    for junction_id, edge in stack_diverted_junction_branches(
        graph, exit_ports
    ).items():
        detours[(exit_ports[junction_id], edge.target)].add(edge.line_id)
    for edge in graph.edges:
        if stack_diverted_run(
            graph, graph.ports.get(edge.source), graph.ports.get(edge.target)
        ):
            detours[(edge.source, edge.target)].add(edge.line_id)
    return {key: frozenset(lines) for key, lines in sorted(detours.items())}


def _stack_diverted_branch(
    graph: MetroGraph, junction_id: str, src_sec: Section
) -> Edge | None:
    """The one branch off *junction_id* that diverts, or ``None`` when none or
    several do, or any branch leaves the column or misses a facing entry."""
    facing = flow_entry_side(src_sec.direction)
    diverted: list[Edge] = []
    for edge in graph.edges_from(junction_id):
        port = graph.ports.get(edge.target)
        tgt_sec = graph.sections.get(port.section_id) if port else None
        if (
            port is None
            or tgt_sec is None
            or port.side is not facing
            or not sections_share_a_column(src_sec, tgt_sec)
        ):
            return None
        if column_stack_obstructs(graph, src_sec, tgt_sec.grid_row):
            diverted.append(edge)
    return diverted[0] if len(diverted) == 1 else None
