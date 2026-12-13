"""Where a 2-branch symfan centres under ``center_ports`` (Stage 6.3).

A hubless fan in a section with no exit port, whose entry feeds both branches
and whose branches never reconverge, keeps its arms: the entry stays level with
the arm it runs into.  A section with an exit port centres the arms on its
ports.  A fan whose branches
form a full-bundle column the Stage 4.8 close centred keeps the close's
placement.
"""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph
from nf_metro.layout import engine
from nf_metro.parser.model import MetroGraph

ROOT = Path(__file__).resolve().parent.parent
TOL = 0.5


def _layout(rel: str) -> MetroGraph:
    path = ROOT / rel
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return prepare_graph(path.read_text(), source_dir=str(path.parent))


@pytest.mark.parametrize(
    "rel",
    [
        "examples/genomic_pipeline.mmd",
        "tests/fixtures/regressions/stacked_collector_fanin.mmd",
    ],
)
def test_entry_fed_fan_without_an_exit_keeps_its_arms(rel: str) -> None:
    graph = _layout(rel)
    entry = graph.stations["reporting__entry_left"].y
    upper, lower = (graph.stations[s].y for s in ("multiqc", "snpsift_to_vcf"))

    assert graph.sections["reporting"].exit_ports == []
    assert abs((lower - upper) - 40.0) < TOL
    assert abs(entry - upper) < TOL, (entry, upper, lower)


def test_fan_in_a_section_with_an_exit_centres_on_its_ports() -> None:
    graph = _layout("examples/topologies/packed_cell_right_exit_left_entry_wrap.mmd")
    ys = sorted(graph.stations[s].y for s in ("fastp", "fastplong"))
    midpoint = (ys[0] + ys[1]) / 2.0

    assert graph.sections["prep"].exit_ports
    assert abs((ys[1] - ys[0]) - 58.4) < TOL
    for port in ("prep__entry_left", "prep__exit_right"):
        assert abs(graph.stations[port].y - midpoint) < TOL, (port, ys)


def test_close_centred_fan_keeps_the_close_placement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_centre = engine._centre_full_bundle_columns
    real_symfan = engine._apply_half_grid_2branch_symfan
    centred: set[str] = set()
    moved: list[tuple[str, float, float]] = []

    def centre(graph: MetroGraph, y_spacing: float):
        result = real_centre(graph, y_spacing)
        centred.clear()
        centred.update(sid for _y, ids in result.values() for sid in ids)
        return result

    def symfan(graph: MetroGraph, *args: object, **kwargs: object) -> None:
        before = {sid: graph.stations[sid].y for sid in centred}
        real_symfan(graph, *args, **kwargs)
        moved.extend(
            (sid, y, graph.stations[sid].y)
            for sid, y in before.items()
            if abs(graph.stations[sid].y - y) > TOL
        )

    monkeypatch.setattr(engine, "_centre_full_bundle_columns", centre)
    monkeypatch.setattr(engine, "_apply_half_grid_2branch_symfan", symfan)
    _layout("examples/topologies/internal_source_equal_sibling_2fan.mmd")

    assert centred
    assert not moved
