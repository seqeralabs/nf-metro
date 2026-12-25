"""The corridor record against the drawing.

:mod:`corridor_drawn_order` reads the legs a render draws (keyed by the
corridor membership's whole-strip keys) and which of two legs running beside
one another is drawn on the other's travel-right.  The record's seats, built
from the corridor stage's stated inputs, are what the drawing is seated from:
the relation they give every such pair is the drawn one.  How many crossings
a map may draw is held per map by ``test_drawn_crossings.py``.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import corridor_drawn_order as drawn_order
import pytest
from corpus_sweep import CORRIDOR_REDECISIONS, corpus_check, corpus_observed_render

from nf_metro.layout.corridor_membership import flat_legs
from nf_metro.layout.corridor_order import (
    CorridorCrossing,
    CorridorOrders,
    corridor_seats,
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


def _drawn(
    path: Path,
) -> tuple[list[drawn_order.Entry], dict[tuple[int, int], int]] | None:
    """The drawn corridor legs of the map at *path* and the drawn relation of
    each two that run beside one another, or ``None`` where it renders no
    corridor plan."""
    observed = corpus_observed_render(path)
    found = CORRIDOR_REDECISIONS[path]
    if observed is None or found.plan is None:
        return None
    plan = observed.plan
    entries = drawn_order.drawn_entries(plan.graph, plan, set(found.plan.paths))
    return entries, drawn_order.drawn_relations(entries)


def _nth(legs: Iterable[tuple[Any, Any, int]]) -> dict[tuple[Any, Any, int], int]:
    """Per ``(edge, key, leg)``, the leg's place among its connection's legs
    in that key."""
    seen: dict[tuple[Any, Any], int] = defaultdict(int)
    out: dict[tuple[Any, Any, int], int] = {}
    for edge, key, leg in sorted(legs, key=lambda found: (found[0], found[2])):
        out[(edge, key, leg)] = seen[(edge, key)]
        seen[(edge, key)] += 1
    return out


def record_seats(
    path: Path, orders: CorridorOrders | None = None
) -> tuple[tuple[CorridorCrossing, ...], Mapping[tuple[Any, int], float]] | None:
    """What the corridor record of the map at *path* states: its crossings
    and every leg's seat, placed as the last routing pass placed them.  With
    *orders*, the record the stage seats from them in the place of its
    rule's."""
    if corpus_observed_render(path) is None:
        return None
    record = CORRIDOR_REDECISIONS[path].record
    placement = CORRIDOR_REDECISIONS[path].placement
    if record is None or placement is None:
        return None
    crossings = record.crossings
    groups = record.seats
    if orders is not None:
        inputs = CORRIDOR_REDECISIONS[path].order_inputs
        assert inputs is not None
        crossings = orders.crossings
        groups = corridor_seats(
            inputs,
            orders,
            pitch=groups.pitch,
            radius=groups.radius,
            clearance=groups.clearance,
        )
    return crossings, groups.seats(placement.boxes, placement.lanes)


def record_rows(
    path: Path, orders: CorridorOrders | None = None
) -> frozenset[str] | None:
    """A row for every two legs drawn beside one another whose order the
    corridor record of the map at *path* (the record seated from *orders*,
    given them) states otherwise than drawn:
    ``order <strip> <line>:<travel> <line>:<travel>``.

    A drawn leg is the record's leg of the same connection and key, in turn."""
    found = _drawn(path)
    stated = record_seats(path, orders)
    record = CORRIDOR_REDECISIONS[path].record
    if found is None or stated is None or record is None:
        return None
    entries, drawn_relations = found
    _crossings, seats = stated
    keyed = {
        (edge, key, leg): seats[(edge, leg)]
        for edge, leg in seats
        for key in [flat_legs(record.runs[edge])[0][leg].key]
        if key is not None
    }
    turn = _nth(keyed)
    place = {
        (edge, (key.axis, key.low, key.high, int(key.travel.sign)), turn[ref]): (
            key,
            keyed[ref],
        )
        for ref in keyed
        for edge, key, _leg in [ref]
    }
    drawn_turn = _nth((e.edge, e.key, e.ordinal) for e in entries)
    rows: set[str] = set()
    for (x, y), drawn in drawn_relations.items():
        first, second = entries[x], entries[y]
        a, b = (
            place.get((e.edge, e.key, drawn_turn[(e.edge, e.key, e.ordinal)]))
            for e in (first, second)
        )
        stated_relation = 0
        if a is not None and b is not None:
            d = (a[1] - b[1]) * travel_right(a[0])
            stated_relation = (d > 0) - (d < 0)
        if stated_relation != drawn:
            rows.add(
                f"order {first.strip} {first.line}:{first.travel:+d} "
                f"{second.line}:{second.travel:+d}"
            )
    return frozenset(rows)


@corpus_check(CURATED)
def test_the_record_orders_every_pair_as_drawn(path: Path) -> None:
    """The drawing is seated from the record, so the two state one order:
    no pair is ordered otherwise by the record than drawn."""
    rows = record_rows(path)
    if rows is None:
        pytest.skip("no corridor plan rendered")
    assert sorted(rows) == []


def test_the_record_reads_no_drawn_geometry() -> None:
    """The record reads stated inputs only: no box extent, gap leg, route or
    polyline is named in it."""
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
