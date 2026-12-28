"""The lane plan's rules, one member each, and the record of which one decided.

Each :class:`LaneRule` member's docstring is the one statement of its rule;
code applying a rule cites the member.  "Serves drawing rule N" names the
numbered drawing rule of the layout's contract a rule upholds.

A record entry (a :class:`LaneWhy`, a :class:`Step` or a forced crossing)
names the member that made it.  A "Reads" line says which ids the ``read``
of that member's entries holds; the entries of a member with none read
nothing.  No entry names the members that shape the section and run orders
the lanes are filled in (``LEVEL_RUNS``, ``HELPER_ON_STRAIGHT``,
``SECTION_ORDER``, ``BORN_SIDE``, ``PEEL_ORDER``, ``PARTING_ORDER``,
``FAN_LANDING``, ``ARRIVAL``, ``TURNED_IN``, ``NEST``, ``PARTING_RANK``,
``CARRIED_ORDER``, ``LOOP_LED_ORDER``) or ``PINNED_FLOOR``, which bounds the
fill without setting a lane; they are statements only.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
from enum import Enum


class LaneRule(Enum):
    """A rule of the lane plan (:mod:`nf_metro.layout.lane_plan`)."""

    LEVEL_RUNS = "level-runs"
    """A section's nodes joined by edges whose ends share the lane coordinate
    form level runs.  A run the flow leaves and re-enters is split at each
    re-entry node (a run node fed from outside the run by a node the run
    reaches, a bypass-V helper standing for the edge it splits): a node's part
    is the number of re-entry nodes it is, or lies downstream of.  Runs are
    decided in the order of the section's run graph, the nearest the flow
    start first among runs ready together or on a cycle.  Serves drawing
    rule 4."""

    HELPER_ON_STRAIGHT = "helper-on-straight"
    """A bypass helper is no station its line stops at.  One whose run holds a
    station, or a port other than the exit :attr:`LOOP_RIDER` describes, lies
    on a straight with it and takes that run's lanes as a member, so its line
    keeps one lane along the straight and changes lane on the leg from its
    source.  Serves drawing rules 4 and 21."""

    LOOP_RIDER = "loop-rider"
    """A run of helpers alone is a loop's *leg*.  Per line, a leg helper's
    *loop sources* are the stations and ports the line runs level into along
    the leg, where there are any (the leg lies on their straight, on a part of
    its own), else the nodes the line reaches back from it through leg
    helpers.  A leg helper whose lines' loop sources all lie on one run
    *rides* that run instead of its own: each of its lines takes the lane the
    line holds at its sources there, once that run is placed, and the run
    graph counts it as theirs.  So does a flow-side exit port carrying one
    line that the helper alone feeds.  A leg helper on a straight whose loop
    sources lie on two runs is where a loop joins that straight, and its own
    part orders them, as at any re-entry of a straight.  Two lines riding a
    node take two lanes, a line's sources give it one lane, and a riding line
    steps no lane along a level edge.  Anything else, and a leg off every
    straight whose loop sources lie on two runs, fails closed.  Serves drawing
    rules 21 and 4.  Reads: the loop sources."""

    SEAM_PIN = "seam-pin"
    """A line reaching a flow-side entry through junctions only from a facing
    flow-side exit, the two ports on one lane coordinate with their grid
    cells level in one band and no section between, crosses a *straight
    seam*: it is pinned to the entry lane on its exit lane's coordinate,
    below lane zero too, when that lands on the entry's lane grid and its
    other straight seams agree.  A pin on a line another feeding bundle also
    carries holds only where every such bundle carries its pinned lines in its
    own lane order.  A line riding a seam-pinned entry of a run keeps its
    entry lane there, unless a carrier's slot differs or a line it conflicts
    with holds that lane.  Serves drawing rules 5 and 4.  Reads: the exit,
    then the entry."""

    FAN_SLOT = "fan-slot"
    """A fan plan's carrier slot fixes its line's lane, one per line on a run
    (carriers disagreeing on a line's slot along one run fail closed); at a
    seam-pinned entry it fixes the lane as a pin does, and a pin on another
    line's slot lane is dropped.  Reads: the carrier station."""

    SEAM_FILL = "seam-fill"
    """A seam-pinned entry's other lines fill round its fixed lanes in its
    order (by line declaration order where that order is undecided): those
    before the first fixed line take the free lanes below it, nearest first,
    each later one the first free lane past the line before it, unless that
    passes a pinned line a feeding bundle carries it ahead of: then the
    nearest free lane below the line before it, when no feeding bundle
    carries a line it then passes ahead of it.  Serves drawing rule 5.
    Reads: the line it fills from (the first fixed line for those before
    it, else the line before it), then the pinned line it would pass."""

    SEAM_OPPOSED_CROSSING = "seam-opposed-crossing"
    """Two feeding bundles carrying lines in opposite orders cross at the
    entry whatever its order: a forced crossing.  Serves drawing rules 2
    and 1."""

    SEAM_PIN_CROSSING = "seam-pin-crossing"
    """A pinned line whose lane lies across a line of a feeding bundle that
    does not carry it, from the side the entry's order puts it, crosses that
    bundle at the entry: a forced crossing.  Serves drawing rule 2."""

    PERPENDICULAR_SEAM = "perpendicular-seam"
    """A perpendicular port every line of which crosses a straight seam, past
    no section box, to a facing flow-side port centred on it takes each
    line's offset from the port on the flow-side port's lane, across the
    seam's travel, where those are the port's own offsets shifted by one
    constant.  Serves drawing rules 5 and 8.  Reads: the flow-side ports."""

    PERPENDICULAR_COLUMN = "perpendicular-column"
    """Where a perpendicular port's lines all turn into (an entry) or out of
    (an exit) one in-section node holding them on distinct lanes, the port
    carries that column's lanes, gaps kept, on the side its drawing reads
    offsets toward: the column's lane zero on the port, or its highest lane
    where the column's lanes run the other way.  An entry whose column holds
    no lane zero keeps that lane zero on the port.  Serves drawing rule 3.
    Reads: the column node."""

    PERPENDICULAR_ORDER = "perpendicular-order"
    """A perpendicular port no one column sets lays its lines side by side in
    its order; an exit whose lines all cross into one flow-side entry keeps
    the gaps that entry holds between them, where it holds them in that
    order.  Serves drawing rule 4.  Reads: the port, then that entry."""

    PERPENDICULAR_TURN_MERGE = "perpendicular-turn-merge"
    """A perpendicular entry feeding several consumers lays its lines side by
    side in the merge of each consumer's lines as they lie after turning into
    it, the port's order deciding the rest.  Serves drawing rule 1.  Reads:
    the consumers whose turns order two or more lines."""

    PERPENDICULAR_OWN = "perpendicular-own"
    """A perpendicular port neither a column nor a decided order sets keeps
    its lines' own lanes."""

    PERPENDICULAR_DROP = "perpendicular-drop"
    """An entry a line drops into straight from a perpendicular exit upstream
    along its travel, past no section box, shifts its offsets to put the line
    on its drop's lane, where every such line agrees on the shift and it is
    less than the port's line count.  Serves drawing rule 8.  Reads: the
    perpendicular exits."""

    TURN_CROSSING = "turn-crossing"
    """A line a perpendicular entry hands a farther consumer, lying on the
    turn's side of lines turning the same way into a nearer one, crosses them
    there: a forced crossing at that turn.  Serves drawing rules 2 and 1."""

    INTERLEAVE_CROSSING = "interleave-crossing"
    """A line whose lane at a flow-side entry lies between the lanes of a
    feeding exit's bundle that does not carry it crosses that bundle there: a
    forced crossing.  Serves drawing rule 2."""

    CORRIDOR_JOIN_CROSSING = "corridor-join-crossing"
    """Sources off a flow-side entry's level, ahead along its travel axis,
    join one corridor toward it from their side: a later joiner's line lying
    past an earlier one's from that side, across the entry's travel, crosses
    it (a bundle keeps its travel order round its turns): a forced crossing.
    Serves drawing rules 2 and 1."""

    SECTION_ORDER = "section-order"
    """A section's order is the merge of every entry's order read up the lane
    index, line priority deciding between lines no entry orders.  Entry
    orders that contradict one another are refused.  Serves drawing rule
    5."""

    MERGE_CYCLE_CROSSING = "merge-cycle-crossing"
    """Where the orders of the bundles entering a later part form a cycle,
    the merge's tie-break breaks it and the lines left cross there: a forced
    crossing.  Serves drawing rule 2."""

    BORN_SIDE = "born-side"
    """A line on no entry of the section is *born* in it.  A born line that
    leaves a flow-side exit, on whose level run it is born, beside lines that
    entered the section moves past each of them whose nearest consumer lies,
    across the exit's travel, beyond its own: to the end of the order when that
    holds of all of them on one side, else just past the last it lies beyond.
    A consumer's side is its grid cell's lateral from the exit (reversed for a
    far-side approach); one on the exit's band takes the approach the exit
    records to it, or the entry's own when it states a side across a parallel
    travel.  Where no consumer separates them, the born line lies on the side
    it joins its consumer entries from (level from the exit, else each other
    source's side in the entry's travel: its cell, else its approach), when all
    its sides lie at or past all of theirs and differ; else, where the exit
    carries only it and them, they all head for one entry and nothing else, and
    no other node feeds that entry, on the side it *turns off* that entry's
    travel to, as the bundle keeps its sides from the exit to the entry (a
    second feeding bundle merges into the entry's order, and a second born line
    at the exit takes its own side of them, so either way the turn-offs of the
    exit's lines say nothing of the side the line lies there).  A line turns
    off a perpendicular entry where it turns into its consumer, toward that
    turn, and a flow-side entry at the last node it reaches on the port's lane
    coordinate, toward the side it then steps to; one ending on that coordinate
    turns off to no side at the node it ends at, and one leaving by a flow-side
    exit on it turns off nowhere, never nearer than another.  Paired with one
    of them, it lies on the side it turns to where it turns off nearer, and
    away from that line's turn where that line turns off nearer, so on its own
    turn's side of a line turning the other way whichever is nearer; the pair
    gives no side where the nearer of the two turns off to no side (one ending
    there is not crossed by the other turning off past it), or they turn off
    level.  It lies on the side every pairing gives where all agree, so a line
    turning off between two of them can still take a side; on neither where two
    pairings differ or one gives no side, or a turn-off is unknown (it forks,
    leaves the section, reaches a consumer level with a perpendicular entry, or
    a perpendicular exit first).  With no side it keeps its place in the order.
    A run moves its born lines this way too, and applies its section's
    :attr:`PEEL_ORDER` and :attr:`PARTING_ORDER`.  Serves drawing rule 1."""

    PEEL_ORDER = "peel-order"
    """The born lines of an exit opening one divergence fan take the fan's
    peel order, read in the section flow's frame.  Serves drawing rule 1."""

    PARTING_ORDER = "parting-order"
    """Two or more other born lines leaving one exit take the order of the
    sides they head for where their bundle first parts, followed through
    sections each of them enters and leaves by single ports, unless one line
    forking right past that exit has sides straddling another's; of lines
    heading for one side, the one whose consumer lies further behind that
    exit turns further round and lies further to that side.  Serves drawing
    rule 1."""

    FAN_LANDING = "fan-landing"
    """Lines tied on both that head for one flow-side entry where a fan
    plan's carrier gives each a slot take the order of those slots, read
    across the exit's lanes; a tie no carrier orders keeps the section order.
    Serves drawing rules 1 and 5."""

    ARRIVAL = "arrival"
    """A run's lines sort by their arrival key: zero for a line riding an
    entry of the run or fed by nothing off it, else the lane-frame lateral
    (to 0.1, nearest first, node id breaking ties) of the nearest node off
    the run feeding its first node in its own travel along the run (a node of
    another part of the same level run, read through bypass-V helpers, is not
    off it), or for a line nothing feeds there, of the nearest consumer its
    last node leaves to.  A line fed from several sources arrives from the
    one running level into the run's port along its travel, whose lane cannot
    step on that straight; else from the one bringing the most of the run's
    other lines with it, the nearest among those: a lone feeder that turns in
    joins its line's lane in the bundle rather than ordering the bundle.
    Ties fall to the source's lane, then the section slot.  Serves drawing
    rule 1."""

    TURNED_IN = "turned-in"
    """A line a perpendicular entry of the section turns into the run
    upstream of its first node keeps a near-zero arrival key on its port's
    side, unless the section's lanes follow line priority and the line
    bypasses: it leaves a station of the run for a node off it and rides back
    onto the level run downstream, where another of the run's lines carries
    on past that station.  It then ranks by the side it leaves to, outside
    the lines arriving there, so its lanes agree with the side placement
    opens the bypass toward.  Serves drawing rule 1."""

    NEST = "nest"
    """Lines arriving at a run from one side at one lateral nest by where they
    leave their sources (read through bypass-V helpers): the farther
    upstream, the farther from that side.  Serves drawing rules 3 and 1."""

    PARTING_RANK = "parting-rank"
    """A line that parts from a run to the side opposite the one it arrived
    from, where another of its lines carries on, ranks by the side it leaves
    to, outside the lines arriving there.  Serves drawing rule 1."""

    LATER_PART_BUNDLES = "later-part-bundles"
    """A later part of a run keeps every bundle entering it from an earlier
    part in that part's lane order; another bundle entering it that carries
    two of those lines the other way crosses them there: a forced crossing.
    Serves drawing rules 5 and 2."""

    CARRIED_ORDER = "carried-order"
    """An exit carries, on two or more lines it shares with an upstream exit it
    descends from, that exit's order where both reach one entry, or where a
    U-turn from the upstream exit into an entry of the section passes it on the
    side the exit's lines head for, into the band next to it at or behind the
    exit: both then run back along the one gap as one trunk.  Serves drawing
    rules 5 and 12."""

    LOOP_LED_ORDER = "loop-led-order"
    """Where a run node other than a helper feeds a perpendicular exit a loop
    riding another run also feeds, the run orders its lines by one merge of
    two partial orders: the lines the node shares with that loop, two or
    more, as the loop holds them (the loop took that order where it left its
    sources, so the merging run follows the fork), and the lines the node
    takes from an entry as the entry holds them (a bundle keeps its order
    across a section boundary).  A loop riding the run itself holds its
    sources' lanes there, so it already follows the run's order and adds
    none.  The merged lines keep the places they held in the run's order,
    which also breaks ties.  Orders that cycle, or a loop riding a run not
    yet placed, fail closed.  Serves drawing rule 5."""

    PART_KEEP = "part-keep"
    """A line riding a level edge into a part of its run from an earlier part
    keeps that lane, unless it turns there into a perpendicular port.  Serves
    drawing rule 4.  Reads: the node it rides in from."""

    BUNDLE_KEEP = "bundle-keep"
    """A run whose lines are one node's whole bundle keeps that node's lanes,
    unless a line turns there into a perpendicular port.  Serves drawing
    rule 5.  Reads: the node."""

    FAN_SEAM = "fan-seam"
    """A line nothing else fixes that leaves the run by an exit whose
    connector runs straight across a straight seam to an entry where a fan
    plan's carrier slot fixes it takes the exit lane landing on that slot (a
    *fan seam*), where its exits agree on one such lane and no fixed line
    holds it.  Serves drawing rule 5.  Reads: the exit, then the entry."""

    FILL_PAST = "fill-past"
    """A free line takes, in run order, the lane one past the highest lane of
    an earlier line it coexists with.  Serves drawing rule 4.  Reads: that
    earlier line, the first in run order where two hold that lane."""

    HAND_OVER = "hand-over"
    """A free line no earlier line coexists with takes the lane of an earlier
    line it hands over to at a shared station: on the side it arrives from,
    the lowest or highest such lane, else the latest-ordered.  In a pinned
    run a hand-over lane below the run's floor is not taken.  Serves drawing
    rule 19.  Reads: the line it hands over to."""

    RUN_FLOOR = "run-floor"
    """A free line with no earlier line to lie past or take over from takes
    the run's floor: the lowest section slot among the run's lines; in a
    pinned run, the line's own slot.  Reads: the line whose slot it is."""

    PINNED_FLOOR = "pinned-floor"
    """A pinned run's floor drops below zero as far as a pin needs to fit the
    free lines ordered before it, and no free line is moved below it."""

    BELOW_PIN = "below-pin"
    """A free line in a pinned run stays below the next pinned line it
    coexists with, a lane left for each free line between.  Serves drawing
    rule 5.  Reads: that pinned line."""

    BUNDLED_PART = "bundled-part"
    """Where bundles enter a pinned part, a pin ordered after a bundle-mate
    pinned no lower is dropped, unless a carrier's slot fixes it, and each
    free line takes its section slot among the part's lines, lifted past its
    bundle-mates laned before it and the free line before it, clamped below
    its pinned bundle-mates after it.  Serves drawing rule 5.  Reads: the
    line whose lane or slot binds it."""

    STEP_CLEAR = "step-clear"
    """A free line never takes a lane a line it coexists with holds, nor, in
    a bundled part, any lane the part has taken: it steps on past each.
    Serves drawing rule 4."""

    BREEZE = "breeze"
    """A free line never takes a lane beside a line that runs from the run's
    entry port past one of its stations where the other stops (a *breeze*):
    it steps on past both.  Serves drawing rule 11."""

    END_PIN = "end-pin"
    """A line its section pins to an end of the lane order
    (``Section.lane_ends``, which placement decides) and nothing fixes is
    *end-pinned* on each piece of it the run carries (nodes its edges join
    along the run) that it reaches wholly from the contenders that set the
    pin (``Section.lane_end_seeds``): there it takes the lane one past the
    lowest (a negative pin) or highest lane the piece's other lines hold,
    pieces sharing a node taken together, the furthest-out pin outermost and
    lines pinned as far in the order of their lanes; pieces with no other
    lines take lanes from 0 in that order.  Reads: the line holding the edge
    lane it steps past."""

    CLOSE_UP = "close-up"
    """A run's stations hold no lane none of its lines rides: the lanes
    between their outermost close up in order about its lowest pinned or
    end-pinned lane (else its lowest), lanes beyond them keeping their
    distance, where that moves no pinned or end-pinned lane: a line a
    straight seam pins never steps lanes along the straight run.  Serves
    drawing rule 19."""

    SEAMED_SIDE = "seamed-side"
    """Outside a part entered by bundles, a line riding no entry of a run
    holding a seam-pinned entry lies beside the fixed lines it is born among
    that carry on past its first station: on the side, in lanes, it heads
    for, where all of them head for the other (where it leaves the run's
    coordinate; at a flow-side exit, its nearest consumer's side, a consumer
    level with the exit no side).  Where it or one of them forks right past
    an exit, within the exit's first grid step, it heads for every branch's
    side and lies past them only when all its sides lie at or past all of
    each one's and differ.  Where it and all of them head for one side
    through one flow-side exit, it lies on the side it turns off the entry
    beyond, as :attr:`BORN_SIDE` turns off.  With no side, a line joining
    the run from an in-section source on one side takes that side of the
    fixed lines at the station it joins.  It then takes the first lane, past
    those lines on that side (below them, a lane left for each later line
    placed below the same lines), else, with no side at all, up from the
    lowest fixed lane, that no line it coexists with holds, stepping away
    from a breeze to the first free lane clear of it.  Serves drawing rules 1
    and 5.  Reads: the fixed lines it lies beside, or with no side the
    lowest fixed line."""

    RAIL = "rail"
    """A rail section's lanes are its rails, read from the rail owner's
    assignment: a station's line takes its rail's index, top rail first, and
    a port's bundle takes its lines in rail order.  Every line in a rail
    section has a rail, so a line without one is a broken lay.  Serves
    drawing rule 17."""

    JUNCTION = "junction"
    """A junction takes the lane its feeding source gives the line.  Serves
    drawing rule 5.  Reads: that source."""


@dataclass(frozen=True, slots=True)
class Step:
    """A later move of a lane or offset by *rule*, to *lane*."""

    rule: LaneRule
    lane: int
    read: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LaneWhy:
    """The rule that set a lane or offset, the ids it read, the value it gave,
    and every later move."""

    rule: LaneRule
    read: tuple[str, ...]
    lane: int
    then: tuple[Step, ...] = ()
    over: LaneWhy | None = None
    """The decision this one replaced on the same key: a fix a later rule
    dropped, or the fill an end pin overrode."""
    also: tuple[LaneWhy, ...] = ()
    """Rules that fixed the same value after this one, which it needed none
    of."""

    @property
    def final(self) -> int:
        """The value after every move."""
        return self.then[-1].lane if self.then else self.lane

    def moved(self, step: Step) -> LaneWhy:
        """This decision moved by *step*: no move to the value it holds, and a
        rule moving the value again replaces its own last move."""
        if step.lane == self.final:
            return self
        then = self.then
        if then and then[-1].rule is step.rule:
            then = then[:-1]
        return replace(self, then=(*then, step))

    def decisions(self) -> Iterator[LaneWhy]:
        """This decision, then each that agreed with it or it replaced."""
        yield self
        yield from self.also
        if self.over is not None:
            yield from self.over.decisions()
