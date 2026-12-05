"""Every corpus map lays out under ``validate=True`` and renders strictly.

The validated layout runs every Tier-A and Tier-B ``_guard_*`` (and the Tier-B
routing checks they wrap); the render runs the Tier-A routing checks through
``assert_render_curve_invariants`` and the Tier-A guards through
``assert_render_layout_invariants``, which ``graph.strict`` makes raise. So one
render per map fails on any runtime invariant, and the error names the check.

Violations confined to a cross-column bridged perpendicular lead-in are
reported by the render as a ``LayoutGeometryWarning``, not raised.
"""

from __future__ import annotations

import jsonschema
import pytest
from conftest import _EXAMPLES, compute_corpus_layout, strict_render_corpus
from layout_validator import Severity, check_station_as_elbow

from nf_metro.manifest import manifest_schema, read_manifest
from nf_metro.parser.model import PortSide
from nf_metro.render.svg import render_svg
from nf_metro.themes import DEFAULT_DARK_THEME


@pytest.mark.parametrize("fixture_id,path,is_nextflow", strict_render_corpus())
def test_every_corpus_map_renders_strictly(fixture_id, path, is_nextflow) -> None:
    graph = compute_corpus_layout(path, is_nextflow)
    graph.strict = True
    svg = render_svg(graph, DEFAULT_DARK_THEME)

    elbows = [
        v.message for v in check_station_as_elbow(graph) if v.severity == Severity.ERROR
    ]
    assert not elbows, "\n".join(elbows)

    manifest = read_manifest(svg)
    assert manifest is not None
    jsonschema.validate(manifest, manifest_schema())
    for node in manifest["nodes"]:
        assert f'data-node-id="{node["id"]}"' in svg
        assert node["patterns"] == graph.process_mapping.get(node["id"], [])


def test_station_as_elbow_check_fires_on_a_planted_violation() -> None:
    """Sliding a TOP entry port onto an internal station's X is flagged."""
    graph = compute_corpus_layout(
        _EXAMPLES / "topologies" / "cross_col_top_entry.mmd", False
    )
    assert check_station_as_elbow(graph) == []

    pid, port = next(
        (pid, port) for pid, port in graph.ports.items() if port.side is PortSide.TOP
    )
    station = next(
        st
        for st in graph.stations.values()
        if st.section_id == port.section_id and not st.is_port
    )
    graph.stations[pid].x = station.x

    violations = check_station_as_elbow(graph)
    assert [v.context["port"] for v in violations] == [pid]
