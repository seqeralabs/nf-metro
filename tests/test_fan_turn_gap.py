"""The arms of a fork that turn off its lead turn in one gap, as far from the
source as every one of them can run on; a line that has its lead alone turns
where its own run pattern states.  Read from the corridor record."""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph
from nf_metro.layout.corridor_order import CorridorRecord
from nf_metro.parser.model import FORK_JUNCTION_PREFIX

ROOT = Path(__file__).parents[1]
CANVAS_DATA = Path(__file__).parent / "data" / "canvas_placement"

# Each fan witness with the column gap its fork's arms turn in: the gap before
# the section that stands in the fork's row, or before the target of the arm
# whose target stands before that section.
FAN_GAPS = {
    "bypass_split_lr_fan_beyond": 2,
    "bypass_split_lr_fan_top_beyond": 2,
    "bypass_split_lr_fan_top_under": 2,
    "bypass_split_lr_fan_target_before": 1,
    "bypass_split_rl_fan_beyond": 2,
    "bypass_split_rl_fan_top_under": 2,
    "bypass_split_rl_fan_target_before": 3,
}


def _record(path: Path) -> CorridorRecord:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    plan = graph._corridor_plan
    assert plan is not None and plan.record is not None
    return plan.record


def _fork_risers(record: CorridorRecord) -> dict[tuple[str, str, str], object]:
    """The position of the first riser of each fork arm that has one."""
    return {
        edge: runs[1].lateral
        for edge, runs in record.runs.items()
        if edge[0].startswith(FORK_JUNCTION_PREFIX)
        and len(runs) > 1
        and runs[1].axis == "x"
    }


@pytest.mark.parametrize(("stem", "gap"), FAN_GAPS.items(), ids=list(FAN_GAPS))
def test_the_arms_of_a_fork_turn_off_its_lead_in_one_gap(stem: str, gap: int) -> None:
    risers = _fork_risers(_record(CANVAS_DATA / f"{stem}.mmd"))
    assert len(risers) >= 2
    assert set(risers.values()) == {("gap", gap)}, risers


def test_a_fork_of_one_line_turns_beside_its_source() -> None:
    record = _record(ROOT / "examples" / "topologies" / "opposing_return_row_pair.mmd")
    risers = _fork_risers(record)
    assert set(risers.values()) == {("gap", 2)}, risers
    (edge,) = risers
    assert edge[2] == "main"


@pytest.mark.parametrize(
    "stem",
    [
        "bypass_split_lr_fan_beyond",
        "bypass_split_lr_fan_top_beyond",
        "bypass_split_lr_fan_top_under",
        "bypass_split_lr_fan_target_before",
    ],
)
def test_the_two_sides_of_a_fan_owe_each_other_no_spacing(stem: str) -> None:
    record = _record(CANVAS_DATA / f"{stem}.mmd")
    risers = _fork_risers(record)
    found = 0
    for group in record.seats.groups:
        fan = [
            n
            for n, block in enumerate(group.blocks)
            if any(
                edge in risers and leg in record.run_legs(edge, 1)
                for lane in block.lanes
                for edge, leg in lane.legs
            )
        ]
        for low, high, owed in group.spacings:
            if low in fan and high in fan:
                found += 1
                assert owed == 0.0, (low, high, owed)
    assert found == 1
