"""A fold-relocated section's flow-axis port faces its connecting sections (#1167).

When a lowered ``fold_threshold`` relocates sections onto a return row, a
directive authored for the unfolded layout (e.g. ``%%metro exit: right`` written
when the consumer sat to the right) can end up facing *away* from the grid side
its connecting section occupies.  The connecting leg then wraps back across the
section's own box, which the routing self-check rejects.

The invariant: for a section the fold relocated, a left/right entry/exit port on
its flow axis sits on the same horizontal side as the sections it connects to,
whenever those all sit strictly to one side.  ``genomeassembly`` under a lowered
fold is the real-pipeline case (#1167, residual of #1085); the parametrised
sweep exercises the property across several gallery fixtures so it generalises.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nf_metro.api import prepare_graph
from nf_metro.layout import FoldThresholdError
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.phases.guards import iter_opposing_line_overlaps
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import PortSide
from nf_metro.parser.resolve import _expected_flow_side
from nf_metro.render import render_svg
from nf_metro.themes import THEMES

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def _connecting_cols(graph, sec_id: str, *, as_exit: bool) -> set[int]:
    """Grid columns of the sections this section's exit/entry connects to."""
    cols: set[int] = set()
    for e in graph.edges:
        src = graph.section_for_station(e.source)
        tgt = graph.section_for_station(e.target)
        if src == tgt:
            continue
        other = None
        if as_exit and src == sec_id and tgt is not None:
            other = tgt
        elif not as_exit and tgt == sec_id and src is not None:
            other = src
        if other is not None:
            cols.add(graph.sections[other].grid_col)
    return cols


def _assert_flow_ports_face_connections(graph) -> None:
    for sec_id in graph._fold_compressed_sections:
        section = graph.sections[sec_id]
        if section.direction not in ("LR", "RL"):
            continue
        col = section.grid_col
        for ports, as_exit in (
            (section.exit_ports, True),
            (section.entry_ports, False),
        ):
            other_cols = _connecting_cols(graph, sec_id, as_exit=as_exit)
            expected = _expected_flow_side(other_cols, col)
            if expected is None:
                continue  # no connections, or they straddle the section
            for pid in ports:
                side = graph.ports[pid].side
                if side not in (PortSide.LEFT, PortSide.RIGHT):
                    continue  # cross-axis port, not on the flow axis
                assert side == expected, (
                    f"{sec_id}: flow-axis {'exit' if as_exit else 'entry'} "
                    f"port {pid!r} faces {side.value} but its connecting sections "
                    f"all sit to the {expected.value} "
                    f"(cols {sorted(other_cols)} vs {col})"
                )


def _prepare(name: str, fold: int):
    path = EXAMPLES / f"{name}.mmd"
    return prepare_graph(
        path.read_text(),
        source_dir=str(path.parent),
        layout_options={"fold_threshold": fold},
    )


def _layout(name: str, fold: int, *, validate: bool = False):
    text = (EXAMPLES / f"{name}.mmd").read_text()
    graph = parse_metro_mermaid(text, max_station_columns=fold)
    compute_layout(graph, validate=validate)
    return graph


@pytest.mark.parametrize("fold", [3, 5, 7, 9, 11])
def test_genomeassembly_draws_under_a_lowered_fold(fold: int) -> None:
    """Under a lowered fold all 5 sections relocate, and the ``assemblies``
    line forks into three of them.  Each branch takes its own way: no leg
    doubles back along another."""
    graph = _prepare("genomeassembly", fold)
    assert graph._fold_compressed_sections
    render_svg(graph, THEMES["default"])
    assert list(iter_opposing_line_overlaps(graph)) == []


def test_a_fold_that_doubles_a_line_back_is_an_authoring_error() -> None:
    """Folded to 7 columns, ``variant_calling`` runs a line out along a track
    and straight back along it.  The legs draw collinear, so no curve check
    sees them; the render refuses the map and names the fold (#1187)."""
    graph = _prepare("variant_calling", 7)
    assert list(iter_opposing_line_overlaps(graph))
    with pytest.raises(FoldThresholdError, match="fold_threshold=7 is too small"):
        render_svg(graph, THEMES["default"])


def test_genomeassembly_sink_exit_and_entry_face_inward() -> None:
    graph = _layout("genomeassembly", 5)
    scaffolding = graph.sections["scaffolding"]
    genome_statistics = graph.sections["genome_statistics"]
    # genome_statistics is the leftmost sink; scaffolding sits to its right.
    assert genome_statistics.grid_col < scaffolding.grid_col
    # scaffolding's only consumer (genome_statistics) is to its left.
    assert all(graph.ports[p].side == PortSide.LEFT for p in scaffolding.exit_ports)
    # genome_statistics' feeders all sit to its right.
    assert all(
        graph.ports[p].side == PortSide.RIGHT for p in genome_statistics.entry_ports
    )


@pytest.mark.parametrize(
    "name, fold",
    [
        ("genomeassembly", 5),
        ("rnaseq_auto", 4),
        ("rnaseq_sections", 4),
    ],
)
def test_fold_relocated_flow_ports_face_connections(name: str, fold: int) -> None:
    graph = _layout(name, fold)
    _assert_flow_ports_face_connections(graph)
