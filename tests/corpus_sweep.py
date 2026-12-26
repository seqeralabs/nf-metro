"""One test per corpus map for every check that only observes a map.

A corpus check is a function of one map that inspects its layout, routes or
render and fails by raising. Registering it with :func:`corpus_check` runs it
inside ``test_corpus_sweep.py::test_corpus_map[<map>]``, which runs every check
that applies to that map and reports every failure together. A map is then
laid out, routed and rendered once per helper family, not once per check:
helpers wrapped in :func:`per_map_cache` memoise across the checks of one map
and are cleared before the next.

Checks keep their ``test_`` names, which is what ``--corpus-check`` selects
on; :func:`corpus_check` marks each one so pytest does not also collect it
as a test of its own module.

Focus on some checks with ``--corpus-check EXPRESSION`` (repeatable), a ``-k``
style expression whose names match substrings of ``<module>::<function>``.
"""

from __future__ import annotations

import copy
import functools
import importlib
import inspect
import warnings
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

import pytest
from _pytest.mark.expression import Expression
from conftest import compute_corpus_layout, route_graph

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout.corridor_membership import (
    CorridorMembership,
    corridor_membership,
)
from nf_metro.layout.corridor_order import (
    CorridorOrders,
    CorridorRecord,
    OrderInputs,
    SeatInputs,
    order_inputs,
    orders_of,
)
from nf_metro.layout.corridor_plan import CorridorPlan
from nf_metro.layout.engine import compute_layout
from nf_metro.layout.route_plan import RouteObservation
from nf_metro.layout.routing import (
    RoutedPath,
    compute_station_offsets,
    inter_section_handlers,
    observe_route_edges,
    route_edges,
)
from nf_metro.layout.routing import core as routing_core
from nf_metro.parser.mermaid import parse_metro_mermaid_file
from nf_metro.parser.model import MetroGraph
from nf_metro.render.svg import (
    ObservedRenderPlan,
    build_observed_render_plan,
    render_svg,
)
from nf_metro.themes import DEFAULT_DARK_THEME

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = REPO_ROOT / "tests"
FIXTURES_DIR = TESTS_DIR / "fixtures"

F = TypeVar("F", bound=Callable[..., Any])
Routed = tuple[MetroGraph, list[RoutedPath], dict[tuple[str, str], float]]


@dataclass(frozen=True)
class KnownFailure:
    """A (map, check) pair that must fail, optionally with a given exception."""

    reason: str
    raises: type[BaseException] | tuple[type[BaseException], ...] | None = None


@dataclass
class CorpusCheck:
    module: str
    function: str
    fn: Callable[..., None]
    items: dict[Path, list[Any]] = field(default_factory=dict)
    known_failures: dict[Path, KnownFailure] = field(default_factory=dict)
    skips: dict[Path, str] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return f"{self.module}::{self.function}"


REGISTRY: dict[str, CorpusCheck] = {}


def _resolve(path: Path | str) -> Path:
    return Path(path).resolve()


def _default_path_of(item: Any) -> Path:
    if isinstance(item, (str, Path)):
        return _resolve(item)
    raise TypeError(f"corpus_check needs path_of= to map {item!r} to its .mmd file")


def _unpack_param(item: Any) -> tuple[Any, list[pytest.Mark]]:
    """``(value, marks)`` of a plain item or a ``pytest.param``."""
    if isinstance(item, type(pytest.param(None))):
        values = item.values
        marks = [getattr(m, "mark", m) for m in item.marks]
        return (values[0] if len(values) == 1 else tuple(values)), marks
    return item, []


def _known_failure(mark: pytest.Mark, name: str) -> KnownFailure:
    if mark.args or "condition" in mark.kwargs or mark.kwargs.get("strict") is False:
        raise TypeError(
            f"{name}: a corpus known failure is an unconditional strict xfail, "
            f"got {mark}"
        )
    return KnownFailure(mark.kwargs.get("reason", ""), mark.kwargs.get("raises"))


def corpus_check(
    items: Iterable[Any], *, path_of: Callable[[Any], Path | str] = _default_path_of
) -> Callable[[F], F]:
    """Register the decorated ``fn(item)`` to run on each map in *items*.

    *items* are paths, names, tuples or ``pytest.param`` values. A tuple, or a
    param of several values, is passed to the check as positional arguments.
    A param's strict, unconditional ``xfail`` mark lists it as a known failure
    and its ``skip`` mark skips it; any other mark is refused, because the
    sweep could not honour it. *path_of* maps an item to its ``.mmd`` file,
    which identifies the map across checks.

    A known failure that passes fails the map's test, so a fixed defect cannot
    stay listed. A check may call ``pytest.skip`` to declare itself
    inapplicable to a map.
    """
    item_list = list(items)

    def register(fn: F) -> F:
        check = CorpusCheck(module=fn.__module__, function=fn.__qualname__, fn=fn)
        for raw in item_list:
            value, marks = _unpack_param(raw)
            path = _resolve(path_of(value))
            check.items.setdefault(path, []).append(value)
            for mark in marks:
                if mark.name == "xfail":
                    check.known_failures[path] = _known_failure(mark, check.name)
                elif mark.name == "skip":
                    check.skips[path] = mark.kwargs.get("reason", "")
                else:
                    raise TypeError(f"{check.name}: unsupported mark {mark.name!r}")
        REGISTRY[check.name] = check
        fn.__test__ = False  # type: ignore[attr-defined]
        return fn

    return register


_CACHES: list[Callable[[], None]] = []


def per_map_cache(fn: F | None = None, *, copy_result: bool = True) -> Any:
    """Memoise *fn* on its arguments until the corpus sweep moves to the next map.

    Calls that bind the same arguments, defaults included, share an entry.
    Each call returns a deep copy, so a check that mutates what it is given
    cannot leak into the next check. ``copy_result=False`` hands out the
    memoised value itself, for results its readers only inspect.
    """

    def decorate(fn: F) -> F:
        cache: dict[Any, Any] = {}
        signature = inspect.signature(fn)
        var_keyword = {
            name
            for name, parameter in signature.parameters.items()
            if parameter.kind is inspect.Parameter.VAR_KEYWORD
        }

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            key = tuple(
                (name, tuple(sorted(value.items())) if name in var_keyword else value)
                for name, value in bound.arguments.items()
            )
            if key not in cache:
                cache[key] = fn(*args, **kwargs)
            return copy.deepcopy(cache[key]) if copy_result else cache[key]

        _CACHES.append(cache.clear)
        return wrapper  # type: ignore[return-value]

    return decorate if fn is None else decorate(fn)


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


def _selects(expressions: list[str], name: str) -> bool:
    return any(
        Expression.compile(expression).evaluate(lambda ident, **_: ident in name)
        for expression in expressions
    )


def _outcome(check: CorpusCheck, item: Any) -> BaseException | None:
    """The exception *check* raised on *item*, ``None`` on a pass.

    Raises :class:`pytest.skip.Exception` through when the check skips.
    """
    try:
        check.fn(*(item if isinstance(item, tuple) else (item,)))
    except pytest.skip.Exception:
        raise
    except pytest.xfail.Exception as err:
        return TypeError(
            f"pytest.xfail({err}) inside a corpus check; list the map as an "
            "xfail param instead"
        )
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
            if path not in check.items or path in check.skips:
                continue
            if selected and not _selects(selected, check.name):
                continue
            known = check.known_failures.get(path)
            for item in check.items[path]:
                try:
                    err = _outcome(check, item)
                except pytest.skip.Exception:
                    continue
                ran += 1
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
def corpus_layout(path: Path, max_station_columns: int | None = None) -> MetroGraph:
    """The map at *path*, parsed from disk and laid out.

    A *max_station_columns* row-wrap width outranks the map's own
    ``fold_threshold``, so passing the default width is not the same layout
    as passing none.
    """
    if max_station_columns is None:
        graph = parse_metro_mermaid_file(path)
    else:
        graph = parse_metro_mermaid_file(path, max_station_columns=max_station_columns)
    compute_layout(graph)
    return graph


@per_map_cache
def corpus_routed(
    path: Path, *, centred: bool = False, max_station_columns: int | None = None
) -> Routed:
    """``(graph, routes, offsets)`` of :func:`corpus_layout` routed, uncentred
    unless *centred*.

    Centred routing settles the markers on the graph it returns.
    """
    graph = corpus_layout(path, max_station_columns)
    if centred:
        routes, offsets = route_graph(graph)
        return graph, routes, offsets
    offsets = compute_station_offsets(graph)
    return graph, route_edges(graph, station_offsets=offsets), offsets


@per_map_cache
def corpus_validated(path: Path, is_nextflow: bool = False) -> MetroGraph:
    """The map at *path* laid out under ``validate=True``, as the strict render
    gate lays it out."""
    return compute_corpus_layout(path, is_nextflow)


@per_map_cache
def corpus_rendered(path: Path, is_nextflow: bool = False) -> tuple[MetroGraph, str]:
    """``(graph, svg)`` after rendering :func:`corpus_validated` in the default
    dark theme."""
    graph = corpus_validated(path, is_nextflow)
    return graph, render_svg(graph, DEFAULT_DARK_THEME)


@per_map_cache
def corpus_observed(
    path: Path,
) -> tuple[MetroGraph, dict[tuple[str, str], float], RouteObservation]:
    """``(graph, offsets, observation)`` of the map at *path*, prepared as the
    public API prepares it and routed once by :func:`observe_route_edges`."""
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    offsets = compute_station_offsets(graph)
    return graph, offsets, observe_route_edges(graph, station_offsets=offsets)


@functools.cache
def _declared_center_ports(path: Path) -> bool:
    return parse_metro_mermaid_file(path).center_ports


def _legacy_center_ports(path: Path, requested: bool | None) -> bool:
    if requested is not None:
        return requested
    return path.resolve().is_relative_to(FIXTURES_DIR) or _declared_center_ports(path)


def legacy_fixture_layout(
    path: Path | str, *, row_align: str | None = None, **kwargs: Any
) -> MetroGraph:
    """The map at *path* laid out by ``compute_layout(graph, **kwargs)``.

    A map under ``tests/fixtures/`` lays out with ``center_ports`` on unless
    *kwargs* set it: those maps were authored to the centred geometry before
    the directive existed. *row_align* overrides the map's row alignment.
    """
    path = Path(path)
    graph = parse_metro_mermaid_file(path)
    graph.center_ports = _legacy_center_ports(path, kwargs.pop("center_ports", None))
    if row_align is not None:
        graph.row_align = row_align
    compute_layout(graph, **kwargs)
    return graph


@per_map_cache
def _corpus_legacy_variant(
    path: Path, center_ports: bool, row_align: str | None, **kwargs: Any
) -> MetroGraph:
    return legacy_fixture_layout(
        path, center_ports=center_ports, row_align=row_align, **kwargs
    )


def corpus_legacy_fixture_layout(
    path: Path | str, *, row_align: str | None = None, **kwargs: Any
) -> MetroGraph:
    """:func:`legacy_fixture_layout`, memoised per map.

    A call that keeps the map's own ``center_ports`` and row alignment reads
    :func:`corpus_layout`, or :func:`corpus_validated` under ``validate=True``,
    so it shares their layout instead of computing its own.
    """
    path = Path(path)
    center_ports = _legacy_center_ports(path, kwargs.pop("center_ports", None))
    if row_align is None and center_ports == _declared_center_ports(path):
        if not kwargs:
            return corpus_layout(path)
        if kwargs == {"validate": True}:
            return corpus_validated(path, False)
    return _corpus_legacy_variant(path, center_ports, row_align, **kwargs)


@dataclass
class CorridorRedecisions:
    """What the render of one map routes against its layout's corridor plan."""

    plan: CorridorPlan | None = None
    """The plan the layout decided; ``None`` for a map that decides none."""
    differing: list[str] = field(default_factory=list)
    """Each connection whose path, decided again on a routing context the
    render builds, at the geometry it routes, is not the plan's."""
    membership: CorridorMembership | None = None
    """The corridor membership of the last corridor stage's paths, built in
    that stage's routing context."""
    order_inputs: OrderInputs | None = None
    """The corridor order record's inputs, read in that stage's routing
    context."""
    orders: CorridorOrders | None = None
    """The corridor orders of the last corridor stage's paths, built from
    ``order_inputs``."""
    stage: tuple[Any, Any] | None = None
    """The last corridor stage's routing context and the paths it decided."""
    record: CorridorRecord | None = None
    """The corridor record the layout sealed."""
    placement: SeatInputs | None = None
    """The placement the last routing pass seated the record against."""


CORRIDOR_REDECISIONS: dict[Path, CorridorRedecisions] = register_cache({})
"""Per map whose :func:`corpus_observed_render` was built."""


_decide_paths = inter_section_handlers.corridor_paths


@contextmanager
def _redeciding_corridor_paths(found: CorridorRedecisions) -> Iterator[None]:
    real = routing_core.build_active_routing_context

    def decide(ctx: Any) -> Any:
        paths = _decide_paths(ctx)
        found.membership = corridor_membership(ctx, paths)
        found.order_inputs = order_inputs(ctx, paths)
        found.orders = orders_of(found.order_inputs)
        found.stage = (ctx, paths)
        return paths

    def build(graph: MetroGraph, *args: Any, **kwargs: Any) -> Any:
        ctx = real(graph, *args, **kwargs)
        plan = found.plan = graph._corridor_plan
        if plan is not None:
            again = _decide_paths(ctx)
            found.differing += [
                f"{'|'.join(key)}: {plan.paths.get(key)} != {path}"
                for key, path in again.items()
                if plan.paths.get(key) != path
            ] + ["|".join(key) for key in plan.paths.keys() - again.keys()]
        return ctx

    place = CorridorRecord.place

    def placed(record: CorridorRecord, inputs: SeatInputs) -> Any:
        found.placement = inputs
        return place(record, inputs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(CorridorRecord, "place", placed)
        mp.setattr(routing_core, "build_active_routing_context", build)
        mp.setattr(inter_section_handlers, "corridor_paths", decide)
        yield


@per_map_cache(copy_result=False)
def corpus_observed_render(path: Path) -> ObservedRenderPlan | None:
    """The observed render plan of the map at *path*, prepared as the public
    API prepares it, or ``None`` when building it raises.

    Warnings are silenced while it is built. The plan is shared, not copied,
    so a reader must not mutate it.  Building it records the map's
    :data:`CORRIDOR_REDECISIONS`.
    """
    found = CORRIDOR_REDECISIONS[path] = CorridorRedecisions()
    try:
        with warnings.catch_warnings(), _redeciding_corridor_paths(found):
            warnings.simplefilter("ignore")
            graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
            if graph._corridor_plan is not None:
                found.record = graph._corridor_plan.record
            return build_observed_render_plan(graph, resolve_theme(graph))
    except Exception:  # noqa: BLE001 - a map that cannot render has no plan
        return None
