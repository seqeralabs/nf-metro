"""Ratchet: :func:`corner_radii` is the only producer of drawn corner radii.

A drawn radius is decided once, from the final polylines, by
``routing/corners.py::corner_radii``.  Nothing else may store, size or hand a
radius to the renderer:

* no record in the package carries a radius sequence, so no pass can size one
  ahead of the rule or overwrite it afterwards;
* every value bound to ``route_curve_radii`` (the radii the renderer draws) is a
  ``corner_radii`` call, or passes through radii that already came from one;
* outside ``corners.py``, ``resolve_curve_radii`` only re-clamps radii it was
  handed, never a sequence assembled on the spot.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src/nf_metro"
_CORNERS = _SRC / "layout/routing/corners.py"
_SOURCES = sorted(_SRC.rglob("*.py"))

_DRAWN_RADII = "route_curve_radii"
_PRODUCER = "corner_radii"
_CLAMP = "resolve_curve_radii"
_PASS_THROUGH_CALLS = frozenset({"freeze_render_value", "tuple", "list"})
# Local views over radii ``corner_radii`` already produced for one consumer.
_DRAWN_RADII_VIEWS = frozenset({"_FanOpeningShape.radii", "_Track.radii"})


def _called_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _stored_radii_fields(tree: ast.Module) -> list[str]:
    """Class-body fields whose name says they hold a radius sequence."""
    return [
        f"{node.name}.{stmt.target.id}"
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
        for stmt in node.body
        if isinstance(stmt, ast.AnnAssign)
        and isinstance(stmt.target, ast.Name)
        and "radii" in stmt.target.id
        and stmt.target.id != _DRAWN_RADII
    ]


def _functions(tree: ast.Module) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    ]


def _bindings(func: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, list]:
    """Every value a plain name is bound to in *func*, parameters as ``None``."""
    bound: dict[str, list] = {
        arg.arg: [None]
        for arg in (*func.args.posonlyargs, *func.args.args, *func.args.kwonlyargs)
    }
    for node in ast.walk(func):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    bound.setdefault(target.id, []).append(node.value)
                elif isinstance(target, ast.Tuple) and isinstance(node.value, ast.Call):
                    for element in target.elts:
                        if isinstance(element, ast.Name):
                            bound.setdefault(element.id, []).append(node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            bound.setdefault(node.target.id, []).append(node.value)
    return bound


def _from_rule(node: ast.expr | None, bound: dict[str, list], depth: int = 0) -> bool:
    """Whether *node* is drawn radii the rule produced (or a pass-through of them)."""
    if node is None:
        return True
    if depth > 8:
        return False
    if isinstance(node, ast.Call):
        name = _called_name(node)
        if name == _PRODUCER:
            return True
        return name in _PASS_THROUGH_CALLS and all(
            _from_rule(arg, bound, depth + 1) for arg in node.args
        )
    if isinstance(node, ast.Attribute):
        return node.attr == _DRAWN_RADII
    if isinstance(node, ast.IfExp):
        return _from_rule(node.body, bound, depth + 1) and _from_rule(
            node.orelse, bound, depth + 1
        )
    if isinstance(node, ast.Constant):
        return node.value is None
    if isinstance(node, ast.Name):
        values = bound.get(node.id)
        return values is not None and all(
            _from_rule(value, bound, depth + 1) for value in values
        )
    return False


def _drawn_radii_violations(source: str) -> list[str]:
    tree = ast.parse(source)
    found: list[str] = []
    for func in _functions(tree):
        bound = _bindings(func)
        for node in ast.walk(func):
            values: list[ast.expr | None] = []
            if isinstance(node, ast.keyword) and node.arg == _DRAWN_RADII:
                values.append(node.value)
            elif isinstance(node, ast.Assign):
                values.extend(
                    node.value
                    for target in node.targets
                    if isinstance(target, ast.Name) and target.id == _DRAWN_RADII
                )
            found.extend(
                f"{func.name}:{value.lineno}"
                for value in values
                if value is not None and not _from_rule(value, bound)
            )
    return found


def _assembled_clamp_inputs(source: str) -> list[str]:
    """``resolve_curve_radii`` calls whose radii are built at the call site."""
    tree = ast.parse(source)
    found: list[str] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and _called_name(node) == _CLAMP):
            continue
        radii = node.args[1] if len(node.args) > 1 else None
        if isinstance(radii, ast.IfExp):
            radii = radii.orelse
        if isinstance(radii, ast.Call) and _called_name(radii) == "list":
            radii = radii.args[0] if radii.args else None
        if radii is not None and not isinstance(
            radii, ast.Name | ast.Attribute | ast.Subscript | ast.Constant
        ):
            found.append(f"line {node.lineno}")
    return found


def _relative(path: Path) -> str:
    return str(path.relative_to(_SRC))


def test_no_record_stores_corner_radii() -> None:
    offenders = [
        f"{_relative(path)}: {field}"
        for path in _SOURCES
        for field in _stored_radii_fields(ast.parse(path.read_text()))
        if field not in _DRAWN_RADII_VIEWS
    ]
    assert not offenders, "records storing corner radii:\n" + "\n".join(offenders)


def test_drawn_radii_come_from_corner_radii() -> None:
    offenders = [
        f"{_relative(path)}: {site}"
        for path in _SOURCES
        for site in _drawn_radii_violations(path.read_text())
    ]
    assert not offenders, "drawn radii not produced by corner_radii:\n" + "\n".join(
        offenders
    )


def test_drawn_radii_are_produced_somewhere() -> None:
    producers = [
        path
        for path in _SOURCES
        if path != _CORNERS
        and any(
            isinstance(node, ast.Call) and _called_name(node) == _PRODUCER
            for node in ast.walk(ast.parse(path.read_text()))
        )
    ]
    assert producers, "no module calls corner_radii; the ratchet scans nothing"


def test_clamp_outside_corners_only_reclamps_given_radii() -> None:
    offenders = [
        f"{_relative(path)}: {site}"
        for path in _SOURCES
        if path != _CORNERS
        for site in _assembled_clamp_inputs(path.read_text())
    ]
    assert not offenders, "radii assembled for resolve_curve_radii:\n" + "\n".join(
        offenders
    )


_ACCEPTED = {
    "direct": """
        def f(polylines, ids, base, pitch):
            return Plan(route_curve_radii=corner_radii(polylines, ids, base, pitch))
    """,
    "named": """
        def f(polylines, ids, base, pitch):
            radii = corner_radii(polylines, ids, base, pitch)
            return Plan(route_curve_radii=radii)
    """,
    "pass_through": """
        def f(plan):
            return Plan(route_curve_radii=freeze_render_value(plan.route_curve_radii))
    """,
    "parameter": """
        def f(route_curve_radii=None):
            return Plan(route_curve_radii=route_curve_radii)
    """,
}

_REJECTED = {
    "literal": """
        def f(routes):
            return Plan(route_curve_radii=[[10.0, 14.0] for _ in routes])
    """,
    "arithmetic": """
        def f(base, step):
            radii = [[base + step]]
            return Plan(route_curve_radii=radii)
    """,
    "stored_on_route": """
        def f(routes):
            return Plan(route_curve_radii=[route.radii for route in routes])
    """,
}


@pytest.mark.parametrize("source", _ACCEPTED.values(), ids=_ACCEPTED)
def test_rule_derived_radii_accepted(source: str) -> None:
    assert not _drawn_radii_violations(textwrap.dedent(source))


@pytest.mark.parametrize("source", _REJECTED.values(), ids=_REJECTED)
def test_hand_sized_radii_rejected(source: str) -> None:
    assert _drawn_radii_violations(textwrap.dedent(source))


def test_stored_radius_field_rejected() -> None:
    source = textwrap.dedent(
        """
        class RoutedPath:
            points: list
            curve_radii: list[float] | None = None
        """
    )
    assert _stored_radii_fields(ast.parse(source)) == ["RoutedPath.curve_radii"]


def test_assembled_clamp_input_rejected() -> None:
    source = "resolve_curve_radii(points, [base + step for _ in points])"
    assert _assembled_clamp_inputs(source)
    assert not _assembled_clamp_inputs("resolve_curve_radii(points, radii)")
