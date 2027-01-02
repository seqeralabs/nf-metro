"""The corridor membership record against the routes the render draws.

The record (:mod:`nf_metro.layout.corridor_membership`) names, from
the decided corridor paths and the grid alone, every strip each inter-section
connection runs through.  The census reads the drawn polylines and boxes
through :mod:`corridor_membership_oracle` and counts, per curated map:

- C1 unnamed: a drawn connection the record states no legs for, or a drawn
  run the grid cannot place;
- C2 inconsistent: one drawn bundle (parallel runs within a lane pitch) named
  by two keys;
- C3 non-facing: a recorded boundary that is not the occupant adjacent to the
  strip in that band, by the drawn boxes;
- C4 split region: two drawn runs of one recorded key in one band with a box
  between them;
- C5 per connection, the recorded leg sequence (key and span) against the
  drawn one;
- C6 per key, the recorded entries against the drawn legs in that strip.

Each count is 0 but for the rows of ``RATCHET``.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import Any

import corridor_membership_oracle as oracle
import pytest
from corpus_sweep import CORRIDOR_REDECISIONS, corpus_check, corpus_observed_render

from nf_metro.api import prepare_graph, resolve_theme
from nf_metro.layout import corridor_membership as membership_module
from nf_metro.layout.constants import CURVE_RADIUS
from nf_metro.layout.corridor_membership import (
    CorridorKey,
    CorridorMembership,
    Leg,
    corridor_membership,
)
from nf_metro.layout.routing.common import Direction
from nf_metro.render.svg import ObservedRenderPlan, build_render_plan

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"
FIXTURES = ROOT / "tests" / "fixtures"
TOPOLOGIES = EXAMPLES / "topologies"
CURATED = tuple(
    p
    for p in sorted([*EXAMPLES.rglob("*.mmd"), *FIXTURES.rglob("*.mmd")])
    if "invalid" not in p.parts and not p.stem.startswith("seed_")
)
RATCHET = ROOT / "tests" / "data" / "corridor_membership_ratchet.txt"
UNRESOLVED = {
    "examples/topologies/left_exit_sink_below.mmd": "the left-exit drop's "
    "lead passes under a shorter row-mate of its tall source, a level no "
    "predicate decides: for the corridor choice from structure (#2094 "
    "7rp-7)",
}
"""Maps whose drawn routes the record does not state, by why and by the
#2094 step that owns the decision."""
CHECKS = ("C1", "C2", "C3", "C4", "C5", "C6")

EdgeKey = tuple[str, str, str]
Patch = Callable[[pytest.MonkeyPatch], None]
Key = tuple[Any, ...]
"""A corridor key as the oracle names it: ``(axis, low, high, travel)``."""


def _key(key: CorridorKey) -> Key:
    forward = key.travel in (Direction.D, Direction.R)
    return key.axis, key.low, key.high, 1 if forward else -1


def _edge(edge: EdgeKey) -> str:
    return "|".join(edge)


# ---- the run templates


def test_no_run_template_is_the_mirror_image_of_another() -> None:
    """The lookup mirrors a stated template to the sides it does not name, so
    an entry equal to another's mirror image is a second owner of one rule."""
    stated = membership_module._TEMPLATES
    copies = []
    for key, pattern in stated.items():
        if not isinstance(pattern, str):
            continue
        for mirror in ("x", "y", "xy"):
            text: str | None = pattern
            image: tuple[Any, ...] = key
            for axis in mirror:
                text = text and membership_module._mirrored(text, axis)
                names = {
                    **membership_module._MIRRORED_NAMES[axis],
                    **membership_module._MIRRORED_SIDES[axis],
                }
                image = tuple(names.get(part, part) for part in image)
            if text is not None and image != key and stated.get(image) == text:
                copies.append((key, mirror, image))
    assert not copies


# ---- the census


@dataclass(frozen=True)
class Census:
    """The rows each check counts on one map."""

    rows: Mapping[str, frozenset[str]]

    def failing(self) -> dict[str, list[str]]:
        return {check: sorted(rows) for check, rows in self.rows.items() if rows}


def _recorded(legs: Sequence[Leg]) -> list[tuple[Key, tuple[int, int]]]:
    return [(_key(leg.key), leg.span) for leg in legs if leg.key is not None]


def _drawn(legs: Sequence[oracle.DrawnLeg]) -> list[tuple[Any, ...]]:
    named = ("beside", "crossing", "diagonal")
    return [
        (leg.key, leg.span) if leg.kind == "corridor" else ("?", leg.kind)
        for leg in legs
        if leg.kind not in named
    ]


def _bands(span: tuple[int, int]) -> range:
    step = 1 if span[1] >= span[0] else -1
    return range(span[0], span[1] + step, step)


def _band_boxes(grid: oracle.Grid, axis: str, band: int) -> list[str]:
    return [
        sid
        for sid in grid.box
        if grid.along_idx(sid, axis)[0] <= band <= grid.along_idx(sid, axis)[1]
    ]


def _faces(grid: oracle.Grid, key: Key, band: int) -> bool:
    """Whether *key*'s boundaries are the occupants adjacent across one free
    strip of *band*, by the drawn boxes."""
    axis, low, high = key[0], key[1], key[2]
    boxes = _band_boxes(grid, axis, band)
    if not set(low) | set(high) <= set(boxes):
        return False
    lo = max((grid.box[s][axis][1] for s in low), default=float("-inf"))
    hi = min((grid.box[s][axis][0] for s in high), default=float("inf"))
    if lo > hi + oracle.TOL:
        return False
    return not any(
        grid.box[s][axis][0] < hi - oracle.TOL
        and grid.box[s][axis][1] > lo + oracle.TOL
        for s in boxes
        if s not in low and s not in high
    )


def _bundles(
    runs: Sequence[tuple[float, float, float, Key]],
) -> Iterator[list[tuple[float, float, float, Key]]]:
    """Runs of one band and travel chained into drawn bundles: each within
    :data:`oracle.LANE_PITCH` of its neighbour laterally, overlapping it
    along."""
    pending = sorted(runs)
    while pending:
        bundle = [pending.pop(0)]
        grown = True
        while grown:
            grown = False
            for run in list(pending):
                if any(
                    abs(run[0] - m[0]) < oracle.LANE_PITCH
                    and run[1] < m[2] - oracle.TOL
                    and m[1] < run[2] - oracle.TOL
                    for m in bundle
                ):
                    bundle.append(run)
                    pending.remove(run)
                    grown = True
        yield bundle


def census(
    membership: CorridorMembership,
    decided: Sequence[EdgeKey],
    observed: ObservedRenderPlan,
) -> Census:
    """The census of *membership* for the *decided* connections against the
    render *observed*."""
    plan = observed.plan
    dm = oracle.drawn_map(plan.graph, plan)
    grid = oracle.Grid(dm)
    drawn = oracle.drawn_legs(dm)
    rows: dict[str, set[str]] = {check: set() for check in CHECKS}
    decided_edges = set(decided)
    edges = [edge for edge in drawn if edge in decided_edges]
    edge_set = set(edges)

    drawn_at: dict[tuple[Key, int], list[float]] = defaultdict(list)
    by_band: dict[tuple[str, int, int], list[tuple[float, float, float, Key]]]
    by_band = defaultdict(list)
    for edge in edges:
        for leg in drawn[edge]:
            if leg.kind != "corridor" or leg.run is None or leg.key is None:
                continue
            axis, c, lo, hi = leg.run
            for band in _bands(leg.span):
                by_band[(axis, band, leg.key[3])].append((c, lo, hi, leg.key))
                drawn_at[(leg.key, band)].append(c)

    for edge in edges:
        legs = membership.legs.get(edge)
        sequence = _drawn(drawn[edge])
        if legs is None or any(item[0] == "?" for item in sequence):
            rows["C1"].add(_edge(edge))
        if legs is not None and _recorded(legs) != sequence:
            rows["C5"].add(_edge(edge))
        for index, leg in enumerate(legs or ()):
            if leg.key is None:
                continue
            for band in _bands(leg.span):
                if not _faces(grid, _key(leg.key), band):
                    rows["C3"].add(f"{_edge(edge)} leg {index} band {band}")
                cs = drawn_at.get((_key(leg.key), band), [])
                if any(
                    grid.box[s][leg.key.axis][0] < max(cs) - oracle.TOL
                    and grid.box[s][leg.key.axis][1] > min(cs) + oracle.TOL
                    for s in _band_boxes(grid, leg.key.axis, band)
                    if cs
                ):
                    rows["C4"].add(f"{_key(leg.key)} band {band}")

    for (axis, band, _travel), runs in by_band.items():
        for bundle in _bundles(runs):
            if len({(key[1], key[2]) for *_, key in bundle}) > 1:
                rows["C2"].add(f"{axis} band {band} at {round(bundle[0][0], 1)}")

    def ordinal_entries(
        entries: Mapping[EdgeKey, Sequence[tuple[Key, tuple[int, int]]]],
    ) -> dict[Key, Counter[tuple[str, int, tuple[int, int]]]]:
        out: dict[Key, Counter[tuple[str, int, tuple[int, int]]]] = defaultdict(Counter)
        for edge, sequence in entries.items():
            for ordinal, (key, span) in enumerate(sequence):
                out[key][(_edge(edge), ordinal, span)] += 1
        return out

    recorded_entries: dict[EdgeKey, list[tuple[Key, tuple[int, int]]]] = {}
    for key, entries in membership.members.items():
        for entry in entries:
            if entry.edge not in edge_set:
                continue
            legs = membership.legs[entry.edge]
            ordinal = sum(1 for leg in legs[: entry.leg] if leg.key is not None)
            seq = recorded_entries.setdefault(entry.edge, [])
            seq.append((ordinal, _key(key), entry.span))  # type: ignore[arg-type]
    recorded_by_key = ordinal_entries(
        {
            edge: [(key, span) for _o, key, span in sorted(seq)]  # type: ignore[misc]
            for edge, seq in recorded_entries.items()
        }
    )
    drawn_by_key = ordinal_entries(
        {
            edge: [item for item in _drawn(drawn[edge]) if item[0] != "?"]
            for edge in edges
            if edge in membership.legs
        }
    )
    for key in recorded_by_key.keys() | drawn_by_key.keys():
        if recorded_by_key.get(key, Counter()) != drawn_by_key.get(key, Counter()):
            rows["C6"].add(str(key))
    return Census({check: frozenset(found) for check, found in rows.items()})


# ---- the ratchet


def _rel(path: Path) -> str:
    return str(path.relative_to(ROOT))


@cache
def _ratchet_lines() -> tuple[tuple[str, str, str, str], ...]:
    """The ratchet's ``<map> <check> <row>  # <reason>`` lines."""
    out = []
    for line in RATCHET.read_text().splitlines():
        body, _, reason = line.partition("#")
        if body.strip():
            rel, check, row = re.split(r"\s+", body.strip(), maxsplit=2)
            out.append((rel, check, row, reason))
    return tuple(out)


@cache
def _ratchet() -> dict[str, dict[str, frozenset[str]]]:
    """Per map and check, the rows the census may count."""
    out: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for rel, check, row, _reason in _ratchet_lines():
        out[rel][check].add(row)
    return {
        rel: {check: frozenset(rows) for check, rows in checks.items()}
        for rel, checks in out.items()
    }


def _map_census(path: Path, *patches: Patch) -> Census | None:
    """The census of the map's corridor membership against its render; under
    *patches*, of the membership its last corridor stage builds with them."""
    observed = corpus_observed_render(path)
    found = CORRIDOR_REDECISIONS[path]
    if observed is None or found.plan is None or found.stage is None:
        return None
    membership = found.membership
    if patches:
        with pytest.MonkeyPatch.context() as mp:
            for patch in patches:
                patch(mp)
            membership = membership_module.corridor_membership(*found.stage)
    assert membership is not None
    return census(membership, list(found.plan.paths), observed)


@corpus_check(
    pytest.param(p, marks=pytest.mark.xfail(strict=True, reason=UNRESOLVED[rel]))
    if (rel := str(p.relative_to(ROOT))) in UNRESOLVED
    else p
    for p in CURATED
)
def test_the_record_names_every_drawn_corridor(path: Path) -> None:
    """C1 to C6 count only the ratchet's rows, and every ratchet row is
    counted."""
    result = _map_census(path)
    if result is None:
        pytest.skip("no corridor plan rendered")
    allowed = _ratchet().get(_rel(path), {})
    assert {
        check: sorted(rows - allowed.get(check, frozenset()))
        for check, rows in result.rows.items()
        if rows - allowed.get(check, frozenset())
    } == {}
    assert {
        check: sorted(rows - result.rows[check])
        for check, rows in allowed.items()
        if rows - result.rows[check]
    } == {}


@corpus_check(CURATED)
def test_building_the_record_writes_nothing(path: Path) -> None:
    """Building the membership leaves the graph and the decided paths as it
    found them."""
    corpus_observed_render(path)
    stage = CORRIDOR_REDECISIONS[path].stage
    if stage is None:
        pytest.skip("no corridor stage ran")
    ctx, paths = stage

    def state() -> str:
        return repr((sorted(vars(ctx.graph).items()), paths))

    before = state()
    corridor_membership(ctx, paths)
    assert state() == before


@corpus_check(CURATED)
def test_one_line_enters_a_key_once_per_trip(path: Path) -> None:
    """Rule 6: no two entries of one line on one leg of one connection, and
    one connection holds a key twice only on a true re-entry, with another
    key between."""
    corpus_observed_render(path)
    membership = CORRIDOR_REDECISIONS[path].membership
    if membership is None:
        pytest.skip("no corridor stage ran")
    doubled = [
        (_edge(entry.edge), entry.leg)
        for entries in membership.members.values()
        for entry, n in Counter(entries).items()
        if n > 1
    ]
    assert doubled == []
    for edge, legs in membership.legs.items():
        keys = [leg.key for leg in legs if leg.key is not None]
        assert all(a != b for a, b in zip(keys, keys[1:])), _edge(edge)


def test_every_ratchet_row_cites_a_known_abort() -> None:
    """A ratchet row is a known ``validate=True`` abort whose drawn route
    the census cannot match, citing its entry."""
    from test_validate_flag_idempotent import VALIDATE_ABORTS

    for rel, check, row, reason in _ratchet_lines():
        stem = Path(rel).relative_to("tests/fixtures").with_suffix("")
        assert str(stem) in VALIDATE_ABORTS, (rel, check, row)
        assert f"VALIDATE_ABORTS[{str(stem)!r}]" in reason, (rel, check, row)


# ---- witnesses and mutants


def _clean(path: Path) -> bool:
    result = _map_census(path)
    return result is not None and result.failing() == {}


def _legs(path: Path, edge: str) -> list[tuple[Key, tuple[int, int]]]:
    corpus_observed_render(path)
    membership = CORRIDOR_REDECISIONS[path].membership
    assert membership is not None
    return _recorded(membership.legs[tuple(edge.split("|"))])  # type: ignore[index]


_X, _Y = "x", "y"
WITNESSES = [
    pytest.param(
        TOPOLOGIES / "right_entry_wrap_bundle.mmd",
        "source__exit_right|target__entry_right|dna",
        [
            ((_X, ("source",), (), 1), (0, 0)),
            ((_Y, (), ("target",), 1), (1, 1)),
            ((_X, ("target",), (), 1), (1, 1)),
        ],
        id="LR",
    ),
    pytest.param(
        TOPOLOGIES / "manual_rl_row_nonconsumer_bypass.mmd",
        "__junction_consensus__exit_left|reporting__entry_right|rna",
        [
            ((_Y, ("variant_calling",), (), -1), (2, 2)),
            ((_X, ("realign",), ("consensus",), 1), (1, 1)),
            ((_X, ("realign",), (), 1), (2, 2)),
            ((_Y, ("realign",), (), -1), (1, 1)),
            ((_X, (), ("realign",), -1), (2, 2)),
            ((_X, ("reporting",), ("realign",), -1), (1, 1)),
        ],
        id="RL",
    ),
    pytest.param(
        TOPOLOGIES / "lr_to_tb_top_cross_col.mmd",
        "__junction_src_sec__exit_right|tgt_sec__entry_top|a",
        [
            ((_X, ("src_sec",), ("mid_sec",), 1), (0, 0)),
            ((_Y, ("src_sec",), ("tgt_sec",), -1), (0, 0)),
        ],
        id="TB",
    ),
    pytest.param(
        TOPOLOGIES / "bt_top_exit_junction_stacked_fork_two_lines.mmd",
        "__junction_b__exit_top|d__entry_bottom|l2",
        [
            ((_Y, ("c",), ("b",), 1), (1, 1)),
            ((_X, ("c",), (), -1), (1, 1)),
            ((_Y, ("d",), ("c",), -1), (1, 1)),
        ],
        id="BT",
    ),
]


@pytest.mark.parametrize(("path", "edge", "legs"), WITNESSES)
def test_a_witness_records_its_drawn_gaps_and_bands(
    path: Path, edge: str, legs: list[tuple[Key, tuple[int, int]]]
) -> None:
    """Per flow direction, one connection's gap and band legs are stated,
    and its whole map's census is clean."""
    assert _legs(path, edge) == legs
    assert _clean(path)


def test_the_published_riboseq_map_is_recorded_as_drawn() -> None:
    assert _clean(EXAMPLES / "riboseq_metro.mmd")


def test_facing_ports_on_one_x_are_joined_by_a_riser_between_their_columns() -> None:
    """With no gap between their columns a right exit and the left entry a row
    below stand on one x.  The record states the riser of any other such pair,
    so the gap opens to hold it and both its corners draw at full radius."""
    path = TOPOLOGIES / "corridor_fed_trunk_output_spur.mmd"
    graph = prepare_graph(
        path.read_text(),
        source_dir=str(path.parent),
        layout_options={"section_x_gap": 0.0},
    )
    plan = build_render_plan(graph, resolve_theme(graph))
    edge = ("corr_sec__exit_right", "main_sec__entry_left", "l1")
    drawn = next(
        i
        for i, r in enumerate(plan.routes)
        if (r.edge.source, r.edge.target, r.line_id) == edge
    )
    (x0, y0), (x1, y1), (x2, y2), (x3, y3) = plan.route_polylines[drawn]
    assert x0 < x1 == x2 < x3
    assert y0 == y1 < y2 == y3
    assert plan.route_curve_radii[drawn] == (CURVE_RADIUS, CURVE_RADIUS)


@pytest.mark.parametrize("section_x_gap", [None, 0.0])
def test_the_hop_out_of_a_merge_travels_into_its_entry(
    section_x_gap: float | None,
) -> None:
    """A merge junction stands before or past the entry port it feeds, as the
    gap leaves it; the merged line runs into the port from outside the box and
    its other feeder joins it on the way down."""
    path = ROOT / "tests" / "data" / "canvas_placement" / "f8500517.mmd"
    graph = prepare_graph(
        path.read_text(), layout_options={"section_x_gap": section_x_gap}
    )
    plan = build_render_plan(graph, resolve_theme(graph))
    drawn = {
        r.edge.source: points
        for r, points in zip(plan.routes, plan.route_polylines, strict=True)
        if r.edge.target == "__merge_sec3__entry_left__l1"
    }
    trunk = drawn["__junction_sec0__exit_right"]
    end, before = trunk[-1], trunk[-2]
    assert end[0] == graph.stations["sec3__entry_left"].x
    assert before[0] < end[0] and before[1] == end[1]
    assert drawn["__junction_sec1__exit_right"][-1][0] == before[0]


def test_a_jog_between_overlapping_columns_is_named_by_the_boxes_it_passes() -> None:
    """Two columns whose boxes overlap leave no free gap between them: a jog
    there is drawn under one column's box and over the other's, and is named
    by both strips.  The same jog drawn through a box is in no strip.

    The layout: column 0 stacks b over c, and c reaches 8 px past the left
    edge of d, which stands in column 1 level with b.  A route leaves c's
    right side, climbs, jogs left at a height below d and between b and c,
    and climbs again into d's left side."""
    box = {
        "b": (0, 1, (156.0, 248.0, 220.0, 100.0)),
        "c": (0, 2, (180.0, 426.0, 280.0, 100.0)),
        "d": (1, 1, (452.0, 248.0, 160.0, 100.0)),
    }
    dm = oracle.DrawnMap(
        sections={
            sid: {
                "dir": "LR",
                "col": col,
                "row": row,
                "cs": 1,
                "rs": 1,
                "box": rect,
                "drawn": True,
            }
            for sid, (col, row, rect) in box.items()
        },
        packs=(),
        ports={"c__exit_right": ("c", "right"), "d__entry_left": ("d", "left")},
        routes=(),
    )
    grid = oracle.Grid(dm)
    poly = [
        (460.0, 476.0),
        (476.0, 476.0),
        (476.0, 374.0),
        (436.0, 374.0),
        (436.0, 302.0),
        (452.0, 302.0),
    ]
    ends = [
        oracle._port_of(dm, grid, node, at)
        for node, at in (("c__exit_right", poly[0]), ("d__entry_left", poly[-1]))
    ]
    jog = [run for run in oracle.edge_runs(grid, poly, *ends) if run.axis == _Y][1]
    assert [(leg.key, leg.span) for leg in jog.legs] == [
        ((_Y, ("d",), (), -1), (1, 1)),
        ((_Y, ("b",), ("c",), -1), (0, 0)),
    ]
    low, high = grid.box["d"][_Y]
    assert not low < jog.c < high
    through = (low + high) / 2
    planted = [(x, through if y == jog.c else y) for x, y in poly]
    struck = next(
        run
        for run in oracle.edge_runs(grid, planted, *ends)
        if run.axis == _Y and run.c == through
    )
    assert [leg.kind for leg in struck.legs] == ["inside"]


# ---- mutants of the record: each makes a clean witness's census fail


def _mapped_legs(
    rewrite: Callable[[Any, tuple[Leg, ...]], tuple[Leg, ...]],
) -> Patch:
    """A record whose every connection's legs pass through *rewrite*."""
    real = membership_module.edge_legs

    def legs(grid: Any, e: Any) -> tuple[Leg, ...] | None:
        found = real(grid, e)
        return None if found is None else rewrite(e, found)

    return lambda mp: mp.setattr(membership_module, "edge_legs", legs)


def _rekeyed(change: Callable[[Any, CorridorKey], CorridorKey]) -> Patch:
    return _mapped_legs(
        lambda e, legs: tuple(
            leg if leg.key is None else replace(leg, key=change(e, leg.key))
            for leg in legs
        )
    )


def _box_extent_grid(graph: Any) -> Any:
    """The grid read from box extents: a section stands on every row and
    column band its box overlaps."""
    sections = {
        sid: s
        for sid, s in graph.sections.items()
        if s.grid_col >= 0 and s.grid_row >= 0
    }

    def bands(axis: str) -> dict[int, tuple[float, float]]:
        out: dict[int, tuple[float, float]] = {}
        for s in sections.values():
            i = s.grid_col if axis == "x" else s.grid_row
            lo = s.bbox_x if axis == "x" else s.bbox_y
            hi = lo + (s.bbox_w if axis == "x" else s.bbox_h)
            a, b = out.get(i, (lo, hi))
            out[i] = (min(a, lo), max(b, hi))
        return out

    def span(
        s: Any, axis: str, band: dict[int, tuple[float, float]]
    ) -> tuple[int, int]:
        lo = s.bbox_x if axis == "x" else s.bbox_y
        hi = lo + (s.bbox_w if axis == "x" else s.bbox_h)
        hit = [i for i, (a, b) in band.items() if a < hi and lo < b]
        own = s.grid_col if axis == "x" else s.grid_row
        return (min(hit), max(hit)) if hit else (own, own)

    cols, rows = bands("x"), bands("y")
    cells = {
        sid: (span(s, "x", cols), span(s, "y", rows), s.draws_box)
        for sid, s in sections.items()
    }
    return membership_module.Grid(cells, membership_module.packs_of(graph))


def _unplaced_grid(graph: Any) -> Any:
    """Every section in one cell: keys from the family and shape alone."""
    return membership_module.Grid(
        {sid: ((0, 0), (0, 0), s.draws_box) for sid, s in graph.sections.items()}, {}
    )


def _reversed_packs(sections: Any, members: Any) -> list[str]:
    return list(reversed(_real_pack_order(sections, members)))


_real_pack_order = membership_module.packed_section_visual_order


_real_invert = membership_module.invert_legs


def _dropping_a_member(legs: Any) -> CorridorMembership:
    full = _real_invert(legs)
    first = next(iter(full.members), None)
    if first is None:
        return full
    members = dict(full.members)
    members[first] = members[first][1:]
    return CorridorMembership(full.legs, members)


def _tb_in_lr_frame(e: Any, key: CorridorKey) -> CorridorKey:
    swapped = {"x": "y", "y": "x"}[key.axis]
    return replace(key, axis=swapped) if e.src.side.value in ("top", "bottom") else key


def _travel_ignored(_e: Any, key: CorridorKey) -> CorridorKey:
    forward = Direction.D if key.axis == "x" else Direction.R
    return replace(key, travel=forward)


def _margins_swapped(_e: Any, key: CorridorKey) -> CorridorKey:
    if key.low and key.high:
        return key
    return replace(key, low=key.high, high=key.low)


MUTANTS = [
    pytest.param(
        EXAMPLES / "rnaseq_sections.mmd",
        lambda mp: mp.setattr(membership_module, "grid_of", _box_extent_grid),
        id="keys-from-box-extents",
    ),
    pytest.param(
        TOPOLOGIES / "right_entry_wrap_bundle.mmd",
        lambda mp: mp.setattr(membership_module, "invert_legs", _dropping_a_member),
        id="dropped-member",
    ),
    pytest.param(
        TOPOLOGIES / "right_entry_wrap_bundle.mmd",
        lambda mp: mp.setattr(membership_module, "grid_of", _unplaced_grid),
        id="keys-without-placement",
    ),
    pytest.param(
        TOPOLOGIES / "packed_cell_left_entry_under_neighbour.mmd",
        lambda mp: mp.setattr(
            membership_module, "packed_section_visual_order", _reversed_packs
        ),
        id="packed-rank-reversed",
    ),
    pytest.param(
        TOPOLOGIES / "right_entry_wrap_bundle.mmd",
        _rekeyed(_margins_swapped),
        id="margins-swapped",
    ),
    pytest.param(
        TOPOLOGIES / "manual_rl_row_nonconsumer_bypass.mmd",
        _rekeyed(_travel_ignored),
        id="rule-7-travel-ignored",
    ),
    pytest.param(
        TOPOLOGIES / "bt_top_exit_junction_stacked_fork_two_lines.mmd",
        _rekeyed(_tb_in_lr_frame),
        id="rule-13-tb-in-lr-frame",
    ),
]


@pytest.mark.parametrize(("path", "patch"), MUTANTS)
def test_a_mutant_record_fails_the_census(path: Path, patch: Patch) -> None:
    assert _clean(path)
    mutant = _map_census(path, patch)
    assert mutant is not None and mutant.failing() != {}
