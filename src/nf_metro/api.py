"""Shared rendering entry points for the parse -> layout -> render pipeline.

The CLI (:mod:`nf_metro.cli`) and any embedding caller (the browser playground,
notebooks, other tools) both turn ``.mmd`` text into a settled
:class:`~nf_metro.parser.model.MetroGraph` and an SVG/HTML string. The option
cascade that drives that path - explicit option > ``%%metro`` directive >
default - lives here so both surfaces resolve it identically.

:func:`prepare_graph` returns a laid-out graph for callers that need to inspect
layout state or build a :class:`~nf_metro.render.plan.RenderPlan`.
:func:`render_string` is the one-call convenience that returns the rendered
string.
"""

from __future__ import annotations

import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from nf_metro.convert import InputFormat
    from nf_metro.edits import ApplyReport, Edit

from nf_metro.edits import apply_hand_edits
from nf_metro.errors import EmptyGraphError, UnknownInactiveLineError
from nf_metro.layout import LAYOUT_REFUSALS, compute_layout
from nf_metro.layout.title_band import resolve_title_band_bottom
from nf_metro.options import (
    INVALID,
    LAYOUT_OPTIONS,
    coerce,
    is_line_order,
    validate_layout_options,
)
from nf_metro.parser import parse_metro_mermaid
from nf_metro.parser.commitments import (
    CommitmentConflictError,
    LayoutCommitmentOverlay,
)
from nf_metro.parser.directives import apply_legend_directive
from nf_metro.parser.model import LineSpread, MetroGraph, PermissiveGuardWarning
from nf_metro.render.font_embed import apply_font_portability
from nf_metro.render.html import emit_render_plan_html
from nf_metro.render.legend import logo_is_resolvable
from nf_metro.render.ns import class_prefix_context
from nf_metro.render.plan import RenderPlan
from nf_metro.render.style import Theme
from nf_metro.render.svg import build_render_plan, emit_render_plan
from nf_metro.text_metrics import (
    MetricsFace,
    metrics_face_context,
    metrics_face_for_portability,
)
from nf_metro.themes import ResolvedTheme, bound_stack, resolve_theme
from nf_metro.themes.stack import THEMEABLE_LAYOUT_OPTIONS


@dataclass
class RenderConfig:
    """Render-side options that control SVG/HTML output format and appearance.

    Pass as ``config=RenderConfig(...)`` to :func:`render_string`.
    """

    output_format: Literal["svg", "html"] = "svg"
    debug: bool = False
    responsive: bool = False
    embed_font: bool = False
    text_to_paths: bool = False
    svg_class_prefix: str = ""
    inject_dark_mode_css: bool = True
    chrome_css: bool = True
    self_color_scheme: bool = True
    baked_mode: str | None = None
    bare: bool = False
    embed_basename: str = "metro_map.html"
    # SVG only: emit nf_metro.render.animate.FRAME_SLOT where the animated
    # balls would go, leaving one SVG that a raster caller fills per frame
    # (nf_metro.render.video). Ignored unless the map is animated.
    animation_frame_slot: bool = False
    # ``None`` means "no caller override": the render uses whichever lines the
    # map itself marks inactive by directive. A concrete set (including the empty
    # set) replaces that default outright, so ``frozenset()`` forces every line
    # active regardless of the directive.
    inactive_line_ids: frozenset[str] | None = None
    # Hand edits (nf_metro.edits) override the finished plan, after routing.
    # ``None`` applies the map's own %%metro edits: line; ``()`` applies none.
    edits: tuple[Edit, ...] | None = None

    @property
    def font_portability(self) -> Literal["embed", "paths"] | None:
        """Return the requested self-contained font strategy."""
        if self.text_to_paths:
            return "paths"
        if self.embed_font:
            return "embed"
        return None

    @property
    def metrics_face(self) -> MetricsFace:
        """Return the face whose metrics must govern this render."""
        return metrics_face_for_portability(self.font_portability)


def apply_layout_overrides(graph: MetroGraph, opts: Mapping[str, object]) -> None:
    """Write each explicitly-set registry option onto its graph field.

    Parse-time options (``fold_threshold``) are skipped: their value reaches
    the graph through :func:`~nf_metro.parser.parse_metro_mermaid` instead.
    """
    for opt in LAYOUT_OPTIONS:
        if opt.parse_time:
            continue
        value = opts.get(opt.name)
        if opt.parse is not None and isinstance(value, str):
            value, expected = coerce(opt, value)
            if value is INVALID:
                raise ValueError(f"{opt.name}: expected {expected}")
        if value is not None:
            setattr(graph, opt.target_attr, value)
            if opt.name == "line_order" and is_line_order(value):
                graph.layout_provenance.record_caller_line_order(value)


def apply_theme_layout(graph: MetroGraph, resolved: ResolvedTheme) -> None:
    """Write the theme's layout options the map's directives left unset.

    Explicit caller options are applied afterwards and win over both.
    """
    for name, value in resolved.layout.items():
        if name not in graph.directive_options:
            setattr(graph, THEMEABLE_LAYOUT_OPTIONS[name].target_attr, value)


@dataclass(frozen=True)
class RenderResult:
    """Rendered content and the immutable plan used to create it."""

    content: str
    plan: RenderPlan
    edit_report: ApplyReport | None = None


def _emit_svg_plan(graph: MetroGraph, plan: RenderPlan, cfg: RenderConfig) -> str:
    """Emit one production SVG plan with the complete render configuration."""
    with class_prefix_context(cfg.svg_class_prefix):
        content = emit_render_plan(
            plan,
            animate=graph.animate,
            animation_frame_slot=cfg.animation_frame_slot,
            responsive=cfg.responsive,
            inject_dark_mode_css=cfg.inject_dark_mode_css,
            self_color_scheme=cfg.self_color_scheme,
            baked_mode=cfg.baked_mode,
        )
    return apply_font_portability(content, cfg.font_portability)


def render_graph_result(
    graph: MetroGraph, theme_obj: Theme, cfg: RenderConfig
) -> RenderResult:
    """Render a laid-out graph and return its content and plan."""
    try:
        effective_inactive = graph.resolve_inactive_line_ids(cfg.inactive_line_ids)
    except UnknownInactiveLineError as e:
        raise UnknownInactiveLineError(f"--inactive-lines: {e}") from None
    if cfg.output_format == "html":
        plan = build_render_plan(
            graph,
            theme_obj,
            debug=cfg.debug,
            legend_position="none",
            metrics_face=cfg.metrics_face,
            inactive_line_ids=effective_inactive,
        )
        plan, report = apply_hand_edits(plan, cfg.edits, graph.hand_edits)
        content = emit_render_plan_html(
            plan,
            animate=graph.animate,
            embed_basename=cfg.embed_basename,
            font_portability=cfg.font_portability,
            inject_dark_mode_css=cfg.inject_dark_mode_css,
            self_color_scheme=cfg.self_color_scheme,
            baked_mode=cfg.baked_mode,
        )
        return RenderResult(content, plan, report)

    plan = build_render_plan(
        graph,
        theme_obj,
        debug=cfg.debug,
        chrome_css=cfg.chrome_css,
        bare=cfg.bare,
        metrics_face=cfg.metrics_face,
        inactive_line_ids=effective_inactive,
    )
    plan, report = apply_hand_edits(plan, cfg.edits, graph.hand_edits)
    return RenderResult(_emit_svg_plan(graph, plan, cfg), plan, report)


def render_graph(graph: MetroGraph, theme_obj: Theme, cfg: RenderConfig) -> str:
    """Render a laid-out graph using *cfg*.

    Use this when you already hold a laid-out graph (e.g. from
    :func:`prepare_graph`) and want the render half of :func:`render_string`
    without re-parsing.
    """
    return render_graph_result(graph, theme_obj, cfg).content


def _resolve_commitment_options(
    layout_options: Mapping[str, object] | None,
    layout_commitments: LayoutCommitmentOverlay | None,
) -> dict[str, object]:
    """Validate *layout_options* and merge a caller's committed values, if any.

    Each supplied option must fall within its registry entry's declared range;
    a directive or CLI flag is held to the same range when its text is parsed.
    A committed value must agree with an explicitly supplied option of the
    same name; a caller and its layout options disagreeing is a programming
    error in the caller, not a user-facing one.
    """
    opts = dict(layout_options or {})
    validate_layout_options(opts)
    if layout_commitments is not None:
        for name, committed in (
            ("fold_threshold", layout_commitments.caller.fold_threshold),
            ("line_order", layout_commitments.caller.line_order),
        ):
            if committed is None:
                continue
            supplied = opts.get(name)
            if supplied is not None and supplied != committed:
                raise CommitmentConflictError(
                    f"caller {name!r} values disagree: {supplied!r} and {committed!r}"
                )
            opts[name] = committed
    return opts


def _parse_source(
    text: str,
    *,
    input_format: InputFormat | None = None,
    title: str | None = None,
    line_spread: str | None = None,
    layout_options: Mapping[str, object] | None = None,
    layout_commitments: LayoutCommitmentOverlay | None = None,
) -> MetroGraph:
    """Parse *text* into an un-laid-out graph: the cheap half of :func:`prepare_graph`.

    Runs the grammar, directives, and pre-layout inference, applying the
    parse-time half of the option cascade (``fold_threshold``,
    ``auto_process``, ``process_scope``, ``line_order`` provenance,
    ``line_spread``) and the *input_format* conversion (``--from``), but never
    :func:`~nf_metro.layout.compute_layout`.

    Hand the result to :func:`prepare_graph` to finish the job (there, as
    *source*) without re-reading or re-parsing the text.
    """
    opts = _resolve_commitment_options(layout_options, layout_commitments)

    if input_format is not None:
        from nf_metro.convert import convert_dag

        text = convert_dag(text, input_format, title=title or "")

    fold = opts.get("fold_threshold")
    auto_process = opts.get("auto_process")
    process_scope = opts.get("process_scope")
    caller_line_order = opts.get("line_order")
    return parse_metro_mermaid(
        text,
        max_station_columns=fold if isinstance(fold, int) else None,
        auto_process=auto_process if isinstance(auto_process, bool) else None,
        process_scope=process_scope if isinstance(process_scope, str) else None,
        caller_line_order=(
            caller_line_order if is_line_order(caller_line_order) else None
        ),
        caller_line_spread=(
            LineSpread(line_spread) if line_spread is not None else None
        ),
        _layout_commitments=layout_commitments,
    )


def _prepare_graph_state(
    text: str | MetroGraph,
    *,
    input_format: InputFormat | None = None,
    title: str | None = None,
    line_spread: str | None = None,
    logo: str | None = None,
    legend: str | None = None,
    layout_options: Mapping[str, object] | None = None,
    source_dir: str = "",
    bare: bool = False,
    output_format: Literal["svg", "html"] = "svg",
    layout_commitments: LayoutCommitmentOverlay | None = None,
    theme: str | None = None,
) -> MetroGraph:
    """Run the production preparation cascade up to the layout boundary.

    *text* already being a graph means a parse already happened, so
    *layout_commitments* (a parse-time concern) has nowhere left to apply;
    passing one raises rather than silently doing nothing.
    """
    opts = _resolve_commitment_options(layout_options, layout_commitments)
    if isinstance(text, MetroGraph):
        if layout_commitments is not None:
            raise CommitmentConflictError(
                "layout_commitments cannot be applied to an already-parsed "
                "graph; pass them to _parse_source() instead"
            )
        graph = text
    else:
        graph = _parse_source(
            text,
            input_format=input_format,
            title=title,
            line_spread=line_spread,
            layout_options=layout_options,
            layout_commitments=layout_commitments,
        )
    if not graph.stations:
        raise EmptyGraphError(
            "the map defines no stations, so there is nothing to lay out or "
            "draw; the source declares no node or edge lines the parser "
            "recognised"
        )

    if source_dir:
        graph.source_dir = source_dir
    apply_theme_layout(graph, bound_stack(graph, theme))
    apply_layout_overrides(graph, opts)

    if source_dir:
        for attr in MetroGraph.LOGO_PATH_FIELDS:
            raw: str = getattr(graph, attr)
            if not raw:
                continue
            # A %%metro logo: directive is a path the author wrote relative to
            # their .mmd file, so it must win over a same-named file that
            # happens to sit in the caller's cwd -- source_dir first, unlike
            # resolve_logo_file's raw-first order (which suits `logo=`, below,
            # a path the caller wrote relative to their own cwd).
            candidate = Path(source_dir) / raw
            if candidate.is_file():
                setattr(graph, attr, str(candidate))
            elif logo_is_resolvable(raw):
                setattr(graph, attr, raw)
    if logo is not None:
        graph.logo_path = str(logo)
    if legend is not None:
        apply_legend_directive(legend, graph)
    if title is not None:
        graph.title = title

    for attr in MetroGraph.LOGO_PATH_FIELDS:
        raw = getattr(graph, attr)
        if raw and not logo_is_resolvable(raw):
            # `logo=` (the CLI's --logo) is applied after the source-directory
            # pass above, so it is resolved against the working directory and
            # naming the directive here would send the caller to the wrong
            # place. Only an unresolved directive value can still be relative
            # to *source_dir*.
            from_parameter = logo is not None and attr == "logo_path"
            origin = "logo=" if from_parameter else "%%metro logo:"
            raise ValueError(f"{origin} path {raw!r} not found")

    html = output_format == "html"
    graph.title_band_bottom = resolve_title_band_bottom(
        graph,
        draws_chrome=html or not bare,
        legend_drawn=not html and graph.legend_placement.position != "none",
    )
    return graph


def prepare_graph(
    text: str | MetroGraph,
    *,
    input_format: InputFormat | None = None,
    title: str | None = None,
    line_spread: str | None = None,
    logo: str | None = None,
    legend: str | None = None,
    layout_options: Mapping[str, object] | None = None,
    source_dir: str = "",
    bare: bool = False,
    output_format: Literal["svg", "html"] = "svg",
    metrics_face: MetricsFace = MetricsFace.FALLBACK,
    theme: str | None = None,
) -> MetroGraph:
    """Parse *text*, apply option overrides, and compute the layout in place.

    *text* is the map's text, or an already-parsed graph, for a caller that
    needs the same source laid out more than once (e.g. an SVG and an HTML
    output of one map) without re-reading or re-parsing it: ``input_format``,
    ``line_spread``, and the parse-time layout options have already been
    consumed by that parse and are ignored here, and ``layout_commitments``
    is rejected outright (it can only apply during parsing). Layout settles
    the graph **in place**, so a caller reusing one parse for several layouts
    must pass a separate copy of it each time (:func:`copy.deepcopy`).

    ``bare`` and ``output_format`` mirror the eventual render call (the CLI's
    ``--bare``/``--format`` flags): used here only to resolve
    ``graph.title_band_bottom`` before layout runs, so the title-band
    clearance in ``layout/title_band.py`` reserves exactly the canvas-top
    title and standalone logo the render will draw. HTML output always draws
    that band regardless of ``bare``, and its embedded SVG forces the legend
    off, so a configured logo is always standalone there.

    ``theme`` is the render's theme stack when the caller picks one (the CLI's
    ``--theme``); without it the map's ``%%metro theme:`` applies. Layout
    options the stack sets fill those the map's directives leave unset, and
    ``layout_options`` override both.

    Returns the settled graph.

    **Exception contract.** Propagates the pipeline's typed errors. The
    specific parse/layout-authoring types below all subclass
    :class:`~nf_metro.NfMetroError`, so catching that one type handles "this
    input was rejected" generically; catch a specific type instead to handle
    that case distinctly. A grammar or directive error in the ``.mmd`` text
    can also surface as a plain :class:`ValueError` that is *not* an
    :class:`~nf_metro.NfMetroError` (the parser raises many of these ad hoc,
    not through a dedicated type); catch ``ValueError`` separately to cover
    that case too.

    - A *layout_options* value of the wrong type or outside the range its
      :data:`~nf_metro.options.LAYOUT_OPTIONS` entry declares (for example a
      ``track_gap`` above 3): :class:`ValueError`.
    - A source that parses to no stations at all (an empty file, or one whose
      ``graph`` block holds nothing the grammar recognises):
      :class:`~nf_metro.errors.EmptyGraphError` (also a :class:`ValueError`).
    - A dangling edge or port reference that survived parsing:
      :class:`~nf_metro.parser.UnresolvedEndpointError` /
      :class:`~nf_metro.parser.UnresolvedPortSectionError` (both also
      :class:`ValueError`).
    - A cyclic station graph: :class:`~nf_metro.parser.CyclicGraphError`
      (also a :class:`ValueError`).
    - A section grid that cannot be rendered honestly:
      :class:`~nf_metro.layout.BackwardFlowError` (an inter-section edge
      would have to flow backward) or
      :class:`~nf_metro.layout.MixedEntryDirectionError` (one section is
      entered from more than one approach direction) - both also
      :class:`ValueError`.
    - An engine self-check failing mid-layout:
      :class:`~nf_metro.layout.PhaseInvariantError` (not a ``ValueError``;
      indicates a problem in the layout engine's own intermediate state
      rather than the input).
    - A layout plan that cannot decide the map:
      :class:`~nf_metro.layout.PlanError` (not a ``ValueError``), naming the
      plan, the rule it cannot meet and the ids the rule is about. The
      corridor record that closes layout raises its subclasses
      :class:`~nf_metro.layout.corridor_membership.RecordError` and
      :class:`~nf_metro.layout.corridor_order.SeatError`.

    This function only parses and lays out the graph; it never draws it, so
    it raises no other render-time self-check described in
    :func:`render_string`'s docstring.

    When ``graph.permissive`` is set (``%%metro permissive: true`` or
    ``--permissive``), a :class:`~nf_metro.layout.PhaseInvariantError` or
    :class:`~nf_metro.layout.PlanError` raised mid-layout is downgraded to a
    :class:`UserWarning` instead; the graph is returned carrying whatever
    coordinates the engine had computed before the failing phase, for a
    caller-side best-effort render attempt, which can itself raise where the
    drawing needs a decision the layout never reached. A real cycle, backward
    flow, or mixed entry directions raise unconditionally: those leave no
    geometry to fall back to.
    """
    graph = _prepare_graph_state(
        text,
        input_format=input_format,
        title=title,
        line_spread=line_spread,
        logo=logo,
        legend=legend,
        layout_options=layout_options,
        source_dir=source_dir,
        bare=bare,
        output_format=output_format,
        theme=theme,
    )

    with metrics_face_context(metrics_face):
        if graph.permissive:
            try:
                compute_layout(graph)
            except LAYOUT_REFUSALS as e:
                warnings.warn(
                    f"layout guard downgraded under permissive mode: "
                    f"{type(e).__name__}: {e}",
                    category=PermissiveGuardWarning,
                    stacklevel=2,
                )
        else:
            compute_layout(graph)
    return graph


def render_string(
    text: str,
    *,
    config: RenderConfig | None = None,
    theme: str | None = None,
    mode: str | None = None,
    input_format: InputFormat | None = None,
    title: str | None = None,
    line_spread: str | None = None,
    logo: str | None = None,
    legend: str | None = None,
    layout_options: Mapping[str, object] | None = None,
    source_dir: str = "",
) -> str:
    """Render *text* to an SVG (default) or interactive HTML string.

    A one-call wrapper over :func:`prepare_graph` plus :func:`render_graph`.
    Callers that also need the graph (e.g. to run
    :func:`nf_metro.render.validate_render` on the output) should call
    :func:`prepare_graph` and :func:`render_graph` directly.

    *source_dir* is the directory the map's ``.mmd`` came from, against which
    its ``%%metro logo:`` paths resolve; a caller rendering file text must pass
    it or those paths only resolve when the process cwd happens to match.

    *config* is a :class:`RenderConfig` carrying every render-side option
    (output format, ``debug``, ``responsive``, ``embed_font``, and so on). Its
    ``self_color_scheme`` (default ``True``) makes the root ``<svg>`` declare
    ``color-scheme: light dark`` so ``light-dark()`` custom properties resolve
    against the viewer's OS preference; set it ``False`` when inlining the SVG
    into a host page that owns the color-scheme (the CLI's
    ``--no-self-color-scheme``).

    Raises everything :func:`prepare_graph` documents, plus three render-only
    cases from the draw step (:func:`render_graph`):

    - A ``fold_threshold`` set too small for the map can leave the router
      unable to separate bundles at the compacted width; this is reframed
      as :class:`~nf_metro.layout.FoldThresholdError` (also an
      :class:`~nf_metro.NfMetroError` and a :class:`ValueError`) naming the
      directive to relax, rather than the render-time engine self-check it
      would otherwise raise.
    - At the map's natural (un-folded) width, a raw render-time self-check
      can fire directly: one of
      :data:`~nf_metro.render.svg.ROUTING_ABORTS`
      (:class:`~nf_metro.layout.routing.invariants.CurveInvariantError`,
      :class:`~nf_metro.layout.routing.convergences.ConvergenceInvariantError`,
      :class:`~nf_metro.layout.routing.corridor_cohort_integration.CorridorCohortCompilationError`,
      :class:`~nf_metro.layout.routing.exit_turns.ExitTurnInvariantError`,
      :class:`~nf_metro.layout.fan_plans.FanRouteInvariantError`,
      :class:`~nf_metro.layout.routing.invariants.RecordRunClearanceError`,
      :class:`~nf_metro.layout.routing.centrelines.SeamError`,
      :class:`~nf_metro.render.section_header.SectionHeaderClashError`,
      :class:`~nf_metro.render.svg.TitleBandRunError`),
      :class:`~nf_metro.render.section_header.SectionHeaderOverflowError`,
      :class:`~nf_metro.render.section_header.SectionHeaderBandError`, or
      :class:`~nf_metro.render.bridges.BridgeInvariantError`. These are
      deliberately **not** part of the :class:`~nf_metro.NfMetroError`
      hierarchy: they signal a defect in nf-metro's own drawing of an
      otherwise-valid graph, not a problem with the caller's input, so they
      are left uncaught here the same way the CLI leaves them as a raw
      traceback rather than a clean error message - report them as nf-metro
      bugs rather than handling them as expected input. ``ROUTING_ABORTS``
      also lists :class:`~nf_metro.layout.corridor_membership.RecordError` and
      :class:`~nf_metro.layout.corridor_order.SeatError`; those are
      :class:`~nf_metro.layout.PlanError`, raised from layout or from the
      draw step.
    - The post-layout envelope settlement that runs inside the draw step
      checks its own allocation reasoning against the geometry it left, and a
      violation raises :class:`~nf_metro.layout.PhaseInvariantError` from the
      render rather than from layout. Unlike the mid-layout guards of the same
      type, it is never downgraded under ``graph.permissive``: it reports that
      settlement's reasoning and its code have come apart, which leaves no
      geometry worth a best-effort draw.
    """
    effective_cfg = config or RenderConfig(baked_mode=(mode or "").strip() or None)
    graph = prepare_graph(
        text,
        input_format=input_format,
        title=title,
        line_spread=line_spread,
        logo=logo,
        legend=legend,
        layout_options=layout_options,
        source_dir=source_dir,
        bare=effective_cfg.bare,
        output_format=effective_cfg.output_format,
        metrics_face=effective_cfg.metrics_face,
        theme=theme,
    )
    if config is None and effective_cfg.baked_mode is None:
        effective_cfg.baked_mode = graph.mode.strip() or None
    theme_obj = resolve_theme(graph, mode=mode)
    return render_graph(graph, theme_obj, effective_cfg)


def editable_engine_plan(
    graph: MetroGraph, theme_obj: Theme, *, debug: bool = False
) -> RenderPlan:
    """Return the engine's unedited plan as the playground draws it.

    It is measured with the embedded font the playground ships, and it does
    not depend on any edit, so a caller can keep it across edits to one map.
    """
    return build_render_plan(
        graph,
        theme_obj,
        debug=debug,
        metrics_face=metrics_face_for_portability("embed"),
        inactive_line_ids=graph.resolve_inactive_line_ids(None),
    )


def render_editable(
    engine_plan: RenderPlan,
    edits: Sequence[Mapping[str, Any]] = (),
    gestures: Sequence[Mapping[str, Any]] = (),
    *,
    include_baseline: bool = True,
    rebase: bool = True,
    anchor: Sequence[Mapping[str, Any]] | None = None,
    engine_svg: bool = False,
) -> dict[str, Any]:
    """Render an engine plan with hand edits for the playground's editor.

    *edits* is the current changeset as JSON edits and *gestures* new editor
    gestures (edits naming only a target and ``after``) to fold into it, in
    order.  *rebase* carries the changeset onto *engine_plan* first; a caller
    whose changeset came back from this same plan can skip it.  *anchor*, when
    given, is the changeset as the user last edited it, carried instead of
    *edits*, so carrying is never chained through other layouts.  Returns
    JSON-ready data: the SVG, the canonical changeset, the edited geometry,
    the engine's geometry (``baseline``, when asked for), which edits were
    skipped or found drifted, which geometry rules the result breaks, and why
    any gesture was refused.  *engine_svg* also returns the engine's own
    drawing (``engine_svg``), so the editor can show it without the edits.
    """
    from nf_metro.edits import (
        EditsFormatError,
        apply_edits,
        edit_to_json,
        edits_from_json_list,
        fold_edit,
        rebase_edits,
        snapshot_geometry,
    )

    changeset = edits_from_json_list(edits)
    drifted: tuple[Any, ...] = ()
    if rebase:
        source = changeset if anchor is None else edits_from_json_list(anchor)
        changeset, drifted = rebase_edits(engine_plan, source)
    gesture_errors: list[str] = []
    for gesture in gestures:
        try:
            changeset = fold_edit(engine_plan, changeset, gesture)
        except EditsFormatError as e:
            gesture_errors.append(str(e))
    plan, report = apply_edits(engine_plan, changeset)

    def drawn(p: RenderPlan) -> str:
        svg = emit_render_plan(
            p, animate=p.graph.animate, responsive=True, self_color_scheme=False
        )
        return apply_font_portability(svg, "embed")

    svg = drawn(plan)
    geometry = snapshot_geometry(plan)
    payload: dict[str, Any] = {
        "svg": svg,
        "edits": [edit_to_json(e) for e in changeset],
        "geometry": geometry,
        "skipped": [
            {"edit": edit_to_json(s.edit), "reason": s.reason} for s in report.skipped
        ],
        "drifted": [edit_to_json(e) for e in (*drifted, *report.drifted)],
        "rule_warnings": list(report.warnings),
        "gesture_errors": gesture_errors,
    }
    if engine_svg:
        payload["engine_svg"] = svg if plan is engine_plan else drawn(engine_plan)
    if include_baseline:
        payload["baseline"] = (
            geometry if plan is engine_plan else snapshot_geometry(engine_plan)
        )
    return payload
