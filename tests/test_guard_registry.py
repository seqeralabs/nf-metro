"""Structural invariants of the guard + routing-check registries.

The golden-baseline oracle (``test_guard_registry_golden``) pins the *runtime*
guard call sequence.  These tests pin the *classification* registries
themselves: every guard and check is registered, the tiers are well-formed,
and the Tier-A routing-check set provably equals the checks the functions run
on every render name.  The tier table in ``docs/dev/guard_tiers.md`` is
hand-maintained prose that nothing here parses, so it can still fall behind
the registries these tests pin.
"""

from __future__ import annotations

import inspect
import re

from nf_metro.layout.phases import guards
from nf_metro.layout.phases.guards import GUARD_REGISTRY
from nf_metro.layout.routing import invariants
from nf_metro.layout.routing.invariants import (
    CHECK_REGISTRY,
    assert_render_curve_invariants,
    render_curve_violations,
)
from nf_metro.render import svg

VALID_TIERS = {"A", "B", "C"}


def _defined(module, prefix: str) -> set[str]:
    return {
        name
        for name, obj in vars(module).items()
        if name.startswith(prefix) and inspect.isfunction(obj)
    }


def _checks_named_in(fn) -> set[str]:
    """The routing ``check_*`` invariants *fn*'s source names."""
    named = set(re.findall(r"\bcheck_[a-z_]+", inspect.getsource(fn)))
    return named & _defined(invariants, "check_")


def _assert_call_chain(*chain) -> None:
    """Each function of *chain* names the next in its source."""
    for caller, callee in zip(chain, chain[1:]):
        assert callee.__name__ in inspect.getsource(caller), (
            f"{caller.__name__} does not call {callee.__name__}"
        )


# Every SVG is built by this chain; each always-on site below hangs off its
# last link.
_RENDER_PATH = (
    svg.render_svg,
    svg.build_render_plan,
    svg._build_render_plan_result,
    svg._build_render_plan_scaled,
)


def _render_chokepoint_checks() -> set[str]:
    """The ``check_*`` functions :func:`assert_render_curve_invariants` runs.

    It runs exactly the set :func:`render_curve_violations` builds, so that
    function's source names them.
    """
    _assert_call_chain(
        *_RENDER_PATH,
        svg._settle_once_on_the_canvas,
        svg._settle_render_geometry,
        assert_render_curve_invariants,
        render_curve_violations,
    )
    checks = _checks_named_in(render_curve_violations)
    assert checks
    return checks


def _drawn_geometry_render_checks() -> set[str]:
    """The ``check_*`` functions the render plan's guards on drawn geometry run.

    The render plan builder calls each ``_guard_*`` its source names through
    ``call_guard``, on the drawn polylines, corner radii and header placements
    that the curve chokepoint does not have.
    """
    _assert_call_chain(*_RENDER_PATH)
    called = re.findall(
        r"call_guard\(\s*(_guard_\w+)", inspect.getsource(_RENDER_PATH[-1])
    )
    assert called
    return {name for guard in called for name in _checks_named_in(getattr(svg, guard))}


def _layout_render_guard_checks() -> set[str]:
    """The ``check_*`` functions the render-layout chokepoint's guards run."""
    _assert_call_chain(
        *_RENDER_PATH,
        svg._settle_once_on_the_canvas,
        svg._assert_settled_geometry_is_drawable,
        guards.assert_render_layout_invariants,
        guards.render_layout_invariant_specs,
    )
    return {
        name
        for spec in guards.render_layout_invariant_specs()
        for name in _checks_named_in(spec.fn)
    }


def _always_on_checks() -> set[str]:
    """Every ``check_*`` function a function run on every render runs."""
    return (
        _render_chokepoint_checks()
        | _drawn_geometry_render_checks()
        | _layout_render_guard_checks()
    )


def test_guard_registry_tiers_are_well_formed() -> None:
    assert all(spec.tier in VALID_TIERS for spec in GUARD_REGISTRY)
    names = [spec.name for spec in GUARD_REGISTRY]
    assert len(names) == len(set(names)), "duplicate guard in registry"


def test_registry_bisection_set_is_the_pass_c_prefix() -> None:
    """The bisection-safe specs are a contiguous prefix of the registry: the
    runner relies on this so a Pass C checkpoint and the final block share one
    ordered list."""
    flags = [spec.bisection_safe for spec in GUARD_REGISTRY]
    first_final = flags.index(False)
    assert all(flags[:first_final]), "bisection-safe specs must come first"
    assert not any(flags[first_final:]), "bisection-safe specs must be contiguous"


def test_derived_bisection_first_valid_matches_registry() -> None:
    """``_BISECTION_FIRST_VALID`` is derived from the registry, so the two must
    agree and only bisection-safe specs may carry a threshold."""
    expected = {
        spec.name: spec.first_valid_stage
        for spec in GUARD_REGISTRY
        if spec.bisection_safe and spec.first_valid_stage is not None
    }
    assert guards._BISECTION_FIRST_VALID == expected
    for spec in GUARD_REGISTRY:
        if spec.first_valid_stage is not None:
            assert spec.bisection_safe
            assert spec.first_valid_stage in guards._PASS_C_BISECTION_ORDER


def test_check_registry_classifies_every_check() -> None:
    """Every ``check_*`` invariant must be classified, so a new check cannot
    escape the tier table."""
    registered = {spec.name for spec in CHECK_REGISTRY}
    defined = _defined(invariants, "check_")
    assert registered == defined, (
        f"unclassified checks: {sorted(defined - registered)}; "
        f"stale registry entries: {sorted(registered - defined)}"
    )
    assert all(spec.tier in VALID_TIERS for spec in CHECK_REGISTRY)


def test_tier_a_checks_are_exactly_the_always_on_checks() -> None:
    """Tier A means 'runs on every render'.  For routing checks that is the set
    the functions run on every render name: the curve chokepoint
    :func:`assert_render_curve_invariants`, the render plan's guards on the
    drawn geometry, and the render-layout chokepoint's guards.  The two sets
    match exactly, so a check moved into or out of any of them moves tier."""
    always_on = _always_on_checks()
    tier_a = {spec.name for spec in CHECK_REGISTRY if spec.tier == "A"}
    assert tier_a == always_on, (
        f"Tier-A checks {sorted(tier_a)} != always-on checks {sorted(always_on)}"
    )


def _all_guard_specs() -> list:
    """Every classified guard: the dispatched ``GUARD_REGISTRY`` plus the
    classification-only ``INLINE_GUARD_REGISTRY`` (guards engine.py invokes at
    a specific stage rather than through the Pass C / final runner)."""
    return [*GUARD_REGISTRY, *guards.INLINE_GUARD_REGISTRY]


def test_render_layout_chokepoint_is_tier_a_minus_authoring_guards() -> None:
    """The render-layout chokepoint runs exactly the Tier-A guards that are
    observational postconditions: every Tier-A guard from both registries minus
    the two authoring-error guards, which raise a ``ValueError`` on
    un-renderable input and stay always-on hard fails in the engine."""
    tier_a = {spec.name for spec in _all_guard_specs() if spec.tier == "A"}
    chokepoint = {spec.name for spec in guards.render_layout_invariant_specs()}
    assert chokepoint == tier_a - guards._RENDER_CHOKEPOINT_AUTHORING_GUARDS
    assert guards._RENDER_CHOKEPOINT_AUTHORING_GUARDS <= tier_a


def _guards_citing_an_issue() -> dict[str, set[str]]:
    """Map every ``_guard_*`` whose source cites a ``#NNN`` issue to those
    issue tokens, so a guard born of a specific bug cannot silently drop the
    regression trail."""
    out: dict[str, set[str]] = {}
    for name, obj in vars(guards).items():
        if name.startswith("_guard_") and inspect.isfunction(obj):
            issues = set(re.findall(r"#\d{3,}", inspect.getsource(obj)))
            if issues:
                out[name] = issues
    return out


def test_no_registry_guard_duplicates_an_always_on_check() -> None:
    """A ``validate=True`` guard that merely raises around a check the render
    already runs on its own, in the curve chokepoint or among the render plan's
    guards, is pure duplication: the check runs on every render regardless of
    ``validate``.  The check is the single authority; the guard wrapper must
    not re-register it."""
    chokepoint = _render_chokepoint_checks() | _drawn_geometry_render_checks()
    offenders = {}
    for spec in GUARD_REGISTRY:
        refs = set(re.findall(r"\bcheck_[a-z_]+", inspect.getsource(spec.fn)))
        dup = refs & chokepoint
        if dup:
            offenders[spec.name] = sorted(dup)
    assert not offenders, (
        "validate-only guards duplicate always-on render-chokepoint checks "
        f"(drop the wrapper; the check already runs on every render): {offenders}"
    )


# Geometric properties checked by both a runtime guard and the offline
# validator oracle, each single-sourced through one shared predicate: the
# guard contributes tier/registry/raise semantics, the oracle contributes
# ``Violation`` packaging, and neither re-implements the geometry.  The tuple
# is ``(guard_name, oracle_name, shared_predicate_name)``.
_SHARED_GEOMETRY_PREDICATES = (
    ("_guard_no_section_overlap", "check_section_overlap", "iter_section_overlaps"),
    (
        "_guard_stations_within_bbox",
        "check_station_containment",
        "iter_stations_outside_bbox",
    ),
    (
        "_guard_no_coincident_station_coords",
        "check_coincident_stations",
        "iter_coincident_stations",
    ),
    (
        "_guard_no_route_through_section",
        "check_edge_section_crossing",
        "routes_through_unrelated_sections",
    ),
    ("_guard_no_label_overlap", "check_label_overlap", "_residual_label_overlaps"),
    (
        "_guard_serpentine_no_backtrack",
        "check_serpentine_no_backtrack",
        "iter_serpentine_backtracks",
    ),
)


def test_guard_and_oracle_share_one_geometry_predicate() -> None:
    """Each duplicated geometric property is single-sourced across the
    guards/oracle file boundary: both the runtime guard and the offline
    validator check must reference the same shared predicate, so a geometry
    rule (tolerance, exemption scope) lives in exactly one place and the two
    cannot silently drift."""
    import layout_validator

    missing: dict[str, list[str]] = {}
    for guard_name, oracle_name, predicate in _SHARED_GEOMETRY_PREDICATES:
        guard_src = inspect.getsource(getattr(guards, guard_name))
        oracle_src = inspect.getsource(getattr(layout_validator, oracle_name))
        absent = [
            f"{side}:{name}"
            for side, name, src in (
                ("guard", guard_name, guard_src),
                ("oracle", oracle_name, oracle_src),
            )
            if predicate not in src
        ]
        if absent:
            missing[predicate] = absent
    assert not missing, (
        "guard/oracle pairs not routed through their shared predicate "
        f"(each side must call it, not re-implement the geometry): {missing}"
    )


def test_every_guard_is_classified_in_exactly_one_registry() -> None:
    """Every defined ``_guard_*`` lives in exactly one of the two guard
    registries, so no guard escapes tier / issue-pin classification."""
    defined = _defined(guards, "_guard_")
    names = [spec.name for spec in _all_guard_specs()]
    duplicated = {n for n in names if names.count(n) > 1}
    assert not duplicated, f"guards in more than one registry: {sorted(duplicated)}"
    unclassified = defined - set(names)
    assert not unclassified, f"unclassified guards: {sorted(unclassified)}"
    stale = set(names) - defined
    assert not stale, f"registry names with no guard: {sorted(stale)}"


def test_issue_pinned_guards_record_their_issue_as_data() -> None:
    """Every guard whose source cites an issue carries that issue in its
    spec's ``issue_pin``, so consolidation cannot lose the regression trail."""
    by_name = {spec.name: spec for spec in _all_guard_specs()}
    missing = {}
    for name, issues in _guards_citing_an_issue().items():
        spec = by_name.get(name)
        pinned = set(spec.issue_pin) if spec else set()
        absent = issues - pinned
        if absent:
            missing[name] = sorted(absent)
    assert not missing, f"guards citing an issue but not pinning it as data: {missing}"


def test_issue_pinned_guards_document_why_they_are_narrow() -> None:
    """A guard kept pinned to a past issue must populate ``narrow_reason``
    saying why it stays narrow rather than expressing a general property, so
    the field is an enforced contract rather than optional documentation."""
    undocumented = [
        spec.name
        for spec in _all_guard_specs()
        if spec.issue_pin and not spec.narrow_reason
    ]
    assert not undocumented, (
        f"issue-pinned guards with no narrow_reason: {sorted(undocumented)}"
    )
