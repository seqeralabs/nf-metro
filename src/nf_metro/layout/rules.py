"""The drawing rules every layout keeps, and the one way a plan chooses by them.

:class:`Rule` names each drawing rule by its number.  A planner choosing among
candidates states its choice as :func:`decide`: the hard rules a candidate must
keep, then the ranking among those that keep them, earlier criteria first.
The :class:`Decision` names the criterion that separated the winner, so the
plan records which rule chose, not only what was chosen.  A check that guards
a rule names it in its registry entry (``GuardSpec.rule``).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import IntEnum
from typing import Any, Generic, TypeVar


class Rule(IntEnum):
    """A drawing rule, valued by its number."""

    NO_AVOIDABLE_CROSSING = 1
    """No avoidable crossing; an unavoidable one goes on a straight, never at
    a corner."""
    FORCED_CROSSING_RECORDED = 2
    """A crossing the plan forces is recorded, and every consumer accepts
    exactly the recorded crossings."""
    FORMED_CURVES = 3
    """Every direction change is a formed curve with a full-radius runway;
    a bundle's corners nest concentrically; a single line's corner takes the
    base radius."""
    OWN_LANES = 4
    """Lines land on their own lanes and keep one lane along a run; order is
    decided at the fork."""
    BUNDLE_ORDER_ACROSS_SEAM = 5
    """Bundle order never changes across a section boundary."""
    ONE_PATH_PER_LINE = 6
    """A line is never drawn twice in one bundle, nor has two paths in one
    grid row."""
    NO_OPPOSITE_BUNDLES = 7
    """Opposite-running lines are never bundled."""
    STEADY_PITCH = 8
    """Bundle lines keep one pitch through a descent; none diverges or kinks
    for no reason."""
    NO_CROSSING_OWN_SECTION = 9
    """A route never crosses a section to reach that section's far-side port."""
    CORRIDOR_FROM_STRUCTURE = 10
    """A corridor is chosen from structure: fewest bends, then shortest, among
    corridors that cross no other section."""
    STATION_PILL_SPANS_LINES = 11
    """A station pill spans every line that stops there; no line passes
    through a station it does not serve."""
    SAME_COLOUR_JOIN_EARLY = 12
    """Same-colour routes to one destination join where they first meet."""
    TB_IS_ROTATED_LR = 13
    """TB/BT is LR/RL rotated."""
    BYPASS_WHOLE_GRID_UNITS = 14
    """Bypasses move in whole grid units."""
    NO_STATION_AS_ELBOW = 15
    """A perpendicular port never shares its coordinate with an internal
    station."""
    PLANNED_LANES = 16
    """The section box follows ``row_align``; a line's lane comes from the
    lane plan."""
    RAILS_ARE_LANES = 17
    """A rail section's lanes are its rails."""
    FAN_DESCENT_IS_GAP_SLOT = 18
    """A fan descent's column inside a gap is a gap slot of the lane plan."""
    COMPACT_OFFSETS = 19
    """Compact offsets mean the lane plan's lane reuse."""
    PLAN_TIME_OVER_RENDER_TIME = 20
    """A plan-time rule, never a render-time patch."""
    SAME_LINE_PASS_OWN_LOOP = 21
    """A same-line pass the graph encodes is drawn as its own loop."""


C = TypeVar("C")


@dataclass(frozen=True)
class Hard(Generic[C]):
    """A rule every chosen candidate keeps."""

    rule: Rule
    holds: Callable[[C], bool]


@dataclass(frozen=True)
class Rank(Generic[C]):
    """One ranking criterion: the smaller key is better."""

    name: str
    key: Callable[[C], Any]
    rule: Rule | None = None
    """The drawing rule the criterion serves; ``None`` for a convention."""


@dataclass(frozen=True)
class Decision(Generic[C]):
    choice: C | None
    """``None`` when no candidate keeps every hard rule."""
    decided_by: Rank[C] | None = None
    """The first criterion that separates :attr:`choice` from every other
    candidate keeping the hard rules; ``None`` when it was the only one, or
    when no criterion separates it."""


def decide(
    candidates: Sequence[C],
    hard: Sequence[Hard[C]],
    rank: Sequence[Rank[C]],
) -> Decision[C]:
    """The best of *candidates* keeping every *hard* rule, ranked by *rank*
    lexicographically; ties beyond the last criterion keep the earliest."""
    feasible = [c for c in candidates if all(h.holds(c) for h in hard)]
    if not feasible:
        return Decision(None)
    keys = [tuple(r.key(c) for r in rank) for c in feasible]
    best = min(range(len(feasible)), key=keys.__getitem__)
    rivals = [k for i, k in enumerate(keys) if i != best]
    for depth, criterion in enumerate(rank, 1):
        if all(k[:depth] != keys[best][:depth] for k in rivals):
            return Decision(feasible[best], criterion if rivals else None)
    return Decision(feasible[best])
