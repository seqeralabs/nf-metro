"""Mutants of the corridor order record, one per rule element.

Each is a context that changes one element of
:mod:`nf_metro.layout.corridor_order`: a vote kind's sign, a tier,
the chain links, the block side, the items, the position model or the
merge's weights and their count per chain.  ``test_corridor_order_witnesses``
shows each one makes a witness map's record state another order than the map
draws.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from typing import Any

import pytest

import nf_metro.layout.corridor_order as order_module
from nf_metro.layout.corridor_order import _Rule
from nf_metro.layout.corridor_rules import VoteKind

Mutant = Callable[[], AbstractContextManager[None]]


def _patched(target: Any, name: str, value: Any) -> Mutant:
    @contextmanager
    def patch() -> Iterator[None]:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(target, name, value)
            yield

    return patch


def flipped_votes(kind: VoteKind) -> Mutant:
    """Every vote of *kind* cast for the other relation."""
    real = _Rule.votes

    def votes(self: _Rule, cos: Any, linked: Any, item: Any) -> dict[Any, Any]:
        return {
            k: v._replace(relation=-v.relation) if v.kind is kind else v
            for k, v in real(self, cos, linked, item).items()
        }

    return _patched(_Rule, "votes", votes)


def without_tier(index: int) -> Mutant:
    """The tier ladder without tier *index* (0 for T1)."""
    tiers = tuple(t for i, t in enumerate(order_module.TIERS) if i != index)
    return _patched(order_module, "TIERS", tiers)


def _reversed_priority() -> Mutant:
    """T4 by reversed declaration order."""
    real = order_module.decide_orders

    def decide(entries: Any, priority: Any, rank_of: Any, turn: Any, *args: Any) -> Any:
        flipped = {lid: -place for lid, place in priority.items()}
        return real(entries, flipped, rank_of, turn, *args)

    return _patched(order_module, "decide_orders", decide)


def _unlinked() -> Mutant:
    """Chains that never carry a relation into the next corridor."""
    real = _Rule.chains

    def chains(self: _Rule, cos: Any, item: Any) -> Any:
        index, self.index = self.index, {}
        try:
            return real(self, cos, item)
        finally:
            self.index = index

    return _patched(_Rule, "chains", chains)


def _other_block_low() -> Mutant:
    """Each two-way strip's other travel block on its low side."""
    real = _Rule._low_travel

    def low_travel(self: _Rule, pairs: Sequence[Any], *args: Any, **kwargs: Any) -> Any:
        low, why = real(self, pairs, *args, **kwargs)
        return next(k.travel for k in pairs[0] if k.travel is not low), why

    return _patched(_Rule, "_low_travel", low_travel)


def _visit_items(merge: bool) -> Mutant:
    """Every entry its own item (*merge* false), or all of a line's entries
    in one key one item (*merge* true)."""
    real = _Rule.items

    def items(self: _Rule) -> list[Any]:
        found = real(self)
        if merge:
            return [(key, line, 0) for key, line, _visit in found]
        return [(key, line, i) for i, (key, line, _visit) in enumerate(found)]

    return _patched(_Rule, "items", items)


def _level_when_undecidable() -> Mutant:
    real = order_module.compare

    def compare(p: Any, q: Any) -> int | None:
        found = real(p, q)
        return 0 if found is None else found

    return _patched(order_module, "compare", compare)


def _coordinates_reversed() -> Mutant:
    real = order_module.compare

    def compare(p: Any, q: Any) -> int | None:
        found = real(p, q)
        if found and p[0] == q[0] and p[1] is not None and q[1] is not None:
            return -found
        return found

    return _patched(order_module, "compare", compare)


def _unweighted() -> Mutant:
    real = order_module.merge_relations

    def merge(items: Any, succ: Any, key: Any, **kwargs: Any) -> Any:
        kwargs.pop("weight", None)
        return real(items, succ, key, **kwargs)

    return _patched(order_module, "merge_relations", merge)


def _per_cooccurrence_weight() -> Mutant:
    """Each item pair weighted by its chain's margin once per co-occurrence."""

    def relations(
        cos: Any, item: Any, roots: Any, decision: Any, margin: Any
    ) -> tuple[dict[Any, float], dict[Any, int]]:
        rels: dict[Any, float] = {}
        chain_of: dict[Any, int] = {}
        for k, (x, y) in enumerate(cos):
            if decision[roots[k]]:
                pair = (item[x], item[y])
                rels[pair] = rels.get(pair, 0.0) + decision[roots[k]] * margin[roots[k]]
                chain_of.setdefault(pair, roots[k])
        return rels, chain_of

    return _patched(_Rule, "relations", staticmethod(relations))


MUTANTS: dict[str, Mutant] = {
    **{kind.value: flipped_votes(kind) for kind in VoteKind},
    "T1": without_tier(0),
    "Toff": without_tier(2),
    "T2": without_tier(3),
    "T3": without_tier(4),
    "Tplaced": without_tier(5),
    "T4": _reversed_priority(),
    "chain-carry": _unlinked(),
    "block-side": _other_block_low(),
    "items-overlap": _visit_items(merge=False),
    "items-disjoint": _visit_items(merge=True),
    "position-undecidable": _level_when_undecidable(),
    "position-coordinate": _coordinates_reversed(),
    "cycle-weight": _unweighted(),
    "chain-weight": _per_cooccurrence_weight(),
}
