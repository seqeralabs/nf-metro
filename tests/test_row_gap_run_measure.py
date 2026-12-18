"""One measure decides what a row gap owes the wrap runs crossing it.

Stage 1.3 reads it across whole rows, before any route exists; Stage 6.13 and
the row-gap clearance measure read the boxes each run passes under.  Both key a
row-spanning box on the row it ends in, so the path reading is a subset of the
whole-row one and never asks a gap for more than the whole rows would.
"""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph
from nf_metro.layout.phases.bbox import measure_row_gap_clearance
from nf_metro.layout.section_placement import run_gap_shortfalls
from nf_metro.parser.model import Section

ROOT = Path(__file__).parents[1]

WRAP_RUN_MAPS = (
    "examples/topologies/straddling_fanout_junction.mmd",
    "tests/fixtures/group_band_over_row_corridor.mmd",
    "examples/topologies/bypass_left_entry_colspan_intervener.mmd",
    "examples/topologies/around_section_below.mmd",
)


def _top(section: Section) -> float:
    return section.bbox_y


def _bottom(section: Section) -> float:
    return section.bbox_y + section.bbox_h


def _laid_out(path: str):
    source = ROOT / path
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return prepare_graph(source.read_text(), source_dir=str(source.parent))


@pytest.mark.parametrize("path", WRAP_RUN_MAPS, ids=lambda p: Path(p).stem)
def test_the_path_reading_asks_no_more_than_the_whole_rows(path: str) -> None:
    graph = _laid_out(path)
    whole = run_gap_shortfalls(graph, _top, _bottom, path_known=False)
    along = run_gap_shortfalls(graph, _top, _bottom, path_known=True)
    assert whole, "the map hosts no wrap run, so it witnesses nothing"
    for row, shortfall in along.items():
        assert shortfall.deficit <= whole[row].deficit + 1e-9


@pytest.mark.parametrize("path", WRAP_RUN_MAPS, ids=lambda p: Path(p).stem)
def test_a_laid_out_gap_owes_its_wrap_runs_nothing(path: str) -> None:
    graph = _laid_out(path)
    owed = {
        demand.boundary: demand.deficit
        for demand in measure_row_gap_clearance(graph, 0.0)
        if "wrap run" in demand.description
    }
    assert not owed
