"""A section's level runs: the stations its lines join at one lateral.

Edges whose ends share a lateral join their ends into one level.  A level a
line leaves and re-enters from off it splits at each re-entry: the stations
downstream of more re-entries form a later part, keyed ``root#n``.  The lane
plan places its lanes run by run; the bypass request resolver keeps loops from
two runs off one helper, since the lane plan seats a loop on its source's run.

The two callers measure the lateral differently.  The bypass request resolver
passes Stage 1.1 planned tracks (lane indices) with ``TRACK_TOLERANCE``; the
lane plan passes placed laterals at the close of Stage 6.12 with
``SAME_Y_TOLERANCE``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from typing import NamedTuple

from nf_metro.parser.model import Edge, is_bypass_v


class LevelRuns(NamedTuple):
    runs: dict[str, list[str]]
    run_of: dict[str, str]
    """The run each node lies in."""
    level_run_of: dict[str, str]
    """The unsplit level each node lies in."""
    later_parts: set[str]


def level_runs(
    nodes: Sequence[str],
    edges: Iterable[Edge],
    lateral: Callable[[str], float],
    tolerance: float,
) -> LevelRuns:
    """The level runs of *nodes* over the *edges* between them."""
    node_set = set(nodes)
    parent = {n: n for n in nodes}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    succ: dict[str, set[str]] = {}
    pred: dict[str, set[str]] = {}
    for e in edges:
        if e.source in node_set and e.target in node_set:
            succ.setdefault(e.source, set()).add(e.target)
            pred.setdefault(e.target, set()).add(e.source)
            if abs(lateral(e.source) - lateral(e.target)) <= tolerance:
                parent[find(e.source)] = find(e.target)
    level: dict[str, list[str]] = {}
    for n in nodes:
        level.setdefault(find(n), []).append(n)
    level_run_of = {n: find(n) for n in nodes}

    def downstream(starts: Sequence[str]) -> set[str]:
        seen, stack = set(), list(starts)
        while stack:
            for y in succ.get(stack.pop(), ()):
                if y not in seen:
                    seen.add(y)
                    stack.append(y)
        return seen

    def edge_source(u: str) -> str:
        seen = set()
        while is_bypass_v(u) and u not in seen:
            seen.add(u)
            feeders = sorted(p for p in pred.get(u, ()) if p in node_set)
            if not feeders:
                break
            u = feeders[0]
        return u

    runs: dict[str, list[str]] = {}
    run_of = dict(level_run_of)
    later_parts: set[str] = set()
    for root, members in level.items():
        member_set = set(members)
        reached = downstream(members)
        reentries = [
            v
            for v in sorted(members)
            if any(
                u not in member_set
                and u in reached
                and edge_source(u) not in member_set
                for u in pred.get(v, ())
            )
        ]
        below = {v: downstream([v]) | {v} for v in reentries}
        part = {n: sum(1 for v in reentries if n in below[v]) for n in members}
        if len(set(part.values())) <= 1:
            runs[root] = members
            continue
        for n in members:
            key = root if part[n] == 0 else f"{root}#{part[n]}"
            if part[n]:
                later_parts.add(key)
            runs.setdefault(key, []).append(n)
            run_of[n] = key
    return LevelRuns(runs, run_of, level_run_of, later_parts)
