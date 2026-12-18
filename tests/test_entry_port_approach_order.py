"""A multi-feeder flow-side entry deals its lanes in the order its feeders approach.

Each fixture is a generated map whose side entry port is fed by two or more
stations whose lines interleave in the port's lane order.  Left in that order,
the feeders' risers can cross on their way in, and on the first three maps the
corridor-cohort compile then has no feasible seating, so the render aborts.
The rest pin the cases where re-dealing a port's lanes would do harm.
"""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Any

import cohort_shadow_oracle
import pytest

from nf_metro.api import render_string
from nf_metro.render import svg

REGRESSIONS = Path(__file__).parent / "fixtures" / "regressions"

_APPROACH_ORDERED = [
    pytest.param(
        "approach_order_coincident_corners.mmd",
        "z3__entry_left",
        ("m2", "m0", "m1"),
        id="coincident-corner-cohort",
    ),
]


def _render_offsets(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    layout_options: dict[str, Any] | None = None,
    aborts: type[Exception] | None = None,
) -> dict[tuple[str, str], float]:
    """Render *path* and return the station offsets the drawing used.

    A map that aborts later in the render with *aborts* still gives the offsets
    its layout phases settled on.
    """
    seen: dict[str, Any] = {}
    compute = svg.compute_station_offsets

    def capture(*args: Any, **kwargs: Any) -> dict[tuple[str, str], float]:
        seen["offsets"] = offsets = compute(*args, **kwargs)
        return offsets

    monkeypatch.setattr(svg, "compute_station_offsets", capture)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            render_string(
                path.read_text(),
                layout_options=layout_options,
                source_dir=str(path.parent),
            )
        except Exception as exc:
            if aborts is None or not isinstance(exc, aborts):
                raise
    return seen["offsets"]


# A port keeps its lanes where its feeders do not interleave, where risers
# tied on one leg keep their incoming relative order, where a multi-line
# feeder's bundle would be reordered or turned over, where a feeder is drawn
# off the lane its offset names, or where carrying the re-deal on would cross
# lines between the stations it reaches or sit a line between the lanes of a
# station it skips.
_KEPT_ORDER = [
    pytest.param(
        "approach_order_tied_risers.mmd",
        "sec5__entry_right",
        ("l1", "l2", "l0", "l3"),
        id="tied-risers-keep-their-order",
    ),
    pytest.param(
        "approach_order_feeders_not_interleaved.mmd",
        "sec3__entry_bottom",
        ("l3", "l2"),
        id="feeders-do-not-interleave",
    ),
    pytest.param(
        "approach_order_multi_line_feeder.mmd",
        "z2__entry_left",
        ("m1", "m2"),
        id="multi-line-feeder-keeps-its-order",
    ),
    pytest.param(
        "approach_order_carry_sandwich.mmd",
        "sec2__entry_left",
        ("l0", "l2", "l1"),
        id="carry-would-sandwich-a-skipping-line",
    ),
]


@pytest.mark.parametrize(
    ("fixture", "port_id", "order"), _APPROACH_ORDERED + _KEPT_ORDER
)
def test_side_entry_lane_order(
    monkeypatch: pytest.MonkeyPatch,
    fixture: str,
    port_id: str,
    order: tuple[str, ...],
) -> None:
    offsets = _render_offsets(monkeypatch, REGRESSIONS / fixture)

    lanes = [offsets[(port_id, lid)] for lid in order]
    assert lanes == sorted(set(lanes)), dict(zip(order, lanes))


def test_junction_feeder_lanes_are_not_narrowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A junction's corners are sized for the spread it feeds, so packing its
    lines closer at the port would bend them through non-concentric corners."""
    _render_offsets(monkeypatch, REGRESSIONS / "approach_order_junction_gap.mmd")


def test_coincident_corner_cohort_is_drawn_as_planned() -> None:
    """Zone 2's exit sits on its carrier and rises into Zone 3 in the seam while
    junction 6's m0 and m1 rise beside it into the same entry; the
    corridor-cohort patch that moves those risers is drawn exactly as planned,
    every owned point and sized radius."""
    path = REGRESSIONS / "approach_order_coincident_corners.mmd"

    assert cohort_shadow_oracle.shadow_failure(path) is None
