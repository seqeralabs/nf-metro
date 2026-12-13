"""The Stage 4.8 close seats every LR/RL port; no later stage moves one alone.

After the close, a LEFT/RIGHT port of a horizontal-flow section moves only with
its section's content: a rigid row or canvas translation moves both by one dy,
and a box refit moves neither.  A port that moves while its content stays, or
by a different amount, means a later stage re-decided a level the close owns.

Three writers keep a port of their own, each keyed by stage and structure:

* Stage 6.4 rounds the divergence-restore group the seat left to it
  (``graph._row_seat_refs["hold"]``).
* Stage 6.7's symmetric writers (the symmetric-fork recentre and Stages 6.7b
  to 6.7d) re-centre a port on the fork they settled.
* Stages 5.1 and 6.16 re-align a port joined, directly or through one
  junction, to a vertical-flow section's port (the TB/BT entry seam).
"""

from __future__ import annotations

import functools
import re
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest import mock

from corpus_sweep import REPO_ROOT, TESTS_DIR, corpus_check

from nf_metro.convert import convert_nextflow_dag
from nf_metro.layout import engine
from nf_metro.layout.geometry import lanes_run_along_y
from nf_metro.layout.phases import grid_snap
from nf_metro.parser.mermaid import parse_metro_mermaid, parse_metro_mermaid_file
from nf_metro.parser.model import MetroGraph, PortSide

MOVE_PX = 0.5
SYMMETRIC_67_WRITERS = (
    "_recenter_full_bundle_columns",
    "_carry_symmetric_branch_continuations",
    "_align_symfan_section_to_row_feeder",
    "_center_lr_entry_ports_on_fork",
    "_center_lr_exit_ports_on_join",
)
SEAM_STAGES = ("5.1", "6.16")
FUZZ_WITNESS = re.compile(r"^(seed_|f84|f85|w2_)")


INVALID_FIXTURES = TESTS_DIR / "fixtures" / "invalid"
NEXTFLOW_FIXTURES = TESTS_DIR / "fixtures" / "nextflow"


def _frame_maps() -> list[Path]:
    """The acceptance corpus plus every ``tests/data`` map a test reads.

    A fuzz witness is included only when some test names it; the deliberately
    invalid fixtures have no layout to check.
    """
    maps = [
        *sorted((REPO_ROOT / "examples").glob("*.mmd")),
        *sorted((REPO_ROOT / "examples" / "topologies").glob("*.mmd")),
        *sorted(
            p
            for p in (TESTS_DIR / "fixtures").rglob("*.mmd")
            if p.parent != INVALID_FIXTURES
        ),
    ]
    test_text = "\n".join(
        p.read_text()
        for p in sorted(TESTS_DIR.rglob("*.py"))
        if p.resolve() != Path(__file__).resolve()
    )
    maps += [
        p
        for p in sorted((TESTS_DIR / "data").rglob("*.mmd"))
        if not FUZZ_WITNESS.match(p.stem) or p.stem in test_text
    ]
    return maps


@dataclass
class _PassState:
    pass_no: int = 0
    after_close: bool = False
    previous: tuple[dict[str, float], dict[str, float]] | None = None
    symmetric_moves: set[str] = field(default_factory=set)
    in_grid_snap: bool = False


@dataclass
class _FrameRecorder:
    failures: list[str] = field(default_factory=list)
    states: dict[int, _PassState] = field(default_factory=dict)

    def state(self, graph: MetroGraph) -> _PassState:
        return self.states.setdefault(id(graph), _PassState())


def _hold(graph: MetroGraph) -> frozenset[str]:
    refs = getattr(graph, "_row_seat_refs", None) or {}
    return frozenset(refs.get("hold", ()))


def _positions(graph: MetroGraph) -> tuple[dict[str, float], dict[str, float]]:
    return (
        {sid: st.y for sid, st in graph.stations.items()},
        {sid: sec.bbox_y for sid, sec in graph.sections.items()},
    )


def _vertical_section_port(graph: MetroGraph, station_id: str) -> bool:
    port = graph.ports.get(station_id)
    if port is None:
        return False
    section = graph.sections.get(port.section_id)
    return section is not None and not lanes_run_along_y(section.direction)


def _joins_vertical_port(graph: MetroGraph, port_id: str) -> bool:
    """Whether *port_id* reaches a TB/BT section's port directly or via a junction."""
    junctions = graph.junction_ids
    neighbours: set[str] = set()
    for edge in [*graph.edges_from(port_id), *graph.edges_to(port_id)]:
        other = edge.target if edge.source == port_id else edge.source
        neighbours.add(other)
        if other in junctions:
            neighbours |= {e.target for e in graph.edges_from(other)}
            neighbours |= {e.source for e in graph.edges_to(other)}
    return any(_vertical_section_port(graph, n) for n in neighbours)


def _exempt(graph: MetroGraph, stage: str, port_id: str, state: _PassState) -> bool:
    if stage == "6.4" and port_id in _hold(graph):
        return True
    if stage == "6.7" and port_id in state.symmetric_moves:
        return True
    return stage in SEAM_STAGES and _joins_vertical_port(graph, port_id)


def _record_stage(
    recorder: _FrameRecorder,
    graph: MetroGraph,
    stage: str,
    before: tuple[dict[str, float], dict[str, float]],
    after: tuple[dict[str, float], dict[str, float]],
) -> None:
    state = recorder.state(graph)
    ys0, box0 = before
    ys1, box1 = after
    junctions = graph.junction_ids
    for section in graph.sections.values():
        if not lanes_run_along_y(section.direction):
            continue
        port_ids = section.port_ids
        content = [
            round(ys1[sid] - ys0[sid], 2)
            for sid in section.station_ids
            if sid in ys0
            and sid in ys1
            and sid not in port_ids
            and sid not in junctions
        ]
        if content:
            content_dy = Counter(content).most_common(1)[0][0]
        else:
            content_dy = box1.get(section.id, 0.0) - box0.get(section.id, 0.0)
        for pid in sorted(port_ids):
            port = graph.ports.get(pid)
            if port is None or port.side not in (PortSide.LEFT, PortSide.RIGHT):
                continue
            if pid not in ys0 or pid not in ys1:
                continue
            dy = ys1[pid] - ys0[pid]
            if abs(dy) <= MOVE_PX or abs(dy - content_dy) <= MOVE_PX:
                continue
            if _exempt(graph, stage, pid, state):
                continue
            recorder.failures.append(
                f"pass {state.pass_no} Stage {stage}: {pid} moved {dy:+.1f} "
                f"against its section's content {content_dy:+.1f}"
            )


def _recording_snap(recorder: _FrameRecorder) -> Callable[[MetroGraph, str], None]:
    real = engine._snap

    @functools.wraps(real)
    def snap(graph: MetroGraph, phase_id: str) -> None:
        real(graph, phase_id)
        state = recorder.state(graph)
        if phase_id == "1.1":
            state.pass_no += 1
            state.after_close = False
            state.previous = None
        current = _positions(graph)
        if state.after_close and state.previous is not None:
            _record_stage(recorder, graph, phase_id, state.previous, current)
        if phase_id == "4.8":
            state.after_close = True
        state.previous = current
        state.symmetric_moves = set()

    return snap


def _recording_symmetric_writer(
    recorder: _FrameRecorder, real: Callable[..., Any]
) -> Callable[..., Any]:
    @functools.wraps(real)
    def writer(graph: MetroGraph, *args: Any, **kwargs: Any) -> Any:
        before = {p: graph.stations[p].y for p in graph.ports if p in graph.stations}
        result = real(graph, *args, **kwargs)
        recorder.state(graph).symmetric_moves |= {
            p for p, y in before.items() if abs(graph.stations[p].y - y) > 1e-9
        }
        return result

    return writer


def _recording_grid_snap(
    recorder: _FrameRecorder, real: Callable[..., Any]
) -> Callable[..., Any]:
    @functools.wraps(real)
    def grid_snap_stage(graph: MetroGraph, *args: Any, **kwargs: Any) -> Any:
        state = recorder.state(graph)
        state.in_grid_snap = True
        try:
            return real(graph, *args, **kwargs)
        finally:
            state.in_grid_snap = False

    return grid_snap_stage


def _recording_port_write(
    recorder: _FrameRecorder, real: Callable[[MetroGraph, str, float], None]
) -> Callable[[MetroGraph, str, float], None]:
    @functools.wraps(real)
    def set_port_y(graph: MetroGraph, port_id: str, y: float) -> None:
        state = recorder.state(graph)
        if (
            state.in_grid_snap
            and port_id in graph.ports
            and port_id not in _hold(graph)
            and not _vertical_section_port(graph, port_id)
        ):
            recorder.failures.append(
                f"pass {state.pass_no} Stage 6.4 wrote {port_id}, which the "
                "Stage 4.8 seat owns"
            )
        real(graph, port_id, y)

    return set_port_y


@contextmanager
def _port_frame() -> Iterator[_FrameRecorder]:
    recorder = _FrameRecorder()
    with ExitStack() as stack:
        stack.enter_context(
            mock.patch.object(engine, "_snap", _recording_snap(recorder))
        )
        for name in SYMMETRIC_67_WRITERS:
            stack.enter_context(
                mock.patch.object(
                    engine,
                    name,
                    _recording_symmetric_writer(recorder, getattr(engine, name)),
                )
            )
        stack.enter_context(
            mock.patch.object(
                engine,
                "_snap_all_y_to_grid",
                _recording_grid_snap(recorder, engine._snap_all_y_to_grid),
            )
        )
        stack.enter_context(
            mock.patch.object(
                grid_snap,
                "_set_port_y",
                _recording_port_write(recorder, grid_snap._set_port_y),
            )
        )
        yield recorder


def port_frame_failures(path: Path) -> list[str]:
    """Every post-close port move on the map at *path* that no exemption covers."""
    if path.parent == NEXTFLOW_FIXTURES:
        graph = parse_metro_mermaid(convert_nextflow_dag(path.read_text()))
    else:
        graph = parse_metro_mermaid_file(path)
    with _port_frame() as recorder:
        engine.compute_layout(graph)
    return recorder.failures


@corpus_check(_frame_maps())
def test_no_stage_after_the_close_moves_a_port_off_its_content(path: Path) -> None:
    failures = port_frame_failures(path)
    assert not failures, "\n".join(failures[:20])


def test_the_frame_catches_a_late_port_write() -> None:
    """A port write at Stage 6.15a that leaves the trunkless entry fan's content
    behind is reported against that stage."""
    path = REPO_ROOT / "examples/topologies/trunkless_entry_fan_reconverge_centre.mmd"
    real_position = engine._position_junctions
    port = "calling__entry_left"

    def position_junctions(graph: MetroGraph) -> None:
        if graph._stages_completed and graph._stages_completed[-1] == "6.15a":
            grid_snap._set_port_y(graph, port, graph.stations[port].y + 40.0)
        real_position(graph)

    with mock.patch.object(engine, "_position_junctions", position_junctions):
        failures = port_frame_failures(path)
    assert any("Stage 6.15a" in f and port in f for f in failures)
