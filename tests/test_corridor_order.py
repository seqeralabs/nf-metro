"""The corridor order census: the order rule on each curated map's drawn
routes, against the drawn order, and the corridor order record against it.

:mod:`corridor_order_reference` evaluates the rule on the drawn legs (keyed
by the corridor membership's whole-strip keys), the drawn turns and the drawn
node positions.  Per map, every co-occurring pair whose rule relation differs
from its drawn relation is a row of ``RATCHET``, with the map's crossing
count, drawn and under the rule, by one evaluator.  The record, built from
the corridor stage's stated inputs, states the same rows.
"""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from functools import cache
from pathlib import Path

import corridor_order_reference as reference
import pytest
from corpus_sweep import CORRIDOR_REDECISIONS, corpus_check, corpus_observed_render

from nf_metro.layout.corridor_order import (
    CorridorOrders,
    screen_ranks,
    travel_right,
)

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"
FIXTURES = ROOT / "tests" / "fixtures"
CURATED = tuple(
    p
    for p in sorted([*EXAMPLES.rglob("*.mmd"), *FIXTURES.rglob("*.mmd")])
    if "invalid" not in p.parts and not p.stem.startswith("seed_")
)
RATCHET = ROOT / "tests" / "data" / "corridor_order_ratchet.txt"
UNSTATED = {
    "examples/topologies/same_line_fan_distinct_descent.mmd": "a route pass "
    "moves a fan branch's traverse off its decided gap, so the record and the "
    "drawing hold different corridors (#2094 A4)",
}
"""Maps whose drawn corridors the corridor membership does not state, by why
and by the #2094 step that owns the decision: the record orders other
corridors than the drawing holds."""


def _rel(path: Path) -> str:
    return str(path.relative_to(ROOT))


@cache
def _ratchet() -> dict[str, frozenset[str]]:
    """Per map, the census rows: ``order <strip> <line>:<travel> <line>:<travel>``
    and ``crossings <drawn> -> <rule>``."""
    out: dict[str, set[str]] = defaultdict(set)
    for line in RATCHET.read_text().splitlines():
        body = line.split("#", 1)[0].strip()
        if body:
            rel, row = re.split(r"\s+", body, maxsplit=1)
            out[rel].add(row)
    return {rel: frozenset(rows) for rel, rows in out.items()}


def _census(
    path: Path,
) -> tuple[list[reference.Entry], reference.Result] | None:
    observed = corpus_observed_render(path)
    found = CORRIDOR_REDECISIONS[path]
    if observed is None or found.plan is None:
        return None
    plan = observed.plan
    graph = plan.graph
    entries = reference.drawn_entries(graph, plan, set(found.plan.paths))
    priority = {lid: i for i, lid in enumerate(graph.lines)}
    ranks = reference.section_ranks(graph)

    def rank_of(edge: reference.EdgeKey) -> int:
        return ranks.get(reference.source_section(graph, edge[0]) or "", len(ranks))

    return entries, reference.evaluate(entries, priority, rank_of)


def _rows(
    entries: list[reference.Entry],
    relations: dict[tuple[int, int], tuple[int, int]],
    drawn_crossings: int,
    crossings: int,
) -> frozenset[str]:
    rows = {
        f"order {a.strip} {a.line}:{a.travel:+d} {b.line}:{b.travel:+d}"
        for (x, y), (rule, drawn) in relations.items()
        if rule != drawn
        for a, b in [(entries[x], entries[y])]
    }
    if rows:
        rows.add(f"crossings {drawn_crossings} -> {crossings}")
    return frozenset(rows)


def reference_rows(path: Path) -> frozenset[str] | None:
    """The census rows of the map at *path*, or ``None`` where it renders no
    corridor plan."""
    census = _census(path)
    if census is None:
        return None
    entries, result = census
    return _rows(entries, result.pairs, result.drawn_crossings, result.rule_crossings)


def record_rows(
    path: Path, orders: CorridorOrders | None = None
) -> frozenset[str] | None:
    """The census rows the corridor order record (or *orders* in its place)
    states for the map at *path*: its relation of each drawn co-occurrence,
    against the drawn one, and its own crossings."""
    census = _census(path)
    if census is None:
        return None
    entries, result = census
    found = CORRIDOR_REDECISIONS[path]
    orders = orders or found.orders
    assert found.membership is not None and orders is not None
    ordinal: dict[tuple[reference.EdgeKey, int], int] = {}
    for edge, legs in found.membership.legs.items():
        keyed = [i for i, leg in enumerate(legs) if leg.key is not None]
        ordinal.update({(edge, leg): n for n, leg in enumerate(keyed)})
    place = {
        (entry.edge, ordinal[(entry.edge, entry.leg)]): (key, n)
        for key, items in orders.orders.items()
        for n, item in enumerate(items)
        for entry in item.entries
    }
    ranks = screen_ranks(orders.orders, orders.low_travel)
    relations: dict[tuple[int, int], tuple[int, int]] = {}
    for (x, y), (_rule, drawn) in result.pairs.items():
        a = place.get((entries[x].edge, entries[x].ordinal))
        b = place.get((entries[y].edge, entries[y].ordinal))
        if a is None or b is None:
            relations[(x, y)] = (0, drawn)
            continue
        d = (ranks[a] - ranks[b]) * travel_right(a[0])
        relations[(x, y)] = ((d > 0) - (d < 0), drawn)
    corners = sum(1 for c in orders.crossings if c.corner is not None)
    return _rows(entries, relations, result.drawn_crossings, corners)


@corpus_check(CURATED)
def test_the_rule_differs_from_the_drawn_order_only_on_the_ratchet(
    path: Path,
) -> None:
    rows = reference_rows(path)
    if rows is None:
        pytest.skip("no corridor plan rendered")
    assert sorted(rows) == sorted(_ratchet().get(_rel(path), frozenset()))


@corpus_check(
    pytest.param(p, marks=pytest.mark.xfail(strict=True, reason=UNSTATED[rel]))
    if (rel := _rel(p)) in UNSTATED
    else p
    for p in CURATED
)
def test_the_record_states_the_ratchet(path: Path) -> None:
    rows = record_rows(path)
    if rows is None:
        pytest.skip("no corridor plan rendered")
    assert sorted(rows) == sorted(_ratchet().get(_rel(path), frozenset()))


def test_the_record_reads_no_drawn_geometry() -> None:
    """The record reads stated inputs only: no gap leg, route or polyline is
    named in it, and box extents reach it only as the placed boxes the
    corridor stage hands it."""
    source = ROOT / "src" / "nf_metro" / "layout" / "corridor_order.py"
    names: set[str] = set()
    for node in ast.walk(ast.parse(source.read_text())):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.alias):
            names.add(node.name)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
    banned = {
        name
        for name in names
        if name.startswith(("bbox_", "route"))
        or "polyline" in name.lower()
        or name in {"gap_legs", "GapLeg", "routes", "points", "waypoints"}
    }
    assert not banned
