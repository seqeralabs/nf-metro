"""The corridor record's rules, one member each.

Each :class:`VoteKind` member's docstring is the one statement of its vote;
code applying a vote cites the member.  "Serves drawing rule N" names the
numbered drawing rule of the layout's contract a rule upholds.
"""

from __future__ import annotations

from enum import Enum


class VoteKind(Enum):
    """A vote on the relation of two corridor lanes, cast at one turn."""

    TURN_TOGETHER = "turn-together"
    """Two lines turning together at one node keep the order the node holds
    them in round the corner.  Serves drawing rules 1 and 3."""

    STRAIGHT_TOGETHER = "straight-together"
    """Two lines leaving or reaching one node together straight on keep the
    order the node holds them in.  Serves drawing rules 1 and 5."""

    TURN_INSIDE = "turn-inside"
    """A run end turning toward a side strictly inside the other line's run
    lies on that side.  Serves drawing rule 1."""

    TURN_ALONG_COUNTER = "turn-along-counter"
    """A run end turning toward a side level with an end of a counter-running
    line's run, or inside it, lies on that side.  Serves drawing rules 1
    and 7."""

    MEET_RUN_END = "meet-run-end"
    """A run end meeting the other line's run end, which turns from the
    opposite side, lies on the side it turns to.  Serves drawing rule 1."""
