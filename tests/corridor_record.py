"""A corridor record read entry by entry, each entry under a name built from
lines and strips, so that a test names the entries it expects without
depending on the order the record holds them in."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from itertools import pairwise

from nf_metro.layout.corridor_order import (
    CorridorRecord,
    LegEnd,
    block_name,
    key_name,
    strip_name,
)
from nf_metro.layout.corridor_rules import CorridorWhy, VoteRead


def short(text: str) -> str:
    """*text* with a fork junction written ``J:`` and a merge junction ``M:``."""
    return text.replace("__junction_", "J:").replace("__merge_", "M:")


def _end(end: LegEnd) -> str:
    edge = f"{end.edge[0]}>{end.edge[1]}({end.edge[2]})"
    return f"{short(edge)} {end.leg} {'start' if end.at_start else 'end'}"


def _vote(vote: VoteRead) -> str:
    return f"{vote.kind.name}{'+' if vote.agrees else '-'} {_end(vote.end)}"


def show(why: CorridorWhy) -> str:
    """*why* in full: its rule, what it read, its votes as a multiset, the
    rules in play and, through every decision it rests on, the same."""
    parts = [why.rule.name]
    if why.read:
        parts.append("read(" + short(", ".join(why.read)) + ")")
    if why.votes:
        parts.append("votes(" + ", ".join(sorted(map(_vote, why.votes))) + ")")
    if why.over:
        parts.append("over(" + ", ".join(r.name for r in why.over) + ")")
    if why.by:
        parts.append("by[" + "; ".join(map(show, why.by)) + "]")
    return " ".join(parts)


def whys(record: CorridorRecord) -> Iterator[tuple[str, str, CorridorWhy]]:
    """Every why of *record*, with the name of the place holding it and what
    that place states beside it."""
    orders = record.orders
    for key, items in orders.orders.items():
        for x, y in pairwise(items):
            assert y.why is not None
            yield f"item {key_name(key)} {x.line}<{y.line}", "", y.why
    for strip, why in orders.low_why.items():
        yield f"low {strip_name(strip)}", f"{orders.low_travel[strip].value} ", why
    for c in record.crossings:
        corner = "" if c.corner is None else f"at {_end(c.corner)} "
        assert c.why is not None
        yield f"crossing {key_name(c.key)} {'x'.join(c.lines)}", corner, c.why
    for group in record.seats.groups:
        for block in group.blocks:
            name = block_name(block)
            if block.seat is not None:
                yield f"block {name}", f"side {block.side} ", block.seat
            for lane in block.lanes:
                at = f"{name} {lane.line}@{lane.index}"
                if lane.why is not None:
                    yield f"lane {at}", "", lane.why
                if lane.after is not None:
                    yield f"after {at}", "", lane.after
        for (low, high), why in zip(pairwise(group.blocks), group.order_why):
            yield f"order {block_name(low)}<{block_name(high)}", "", why
        for (low_at, high_at, gap), why in zip(group.spacings, group.spacing_why):
            low, high = group.blocks[low_at], group.blocks[high_at]
            yield f"spacing {block_name(low)}|{block_name(high)}", f"{gap:g} ", why


def entries(record: CorridorRecord) -> dict[str, list[str]]:
    """Every entry of *record*, shown, under its name."""
    found: dict[str, list[str]] = defaultdict(list)
    for name, stated, why in whys(record):
        found[name].append(stated + show(why))
    return {name: sorted(shown) for name, shown in found.items()}
