"""The route observation that corpus checks of a map's route plan share."""

from __future__ import annotations

from pathlib import Path

from corpus_sweep import per_map_cache

from nf_metro.api import prepare_graph
from nf_metro.layout.route_plan import RouteObservation
from nf_metro.layout.routing import compute_station_offsets, observe_route_edges
from nf_metro.parser.model import MetroGraph


@per_map_cache
def corpus_observed(
    path: Path,
) -> tuple[MetroGraph, dict[tuple[str, str], float], RouteObservation]:
    """``(graph, offsets, observation)`` of the map at *path*, prepared as the
    public API prepares it and routed once by :func:`observe_route_edges`."""
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    offsets = compute_station_offsets(graph)
    return graph, offsets, observe_route_edges(graph, station_offsets=offsets)
