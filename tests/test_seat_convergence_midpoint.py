"""The Stage 4.8 seat puts a convergence port on its seated sources' midpoint.

A LEFT/RIGHT port that several in-section stations converge on (or, under
``center_ports``, an entry port that fans to several) sits on the midpoint of
those stations, and a centred full-bundle column moves with the port anchor it
was centred on.  A planned fan's centreline port is the plan's, so no stage
after the close moves it.
"""

from __future__ import annotations

import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from nf_metro.api import prepare_graph
from nf_metro.layout import engine
from nf_metro.layout.phases._common import _section_lr_port_anchor_y
from nf_metro.layout.phases.fan_bundles import (
    _convergence_source_ys,
    _entry_fan_centre_ports,
)
from nf_metro.parser.model import MetroGraph

ROOT = Path(__file__).resolve().parent.parent
TOL = 0.5
CORRIDOR = "tests/fixtures/curve_invariant_repros/riboseq_inter_row_corridor.mmd"


def _layout(rel: str) -> MetroGraph:
    path = ROOT / rel
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return prepare_graph(path.read_text(), source_dir=str(path.parent))


def _midpoint(graph: MetroGraph, ids: list[str]) -> float:
    ys = [graph.stations[sid].y for sid in ids]
    return (max(ys) + min(ys)) / 2.0


def test_exit_takes_the_midpoint_of_its_converging_sources() -> None:
    graph = _layout("examples/topologies/exit_row_sibling_branches.mmd")
    sources = _convergence_source_ys(graph)["s1__exit_right"]

    assert len(sources) >= 2
    assert abs(graph.stations["s1__exit_right"].y - _midpoint(graph, sources)) < TOL


def test_entry_fan_port_takes_the_midpoint_of_its_targets() -> None:
    graph = _layout(CORRIDOR)
    targets = _entry_fan_centre_ports(graph)["orf_calling__entry_left"]

    assert len(targets) >= 2
    port_y = graph.stations["orf_calling__entry_left"].y
    assert abs(port_y - _midpoint(graph, targets)) < TOL


@contextmanager
def _column_offsets(monkeypatch: pytest.MonkeyPatch) -> Iterator[list]:
    """Each centred column's offset from its port anchor, after the centring
    and after the seat, on every pass."""
    records: list[tuple[str, float, float]] = []
    centred: dict[str, tuple[float, list[str]]] = {}
    real_centre = engine._centre_full_bundle_columns
    real_seat = engine._seat_row_anchors

    def offset(graph: MetroGraph, sec_id: str, ids: list[str]) -> float:
        anchor = _section_lr_port_anchor_y(graph, graph.sections[sec_id])
        assert anchor is not None
        return graph.stations[ids[0]].y - anchor

    def centre(graph: MetroGraph, y_spacing: float):
        result = real_centre(graph, y_spacing)
        centred.clear()
        centred.update(
            {sid: (offset(graph, sid, ids), ids) for sid, (_y, ids) in result.items()}
        )
        return result

    def seat(graph: MetroGraph, *args: object):
        result = real_seat(graph, *args)
        records.extend(
            (sid, before, offset(graph, sid, ids))
            for sid, (before, ids) in centred.items()
        )
        return result

    monkeypatch.setattr(engine, "_centre_full_bundle_columns", centre)
    monkeypatch.setattr(engine, "_seat_row_anchors", seat)
    yield records


def test_centred_column_moves_with_its_anchor(monkeypatch: pytest.MonkeyPatch) -> None:
    with _column_offsets(monkeypatch) as records:
        graph = _layout(CORRIDOR)

    assert records
    for sec_id, before, after in records:
        assert after == pytest.approx(before), sec_id
    column = _midpoint(graph, ["quantify_orf_psite", "psite_counts_gene"])
    for port in ("psite_id__entry_left", "psite_id__exit_right"):
        assert abs(graph.stations[port].y - column) < TOL, port


def test_planned_centreline_port_rides_its_fan_centreline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fan plan owns calling's entry: from the plan's materialisation on,
    every stage leaves it level with the fan's reconvergence join."""
    port, join = "calling__entry_left", "merge"
    real = engine._snap
    materialised: set[int] = set()
    drift: list[tuple[str, float, float]] = []

    def spy(graph: MetroGraph, phase_id: str, *args: object, **kwargs: object):
        real(graph, phase_id, *args, **kwargs)
        key = id(graph)
        if phase_id == "1.1":
            materialised.discard(key)
        elif phase_id == "4.9":
            materialised.add(key)
        if key in materialised:
            port_y, join_y = graph.stations[port].y, graph.stations[join].y
            if abs(port_y - join_y) > TOL:
                drift.append((phase_id, port_y, join_y))

    monkeypatch.setattr(engine, "_snap", spy)
    _layout("examples/topologies/trunkless_entry_fan_reconverge_centre.mmd")

    assert not drift
