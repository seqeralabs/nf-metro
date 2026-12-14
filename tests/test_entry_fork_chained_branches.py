"""An entry port's two successors that form one chain are not a symmetric fork.

In reportho's Report section the main line enters at ``dump_params`` and runs on
to ``generate_reports``, while the report line enters straight at
``generate_reports``.  Both stations follow the entry port and both reach
``multiqc``, but one reaches the other: they are one chain the report line
skips into, so the entry-fork snap leaves their rows alone.
"""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph
from nf_metro.layout import engine
from nf_metro.layout.phases import fan_bundles
from nf_metro.parser.model import MetroGraph

REPORT_HO = Path(__file__).parent / "fixtures" / "route_reservations" / "reportho.metro"
CHAIN = ("dump_params", "generate_reports")


def _layout() -> MetroGraph:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return prepare_graph(REPORT_HO.read_text(), source_dir=str(REPORT_HO.parent))


def test_entry_fork_snap_leaves_a_chained_pair_in_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = engine.snap_entry_fork_branches
    moves: list[dict[str, tuple[float, float]]] = []

    def spy(graph: MetroGraph, seat, section_y_padding: float) -> None:
        before = {sid: graph.stations[sid].y for sid in CHAIN}
        real(graph, seat, section_y_padding)
        moves.append({sid: (before[sid], graph.stations[sid].y) for sid in CHAIN})

    monkeypatch.setattr(engine, "snap_entry_fork_branches", spy)
    graph = _layout()

    section = graph.sections["report"]
    assert fan_bundles._branches_reconverge(graph, section, *CHAIN)
    assert moves
    for move in moves:
        for sid, (y0, y1) in move.items():
            assert y1 == pytest.approx(y0), sid


def test_chained_pair_keeps_separate_rows() -> None:
    graph = _layout()
    ys = [graph.stations[sid].y for sid in CHAIN]
    assert abs(ys[0] - ys[1]) > 1.0
    assert not graph.half_grid_station_ids & set(CHAIN)
