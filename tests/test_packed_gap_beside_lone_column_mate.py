"""A run in the gap between packed cell-mates, where it passes a section
standing alone in another row of their column, lies in the corridor on that
section's open side: beside it only where it is level with it."""

from __future__ import annotations

from nf_metro.layout.corridor_membership import MARGIN, Grid

CELLS = {
    "lone": ((0, 0), (0, 0), True),
    "a": ((0, 0), (1, 1), True),
    "b": ((0, 0), (1, 1), True),
    "c": ((0, 0), (1, 1), True),
}
PACKS = {(0, 1): ("a", "b", "c")}
BETWEEN_B_AND_C = ("pgap", 0, 1, 2)


def test_a_packed_gap_run_passes_a_lone_column_mate_on_its_open_side() -> None:
    grid = Grid(CELLS, PACKS)
    assert grid.facing("x", BETWEEN_B_AND_C, 0) == (("lone",), MARGIN)


def test_a_right_hung_column_mate_is_passed_on_its_left() -> None:
    grid = Grid(CELLS, PACKS, leftward={"lone"})
    assert grid.facing("x", BETWEEN_B_AND_C, 0) == (MARGIN, ("lone",))


def test_the_run_stands_between_its_mates_in_their_own_row() -> None:
    grid = Grid(CELLS, PACKS)
    assert grid.facing("x", BETWEEN_B_AND_C, 1) == (("b",), ("c",))
