"""The corridor plan: each inter-section connection's corridor path.

A layout decides in two stages.  The lane plan
(:mod:`nf_metro.layout.lane_plan`) is decided at the close of stage 6.12; the
corridor plan is decided once, at :data:`CORRIDOR_STAGE`, which closes each
positioning pass after its last placement stage and before anything routes.
Its decider,
:func:`~nf_metro.layout.routing.inter_section_handlers.decide_corridor_paths`,
reads that placement, the lane plan and the fan plans, which it never writes.

Each connection's :class:`CorridorPath` names its dispatch family and, where
the family's handler reaches its entry through more than one corridor, the
:class:`CorridorShape` it takes.  A branch of a junction fan also names, per
horizontal travel, whether it turns through its fan's shared corner column.
Dispatch and every handler, emission and planning alike, read the path;
nothing chooses it again.  Reading it before the decision raises
:class:`CorridorPlanNotDecided`.  Each positioning pass starts without one, as
it starts without a lane plan.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import TYPE_CHECKING, Self

if TYPE_CHECKING:
    from nf_metro.layout.routing.common import Direction
    from nf_metro.layout.routing.families import RouteFamilyId
    from nf_metro.parser.model import Edge, MetroGraph

EdgeKey = tuple[str, str, str]


class CorridorShape(str, Enum):
    """The corridor a family's handler takes where it has more than one.

    Each choice names its options explicitly, so a handler reading a path that
    holds no option of its choice fails rather than taking a default.
    """

    # A RIGHT entry reached from a row above.
    LEFT_EXIT_STEP = "left_exit_step"
    DROP_IN = "drop_in"
    GAP_ABOVE = "gap_above"
    AROUND_BELOW = "around_below"
    # A LEFT entry reached from its right (with GAP_ABOVE, BELOW and
    # BELOW_PAST_STACK).
    LEFT_EXIT_DROP = "left_exit_drop"
    WRAP = "wrap"
    CORRIDOR = "corridor"
    BAND_HOP = "band_hop"
    # A packed same-row bypass, before the LEFT-entry shapes.
    HANDOFF = "handoff"
    OVER_TOP = "over_top"
    # A bypass boxed in by a cell-mate.
    CELLMATE_GAP = "cellmate_gap"
    U_BYPASS = "u_bypass"
    # A cross-row RIGHT entry wrap (with DROP_IN).
    STAGED_WRAP = "staged_wrap"
    # A perpendicular exit: dropping straight into a column-aligned trunk, or
    # going up and over into a perpendicular entry.
    ALIGNED_DROP = "aligned_drop"
    ENTRY_SIDE_CROSSING = "entry_side_crossing"
    STRAIGHT_IN = "straight_in"
    # A perpendicular entry: rising past its target box from beyond the box's
    # far side, traversing a junction fan branch's source Y beside an aligned
    # sibling's drop, or neither.
    RISER_RIGHT = "riser_right"
    RISER_LEFT = "riser_left"
    SIDE_FAN_TRAVERSE = "side_fan_traverse"
    NO_RISER = "no_riser"
    # A loop below the target row: its descent beside the source, or past a
    # box stacked below the source.
    BELOW = "below"
    BELOW_PAST_STACK = "below_past_stack"
    # A junction fan branch turning, along one horizontal travel, through the
    # fan's shared corner column or beside its source.
    FAN_CORNER = "fan_corner"
    BESIDE_SOURCE = "beside_source"


@dataclass(frozen=True)
class CorridorPath:
    """One connection's decided family and, where it chooses, its corridor.

    ``fan_turns`` is set for a branch of a junction fan only: per horizontal
    travel, :attr:`CorridorShape.FAN_CORNER` or
    :attr:`CorridorShape.BESIDE_SOURCE`.
    """

    family: RouteFamilyId
    shape: CorridorShape | None = None
    fan_turns: Mapping[Direction, CorridorShape] | None = None


@dataclass(frozen=True)
class CorridorPlan:
    """Every inter-section connection's :class:`CorridorPath`."""

    paths: Mapping[EdgeKey, CorridorPath]

    def __post_init__(self) -> None:
        object.__setattr__(self, "paths", MappingProxyType(dict(self.paths)))

    def __deepcopy__(self, memo: dict[int, object]) -> Self:
        del memo
        return self


class CorridorPlanNotDecided(RuntimeError):
    """A corridor path is read before its layout decides it.

    Every broad ``except Exception`` that guards a routing call re-raises it:
    a read before the decision is a defect in the stage order, never a
    routing failure to tolerate.
    """


def start_corridor_plan(graph: MetroGraph) -> None:
    """Forget the previous pass's paths: this pass decides its own.

    Rebinds, never mutates: a deep copy of the graph shares the plan object.
    """
    graph._corridor_plan = None


def corridor_path(graph: MetroGraph, edge: Edge) -> CorridorPath:
    """*edge*'s decided path; reading it before the decision raises
    :class:`CorridorPlanNotDecided`."""
    plan = graph._corridor_plan
    if plan is None:
        raise CorridorPlanNotDecided(
            f"the corridor path of {edge.source} -> {edge.target} "
            f"({edge.line_id}) is read before its layout decides it"
        )
    return plan.paths[(edge.source, edge.target, edge.line_id)]


def decided_shape(
    graph: MetroGraph, edge: Edge, options: frozenset[CorridorShape]
) -> CorridorShape:
    """The corridor *edge*'s path takes among one choice's *options*."""
    shape = corridor_path(graph, edge).shape
    if shape not in options:
        raise CorridorPlanNotDecided(
            f"{edge.source} -> {edge.target} ({edge.line_id}) holds no corridor "
            f"among {sorted(option.value for option in options)}: {shape}"
        )
    return shape


def turns_at_fan_corner(graph: MetroGraph, edge: Edge, travel: Direction) -> bool:
    """Whether junction-fan branch *edge* turns, travelling *travel*, through
    its fan's shared corner column rather than beside its source."""
    turns = corridor_path(graph, edge).fan_turns
    if turns is None:
        raise CorridorPlanNotDecided(
            f"{edge.source} -> {edge.target} ({edge.line_id}) is no junction "
            "fan branch of the decided plan"
        )
    return turns[travel] is CorridorShape.FAN_CORNER
