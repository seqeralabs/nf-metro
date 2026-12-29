"""The corridor record's rules, one member each, and the record of which one
decided.

Each :class:`VoteKind` and :class:`CorridorRule` member's docstring is the one
statement of its rule; code applying a rule cites the member.  "Serves
drawing rule N" names the numbered drawing rule of the layout's contract a
rule upholds.

Terms.  A *strip* is one lateral axis between two facing boundaries, both
travels; a *key* is one travel of a strip.  An *item* is one line's visit of a
key; *items* the rigid seat holds as one form a *lane*, and the lanes of keys
sharing one form a *channel*.  A *co-occurrence* is two entries of a strip
overlapping along it, and a *chain* the co-occurrences that hold one
relation.  A *block* is lanes of one channel and travel at lane pitch, and a
*group* the blocks linked through shared stretches of strips.

A record entry (an item's place in its key, a strip's low side, a crossing,
a lane's place in its channel and block, a block's side, an adjacent pair of
blocks in a group, or a spacing) holds a :class:`CorridorWhy` naming the
member that decided it.  A "Reads" line says what the ``read`` of that
member's entries holds; the entries of a member with none read nothing.  No
entry names ``ITEMS``, ``CHAINS``, ``LANE_JOIN``, ``BLOCK_JOIN`` or
``JOINED_BUNDLE``, which form the items, chains, lanes and blocks the entries
are about: they are statements only.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from nf_metro.layout.corridor_order import LegEnd


class VoteKind(Enum):
    """A vote on the relation of two distinct corridor items, two visits of
    one line among them, cast at one turn."""

    TURN_TOGETHER = "turn-together"
    """Two items turning together at one node keep the order the node holds
    them in round the corner.  Serves drawing rules 1 and 3."""

    STRAIGHT_TOGETHER = "straight-together"
    """Two items leaving or reaching one node together straight on keep the
    order the node holds them in.  Serves drawing rules 1 and 5."""

    TURN_INSIDE = "turn-inside"
    """A run end turning toward a side strictly inside the other item's run
    lies on that side.  Serves drawing rule 1."""

    TURN_ALONG_COUNTER = "turn-along-counter"
    """A run end turning toward a side level with an end of a counter-running
    item's run, or inside it, lies on that side.  Where two such ends are level
    with each other and their votes oppose, the node they meet at orders the
    items, not their lanes, and neither vote is counted.  Serves drawing rules
    1 and 7."""

    MEET_RUN_END = "meet-run-end"
    """A run end meeting the other item's run end, which turns from the
    opposite side, lies on the side it turns to.  Serves drawing rule 1."""


class CorridorRule(Enum):
    """A rule of the corridor record (:mod:`nf_metro.layout.corridor_order`)."""

    MAJORITY = "majority"
    """A chain takes the relation that violates the fewest of its counted
    votes.  Serves drawing rules 1 and 2."""

    TOGETHER_TIE = "together-tie"
    """Where every earlier tier is level, the votes of items turning or
    running straight on together at one node decide: a crossing there would
    sit inside their shared corner.  Serves drawing rules 1 and 3."""

    TURN_OFF_TIE = "turn-off-tie"
    """Where every earlier tier is level, the turn-off votes of each run that
    also joins inside the other item's run decide: it crosses that item once
    at either turn, and lying on the side it leaves by keeps no lane empty
    between the items that go on.  Serves drawing rule 1."""

    JOIN_TIE = "join-tie"
    """Where every earlier tier is level, the votes cast at join ends
    decide.  Serves drawing rule 1."""

    FIRST_SECTION_TIE = "first-section-tie"
    """Where every earlier tier is level, the votes of the connections whose
    source section ranks first in the section DAG decide.  Serves drawing
    rule 1."""

    PLACED_TIE = "placed-tie"
    """Where every earlier tier is level, the votes cast between
    counter-travel legs at an end standing on a placed node (a port or
    junction) decide.  Serves drawing rule 1."""

    WEIGHED = "weighed"
    """Two lanes more than one chain relates, across the keys of their
    channel, take the order their net weight gives: each item pair weighs its
    chain's margin of counted votes once, half a vote where they cancel.
    Serves drawing rules 1 and 5."""

    APART = "apart"
    """Two lanes, or two same-travel blocks, whose usable stretches lie apart
    take the order those stretches stand in, whatever the votes.  Serves
    drawing rules 4 and 6.  Reads: each one's stretch, that of the one the
    entry puts first or low leading."""

    TURNED = "turned"
    """Two runs with a turn between them, of one connection or of arms that
    leave or reach one port as one stroke, lie on the side that turn gives,
    whatever the votes: two lanes of one line in a key, or opposite-travel
    blocks whose runs leave or reach one node along one strip where their
    turns there give one side.  Serves drawing rule 1.  Reads: for blocks,
    the connections whose turns give it."""

    REST = "rest"
    """Two lanes, or two counter-travel blocks, standing in different gaps of
    one strip and not resting against one flank lie in the order of their
    gaps.  Serves drawing rule 10.  Reads: each one's gap and flank, those of
    the one the entry puts first or low leading."""

    HELD = "held"
    """Nothing relates the two directly, but the later one waited on one the
    merge placed after the earlier, through a path of relations or by being
    freed by it.  Serves drawing rule 5.  Reads: the later one, then the one
    whose placing freed it."""

    CYCLE = "cycle"
    """Where the relations cycle, the stuck merge takes next the lane whose
    relations from the lanes left weigh least, and the lines left cross
    there.  Serves drawing rule 2.  Reads: the lines left."""

    LINE_ORDER = "line-order"
    """Two lanes of different lines nothing relates lie in line declaration
    order, line id breaking an equal priority.  Reads: each lane's line and
    lowest visit."""

    VISIT = "visit"
    """Two items of one line nothing relates lie in visit order: within one
    lane by their own visits, across two lanes by each lane's lowest visit
    across the channel.  Serves drawing rule 6.  Reads: the visits
    compared."""

    LANE_SET_TIE = "lane-set-tie"
    """Two lanes of one line whose lowest visits are equal, and that nothing
    relates, keep the order their lane ids take in a set built from the
    channel's items, which can follow the items' hash order.  No ruling sets
    the order that gives.  Reads: the visits compared."""

    ROOT_TIE = "root-tie"
    """Two lanes of one line in a channel that no key order relates lie in
    the order of the index of each lane's union-find root over the record's
    keys and places.  No ruling covers this tie.  Reads: the line."""

    LOW_WEIGHED = "low-weighed"
    """Across the strips one straight run threads, the weighed relations of
    lanes of the two travels whose usable stretches overlap decide which
    travel lies low.  Serves drawing rules 5 and 7.  Reads: the lines of
    those lanes."""

    LOW_FORCED = "low-forced"
    """Lanes the seat holds apart, and connections that pass a strip, take
    one run across and pass it back (the leg that run starts from in screen
    order lies low), force which travel lies low over any relation, by their
    net.  Serves drawing rule 7.  Reads: each forced pair and turned-back
    connection, with whether it is for or against the side taken."""

    LOW_LEAD = "low-lead"
    """Where nothing weighs, the block holding the first-declared line lies
    on its own travel-left.  Reads: that line."""

    UNMET_VOTE = "unmet-vote"
    """A counted vote the order does not meet is a crossing at its corner.
    Serves drawing rule 2."""

    LINK_FLIP = "link-flip"
    """Two lines a chain link carries into the next corridor whose relation
    differs there cross at the link's corner.  Serves drawing rule 2.
    Reads: the next corridor."""

    LANES_PART = "lanes-part"
    """Where a line's lanes part or join at one node across the other line
    and the chain's parts hold opposite relations, the two lines cross
    there once.  Serves drawing rules 2 and 12.  Reads: that node."""

    LANE_FLOOR = "lane-floor"
    """A lane no earlier lane of its block shares a stretch with takes index
    0.  Serves drawing rule 4."""

    LANE_PAST = "lane-past"
    """A lane stands one index past the highest earlier lane of its block
    that shares a stretch with it, the first in channel order of equals.
    Serves drawing rules 4 and 8.  Reads: that lane's line."""

    PINNED = "pinned"
    """A block holding a lane pinned to a port is placed from the pin, against
    no side.  Serves drawing rule 16.  Reads: the pin nodes."""

    AGAINST = "against"
    """A free block whose stretch is open on one side lies against its closed
    side.  Serves drawing rule 10.  Reads: that side (``low`` or ``high``),
    then the sections bounding the block's strips there."""

    HUG = "hug"
    """A free block in a closed stretch whose runs all round boxes on one side,
    as loops or resting against that flank, lies at clearance from them.
    Serves drawing rules 9 and 21.  Reads: that side, then the sections
    bounding the block's strips there."""

    CENTRE = "centre"
    """A free block in a closed stretch whose runs round no one side centres
    in it.  Serves drawing rule 10.  Reads: the sections bounding the
    block's strips, low then high."""

    OUTSIDE_PINS = "outside-pins"
    """A free block its channel orders between two pinned blocks standing
    closer than the room it needs lies outside both, on the side of its own
    seat.  Serves drawing rule 16.  Reads: the pins."""

    CHANNEL_ORDER = "channel-order"
    """Two same-travel blocks of one channel whose stretches meet lie in the
    channel's order of their first lanes.  Serves drawing rules 4 and 5.
    Reads: those lanes' lines."""

    LOW_TRAVEL = "low-travel"
    """Two counter-travel blocks running beside each other in one strip lie
    by the strip's low side.  Serves drawing rule 7.  Reads: the strip."""

    NODE_TIE_DECLARED = "node-tie-declared"
    """Opposite-travel blocks whose runs leave or reach one node along one
    strip, where their turns give no one side, put the block of the earlier
    declared connection there low, over turns giving both sides.  Reads:
    that connection, then those turns' connections."""

    THROUGH = "through"
    """Two blocks at one node that the statements already made order through
    other blocks keep that order.  Serves drawing rule 5."""

    JOG = "jog"
    """A jog's run, carrying one connection between two of its legs in one
    gap or band, stands the blocks holding them twice the curve radius apart,
    the block it leaves from low where the run heads to higher coordinates.
    Serves drawing rule 3.  Reads: the connection."""

    MEETING_TURN = "meeting-turn"
    """Where a run of one block ends at the gap point a run of the other
    starts from, both turning there, the ending block lies on the side it
    turns to.  Serves drawing rule 1."""

    PAST_EACH_OTHER = "past-each-other"
    """Opposite-travel blocks whose lines turn past each other at one place
    put the block of the first-declared connection low.  Serves drawing rule
    1."""

    ROOM = "room"
    """Two walled blocks a meeting orders, owing one spacing whichever lies
    low, put the one whose room has the lower middle low, over the meeting's
    rule.  Serves drawing rule 10."""

    OWN_SEAT = "own-seat"
    """Two blocks a meeting orders whose own seats stand apart take the order
    of those seats, over the meeting's rule, and the placed seats must keep
    it.  Serves drawing rule 10."""

    SPAN_MIDDLE = "span-middle"
    """Blocks no statement orders lie by the middles of their stretches, then
    by their index."""

    BUNDLE = "bundle"
    """Neighbouring blocks stand B apart.  Serves drawing rule 8."""

    OWN_STROKES = "own-strokes"
    """Same-travel blocks sharing a line stand twice the curve radius apart,
    and past the clearance within which one line's two strokes read as a
    split.  Serves drawing rules 3 and 6.  Reads: the shared lines."""

    OWN_RETURN = "own-return"
    """Counter-travel blocks sharing a line stand far enough apart for its
    return leg to clear the turn it came out of.  Serves drawing rule 7.
    Reads: the line."""

    RUNWAY = "runway"
    """Counter-travel blocks where one line's leg in one joins a straight its
    leg in the other leaves after it stand far enough apart for both corners,
    twice the curve radius.  Serves drawing rule 3.  Reads: the line."""

    CORNER = "corner"
    """Blocks where one crosses or passes the other's turn, or one ends where
    the other starts and their turns there do not face away, stand a corner
    radius past B.  Serves drawing rule 3."""

    FORK = "fork"
    """Two walled blocks leaving or reaching one node from both sides and
    sharing no stretch owe each other nothing.  Serves drawing rule 10."""

    ONE_FAN = "one-fan"
    """The two sides of one fork's fan turn in one column and owe each other
    nothing.  Serves drawing rule 18."""

    ITEMS = "items"
    """A line's entries in one key that overlap or touch, do not part again
    and hold one lane form one item; its other stretches there are further
    visits."""

    CHAINS = "chains"
    """An item pair's co-occurrences in one strip, linked to the pair's
    co-occurrence in the next corridor both enter where only that pair enters
    it, hold one relation as one chain."""

    LANE_JOIN = "lane-join"
    """A merge branch whose last run holds a sibling's lane shares that lane.
    Serves drawing rule 12."""

    BLOCK_JOIN = "block-join"
    """Lanes that may lie together join one block strongest pair first, where
    the joined lanes still lie as one block and break no channel order.
    Serves drawing rules 6 and 8."""

    JOINED_BUNDLE = "joined-bundle"
    """Neighbouring blocks reaching one port together lie one pitch apart
    where every offset they hold is long enough to nest both corners.
    Serves drawing rule 3."""


class VoteRead(NamedTuple):
    """One vote a decision counted: its kind, whether it was cast for the
    relation decided, and the leg end it was cast at."""

    kind: VoteKind
    agrees: bool
    end: LegEnd


@dataclass(frozen=True, slots=True)
class CorridorWhy:
    """The rule that decided one record entry and what it read."""

    rule: CorridorRule
    read: tuple[str, ...] = ()
    votes: tuple[VoteRead, ...] = ()
    """The votes the rule counted, in the order they were cast."""
    over: tuple[CorridorRule, ...] = ()
    """The other rules in play where this one decided: the earlier tiers
    that were level, the relations a forced order or a stall erased, the
    rules of the chains a weighed low side outweighed, the rule a seat or
    room overrode, or a later statement of the same order."""
    by: tuple[CorridorWhy, ...] = ()
    """The decisions this one rests on: the channel order between two blocks'
    first lanes, a strip's low side, or the chains whose relations a weighed
    low side counted for the side it takes."""
