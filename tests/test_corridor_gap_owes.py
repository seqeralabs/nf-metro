"""What the corridor stage owes a gap before the record's seats are placed."""

from __future__ import annotations

from pathlib import Path

from nf_metro.api import prepare_graph
from nf_metro.render.svg import build_render_plan
from nf_metro.themes import resolve_theme

ROOT = Path(__file__).resolve().parent.parent


def _drawn(relative: str, **layout_options: object) -> int:
    path = ROOT / relative
    graph = prepare_graph(
        path.read_text(),
        source_dir=str(path.parent),
        layout_options=layout_options or None,
    )
    return len(build_render_plan(graph, resolve_theme(graph)).routes)


def test_a_run_pinned_at_its_port_is_owed_its_margin_off_a_box_it_passes() -> None:
    """A run held at its port's level passes under a section spanning two
    rows; the row gap is widened until the run stands clear of that box."""
    assert _drawn("tests/fixtures/tb_exit_terminal_on_carrier.mmd", fold_threshold=8)
