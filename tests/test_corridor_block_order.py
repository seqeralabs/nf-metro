"""The order the corridor stage gives the blocks of one strip."""

from __future__ import annotations

from test_continuation_tracks import _transition_graph


def test_a_free_block_lies_outside_two_pins_that_leave_it_no_room() -> None:
    """Two lines leave one port a lane pitch apart and one of them comes back
    along the same strip; its free lane is seated beside the pinned pair, not
    between them."""
    graph = _transition_graph("BT")
    plan = graph._corridor_plan
    assert plan is not None and plan.record is not None
    pinned = [
        [lane.pin is not None for block in group.blocks for lane in block.lanes]
        for group in plan.record.seats.groups
    ]
    mixed = [flags for flags in pinned if any(flags) and not all(flags)]
    assert mixed
    for flags in mixed:
        held = [i for i, flag in enumerate(flags) if flag]
        assert held == list(range(held[0], held[-1] + 1)), flags
