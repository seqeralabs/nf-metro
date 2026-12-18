"""Every corpus map lays out under ``validate=True`` and renders without abort.

The validated layout raises on any Tier-A or Tier-B ``_guard_*``, including the
Tier-B routing checks they wrap. The render raises on any Tier-A routing check,
through ``assert_render_curve_invariants`` on the drawn routes. So one render
per map fails on any runtime invariant, and the error names the check.

A graph-wide ``line_spread: rails`` map returns from ``compute_layout`` before
the guard runner, so the gate runs the Tier-B routing checks and the interchange
guards on it directly.

Violations confined to a cross-column bridged perpendicular lead-in are
reported by the render as a ``LayoutGeometryWarning``, not raised.

The gate is a corpus check, run once per map by ``test_corpus_sweep.py``. Its
render is :func:`~corpus_sweep.corpus_rendered`, which every other check
observing the same validated render shares.
"""

from __future__ import annotations

from pathlib import Path

import jsonschema
from conftest import compute_corpus_layout, corpus_params, strict_render_corpus
from corpus_sweep import corpus_check, corpus_rendered, corpus_validated
from layout_validator import Severity, check_station_as_elbow

from nf_metro.layout.phases.guards import (
    _guard_interchange_bar_clears_non_members,
    _guard_interchange_label_clears_connector,
)
from nf_metro.layout.routing import compute_station_offsets, route_edges
from nf_metro.layout.routing.invariants import CHECK_REGISTRY
from nf_metro.manifest import manifest_schema, read_manifest
from nf_metro.parser.model import LineSpread, MetroGraph, PortSide

CORPUS = strict_render_corpus()
MANIFEST_VALIDATOR = jsonschema.Draft202012Validator(manifest_schema())


def _rail_mode_tier_b_violations(graph: MetroGraph) -> list[str]:
    offsets = compute_station_offsets(graph)
    routes = route_edges(graph, station_offsets=offsets)
    inputs = {"graph": graph, "routes": routes, "offsets": offsets}
    found: list[str] = []
    for spec in CHECK_REGISTRY:
        if spec.tier != "B":
            continue
        violations = spec.fn(**{name: inputs[name] for name in spec.needs})
        found.extend(f"{spec.name}: {v.message()}" for v in violations)
    _guard_interchange_bar_clears_non_members(graph, "rail mode")
    _guard_interchange_label_clears_connector(graph, "rail mode")
    return found


@corpus_check(corpus_params(CORPUS), path_of=lambda item: item[1])
def test_every_corpus_map_renders_strictly(fixture_id, path, is_nextflow) -> None:
    graph = corpus_validated(path, is_nextflow)
    if graph.line_spread is LineSpread.RAILS:
        violations = _rail_mode_tier_b_violations(graph)
        assert not violations, "\n".join(violations)
    graph, svg = corpus_rendered(path, is_nextflow)

    elbows = [
        v.message for v in check_station_as_elbow(graph) if v.severity == Severity.ERROR
    ]
    assert not elbows, "\n".join(elbows)

    manifest = read_manifest(svg)
    assert manifest is not None
    MANIFEST_VALIDATOR.validate(manifest)
    for node in manifest["nodes"]:
        assert f'data-node-id="{node["id"]}"' in svg
        assert node["patterns"] == graph.process_mapping.get(node["id"], [])


def test_station_as_elbow_check_fires_on_a_planted_violation() -> None:
    """Sliding a TOP entry port onto an internal station's X is flagged."""
    graph = compute_corpus_layout(
        Path(__file__).parent.parent / "examples/topologies/cross_col_top_entry.mmd",
        False,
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
