"""Per-map pipelines several corpus checks share, beyond ``corpus_sweep``'s own.

Each helper is a :func:`~corpus_sweep.per_map_cache`, so checks that ask for
the same pipeline on one map in ``test_corpus_sweep.py`` share a single run.
"""

from __future__ import annotations

from pathlib import Path

from corpus_sweep import corpus_layout, per_map_cache

from nf_metro.layout.engine import compute_layout
from nf_metro.layout.routing import (
    RoutedPath,
    compute_station_offsets,
    route_edges,
    route_edges_centred,
)
from nf_metro.parser.mermaid import parse_metro_mermaid_file
from nf_metro.parser.model import MetroGraph

Routed = tuple[MetroGraph, list[RoutedPath], dict[tuple[str, str], float]]


@per_map_cache
def corpus_routed_centred(path: Path) -> Routed:
    """``(graph, routes, offsets)`` of the map at *path*, routed centred.

    The graph is the one :func:`route_edges_centred` settled the markers on.
    """
    graph = corpus_layout(path)
    offsets = compute_station_offsets(graph)
    return graph, route_edges_centred(graph, station_offsets=offsets), offsets


@per_map_cache
def corpus_layout_columns(path: Path, max_station_columns: int) -> MetroGraph:
    """The map at *path* laid out with a caller row-wrap width.

    A caller width outranks the map's own ``fold_threshold``, so this is not
    :func:`corpus_layout` even when *max_station_columns* is the default fold.
    """
    graph = parse_metro_mermaid_file(path, max_station_columns=max_station_columns)
    compute_layout(graph)
    return graph


@per_map_cache
def corpus_routed_columns(path: Path, max_station_columns: int) -> Routed:
    """``(graph, routes, offsets)`` of :func:`corpus_layout_columns`, uncentred."""
    graph = corpus_layout_columns(path, max_station_columns)
    offsets = compute_station_offsets(graph)
    return graph, route_edges(graph, station_offsets=offsets), offsets
