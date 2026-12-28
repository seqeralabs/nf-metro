"""The corridor stage's one widening of each grid boundary, as a placement
reads it, refused by a planted halving of the widening."""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Any

import pytest

import nf_metro.layout.corridor_order as corridor_order
import nf_metro.layout.envelope_settlement as envelope_settlement
from nf_metro.api import prepare_graph

ROOT = Path(__file__).resolve().parent.parent
GENOMEASSEMBLY = ROOT / "examples" / "genomeassembly.mmd"


@pytest.mark.parametrize(
    "path",
    (
        ROOT / "examples" / "topologies" / "convergence_fold_diamond.mmd",
        GENOMEASSEMBLY,
    ),
    ids=lambda path: path.stem,
)
def test_one_widening_per_boundary_leaves_no_gap_short(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The corridor stage widens each boundary once, in grid order, by what its
    seat groups are short of: a widening moves no limit another boundary of
    its axis was measured on, so afterwards no boundary is short at all.
    Half the widening leaves a gap short, or a group with no layout."""

    def residuals() -> tuple[list[float], list[float]]:
        calls: list[tuple[Any, ...]] = []
        widenings: list[float] = []
        need = corridor_order.gap_need

        def recording(
            seats: Any, boxes: Any, lanes: Any, axis: str, after: Any
        ) -> float:
            calls.append((seats, boxes, lanes, axis, after))
            amount = need(seats, boxes, lanes, axis, after)
            widenings.append(amount)
            return amount

        with monkeypatch.context() as spying:
            spying.setattr(corridor_order, "gap_need", recording)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                prepare_graph(path.read_text(), source_dir=str(path.parent))
        return widenings, [need(*call) for call in calls]

    widenings, left = residuals()
    assert any(amount > 0 for amount in widenings), path.stem
    assert all(amount <= 0.01 for amount in left), left

    quantised = envelope_settlement.quantised_allocation
    with monkeypatch.context() as planted:
        planted.setattr(
            envelope_settlement,
            "quantised_allocation",
            lambda amount: quantised(amount / 2),
        )
        try:
            _widenings, short = residuals()
        except corridor_order.SeatError:
            return
    assert any(amount > 0.01 for amount in short)
