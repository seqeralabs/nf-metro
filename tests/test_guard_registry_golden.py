"""Golden-baseline equivalence oracle for the ``validate=True`` guard suite.

The guard suite changes *which guards raise and what they say*, not pixels, so
a byte-identical render diff cannot detect a dropped, reordered, or
behaviourally altered guard.  This module pins, for every fixture in the
corpus, the exact ordered sequence of ``_guard_*`` invocations (name + phase)
made during a ``validate=True`` layout, plus the terminal raise (type +
message) when one occurs.

Every guard call in ``src/`` goes through
:func:`nf_metro.layout.phase_state.call_guard`, and the trace is collected by
installing a recorder on it (:func:`recording_guard_calls`).  Each entry is the
guard's name and the value bound to its ``phase`` parameter (``None`` for a
guard without one).  ``test_every_guard_call_goes_through_call_guard`` holds
the premise: an AST scan of ``src/`` that rejects any ``_guard_*`` function, or
a ``GuardSpec.fn``, called or aliased any other way, so no guard can run
unrecorded.  The sequence is deterministic across ``PYTHONHASHSEED``, and the
raise messages are built from the final, seed-independent coordinates.

The baseline is one JSON file per fixture under ``tests/data/guard_golden/``,
mirroring the fixture's own repo-relative path (e.g. the trace for
``examples/topologies/foo.mmd`` lives at
``tests/data/guard_golden/examples/topologies/foo.json``). This means a PR
touching one fixture's layout only ever diffs that fixture's file, so
unrelated concurrent PRs stop colliding on a single monolithic blob. If git
reports a conflict on one of these files, don't hand-merge the JSON:
resolve the code conflict, then regenerate and let the equivalence test
confirm the regenerated trace is correct.

Regenerate the committed baseline (only legitimate when the guard call order
*intentionally* changes) with::

    NF_METRO_REGEN_GUARD_GOLDEN=1 python -m pytest \
        tests/test_guard_registry_golden.py -q

or directly::

    python tests/test_guard_registry_golden.py

CI regenerates and checks this baseline on ``ubuntu-latest`` (x86_64). A
handful of guards sit right at a floating-point threshold and fire
differently on arm64 (e.g. the symmetric-diamond half-pitch check excluded
from this corpus in commit ``feb2ed23``) -- regenerating locally on Apple
Silicon risks committing an arch-specific trace that then fails in CI. If a
regen changes more fixtures than your fix touched, suspect this before
assuming the extra diffs are real.
"""

from __future__ import annotations

import ast
import functools
import inspect
import json
import os
import sys
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from corpus_sweep import legacy_fixture_layout  # noqa: E402
from test_engine_guards_perf import _discover_fixtures  # noqa: E402

from nf_metro.layout.phase_state import recording_guard_calls  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
GUARD_GOLDEN_DIR = Path(__file__).resolve().parent / "data" / "guard_golden"

ALL_FIXTURES = _discover_fixtures()


def _rel(fixture: str) -> str:
    """Repo-relative POSIX key for a fixture (basenames collide across roots)."""
    return Path(fixture).resolve().relative_to(REPO_ROOT).as_posix()


def _baseline_path(fixture: str) -> Path:
    """Per-fixture baseline file, mirroring the fixture's own repo layout."""
    return GUARD_GOLDEN_DIR / Path(_rel(fixture)).with_suffix(".json")


@functools.cache
def _signature(fn: Callable[..., object]) -> inspect.Signature:
    return inspect.signature(fn)


def collect_guard_trace(fixture: str) -> dict[str, Any]:
    """Run a ``validate=True`` layout and record the guard call sequence.

    Returns ``{"trace": ["guard_name|phase", ...], "raised": None | [type,
    message]}``.  ``trace`` is the in-order list of every ``_guard_*`` call
    (name and phase joined for a compact, one-per-line baseline); when the
    layout aborts, the offending guard is the final ``trace`` entry and
    ``raised`` carries its exception type and message.
    """
    trace: list[str] = []

    def _record(
        fn: Callable[..., object],
        args: tuple[object, ...],
        kwargs: dict[str, object],
    ) -> None:
        bound = _signature(fn).bind(*args, **kwargs)
        bound.apply_defaults()
        trace.append(f"{fn.__name__}|{bound.arguments.get('phase')}")

    raised: list[str] | None = None
    try:
        with warnings.catch_warnings(), recording_guard_calls(_record):
            warnings.simplefilter("ignore")
            legacy_fixture_layout(fixture, validate=True)
    except Exception as exc:  # noqa: BLE001 - the raise is the thing under test
        raised = [type(exc).__name__, str(exc)]

    return {"trace": trace, "raised": raised}


def _discover_baseline_files() -> set[Path]:
    if not GUARD_GOLDEN_DIR.exists():
        return set()
    return set(GUARD_GOLDEN_DIR.rglob("*.json"))


def _regenerate() -> None:
    keep: set[Path] = set()
    for fixture in ALL_FIXTURES:
        path = _baseline_path(fixture)
        path.parent.mkdir(parents=True, exist_ok=True)
        trace = collect_guard_trace(fixture)
        path.write_text(json.dumps(trace, indent=2, sort_keys=True) + "\n")
        keep.add(path)

    for stale in _discover_baseline_files() - keep:
        stale.unlink()
    for directory in sorted(GUARD_GOLDEN_DIR.rglob("*"), reverse=True):
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()


@pytest.mark.skipif(
    not GUARD_GOLDEN_DIR.exists(),
    reason="guard golden baseline not yet generated",
)
@pytest.mark.parametrize("fixture", ALL_FIXTURES, ids=_rel)
def test_guard_trace_matches_golden_baseline(fixture: str) -> None:
    """The live guard call sequence + terminal raise must match the baseline.

    A drop, reorder, or added guard call -- or a change to which guard raises
    or what it says -- changes ``collect_guard_trace`` for some fixture and
    reds this test.  That is the registry-refactor equivalence signal.
    """
    key = _rel(fixture)
    path = _baseline_path(fixture)
    assert path.exists(), (
        f"{key} absent from the golden baseline; regenerate with "
        f"NF_METRO_REGEN_GUARD_GOLDEN=1"
    )
    live = collect_guard_trace(fixture)
    expected = json.loads(path.read_text())

    assert live["raised"] == expected["raised"], (
        f"{key}: terminal raise changed\n  expected: {expected['raised']}\n"
        f"  got:      {live['raised']}"
    )
    assert live["trace"] == expected["trace"], (
        f"{key}: guard call sequence changed "
        f"({len(expected['trace'])} -> {len(live['trace'])} calls)"
    )


def test_baseline_covers_every_fixture() -> None:
    """The committed per-fixture baseline files must name exactly the
    discovered corpus, so a new fixture cannot silently escape the oracle."""
    discovered = {_baseline_path(f) for f in ALL_FIXTURES}
    existing = _discover_baseline_files()
    assert existing == discovered, (
        "guard golden baseline is out of sync with the fixture corpus; "
        "regenerate with NF_METRO_REGEN_GUARD_GOLDEN=1\n"
        f"  missing from baseline: {sorted(str(p) for p in discovered - existing)}\n"
        f"  stale in baseline:     {sorted(str(p) for p in existing - discovered)}"
    )


def _callee_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _is_guard_reference(node: ast.AST) -> bool:
    """A ``_guard_*`` function or a ``GuardSpec.fn``, read rather than bound."""
    if not isinstance(getattr(node, "ctx", None), ast.Load):
        return False
    if isinstance(node, ast.Name):
        return node.id.startswith("_guard_")
    if isinstance(node, ast.Attribute):
        return node.attr.startswith("_guard_") or node.attr == "fn"
    return False


def _is_guard_lookup_by_name(node: ast.AST, parent: ast.AST) -> bool:
    """A guard's name as a string handed to ``getattr`` or used as a key."""
    if not (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith("_guard_")
    ):
        return False
    if isinstance(parent, ast.Call):
        return _callee_name(parent) == "getattr"
    return isinstance(parent, ast.Subscript) and parent.slice is node


def unrecorded_guard_uses(source: str, filename: str) -> list[str]:
    """Every guard reference in *source* that could run a guard unrecorded.

    A guard may appear only as the first argument of ``call_guard`` or
    ``GuardSpec``, as an operand of an ``is`` test, or under ``.__name__``.
    Anything else, whether a direct call, an alias that could be called later,
    an import under another name or a lookup by its name, is reported as
    ``"file:line: <enclosing expression>"``.
    """
    tree = ast.parse(source, filename)
    parents = {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }
    offences: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.alias):
            if node.name.startswith("_guard_") and node.asname not in {None, node.name}:
                offences.append(f"{filename}:{node.lineno}: {ast.unparse(node)}")
            continue
        parent = parents.get(node)
        if parent is not None and _is_guard_lookup_by_name(node, parent):
            offences.append(f"{filename}:{node.lineno}: {ast.unparse(parent)}")
            continue
        if not _is_guard_reference(node):
            continue
        parent = parents[node]
        if (
            isinstance(parent, ast.Call)
            and parent.args[:1] == [node]
            and _callee_name(parent) in {"call_guard", "GuardSpec"}
        ):
            continue
        if isinstance(parent, ast.Compare) and all(
            isinstance(op, (ast.Is, ast.IsNot)) for op in parent.ops
        ):
            continue
        if isinstance(parent, ast.Attribute) and parent.attr == "__name__":
            continue
        offences.append(f"{filename}:{node.lineno}: {ast.unparse(parent)}")
    return offences


def test_every_guard_call_goes_through_call_guard() -> None:
    """No guard in ``src/`` can run without the golden recorder seeing it."""
    offences = [
        offence
        for path in sorted(SRC_ROOT.rglob("*.py"))
        for offence in unrecorded_guard_uses(
            path.read_text(), path.relative_to(REPO_ROOT).as_posix()
        )
    ]
    assert not offences, (
        "guards reached outside call_guard, invisible to the golden trace; "
        "call them as call_guard(_guard_x, ...):\n  " + "\n  ".join(offences)
    )


@pytest.mark.parametrize(
    "snippet",
    [
        "_guard_x(graph, 'final')",
        "guards._guard_x(graph, 'final')",
        "spec.fn(graph, 'final')",
        "check = _guard_x",
        "run_all([spec.fn])",
        "call_guard(run, _guard_x)",
        "from guards import _guard_x as check",
        "getattr(guards, '_guard_x')(graph)",
        "globals()['_guard_x'](graph)",
    ],
)
def test_unrecorded_guard_use_is_reported(snippet: str) -> None:
    assert unrecorded_guard_uses(snippet, "<plant>")


@pytest.mark.parametrize(
    "snippet",
    [
        "call_guard(_guard_x, graph, 'final')",
        "call_guard(spec.fn, graph, phase, **needs)",
        "GuardSpec(_guard_x, 'A')",
        "spec.fn is _guard_x",
        "name = self.fn.__name__",
        "from guards import _guard_x",
        "aborting = spec.name == '_guard_x'",
    ],
)
def test_recorded_guard_use_is_accepted(snippet: str) -> None:
    assert unrecorded_guard_uses(snippet, "<ok>") == []


if __name__ == "__main__" or os.environ.get("NF_METRO_REGEN_GUARD_GOLDEN"):
    _regenerate()
    print(f"wrote {GUARD_GOLDEN_DIR} ({len(ALL_FIXTURES)} fixtures)")
