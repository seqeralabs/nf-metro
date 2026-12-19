"""A mixed full-bundle column centres on its own fork in the Stage 4.8 close.

In ``orf_calling`` five caller stations share one column: some carry the whole
fan trunk, the rest one subset line-set, and the section has no all-full
column.  The column's fork is the nearest in-section station every member
descends from; the close fans the column symmetrically about that fork rather
than about the side-port anchor, and leaves a column with no in-section fork
where it is.
"""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest
from conftest import PROBE_LAYOUT_ABORTS, layout_at_probe

from nf_metro.api import prepare_graph
from nf_metro.layout import engine
from nf_metro.parser.model import MetroGraph

ROOT = Path(__file__).resolve().parent.parent
TOL = 0.5
COLUMN = ("ribotish", "ribotricer", "rpbp", "price", "star_hybrid")


def _layout(rel: str) -> MetroGraph:
    path = ROOT / rel
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return prepare_graph(path.read_text(), source_dir=str(path.parent))


def test_mixed_column_fans_about_its_fork() -> None:
    rel = "tests/fixtures/curve_invariant_repros/riboseq_band_hop_zero_length_seam.mmd"
    path = ROOT / rel
    graph = layout_at_probe(
        path.read_text(), PROBE_LAYOUT_ABORTS[rel], source_dir=str(path.parent)
    )
    hub = graph.stations["ribo_bam"].y
    ys = sorted(graph.stations[s].y for s in COLUMN)
    pitch = ys[1] - ys[0]

    assert pitch > 0
    for k, y in enumerate(ys):
        assert abs(y - (hub + (k - 2) * pitch)) < TOL, (hub, ys)


def test_mixed_column_fed_from_its_entry_port_stays_put(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_centre = engine._centre_full_bundle_columns
    seen: list[tuple[list[float], list[float]]] = []

    def centre(graph: MetroGraph, y_spacing: float):
        before = [graph.stations[s].y for s in COLUMN]
        result = real_centre(graph, y_spacing)
        seen.append((before, [graph.stations[s].y for s in COLUMN]))
        return result

    monkeypatch.setattr(engine, "_centre_full_bundle_columns", centre)
    graph = _layout("examples/riboseq_metro.mmd")

    assert all(
        graph.stations[edge.source].is_port
        for sid in COLUMN
        for edge in graph.edges_to(sid)
    )
    assert seen
    for before, after in seen:
        assert all(abs(a - b) < TOL for a, b in zip(before, after)), (before, after)
