"""A layout plan that cannot decide raises one typed error.

:class:`~nf_metro.errors.PlanError` names its plan, the rule it could not meet
and the ids it is about, and every entry point that reports a failed layout
self-check reports it the same way.
"""

from __future__ import annotations

import ast
import copy
import json
import pickle
import re
from pathlib import Path

import pytest
from click.testing import CliRunner

from nf_metro import NfMetroError, errors
from nf_metro.api import prepare_graph
from nf_metro.cli import cli
from nf_metro.layout import PhaseInvariantError, corridor_order
from nf_metro.layout.corridor_membership import RecordError
from nf_metro.layout.corridor_plan import CorridorPlanNotDecided, corridor_record_of
from nf_metro.layout.lane_plan import LanePlanNotSealed, seal_lane_plan
from nf_metro.layout.routing import compute_station_offsets
from nf_metro.layout.routing.context import build_active_routing_context
from nf_metro.parser.mermaid import parse_metro_mermaid
from nf_metro.parser.model import PermissiveGuardWarning
from nf_metro.render.svg import ROUTING_ABORTS

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "nf_metro"

PLAN_MODULES = (
    "lane_plan",
    "port_order_plan",
    "window_plan",
    "corridor_membership",
    "corridor_order",
    "corridor_plan",
)
REFUSAL_NAMES = frozenset({"PlanError", "RecordError", "SeatError"})

REFUSED_MAP = ROOT / "tests/data/gate_witnesses/f8403750.mmd"
NAMED = "rule: loops; subject: sec0, __bypass_s0n3__s0n1, s0n1, s0n2"


def _raises(path: Path) -> list[tuple[int, str | None, set[str | None]]]:
    """Each ``raise`` in *path*: its line, what it raises and the keywords it
    passes."""
    out = []
    for node in ast.walk(ast.parse(path.read_text())):
        if not isinstance(node, ast.Raise) or node.exc is None:
            continue
        call = node.exc if isinstance(node.exc, ast.Call) else None
        raised = call.func if call else node.exc
        name = (
            raised.attr
            if isinstance(raised, ast.Attribute)
            else getattr(raised, "id", None)
        )
        keywords = {k.arg for k in call.keywords} if call else set()
        out.append((node.lineno, name, keywords))
    return out


@pytest.mark.parametrize("module", PLAN_MODULES)
def test_a_plan_module_raises_no_plain_runtime_error(module: str) -> None:
    plain = [
        line
        for line, name, _ in _raises(SRC / "layout" / f"{module}.py")
        if name == "RuntimeError"
    ]
    assert plain == []


def test_every_plan_refusal_names_its_rule_and_subject() -> None:
    refusals = [
        (path.relative_to(SRC), line, keywords)
        for path in sorted(SRC.rglob("*.py"))
        if any(name in path.read_text() for name in REFUSAL_NAMES)
        for line, name, keywords in _raises(path)
        if name in REFUSAL_NAMES
    ]
    assert refusals
    assert [
        (str(path), line)
        for path, line, keywords in refusals
        if not {"rule", "subject"} <= keywords
    ] == []


def _refusal(name: str, rule: str = "lanes", subject: tuple[str, ...] = ("a", "b")):
    if name == "PlanError":
        return errors.PlanError("no lane", plan="lane", rule=rule, subject=subject)
    cls = RecordError if name == "RecordError" else corridor_order.SeatError
    return cls("no lane", rule=rule, subject=subject)


@pytest.mark.parametrize("name", sorted(REFUSAL_NAMES))
def test_a_plan_refusal_states_its_message_first(name: str) -> None:
    refusal = _refusal(name)
    assert str(refusal) == "no lane (rule: lanes; subject: a, b)"
    assert refusal.message == "no lane"
    assert (refusal.rule, refusal.subject) == ("lanes", ("a", "b"))


@pytest.mark.parametrize("name", sorted(REFUSAL_NAMES))
@pytest.mark.parametrize(
    "rule, subject", [("", ("a",)), ("lanes", ())], ids=["rule", "subject"]
)
def test_a_plan_refusal_takes_no_empty_rule_or_subject(
    name: str, rule: str, subject: tuple[str, ...]
) -> None:
    with pytest.raises(TypeError):
        _refusal(name, rule, subject)


@pytest.mark.parametrize("name", sorted(REFUSAL_NAMES))
def test_a_plan_refusal_survives_pickle_and_copy(name: str) -> None:
    refusal = _refusal(name)
    for clone in (
        pickle.loads(pickle.dumps(refusal)),
        copy.copy(refusal),
        copy.deepcopy(refusal),
    ):
        assert type(clone) is type(refusal)
        assert str(clone) == str(refusal)
        assert (clone.plan, clone.rule, clone.subject) == (
            refusal.plan,
            refusal.rule,
            refusal.subject,
        )


def test_a_plan_refusal_is_an_nf_metro_error_beside_the_phase_invariant() -> None:
    assert issubclass(errors.PlanError, NfMetroError)
    assert not issubclass(errors.PlanError, ValueError)
    assert not issubclass(errors.PlanError, PhaseInvariantError)
    assert not issubclass(PhaseInvariantError, errors.PlanError)
    assert errors.PlanError not in ROUTING_ABORTS
    assert issubclass(RecordError, errors.PlanError)
    assert issubclass(corridor_order.SeatError, errors.PlanError)
    assert _refusal("RecordError").plan == "corridor membership"
    assert _refusal("SeatError").plan == "corridor order"


@pytest.mark.parametrize("error_type", [LanePlanNotSealed, CorridorPlanNotDecided])
def test_a_plan_misused_by_the_engine_is_not_a_refusal(
    error_type: type[Exception],
) -> None:
    assert issubclass(error_type, errors.PlanMisuseError)
    assert issubclass(errors.PlanMisuseError, RuntimeError)
    assert not issubclass(errors.PlanMisuseError, NfMetroError)


def test_sealing_the_lane_plan_off_its_stage_is_a_misuse() -> None:
    graph = parse_metro_mermaid(REFUSED_MAP.read_text())
    assert graph.sections
    with pytest.raises(errors.PlanMisuseError):
        seal_lane_plan(graph, None)


def test_a_seat_fault_carries_its_lines_and_the_bare_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = ROOT / "examples/rnaseq_sections.mmd"
    graph = prepare_graph(path.read_text(), source_dir=str(path.parent))
    ctx = build_active_routing_context(graph, compute_station_offsets(graph))
    record = corridor_record_of(graph)
    assert record is not None
    inputs = corridor_order.seat_inputs(
        ctx, {node for node, _, _ in record.stage.lanes}
    )

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise corridor_order.SeatError("planted", rule="margins", subject=("zz",))

    monkeypatch.setattr(corridor_order, "place_group", refuse)
    faults = corridor_order.seat_faults(record.seats, inputs.boxes, inputs.lanes)
    assert faults
    assert set(faults) == {corridor_order.SeatFault(("zz",), "planted")}


def _flat(output: str) -> str:
    """CLI output with the error panel's border and wrapping removed."""
    return " ".join(re.sub(r"[│┌┐└┘╭╮╰╯─]", " ", output).split())


def _assert_refused_cleanly(args: list[str], expected: str) -> str:
    result = CliRunner().invoke(cli, args)
    assert isinstance(result.exception, SystemExit), result.exception
    assert result.exit_code == 1
    output = _flat(result.output)
    assert expected in output
    assert "unexpected error" not in output
    assert "Traceback" not in output
    return output


def test_cli_render_names_the_rule_and_subject(tmp_path: Path) -> None:
    _assert_refused_cleanly(
        ["render", str(REFUSED_MAP), "-o", str(tmp_path / "out.svg")], NAMED
    )


def test_cli_validate_lists_the_refusal() -> None:
    output = _assert_refused_cleanly(
        ["validate", "--with-layout", str(REFUSED_MAP)], NAMED
    )
    assert "Validation errors" in output


def test_cli_serve_reports_the_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "nf_metro.live.server.serve",
        lambda *_a, **_k: pytest.fail("served a refused map"),
    )
    _assert_refused_cleanly(["serve", str(REFUSED_MAP)], NAMED)


def test_cli_check_edits_reports_the_refusal(tmp_path: Path) -> None:
    edits = tmp_path / "refused.edits.json"
    edits.write_text(
        json.dumps(
            {
                "format": "nf-metro-edits",
                "version": 1,
                "source": REFUSED_MAP.read_text(),
                "edits": [],
            }
        )
    )
    _assert_refused_cleanly(["check-edits", str(edits)], NAMED)


def test_cli_render_reports_a_refusal_raised_while_drawing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise _refusal("SeatError")

    monkeypatch.setattr("nf_metro.cli.render_graph_result", refuse)
    _assert_refused_cleanly(
        [
            "render",
            str(ROOT / "examples/rnaseq_sections.mmd"),
            "-o",
            str(tmp_path / "out.svg"),
        ],
        "rule: lanes; subject: a, b",
    )


def test_prepare_graph_permissive_downgrades_a_plan_refusal() -> None:
    text = REFUSED_MAP.read_text()
    with pytest.raises(errors.PlanError):
        prepare_graph(text)
    with pytest.warns(PermissiveGuardWarning, match="rule: loops"):
        graph = prepare_graph(text, layout_options={"permissive": True})
    assert graph.stations
