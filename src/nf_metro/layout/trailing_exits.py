"""Plan-time facts about a vertical-flow (TB/BT) section's trailing exit.

A trailing exit is the port a TB section's trunk leaves through its BOTTOM
edge, or a BT section's through its TOP.  A divergence junction fed through one
stands on the exit's column, and a branch carrying the line on down that column
may have to divert round a section stacked in a row between.  Which branch
diverts, and on which side, is decided here from structure and placement alone,
so section placement, the lane plan and routing all read one decision.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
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


def column_stack_obstructs(
    graph: MetroGraph,
    col: int | None,
    src_row: int | None,
    tgt_row: int | None,
    on_path: Collection[str] = (),
) -> bool:
    """Whether a run down grid column *col* between two rows would plough a
    section stacked in a row between them.

    A vertical-flow (TB/BT) section in *on_path*, one the run's own line
    already travels down the column through, does not count: the run overlays
    that section's trunk as one continuous stroke.
    """
    if col is None or src_row is None or tgt_row is None or abs(tgt_row - src_row) <= 1:
        return False
    lo, hi = sorted((src_row, tgt_row))
    return any(
        section.id not in on_path or not lanes_run_along_x(section.direction)
        for section in graph.sections.values()
        if section.bbox_w > 0 and section.grid_col == col and lo < section.grid_row < hi
    )


def stack_diverted_junction_branches(
    graph: MetroGraph, divergence_exit_ports: Mapping[str, str] | None = None
) -> dict[str, Edge]:
    """Per trailing-exit junction, the branch that diverts round its column's stack.

    A divergence junction fed through a vertical-flow section's trailing exit
    stands on that exit's column.  A branch into a facing entry further along
    the same column diverts round the stack when the run down the column would
    plough a section between the two (:func:`column_stack_obstructs`).  The
    diversion owns the gap beside the column and the jogs into it outright, so
    a junction is listed only when exactly one branch diverts and every branch
    runs down the column into a facing entry.  *divergence_exit_ports* maps
    each divergence junction to the exit port feeding it
    (:func:`divergence_junction_exit_ports` when ``None``).
    """
    if divergence_exit_ports is None:
        divergence_exit_ports = divergence_junction_exit_ports(graph)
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
    """Screen-axis sign of the side a trailing-exit run detours round the stack
    in *section*'s column: the side its lanes fan to (the lane sign of
    ``_section_lane_frame``, positive-fan aware), as a row hop's U-bypass
    passes on its lane-fan side."""
    from nf_metro.layout.routing.context import _section_lane_frame

    return int(_section_lane_frame(graph, section, positive_fan).secondary_sign)


def stack_detours(graph: MetroGraph) -> dict[tuple[str, str, str], int]:
    """``(exit, line, entry)`` of each junction branch diverting round its
    column's stack (:func:`stack_diverted_junction_branches`), to the screen
    side it detours on (:func:`stack_detour_side`)."""
    exit_ports = divergence_junction_exit_ports(graph)
    detours: dict[tuple[str, str, str], int] = {}
    for junction_id, edge in stack_diverted_junction_branches(
        graph, exit_ports
    ).items():
        exit_id = exit_ports[junction_id]
        section = trailing_exit_section(graph, graph.ports[exit_id])
        assert section is not None
        detours[(exit_id, edge.line_id, edge.target)] = stack_detour_side(
            graph, section
        )
    return detours


def _stack_diverted_branch(
    graph: MetroGraph, junction_id: str, src_sec: Section
) -> Edge | None:
    """The one branch off *junction_id* that diverts, or ``None`` when none or
    several do, or any branch leaves the column or misses a facing entry.

    A section a sibling branch of the same line enters lies on that line's own
    path down the column, so a branch passing it overlays its trunk."""
    facing = flow_entry_side(src_sec.direction)
    branches: list[tuple[Edge, Section]] = []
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
        branches.append((edge, tgt_sec))
    diverted = [
        edge
        for edge, tgt_sec in branches
        if column_stack_obstructs(
            graph,
            src_sec.grid_col,
            src_sec.grid_row,
            tgt_sec.grid_row,
            on_path={
                sec.id for other, sec in branches if other.line_id == edge.line_id
            },
        )
    ]
    return diverted[0] if len(diverted) == 1 else None
