"""The lane plan record: every planned lane decision, sealed once per layout.

A :class:`LanePlan` is decided once per layout, at the close of stage 6.12
(:data:`LANE_PLAN_STAGE`), the last stage that moves stations within a row,
from structure and that placement alone, and kept on the graph for the rest of
the layout.  Nothing reads it before then: :func:`lane_plan_of` raises
:class:`LanePlanNotSealed`.  A new layout (each
:func:`~nf_metro.layout.engine._layout_once`: the spread loop's attempts, the
row-pitch and strike-clearance relays, the off-track and geometric-bypass
relayouts) starts without one and decides its own; a record is never carried
from one layout's placement to another's.

The record holds:

- the :class:`~nf_metro.layout.port_order_plan.PortOrderPlan`: every port's
  line order and every same-band entry approach;
- *far-side approaches*: a connector from a flow-side exit to an off-band
  entry that the same line also reaches by a bypass from the entry's own band
  on the side facing the exit leaves the exit's band on its far side, so one
  line keeps one path per grid row;
- the :class:`TrackPlan`: every in-section ``(node, line)``'s lane, from which
  every exit's order is read, and every perpendicular port's offsets;
- the *gap legs*: per inter-column gap, the connectors landing in it and the
  way they run.  A connector into a LEFT or RIGHT entry that reaches it from
  off its level lands from a leg in the gap on the entry's side: one passing
  round its own band (a bypass or U-turn approach) runs to the entry from
  the side it passes on, one from a section in the gap's other column from
  its source's level.  Legs running opposite ways over a shared row are one
  allocation of the gap.

A port's *lane sense* is whether its travel-left to travel-right order runs
up or down the section's lane index.  A port reads its order in its own
travel, a perpendicular port in the section flow's; a perpendicular entry
whose lines all turn to one consumer reads it in the travel of that turn.  A
perpendicular entry's *turns* are, per in-section consumer, the lines it
takes and the direction along the section's flow they turn to reach it.

**The track plan.**  Sections are decided upstream first: a section's lanes
need its entries' orders, and an exit's order is its lines' lanes at the port
read across its travel.

**Runs.**  A section's nodes joined by edges whose ends share the lane
coordinate form level runs.  A run the flow leaves and re-enters is split
at each re-entry node (a run node fed from outside the run by a node the
run reaches, a bypass-V helper standing for the edge it splits): a node's
part is the number of re-entry nodes it is, or lies downstream of.  Runs
are decided in the order of the section's run graph, the nearest the flow
start first among runs ready together or on a cycle.

**Loops.**  A bypass helper is no station its line stops at.  One whose run
holds a station, or a port other than the exit described below, lies on a
straight with it and takes that run's lanes as a member, so its line keeps one
lane along the straight and changes lane on the leg from its source.  A run of
helpers alone is a loop's *leg*.  Per line, a leg helper's *loop sources* are
the stations and ports the line runs level into along the leg, where there are
any (the leg lies on their straight, on a part of its own), else the nodes the
line reaches back from it through leg helpers.  A leg helper whose lines' loop
sources all lie on one run *rides* that run instead of its own: each of its
lines takes the lane the line holds at its sources there, once that run is
placed, and the run graph counts it as theirs.  So does a flow-side exit port
carrying one line that the helper alone feeds.  A leg helper on a straight
whose loop sources lie on two runs is where a loop joins that straight, and
its own part orders them, as at any re-entry of a straight.  Two lines riding a
node take two lanes, a line's sources give it one lane, and a riding line
steps no lane along a level edge.  Anything else, and a leg off every straight
whose loop sources lie on two runs, fails closed.

**Seams.**  A line reaching a flow-side entry through junctions only from a
facing flow-side exit, the two ports on one lane coordinate with their grid
cells level in one band and no section between, crosses a *straight seam*:
it is pinned to the entry lane on its exit lane's coordinate, below lane zero
too, when that lands on the entry's lane grid and its other straight seams
agree.  A pin on a line another feeding bundle also carries holds only where
every such bundle carries its pinned lines in its own lane order.  A fan
plan's carrier slot at the entry fixes its line's lane as a pin does, and a
pin on another line's slot lane is dropped.  The entry's other lines fill
round the fixed lanes in its order (by line declaration order where that
order is undecided): those before the first fixed line take the free lanes
below it, nearest first, each later one the first free lane past the line
before it, unless that passes a pinned line a feeding bundle carries it
ahead of: then the nearest free lane below the line before it, when no
feeding bundle carries a line it then passes ahead of it.  Two feeding
bundles carrying lines in opposite orders cross at the entry whatever its
order: a forced crossing.  A pinned line whose lane lies across a line of a
feeding bundle that does not carry it from the side the entry's order puts it
crosses that bundle at the entry: a forced crossing.  The entry's order is
those lanes read across its travel.  A perpendicular port every line of which
crosses a straight seam, past no section box, to a facing flow-side port
centred on it takes each line's offset from the port on the flow-side
port's lane, across the seam's travel, where those are the port's own offsets
shifted by one constant.

**Perpendicular ports.**  A perpendicular port's lines are offsets from the
port across its travel.  Where they all turn into (an entry) or out of (an
exit) one in-section node holding them on distinct lanes, the port carries
that column's lanes, gaps kept, on the side its drawing reads offsets
toward: the column's lane zero on the port, or its highest lane where the
column's lanes run the other way.  An entry whose column holds no lane zero
keeps that lane zero on the port; any other entry's innermost line lies on
the port.  Otherwise the lines lie side by side in the port's order; an entry
feeding several consumers lays them in the merge of each consumer's lines as
they lie after turning into it.  A port's drawing reads offsets toward its
travel's right, except across a TOP or BOTTOM edge of a section whose lanes
run along y: an entry's travel's right-hand normal, a BOTTOM exit's
reflected.  An entry a line drops into straight from a perpendicular exit
upstream along its travel, past no section box, shifts its offsets to put the
line on its drop's lane, where every such line agrees on the shift and it is
less than the port's line count.  A line an entry hands a farther consumer,
lying on the turn's side of lines turning the same way into a nearer one,
crosses them there: a forced crossing at that turn.

**Section order.**  The merge of every entry's order read up the lane
index, line priority deciding between lines no entry orders.  A line on no
entry of the section is *born* in it.  A born line that leaves a flow-side
exit, on whose level run it is born, beside lines that entered the section
moves past each of them whose nearest consumer lies, across the exit's
travel, beyond its own: to the end of the order when that holds of all of
them on one side, else just past the last it lies beyond.  A consumer's side
is its grid cell's lateral from the exit (reversed for a far-side approach);
one on the exit's band takes the approach the exit records to it, or the
entry's own when it states a side across a parallel travel.  Where no
consumer separates them, the born line lies on the side it joins its consumer
entries from (level from the exit, else each other source's side in the
entry's travel), when all its sides lie at or past all of theirs and differ;
else, where the exit carries only it and them, they all head for one entry
and nothing else, and no other node feeds that entry, on the side it *turns
off* that entry's travel to, as the bundle keeps its sides from the exit to
the entry (a second feeding bundle merges into the entry's order, and a second
born line at the exit takes its own side of them, so either way the turn-offs
of the exit's lines say nothing of the side the line lies there).  A line
turns off a perpendicular entry where it turns into its consumer, toward that
turn, and a flow-side entry at the last node it reaches on the port's lane
coordinate, toward the side it then steps to; one ending on that coordinate
turns off to no side at the node it ends at, and one leaving by a flow-side
exit on it turns off nowhere, never nearer than another.  Paired with one of
them, it lies on the side it turns to where it turns off nearer, and away
from that line's turn where that line turns off nearer, so on its own turn's
side of a line turning the other way whichever is nearer; the pair gives no
side where the nearer of the two turns off to no side (one ending there is
not crossed by the other turning off past it), or they turn off level.  It
lies on the side every pairing
gives where all agree, so a line turning off between two of them can still
take a side; on neither where two pairings differ or one gives no side, or a
turn-off is unknown (it forks, leaves the section, reaches a consumer level
with a perpendicular entry, or a perpendicular exit first).
With no side it keeps its place in the order.  The born lines of an exit
opening one divergence fan take the fan's peel order, read in the section
flow's frame; two or more other born lines leaving one exit take the order of
the sides they head for where their bundle first parts, followed through
sections each of them enters and leaves by single ports, unless one line
forking right past that exit has sides straddling another's; of lines heading
for one side, the one whose consumer lies further behind that exit turns
further round and lies further to that side.  Lines tied on both that head for
one flow-side entry where a fan plan's carrier gives each a slot take the
order of those slots, read across the exit's lanes; a tie no carrier orders
keeps the section order.  A line's *section slot* is one past the highest slot
of an earlier line it coexists with in the section.

**Run order.**  The run's lines sort by their arrival key: zero for a line
riding an entry of the run or fed by nothing off it, else the lane-frame
lateral (to 0.1, nearest first, node id breaking ties) of the nearest node
off the run feeding its first node in its own travel along the run (a node
of another part of the same level run, read through bypass-V helpers, is not
off it), or for a line nothing feeds there, of the nearest consumer its last
node leaves to.  A line a perpendicular entry of the section turns into the
run upstream of its first node keeps a near-zero key on its port's side,
unless the section's lanes follow line priority and the line bypasses: it
leaves a station of the run for a node off it and rides back onto the level
run downstream, where another of the run's lines carries on past that
station.  It then ranks by the side it leaves to, outside the lines arriving
there, so its lanes agree with the side placement opens the bypass toward.
Lines arriving from one side at one lateral nest by where they leave their
sources (read through bypass-V helpers): the farther upstream, the farther
from that side.  A line that parts
from the run to the side opposite the one it arrived from, where another of
its lines carries on, ranks by the side it leaves to, outside the lines
arriving there.  Ties fall to the source's lane, then the section slot.  A
later part keeps every bundle entering it from an earlier part in that part's
lane order; another bundle entering it that carries two of those lines the
other way crosses them there.  A run moves its born lines and applies its
section's peel and parting orders as the section order does.  An exit
carries, on lines it shares with an upstream exit it descends from, that
exit's order where both reach one entry, or where a U-turn from the upstream
exit into an entry of the section passes it on the side the exit's lines head
for, into the band next to it at or behind the exit: both then run back along
the one gap as one trunk.

**Perpendicular exits.**  Where a run node other than a helper feeds a
perpendicular exit a loop riding another run also feeds, the run orders its
lines by one merge of two partial orders: the lines the node shares with that
loop, two or more, as the loop holds them (the loop took that order where it
left its sources, so the merging run follows the fork), and the lines the node
takes from an entry as the entry holds them (a bundle keeps its order across a
section boundary).  A loop riding the run itself holds its sources' lanes
there, so it already follows the run's order and adds none.  The merged lines
keep the places they held in the run's order, which also breaks ties.  Orders
that cycle, or a loop riding a run not yet placed, fail closed.

**Lanes.**  A fan plan's carriers keep their slot, one per line on a run
(carriers disagreeing on a line's slot along one run fail closed); a line
riding a level edge into a part from an earlier part of its run keeps that
lane, a run whose lines are one node's whole bundle keeps that node's lanes,
and a line riding a seam-pinned entry of the run its entry lane, unless a
carrier's slot differs or a line it conflicts with holds that lane (pins).
A line none of those fixes that leaves the run by an exit whose connector
runs straight across a straight seam to an entry where a fan plan's carrier
slot fixes it takes the exit lane landing on that slot (a *fan seam*),
where its exits agree on one such lane and no fixed line holds it.  The other
lines take lanes in run order: one past the highest lane of an earlier line
they coexist with; with none, the lane of an earlier
line they hand over to at a shared station (on a side, the lowest or highest
such lane, else the latest-ordered), else the run's floor (the lowest section
slot among the run's lines; in a pinned run, the line's own slot).  A pinned
run's floor drops below zero as far as a pin needs to fit the free lines
ordered before it; a hand-over lane below that floor is not taken.  A free
line in a pinned run stays below the next pinned line it coexists with, a
lane left for each free line between.  Where bundles enter a pinned part, a
pin ordered after a bundle-mate pinned no lower is dropped, unless a carrier's
slot fixes it, and each free line takes its section slot among the part's
lines, lifted past its bundle-mates laned before it and the free line before
it, clamped below its pinned bundle-mates after it.  A free line never takes a
lane a line it coexists with holds, nor one beside a line that runs from the
run's entry port past one of its stations where the other stops (a *breeze*):
it steps up past both.  A line its section pins to an end of the lane order
(``Section.lane_ends``, which placement decides) and none of those fixes is
*end-pinned* on each piece of it the run carries (nodes its edges join along
the run) that it reaches wholly from the contenders that set the pin
(``Section.lane_end_seeds``): there it takes the lane one past the lowest (a
negative pin) or highest lane the piece's other lines hold, pieces sharing a
node taken together, the furthest-out pin outermost and lines pinned as far in
the order of their lanes; pieces with no other lines take lanes from 0 in that
order.  The run's stations then hold no lane none of its
lines rides: the lanes between their outermost close up in order about its
lowest pinned or end-pinned lane (else its lowest), lanes beyond them keeping
their distance, where that moves no pinned or end-pinned lane: a line a
straight seam pins never steps lanes along the straight run.

**Lines in a seam-pinned run.**  Outside a part entered by bundles, a line
riding no entry of a run holding a seam-pinned entry lies beside the fixed
lines it is born among that carry on past its first station: on the side,
in lanes, it heads for, where all of them head for the other (where it
leaves the run's coordinate; at a flow-side exit, its nearest consumer's side,
a consumer level with the exit no side).  Where it or one of them forks
right past an exit, within the exit's first grid step, it heads for every
branch's side and lies past them only when all its sides lie at or past all
of each one's and differ.  Where it and all of them head for one side
through one flow-side exit, it lies on the side it turns off the entry
beyond, as in the section order.  With no side, a line joining the run from
an in-section source on one side takes that side of the fixed lines at the
station it joins.  It then takes the first lane, past those lines on that
side (below them, a lane left for each later line placed below the same
lines), else, with no side at all, up from the lowest fixed lane, that no
line it coexists with holds, stepping away from a breeze to the first free
lane clear of it.

Two lines *coexist* on a run when the flow spans of their connected pieces
overlap; touching at one coordinate is a hand-over when one terminates
there arriving from upstream and the other is born there leaving
downstream.

**Readers.**  Offsets runs write the record's lanes (:func:`planned_offsets`);
routing reads the approaches, far sides and fork lanes (:func:`recorded_lane_plan`).
Validation reads lanes and routes only from the stage-6.12 checkpoint on.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from heapq import heapify, heappop, heappush
from itertools import combinations
from types import MappingProxyType
from typing import NamedTuple, Self, TypeVar

from nf_metro.layout.constants import (
    SAME_COORD_TOLERANCE,
    SAME_Y_TOLERANCE,
    graph_offset_step,
)
from nf_metro.layout.fan_ordering import fanout_divergence_peel_order
from nf_metro.layout.geometry import (
    AxisFrame,
    flow_entry_side,
    lanes_run_along_y,
    perpendicular_port_sides,
    section_lanes_follow_line_priority,
)
from nf_metro.layout.level_runs import level_runs
from nf_metro.layout.port_order_plan import (
    ApproachKind,
    PortOrder,
    PortOrderBuilder,
    PortOrderPlan,
    approach_source,
    decide_ports,
    merge_orders,
    port_travel,
)
from nf_metro.layout.route_topology import divergence_junction_exit_ports
from nf_metro.layout.routing.common import (
    ENTRY_SIDE_DIRECTION,
    EXIT_SIDE_DIRECTION,
    Direction,
    right_normal_axis_sign,
    trailing_exit_section,
)
from nf_metro.layout.routing.context import (
    _section_lane_frame,
    stack_detour_side,
    stack_diverted_junction_branches,
)
from nf_metro.layout.routing.orientation import direction_vector
from nf_metro.parser.model import (
    LineSpread,
    MetroGraph,
    Port,
    PortSide,
    Section,
    Station,
    is_bypass_v,
)

_LEVEL_TURN = 1e-6
_K = TypeVar("_K")
_V = TypeVar("_V")


@dataclass(frozen=True, slots=True)
class ConsumerTurn:
    """The lines a perpendicular entry hands one in-section consumer."""

    consumer_id: str
    lines: tuple[str, ...]
    turn: Direction | None
    """Along the section's flow from the port to the consumer; ``None`` when
    the consumer is level with the port."""


@dataclass(frozen=True, slots=True)
class ForcedCrossing:
    """Lines whose bundles a section, a run or an entry cannot all keep in
    order: the bundles' orders form a cycle, broken by the merge's tie-break;
    two bundles into one entry carry the lines in opposite orders; or a line
    whose lane a straight seam pins at an entry lies across lines of a feeding
    bundle that does not carry it from the side the entry's order puts it,
    passing those lines there."""

    section_id: str
    run: str | None
    """The level run the crossing lies in; ``None`` for the section order or
    an entry."""
    lines: tuple[str, ...]
    port: str | None = None
    """The entry two feeding bundles cross at; ``None`` for a merge's cycle."""
    across: str | None = None
    """The feeding exit whose bundle the first of :attr:`lines` passes
    through to its lane between that bundle's lanes, the rest of
    :attr:`lines`; ``None`` where one bundle into the entry exchanges the
    lines itself, in its last bend."""
    turn: str | None = None
    """The consumer the first of :attr:`lines` turns into from a perpendicular
    :attr:`port`, past the rest where they turn into nearer ones."""


@dataclass(frozen=True, slots=True)
class GapLeg:
    """A connector's leg into a LEFT or RIGHT entry from off its level, in the
    inter-column gap on the entry's side (see the module docstring)."""

    entry_id: str
    source_id: str
    lines: tuple[str, ...]
    rows: tuple[int, int]
    """The grid rows the leg's ends lie in, lowest first."""
    down: bool
    """Whether the leg runs down the screen to the entry."""


def _frozen(mapping: Mapping[_K, _V]) -> Mapping[_K, _V]:
    return MappingProxyType(dict(mapping))


def _frozen_nested(
    mapping: Mapping[str, Mapping[str, int]],
) -> Mapping[str, Mapping[str, int]]:
    return _frozen({k: _frozen(v) for k, v in mapping.items()})


class _Sealed:
    """A sealed record is shared, never copied: its mappings are read-only."""

    __slots__ = ()

    def __deepcopy__(self, memo: dict[int, object]) -> Self:
        del memo
        return self


@dataclass(frozen=True)
class TrackPlan(_Sealed):
    """Every in-section ``(node, line)``'s planned lane (see the module
    docstring)."""

    lanes: Mapping[tuple[str, str], int]
    """Lane index in the node's section lane frame: lane ``k`` lies ``k``
    offset steps along the frame's secondary sign from the node.  A junction
    takes the lane its feeding exit gives the line.  A perpendicular port's
    lines are in :attr:`perpendicular`."""
    perpendicular: Mapping[str, Mapping[str, int]]
    """Per perpendicular port, each line's offset from the port in offset
    steps to the right of the port's travel (see the module docstring)."""
    forced: tuple[ForcedCrossing, ...]
    rail_origins: Mapping[str, int] = field(default_factory=dict)
    """Per port of a rail-laid section, its lowest plus its highest lane (or
    offset, for a perpendicular port): twice the middle of its bundle, which
    lies on the port, the middle of the fan out to the rails."""
    fan_seams: Mapping[tuple[str, str], int] = field(default_factory=dict)
    """Each ``(node, line)`` whose lane a fan seam fixes, and that lane."""

    def __post_init__(self) -> None:
        object.__setattr__(self, "lanes", _frozen(self.lanes))
        object.__setattr__(self, "fan_seams", _frozen(self.fan_seams))
        object.__setattr__(self, "perpendicular", _frozen_nested(self.perpendicular))
        object.__setattr__(self, "rail_origins", _frozen(self.rail_origins))


@dataclass(frozen=True)
class LanePlan(_Sealed):
    """One layout's planned lane decisions (see the module docstring)."""

    port_orders: PortOrderPlan
    far_sides: frozenset[tuple[str, str, str]]
    """``(entry, exit, line)`` of every connector that leaves its exit's band
    on its far side."""
    tracks: TrackPlan
    gap_legs: Mapping[int, tuple[GapLeg, ...]] = field(default_factory=dict)
    """Keyed by the gap's lower column: the legs landing in it."""

    def __post_init__(self) -> None:
        object.__setattr__(self, "gap_legs", _frozen(self.gap_legs))


class _Frames:
    def __init__(self, graph: MetroGraph) -> None:
        self.graph = graph
        self.frames: dict[str, AxisFrame] = {}

    def __call__(self, section_id: str) -> AxisFrame:
        frame = self.frames.get(section_id)
        if frame is None:
            frame = _section_lane_frame(self.graph, self.graph.sections[section_id])
            self.frames[section_id] = frame
        return frame


def _toward(
    section: Section, frame: AxisFrame, a: Station, b: Station
) -> Direction | None:
    """Direction along *section*'s flow axis from *a* to *b*."""
    delta = frame.primary.get(b) - frame.primary.get(a)
    if abs(delta) < _LEVEL_TURN:
        return None
    side = flow_entry_side(section.direction)
    downstream = ENTRY_SIDE_DIRECTION[side]
    return downstream if delta * downstream.sign > 0 else EXIT_SIDE_DIRECTION[side]


def _sense(frame: AxisFrame, travel: Direction) -> int:
    return 1 if frame.secondary_sign * right_normal_axis_sign(travel) > 0 else -1


def _perpendicular_turns(
    graph: MetroGraph, frames: _Frames
) -> dict[str, tuple[ConsumerTurn, ...]]:
    out: dict[str, tuple[ConsumerTurn, ...]] = {}
    for port_id in sorted(graph.ports):
        port = graph.ports[port_id]
        section = graph.section_for_port(port)
        if not port.is_entry or port.side not in perpendicular_port_sides(
            section.direction
        ):
            continue
        by_consumer: dict[str, set[str]] = {}
        for edge in graph.edges_from(port_id):
            if graph.stations[edge.target].section_id == port.section_id:
                by_consumer.setdefault(edge.target, set()).add(edge.line_id)
        frame = frames(section.id)
        out[port_id] = tuple(
            ConsumerTurn(
                consumer,
                tuple(sorted(lines)),
                _toward(
                    section, frame, graph.stations[port_id], graph.stations[consumer]
                ),
            )
            for consumer, lines in sorted(by_consumer.items())
        )
    return out


def _order_travels(
    graph: MetroGraph, turns: dict[str, tuple[ConsumerTurn, ...]]
) -> dict[str, Direction]:
    out: dict[str, Direction] = {}
    for port_id in sorted(graph.ports):
        port = graph.ports[port_id]
        section = graph.section_for_port(port)
        consumers = turns.get(port_id, ())
        turn = consumers[0].turn if len(consumers) == 1 else None
        if turn is not None:
            out[port_id] = turn
        elif port.side in perpendicular_port_sides(section.direction):
            out[port_id] = ENTRY_SIDE_DIRECTION[flow_entry_side(section.direction)]
        else:
            out[port_id] = port_travel(port)
    return out


def _consumers(graph: MetroGraph, exit_id: str, line_id: str) -> list[str]:
    """The non-junction nodes *line_id* reaches from *exit_id*."""
    found: list[str] = []
    seen: set[str] = set()
    frontier = [e.target for e in graph.edges_from(exit_id) if e.line_id == line_id]
    while frontier:
        node = frontier.pop()
        if node in seen:
            continue
        seen.add(node)
        if node in graph.junction_ids:
            frontier.extend(
                e.target for e in graph.edges_from(node) if e.line_id == line_id
            )
        else:
            found.append(node)
    return sorted(found)


def _entries_reached(graph: MetroGraph, exit_id: str) -> dict[str, set[str]]:
    """Each entry port *exit_id*'s lines reach through junctions, and the
    lines that reach it."""
    reached: dict[str, set[str]] = {}
    for lid in graph.station_lines(exit_id):
        for node in _consumers(graph, exit_id, lid):
            port = graph.ports.get(node)
            if port is not None and port.is_entry:
                reached.setdefault(node, set()).add(lid)
    return reached


def _far_side(
    builder: PortOrderBuilder, exit_id: str, entry_id: str, line_id: str, lateral: float
) -> bool:
    graph = builder.graph
    travel = EXIT_SIDE_DIRECTION[graph.ports[exit_id].side]
    entry_travel = port_travel(graph.ports[entry_id])
    ex, ey = direction_vector(travel)
    nx, ny = direction_vector(entry_travel)
    dot = ex * nx + ey * ny
    if dot == 0:
        return False
    for source, _via in builder.upstream_sources(entry_id, line_id):
        if (
            source == exit_id
            or builder.cell_centre(source) is None
            or abs(builder.cell_lateral(source, entry_id, entry_travel))
            > SAME_Y_TOLERANCE
        ):
            continue
        approach = builder.approach(entry_id, source)
        if (
            approach.kind is ApproachKind.BYPASS
            and approach.lateral * dot * lateral < 0
        ):
            return True
    return False


def _far_sides(builder: PortOrderBuilder) -> frozenset[tuple[str, str, str]]:
    graph = builder.graph
    out: set[tuple[str, str, str]] = set()
    for exit_id in sorted(graph.ports):
        port = graph.ports[exit_id]
        section = graph.section_for_port(port)
        if port.is_entry or port.side in perpendicular_port_sides(section.direction):
            continue
        if builder.cell_centre(exit_id) is None:
            continue
        travel = EXIT_SIDE_DIRECTION[port.side]
        for line_id in graph.station_lines(exit_id):
            for entry_id in _consumers(builder.graph, exit_id, line_id):
                entry = graph.ports.get(entry_id)
                if (
                    entry is None
                    or not entry.is_entry
                    or builder.cell_centre(entry_id) is None
                    or entry.side
                    in perpendicular_port_sides(graph.section_for_port(entry).direction)
                ):
                    continue
                lateral = builder.cell_lateral(entry_id, exit_id, travel)
                if abs(lateral) <= SAME_Y_TOLERANCE:
                    continue
                if _far_side(builder, exit_id, entry_id, line_id, lateral):
                    out.add((entry_id, exit_id, line_id))
    return frozenset(out)


_Spans = dict[str, list[tuple[float, float]]]


_Conflict = Callable[[str, str], bool]
_TURNED_IN = 1e-4
_SIDED = 0.05
_OUTSIDE = 0.01
_ON_GRID = 0.05


class _Arrival(NamedTuple):
    key: float
    neighbour: int | None
    nest: float | None
    joins: str | None
    """The run station a line from an in-section source joins at."""


class _Reach(NamedTuple):
    """Where a line leaving an exit heads for one consumer."""

    lateral: float
    """Across the exit's travel, positive to the traveller's right."""
    ahead: float | None
    """Grid distance along the travel to an off-band consumer's cell."""
    consumer: str
    """The node past the exit that takes the line in."""


_Mates = tuple[str, ...]
_TurnOff = tuple[float, int]
"""Where a line turns off an entry's travel: how far along it, and the side
across it (``+1`` the traveller's right)."""


class _Rider(NamedTuple):
    """A ``(node, line)`` a loop carries on its sources' lane (the module
    docstring's loops)."""

    node: str
    line: str
    sources: tuple[str, ...]


@dataclass
class _Section:
    """One section's nodes, in-section edges and level runs."""

    id: str
    nodes: list[str]
    ins: dict[tuple[str, str], list[str]]
    outs: dict[tuple[str, str], list[str]]
    runs: dict[str, list[str]]
    run_of: dict[str, str]
    """The run each node lies in or rides."""
    level_run_of: dict[str, str]
    """The unsplit level run each node lies in."""
    later_parts: set[str]
    riders: dict[str, list[_Rider]] = field(default_factory=dict)
    """Per run, the loop riders it seats."""


@dataclass
class _Run:
    """One level run (or part of one) of a section."""

    sec: _Section
    key: str
    members: list[str]
    member_set: set[str]
    present: list[str]
    lateral: float
    level_run: str
    passing: list[tuple[str, float, float, str, str]] = field(default_factory=list)
    """``(line, from, to, source, target)``: each edge from an entry port of
    the run to another of its nodes, with its flow span."""


class _Tracks:
    """Decides every section's lanes (the module docstring's track plan),
    upstream sections first.
    """

    def __init__(self, graph: MetroGraph, frames: _Frames) -> None:
        self.graph = graph
        self.frames = frames
        self.turns = _perpendicular_turns(graph, frames)
        self.travels = _order_travels(graph, self.turns)
        self.senses = {
            port_id: _sense(frames(graph.ports[port_id].section_id), travel)
            for port_id, travel in self.travels.items()
        }
        self.step = graph_offset_step(graph)
        self.builder = PortOrderBuilder(graph, self.exit_order, self.seam_order)
        exit_ports = divergence_junction_exit_ports(graph)
        self.stack_detours: dict[tuple[str, str, str], int] = {}
        """``(exit, line, entry)`` of each junction branch diverting round its
        column's stack, to the screen side it detours on
        (:func:`stack_detour_side`)."""
        for junction_id, edge in stack_diverted_junction_branches(
            graph, exit_ports
        ).items():
            exit_id = exit_ports[junction_id]
            section = trailing_exit_section(graph, graph.ports[exit_id])
            assert section is not None
            self.stack_detours[(exit_id, edge.line_id, edge.target)] = (
                stack_detour_side(graph, section)
            )
        self.lanes: dict[tuple[str, str], int] = {}
        self.seam_lanes: dict[str, dict[str, int]] = {}
        self.seam_sources: dict[tuple[str, str], str] = {}
        self.done: set[str] = set()
        self.busy: set[str] = set()
        self.forced: list[ForcedCrossing] = []
        self.descendants: dict[str, set[str]] = {}
        self.fan_slots: dict[tuple[str, str], int] = {}
        self.fan_seams: dict[tuple[str, str], int] = {}
        for plan in graph.fan_plans:
            if plan.owns_geometry:
                for carrier in plan.offset_carriers:
                    for slot in carrier.assignments:
                        self.fan_slots[(carrier.station_id, slot.line_id)] = slot.slot

    def lateral(self, node: str, section_id: str) -> float:
        return self.frames(section_id).secondary.get(self.graph.stations[node])

    def perpendicular(self, port_id: str) -> bool:
        port = self.graph.ports[port_id]
        return port.side in perpendicular_port_sides(
            self.graph.section_for_port(port).direction
        )

    def along(self, node: str, section_id: str) -> float:
        frame = self.frames(section_id)
        return frame.primary_sign * frame.primary.get(self.graph.stations[node])

    def plan(self, orders: Mapping[str, PortOrder]) -> TrackPlan:
        """The track plan of the decided sections."""
        graph = self.graph
        lanes = dict(self.lanes)
        for junction in sorted(graph.junction_ids):
            for edge in graph.edges_to(junction):
                key = (edge.source, edge.line_id)
                if key in self.lanes:
                    lanes[(junction, edge.line_id)] = self.lanes[key]
        across = self._perpendicular_offsets(orders)
        for port_id in sorted(graph.ports):
            if graph.ports[port_id].is_entry and not self.perpendicular(port_id):
                self._record_interleaves(port_id)
                self._record_corridor_joins(port_id)
        flat = {
            key: lane
            for key, lane in lanes.items()
            if key[0] not in graph.ports or not self.perpendicular(key[0])
        }
        return TrackPlan(
            flat,
            across,
            tuple(self.forced),
            _rail_origins(graph, flat, across),
            self.fan_seams,
        )

    # ---- perpendicular ports

    def _perpendicular_offsets(
        self, orders: Mapping[str, PortOrder]
    ) -> dict[str, dict[str, int]]:
        """Each perpendicular port's offsets (see :class:`TrackPlan`)."""
        graph = self.graph
        wanted = self.perpendicular_seams()
        across: dict[str, dict[str, int]] = {}
        for port_id in sorted(graph.ports, key=lambda p: (graph.ports[p].is_entry, p)):
            lines = graph.station_lines(port_id)
            if not self.perpendicular(port_id) or any(
                (port_id, lid) not in self.lanes for lid in lines
            ):
                continue
            port = graph.ports[port_id]
            draw = draw_sign(graph, port) * right_normal_axis_sign(port_travel(port))
            drawn = self._carry(port_id, draw, orders.get(port_id))
            consumers = [t for t in self.turns.get(port_id, ()) if t.lines]
            if port.is_entry and len(consumers) >= 2:
                drawn = self._turn_merge(port_id, consumers, draw, orders.get(port_id))
            own = {lid: draw * v for lid, v in drawn.items()}
            want = wanted.get(port_id)
            if want is not None and len({want[lid] - own[lid] for lid in lines}) == 1:
                own = dict(want)
            elif port.is_entry:
                shift = {
                    k - own[lid]
                    for lid in lines
                    for k in self._drops(port_id, lid, across)
                }
                if len(shift) == 1 and abs(step := shift.pop()) < len(lines):
                    own = {lid: k + step for lid, k in own.items()}
            if port.is_entry:
                self._turn_crossings(port_id, consumers, own)
            across[port_id] = own
        return dict(sorted(across.items()))

    def _turn_crossings(
        self, port_id: str, consumers: Sequence[ConsumerTurn], own: Mapping[str, int]
    ) -> None:
        """Record each line a perpendicular entry hands a farther consumer
        that lies, at the port, on the turn's side of lines turning the same
        way into a nearer one: it crosses them where they turn."""
        graph = self.graph
        reach = {t.consumer_id: self._turn_reach(port_id, t) for t in consumers}
        for far in consumers:
            if far.turn is None:
                continue
            far_along, side = reach[far.consumer_id]
            for lid in far.lines:
                crossed = sorted(
                    other
                    for near in consumers
                    if near.turn is far.turn
                    and reach[near.consumer_id][0] < far_along - SAME_COORD_TOLERANCE
                    for other in near.lines
                    if side * (own[lid] - own[other]) > 0
                )
                if crossed:
                    self.forced.append(
                        ForcedCrossing(
                            graph.ports[port_id].section_id,
                            None,
                            (lid, *crossed),
                            port_id,
                            turn=far.consumer_id,
                        )
                    )

    def _along_travel(self, port_id: str, node: str) -> float:
        """How far *node* lies from *port_id* along the port's travel."""
        graph = self.graph
        port, at = graph.stations[port_id], graph.stations[node]
        return _ahead((at.x, at.y), (port.x, port.y), port_travel(graph.ports[port_id]))

    def _turn_reach(self, port_id: str, turn: ConsumerTurn) -> _TurnOff:
        """Where *turn*'s lines turn off perpendicular entry *port_id*'s
        travel: how far along it its consumer lies, and the side across it
        they turn to (``+1`` the traveller's right, ``0`` for a consumer level
        with the port)."""
        travel = port_travel(self.graph.ports[port_id])
        along = self._along_travel(port_id, turn.consumer_id)
        if turn.turn is None:
            return along, 0
        (vx, _vy), (tx, ty) = direction_vector(travel), direction_vector(turn.turn)
        return along, right_normal_axis_sign(travel) * (tx if vx == 0 else ty)

    def _turn_off(self, entry_id: str, lid: str) -> _TurnOff | None:
        """Where *lid* first turns off entry *entry_id*'s travel inside its
        section (see :meth:`_turn_reach`); ``(inf, 0)`` where it runs on
        level out of a flow-side exit, the node it ends at with side ``0``
        where it ends on level, ``None`` where that is unknown: it forks,
        leaves the section, turns into a consumer level with a perpendicular
        entry, or leaves by a perpendicular exit first."""
        if self.perpendicular(entry_id):
            turns = [t for t in self.turns.get(entry_id, ()) if lid in t.lines]
            if len(turns) != 1 or turns[0].turn is None:
                return None
            return self._turn_reach(entry_id, turns[0])
        sid = self.graph.ports[entry_id].section_id
        found = self._leaving(lid, entry_id, sid, self.lateral(entry_id, sid))
        if found is None:
            return None
        node, offset = found
        if not offset:
            port = self.graph.ports.get(node)
            if port is not None and not port.is_entry:
                return float("inf"), 0
            return self._along_travel(entry_id, node), 0
        side = _sign(offset) * self.senses[entry_id]
        return self._along_travel(entry_id, node), side

    def _drops(
        self, port_id: str, lid: str, across: Mapping[str, Mapping[str, int]]
    ) -> set[int]:
        """*lid*'s offsets at perpendicular entry *port_id* on the lane it drops
        in on straight from a perpendicular exit upstream along the entry's
        travel, past no section box."""
        graph = self.graph
        travel = port_travel(graph.ports[port_id])
        (vx, vy), sign = direction_vector(travel), right_normal_axis_sign(travel)
        axis = "x" if vx == 0 else "y"
        here = graph.stations[port_id]
        out: set[int] = set()
        for node, _via in self.builder.upstream_sources(port_id, lid):
            there = graph.stations[node]
            if (
                node not in across
                or port_travel(graph.ports[node]) is not travel
                or (here.x - there.x) * vx + (here.y - there.y) * vy <= 0
            ):
                continue
            base = there.x if axis == "x" else there.y
            at = base + sign * across[node][lid] * self.step
            k = _on_grid(sign * (at - (here.x if axis == "x" else here.y)) / self.step)
            if k is not None and not _boxes_across(graph, port_id, node, at, axis):
                out.add(k)
        return out

    def _carry(
        self, port_id: str, draw: int, order: PortOrder | None
    ) -> dict[str, int]:
        """The port's lines along its draw axis, from the port: the one column
        they turn into or out of carried with its gaps, else the port's order
        side by side, else their own lanes."""
        graph = self.graph
        port = graph.ports[port_id]
        lines = graph.station_lines(port_id)
        lanes: dict[str, int] = {}
        column: set[str] = set()
        for lid in lines:
            if port.is_entry:
                ends = [
                    e.target
                    for e in graph.edges_from(port_id)
                    if e.line_id == lid
                    and graph.stations[e.target].section_id == port.section_id
                ]
            else:
                ends = [
                    e.source
                    for e in graph.edges_to(port_id)
                    if e.line_id == lid
                    and graph.stations[e.source].section_id == port.section_id
                ]
            column.update(ends)
            held = [self.lanes[(n, lid)] for n in ends if (n, lid) in self.lanes]
            lanes[lid] = min(held) if held else self.lanes[(port_id, lid)]
        sense = self.senses[port_id]
        if len(column) == 1 and len(set(lanes.values())) == len(lanes):
            if port.is_entry and min(lanes.values()) > 0:
                return {lid: draw * sense * k for lid, k in lanes.items()}
            top = max(lanes.values())
            drawn = {
                lid: k if draw * sense > 0 else top - k for lid, k in lanes.items()
            }
        elif order is not None and order.lines is not None:
            steps = self._fed_entry_steps(port_id, order.lines)
            top = steps[-1]
            drawn = {
                lid: k if draw > 0 else top - k
                for k, lid in zip(steps, order.lines, strict=True)
            }
        else:
            drawn = {lid: self.lanes[(port_id, lid)] for lid in lines}
        if port.is_entry:
            least = min(drawn.values())
            drawn = {lid: k - least for lid, k in drawn.items()}
        return drawn

    def _fed_entry_steps(self, port_id: str, lines: Sequence[str]) -> list[int]:
        """Each of an exit's *lines*, in its order, as a step from the first:
        the gaps the one flow-side entry they all cross into keeps between
        them, else side by side."""
        graph = self.graph
        entries: set[str] = set()
        for edge in graph.edges_from(port_id):
            node = edge.target
            while node in graph.junction_ids:
                onward = [
                    e for e in graph.edges_from(node) if e.line_id == edge.line_id
                ]
                if len(onward) != 1:
                    break
                node = onward[0].target
            entries.add(node)
        entry = entries.pop() if len(entries) == 1 else None
        if (
            entry is None
            or entry not in graph.ports
            or not graph.ports[entry].is_entry
            or self.perpendicular(entry)
            or any((entry, lid) not in self.lanes for lid in lines)
        ):
            return list(range(len(lines)))
        held = [self.lanes[(entry, lid)] for lid in lines]
        if held == sorted(held):
            return [k - held[0] for k in held]
        if held == sorted(held, reverse=True):
            return [held[0] - k for k in held]
        return list(range(len(lines)))

    def _turn_merge(
        self,
        port_id: str,
        consumers: Sequence[ConsumerTurn],
        draw: int,
        order: PortOrder | None,
    ) -> dict[str, int]:
        """A perpendicular entry's lines side by side along its draw axis:
        each consumer's lines in the order they hold after turning into it,
        the port's order deciding the rest."""
        graph = self.graph
        lines = graph.station_lines(port_id)
        sign = self.frames(graph.ports[port_id].section_id).secondary_sign
        chains = [
            self._after_turn(turn, sign)
            for turn in consumers
            if turn.turn is not None and len(turn.lines) >= 2
        ]
        base = (
            list(order.lines)
            if order is not None
            and order.lines is not None
            and set(order.lines) == set(lines)
            else sorted(lines)
        )
        merged = merge_orders(base, chains, lines)
        n = len(merged)
        return {lid: i if draw > 0 else n - 1 - i for i, lid in enumerate(merged)}

    def _after_turn(self, turn: ConsumerTurn, sign: float) -> list[str]:
        """*turn*'s lines travel-left to travel-right after turning into its
        consumer."""
        assert turn.turn is not None
        across = right_normal_axis_sign(turn.turn) * sign
        return sorted(
            turn.lines, key=lambda lid: across * self.lanes[(turn.consumer_id, lid)]
        )

    def exit_order(self, port_id: str) -> tuple[str, ...] | None:
        """The exit's lines by lane, read across its travel."""
        lines = self.graph.station_lines(port_id)
        if not self.section(self.graph.ports[port_id].section_id) or any(
            (port_id, lid) not in self.lanes for lid in lines
        ):
            return None
        lines = sorted(lines, key=lambda lid: (self.lanes[(port_id, lid)], lid))
        return tuple(lines if self.senses[port_id] > 0 else reversed(lines))

    # ---- straight seams

    def seam_order(
        self, entry_id: str, order: tuple[str, ...] | None
    ) -> tuple[str, ...] | None:
        """The entry's lines by the lanes its straight seams pin, read across
        its travel; ``None`` when no line is pinned."""
        graph = self.graph
        entry = graph.ports[entry_id]
        if entry_id not in graph.sections[
            entry.section_id
        ].entry_ports or self.perpendicular(entry_id):
            return None
        pins = self._pins(entry_id)
        if not pins:
            return None
        lines = graph.station_lines(entry_id)
        priority = self.builder.priority
        ascending = (
            list(order)
            if order is not None
            else sorted(lines, key=lambda lid: (priority.get(lid, 0), lid))
        )
        if self.senses[entry_id] < 0:
            ascending.reverse()
        slotted = {
            lid: self.fan_slots[(entry_id, lid)]
            for lid in lines
            if (entry_id, lid) in self.fan_slots
        }
        pins = {
            lid: pin
            for lid, pin in pins.items()
            if slotted.get(lid, pin[0]) == pin[0]
            and all(k != pin[0] or m == lid for m, k in slotted.items())
        }
        if not pins:
            return None
        fixed = {lid: k for lid, (k, _x) in pins.items()} | slotted
        bundles = self._feeding_bundles(entry_id)
        crossing = _opposed(bundles)
        if crossing:
            self.forced.append(
                ForcedCrossing(entry.section_id, None, crossing, entry_id)
            )
        lanes = _fill_round_pins(ascending, fixed, bundles)
        if order is not None:
            self._record_pinned_crossings(entry_id, ascending, pins, lanes)
        self.seam_lanes[entry_id] = lanes
        for lid, (_lane, exit_id) in pins.items():
            self.seam_sources[(entry_id, lid)] = exit_id
        by_lane = sorted(lines, key=lambda lid: (lanes[lid], lid))
        return tuple(by_lane if self.senses[entry_id] > 0 else reversed(by_lane))

    def _record_pinned_crossings(
        self,
        entry_id: str,
        ascending: Sequence[str],
        pins: Mapping[str, object],
        lanes: Mapping[str, int],
    ) -> None:
        """A pinned line whose lane at *entry_id* lies across lines of a
        feeding bundle that does not carry it from the side *ascending* puts it
        crosses those lines there."""
        rank = {lid: i for i, lid in enumerate(ascending)}
        section_id = self.graph.ports[entry_id].section_id
        feeders = sorted(self._feeders(entry_id).items())
        for passing in sorted(pins):
            for source, carried in feeders:
                if passing in carried:
                    continue
                crossed = tuple(
                    m
                    for m in carried
                    if m in rank
                    and m in lanes
                    and (rank[m] - rank[passing]) * (lanes[m] - lanes[passing]) < 0
                )
                if crossed:
                    self.forced.append(
                        ForcedCrossing(
                            section_id, None, (passing, *crossed), entry_id, source
                        )
                    )

    def _feeders(self, entry_id: str) -> dict[str, list[str]]:
        """Each node feeding *entry_id*, with the lines it feeds there."""
        feeding: dict[str, list[str]] = {}
        for lid in self.graph.station_lines(entry_id):
            for node, _via in self.builder.upstream_sources(entry_id, lid):
                feeding.setdefault(node, []).append(lid)
        return feeding

    def _record_interleaves(self, entry_id: str) -> None:
        """A line whose lane at *entry_id* lies between the lanes of a
        feeding exit's bundle that does not carry it crosses that bundle."""
        graph = self.graph
        lines = graph.station_lines(entry_id)
        if any((entry_id, lid) not in self.lanes for lid in lines):
            return
        for node, carried in sorted(self._feeders(entry_id).items()):
            held = sorted(self.lanes[(entry_id, lid)] for lid in carried)
            if node not in graph.ports or len(held) < 2:
                continue
            for lid in sorted(set(lines).difference(carried)):
                if held[0] < self.lanes[(entry_id, lid)] < held[-1]:
                    self.forced.append(
                        ForcedCrossing(
                            graph.ports[entry_id].section_id,
                            None,
                            (lid, *sorted(carried)),
                            entry_id,
                            node,
                        )
                    )

    def _record_corridor_joins(self, entry_id: str) -> None:
        """Sources off *entry_id*'s level, ahead along its travel axis, join one
        corridor toward it from their side: a later joiner's line lying past an
        earlier one's from that side, across the entry's travel, crosses it (a
        bundle keeps its travel order round its turns)."""
        graph, port, lanes = self.graph, self.graph.stations[entry_id], self.lanes
        tx, ty = direction_vector(port_travel(graph.ports[entry_id]))
        ux, uy = abs(tx), abs(ty)
        joins = []
        for e in graph.edges_to(entry_id):
            src = graph.stations[approach_source(graph, e.source, e.line_id)]
            dx, dy = port.x - src.x, port.y - src.y
            t, d = _sign(dx * ux + dy * uy), _sign(dx * uy + dy * ux)
            if t == -(tx + ty) and d and (entry_id, e.line_id) in lanes:
                joins.append(((t, d), t * (src.x * ux + src.y * uy), src.id, e.line_id))
        sec, side = graph.ports[entry_id].section_id, self.senses[entry_id] * (ux or -1)
        for (td, ahead, _b, lid), (td2, behind, a, m) in (
            (j, k) for j in joins for k in joins
        ):
            past = (
                (lanes[(entry_id, lid)] - lanes[(entry_id, m)]) * side * td[0] * td[1]
            )
            if td == td2 and behind < ahead and past > 0:
                self.forced.append(ForcedCrossing(sec, None, (lid, m), entry_id, a))

    def _feeding_bundles(self, entry_id: str) -> list[list[str]]:
        """Each feeding exit's bundle of *entry_id*'s lines, two or more, in
        its order read up the entry's lane index."""
        graph, builder = self.graph, self.builder
        bundles = []
        for node, carried in sorted(self._feeders(entry_id).items()):
            held = builder.order_of(node) if node in graph.ports else None
            if len(carried) < 2 or held is None or held.lines is None:
                continue
            bundle = [lid for lid in held.lines if lid in carried]
            bundles.append(bundle if self.senses[entry_id] > 0 else bundle[::-1])
        return bundles

    def _pins(self, entry_id: str) -> dict[str, tuple[int, str]]:
        """Per line crossing a straight seam into *entry_id*, the lane that
        keeps it on its exit's coordinate, and that exit."""
        graph, builder = self.graph, self.builder
        pins: dict[str, tuple[int, str]] = {}
        for lid in graph.station_lines(entry_id):
            found = set()
            for exit_id, _via in builder.upstream_sources(entry_id, lid):
                lane = self._straight_lane(entry_id, exit_id, lid)
                if lane is not None:
                    found.add((lane, exit_id))
            if len({lane for lane, _x in found}) == 1:
                pins[lid] = min(found)
        if not pins:
            return pins
        feeding = self._feeders(entry_id)
        for lid in sorted(pins):
            bundles = [
                (node, carried)
                for node, carried in feeding.items()
                if len(carried) >= 2 and lid in carried and node != pins[lid][1]
            ]
            if bundles and not self._pin_fits_bundles(pins, bundles):
                del pins[lid]
        return pins

    def _straight_seam(self, entry_id: str, exit_id: str) -> bool:
        """Whether *exit_id* faces the entry across a straight seam: a level
        seam on one lane coordinate, the two grid cells level in one band."""
        graph, builder = self.graph, self.builder
        exit_port = graph.ports.get(exit_id)
        entry = graph.ports[entry_id]
        if (
            exit_port is None
            or exit_port.is_entry
            or self.perpendicular(exit_id)
            or EXIT_SIDE_DIRECTION[exit_port.side] is not port_travel(entry)
            or self.frames(exit_port.section_id).secondary.name
            != self.frames(entry.section_id).secondary.name
        ):
            return False
        here = self.lateral(entry_id, entry.section_id)
        there = self.lateral(exit_id, exit_port.section_id)
        return not (
            abs(there - here) > SAME_Y_TOLERANCE
            or builder.cell_centre(entry_id) is None
            or builder.cell_centre(exit_id) is None
            or abs(builder.cell_lateral(exit_id, entry_id, port_travel(entry)))
            > SAME_Y_TOLERANCE
            or builder.approach(entry_id, exit_id).kind is not ApproachKind.LEVEL
        )

    def _seam_lane(self, from_id: str, to_id: str, lane: int) -> int | None:
        """The lane on *to_id*'s lane grid on the coordinate of *from_id*'s
        *lane*, the two ports' sections laying lanes along one axis."""
        graph = self.graph
        a, b = graph.ports[from_id].section_id, graph.ports[to_id].section_id
        drawn = self.lateral(from_id, a) + self.frames(a).secondary_sign * lane * (
            self.step
        )
        here = self.lateral(to_id, b)
        return _on_grid((drawn - here) / (self.frames(b).secondary_sign * self.step))

    def _straight_lane(self, entry_id: str, exit_id: str, line_id: str) -> int | None:
        """The entry lane on *exit_id*'s coordinate for *line_id*, when the
        exit faces the entry across a straight seam."""
        if not self._straight_seam(entry_id, exit_id):
            return None
        self.builder.order_of(exit_id)
        lane = self.lanes.get((exit_id, line_id))
        if lane is None:
            return None
        return self._seam_lane(exit_id, entry_id, lane)

    def _fan_seam_lanes(self, exit_id: str, line_id: str) -> set[int]:
        """The lanes at *exit_id* landing *line_id* on the slot a fan plan's
        carrier fixes at an entry its connector reaches straight across a
        straight seam."""
        graph = self.graph
        if exit_id not in graph.ports:
            return set()
        found: set[int] = set()
        for edge in graph.edges_from(exit_id):
            if (
                edge.line_id != line_id
                or edge.target not in graph.ports
                or (slot := self.fan_slots.get((edge.target, line_id))) is None
                or not self._straight_seam(edge.target, exit_id)
            ):
                continue
            lane = self._seam_lane(edge.target, exit_id, slot)
            if lane is not None:
                found.add(lane)
        return found

    def _pin_fits_bundles(
        self, pins: Mapping[str, tuple[int, str]], bundles: list[tuple[str, list[str]]]
    ) -> bool:
        """Whether every feeding bundle holds its pinned lines in its own
        lane order, so its other lines can take that order round the pins."""
        for node, carried in bundles:
            if node in self.graph.ports:
                self.builder.order_of(node)
            if any((node, lid) not in self.lanes for lid in carried):
                return False
            pinned = sorted(
                (lid for lid in carried if lid in pins),
                key=lambda lid: self.lanes[(node, lid)],
            )
            if [pins[lid][0] for lid in pinned] != sorted(
                pins[lid][0] for lid in pinned
            ):
                return False
        return True

    # ---- born lines

    def _born_order(
        self, sec: _Section, order: Sequence[str], born: set[str]
    ) -> list[str]:
        """*order* with each born line moved past the lines it leaves an exit
        with to the side its consumer lies, or joins its consumer from."""
        graph = self.graph
        out = list(order)
        exits = [
            x
            for x in sorted(graph.sections[sec.id].exit_ports)
            if x in graph.ports and not self.perpendicular(x)
        ]
        for lid in sorted(born):
            for exit_id in exits:
                if lid not in graph.station_lines(exit_id) or not self._born_beside(
                    sec, exit_id, lid
                ):
                    continue
                kept = [
                    m
                    for m in graph.station_lines(exit_id)
                    if m != lid and m not in born and m in out
                ]
                if not kept:
                    continue
                nearest = {m: self._nearest(exit_id, m) for m in (lid, *kept)}
                laterals = {m: v for m, v in nearest.items() if v is not None}
                if len(laterals) < len(nearest):
                    continue
                mine = laterals.pop(lid)
                sense = self.senses[exit_id]
                higher = [
                    m for m in kept if sense * (laterals[m] - mine) > SAME_Y_TOLERANCE
                ]
                lower = [
                    m for m in kept if sense * (mine - laterals[m]) > SAME_Y_TOLERANCE
                ]
                if not higher and not lower:
                    side = sense * self._joined_side(exit_id, lid, kept)
                    if side == 0:
                        continue
                    higher, lower = (kept, []) if side < 0 else ([], kept)
                out.remove(lid)
                if not lower:
                    out.insert(0, lid)
                elif not higher:
                    out.append(lid)
                else:
                    out.insert(max(out.index(m) for m in lower) + 1, lid)
                break
        return out

    def _born_beside(self, sec: _Section, exit_id: str, lid: str) -> bool:
        """Whether *lid* is born on the run of *exit_id*."""
        graph = self.graph
        return any(
            sec.run_of[n] == sec.run_of[exit_id]
            and lid in graph.station_lines(n)
            and not any(
                e.line_id == lid and graph.stations[e.source].section_id == sec.id
                for e in graph.edges_to(n)
            )
            for n in sec.nodes
        )

    def _joined_side(self, exit_id: str, lid: str, kept: Sequence[str]) -> int:
        """The side, across *exit_id*'s travel, *lid* takes of *kept* by the
        sides each also joins its consumers from, else by the side it turns
        off the entry they reach (:meth:`_turn_side`); ``0`` when that gives
        none."""
        mine = self._join_sides(exit_id, lid)
        theirs = [self._join_sides(exit_id, m) for m in kept]
        known = [t for t in theirs if t is not None]
        if (
            mine is not None
            and len(known) == len(theirs)
            and (len(mine) >= 2 or any(len(t) >= 2 for t in known))
            and (side := _past(mine, known))
        ):
            return side
        return self._turn_side(exit_id, lid, kept)

    def _turn_side(self, exit_id: str, lid: str, mates: Sequence[str]) -> int:
        """The side, across *exit_id*'s travel, *lid* takes of *mates* where
        *exit_id* carries them and nothing else, they all leave it for one
        entry and nothing else, and that entry is fed by *exit_id* alone, so
        it crosses none of them where they turn off the entry's travel (a
        bundle keeps its sides from the exit to the entry, and no other line
        joins it on the way): the side every pairing of it with one mate
        gives (:func:`_turn_order`), where all agree, so a line turning off
        nearer than one mate and farther than another can still take a side.
        ``0`` where two pairings differ, or one gives none: the nearer of it
        and the mate turns off to no side, or they turn off level; or where
        any turn-off is unknown
        (:meth:`_turn_off`)."""
        if set(self.graph.station_lines(exit_id)) != {lid, *mates}:
            return 0
        ends = {
            tuple(_consumers(self.builder.graph, exit_id, m)) for m in (lid, *mates)
        }
        if len(ends) != 1:
            return 0
        (end,) = ends
        if len(end) != 1:
            return 0
        entry_id = end[0]
        port = self.graph.ports.get(entry_id)
        if (
            port is None
            or not port.is_entry
            or list(self._feeders(entry_id)) != [exit_id]
        ):
            return 0
        offs = [self._turn_off(entry_id, m) for m in (lid, *mates)]
        known = [off for off in offs if off is not None]
        if len(known) < len(offs):
            return 0
        mine, *theirs = known
        sides = {_turn_order(mine, off) for off in theirs}
        return sides.pop() if len(sides) == 1 else 0

    def _join_sides(self, exit_id: str, lid: str) -> set[int] | None:
        """The sides, across *exit_id*'s travel, *lid* joins its consumer
        entries from: level for the connector from *exit_id*, and each other
        source's side in the entry's travel (its cell, else its approach)."""
        graph, builder = self.graph, self.builder
        sides = {0}
        for node in _consumers(builder.graph, exit_id, lid):
            port = graph.ports.get(node)
            if port is None or not port.is_entry or self.perpendicular(node):
                continue
            if builder.cell_centre(node) is None:
                return None
            travel = port_travel(port)
            for source, _via in builder.upstream_sources(node, lid):
                if source == exit_id or builder.cell_centre(source) is None:
                    continue
                lateral = builder.cell_lateral(source, node, travel)
                if abs(lateral) <= SAME_Y_TOLERANCE:
                    lateral = builder.approach(node, source).lateral
                sides.add(_sign(lateral))
        return sides

    def _downstream(self, exit_id: str, lid: str) -> list[_Reach] | None:
        """Where *lid* heads for past *exit_id*, per consumer: an off-band
        consumer's cell lateral (a far-side approach reversing it), else the
        approach record read from the exit, or from a flow-side consumer entry
        when it states a side across a parallel travel.  A stack detour
        (:attr:`stack_detours`) takes its magnitude from that exit's approach
        record and its sign from :func:`stack_detour_side`."""
        graph, builder = self.graph, self.builder
        here = builder.cell_centre(exit_id)
        if here is None:
            return None
        travel = EXIT_SIDE_DIRECTION[graph.ports[exit_id].side]
        out = []
        for node in _consumers(builder.graph, exit_id, lid):
            cell = builder.cell_centre(node)
            if cell is None:
                continue
            port = graph.ports.get(node)
            entry = port is not None and port.is_entry and not self.perpendicular(node)
            lateral = builder.cell_lateral(node, exit_id, travel)
            if abs(lateral) > SAME_Y_TOLERANCE:
                if entry and _far_side(builder, exit_id, node, lid, lateral):
                    lateral = -lateral
                out.append(_Reach(lateral, _ahead(cell, here, travel), node))
                continue
            lateral = -builder.approach(exit_id, node).lateral
            detour_side = self.stack_detours.get((exit_id, lid, node))
            if detour_side is not None:
                lateral = abs(lateral) * detour_side * right_normal_axis_sign(travel)
            elif entry:
                assert port is not None
                own = builder.approach(node, exit_id)
                parallel = _dot(port_travel(port), travel)
                if own.kind is not ApproachKind.LEVEL and abs(parallel) > 0.5:
                    lateral = own.lateral * parallel
            out.append(_Reach(lateral, None, node))
        return out or None

    def _nearest(self, exit_id: str, lid: str) -> float | None:
        reaches = self._downstream(exit_id, lid)
        if reaches is None:
            return None
        return _closest(r.lateral for r in reaches)

    def _peel_chains(self, section_id: str, born: set[str]) -> list[list[str]]:
        """Per flow-side exit opening one divergence fan, its born lines in
        the fan's peel order, ascending the section's lanes."""
        graph = self.graph
        section = graph.sections[section_id]
        out = []
        for exit_id in sorted(section.exit_ports):
            if exit_id not in graph.ports or self.perpendicular(exit_id):
                continue
            junctions = sorted(
                {
                    e.target
                    for e in graph.edges_from(exit_id)
                    if e.target in graph.junction_ids
                }
            )
            if len(junctions) != 1:
                continue
            peel = fanout_divergence_peel_order(
                graph, junctions[0], self.builder.priority, None, section.direction
            )
            if not peel or set(peel) != set(graph.station_lines(exit_id)):
                continue
            chain = [lid for lid in peel if lid in born]
            if len(chain) >= 2:
                sign = self.frames(section_id).secondary_sign
                out.append(chain if sign > 0 else chain[::-1])
        return out

    def _forward_chains(
        self, section_id: str, born: set[str], order: Sequence[str]
    ) -> list[list[str]]:
        """Per flow-side exit carrying two or more born lines, those lines in
        the order of the sides they head for where their bundle parts."""
        graph = self.graph
        out = []
        for exit_id in sorted(graph.sections[section_id].exit_ports):
            if exit_id not in graph.ports or self.perpendicular(exit_id):
                continue
            group = sorted(lid for lid in graph.station_lines(exit_id) if lid in born)
            if len(group) < 2:
                continue
            heads = self._parting(exit_id, group)
            if heads is None or len({round(r.lateral, 3) for r in heads.values()}) < 2:
                continue
            sense = self.senses[exit_id]
            position = {
                lid: order.index(lid) if lid in order else len(order) for lid in group
            }

            def side(lid: str, sense: int = sense) -> tuple[float, float]:
                head = heads[lid]
                round_by = -(head.ahead or 0.0) * _sign(head.lateral)
                return (round(sense * head.lateral, 3), round(sense * round_by, 3))

            chain = sorted(group, key=lambda lid: (*side(lid), position[lid]))
            out.append(self._fan_landing(chain, heads, side, sense))
        return out

    def _fan_landing(
        self,
        chain: Sequence[str],
        heads: Mapping[str, _Reach],
        side: Callable[[str], tuple[float, float]],
        sense: int,
    ) -> list[str]:
        """*chain* with the lines of each tie on *side* that land on one
        flow-side entry's fan-plan carrier, in their places, in the carrier's
        slot order read across the exit's lanes (*sense*)."""
        graph = self.graph
        landing: dict[tuple[tuple[float, float], str], list[tuple[int, str]]] = {}
        for lid in chain:
            entry_id = heads[lid].consumer
            port = graph.ports.get(entry_id)
            slot = self.fan_slots.get((entry_id, lid))
            if (
                port is None
                or not port.is_entry
                or self.perpendicular(entry_id)
                or slot is None
            ):
                continue
            rank = sense * self.senses[entry_id] * slot
            landing.setdefault((side(lid), entry_id), []).append((rank, lid))
        out = list(chain)
        for ranked in landing.values():
            out = _apply_chain(out, [lid for _rank, lid in sorted(ranked)])
        return out

    def _parting(self, exit_id: str, group: Sequence[str]) -> dict[str, _Reach] | None:
        """Each line's nearest reach, across the travel of the exit where the
        bundle leaving *exit_id* first parts, of the side it heads for there;
        ``None`` where the bundle parts inside a section or the sides of a
        line forking right past that exit straddle another's."""
        graph = self.graph
        followed: set[str] = set()
        while exit_id not in followed:
            followed.add(exit_id)
            reached = {
                lid: set(_consumers(self.builder.graph, exit_id, lid)) for lid in group
            }
            common = set.intersection(*reached.values())
            if len(common) == 1 and all(len(r) == 1 for r in reached.values()):
                (entry_id,) = common
                port = graph.ports.get(entry_id)
                if port is None or not port.is_entry:
                    return None
                exits = [_exits_reached(graph, entry_id, lid) for lid in group]
                if any(len(x) != 1 for x in exits) or len(set.union(*exits)) != 1:
                    return None
                (exit_id,) = exits[0]
                continue
            reaches = {lid: self._downstream(exit_id, lid) for lid in group}
            sides: dict[str, list[float]] = {}
            nearest: dict[str, _Reach] = {}
            for lid, found in reaches.items():
                if found is None:
                    return None
                sides[lid] = [r.lateral for r in found]
                nearest[lid] = min(found, key=lambda r: abs(r.lateral))
            if any(len(v) > 1 for v in sides.values()) and self._near_fork(
                exit_id, group
            ):
                ordered = sorted(group)
                for i, a in enumerate(ordered):
                    for b in ordered[i + 1 :]:
                        if not (
                            max(sides[a]) <= min(sides[b]) + SAME_Y_TOLERANCE
                            or max(sides[b]) <= min(sides[a]) + SAME_Y_TOLERANCE
                        ):
                            return None
            return nearest
        return None

    def perpendicular_seams(self) -> dict[str, dict[str, int]]:
        """Per perpendicular port every line of which crosses a straight seam
        to a facing flow-side port centred on it, each line's offset that
        keeps it straight (see the module docstring)."""
        graph = self.graph
        out: dict[str, dict[str, int]] = {}
        for port_id in sorted(graph.ports):
            lines = graph.station_lines(port_id)
            if not self.perpendicular(port_id) or any(
                (port_id, lid) not in self.lanes for lid in lines
            ):
                continue
            straight: dict[str, int] = {}
            clash = False
            for lid in lines:
                found = {
                    k
                    for flow_end in self._facing_ends(port_id, lid)
                    if (k := self._seam_offset(port_id, flow_end, lid)) is not None
                }
                if len(found) == 1:
                    straight[lid] = found.pop()
                clash |= len(found) > 1
            if (
                not clash
                and len(straight) == len(lines)
                and len(set(straight.values())) == len(lines)
            ):
                out[port_id] = straight
        return out

    def _facing_ends(self, port_id: str, lid: str) -> list[str]:
        """The flow-side ports facing perpendicular *port_id* across a seam on
        *lid*, travelling its way."""
        graph = self.graph
        port = graph.ports[port_id]
        if port.is_entry:
            ends = [x for x, _via in self.builder.upstream_sources(port_id, lid)]
        else:
            ends = sorted(_consumers(self.builder.graph, port_id, lid))
        travel = port_travel(port)
        return [
            end
            for end in ends
            if end in graph.ports
            and graph.ports[end].is_entry != port.is_entry
            and not self.perpendicular(end)
            and port_travel(graph.ports[end]) is travel
        ]

    def _seam_offset(self, port_id: str, flow_end: str, lid: str) -> int | None:
        """*lid*'s offset from *port_id* on *flow_end*'s lane, when the two
        face each other on one lane coordinate past no section box."""
        graph = self.graph
        frame = self.frames(graph.stations[flow_end].section_id or "")
        end_at = frame.secondary.get(graph.stations[flow_end])
        port_at = frame.secondary.get(graph.stations[port_id])
        lane = self.lanes.get((flow_end, lid))
        if (
            lane is None
            or abs(end_at - port_at) > SAME_COORD_TOLERANCE
            or _boxes_across(graph, port_id, flow_end, end_at, frame.secondary.name)
        ):
            return None
        drawn = end_at + frame.secondary_sign * lane * self.step
        travel = port_travel(graph.ports[port_id])
        return _on_grid(right_normal_axis_sign(travel) * (drawn - port_at) / self.step)

    # ---- one section

    def section(self, section_id: str) -> bool:
        """Decide *section_id*'s lanes; ``False`` when reached round a cycle."""
        if section_id in self.done:
            return True
        if section_id in self.busy:
            return False
        self.busy.add(section_id)
        graph = self.graph
        if graph.is_rail_section(section_id):
            self._rail_section(section_id)
            self.busy.discard(section_id)
            self.done.add(section_id)
            return True
        entry_orders: dict[str, list[str]] = {}
        for port_id in graph.sections[section_id].entry_ports:
            if port_id not in graph.ports:
                continue
            held = self.builder.order_of(port_id)
            if held is not None and held.lines is not None and len(held.lines) >= 2:
                lines = list(held.lines)
                entry_orders[port_id] = (
                    lines if self.senses[port_id] > 0 else lines[::-1]
                )
        sec = self._runs(section_id)
        section_lines = sorted(
            {lid for n in sec.nodes for lid in graph.station_lines(n)}
        )
        order = self._merge(section_lines, list(entry_orders.values()), section_id)
        entered = {
            lid
            for port_id in graph.sections[section_id].entry_ports
            if port_id in graph.ports
            for lid in graph.station_lines(port_id)
        }
        born = {lid for lid in section_lines if lid not in entered}
        born_chains: list[list[str]] = []
        if born:
            order = self._born_order(sec, order, born)
            born_chains = self._peel_chains(section_id, born)
            peeled = {lid for chain in born_chains for lid in chain}
            born_chains += [
                chain
                for chain in self._forward_chains(section_id, born, order)
                if not set(chain) & peeled
            ]
        for chain in born_chains:
            order = _apply_chain(order, chain)
        conflict = partial(
            self._conflict,
            spans=self._spans(section_id, sec.nodes, section_lines),
            section_id=section_id,
            nodes=sec.nodes,
        )
        slots: dict[str, int] = {}
        for i, lid in enumerate(order):
            slots[lid] = 1 + max(
                (slots[m] for m in order[:i] if conflict(lid, m)), default=-1
            )
        carried = self._carried_orders(section_id)
        for run in self._run_order(sec):
            self._place_run(
                sec, run, entry_orders, order, slots, carried, born, born_chains
            )
        self._check_rider_steps(sec)
        self.busy.discard(section_id)
        self.done.add(section_id)
        return True

    def _rail_section(self, section_id: str) -> None:
        """A rail section's lanes are its rails, read from the rail owner's
        assignment: a station's line takes its rail's index, top rail first,
        and a port's bundle takes its lines in rail order.  Every line in a
        rail section has a rail, so a line without one is a broken lay."""
        graph = self.graph
        rails = graph._rail_y[section_id]
        rank = {
            lid: i
            for i, lid in enumerate(sorted(rails, key=lambda lid: (rails[lid], lid)))
        }
        for node, st in graph.stations.items():
            if st.section_id != section_id:
                continue
            lines = sorted(graph.station_lines(node), key=rank.__getitem__)
            for k, lid in enumerate(lines):
                self.lanes[(node, lid)] = k if node in graph.ports else rank[lid]

    def _runs(self, section_id: str) -> _Section:
        graph = self.graph
        nodes = [n for n, st in graph.stations.items() if st.section_id == section_id]
        node_set = set(nodes)
        ins: dict[tuple[str, str], list[str]] = {}
        outs: dict[tuple[str, str], list[str]] = {}
        for e in graph.edges:
            if e.source in node_set and e.target in node_set:
                outs.setdefault((e.source, e.line_id), []).append(e.target)
                ins.setdefault((e.target, e.line_id), []).append(e.source)
        runs, run_of, level_run_of, later_parts = level_runs(
            nodes,
            graph.edges,
            partial(self.lateral, section_id=section_id),
            SAME_Y_TOLERANCE,
        )
        riders = self._loop_riders(
            section_id, node_set, ins, runs, run_of, level_run_of
        )
        return _Section(
            section_id,
            nodes,
            ins,
            outs,
            runs,
            run_of,
            level_run_of,
            later_parts,
            riders,
        )

    def _loop_riders(
        self,
        section_id: str,
        node_set: set[str],
        ins: Mapping[tuple[str, str], list[str]],
        runs: dict[str, list[str]],
        run_of: dict[str, str],
        level_run_of: Mapping[str, str],
    ) -> dict[str, list[_Rider]]:
        """Move each loop rider off its own run onto its sources' run, and
        return the riders each run seats."""
        graph = self.graph
        exits = {
            (node, lid): self._loop_only_exit(section_id, node, lid)
            for node in sorted(node_set)
            if is_bypass_v(node)
            for lid in graph.station_lines(node)
        }
        borne = {node for node, _ in exits} | {
            port_id for port_id in exits.values() if port_id is not None
        }
        legs = {key for key, members in runs.items() if set(members) <= borne}
        straights = {level_run_of[n] for n in node_set if n not in borne}
        keys_of: dict[str, list[_Rider]] = {}
        for node, lid in exits:
            if run_of[node] in legs:
                sources = self._loop_sources(section_id, node, lid, ins, run_of, legs)
                keys_of.setdefault(node, []).append(_Rider(node, lid, sources))
        riders: dict[str, list[_Rider]] = {}
        moved: dict[str, str] = {}
        for node, keys in sorted(keys_of.items()):
            source_runs = sorted({run_of[s] for key in keys for s in key.sources})
            if len(source_runs) != 1:
                if level_run_of[node] in straights:
                    continue
                for key in keys:
                    if len({run_of[s] for s in key.sources}) != 1:
                        raise RuntimeError(
                            f"bypass helper {node!r} of {section_id!r} takes "
                            f"{key.line!r} from {list(key.sources)}, not from one run"
                        )
                raise RuntimeError(
                    f"loop rider {node!r} of {section_id!r} carries loops "
                    f"from runs {source_runs}"
                )
            seated = riders.setdefault(source_runs[0], [])
            for key in keys:
                seated.append(key)
                moved[node] = source_runs[0]
                port_id = exits[(node, key.line)]
                if port_id is not None:
                    seated.append(_Rider(port_id, key.line, key.sources))
                    moved[port_id] = source_runs[0]
        for node, source_run in moved.items():
            own = runs[run_of[node]]
            own.remove(node)
            if not own:
                del runs[run_of[node]]
            run_of[node] = source_run
        return riders

    def _loop_sources(
        self,
        section_id: str,
        node: str,
        lid: str,
        ins: Mapping[tuple[str, str], list[str]],
        run_of: Mapping[str, str],
        legs: set[str],
    ) -> tuple[str, ...]:
        """The module docstring's loop sources of leg helper *node* on
        *lid*."""
        graph = self.graph
        found: set[str] = set()
        seen = {node}
        stack = [node]
        while stack:
            at = stack.pop()
            lateral = self.lateral(at, section_id)
            for m in (
                *(e.source for e in graph.edges_to(at) if e.line_id == lid),
                *(e.target for e in graph.edges_from(at) if e.line_id == lid),
            ):
                if (
                    m in seen
                    or m not in run_of
                    or m in graph.ports
                    and self.perpendicular(m)
                    or abs(self.lateral(m, section_id) - lateral) > SAME_Y_TOLERANCE
                ):
                    continue
                seen.add(m)
                if run_of[m] in legs:
                    stack.append(m)
                else:
                    found.add(m)
        if found:
            return tuple(sorted(found))
        seen = set()
        stack = [node]
        while stack:
            at = stack.pop()
            if not is_bypass_v(at) or run_of[at] not in legs:
                found.add(at)
            elif at not in seen:
                seen.add(at)
                stack.extend(ins.get((at, lid), []))
        return tuple(sorted(found))

    def _loop_only_exit(self, section_id: str, node: str, lid: str) -> str | None:
        """The flow-side exit port of *section_id* carrying *lid* alone that
        *node* alone feeds, if any."""
        graph = self.graph
        for edge in graph.edges_from(node):
            port = graph.ports.get(edge.target)
            if (
                edge.line_id == lid
                and port is not None
                and not port.is_entry
                and port.section_id == section_id
                and graph.station_lines(edge.target) == [lid]
                and all(e.source == node for e in graph.edges_to(edge.target))
                and not self.perpendicular(edge.target)
            ):
                return edge.target
        return None

    def _run_order(self, sec: _Section) -> list[str]:
        first = {
            r: (min(self.along(n, sec.id) for n in members), r)
            for r, members in sec.runs.items()
        }
        preds: dict[str, set[str]] = {r: set() for r in sec.runs}
        for (src, _lid), targets in sec.outs.items():
            for t in targets:
                if sec.run_of[src] != sec.run_of[t]:
                    preds[sec.run_of[t]].add(sec.run_of[src])
        order: list[str] = []
        placed: set[str] = set()
        while len(order) < len(sec.runs):
            waiting = [r for r in sec.runs if r not in placed]
            ready = [r for r in waiting if preds[r] <= placed]
            run = min(ready or waiting, key=first.__getitem__)
            order.append(run)
            placed.add(run)
        return order

    def _carried_orders(self, section_id: str) -> dict[str, list[list[str]]]:
        """Per exit, the orders it carries: on two or more lines it shares
        with an upstream exit it descends from, where both reach one entry."""
        graph = self.graph
        out: dict[str, list[list[str]]] = {}
        for exit_id in graph.sections[section_id].exit_ports:
            if exit_id not in graph.ports:
                continue
            reached = _entries_reached(graph, exit_id)
            sharings = []
            for entry_id, lines in sorted(reached.items()):
                shared_with: dict[str, set[str]] = {}
                for lid in lines:
                    for node, _via in self.builder.upstream_sources(entry_id, lid):
                        if (
                            node != exit_id
                            and node in graph.ports
                            and exit_id in self._descendants(node)
                        ):
                            shared_with.setdefault(node, set()).add(lid)
                sharings.append(shared_with)
            sharings.append(self._trunk_mates(exit_id))
            for shared_with in sharings:
                for upstream, shared in sorted(shared_with.items()):
                    held = self.builder.order_of(upstream) if len(shared) >= 2 else None
                    if held is not None and held.lines is not None:
                        out.setdefault(exit_id, []).append(
                            [lid for lid in held.lines if lid in shared]
                        )
        return out

    def _trunk_mates(self, exit_id: str) -> dict[str, set[str]]:
        """Each upstream exit whose U-turn into an entry of *exit_id*'s
        section runs back through the gap *exit_id*'s lines also run back
        through, with the lines both carry there.

        The U-turn runs back from a source ahead of the exit through the gap
        between the source and the section, or round the side it turns to
        where the source lies level with the section; *exit_id*'s lines head
        for the band past that same gap, at or behind the exit.  Both run
        against the section's travel along that one gap, over the stretch
        behind the exit: one trunk, one order.
        """
        graph, builder = self.graph, self.builder
        here = builder.cell_centre(exit_id)
        travel = self.travels[exit_id]
        extent = builder.section_extent(exit_id, travel)
        if here is None or extent is None or self.perpendicular(exit_id):
            return {}
        section = graph.sections[graph.ports[exit_id].section_id]
        low, high = extent
        sides: dict[str, tuple[int, bool]] = {}
        for lid in graph.station_lines(exit_id):
            consumers = _consumers(builder.graph, exit_id, lid)
            reaches = self._downstream(exit_id, lid)
            if (
                not consumers
                or reaches is None
                or len(reaches) != len(consumers)
                or any(r.ahead is None or r.ahead > SAME_Y_TOLERANCE for r in reaches)
            ):
                continue
            found = {_sign(r.lateral) for r in reaches}
            extents = [
                e
                for node in consumers
                if (e := builder.section_extent(node, travel)) is not None
            ]
            gaps = {e[0] == high for e in extents}
            if (
                len(found) == 1
                and len(extents) == len(consumers)
                and all(e[0] == high or e[1] == low for e in extents)
                and len(gaps) == 1
            ):
                sides[lid] = (found.pop(), gaps.pop())
        out: dict[str, set[str]] = {}
        for entry_id in sorted(section.entry_ports):
            if (
                entry_id not in graph.ports
                or self.perpendicular(entry_id)
                or _dot(self.travels[entry_id], travel) < 0.5
            ):
                continue
            for lid in graph.station_lines(entry_id):
                if lid not in sides:
                    continue
                for node, _via in builder.upstream_sources(entry_id, lid):
                    if (
                        node not in graph.ports
                        or exit_id not in self._descendants(node)
                        or (cell := builder.cell_centre(node)) is None
                        or _ahead(cell, here, travel) <= SAME_Y_TOLERANCE
                    ):
                        continue
                    approach = builder.approach(entry_id, node)
                    if approach.kind is not ApproachKind.U_TURN:
                        continue
                    side, beyond_high = sides[lid]
                    up = builder.section_extent(node, travel)
                    if up is None:
                        continue
                    if up[0] >= high:
                        same_gap = beyond_high
                    elif up[1] <= low:
                        same_gap = not beyond_high
                    else:
                        same_gap = approach.side == side
                    if same_gap:
                        out.setdefault(node, set()).add(lid)
        return out

    def _descendants(self, node: str) -> set[str]:
        if node not in self.descendants:
            seen: set[str] = set()
            stack = [node]
            while stack:
                for e in self.graph.edges_from(stack.pop()):
                    if e.target not in seen:
                        seen.add(e.target)
                        stack.append(e.target)
            self.descendants[node] = seen
        return self.descendants[node]

    def _merge(
        self, lines: Sequence[str], chains: Sequence[Sequence[str]], section_id: str
    ) -> list[str]:
        """Merge *chains* into one order, priority deciding between free lines."""
        priority = self.builder.priority
        succ: dict[str, set[str]] = {lid: set() for lid in lines}
        indeg = dict.fromkeys(lines, 0)
        for chain in chains:
            kept = [lid for lid in chain if lid in succ]
            for a, b in zip(kept, kept[1:]):
                if b not in succ[a]:
                    succ[a].add(b)
                    indeg[b] += 1
        return self._kahn(
            lines,
            succ,
            indeg,
            lambda lid: (priority.get(lid, 0), lid),
            section_id,
            None,
        )

    def _kahn(
        self,
        lines: Sequence[str],
        succ: Mapping[str, set[str]],
        indeg: dict[str, int],
        key: Callable[[str], tuple[int, str]],
        section_id: str,
        run: str | None,
    ) -> list[str]:
        heap = [key(lid) for lid in lines if indeg[lid] == 0]
        heapify(heap)
        out: list[str] = []
        left = set(lines)
        while left:
            if not heap:
                stuck = min(left, key=key)
                self.forced.append(ForcedCrossing(section_id, run, tuple(sorted(left))))
                heap = [key(stuck)]
            _, lid = heappop(heap)
            if lid not in left:
                continue
            left.discard(lid)
            out.append(lid)
            for m in succ[lid]:
                indeg[m] -= 1
                if indeg[m] == 0 and m in left:
                    heappush(heap, key(m))
        return out

    # ---- one run

    def _place_run(
        self,
        sec: _Section,
        key: str,
        entry_orders: Mapping[str, list[str]],
        section_order: Sequence[str],
        slots: Mapping[str, int],
        carried: Mapping[str, list[list[str]]],
        born: set[str],
        born_chains: Sequence[Sequence[str]],
    ) -> None:
        graph = self.graph
        members = sec.runs[key]
        member_set = set(members)
        run = _Run(
            sec,
            key,
            members,
            member_set,
            sorted({lid for n in members for lid in graph.station_lines(n)}),
            self.lateral(members[0], sec.id),
            sec.level_run_of[members[0]],
            self._passing(sec.id, member_set),
        )
        riding = {lid for n in members for lid in entry_orders.get(n, ())}
        arrival: dict[str, float] = {}
        neighbour: dict[str, int] = {}
        nest: dict[str, float] = {}
        joins: dict[str, str] = {}
        for lid in run.present:
            if lid in riding:
                arrival[lid] = 0.0
                continue
            found = self._arrival(run, lid)
            arrival[lid] = found.key
            if found.neighbour is not None:
                neighbour[lid] = found.neighbour
            if found.nest is not None:
                nest[lid] = found.nest
            if found.joins is not None:
                joins[lid] = found.joins

        def rank(lid: str) -> tuple[float, int, int, str]:
            return (arrival[lid], neighbour.get(lid, -1), slots[lid], lid)

        order = sorted(run.present, key=rank)
        if nest:
            order = _nest_by_source(order, arrival, nest, rank)
        if born & set(run.present):
            order = self._born_order(sec, order, born & set(run.present))
        for chain in born_chains:
            order = _apply_chain(order, chain)
        chains = self._bundles_into(run) if key in sec.later_parts else []
        mates = self._bundle_mates(run, chains) if chains else []
        if chains:
            order = self._keep_bundles(run, order, mates)
        order = self._loop_led_order(sec, members, order, entry_orders)
        for exit_id in [n for n in members if n in carried]:
            for chain in carried[exit_id]:
                seq = [
                    lid
                    for lid in (chain if self.senses[exit_id] > 0 else chain[::-1])
                    if lid in order
                ]
                for i, lid in zip(sorted(order.index(lid) for lid in seq), seq):
                    order[i] = lid
        fixed: dict[str, int] = {}
        for n in members:
            for lid in graph.station_lines(n):
                slot = self.fan_slots.get((n, lid))
                if slot is None:
                    continue
                if fixed.setdefault(lid, slot) != slot:
                    raise RuntimeError(
                        f"fan carriers on run {key!r} of {sec.id!r} give "
                        f"{lid!r} slots {fixed[lid]} and {slot}; a run holds "
                        "one lane per line"
                    )
        pins = self._part_pins(run, fixed)
        for lid, lane in pins.items():
            fixed.setdefault(lid, lane)
        conflict = partial(
            self._conflict,
            spans=self._spans(sec.id, members, run.present),
            section_id=sec.id,
            nodes=members,
        )
        for n in members:
            for lid, lane in self.seam_lanes.get(n, {}).items():
                if fixed.get(lid, lane) == lane and not any(
                    k == lane and m != lid and conflict(lid, m)
                    for m, k in fixed.items()
                ):
                    fixed[lid] = pins[lid] = lane
                else:
                    self.seam_sources.pop((n, lid), None)
        fan_seamed = self._fan_seam_pins(members, fixed)
        for lid, lane in fan_seamed.items():
            fixed[lid] = pins[lid] = lane
        if pins and chains:
            lanes = self._fill_bundled(
                run, order, section_order, fixed, pins, mates, conflict
            )
        else:
            lanes = self._fill(
                run, order, slots, fixed, bool(pins), arrival, conflict, riding, joins
            )
        lanes, ends = self._close_up(
            members, lanes, self._end_pinned_lanes(run, lanes, fixed), fixed
        )

        def lane_at(n: str, lid: str) -> int:
            return ends.get((n, lid), lanes[lid])

        for n in members:
            if n in self.seam_lanes:
                self.seam_lanes[n] = {
                    lid: lane_at(n, lid) for lid in self.seam_lanes[n]
                }
            for lid in graph.station_lines(n):
                self.lanes[(n, lid)] = lane_at(n, lid)
                if lid in fan_seamed:
                    self.fan_seams[(n, lid)] = lane_at(n, lid)
        self._seat_riders(sec, key, lane_at)

    def _loop_led_order(
        self,
        sec: _Section,
        members: Sequence[str],
        order: list[str],
        entry_orders: Mapping[str, list[str]],
    ) -> list[str]:
        """*order* with the module docstring's perpendicular-exit merge
        applied."""
        graph = self.graph
        chains: list[list[str]] = []
        led: list[str] = []
        for n, chain in self._loop_led_chains(sec, members):
            if chain not in chains:
                chains.append(chain)
            if n not in led:
                led.append(n)
        for n in led:
            for port_id, held in sorted(entry_orders.items()):
                fed = {e.line_id for e in graph.edges_from(port_id) if e.target == n}
                chain = [lid for lid in held if lid in fed]
                if len(chain) >= 2 and chain not in chains:
                    chains.append(chain)
        if not chains:
            return order
        merged = _merge_chains(order, chains)
        if merged is None:
            raise RuntimeError(
                f"run of {led[0]!r} in {sec.id!r} takes orders {chains} from its "
                "entries and the loops beside it into a perpendicular exit, "
                "which cycle"
            )
        return merged

    def _loop_led_chains(
        self, sec: _Section, members: Sequence[str]
    ) -> list[tuple[str, list[str]]]:
        """Per non-helper member feeding a perpendicular exit beside a loop
        riding another run, the two or more lines they share in the loop's
        lane order."""
        graph = self.graph
        riding = {rider.node for riders in sec.riders.values() for rider in riders}
        chains: list[tuple[str, list[str]]] = []
        for n in members:
            if is_bypass_v(n):
                continue
            into: dict[str, set[str]] = {}
            for e in graph.edges_from(n):
                port = graph.ports.get(e.target)
                if (
                    port is not None
                    and not port.is_entry
                    and port.section_id == sec.id
                    and self.perpendicular(e.target)
                ):
                    into.setdefault(e.target, set()).add(e.line_id)
            for port_id, lines in sorted(into.items()):
                feeds: dict[str, set[str]] = {}
                for e in graph.edges_to(port_id):
                    feeds.setdefault(e.source, set()).add(e.line_id)
                for loop in sorted(riding & (feeds.keys() - {n})):
                    shared = sorted(lines & feeds[loop])
                    if len(shared) < 2 or sec.run_of[loop] == sec.run_of[n]:
                        continue
                    if any((loop, lid) not in self.lanes for lid in shared):
                        raise RuntimeError(
                            f"loop {loop!r} into {port_id!r} is undecided when "
                            f"the run of {n!r} orders {shared}"
                        )
                    chains.append(
                        (n, sorted(shared, key=lambda lid: self.lanes[(loop, lid)]))
                    )
        return chains

    def _seat_riders(
        self, sec: _Section, key: str, lane_at: Callable[[str, str], int]
    ) -> None:
        """Seat run *key*'s loop riders on their sources' lanes there."""
        graph = self.graph
        for node, lid, sources in sec.riders.get(key, ()):
            held = sorted({lane_at(source, lid) for source in sources})
            if len(held) != 1:
                raise RuntimeError(
                    f"loop rider {node!r} of {sec.id!r} takes {lid!r} from "
                    f"{list(sources)} on lanes {held}"
                )
            lane = held[0]
            taken = [
                m
                for m in graph.station_lines(node)
                if m != lid and self.lanes.get((node, m)) == lane
            ]
            if taken:
                raise RuntimeError(
                    f"loop rider {node!r} of {sec.id!r} rides {lid!r} on "
                    f"lane {lane} of {sources[0]!r}, which {taken[0]!r} holds there"
                )
            self.lanes[(node, lid)] = lane

    def _check_rider_steps(self, sec: _Section) -> None:
        """Raise where a loop rider's line steps lanes along a level edge."""
        graph = self.graph
        for riders in sec.riders.values():
            for node, lid, _sources in riders:
                lane = self.lanes[(node, lid)]
                at = self.lateral(node, sec.id)
                for m in (
                    *sec.ins.get((node, lid), ()),
                    *sec.outs.get((node, lid), ()),
                ):
                    if (
                        m in graph.ports
                        and self.perpendicular(m)
                        or abs(self.lateral(m, sec.id) - at) > SAME_Y_TOLERANCE
                    ):
                        continue
                    if self.lanes[(m, lid)] != lane:
                        raise RuntimeError(
                            f"loop rider {node!r} of {sec.id!r} rides {lid!r} "
                            f"on lane {lane} level into {m!r}, which steps it to "
                            f"lane {self.lanes[(m, lid)]}"
                        )

    def _close_up(
        self,
        members: Sequence[str],
        lanes: Mapping[str, int],
        ends: dict[tuple[str, str], int],
        fixed: Mapping[str, int],
    ) -> tuple[dict[str, int], dict[tuple[str, str], int]]:
        """*lanes* and *ends* with the lanes between the run's outermost
        closed up about its lowest pinned lane (else its lowest), where that
        moves no lane *fixed* or *ends* holds."""
        graph = self.graph

        def lane_at(n: str, lid: str) -> int:
            return ends.get((n, lid), lanes[lid])

        stops = (
            [
                lane_at(n, lid)
                for n in members
                if n not in graph.ports
                for lid in graph.station_lines(n)
            ]
            or [*lanes.values()]
            or [0]
        )
        lo, hi = min(stops), max(stops)
        held = sorted(
            {
                v
                for n in members
                for lid in graph.station_lines(n)
                if lo <= (v := lane_at(n, lid)) <= hi
            }
        )

        def close(v: int) -> int:
            return (
                bisect_left(held, v)
                if lo <= v <= hi
                else v - lo
                if v < lo
                else v - hi + len(held) - 1
            )

        pinned = [*(lanes[lid] for lid in fixed), *ends.values()]
        anchor = min(pinned, default=lo)

        def pack(v: int) -> int:
            return anchor - close(anchor) + close(v)

        if not all(pack(v) == v for v in pinned):
            return dict(lanes), ends
        return (
            {lid: pack(v) for lid, v in lanes.items()},
            {key: pack(v) for key, v in ends.items()},
        )

    def _end_pinned_lanes(
        self, run: _Run, lanes: Mapping[str, int], fixed: Mapping[str, int]
    ) -> dict[tuple[str, str], int]:
        """Each ``(node, line)`` of *run* a lane-end pin seats, with its lane.

        A line its section pins to an end of the lane order
        (``Section.lane_ends``) and no fixed lane holds is pinned on each piece
        of it the run carries (nodes its edges join along the run) that it
        reaches wholly from the contenders that set the pin
        (``Section.lane_end_seeds``).  Pieces sharing a node form a cluster:
        its pinned lines step past the lowest (a negative pin) or highest lane
        the cluster's other lines hold, the furthest-out pin outermost and lines
        pinned as far keeping the order of the lanes they were filled on.  A
        cluster with no other lines takes lanes from 0 in that same order.
        """
        graph = self.graph
        section = graph.sections[run.sec.id]
        ends = {
            lid: pin
            for lid, pin in section.lane_ends.items()
            if lid in lanes and lid not in fixed
        }
        pieces: list[tuple[str, frozenset[str]]] = []
        for lid in sorted(ends):
            reach = graph.line_reach(lid, section.lane_end_seeds.get(lid, ()))
            for piece in self._line_pieces(run, lid):
                if piece <= reach:
                    pieces.append((lid, piece))
        clusters: list[list[tuple[str, frozenset[str]]]] = []
        for item in pieces:
            joined = [c for c in clusters if any(item[1] & other for _l, other in c)]
            merged = [item, *(x for c in joined for x in c)]
            clusters = [c for c in clusters if c not in joined] + [merged]
        out: dict[tuple[str, str], int] = {}
        for cluster in clusters:
            nodes = frozenset().union(*(piece for _lid, piece in cluster))
            pinned = {lid for lid, _piece in cluster}
            others = [
                lanes[m]
                for n in nodes
                for m in graph.station_lines(n)
                if m not in pinned
            ]
            if others:
                edges = ((-1, min(others)), (1, max(others)))
            else:
                below = sum(1 for lid in pinned if ends[lid] < 0)
                edges = ((-1, below), (1, below - 1))
            for toward, edge in edges:
                stack = sorted(
                    (lid for lid in pinned if ends[lid] * toward > 0),
                    key=lambda lid: (abs(ends[lid]), toward * lanes[lid], lid),
                )
                for k, lid in enumerate(stack, start=1):
                    for piece_lid, piece in cluster:
                        if piece_lid == lid:
                            for n in piece:
                                out[(n, lid)] = edge + toward * k
        return out

    def _line_pieces(self, run: _Run, lid: str) -> list[frozenset[str]]:
        """The node sets *run* carries *lid* through, joined by its edges
        along the run."""
        graph = self.graph
        nodes = sorted(n for n in run.members if lid in graph.station_lines(n))
        parent = {n: n for n in nodes}

        def find(x: str) -> str:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for n in nodes:
            for target in run.sec.outs.get((n, lid), ()):
                if target in parent:
                    parent[find(target)] = find(n)
        pieces: dict[str, set[str]] = {}
        for n in nodes:
            pieces.setdefault(find(n), set()).add(n)
        return [frozenset(piece) for piece in pieces.values()]

    def _fan_seam_pins(
        self, members: Sequence[str], fixed: Mapping[str, int]
    ) -> dict[str, int]:
        """Each line *fixed* lacks that a fan seam fixes on the run of
        *members*, with its lane."""
        found: dict[str, set[int]] = {}
        for n in members:
            for lid in self.graph.station_lines(n):
                if lid not in fixed:
                    found.setdefault(lid, set()).update(self._fan_seam_lanes(n, lid))
        held = set(fixed.values())
        out: dict[str, int] = {}
        for lid, lanes in sorted(found.items()):
            if len(lanes) == 1 and (lane := min(lanes)) not in held:
                out[lid] = lane
                held.add(lane)
        return out

    def _passing(
        self, section_id: str, members: set[str]
    ) -> list[tuple[str, float, float, str, str]]:
        graph = self.graph
        out = []
        for e in graph.edges:
            source = graph.ports.get(e.source)
            if (
                source is None
                or not source.is_entry
                or e.source not in members
                or e.target not in members
            ):
                continue
            lo, hi = sorted(
                (self.along(e.source, section_id), self.along(e.target, section_id))
            )
            out.append((e.line_id, lo, hi, e.source, e.target))
        return out

    def _bundle_mates(
        self, run: _Run, chains: Sequence[Sequence[str]]
    ) -> list[tuple[str, str]]:
        """Every ``(a, b)`` a bundle entering *run* carries *a* before *b*,
        except a pair a bundle from an earlier part of the run's level run
        carries the other way: the other bundle crosses them there."""
        earlier = self._bundles_into(run, earlier_only=True)
        held: dict[str, set[str]] = {lid: set() for lid in run.present}
        for kept in earlier:
            for a, b in zip(kept, kept[1:]):
                held[a].add(b)
        mates: list[tuple[str, str]] = []
        for chain in chains:
            for i, a in enumerate(chain):
                for b in chain[i + 1 :]:
                    if chain in earlier or not _reaches(held, b, a):
                        mates.append((a, b))
                        continue
                    crossing = ForcedCrossing(
                        run.sec.id, run.key, tuple(sorted((a, b)))
                    )
                    if crossing not in self.forced:
                        self.forced.append(crossing)
        return mates

    def _keep_bundles(
        self, run: _Run, order: Sequence[str], mates: Sequence[tuple[str, str]]
    ) -> list[str]:
        """*order* with every bundle-mate pair in its bundle's order."""
        position = {lid: i for i, lid in enumerate(order)}
        succ: dict[str, set[str]] = {lid: set() for lid in run.present}
        indeg = dict.fromkeys(run.present, 0)
        for a, b in mates:
            if b not in succ[a]:
                succ[a].add(b)
                indeg[b] += 1
        return self._kahn(
            run.present,
            succ,
            indeg,
            lambda lid: (position[lid], lid),
            run.sec.id,
            run.key,
        )

    def _arrival(self, run: _Run, lid: str) -> _Arrival:
        """*lid*'s arrival key, neighbour lane, nest key and joining station on
        *run*.  A line fed from several sources arrives from the one running
        level into the run's port along its travel, whose lane cannot step on
        that straight; else from the one bringing the most of the run's other
        lines with it, the nearest among those: a lone feeder that turns in
        joins its line's lane in the bundle rather than ordering the bundle."""
        graph, sec, sid = self.graph, run.sec, run.sec.id
        carriers = sorted(
            (n for n in run.members if lid in graph.station_lines(n)),
            key=lambda n: (self.along(n, sid), n),
        )
        carriers = _travel_order(lid, carriers, sec.ins)

        def on_level(node: str) -> bool:
            return (
                sec.level_run_of.get(node) == run.level_run
                and abs(self.lateral(node, sid) - run.lateral) <= SAME_Y_TOLERANCE
            )

        feeders = sec.ins.get((carriers[0], lid), [])
        near = [
            (0, s)
            for s in feeders
            if s not in run.member_set and not on_level(_edge_source(sec, s, lid))
        ]
        if not near and not any(
            s in run.member_set or on_level(_edge_source(sec, s, lid)) for s in feeders
        ):
            near = [
                (1, t)
                for t in sec.outs.get((carriers[-1], lid), [])
                if t not in run.member_set and not on_level(t)
            ]
        if not near:
            return _Arrival(0.0, None, None, None)
        rank = min(p for p, _ in near)
        port = graph.ports.get(carriers[0] if rank == 0 else carriers[-1])

        def level(s: str) -> bool:
            if port is None:
                return False
            vx, vy = direction_vector(port_travel(port))
            at, here = graph.stations[s], graph.stations[port.id]
            return abs((at.y - here.y) * vx - (at.x - here.x) * vy) <= SAME_Y_TOLERANCE

        def shared(s: str) -> int:
            ends = sec.outs if rank == 0 else sec.ins
            return sum(
                1
                for m in run.present
                if m != lid and any(n in run.member_set for n in ends.get((s, m), ()))
            )

        source = min(
            (s for p, s in near if p == rank),
            key=lambda s: (
                not level(s),
                -shared(s),
                round(abs(self.lateral(s, sid) - run.lateral), 1),
                s,
            ),
        )
        sign = self.frames(sid).secondary_sign
        side = round(sign * (self.lateral(source, sid) - run.lateral), 1)
        neighbour = self.lanes.get((source, lid), 0)
        port = graph.ports.get(source)
        if (
            rank == 0
            and port is not None
            and port.is_entry
            and port.section_id == sid
            and port.side in perpendicular_port_sides(graph.sections[sid].direction)
            and self.along(source, sid)
            < self.along(carriers[0], sid) - SAME_Y_TOLERANCE
        ):
            bypass = (
                self._bypass_side(run, lid, carriers, on_level)
                if section_lanes_follow_line_priority(graph, graph.sections[sid])
                else None
            )
            if bypass is not None:
                return _Arrival(
                    bypass + (_OUTSIDE if bypass > 0 else -_OUTSIDE),
                    neighbour,
                    None,
                    None,
                )
            return _Arrival(side * _TURNED_IN, neighbour, None, None)
        nest = None
        if abs(side) > _SIDED and rank == 0:
            origin = _edge_source(sec, source, lid)
            nest = round((1 if side > 0 else -1) * self.along(origin, sid), 1)
        last = carriers[-1]
        leaving = sec.outs.get((last, lid), [])
        gone = [
            t
            for t in leaving
            if t not in run.member_set
            and abs(self.lateral(t, sid) - run.lateral) > SAME_Y_TOLERANCE
        ]
        carries_on = any(
            m != lid
            and m in graph.station_lines(last)
            and any(
                self.along(n, sid) > self.along(last, sid) + SAME_Y_TOLERANCE
                and m in graph.station_lines(n)
                for n in run.members
            )
            for m in run.present
        )
        if gone and carries_on and not any(t in run.member_set for t in leaving):
            target = min(
                gone, key=lambda t: (abs(self.lateral(t, sid) - run.lateral), t)
            )
            parting = round(sign * (self.lateral(target, sid) - run.lateral), 1)
            if (
                abs(parting) > _SIDED
                and abs(side) > _SIDED
                and (parting > 0) != (side > 0)
            ):
                return _Arrival(
                    parting + (_OUTSIDE if parting > 0 else -_OUTSIDE),
                    neighbour,
                    None,
                    None,
                )
        return _Arrival(side, neighbour, nest, carriers[0] if rank == 0 else None)

    def _bypass_side(
        self,
        run: _Run,
        lid: str,
        carriers: Sequence[str],
        on_level: Callable[[str], bool],
    ) -> float | None:
        """The lane-frame lateral of the first node off the run on which *lid*
        leaves one of its carriers and rides back onto the run's level run
        downstream, where another of the run's lines carries on past that
        carrier; ``None`` for no such bypass."""
        sec, sid = run.sec, run.sec.id
        sign = self.frames(sid).secondary_sign
        for c in carriers:
            staying = any(
                m != lid
                and any(
                    t in run.member_set or on_level(t) for t in sec.outs.get((c, m), ())
                )
                for m in run.present
            )
            if not staying:
                continue
            for t in sorted(sec.outs.get((c, lid), ())):
                if t in run.member_set or on_level(t):
                    continue
                node, seen = t, {c}
                while not on_level(node) and node not in seen:
                    seen.add(node)
                    nxt = sec.outs.get((node, lid), [])
                    if len(nxt) != 1:
                        break
                    node = nxt[0]
                if (
                    on_level(node)
                    and self.along(node, sid) > self.along(c, sid) + SAME_Y_TOLERANCE
                ):
                    lateral = round(sign * (self.lateral(t, sid) - run.lateral), 1)
                    if abs(lateral) > _SIDED:
                        return lateral
        return None

    def _part_pins(self, run: _Run, fixed: Mapping[str, int]) -> dict[str, int]:
        """Lanes the run's lines keep from an earlier part of their level run,
        or from a node whose whole bundle continues into the run as all of it,
        unless it turns there into a perpendicular port."""
        sec, sid = run.sec, run.sec.id
        into: dict[str, set[str]] = {}
        for (target, lid), sources in sec.ins.items():
            onto = target in run.member_set and not (
                target in self.graph.ports and self.perpendicular(target)
            )
            for node in sources if onto else ():
                into.setdefault(_edge_source(sec, node, lid), set()).add(lid)
        pins: dict[str, int] = {}
        for (target, lid), sources in sorted(sec.ins.items()):
            if target not in run.member_set:
                continue
            for node in sources:
                source = _edge_source(sec, node, lid)
                lane = self.lanes.get((source, lid))
                whole = (
                    into.get(source)
                    == set(self.graph.station_lines(source))
                    == {*run.present}
                )
                if (
                    lane is None
                    or source in run.member_set
                    or not whole
                    and (
                        sec.level_run_of[source] != run.level_run
                        or abs(self.lateral(source, sid) - self.lateral(target, sid))
                        > SAME_Y_TOLERANCE
                    )
                    or fixed.get(lid, lane) != lane
                    or pins.get(lid, lane) != lane
                ):
                    continue
                pins[lid] = lane
        return pins

    def _bundles_into(self, run: _Run, earlier_only: bool = False) -> list[list[str]]:
        """Each in-section bundle entering *run* (only those from an earlier
        part of its level run where *earlier_only*), in its source's lane
        order."""
        into: dict[str, list[str]] = {}
        for (source, lid), targets in run.sec.outs.items():
            if (
                source not in run.member_set
                and (
                    not earlier_only
                    or run.sec.level_run_of.get(source) == run.level_run
                )
                and lid in run.present
                and (source, lid) in self.lanes
                and any(t in run.member_set for t in targets)
            ):
                into.setdefault(source, []).append(lid)
        lanes = self.lanes
        return [
            sorted(lines, key=lambda lid: (lanes[(source, lid)], lid))
            for source, lines in into.items()
            if len(lines) >= 2
        ]

    def _fill_bundled(
        self,
        run: _Run,
        order: Sequence[str],
        section_order: Sequence[str],
        fixed: dict[str, int],
        pins: Mapping[str, int],
        mates: Sequence[tuple[str, str]],
        conflict: _Conflict,
    ) -> dict[str, int]:
        present = run.present
        before: dict[str, set[str]] = {lid: set() for lid in present}
        for a, b in mates:
            before[b].add(a)
        slotted = {lid for n, lid in self.fan_slots if n in run.member_set}
        for lid in sorted(pins):
            if (
                lid not in slotted
                and fixed.get(lid) == pins[lid]
                and any(m in pins and pins[m] >= pins[lid] for m in before[lid])
            ):
                del fixed[lid]
        taken = set(fixed.values())
        lanes = dict(fixed)
        ranked = [lid for lid in section_order if lid in run.present]
        slot: dict[str, int] = {}
        for j, lid in enumerate(ranked):
            slot[lid] = 1 + max(
                (slot[m] for m in ranked[:j] if conflict(lid, m)), default=-1
            )
        last = -1
        for lid in order:
            if lid in lanes:
                continue
            lo = max([lanes[m] + 1 for m in before[lid] if m in lanes] + [last + 1, 0])
            hi = min(
                (
                    fixed[m]
                    - 1
                    - sum(
                        1
                        for x in present
                        if x not in lanes
                        and x != lid
                        and lid in before[x]
                        and x in before[m]
                    )
                    for m in present
                    if lid in before[m] and m in fixed
                ),
                default=None,
            )
            start = max(slot[lid], lo)
            if hi is not None and hi >= lo:
                start = min(start, hi)
            top = (
                hi
                if hi is not None and hi >= start
                else start + len(present) + len(taken)
            )
            lane = next((x for x in range(start, top + 1) if x not in taken), None)
            if lane is None and hi is not None:
                lane = next((x for x in range(hi, lo - 1, -1) if x not in taken), None)
            if lane is None:
                lane = max(start, lo)
                while lane in taken:
                    lane += 1
            lanes[lid] = lane
            taken.add(lane)
            last = lane
        return lanes

    def _fill(
        self,
        run: _Run,
        order: Sequence[str],
        slots: Mapping[str, int],
        fixed: Mapping[str, int],
        pinned: bool,
        arrival: Mapping[str, float],
        conflict: _Conflict,
        riding: set[str],
        joins: Mapping[str, str],
    ) -> dict[str, int]:
        lanes = dict(fixed)
        taken = set(fixed.values())
        base = self._pinned_floor(order, fixed) if pinned else 0
        seamed = pinned and any(n in self.seam_lanes for n in run.members)
        for i, lid in enumerate(order):
            if lid in lanes:
                continue
            if seamed and lid not in riding:
                side, mates = self._born_side(run, lid, fixed)
                if side == 0:
                    side, mates = self._arrival_mates(
                        joins.get(lid), arrival[lid], fixed
                    )
                later = [m for m in order[i + 1 :] if m not in riding]
                lane = self._born_lane(
                    run, lid, later, side, mates, lanes, fixed, conflict
                )
                lanes[lid] = self._clear_breeze(run, lid, lane, lanes, taken)
                taken.add(lanes[lid])
                continue
            below = [lanes[m] for m in order[:i] if m in lanes and conflict(lid, m)]
            floor = max(below) + 1 if below else base
            lane = floor
            if not below:
                lane = slots[lid] if pinned else min(slots[x] for x in run.present)
                partner = self._partner_lane(
                    run, lid, order[:i], lanes, conflict, arrival[lid]
                )
                if partner is not None and (partner >= base or not pinned):
                    lane = partner
            if pinned:
                after = next(
                    (
                        j
                        for j in range(i + 1, len(order))
                        if order[j] in fixed and conflict(lid, order[j])
                    ),
                    None,
                )
                if after is not None:
                    room = sum(
                        1
                        for x in order[i + 1 : after]
                        if x not in fixed and conflict(lid, x)
                    )
                    lane = max(min(lane, fixed[order[after]] - room - 1), floor)
            while any(
                lanes[m] == lane and conflict(lid, m) for m in lanes
            ) or self._breezes(run, lid, lane, lanes):
                lane += 1
            lanes[lid] = lane
            taken.add(lane)
        return lanes

    def _pinned_floor(self, order: Sequence[str], fixed: Mapping[str, int]) -> int:
        """The lowest lane a pinned run fills from: below zero when a fixed lane
        leaves too few lanes above zero for the free lines ordered before it."""
        return min(
            [
                0,
                *(
                    fixed[lid] - sum(1 for m in order[:j] if m not in fixed)
                    for j, lid in enumerate(order)
                    if lid in fixed
                ),
            ]
        )

    # ---- born lines in a seam-pinned run

    def _born_lane(
        self,
        run: _Run,
        lid: str,
        later: Sequence[str],
        side: int,
        mates: _Mates,
        lanes: Mapping[str, int],
        fixed: Mapping[str, int],
        conflict: _Conflict,
    ) -> int:
        """The first lane past *mates* on *side* (else from the lowest fixed
        lane up) no line *lid* coexists with holds; below them, a lane is left
        for each later line placed below the same mates."""

        def held(lane: int) -> bool:
            return any(lanes[m] == lane and conflict(lid, m) for m in lanes)

        step = -1 if side < 0 else 1
        if side > 0:
            lane = 1 + max(fixed[m] for m in mates)
        elif side < 0:
            lane = min(fixed[m] for m in mates) - 1
            lane -= self._born_below(run, later, fixed, mates)
        else:
            lane = min(fixed.values())
        while held(lane):
            lane += step
        return lane

    def _born_below(
        self, run: _Run, later: Sequence[str], fixed: Mapping[str, int], mates: _Mates
    ) -> int:
        return sum(
            1
            for lid in later
            if lid not in fixed and self._born_side(run, lid, fixed) == (-1, mates)
        )

    def _born_side(
        self, run: _Run, lid: str, fixed: Mapping[str, int]
    ) -> tuple[int, _Mates]:
        """The side, in lanes, *lid* takes of the fixed lines it is born
        beside and parts from, with those lines: past them where it heads
        for a side beyond theirs, else, where it and they all head for one
        side through one flow-side exit, the side it turns off the entry
        beyond to (:meth:`_turn_side`); ``0`` when undecided."""
        graph = self.graph
        start = min(
            (n for n in run.members if lid in graph.station_lines(n)),
            key=lambda n: (self.along(n, run.sec.id), n),
            default=None,
        )
        if start is None:
            return 0, ()
        mates = tuple(
            m
            for m in fixed
            if m in graph.station_lines(start)
            and any(e.line_id == m for e in graph.edges_from(start))
        )
        if not mates:
            return 0, ()
        fork = self._fork_side(run, lid, start, mates)
        if fork is not None:
            return fork
        heading = self._heading(lid, start, run)
        if heading is None:
            return 0, ()
        theirs = [_sign(self._heading(m, start, run)) for m in mates]
        if all(_sign(heading) > other for other in theirs):
            return 1, mates
        if all(_sign(heading) < other for other in theirs):
            return -1, mates
        found = self._departure(lid, start, run)
        if found is None or set(theirs) != {_sign(heading)}:
            return 0, ()
        _offset, exit_id = found
        if exit_id is None:
            return 0, ()
        side = self._turn_side(exit_id, lid, mates) * self.senses[exit_id]
        return side, (mates if side else ())

    def _fork_side(
        self, run: _Run, lid: str, start: str, mates: _Mates
    ) -> tuple[int, _Mates] | None:
        """Where *lid* or a mate forks right past an exit: the side *lid* lies
        of the mates when every side it heads for lies at or past every side
        each heads for; ``None`` when nothing forks there."""
        mine = self._fork_sides(lid, start, run)
        theirs = [self._fork_sides(m, start, run) for m in mates]
        known = [t for t in theirs if t is not None]
        if mine is None or len(known) < len(theirs):
            return None
        if len(mine) < 2 and all(len(t) < 2 for t in known):
            return None
        side = _past(mine, known)
        return side, (mates if side else ())

    def _arrival_mates(
        self, joins: str | None, side: float, fixed: Mapping[str, int]
    ) -> tuple[int, _Mates]:
        """A line joining the run from an in-section source on one side takes
        that side of the fixed lines at the station it joins."""
        if joins is None or abs(side) <= _SIDED:
            return 0, ()
        mates = tuple(m for m in fixed if m in self.graph.station_lines(joins))
        return (1 if side > 0 else -1, mates) if mates else (0, ())

    def _departure(
        self, lid: str, node: str, run: _Run
    ) -> tuple[float, str | None] | None:
        """Walking *lid* downstream from *node* one edge at a time inside its
        section: its lane offset where it first leaves *run*'s lane
        coordinate, or the flow-side exit it reaches on that coordinate;
        ``None`` where it forks, leaves the section or reaches a perpendicular
        exit first."""
        found = self._leaving(lid, node, run.sec.id, run.lateral)
        if found is None:
            return None
        end, offset = found
        if offset:
            return offset, None
        port = self.graph.ports.get(end)
        return (0.0, end) if port is not None and not port.is_entry else None

    def _leaving(
        self, lid: str, node: str, sid: str, lateral: float
    ) -> tuple[str, float] | None:
        """Walking *lid* downstream from *node* one edge at a time inside
        section *sid*: the last node it reaches on lane coordinate
        *lateral* before it first leaves it, with the lane offset of the node
        it steps to, else the flow-side exit it reaches or the node it ends at
        on that coordinate, with offset ``0``; ``None`` where it forks, leaves
        the section or reaches a perpendicular exit first."""
        graph = self.graph
        seen: set[str] = set()
        while node not in seen:
            seen.add(node)
            targets = sorted(
                {e.target for e in graph.edges_from(node) if e.line_id == lid}
            )
            if not targets:
                return node, 0.0
            if len(targets) != 1:
                return None
            last, node = node, targets[0]
            if graph.stations[node].section_id != sid:
                return None
            offset = self.lateral(node, sid) - lateral
            if abs(offset) > SAME_Y_TOLERANCE:
                return last, offset * self.frames(sid).secondary_sign
            port = graph.ports.get(node)
            if port is not None and not port.is_entry:
                return None if self.perpendicular(node) else (node, 0.0)
        return None

    def _heading(self, lid: str, node: str, run: _Run) -> float | None:
        """The side, in lanes, *lid* heads for from *node*: where it leaves the
        run, or past its exit its nearest consumer; ``0`` for a consumer level
        with the exit."""
        found = self._departure(lid, node, run)
        if found is None:
            return None
        offset, exit_id = found
        if exit_id is None:
            return offset
        lateral = self._nearest(exit_id, lid)
        if lateral is None:
            return None
        if abs(lateral) <= SAME_Y_TOLERANCE:
            return 0.0
        return lateral * self.senses[exit_id]

    def _fork_sides(self, lid: str, node: str, run: _Run) -> set[int] | None:
        """As :meth:`_heading`, but every side: a line forking right past its
        exit heads for each of its consumers' sides."""
        found = self._departure(lid, node, run)
        if found is None:
            return None
        offset, exit_id = found
        if exit_id is None:
            return {_sign(offset)}
        reaches = self._downstream(exit_id, lid)
        if reaches is None:
            return None
        sense = self.senses[exit_id]
        if len(reaches) > 1 and not self._near_fork(exit_id, [lid]):
            return {_sign(_closest(r.lateral for r in reaches) * sense)}
        return {_sign(r.lateral * sense) for r in reaches}

    def _near_fork(self, exit_id: str, lines: Sequence[str]) -> bool:
        """Whether every branch of *lines* leaves within the exit's first grid
        step: a level or approach-record branch, or a cell one step ahead."""
        for lid in lines:
            reaches = self._downstream(exit_id, lid)
            if reaches is None:
                return False
            if any(
                r.ahead is not None and r.ahead > 1.0 + SAME_Y_TOLERANCE
                for r in reaches
            ):
                return False
        return True

    def _breezes(
        self, run: _Run, lid: str, lane: int, lanes: Mapping[str, int]
    ) -> bool:
        """Whether *lane* lies next to a line that runs past one of *run*'s
        stations, without stopping, on an edge from the run's entry port while
        the other of the two stops there."""
        graph = self.graph
        sid = run.sec.id
        for other, held in lanes.items():
            if other == lid or abs(held - lane) != 1:
                continue
            for stops, passes in ((lid, other), (other, lid)):
                for n in run.members:
                    here = graph.station_lines(n)
                    if stops not in here or passes in here:
                        continue
                    at = self.along(n, sid)
                    for line, lo, hi, source, target in run.passing:
                        if (
                            line == passes
                            and lo + SAME_Y_TOLERANCE < at < hi - SAME_Y_TOLERANCE
                            and abs(self.lateral(n, sid) - self.lateral(source, sid))
                            <= SAME_Y_TOLERANCE
                            and abs(self.lateral(n, sid) - self.lateral(target, sid))
                            <= SAME_Y_TOLERANCE
                        ):
                            return True
        return False

    def _clear_breeze(
        self, run: _Run, lid: str, lane: int, lanes: Mapping[str, int], taken: set[int]
    ) -> int:
        """*lane*, stepped away from the line passing beside it to the first
        free lane on that side clear of every passing line: past every laned
        line none is beside it."""
        if not self._breezes(run, lid, lane, lanes):
            return lane
        beside = min(lanes[m] for m in lanes if m != lid and abs(lanes[m] - lane) == 1)
        step = 1 if lane > beside else -1
        while True:
            lane += step
            while lane in taken:
                lane += step
            if not self._breezes(run, lid, lane, lanes):
                return lane

    def _partner_lane(
        self,
        run: _Run,
        lid: str,
        earlier: Sequence[str],
        lanes: Mapping[str, int],
        conflict: _Conflict,
        side: float,
    ) -> int | None:
        """The lane of an earlier line *lid* hands over to at a shared station,
        on the side *lid* arrives from (the lowest lane below, the highest
        above, else the latest-ordered)."""
        graph = self.graph
        found: list[int] = []
        for m in reversed(earlier):
            if m not in lanes or m == lid or conflict(lid, m):
                continue
            if any(
                lid in graph.station_lines(n) and m in graph.station_lines(n)
                for n in run.members
            ) and not any(lanes[x] == lanes[m] and conflict(lid, x) for x in lanes):
                found.append(lanes[m])
        if not found:
            return None
        if side < 0:
            return min(found)
        return max(found) if side > 0 else found[0]

    # ---- coexistence

    def _spans(
        self, section_id: str, nodes: Sequence[str], lines: Iterable[str]
    ) -> _Spans:
        """Each line's flow span per connected piece of it among *nodes*."""
        graph = self.graph
        out: _Spans = {}
        for lid in lines:
            on = [n for n in nodes if lid in graph.station_lines(n)]
            if not on:
                continue
            parent = {n: n for n in on}

            def find(x: str) -> str:
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x

            for n in on:
                for e in graph.edges_from(n):
                    if e.line_id == lid and e.target in parent:
                        parent[find(n)] = find(e.target)
            pieces: dict[str, tuple[float, float]] = {}
            for n in on:
                at = self.along(n, section_id)
                lo, hi = pieces.get(find(n), (at, at))
                pieces[find(n)] = (min(lo, at), max(hi, at))
            out[lid] = sorted(pieces.values())
        return out

    def _conflict(
        self,
        lid: str,
        other: str,
        *,
        spans: _Spans,
        section_id: str,
        nodes: Sequence[str],
    ) -> bool:
        """Whether *lid* and *other* coexist among *nodes*."""
        return any(
            self._coexist(lid, p, other, q, section_id, nodes)
            for p in spans[lid]
            for q in spans[other]
        )

    def _coexist(
        self,
        lid: str,
        span: tuple[float, float],
        other: str,
        other_span: tuple[float, float],
        section_id: str,
        nodes: Sequence[str],
    ) -> bool:
        lo, hi = max(span[0], other_span[0]), min(span[1], other_span[1])
        if hi - lo > SAME_Y_TOLERANCE:
            return True
        if hi - lo < -SAME_Y_TOLERANCE:
            return False
        for ending, (a, b), born, (c, d) in (
            (lid, span, other, other_span),
            (other, other_span, lid, span),
        ):
            if abs(b - lo) > SAME_Y_TOLERANCE or abs(c - lo) > SAME_Y_TOLERANCE:
                continue
            if not (
                self._ends_at(ending, lo, section_id, nodes, born=False)
                and self._ends_at(born, lo, section_id, nodes, born=True)
            ):
                continue
            if b - a <= SAME_Y_TOLERANCE and not self._flows(
                ending, lo, section_id, nodes, born=False
            ):
                continue
            if d - c <= SAME_Y_TOLERANCE and not self._flows(
                born, lo, section_id, nodes, born=True
            ):
                continue
            return False
        return True

    def _ends_at(
        self, lid: str, at: float, section_id: str, nodes: Sequence[str], *, born: bool
    ) -> bool:
        """Whether *lid* terminates (or, *born*, starts) at a node at *at*."""
        graph = self.graph
        for n in nodes:
            if (
                lid in graph.station_lines(n)
                and abs(self.along(n, section_id) - at) <= SAME_Y_TOLERANCE
            ):
                edges = graph.edges_to(n) if born else graph.edges_from(n)
                if not any(e.line_id == lid for e in edges):
                    return True
        return False

    def _flows(
        self, lid: str, at: float, section_id: str, nodes: Sequence[str], *, born: bool
    ) -> bool:
        """Whether every edge of *lid* at the nodes at *at* arrives from
        upstream (or, *born*, leaves downstream), and one does."""
        graph = self.graph
        found = False
        for n in nodes:
            if (
                lid not in graph.station_lines(n)
                or abs(self.along(n, section_id) - at) > SAME_Y_TOLERANCE
            ):
                continue
            for e in graph.edges_from(n) if born else graph.edges_to(n):
                if e.line_id != lid:
                    continue
                other = e.target if born else e.source
                if other not in graph.stations:
                    return False
                delta = self.along(other, section_id) - at
                if (
                    (delta <= SAME_Y_TOLERANCE)
                    if born
                    else (delta >= -SAME_Y_TOLERANCE)
                ):
                    return False
                found = True
        return found


def _reaches(succ: Mapping[str, set[str]], start: str, goal: str) -> bool:
    """Whether *goal* follows *start* through *succ*."""
    seen, stack = {start}, [start]
    while stack:
        for nxt in succ[stack.pop()]:
            if nxt == goal:
                return True
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return False


def _past(mine: set[int], theirs: Sequence[set[int]]) -> int:
    """The side *mine* lies of every one of *theirs*, when all its sides lie
    at or past all of each one's and differ; ``0`` otherwise."""
    if all(min(mine) >= max(t) and mine != t for t in theirs):
        return 1
    if all(max(mine) <= min(t) and mine != t for t in theirs):
        return -1
    return 0


def _turn_order(mine: _TurnOff, theirs: _TurnOff) -> int:
    """The side a line turning off at *mine* lies of one turning off at
    *theirs* so the two do not cross: the side of the nearer turn-off, which
    for two turning to opposite sides is the line's own turn either way; a
    line that runs on turns off at infinity and is never nearer.  ``0``
    where the nearer turns off to no side (a line ending there), neither
    turns to a side, or they turn off level."""
    (a, s), (b, t) = mine, theirs
    if abs(a - b) <= SAME_COORD_TOLERANCE:
        return 0
    return s if a < b else -t


def _closest(laterals: Iterable[float]) -> float:
    return min(laterals, key=abs)


def _sign(value: float | None) -> int:
    if value is None or abs(value) <= SAME_Y_TOLERANCE:
        return 0
    return 1 if value > 0 else -1


def _on_grid(lanes: float) -> int | None:
    """*lanes* as a whole number of lanes, or ``None`` when it falls between."""
    nearest = round(lanes)
    return nearest if abs(lanes - nearest) <= _ON_GRID else None


def _dot(a: Direction, b: Direction) -> float:
    ax, ay = direction_vector(a)
    bx, by = direction_vector(b)
    return ax * bx + ay * by


def _ahead(
    point: tuple[float, float], origin: tuple[float, float], travel: Direction
) -> float:
    vx, vy = direction_vector(travel)
    return (point[0] - origin[0]) * vx + (point[1] - origin[1]) * vy


def _boxes_across(graph: MetroGraph, a: str, b: str, at: float, axis: str) -> bool:
    """Whether a section box stands across the straight run between nodes
    *a* and *b* at *at* on lane *axis*."""
    first, second = graph.stations[a], graph.stations[b]
    lo, hi = sorted((first.x, second.x) if axis == "y" else (first.y, second.y))
    for section in graph.sections.values():
        if section.bbox_w <= 0:
            continue
        x0, x1 = section.bbox_x, section.bbox_x + section.bbox_w
        y0, y1 = section.bbox_y, section.bbox_y + section.bbox_h
        (c0, c1), (s0, s1) = (
            ((y0, y1), (x0, x1)) if axis == "y" else ((x0, x1), (y0, y1))
        )
        if (
            c0 - SAME_COORD_TOLERANCE <= at <= c1 + SAME_COORD_TOLERANCE
            and min(s1, hi) - max(s0, lo) > SAME_COORD_TOLERANCE
        ):
            return True
    return False


def _fill_round_pins(
    order: Sequence[str],
    pins: Mapping[str, int],
    bundles: Sequence[Sequence[str]] = (),
) -> dict[str, int]:
    """Lanes for an entry's lines ascending in *order*: pinned lines on their
    pins, lines before the first pinned one on the free lanes below it nearest
    first, and every later line on the first free lane past the line before,
    unless that passes a pin one of *bundles* carries it ahead of: then on
    the nearest free lane below the line before, when no bundle carries a
    line that passes ahead of it."""
    lanes = dict(pins)
    taken = set(pins.values())
    first = next(i for i, lid in enumerate(order) if lid in pins)
    lane = pins[order[first]]
    for lid in reversed(order[:first]):
        lane -= 1
        while lane in taken:
            lane -= 1
        lanes[lid] = lane
        taken.add(lane)
    previous = pins[order[first]]
    for lid in order[first:]:
        if lid in pins:
            previous = max(previous, pins[lid])
            continue
        lane = previous + 1
        while lane in taken:
            lane += 1
        passed = [m for m, k in pins.items() if previous < k < lane]
        if any(_carries_ahead(bundles, lid, m) for m in passed):
            below = previous - 1
            while below in taken:
                below -= 1
            if not any(
                _carries_ahead(bundles, m, lid)
                for m, k in lanes.items()
                if below < k <= previous
            ):
                lanes[lid] = below
                taken.add(below)
                continue
        lanes[lid] = lane
        taken.add(lane)
        previous = lane
    return lanes


def _carries_ahead(bundles: Sequence[Sequence[str]], first: str, then: str) -> bool:
    """Whether a bundle carries *first* ahead of *then*."""
    return any(
        first in bundle and then in bundle and bundle.index(first) < bundle.index(then)
        for bundle in bundles
    )


def _opposed(bundles: Sequence[Sequence[str]]) -> tuple[str, ...]:
    """The lines two of *bundles* carry in opposite orders."""
    found: set[str] = set()
    for i, bundle in enumerate(bundles):
        for other in bundles[i + 1 :]:
            for a in bundle:
                for b in bundle[bundle.index(a) + 1 :]:
                    if _carries_ahead([other], b, a):
                        found.update((a, b))
    return tuple(sorted(found))


def _merge_chains(
    order: Sequence[str], chains: Sequence[Sequence[str]]
) -> list[str] | None:
    """*order* with the lines of *chains* reordered, in the places they hold,
    to the one order every chain agrees with, ties kept in *order*'s order;
    ``None`` where the chains cycle."""
    rank = {lid: i for i, lid in enumerate(order)}
    lines = sorted(
        {lid for chain in chains for lid in chain if lid in rank}, key=rank.__getitem__
    )
    succ: dict[str, set[str]] = {lid: set() for lid in lines}
    indeg = dict.fromkeys(lines, 0)
    for chain in chains:
        kept = [lid for lid in chain if lid in rank]
        for a, b in zip(kept, kept[1:]):
            if b not in succ[a]:
                succ[a].add(b)
                indeg[b] += 1
    heap = [(rank[lid], lid) for lid in lines if indeg[lid] == 0]
    heapify(heap)
    seq: list[str] = []
    while heap:
        _, lid = heappop(heap)
        seq.append(lid)
        for m in succ[lid]:
            indeg[m] -= 1
            if indeg[m] == 0:
                heappush(heap, (rank[m], m))
    if len(seq) != len(lines):
        return None
    out = list(order)
    for i, lid in zip(sorted(rank[lid] for lid in lines), seq):
        out[i] = lid
    return out


def _apply_chain(order: Sequence[str], chain: Sequence[str]) -> list[str]:
    """*order* with *chain*'s lines, in its places, in *chain*'s order."""
    seq = [lid for lid in chain if lid in order]
    out = list(order)
    for i, lid in zip(sorted(out.index(lid) for lid in seq), seq):
        out[i] = lid
    return out


def _exits_reached(graph: MetroGraph, entry_id: str, line_id: str) -> set[str]:
    """The exits of *entry_id*'s section *line_id* reaches from it inside."""
    section_id = graph.ports[entry_id].section_id
    found: set[str] = set()
    seen: set[str] = set()
    frontier = [entry_id]
    while frontier:
        node = frontier.pop()
        if node in seen:
            continue
        seen.add(node)
        for edge in graph.edges_from(node):
            if edge.line_id != line_id:
                continue
            port = graph.ports.get(edge.target)
            if port is not None and not port.is_entry and port.section_id == section_id:
                found.add(edge.target)
            elif graph.stations[edge.target].section_id == section_id:
                frontier.append(edge.target)
    return found


def _nest_by_source(
    order: Sequence[str],
    arrival: Mapping[str, float],
    nest: Mapping[str, float],
    rank: Callable[[str], tuple[float, int, int, str]],
) -> list[str]:
    """Lines tied on arrival that all arrive from sources, at more than one
    nest key, ordered by it."""
    groups: dict[float, list[str]] = {}
    for lid in order:
        groups.setdefault(arrival[lid], []).append(lid)
    out: list[str] = []
    for _value, lines in sorted(groups.items()):
        if (
            len(lines) > 1
            and all(lid in nest for lid in lines)
            and len({nest[lid] for lid in lines}) > 1
        ):
            lines = sorted(lines, key=lambda lid: (nest[lid], *rank(lid)[1:]))
        out.extend(lines)
    return out


def _edge_source(sec: _Section, node: str, line_id: str) -> str:
    """*node*, or for a bypass-V helper the source of the edge it splits."""
    seen: set[str] = set()
    while is_bypass_v(node) and node not in seen:
        seen.add(node)
        feeders = sorted(sec.ins.get((node, line_id), []))
        if not feeders:
            break
        node = feeders[0]
    return node


def _travel_order(
    line_id: str, carriers: list[str], ins: Mapping[tuple[str, str], list[str]]
) -> list[str]:
    """*carriers* in *line_id*'s own travel along them, the given order
    deciding between nodes the line's edges leave unordered."""
    carrier_set = set(carriers)
    feeders = {
        n: {s for s in ins.get((n, line_id), []) if s in carrier_set and s != n}
        for n in carriers
    }
    out: list[str] = []
    done: set[str] = set()
    while len(out) < len(carriers):
        waiting = [n for n in carriers if n not in done]
        node = next((n for n in waiting if feeders[n] <= done), waiting[0])
        out.append(node)
        done.add(node)
    return out


def _rail_origins(
    graph: MetroGraph,
    lanes: Mapping[tuple[str, str], int],
    across: Mapping[str, Mapping[str, int]],
) -> dict[str, int]:
    if not graph.has_rail_sections:
        return {}
    out = {}
    for port_id, port in sorted(graph.ports.items()):
        if not graph.is_rail_section(port.section_id):
            continue
        values = (
            list(across[port_id].values())
            if port_id in across
            else [
                lanes[(port_id, lid)]
                for lid in graph.station_lines(port_id)
                if (port_id, lid) in lanes
            ]
        )
        if values and min(values) + max(values):
            out[port_id] = min(values) + max(values)
    return out


def build_lane_plan(graph: MetroGraph) -> LanePlan:
    """Decide *graph*'s lane plan from its structure and placement."""
    planner = _Tracks(graph, _Frames(graph))
    for section_id in sorted(graph.sections):
        planner.section(section_id)
    port_orders = decide_ports(planner.builder)
    return LanePlan(
        port_orders=port_orders,
        far_sides=_far_sides(planner.builder),
        tracks=planner.plan(port_orders.orders),
        gap_legs=_gap_legs(graph, port_orders),
    )


def _gap_legs(
    graph: MetroGraph, port_orders: PortOrderPlan
) -> dict[int, tuple[GapLeg, ...]]:
    legs: dict[int, list[GapLeg]] = {}
    for entry_id, port in sorted(graph.ports.items()):
        if not port.is_entry or port.side not in (PortSide.LEFT, PortSide.RIGHT):
            continue
        sec = graph.section_for_port(port)
        left = port.side is PortSide.LEFT
        gap = sec.grid_col - 1 if left else sec.grid_col + sec.grid_col_span - 1
        by_source: dict[str, list[str]] = {}
        for edge in graph.edges_to(entry_id):
            source = approach_source(graph, edge.source, edge.line_id)
            by_source.setdefault(source, []).append(edge.line_id)
        for source_id, lines in by_source.items():
            approach = port_orders.approaches.get((entry_id, source_id))
            src_port = run_port(graph, source_id, leaving=True)
            src = graph.section_for_port(graph.ports[src_port]) if src_port else sec
            dy = graph.stations[entry_id].y - graph.stations[source_id].y
            if approach is not None and approach.kind is not ApproachKind.LEVEL:
                down = approach.side * direction_vector(port_travel(port))[0] < 0
            elif (
                approach is None
                and abs(dy) > SAME_Y_TOLERANCE
                and (src.grid_col + src.grid_col_span if left else src.grid_col)
                == gap + 1
            ):
                down = dy > 0
            else:
                continue
            rows = sorted((src.grid_row, sec.grid_row))
            legs.setdefault(gap, []).append(
                GapLeg(entry_id, source_id, tuple(lines), (rows[0], rows[1]), down)
            )
    return {gap: tuple(found) for gap, found in sorted(legs.items())}


def gap_counter_runners(
    graph: MetroGraph, entry_id: str, line_id: str
) -> tuple[int, list[GapLeg]] | None:
    """The gap *line_id*'s recorded leg into *entry_id* lands in, with the
    legs running the other way through it over a shared row."""
    plan = recorded_lane_plan(graph)
    for gap, legs in (plan.gap_legs if plan is not None else {}).items():
        for mine in (g for g in legs if g.entry_id == entry_id and line_id in g.lines):
            lo, hi = mine.rows
            return gap, [
                g
                for g in legs
                if g.down is not mine.down and g.rows[0] <= hi and lo <= g.rows[1]
            ]
    return None


def draw_sign(graph: MetroGraph, port: Port) -> int:
    """The sign a perpendicular port's drawing reads an offset with along its
    free axis: an entry across a TOP or BOTTOM edge of a section whose lanes
    run along y by its travel's right-hand normal, an exit across such a
    section's BOTTOM edge reflected, every other port as it stands."""
    if port.side in (PortSide.TOP, PortSide.BOTTOM) and lanes_run_along_y(
        graph.section_for_port(port).direction
    ):
        if port.is_entry:
            return right_normal_axis_sign(port_travel(port))
        if port.side is PortSide.BOTTOM:
            return -1
    return 1


def run_port(graph: MetroGraph, node: str, leaving: bool) -> str | None:
    """The port whose run *node* continues: the node itself, or for a
    junction the one port feeding it (*leaving*) or fed by it, through
    junctions only."""
    seen: set[str] = set()
    while node not in graph.ports:
        if node in seen or node not in graph.junction_ids:
            return None
        seen.add(node)
        ends = (
            {e.source for e in graph.edges_to(node)}
            if leaving
            else {e.target for e in graph.edges_from(node)}
        )
        if len(ends) != 1:
            return None
        node = ends.pop()
    return node


LANE_PLAN_STAGE = "6.12"
"""The section-layout stage at whose close each layout decides its record."""


class LanePlanNotSealed(RuntimeError):
    """The lane plan is read before its layout decides it."""


def start_layout(graph: MetroGraph) -> None:
    """Forget the previous layout's record: this layout decides its own."""
    graph._lane_plan = None


def decide_lane_plan(graph: MetroGraph) -> LanePlan | None:
    """The layout's record, decided from its placement at :data:`LANE_PLAN_STAGE`
    (``None`` in a rail-laid layout, which keeps no record)."""
    return None if graph.line_spread is LineSpread.RAILS else build_lane_plan(graph)


@contextmanager
def reading_decided_lane_plan(
    graph: MetroGraph, decided: LanePlan | None
) -> Iterator[None]:
    """Expose *decided* to the stage's window plan, which reads its lane offsets
    before the seal; the record is unreadable again on exit until it is sealed."""
    graph._lane_plan = decided
    try:
        yield
    finally:
        graph._lane_plan = None


def seal_lane_plan(graph: MetroGraph, decided: LanePlan | None) -> None:
    """Seal *decided* as the layout's record: at the close of
    :data:`LANE_PLAN_STAGE`, or once a sectionless layout is placed."""
    if graph.sections and graph._stages_completed[-1:] != [LANE_PLAN_STAGE]:
        raise RuntimeError(
            f"the lane plan is decided at the close of stage {LANE_PLAN_STAGE}, "
            f"not after {graph._stages_completed[-1:]}"
        )
    graph._lane_plan = decided


def seam_order_breaches(graph: MetroGraph, plan: LanePlan) -> list[str]:
    """Each seam where *plan* breaks drawing rule 5: it changes the order of
    lines an exit hands an entry, through junctions, other than by a
    recorded crossing at the entry."""
    orders = plan.port_orders.orders
    exchanged = _recorded_exchanges(plan)
    breaches = []
    for exit_id, exit_order in sorted(orders.items()):
        if exit_order.is_entry or not exit_order.lines:
            continue
        for entry_id, lines in sorted(_entries_reached(graph, exit_id).items()):
            entry_order = orders.get(entry_id)
            if entry_order is None or not entry_order.lines:
                continue
            position = {lid: i for i, lid in enumerate(entry_order.lines)}
            kept = [lid for lid in exit_order.lines if lid in lines and lid in position]
            swapped = [
                (a, b)
                for i, a in enumerate(kept)
                for b in kept[i + 1 :]
                if position[a] > position[b]
                and frozenset((a, b)) not in exchanged.get(entry_id, ())
            ]
            if swapped:
                breaches.append(f"{exit_id} -> {entry_id} swaps {swapped}")
    return breaches


def _passing_pairs(crossing: ForcedCrossing) -> Iterator[frozenset[str]]:
    """The passing line of a crossing between feeding bundles, paired with
    each line it crosses."""
    return (frozenset((crossing.lines[0], other)) for other in crossing.lines[1:])


def _recorded_exchanges(plan: LanePlan) -> dict[str, set[frozenset[str]]]:
    """Per entry, each pair of lines a recorded crossing exchanges there: a
    passing line with each line it crosses, or any two lines of a crossing
    with no passing exit, whose record names its lines but not which of them
    swap."""
    pairs: dict[str, set[frozenset[str]]] = {}
    for crossing in plan.tracks.forced:
        if crossing.port is None or crossing.turn is not None:
            continue
        at = pairs.setdefault(crossing.port, set())
        if crossing.across is None:
            at.update(frozenset(p) for p in combinations(crossing.lines, 2))
        else:
            at.update(_passing_pairs(crossing))
    return pairs


def lane_plan_of(graph: MetroGraph) -> LanePlan:
    """The layout's decided record; reading it before the decision raises
    :class:`LanePlanNotSealed`."""
    if graph._lane_plan is None:
        raise LanePlanNotSealed(
            f"the lane plan is read before the close of stage {LANE_PLAN_STAGE}"
        )
    return graph._lane_plan


def recorded_lane_plan(graph: MetroGraph) -> LanePlan | None:
    """The layout's decided record; ``None`` before the decision or in a
    rail-laid layout."""
    return graph._lane_plan


def fan_seam_lane(graph: MetroGraph, node: str, line_id: str) -> int | None:
    """The lane a fan seam fixes for *line_id* at *node* in the decided
    record; ``None`` when none does."""
    plan = recorded_lane_plan(graph)
    return None if plan is None else plan.tracks.fan_seams.get((node, line_id))


def entry_crossed_pairs(graph: MetroGraph, port_id: str) -> frozenset[frozenset[str]]:
    """Each pair of lines a recorded crossing between feeding bundles
    exchanges at entry *port_id*: its passing line with each line it
    crosses."""
    plan = recorded_lane_plan(graph)
    if plan is None:
        return frozenset()
    return frozenset(
        pair
        for crossing in plan.tracks.forced
        if crossing.port == port_id
        and crossing.across is not None
        and crossing.turn is None
        for pair in _passing_pairs(crossing)
    )


def entry_crossing_lines(graph: MetroGraph, port_id: str) -> frozenset[str]:
    """The lines a recorded forced crossing exchanges at entry *port_id*:
    their bundle keeps its own order up to the last corner and takes the
    entry's lanes there."""
    plan = recorded_lane_plan(graph)
    if plan is None:
        return frozenset()
    return frozenset(
        lid
        for crossing in plan.tracks.forced
        if crossing.port == port_id
        and crossing.across is None
        and crossing.turn is None
        for lid in crossing.lines
    )


def recorded_crossing_pairs(
    graph: MetroGraph,
) -> frozenset[tuple[tuple[str, str, str], tuple[str, str, str]]]:
    """Each ``(edge, edge)`` pair a recorded crossing at an entry exchanges,
    both ways round: between two feeding bundles, the passing line's connector
    from any other source against each crossed line's from the bundle's exit
    and that connector's same-line mates leaving its node with it;
    within one bundle, its connectors of the lines it exchanges."""
    plan = recorded_lane_plan(graph)
    if plan is None:
        return frozenset()
    pairs: set[tuple[tuple[str, str, str], tuple[str, str, str]]] = set()
    for crossing in plan.tracks.forced:
        if crossing.port is None or crossing.turn is not None:
            continue
        passing, crossed = crossing.lines[0], crossing.lines[1:]
        keys = [
            (
                (e.source, e.target, e.line_id),
                approach_source(graph, e.source, e.line_id),
            )
            for e in graph.edges_to(crossing.port)
        ]
        if crossing.across is None:
            pairs.update(
                (key, other)
                for key, _source in keys
                for other, _other_source in keys
                if key[0] == other[0]
                and key[2] != other[2]
                and {key[2], other[2]} <= set(crossing.lines)
            )
            continue
        for key, source in keys:
            if key[2] != passing or source == crossing.across:
                continue
            for other, other_source in keys:
                if other[2] in crossed and other_source == crossing.across:
                    for e in graph.edges_from(other[0]):
                        if e.line_id == other[2]:
                            mate = (e.source, e.target, e.line_id)
                            pairs.update(((key, mate), (mate, key)))
    return frozenset(pairs)


def _stored_offsets(graph: MetroGraph, plan: LanePlan) -> dict[tuple[str, str], float]:
    """Each recorded ``(node, line)``'s offset in lanes as its drawing reads
    it, a rail section's port about its bundle's middle."""
    tracks = plan.tracks
    out: dict[tuple[str, str], float] = {
        key: float(lane) for key, lane in tracks.lanes.items()
    }
    for port_id, values in tracks.perpendicular.items():
        port = graph.ports[port_id]
        sign = right_normal_axis_sign(port_travel(port)) * draw_sign(graph, port)
        for lid, value in values.items():
            out[(port_id, lid)] = float(sign * value)
    for port_id, both in tracks.rail_origins.items():
        port = graph.ports[port_id]
        sign = (
            right_normal_axis_sign(port_travel(port)) * draw_sign(graph, port)
            if port_id in tracks.perpendicular
            else 1
        )
        for lid in graph.station_lines(port_id):
            if (port_id, lid) in out:
                out[(port_id, lid)] -= sign * both / 2
    return out


def planned_offsets(
    graph: MetroGraph, plan: LanePlan, step: float
) -> dict[tuple[str, str], float]:
    """Every station line's offset: *plan*'s lane in *step* units, as its
    drawing reads it.  The record holds every station line; one it lacks
    fails closed."""
    held = _stored_offsets(graph, plan)
    out: dict[tuple[str, str], float] = {}
    for node in graph.stations:
        for lid in graph.station_lines(node):
            lanes = held.get((node, lid))
            if lanes is None:
                raise RuntimeError(
                    f"the lane plan holds no lane for {lid!r} at {node!r}"
                )
            out[(node, lid)] = lanes * step
    return out
