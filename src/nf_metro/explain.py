"""Explains WHY nf-metro made each layout decision for a parsed graph.

This is the data behind ``nf-metro explain``: a causal answer to "why did
nf-metro do that?".  It surfaces the rule that fired for each non-trivial
inferred decision and each synthetic element the engine inserted, then the
lane plan's decisions: every lane, perpendicular port offset, forced
crossing and port order, each with the rule that decided it and the ids that
rule read; then the corridor record's: every order of items in a corridor,
strip low side, corridor crossing, lane index, block side, block order and
spacing, each with the rule that decided it, what it read and the rules it
rests on.  Why a lane belongs to its block is not recorded.

:mod:`nf_metro.introspect` answers "what did nf-metro build" (structure);
this module answers "why did it choose that" (causation).

The inferred and synthetic decisions are read from the parsed graph, the lane
plan's and the corridor record's from a layout of a copy with no render
options, never permissive: one the plan refuses or that aborts reports that
state in their place.
"""

from __future__ import annotations

import copy
import json
import warnings as warnings_module
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from nf_metro.layout.corridor_order import CorridorRecord, LegEnd
    from nf_metro.layout.corridor_rules import CorridorWhy
    from nf_metro.layout.lane_plan import ForcedCrossing, LanePlan
    from nf_metro.layout.lane_rules import LaneWhy, Step
    from nf_metro.layout.port_order_plan import PortOrder
    from nf_metro.parser.model import MetroGraph, Section

from nf_metro.api import prepare_graph
from nf_metro.errors import NfMetroError, PlanError
from nf_metro.introspect import station_kind
from nf_metro.layout.corridor_order import (
    block_name,
    edge_name,
    key_name,
    strip_name,
)
from nf_metro.layout.lane_plan import recorded_lane_plan
from nf_metro.layout.lane_rules import LaneRule
from nf_metro.layout.routing.common import resolve_section
from nf_metro.parser.model import MERGE_JUNCTION_PREFIX
from nf_metro.parser.provenance import (
    ConnectorEndpointRole,
    DecisionReason,
    EffectiveDecision,
)
from nf_metro.render.legend import resolve_logo_file
from nf_metro.render.svg import ROUTING_ABORTS

__all__ = ["build_explain", "format_explain_json", "format_explain_text"]

# Aspect keys — used in both the formatter's _ASPECT_ORDER and each decision dict.
_A_LAYOUT = "layout"
_A_DIRECTION = "direction"
_A_ENTRY = "entry_side"
_A_EXIT = "exit_side"
_A_JUNCTION = "junction"
_A_BYPASS = "bypass"
_A_LANE = "lane"
_A_PERPENDICULAR = "perpendicular"
_A_CROSSING = "crossing"
_A_PORT_ORDER = "port_order"
_A_CORRIDOR_ORDER = "corridor_order"
_A_CORRIDOR_CROSSING = "corridor_crossing"
_A_CORRIDOR_SEAT = "corridor_seat"

# Source labels
_SRC_INFERRED = "inferred"
_SRC_INFERRED_PINNED = "inferred-then-pinned"
_SRC_SYNTHETIC = "synthetic"
_SRC_PLANNED = "planned"

_ASPECT_HEADERS = {
    _A_LAYOUT: "Layout structure",
    _A_DIRECTION: "Section directions (inferred)",
    _A_ENTRY: "Entry port sides (inferred)",
    _A_EXIT: "Exit port sides (inferred)",
    _A_JUNCTION: "Fan-out junctions (synthetic)",
    _A_BYPASS: "Bypass stations (synthetic)",
    _A_LANE: "Lane plan (planned)",
    _A_PERPENDICULAR: "Perpendicular port offsets (planned)",
    _A_CROSSING: "Forced crossings (planned)",
    _A_PORT_ORDER: "Port orders (planned)",
    _A_CORRIDOR_ORDER: "Corridor orders (planned)",
    _A_CORRIDOR_CROSSING: "Corridor crossings (planned)",
    _A_CORRIDOR_SEAT: "Corridor seats (planned)",
}
_ASPECT_ORDER = list(_ASPECT_HEADERS)

# Lane plan states
_PLAN_SEALED = "sealed"
_PLAN_NONE = "none"
_PLAN_REFUSED = "refused"
_PLAN_ABORTED = "aborted"
_RECORDED = "recorded"
_RECORDED_EMPTY = "no corridors"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def build_explain(
    graph: MetroGraph,
    warnings: list[str] | None = None,
    *,
    section_filter: str | None = None,
    station_filter: str | None = None,
    laid_out: MetroGraph | None = None,
) -> dict[str, Any]:
    """Build the structured explanation dict for a parsed graph.

    *warnings* are parse-time warning messages captured by the caller.

    *section_filter* restricts decisions to those involving the named section.
    *station_filter* restricts decisions to those involving the named station.
    *laid_out* is a layout of *graph* the caller holds, read for its lane plan.
    """
    dag = graph.section_dag
    dag_succs: dict[str, set[str]] = dag.successors if dag is not None else {}
    dag_preds: dict[str, set[str]] = dag.predecessors if dag is not None else {}

    decisions: list[dict[str, Any]] = []

    _add_layout_decisions(graph, decisions)
    _add_direction_decisions(graph, dag_succs, dag_preds, decisions)
    _add_port_decisions(graph, dag_preds, decisions)
    _add_junction_decisions(graph, decisions)
    _add_bypass_decisions(graph, decisions)
    plans = _add_planned_decisions(graph, laid_out, decisions)

    if section_filter:
        decisions = [d for d in decisions if section_filter in d.get("sections", [])]
    if station_filter:
        decisions = [d for d in decisions if d.get("subject") == station_filter]

    inferred = sum(
        1 for d in decisions if d["source"] in (_SRC_INFERRED, _SRC_INFERRED_PINNED)
    )
    synthetic = sum(1 for d in decisions if d["source"] == _SRC_SYNTHETIC)
    planned = sum(1 for d in decisions if d["source"] == _SRC_PLANNED)

    return {
        "title": graph.title or None,
        "warnings": list(warnings or []),
        "decisions": decisions,
        "summary": {"inferred": inferred, "synthetic": synthetic, "planned": planned},
        "plans": plans,
        "filter": {"section": section_filter, "station": station_filter},
    }


def format_explain_json(data: dict[str, Any]) -> str:
    """Serialise the explanation dict as indented JSON."""
    return json.dumps(data, indent=2)


def format_explain_text(data: dict[str, Any]) -> str:
    """Render the explanation dict as human-readable text."""
    out: list[str] = []
    out.append(f"Explain: {data['title'] or '(untitled)'}")

    if data["warnings"]:
        out.append("")
        out.append("Warnings:")
        for w in data["warnings"]:
            out.append(f"  ! {w}")

    out.append("")
    out.append(_plan_state_line(data["plans"]))
    out.append(_record_state_line(data["plans"]))

    decisions = data["decisions"]
    if not decisions:
        out.append("")
        filt = data.get("filter", {})
        subject = filt.get("section") or filt.get("station")
        if subject:
            out.append(f"No layout decisions found for '{subject}'.")
        else:
            out.append("No layout decisions to explain (all settings are explicit).")
        return "\n".join(out)

    parts = [f"{count} {source}" for source, count in data["summary"].items() if count]
    if parts:
        out.append(f"({', '.join(parts)})")

    by_aspect: dict[str, list[dict[str, Any]]] = {}
    for d in decisions:
        by_aspect.setdefault(d["aspect"], []).append(d)

    for aspect in _ASPECT_ORDER:
        group = by_aspect.get(aspect, [])
        if not group:
            continue
        out.append("")
        out.append(f"{_ASPECT_HEADERS.get(aspect, aspect)}:")
        for d in group:
            subject = d["subject"]
            decision = d["decision"]
            detail = d["detail"]
            if aspect == _A_LAYOUT:
                out.append(f"  {detail}")
            elif aspect in (_A_JUNCTION, _A_BYPASS):
                out.append(f"  {subject}: {detail}")
            elif d["source"] == _SRC_PLANNED:
                line = f" {d['line']}" if "line" in d else ""
                why = f" ({detail})" if detail else ""
                out.append(f"  [{subject}]{line} -> {decision}: {d['rule']}{why}")
            else:
                state = d.get("state")
                state_suffix = f" [{state}]" if state else ""
                out.append(f"  [{subject}] -> {decision}{state_suffix}: {detail}")

    return "\n".join(out)


# ---------------------------------------------------------------------------
# Decision builders
# ---------------------------------------------------------------------------


def _decision(
    subject: str,
    subject_type: str,
    aspect: str,
    decision: str,
    source: str,
    rule: str,
    detail: str,
    sections: list[str],
    provenance: EffectiveDecision[Any] | None = None,
    **extra: object,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "subject": subject,
        "subject_type": subject_type,
        "aspect": aspect,
        "decision": decision,
        "source": source,
        "rule": rule,
        "detail": detail,
        "sections": sections,
    }
    if provenance is not None:
        result.update(
            {
                "state": provenance.state.value,
                "locked": provenance.is_reinference_locked,
                "provenance_reason": provenance.reason.value,
                "authored_values": [
                    value.value if hasattr(value, "value") else value
                    for value in provenance.authored_values
                ],
            }
        )
    result.update(extra)
    return result


def _add_layout_decisions(
    graph: MetroGraph,
    decisions: list[dict[str, Any]],
) -> None:
    """Emit a fold/row explanation when the layout spans multiple rows."""
    real_sections = graph.real_sections
    if not real_sections:
        return

    sid_rows = {sid: _section_grid_row(graph, sid) for sid in real_sections}
    rows: dict[int, list[str]] = {}
    for sid, row in sid_rows.items():
        rows.setdefault(row, []).append(sid)

    if len(rows) <= 1:
        return

    if not any(
        row > 0 and not graph.layout_provenance.author_owns_grid(sid)
        for sid, row in sid_rows.items()
    ):
        return

    threshold = graph.layout_provenance.effective_fold_threshold
    n_rows = len(rows)
    section_list = ", ".join(
        f"row {r}: [{', '.join(sorted(sids))}]" for r, sids in sorted(rows.items())
    )
    decisions.append(
        _decision(
            "layout",
            "layout",
            _A_LAYOUT,
            f"{n_rows} rows",
            _SRC_INFERRED,
            "fold-threshold",
            (
                f"Layout spans {n_rows} rows because the section chain exceeded "
                f"the fold threshold ({threshold} station-columns). "
                f"{section_list}."
            ),
            list(real_sections),
        )
    )


def _add_direction_decisions(
    graph: MetroGraph,
    dag_succs: dict[str, set[str]],
    dag_preds: dict[str, set[str]],
    decisions: list[dict[str, Any]],
) -> None:
    """Emit a direction decision for each section whose direction was inferred."""
    for sec_id, section in graph.sections.items():
        provenance = graph.layout_provenance.direction_decision(sec_id)
        if provenance is None or provenance.is_author_owned:
            continue

        if provenance.reason is DecisionReason.TALL_ANCHOR_DIRECTION:
            rule = provenance.reason.value
            detail = (
                "The tall-anchor packer selected horizontal flow and locked it "
                "so later direction inference cannot rotate the stacked chain."
            )
        elif provenance.reason is DecisionReason.RAIL_SECTION_DIRECTION:
            rule = provenance.reason.value
            detail = (
                "Rails run left to right, so the section's horizontal flow is "
                "locked before direction inference reads the grid."
            )
        elif provenance.reason is DecisionReason.FLOW_REORIENTED_DIRECTION:
            rule = provenance.reason.value
            detail = (
                "Endpoint resolution reversed the inferred horizontal flow and "
                "locked it so the port remains beside its connecting station."
            )
        elif provenance.reason is DecisionReason.EXPLICIT_GRID_DEFAULT_DIRECTION:
            rule = provenance.reason.value
            detail = (
                "The section keeps the horizontal default because its grid cell "
                "is author-owned, so the initial geometry inference does not "
                "derive a direction from neighbouring cells."
            )
        else:
            rule, detail = _explain_direction(
                graph, sec_id, section, dag_succs, dag_preds
            )
        decisions.append(
            _decision(
                sec_id,
                "section",
                _A_DIRECTION,
                section.direction,
                provenance.state.value,
                rule,
                detail,
                [sec_id],
                provenance,
            )
        )


def _add_port_decisions(
    graph: MetroGraph,
    dag_preds: dict[str, set[str]],
    decisions: list[dict[str, Any]],
) -> None:
    """Emit each engine-owned connector-side decision independently."""
    topology = graph.route_topology
    if topology is None:
        return

    for connector in topology.connectors:
        for role, sec_id, aspect in (
            (
                ConnectorEndpointRole.EXIT,
                connector.source_section,
                _A_EXIT,
            ),
            (
                ConnectorEndpointRole.ENTRY,
                connector.target_section,
                _A_ENTRY,
            ),
        ):
            endpoint = graph.layout_provenance.endpoint_key(connector.id, role)
            provenance = graph.layout_provenance.endpoint_decision(endpoint)
            if provenance is None or provenance.is_author_owned:
                continue

            section = graph.sections[sec_id]
            side = provenance.value.value
            if provenance.reason in (
                DecisionReason.FOLD_RELOCATED_SIDE,
                DecisionReason.FLOW_REANCHORED_SIDE,
                DecisionReason.RESOLUTION_SIDE_SELECTION,
            ):
                authored = ", ".join(
                    value.value for value in provenance.authored_values
                )
                original = authored or "an inferred side"
                rule = provenance.reason.value
                detail = (
                    f"Connector {connector.line_id} ({connector.source} -> "
                    f"{connector.target}) uses {side.upper()} after endpoint "
                    f"resolution replaced {original.upper()}; the effective side "
                    "is engine-owned."
                )
            elif role is ConnectorEndpointRole.ENTRY:
                rule, detail = _explain_entry_side(
                    graph, sec_id, section, dag_preds, [side]
                )
                detail = (
                    f"Connector {connector.line_id} ({connector.source} -> "
                    f"{connector.target}): {detail}"
                )
            else:
                rule, detail = _explain_exit_side(section, [side])
                detail = (
                    f"Connector {connector.line_id} ({connector.source} -> "
                    f"{connector.target}): {detail}"
                )
            decisions.append(
                _decision(
                    sec_id,
                    "section",
                    aspect,
                    side,
                    provenance.state.value,
                    rule,
                    detail,
                    [sec_id],
                    provenance,
                )
            )


def _add_junction_decisions(graph: MetroGraph, decisions: list[dict[str, Any]]) -> None:
    """Emit an explanation for each junction inserted by _resolve_sections."""
    for jid in graph.junctions:
        out_edges = graph.edges_from(jid)
        in_edges = graph.edges_to(jid)

        if jid.startswith(MERGE_JUNCTION_PREFIX):
            src_sections = sorted(
                {
                    graph.section_for_station(e.source) or "?"
                    for e in in_edges
                    if e.source != jid
                }
            )
            lines = sorted({e.line_id for e in in_edges})
            tgt_port = out_edges[0].target if out_edges else "?"
            tgt_sec = (
                graph.ports[tgt_port].section_id if tgt_port in graph.ports else "?"
            )
            all_secs = sorted(set(src_sections) | {tgt_sec})
            decisions.append(
                _decision(
                    jid,
                    "station",
                    _A_JUNCTION,
                    "merge-junction",
                    _SRC_SYNTHETIC,
                    "merge-junction",
                    (
                        f"Merge junction: {len(in_edges)} same-line paths "
                        f"({', '.join(lines)}) from sections "
                        f"[{', '.join(src_sections)}] "
                        f"converge on a single entry port in '{tgt_sec}'."
                    ),
                    all_secs,
                )
            )
        else:
            tgt_ports = {e.target for e in out_edges if e.target in graph.ports}
            tgt_sections = sorted(
                {graph.ports[pid].section_id for pid in tgt_ports if pid in graph.ports}
            )
            in_ports = {e.source for e in in_edges if e.source in graph.ports}
            src_section = "?"
            for pid in in_ports:
                port = graph.ports.get(pid)
                if port and not port.is_entry:
                    src_section = port.section_id
                    break

            all_lines = sorted({e.line_id for e in out_edges})
            all_secs = sorted({src_section} | set(tgt_sections))
            decisions.append(
                _decision(
                    jid,
                    "station",
                    _A_JUNCTION,
                    "fan-out-junction",
                    _SRC_SYNTHETIC,
                    "fan-out-junction",
                    (
                        f"Fan-out junction: lines [{', '.join(all_lines)}] leave "
                        f"'{src_section}' and diverge to "
                        f"{len(tgt_sections)} section(s): [{', '.join(tgt_sections)}]."
                    ),
                    all_secs,
                )
            )


def _add_bypass_decisions(graph: MetroGraph, decisions: list[dict[str, Any]]) -> None:
    """Emit an explanation for each bypass-V station."""
    for sid, station in graph.stations.items():
        if station_kind(graph, sid) != "bypass":
            continue
        bypassed = graph.stations.get(station.bypasses_station_id)  # type: ignore[arg-type]
        bypassed_label = (
            f"'{bypassed.label}'"
            if bypassed and bypassed.label
            else f"station {station.bypasses_station_id!r}"
        )
        lines = sorted(graph.station_lines(sid))
        sec_id = station.section_id or "?"
        decisions.append(
            _decision(
                sid,
                "station",
                _A_BYPASS,
                "bypass-v",
                _SRC_SYNTHETIC,
                "bypass-v",
                (
                    f"Hidden bypass-V station routes line(s) [{', '.join(lines)}] "
                    f"clear of {bypassed_label}'s label marker in "
                    f"section '{sec_id}'."
                ),
                [sec_id],
            )
        )


def _plan_state_line(plans: dict[str, Any]) -> str:
    state, error = plans["lane_plan"], plans["error"]
    message = error and (error["message"].splitlines() or [""])[0]
    if state == _PLAN_SEALED:
        return "Lane plan: sealed (each row names the rule that decided it)"
    if state == _PLAN_NONE:
        return "Lane plan: none (this layout plans no lanes)"
    if state == _PLAN_REFUSED:
        return (
            f"Lane plan: refused by the {error['plan']} plan, rule "
            f"{error['rule']} on {', '.join(error['subject'])}: {message}"
        )
    return f"Lane plan: aborted ({error['class']}: {message})"


def _record_state_line(plans: dict[str, Any]) -> str:
    state = plans["corridor_record"]
    if state == _RECORDED:
        return "Corridor record: recorded (each row names the rule that decided it)"
    if state == _RECORDED_EMPTY:
        return "Corridor record: recorded, no corridors"
    if state == _PLAN_NONE:
        return "Corridor record: none (this layout records no corridors)"
    return f"Corridor record: {state} with the lane plan"


def _add_planned_decisions(
    graph: MetroGraph,
    laid_out: MetroGraph | None,
    decisions: list[dict[str, Any]],
) -> dict[str, Any]:
    """Emit the lane plan's and the corridor record's decisions; return
    their states."""
    if laid_out is None:
        if not graph.stations:
            return _states(_PLAN_NONE, None)
        laid = copy.deepcopy(graph)
        laid.permissive = False
        # Layout warnings describe the render, not the map being explained.
        with warnings_module.catch_warnings():
            warnings_module.simplefilter("ignore")
            try:
                laid_out = prepare_graph(laid, source_dir=graph.source_dir or "")
            except PlanError as exc:
                return _states(_PLAN_REFUSED, exc)
            # Routing aborts reject a layout without being NfMetroErrors.
            except (NfMetroError, *ROUTING_ABORTS) as exc:
                return _states(_PLAN_ABORTED, exc)
            # A logo path that resolves nowhere rejects the map before layout.
            except ValueError as exc:
                logos = (getattr(graph, a) for a in graph.LOGO_PATH_FIELDS)
                if all(
                    resolve_logo_file(p, graph.source_dir or "") for p in logos if p
                ):
                    raise
                return _states(_PLAN_ABORTED, exc)
    corridors = laid_out._corridor_plan
    record = None if corridors is None else corridors.record
    rows = [] if record is None else _corridor_rows(record)
    states = {
        "corridor_record": _PLAN_NONE
        if record is None
        else _RECORDED
        if rows
        else _RECORDED_EMPTY
    }
    plan = recorded_lane_plan(laid_out)
    if plan is not None:
        decisions.extend(_why_rows(laid_out, plan))
        decisions.extend(_crossing_row(crossing) for crossing in plan.tracks.forced)
        decisions.extend(
            _port_order_row(laid_out, order)
            for _port_id, order in sorted(plan.port_orders.orders.items())
        )
    decisions.extend(rows)
    lane_plan = _PLAN_NONE if plan is None else _PLAN_SEALED
    return {"lane_plan": lane_plan, **states, "error": None}


def _states(state: str, exc: BaseException | None) -> dict[str, Any]:
    """The lane plan and the corridor record both in *state*, for *exc*."""
    error = None if exc is None else _error(exc)
    return {"lane_plan": state, "corridor_record": state, "error": error}


def _error(exc: BaseException) -> dict[str, Any]:
    error: dict[str, Any] = {"class": type(exc).__name__, "message": str(exc)}
    if isinstance(exc, PlanError):
        error.update(message=exc.message, plan=exc.plan, rule=exc.rule)
        error["subject"] = list(exc.subject)
    return error


def _names(ids: tuple[str, ...]) -> str:
    return ", ".join(f"`{i}`" for i in ids)


def _why_detail(why: LaneWhy, line: str) -> str:
    """*why* in words: what it read, then each later move; the lane it gave
    only where a later move changed it."""
    names, own = _names(why.read), why.read == (line,)
    if why.rule is LaneRule.FILL_PAST:
        read = f"one past {names}; after {names} in run order (order not recorded)"
    elif why.rule is LaneRule.RUN_FLOOR:
        read = ("its own" if own else f"{names}'s") + " section slot"
    elif why.rule is LaneRule.BUNDLED_PART and own:
        read = "its own section slot among the part's lines"
    else:
        read = f"reads {names}" if names else ""
    if why.then:
        read = ", ".join(filter(None, [f"lane {why.lane}", read]))
    parts = [read] if read else []
    parts += [_move(step) for step in why.then]
    if why.also:
        agreed = [f"{a.rule.value} reading {_names(a.read)}" for a in why.also]
        parts.append("agreed by " + " and ".join(agreed))
    if why.over is not None:
        moved = "".join(f", {_move(step)}" for step in why.over.then)
        parts.append(f"replacing {why.over.rule.value} at {why.over.lane}{moved}")
    return "; ".join(parts)


def _move(step: Step) -> str:
    reading = f", reading {_names(step.read)}" if step.read else ""
    return f"then {step.rule.value} to {step.lane}{reading}"


def _why_rows(graph: MetroGraph, plan: LanePlan) -> list[dict[str, Any]]:
    """A row per recorded lane, then per perpendicular port offset."""
    keyed = [
        (_A_LANE, node, lid, why)
        for (node, lid), why in sorted(plan.tracks.why.items())
    ] + [
        (_A_PERPENDICULAR, port_id, lid, why)
        for port_id, laid in sorted(plan.tracks.perpendicular_why.items())
        for lid, why in sorted(laid.items())
    ]
    rows = []
    for aspect, node, lid, why in keyed:
        section = resolve_section(graph, graph.stations[node])
        rows.append(
            _decision(
                node,
                "station",
                aspect,
                str(why.final),
                _SRC_PLANNED,
                why.rule.value,
                _why_detail(why, lid),
                [section.id if section else "?"],
                line=lid,
                read=list(why.read),
                steps=[_entry(step) for step in why.then],
                agreed=[agreed.rule.value for agreed in why.also],
                replaced=None
                if why.over is None
                else {**_entry(why.over), "steps": [_entry(s) for s in why.over.then]},
            )
        )
    return rows


def _entry(entry: LaneWhy | Step) -> dict[str, Any]:
    return {"rule": entry.rule.value, "lane": entry.lane, "read": list(entry.read)}


def _crossing_row(crossing: ForcedCrossing) -> dict[str, Any]:
    """A forced crossing: at its port, or across its section's run."""
    where = {"across": crossing.across, "turn": crossing.turn, "run": crossing.run}
    return _decision(
        crossing.port or crossing.section_id,
        "station" if crossing.port else "section",
        _A_CROSSING,
        " x ".join(crossing.lines),
        _SRC_PLANNED,
        crossing.rule.value,
        " ".join(
            [f"lines {', '.join(crossing.lines)} cross"]
            + [f"{key} {value}" for key, value in where.items() if value]
        ),
        [crossing.section_id],
        lines=list(crossing.lines),
        across=crossing.across,
        turn=crossing.turn,
        run=crossing.run,
    )


def _end(end: LegEnd) -> str:
    at = "start" if end.at_start else "end"
    return f"{edge_name(end.edge)} leg {end.leg} {at}"


def _corridor_why(why: CorridorWhy) -> dict[str, Any]:
    return {
        "rule": why.rule.value,
        "read": list(why.read),
        "votes": [
            {"kind": v.kind.value, "agrees": v.agrees, "end": _end(v.end)}
            for v in why.votes
        ],
        "over": [rule.value for rule in why.over],
        "by": [_corridor_why(by) for by in why.by],
    }


def _corridor_detail(why: CorridorWhy) -> str:
    """*why* in words: what it read, the votes it counted, the other rules
    in play and the reasons it rests on."""
    votes = [
        f"{v.kind.value} {'for' if v.agrees else 'against'}" + f" at {_end(v.end)}"
        for v in why.votes
    ]
    rests = [
        f"{by.rule.value} ({detail})"
        if (detail := _corridor_detail(by))
        else by.rule.value
        for by in why.by
    ]
    parts = [
        f"reads {_names(why.read)}" if why.read else "",
        f"votes {', '.join(votes)}" if votes else "",
        f"with {', '.join(r.value for r in why.over)} in play" if why.over else "",
        f"resting on {'; '.join(rests)}" if rests else "",
    ]
    return "; ".join(filter(None, parts))


def _corridor_row(
    aspect: str, subject: str, decision: str, sections: Iterable[str], why: CorridorWhy
) -> dict[str, Any]:
    return _decision(
        subject,
        "corridor",
        aspect,
        decision,
        _SRC_PLANNED,
        why.rule.value,
        _corridor_detail(why),
        sorted(set(sections)),
        why=_corridor_why(why),
    )


def _corridor_rows(record: CorridorRecord) -> list[dict[str, Any]]:
    """A row per corridor order of two items, strip low side and corridor
    crossing, then per seat group's lane index, block side, block order and
    spacing."""
    orders = record.orders
    rows = [
        _corridor_row(
            _A_CORRIDOR_ORDER,
            key_name(key),
            f"{a.line} before {b.line}",
            (*key.low, *key.high),
            b.why,
        )
        for key, items in sorted(orders.orders.items(), key=lambda kv: key_name(kv[0]))
        for a, b in zip(items, items[1:], strict=False)
        if b.why is not None
    ]
    rows += [
        _corridor_row(
            _A_CORRIDOR_ORDER,
            strip_name(strip),
            f"low side travels {orders.low_travel[strip].name}",
            (*strip[1], *strip[2]),
            why,
        )
        for strip, why in sorted(orders.low_why.items())
    ]
    rows += [
        _corridor_row(
            _A_CORRIDOR_CROSSING,
            key_name(c.key),
            " x ".join(c.lines),
            (*c.key.low, *c.key.high),
            c.why,
        )
        for c in record.crossings
    ]
    for g, group in enumerate(record.seats.groups):
        strips = sorted(
            s for b in group.blocks for lane in b.lanes for s in lane.strips
        )
        subject = f"{strip_name(strips[0])} group {g}"
        sections = [name for s in strips for name in (*s[1], *s[2])]
        names = [block_name(b) for b in group.blocks]
        side = {-1: "low", 0: "centred", 1: "high"}
        for name, block in zip(names, group.blocks, strict=True):
            for lane in block.lanes:
                at = f"{lane.line} lane {lane.index} of {name}"
                if lane.after is not None:
                    after = f"{at} after the lane before it in its channel"
                    rows.append(
                        _corridor_row(
                            _A_CORRIDOR_SEAT, subject, after, sections, lane.after
                        )
                    )
                if lane.why is not None:
                    rows.append(
                        _corridor_row(_A_CORRIDOR_SEAT, subject, at, sections, lane.why)
                    )
            if block.seat is not None:
                decision = f"block {name} (membership not recorded) {side[block.side]}"
                rows.append(
                    _corridor_row(
                        _A_CORRIDOR_SEAT, subject, decision, sections, block.seat
                    )
                )
        rows += [
            _corridor_row(
                _A_CORRIDOR_SEAT, subject, f"{low} below {high}", sections, why
            )
            for (low, high), why in zip(
                zip(names, names[1:]), group.order_why, strict=True
            )
        ]
        rows += [
            _corridor_row(
                _A_CORRIDOR_SEAT,
                subject,
                f"{names[a]} to {names[b]} spaced {gap:g}",
                sections,
                why,
            )
            for (a, b, gap), why in zip(group.spacings, group.spacing_why, strict=True)
        ]
    return rows


def _port_order_row(graph: MetroGraph, order: PortOrder) -> dict[str, Any]:
    lines = order.lines or ()
    pairs = [
        {"lines": [a, b], "rule": pair.rule.value, "via": list(pair.via)}
        for (a, b), pair in zip(zip(lines, lines[1:]), order.pairs, strict=True)
    ]
    detail = [
        f"{p['lines'][0]} before {p['lines'][1]}: {p['rule']}"
        + (f" reading {', '.join(p['via'])}" if p["via"] else "")
        for p in pairs
    ]
    if order.lanes:
        detail.append("on lanes " + ", ".join(map(str, order.lanes)))
    return _decision(
        order.port_id,
        "station",
        _A_PORT_ORDER,
        " < ".join(lines) if order.lines is not None else "undecided",
        _SRC_PLANNED,
        order.rule.value,
        f"missing {order.missing}"
        if order.lines is None
        else "; ".join(detail) or "one line",
        [graph.ports[order.port_id].section_id],
        lines=list(lines),
        pairs=pairs,
        lanes=list(order.lanes),
    )


# ---------------------------------------------------------------------------
# Rule derivation helpers
# ---------------------------------------------------------------------------


def _section_grid_col(graph: MetroGraph, sec_id: str) -> int:
    """Return the effective grid column, consulting grid_overrides first."""
    if sec_id in graph.grid_overrides:
        return graph.grid_overrides[sec_id][0]
    return graph.sections[sec_id].grid_col


def _section_grid_row(graph: MetroGraph, sec_id: str) -> int:
    """Return the effective grid row for *sec_id*, consulting grid_overrides first."""
    if sec_id in graph.grid_overrides:
        return graph.grid_overrides[sec_id][1]
    return graph.sections[sec_id].grid_row


def _explain_direction(
    graph: MetroGraph,
    sec_id: str,
    section: Section,
    dag_succs: dict[str, set[str]],
    dag_preds: dict[str, set[str]],
) -> tuple[str, str]:
    """Return (rule, detail) explaining why *section* got its direction."""
    direction = section.direction
    succs = sorted(dag_succs.get(sec_id, set()))
    preds = sorted(dag_preds.get(sec_id, set()))
    my_col = _section_grid_col(graph, sec_id)
    my_row = _section_grid_row(graph, sec_id)

    if direction == "TB":
        for tgt in succs:
            tgt_row = _section_grid_row(graph, tgt) if tgt in graph.sections else -1
            if tgt_row != my_row and tgt_row >= 0:
                return (
                    "fold-bridge",
                    f"Section acts as a vertical bridge between row {my_row} and "
                    f"row {tgt_row}; TB direction routes lines downward "
                    f"at the fold point.",
                )
        below_succs = [
            tgt
            for tgt in succs
            if tgt in graph.sections and _section_grid_row(graph, tgt) == my_row + 1
        ]
        if below_succs:
            names = [graph.sections[t].name for t in below_succs]
            return (
                "successors-below",
                f"All successors are in the row directly below "
                f"(row {my_row + 1}): {', '.join(names)}.",
            )
        return (
            "successors-below",
            f"All successors are positioned directly below section '{section.name}'.",
        )

    if direction == "RL":
        succ_cols = [
            (tgt, _section_grid_col(graph, tgt))
            for tgt in succs
            if tgt in graph.sections
        ]
        if succ_cols and all(c < my_col for _, c in succ_cols):
            succ_desc = ", ".join(
                f"'{graph.sections[t].name}' (col {c})" for t, c in succ_cols
            )
            return (
                "successors-to-left",
                f"All successors are to the left (col {my_col}): {succ_desc}; "
                f"RL direction reads right-to-left.",
            )
        if not succs and preds:
            pred_cols = [
                (src, _section_grid_col(graph, src))
                for src in preds
                if src in graph.sections
            ]
            if pred_cols and any(c >= my_col for _, c in pred_cols):
                pred_desc = ", ".join(
                    f"'{graph.sections[src].name}' (col {c})" for src, c in pred_cols
                )
                return (
                    "return-row-leaf",
                    f"Terminal section on a return row; predecessor(s) "
                    f"{pred_desc} are to the right.",
                )
        return (
            "reverse-flow",
            "Right-to-left flow: predecessors are positioned to the right.",
        )

    # LR (default)
    if not preds:
        return (
            "source-section",
            f"Section '{section.name}' has no upstream predecessors; LR is the "
            f"default flow direction for pipeline heads.",
        )
    pred_descs = [
        f"'{graph.sections[src].name}' (col {_section_grid_col(graph, src)})"
        for src in preds
        if src in graph.sections
    ]
    if pred_descs:
        return (
            "flow-aligned-default",
            f"Predecessor(s) {', '.join(pred_descs)} are to the left; LR is "
            f"the default downstream flow direction.",
        )
    return (
        "flow-aligned-default",
        "Default left-to-right flow direction.",
    )


def _explain_entry_side(
    graph: MetroGraph,
    sec_id: str,
    section: Section,
    dag_preds: dict[str, set[str]],
    sides: list[str],
) -> tuple[str, str]:
    """Return (rule, detail) explaining the inferred entry port side."""
    if not sides:
        return ("no-predecessors", "No upstream predecessors; no entry port created.")

    side_str = ", ".join(sides)
    direction = section.direction

    preds = sorted(dag_preds.get(sec_id, set()))
    for src in preds:
        src_sec = graph.sections.get(src)
        if not src_sec:
            continue
        if (
            src_sec.direction == "TB"
            and _section_grid_row(graph, src) < _section_grid_row(graph, sec_id)
            and "top" in sides
        ):
            return (
                "vertical-drop",
                f"Predecessor '{src_sec.name}' is a vertical (TB) section "
                f"in the row above; entry placed on TOP to receive the "
                f"downward flow.",
            )

    if direction in ("LR", "RL"):
        expected = "left" if direction == "LR" else "right"
        if expected in sides:
            return (
                "flow-aligned-entry",
                f"Section flows {direction}; entry placed on {side_str.upper()} "
                f"(the leading edge) to receive the incoming flow.",
            )

    pred_descs = []
    for src in preds:
        src_sec = graph.sections.get(src)
        if src_sec:
            pred_descs.append(
                f"'{src_sec.name}' "
                f"(col {_section_grid_col(graph, src)}, "
                f"row {_section_grid_row(graph, src)})"
            )
    pred_part = (
        f"predecessor(s) {', '.join(pred_descs)}"
        if pred_descs
        else "predecessor position"
    )
    return (
        "relative-position",
        f"Entry placed on {side_str.upper()} based on the grid position of "
        f"{pred_part} relative to this section.",
    )


def _explain_exit_side(
    section: Section,
    sides: list[str],
) -> tuple[str, str]:
    """Return (rule, detail) explaining the inferred exit port side."""
    if not sides:
        return ("no-successors", "No downstream successors; no exit port created.")

    side_str = ", ".join(sides)
    direction = section.direction

    if direction == "TB" and any(s in sides for s in ("left", "bottom")):
        return (
            "fold-exit",
            f"Fold bridge section; exit placed on {side_str.upper()} toward "
            f"the successor(s) on the return row.",
        )

    if direction in ("LR", "RL"):
        expected = "right" if direction == "LR" else "left"
        if expected in sides:
            return (
                "flow-aligned-exit",
                f"Section flows {direction}; exit placed on {side_str.upper()} "
                f"(the trailing edge) toward downstream sections.",
            )

    return (
        "relative-position",
        f"Exit placed on {side_str.upper()} based on successor grid position.",
    )
