"""Witnesses for the reasons a sealed lane plan records.

Each recorded reason names a rule and the ids it read.  A witness checks the
read against facts the record and the laid-out graph state independently of
the planner that wrote it: the fan plans, the edges, the placed stations and
the other recorded lanes.  Where a rule's full input is not in the record,
its witness is a necessary condition only.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path

import networkx as nx

import nf_metro.layout.lane_rules as lane_rules_module
from nf_metro.layout.constants import SAME_Y_TOLERANCE
from nf_metro.layout.geometry import lanes_run_along_y
from nf_metro.layout.lane_plan import LanePlan
from nf_metro.layout.lane_rules import LaneRule, LaneWhy
from nf_metro.layout.port_order_plan import OrderRule, PairWhy, PortOrder
from nf_metro.parser.model import MetroGraph

CROSSING_RULES = frozenset(
    {
        LaneRule.SEAM_OPPOSED_CROSSING,
        LaneRule.SEAM_PIN_CROSSING,
        LaneRule.TURN_CROSSING,
        LaneRule.INTERLEAVE_CROSSING,
        LaneRule.CORRIDOR_JOIN_CROSSING,
        LaneRule.MERGE_CYCLE_CROSSING,
        LaneRule.LATER_PART_BUNDLES,
    }
)
"""The rules a forced crossing records."""

_FILL_RULES = frozenset({LaneRule.FILL_PAST, LaneRule.HAND_OVER, LaneRule.RUN_FLOOR})


def member_docstrings(path: Path, enum_name: str) -> dict[str, str]:
    """Each member of *enum_name* in *path* with the string literal after it."""
    tree = ast.parse(path.read_text())
    (cls,) = [
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == enum_name
    ]
    out: dict[str, str] = {}
    body = cls.body
    for stmt, after in zip(body, [*body[1:], None]):
        if not isinstance(stmt, ast.Assign):
            continue
        (target,) = stmt.targets
        assert isinstance(target, ast.Name)
        if (
            isinstance(after, ast.Expr)
            and isinstance(after.value, ast.Constant)
            and isinstance(after.value.value, str)
        ):
            out[target.id] = after.value.value
        else:
            out[target.id] = ""
    return out


READING_RULES = frozenset(
    LaneRule[name]
    for name, doc in member_docstrings(
        Path(lane_rules_module.__file__), "LaneRule"
    ).items()
    if "Reads:" in doc
)
"""The rules whose member states what its entries read."""


def lateral(graph: MetroGraph, node: str) -> float:
    """*node*'s placed coordinate across its section's lanes."""
    station = graph.stations[node]
    section = graph.sections[station.section_id]
    return station.y if lanes_run_along_y(section.direction) else station.x


def _fill_lane(why: LaneWhy) -> int:
    """The lane *why* held when its run filled: before an end pin replaced
    it and before its run closed up."""
    while why.rule is LaneRule.END_PIN and why.over is not None:
        why = why.over
    lane = why.lane
    for step in why.then:
        if step.rule is not LaneRule.CLOSE_UP:
            lane = step.lane
    return lane


def _section_nodes(graph: MetroGraph, node: str, lid: str) -> Iterator[str]:
    """The stations of *node*'s section carrying *lid*."""
    section_id = graph.stations[node].section_id
    for other, station in graph.stations.items():
        if station.section_id == section_id and lid in graph.station_lines(other):
            yield other


def fan_slots(graph: MetroGraph) -> dict[tuple[str, str], int]:
    return {
        (carrier.station_id, slot.line_id): slot.slot
        for plan in graph.fan_plans
        if plan.owns_geometry
        for carrier in plan.offset_carriers
        for slot in carrier.assignments
    }


def _feeds(graph: MetroGraph, source: str, target: str, lid: str) -> bool:
    """Whether *lid* runs from *source* to *target*, through junctions only."""
    return any(
        e.line_id == lid
        and (
            e.source == source
            or e.source in graph.junction_ids
            and _feeds(graph, source, e.source, lid)
        )
        for e in graph.edges_to(target)
    )


def _lane_failure(
    graph: MetroGraph,
    plan: LanePlan,
    key: tuple[str, str],
    why: LaneWhy,
    slots: dict[tuple[str, str], int],
) -> str | None:
    """Why *why*, the reason recorded at *key*, fails its witness, or
    ``None``."""
    whys = plan.tracks.why
    node, lid = key
    rule, read = why.rule, why.read
    lines = set(graph.lines)

    def lane_of(n: str, m: str = lid) -> int | None:
        found = whys.get((n, m))
        return None if found is None else found.final

    if rule is LaneRule.FAN_SLOT:
        ok = len(read) == 1 and slots.get((read[0], lid)) == why.lane
    elif rule in (LaneRule.PART_KEEP, LaneRule.BUNDLE_KEEP):
        ok = (
            len(read) == 1
            and read[0] in graph.stations
            and lane_of(read[0]) == why.lane
        )
        if ok and rule is LaneRule.PART_KEEP:
            ok = abs(lateral(graph, read[0]) - lateral(graph, node)) <= (
                SAME_Y_TOLERANCE
            )
        if ok and rule is LaneRule.BUNDLE_KEEP:
            ok = set(graph.station_lines(node)) <= set(graph.station_lines(read[0]))
    elif rule is LaneRule.JUNCTION:
        ok = (
            node in graph.junction_ids
            and len(read) == 1
            and _feeds(graph, read[0], node, lid)
            and lane_of(read[0]) == why.final
        )
    elif rule is LaneRule.LOOP_RIDER:
        ok = bool(read) and all(
            lane_of(s) in (None, why.lane) for s in read if s in graph.stations
        )
    elif rule in (LaneRule.SEAM_PIN, LaneRule.FAN_SEAM):
        ok = (
            len(read) == 2
            and all(r in graph.ports for r in read)
            and not graph.ports[read[0]].is_entry
            and graph.ports[read[1]].is_entry
            and _feeds(graph, read[0], read[1], lid)
        )
        if ok and rule is LaneRule.SEAM_PIN:
            ok = lane_of(read[0]) == why.lane
        if ok and rule is LaneRule.FAN_SEAM:
            entry_section = graph.ports[read[1]].section_id
            ok = any(
                graph.stations[n].section_id == entry_section
                for n, m in slots
                if m == lid
            )
    elif rule is LaneRule.FILL_PAST:
        ok = len(read) == 1 and any(
            _fill_lane(whys[(n, read[0])]) + 1 == why.lane
            for n in _section_nodes(graph, node, read[0])
            if (n, read[0]) in whys
        )
    elif rule is LaneRule.HAND_OVER:
        ok = len(read) == 1 and any(
            (n, lid) in whys and _fill_lane(whys[(n, read[0])]) == why.lane
            for n in _section_nodes(graph, node, read[0])
            if (n, read[0]) in whys
        )
    elif rule is LaneRule.RUN_FLOOR:
        ok = (
            len(read) == 1
            and read[0] in lines
            and not any(
                m != lid
                and whys[(node, m)].rule in _FILL_RULES
                and _fill_lane(whys[(node, m)]) < why.lane
                for m in graph.station_lines(node)
                if (node, m) in whys
            )
        )
    elif rule is LaneRule.END_PIN:
        section = graph.sections[graph.stations[node].section_id]
        ok = lid in section.lane_ends and node in graph.line_reach(
            lid, section.lane_end_seeds.get(lid, ())
        )
    elif rule in (LaneRule.SEAM_FILL, LaneRule.SEAMED_SIDE, LaneRule.BUNDLED_PART):
        ok = bool(read) and set(read) <= lines
    else:
        ok = True
    if not ok:
        return f"{rule.name}: {key} reads {read}"
    previous = why.lane
    for step in why.then:
        if step.lane == previous:
            return f"{step.rule.name}: {key} step leaves {previous}"
        if step.rule is LaneRule.BELOW_PIN and not any(
            _fill_lane(whys[(n, step.read[0])]) > step.lane
            for n in _section_nodes(graph, node, step.read[0])
            if (n, step.read[0]) in whys
        ):
            return f"{step.rule.name}: {key} not below {step.read}"
        previous = step.lane
    return None


def _order_failures(graph: MetroGraph, order: PortOrder) -> Iterator[str]:
    lines = order.lines or ()
    if order.rule is OrderRule.UNDECIDED and (order.lines or order.pairs):
        yield f"UNDECIDED: {order.port_id} holds an order"
    steps = [b - a for a, b in zip(order.lanes, order.lanes[1:])]
    if order.rule is OrderRule.EXIT_LANES and not (
        all(d > 0 for d in steps) or all(d < 0 for d in steps)
    ):
        yield f"EXIT_LANES: {order.port_id} lanes {order.lanes}"
    for (a, b), pair in zip(zip(lines, lines[1:]), order.pairs):
        if not _pair_holds(graph, order.port_id, a, b, pair):
            yield f"{pair.rule.name}: {order.port_id} {a} {b} reads {pair.via}"


def _pair_holds(graph: MetroGraph, port_id: str, a: str, b: str, pair: PairWhy) -> bool:
    via = pair.via
    if pair.rule in (
        OrderRule.LATERAL,
        OrderRule.PLACED,
        OrderRule.JOINS,
        OrderRule.UPSTREAM_RANK,
    ):
        return (
            len(via) == 2
            and (pair.rule is not OrderRule.LATERAL or via[0] != via[1])
            and a in graph.station_lines(via[0])
            and b in graph.station_lines(via[1])
        )
    if pair.rule is OrderRule.BUNDLE:
        entry_lines = set(graph.station_lines(port_id))
        return (
            bool(via)
            and _feeds(graph, via[0], port_id, a)
            and _feeds(graph, via[-1], port_id, b)
            and all(len(entry_lines & set(graph.station_lines(n))) >= 2 for n in via)
        )
    return True


def _offset_failures(graph: MetroGraph, plan: LanePlan) -> Iterator[str]:
    """Perpendicular offsets their column or order does not support."""
    tracks = plan.tracks
    for port_id, whys in tracks.perpendicular_why.items():
        for rule in (LaneRule.PERPENDICULAR_COLUMN, LaneRule.PERPENDICULAR_ORDER):
            laid = {lid: why for lid, why in whys.items() if why.rule is rule}
            if not laid:
                continue
            (read,) = {why.read for why in laid.values()}
            if rule is LaneRule.PERPENDICULAR_COLUMN:
                held = {lid: tracks.why.get((read[0], lid)) for lid in laid}
                ok = all(h is not None for h in held.values()) and any(
                    len({laid[lid].lane - sign * held[lid].final for lid in laid}) == 1
                    for sign in (1, -1)
                )
            else:
                order = plan.port_orders.orders[read[0]].lines or ()
                by_lane = sorted(laid, key=lambda lid: laid[lid].lane)
                ranked = [lid for lid in order if lid in laid]
                lanes = [laid[lid].lane for lid in by_lane]
                kept = (
                    [tracks.why[(read[1], lid)].final for lid in by_lane]
                    if len(read) == 2
                    else list(range(len(by_lane)))
                )
                ok = by_lane in (ranked, ranked[::-1]) and [
                    y - x for x, y in zip(lanes, lanes[1:])
                ] == [abs(y - x) for x, y in zip(kept, kept[1:])]
            if not ok:
                yield f"{rule.name}: {port_id} reads {read}"


def witness_failures(graph: MetroGraph, plan: LanePlan) -> list[str]:
    """Each recorded reason in *plan* its witness does not support."""
    slots = fan_slots(graph)
    found = []
    for key, why in plan.tracks.why.items():
        for decision in why.decisions():
            failure = _lane_failure(graph, plan, key, decision, slots)
            if failure:
                found.append(failure)
    offsets = {
        ("offset", port_id, lid): why
        for port_id, laid in plan.tracks.perpendicular_why.items()
        for lid, why in laid.items()
    }
    for key, why in [*plan.tracks.why.items(), *offsets.items()]:
        found.extend(
            f"{step.rule.name}: {key} step reads nothing"
            for decision in why.decisions()
            for step in decision.then
            if step.rule in READING_RULES and not step.read
        )
    for crossing in plan.tracks.forced:
        if crossing.rule not in CROSSING_RULES:
            found.append(f"{crossing.rule.name}: crossing at {crossing.port}")
    found.extend(_offset_failures(graph, plan))
    for order in plan.port_orders:
        found.extend(_order_failures(graph, order))
    return found


def read_cycles(
    graph: MetroGraph,
    whys: Mapping[tuple[str, str], LaneWhy],
    offsets: Mapping[str, Mapping[str, LaneWhy]],
) -> list[list[tuple[str, ...]]]:
    """Each cycle of decisions whose reads lead back to it.

    A decision reading a station or port reads that node's lane for the same
    line in *whys*; a perpendicular offset in *offsets* is its own decision,
    keyed apart from the port's lane."""
    reads = nx.DiGraph()

    def add(at: tuple[str, ...], why: LaneWhy, lid: str) -> None:
        for node in (*why.read, *(n for step in why.then for n in step.read)):
            if node in graph.stations and (node, lid) in whys and (node, lid) != at:
                reads.add_edge(at, (node, lid))

    for key, why in whys.items():
        add(key, why, key[1])
    for port_id, laid in offsets.items():
        for lid, why in laid.items():
            add(("offset", port_id, lid), why, lid)
    return [list(cycle) for cycle in nx.simple_cycles(reads)]


def rule_sentences(text: str) -> list[str]:
    """*text*'s statements: the drawing rules served and the facts read are
    citations, which members may share."""
    flat = " ".join(text.split()).split(" Reads: ")[0]
    return [
        s
        for s in re.split(r"(?<=[.;:])\s+", flat)
        if len(s.split()) >= 5 and not s.startswith("Serves drawing")
    ]


def repeated_statements(
    enums: Iterable[tuple[Path, str]], elsewhere: str
) -> list[tuple[str, str, str]]:
    """Each sentence of a member of *enums* that *elsewhere* or an earlier
    member repeats."""
    seen: dict[str, str] = {}
    repeated = []
    for path, name in enums:
        for member, doc in member_docstrings(path, name).items():
            for sentence in rule_sentences(doc):
                if sentence in elsewhere:
                    repeated.append((member, "a docstring", sentence))
                if sentence in seen:
                    repeated.append((member, seen[sentence], sentence))
                seen[sentence] = member
    return repeated
