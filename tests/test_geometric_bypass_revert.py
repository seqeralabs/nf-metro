"""A reverted geometric bypass hands the next pass the graph it snapshotted.

The trial pass withdraws the request helpers the first pass seated, so a revert
that restores only the edges leaves them running through stations that no
longer exist.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nf_metro.api import prepare_graph
from nf_metro.layout import geometric_bypass
from nf_metro.layout.bypass_requests import request_helper_ids
from nf_metro.parser.model import MetroGraph
from nf_metro.render.svg import build_render_plan
from nf_metro.themes import resolve_theme

MAP = (
    Path(__file__).parent
    / "data"
    / "geometric_bypass_revert"
    / "request_helper_restored.mmd"
)


def _state(graph: MetroGraph) -> dict[str, object]:
    return {
        "edges": [(e.source, e.target, e.line_id) for e in graph.edges],
        "stations": list(graph.stations),
        "sections": {sid: list(s.station_ids) for sid, s in graph.sections.items()},
        "route_resolution": graph.route_resolution,
        "request_helpers": sorted(request_helper_ids(graph)),
    }


@pytest.fixture
def revert_capture(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    captured: dict[str, object] = {}
    real = geometric_bypass.apply_geometric_bypass

    def wrapped(graph, layout_pass):
        captured["snapshot"] = _state(graph)
        calls = 0

        def counting_pass(validate: bool) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                captured["restored"] = _state(graph)
            layout_pass(validate)

        captured["kept"] = real(graph, counting_pass)
        return captured["kept"]

    monkeypatch.setattr(geometric_bypass, "apply_geometric_bypass", wrapped)
    return captured


def test_revert_restores_snapshot_with_request_helpers(revert_capture):
    graph = prepare_graph(MAP.read_text(), source_dir=str(MAP.parent))
    build_render_plan(graph, resolve_theme(graph))

    assert revert_capture["kept"] is False
    snapshot = revert_capture["snapshot"]
    assert snapshot["request_helpers"], "the map must seat a request helper"
    assert revert_capture["restored"] == snapshot
