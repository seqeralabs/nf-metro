"""The corridor order census: the order rule on each curated map's drawn
routes, against the drawn order.

:mod:`corridor_order_reference` evaluates the rule on the drawn legs (keyed
by the corridor membership's whole-strip keys), the drawn turns and the drawn
node positions.  Per map, every co-occurring pair whose rule relation differs
from its drawn relation is a row of ``RATCHET``, with the map's crossing
count, drawn and under the rule, by one evaluator.
"""

from __future__ import annotations

import re
from collections import defaultdict
from functools import cache
from pathlib import Path

import corridor_order_reference as reference
import pytest
from corpus_sweep import CORRIDOR_REDECISIONS, corpus_check, corpus_observed_render

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"
FIXTURES = ROOT / "tests" / "fixtures"
CURATED = tuple(
    p
    for p in sorted([*EXAMPLES.rglob("*.mmd"), *FIXTURES.rglob("*.mmd")])
    if "invalid" not in p.parts and not p.stem.startswith("seed_")
)
RATCHET = ROOT / "tests" / "data" / "corridor_order_ratchet.txt"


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


def reference_rows(path: Path) -> frozenset[str] | None:
    """The census rows of the map at *path*, or ``None`` where it renders no
    corridor plan."""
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

    result = reference.evaluate(entries, priority, rank_of)
    rows = {
        f"order {a.strip} {a.line}:{a.travel:+d} {b.line}:{b.travel:+d}"
        for (x, y), (rule, drawn) in result.pairs.items()
        if rule != drawn
        for a, b in [(entries[x], entries[y])]
    }
    if rows:
        rows.add(f"crossings {result.drawn_crossings} -> {result.rule_crossings}")
    return frozenset(rows)


@corpus_check(CURATED)
def test_the_rule_differs_from_the_drawn_order_only_on_the_ratchet(
    path: Path,
) -> None:
    rows = reference_rows(path)
    if rows is None:
        pytest.skip("no corridor plan rendered")
    assert sorted(rows) == sorted(_ratchet().get(_rel(path), frozenset()))
