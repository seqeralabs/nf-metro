"""One test per corpus map for every check that only observes a map.

A corpus check is a function of one map that inspects its layout, routes or
render and fails by raising. Registering it with :func:`corpus_check` instead of
parametrising it over the corpus runs it inside
``test_corpus_sweep.py::test_corpus_map[<map>]``, which runs every check that
applies to that map and reports every failure together. A map is then laid out,
routed and rendered once per helper family, not once per check per worker:
helpers wrapped in :func:`per_map_cache` memoise across the checks of one map
and are cleared before the next.

Focus on some checks with ``--corpus-check SUBSTRING`` (repeatable), matched
against ``<module>::<function>``.
"""

from __future__ import annotations

import copy
import functools
import importlib
import inspect
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

import pytest
from conftest import compute_corpus_layout

from nf_metro.api import prepare_graph
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.route_plan import RouteObservation
from nf_metro.layout.routing import (
    RoutedPath,
    compute_station_offsets,
    observe_route_edges,
    route_edges,
    route_edges_centred,
)
from nf_metro.parser.mermaid import parse_metro_mermaid_file
from nf_metro.parser.model import MetroGraph
from nf_metro.render.style import Theme
from nf_metro.render.svg import render_svg
from nf_metro.themes import DEFAULT_DARK_THEME

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = REPO_ROOT / "tests"

F = TypeVar("F", bound=Callable[..., Any])


@dataclass(frozen=True)
class KnownFailure:
    """A (map, check) pair that must fail, optionally with a given exception."""

    reason: str
    raises: type[BaseException] | tuple[type[BaseException], ...] | None = None


@dataclass
class CorpusCheck:
    name: str
    fn: Callable[..., None]
    items: dict[Path, list[Any]] = field(default_factory=dict)
    known_failures: dict[Path, KnownFailure] = field(default_factory=dict)
    skips: dict[Path, str] = field(default_factory=dict)


REGISTRY: dict[str, CorpusCheck] = {}


def _resolve(path: Path | str) -> Path:
    return Path(path).resolve()


def _default_path_of(item: Any) -> Path:
    if isinstance(item, (str, Path)):
        return _resolve(item)
    raise TypeError(f"corpus_check needs path_of= to map {item!r} to its .mmd file")


def _unpack_param(item: Any) -> tuple[Any, list[pytest.MarkDecorator | Any]]:
    """``(value, marks)`` of a plain item or a ``pytest.param``."""
    values = getattr(item, "values", None)
    marks = getattr(item, "marks", None)
    if values is not None and marks is not None and hasattr(item, "id"):
        return (values[0] if len(values) == 1 else tuple(values)), list(marks)
    return item, []


def corpus_check(
    items: Iterable[Any],
    *,
    path_of: Callable[[Any], Path | str] = _default_path_of,
    known_failures: dict[Any, str | KnownFailure] | None = None,
) -> Callable[[F], F]:
    """Register the decorated ``fn(item)`` to run on each map in *items*.

    *items* is what the check would have been parametrised over: paths, names,
    tuples or ``pytest.param`` values. A tuple, or a param of several values, is
    passed to the check as positional arguments. A param's strict ``xfail`` mark
    becomes a known failure and its ``skip`` mark a skip. *path_of* maps an item
    to its
    ``.mmd`` file, which identifies the map across checks. *known_failures*
    lists further items, keyed like *items*, that must fail.

    A known failure that passes fails the map's test, so a fixed defect cannot
    stay listed. A check may call ``pytest.skip`` to declare itself
    inapplicable to a map. A parameter named ``monkeypatch`` receives a fresh
    :class:`pytest.MonkeyPatch`, undone after the check.
    """
    item_list = list(items)
    extra = dict(known_failures or {})

    def register(fn: F) -> F:
        name = f"{fn.__module__}::{fn.__qualname__}"
        check = CorpusCheck(name=name, fn=fn)
        for raw in item_list:
            value, marks = _unpack_param(raw)
            path = _resolve(path_of(value))
            check.items.setdefault(path, []).append(value)
            for mark in marks:
                mark = getattr(mark, "mark", mark)
                if mark.name == "xfail":
                    check.known_failures[path] = KnownFailure(
                        reason=mark.kwargs.get("reason", ""),
                        raises=mark.kwargs.get("raises"),
                    )
                elif mark.name == "skip":
                    check.skips[path] = mark.kwargs.get("reason", "")
        for key, failure in extra.items():
            value, _ = _unpack_param(key)
            path = _resolve(path_of(value))
            if path not in check.items:
                raise ValueError(f"{name}: known failure {key!r} is not swept")
            if isinstance(failure, str):
                failure = KnownFailure(reason=failure)
            check.known_failures[path] = failure
        REGISTRY[name] = check
        fn.__test__ = False  # type: ignore[attr-defined]
        return fn

    return register


_CACHES: list[Callable[[], None]] = []


def per_map_cache(fn: F) -> F:
    """Memoise *fn* on its arguments until the corpus sweep moves to the next map.

    Each call returns a deep copy, so a check that mutates what it is given
    cannot leak into the next check.
    """
    cache: dict[Any, Any] = {}

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        key = (args, tuple(sorted(kwargs.items())))
        if key not in cache:
            cache[key] = fn(*args, **kwargs)
        return copy.deepcopy(cache[key])

    wrapper.cache_clear = cache.clear  # type: ignore[attr-defined]
    _CACHES.append(cache.clear)
    return wrapper  # type: ignore[return-value]


def register_cache(cache: dict[Any, Any]) -> dict[Any, Any]:
    """Clear *cache*, an existing module-level memo, between corpus maps."""
    _CACHES.append(cache.clear)
    return cache


def clear_per_map_caches() -> None:
    for clear in _CACHES:
        clear()


def load_check_modules() -> None:
    """Import every test module that registers corpus checks.

    Imported under the name pytest gives it (its stem, with ``tests/`` on the
    path), so collecting the module afterwards reuses it rather than
    registering its checks twice.
    """
    for path in sorted(TESTS_DIR.glob("test_*.py")):
        if "@corpus_check(" in path.read_text():
            importlib.import_module(path.stem)


def corpus_maps() -> list[Path]:
    return sorted({p for check in REGISTRY.values() for p in check.items})


def map_id(path: Path) -> str:
    try:
        return path.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return str(path)


def _call(fn: Callable[..., None], item: Any) -> None:
    args = item if isinstance(item, tuple) else (item,)
    if "monkeypatch" in inspect.signature(fn).parameters:
        with pytest.MonkeyPatch.context() as mp:
            fn(*args, monkeypatch=mp)
    else:
        fn(*args)


def _outcome(check: CorpusCheck, item: Any) -> BaseException | None:
    """The exception *check* raised on *item*, ``None`` on a pass.

    Raises :class:`pytest.skip.Exception` through when the check skips.
    """
    try:
        _call(check.fn, item)
    except pytest.skip.Exception:
        raise
    except (Exception, pytest.fail.Exception) as err:
        return err
    return None


def _describe(err: BaseException) -> str:
    text = str(err).strip()
    return f"{type(err).__name__}: {text}" if text else type(err).__name__


def run_checks(path: Path, selected: list[str] | None = None) -> None:
    """Run every registered check that applies to *path*; fail with them all."""
    failures: list[str] = []
    ran = 0
    try:
        for check in REGISTRY.values():
            if path not in check.items:
                continue
            if selected and not any(s in check.name for s in selected):
                continue
            if path in check.skips:
                continue
            known = check.known_failures.get(path)
            for item in check.items[path]:
                try:
                    err = _outcome(check, item)
                except pytest.skip.Exception:
                    continue
                ran += 1
                if isinstance(err, pytest.xfail.Exception):
                    continue
                if known is None:
                    if err is not None:
                        failures.append(f"{check.name}\n    {_describe(err)}")
                elif err is None:
                    failures.append(
                        f"{check.name}\n    listed as a known failure "
                        f"({known.reason}) but passed"
                    )
                elif known.raises is not None and not isinstance(err, known.raises):
                    failures.append(
                        f"{check.name}\n    known failure expects "
                        f"{known.raises}, got {_describe(err)}"
                    )
    finally:
        clear_per_map_caches()
    if selected and not ran:
        pytest.skip(f"no selected corpus check applies to {map_id(path)}")
    if failures:
        pytest.fail(
            f"{len(failures)} corpus check(s) failed on {map_id(path)}:\n\n"
            + "\n\n".join(failures),
            pytrace=False,
        )


@per_map_cache
def corpus_layout(path: Path, **kwargs: Any) -> MetroGraph:
    """The map at *path*, parsed from disk and laid out with *kwargs*."""
    graph = parse_metro_mermaid_file(path)
    compute_layout(graph, **kwargs)
    return graph


@per_map_cache
def corpus_routed(
    path: Path, **kwargs: Any
) -> tuple[MetroGraph, list[RoutedPath], dict[tuple[str, str], float]]:
    """``(graph, routes, offsets)`` of the map at *path*, routed uncentred."""
    graph = corpus_layout(path, **kwargs)
    offsets = compute_station_offsets(graph)
    return graph, route_edges(graph, station_offsets=offsets), offsets


@per_map_cache
def corpus_validated(path: Path, is_nextflow: bool = False) -> MetroGraph:
    """The map at *path* laid out under ``validate=True``, as the strict render
    gate lays it out."""
    return compute_corpus_layout(path, is_nextflow)


@per_map_cache
def corpus_rendered(
    path: Path, is_nextflow: bool = False, theme: Theme = DEFAULT_DARK_THEME
) -> tuple[MetroGraph, str]:
    """``(graph, svg)`` after rendering :func:`corpus_validated` in *theme*."""
    graph = corpus_validated(path, is_nextflow)
    return graph, render_svg(graph, theme)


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


@per_map_cache
def corpus_observed(
    path: Path,
) -> tuple[MetroGraph, dict[tuple[str, str], float], RouteObservation]:
    """``(graph, offsets, observation)`` of the map at *path*, prepared as the
    public API prepares it and routed once by :func:`observe_route_edges`."""
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    offsets = compute_station_offsets(graph)
    return graph, offsets, observe_route_edges(graph, station_offsets=offsets)
