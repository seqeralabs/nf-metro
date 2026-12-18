"""Geometry-aware entry-side inference (#1342).

A section is entered from one side (``_guard_no_mixed_entry_directions``), so
all its lines share a single entry side.  When that side is not fixed by an
agreeing hint it is chosen from where the feeds actually arrive, preferring the
flow-natural side when it is fed rather than collapsing blindly onto it.
"""

from __future__ import annotations

import glob
import warnings

from corpus_sweep import corpus_check

from nf_metro.parser import resolve
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import Edge, MetroGraph, PortSide, Section, SectionDAG


def _parse(path: str) -> MetroGraph:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return parse_metro_mermaid(open(path).read())


def _graph_with_hub(direction: str, feeds: dict[str, tuple[int, int]]) -> MetroGraph:
    """A ``hub`` section at (1, 1) fed by one section per entry in ``feeds``.

    ``feeds`` maps a source id to its (col, row) grid cell; every source feeds
    line ``x`` into the hub.  Grid cells are recorded in ``grid_overrides`` so
    ``_effective_grid_pos`` reads them at resolve time.
    """
    graph = MetroGraph()
    cells = {"hub": (1, 1), **feeds}
    for sid, (col, row) in cells.items():
        section = Section(
            id=sid, name=sid, direction=direction if sid == "hub" else "LR"
        )
        section.grid_col, section.grid_row = col, row
        graph.sections[sid] = section
        graph.grid_overrides[sid] = (col, row, 1, 1)
    graph.section_dag = SectionDAG(
        successors={src: {"hub"} for src in feeds},
        predecessors={"hub": set(feeds)},
        edge_lines={(src, "hub"): {"x"} for src in feeds},
    )
    return graph


def test_dominant_prefers_natural_side_when_it_is_fed() -> None:
    """An LR hub fed from the left keeps its flow-natural LEFT entry.

    A top feed also arrives, but the natural side receives a feed, so internal
    flow enters at its source and the top feed routes around.
    """
    graph = _graph_with_hub("LR", {"left_src": (0, 1), "top_src": (1, 0)})
    assert resolve._dominant_entry_side(graph, "hub") is PortSide.LEFT


def test_dominant_deviates_when_natural_side_is_unfed() -> None:
    """A TB hub whose natural TOP receives no feed takes a fed side instead.

    Feeds arrive from the left and right only; collapsing to the flow-natural
    TOP would put the entry port where nothing arrives, so the entry falls to a
    fed side.
    """
    graph = _graph_with_hub("TB", {"left_src": (0, 1), "right_src": (2, 1)})
    side = resolve._dominant_entry_side(graph, "hub")
    assert side is not PortSide.TOP
    assert side in (PortSide.LEFT, PortSide.RIGHT)


def test_build_mapping_shares_one_side_across_a_sections_lines() -> None:
    """Every line entering a section resolves to the same single side."""
    graph = _parse("examples/topologies/riboseq_fold_two_dir_entry_hintless.mmd")
    _, inter_section_edges = resolve._classify_edges(graph)
    mapping = resolve._build_entry_side_mapping(graph, inter_section_edges)
    by_section: dict[str, set[PortSide]] = {}
    for (sec_id, _line), selection in mapping.items():
        by_section.setdefault(sec_id, set()).add(selection.side)
    for sec_id, sides in by_section.items():
        assert len(sides) == 1, f"{sec_id} resolved to multiple entry sides: {sides}"


def test_conflicting_side_hints_collapse_to_one_fed_hinted_side_and_warn() -> None:
    """A section hinted on two sides collapses to the fed side and warns.

    ``packed_multiline_serpentine_grid``'s ``sec_g`` hints ``top | l2`` then
    ``left | l1``.  A section has one entry side, so the two hints are
    contradictory input.  The collapse prefers the side a feed actually arrives
    on: its upstream cell-neighbour ``sec_e`` feeds it from the LEFT, so every
    entering line resolves to LEFT (never the unhinted RIGHT that would fold a
    line back over its own track) and the dropped TOP hint is reported.
    """
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        graph = parse_metro_mermaid(
            open("examples/topologies/packed_multiline_serpentine_grid.mmd").read()
        )
        _, inter_section_edges = resolve._classify_edges(graph)
        mapping = resolve._build_entry_side_mapping(graph, inter_section_edges)
    sec_g_sides = {
        selection.side for (sec, _line), selection in mapping.items() if sec == "sec_g"
    }
    assert sec_g_sides == {PortSide.LEFT}, f"sec_g resolved to {sec_g_sides}"
    assert any("sec_g" in str(w.message) and "TOP" in str(w.message) for w in caught), (
        "no warning naming the dropped sec_g TOP hint"
    )


def test_dominant_orders_same_cell_producer_upstream() -> None:
    """A producer sharing an internal-flow consumer's grid cell is upstream.

    In a left-to-right cell the producer sits to the LEFT, so its feed arrives
    on the consumer's flow-natural LEFT edge -- not the flow-opposing RIGHT that
    a same-cell tie would otherwise default to.  The consumer carries internal
    flow (``c1 -> c2``); a pure fan target with no internal flow keeps the
    same-position default and follows its dominant external feed instead.
    """
    graph = MetroGraph()
    for sid in ("prod", "cons"):
        section = Section(id=sid, name=sid, direction="LR")
        section.grid_col, section.grid_row = 2, 1
        graph.sections[sid] = section
        graph.grid_overrides[sid] = (2, 1, 1, 1)
    graph.sections["cons"].internal_edges = [
        Edge(source="c1", target="c2", line_id="x")
    ]
    graph.section_dag = SectionDAG(
        successors={"prod": {"cons"}},
        predecessors={"cons": {"prod"}},
        edge_lines={("prod", "cons"): {"x"}},
    )
    assert resolve._dominant_entry_side(graph, "cons") is PortSide.LEFT


_ALL_FIXTURES = sorted(glob.glob("examples/**/*.mmd", recursive=True))


@corpus_check(_ALL_FIXTURES)
def test_one_entry_port_per_line_per_section(path: str) -> None:
    """Every line enters a section through at most one entry port (#1341 veto)."""
    graph = _parse(path)
    for sec_id, section in graph.sections.items():
        by_line: dict[str, set[str]] = {}
        for pid in section.entry_ports:
            for line in graph.station_lines(pid):
                by_line.setdefault(line, set()).add(pid)
        for line, ports in by_line.items():
            assert len(ports) == 1, (
                f"{sec_id}/{line} enters via {len(ports)} ports in {path}"
            )
