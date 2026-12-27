"""Layout engine for metro map positioning."""

from nf_metro.errors import PlanError
from nf_metro.layout.engine import (
    BackwardFlowError,
    FoldThresholdError,
    MixedEntryDirectionError,
    PhaseInvariantError,
    SettledRouteValidationError,
    compute_layout,
    compute_min_y_spacing,
)

#: How a layout declines a map that parsed: a failed engine self-check, or a
#: plan that cannot decide.
LAYOUT_REFUSALS = (PhaseInvariantError, PlanError)

__all__ = [
    "LAYOUT_REFUSALS",
    "BackwardFlowError",
    "FoldThresholdError",
    "MixedEntryDirectionError",
    "PhaseInvariantError",
    "PlanError",
    "SettledRouteValidationError",
    "compute_layout",
    "compute_min_y_spacing",
]
