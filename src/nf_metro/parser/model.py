"""Data model for metro map graphs."""

from __future__ import annotations

import warnings
from collections.abc import Container, Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Literal,
    TypedDict,
    get_args,
)

from nf_metro.errors import NfMetroError, UnknownInactiveLineError
from nf_metro.options import Placement
from nf_metro.parser.provenance import LayoutProvenance

if TYPE_CHECKING:
    from nf_metro.edits.model import Edit
    from nf_metro.layout.bypass_requests import SectionSeats
    from nf_metro.layout.corridor_plan import CorridorPlan
    from nf_metro.layout.fan_plans import FanPlanExecution, FanPlanQuery
    from nf_metro.layout.lane_plan import LanePlan
    from nf_metro.layout.pass_metrics import LayoutMetrics
    from nf_metro.layout.rail_mode import RailLay
    from nf_metro.layout.route_plan import FanPlan
    from nf_metro.layout.window_plan import CoRowWindowRecord
    from nf_metro.parser.route_topology import (
        ResolvedEdge,
        RouteResolutionTrace,
        RouteTopology,
        RouteTopologyQuery,
    )
    from nf_metro.themes.stack import ResolvedTheme


class RowGridInfo(TypedDict):
    """Per-row grid metadata recorded by Stage 1.2 (``_align_row_y_grids``)."""

    section_ids: list[str]
    slot_count: int
    slot_spacing: float
    max_y_pad: float


class LayoutGeometryWarning(UserWarning):
    """A rendered layout is usable but carries a known geometry defect."""


class PermissiveGuardWarning(LayoutGeometryWarning):
    """A layout/render guard failure downgraded to a warning under ``graph.permissive``.

    Distinct from an ordinary :class:`UserWarning` so a caller collecting
    warnings (the CLI's ``--permissive`` report, the playground) can tell a
    guard downgrade apart from an unrelated warning raised during the same
    render.
    """


def split_guard_warnings(
    caught: list[warnings.WarningMessage],
) -> tuple[list[warnings.WarningMessage], list[warnings.WarningMessage]]:
    """Split a ``warnings.catch_warnings(record=True)`` capture by category.

    Returns ``(guard_warnings, other_warnings)``: entries categorised
    :class:`PermissiveGuardWarning` (a guard downgrade), and everything else,
    so a caller can report the former distinctly from a warning about
    something the engine merely ignored or adjusted.
    """
    guard = [w for w in caught if issubclass(w.category, PermissiveGuardWarning)]
    other = [w for w in caught if not issubclass(w.category, PermissiveGuardWarning)]
    return guard, other


@dataclass
class SectionDAG:
    """Section-level dependency graph built from inter-section edges.

    Built once during auto-layout (before _resolve_sections rewrites edges
    through ports and junctions) and stored on MetroGraph for reuse by
    section_placement and other layout phases.
    """

    successors: dict[str, set[str]]
    predecessors: dict[str, set[str]]
    edge_lines: dict[tuple[str, str], set[str]]

    @property
    def section_edges(self) -> set[tuple[str, str]]:
        """All (src_section, tgt_section) pairs."""
        return set(self.edge_lines.keys())


class PortSide(Enum):
    """Side of a section boundary where a port is located."""

    LEFT = "left"
    RIGHT = "right"
    TOP = "top"
    BOTTOM = "bottom"


class LineSpread(str, Enum):
    """How lines sharing a station relate to each other vertically.

    A single axis the user controls per graph and per section:

    - ``BUNDLE`` merges shared lines onto one trunk track; detours cascade
      downward from the top line (the default).
    - ``CENTERED`` also merges, but balances the bundle about the midline so
      the shared trunk sits centred and exclusive callers fan above and below.
    - ``RAILS`` does not merge: each line keeps its own parallel rail and a
      shared station renders as an interchange spanning the rails it uses.
    """

    BUNDLE = "bundle"
    CENTERED = "centered"
    RAILS = "rails"


VALID_LINE_STYLES = ("solid", "dashed", "dotted")

LINE_INACTIVE_KEYWORD = "inactive"
"""Literal fifth ``%%metro line:`` field marking a line inactive by default."""

FLOW_DIRECTIONS: tuple[str, ...] = ("LR", "RL", "TB", "BT")
"""Every flow direction a section may declare, paired by axis.

Each axis contributes a flow and its reverse: the X pair first, then the Y pair.
A quarter turn instead cycles ``LR -> TB -> RL -> BT``, so this order is not the
rotation order and iterating it does not walk the map's orientations.

Both the accepted set for ``%%metro direction:`` and the set a layout rule
quantifies over when it needs to know whether some property of the axis frame is
settled across all flows or differs between them.
"""

MARKER_SHAPE_CIRCLE = "circle"
MARKER_SHAPE_SQUARE = "square"
MARKER_SHAPE_PILL = "pill"
VALID_MARKER_SHAPES = (MARKER_SHAPE_CIRCLE, MARKER_SHAPE_SQUARE, MARKER_SHAPE_PILL)

# Fill keywords; any other value is treated as a literal colour (named or hex).
MARKER_FILL_OPEN = "open"
MARKER_FILL_SOLID = "solid"

ICON_TYPE_FILE = "file"
ICON_TYPE_FILES = "files"
ICON_TYPE_DIR = "dir"
VALID_ICON_TYPES = (
    ICON_TYPE_FILE,
    ICON_TYPE_FILES,
    ICON_TYPE_DIR,
)


@dataclass
class MetroLine:
    """A metro line (colored route through the graph)."""

    id: str
    display_name: str
    # The light colour the map pins this line to; ``None`` leaves the line to
    # its theme's palette. ``dark_color`` is the authored dark value, or
    # ``None`` to derive it from ``color`` against the theme's dark background.
    color: str | None = None
    style: str = "solid"
    # Marked inactive by the ``%%metro line:`` directive's optional ``inactive``
    # field. A render greys such lines unless a caller override (the
    # ``--inactive-lines`` flag / ``inactive_line_ids`` config) supplies its own
    # set, which replaces this default outright.
    default_inactive: bool = False
    # Declaration order, which picks the line's colour from a theme's
    # ``line_colors``; layout may reorder ``MetroGraph.lines``, this never.
    palette_index: int = 0
    dark_color: str | None = None
    # The colours every line of the map pins, which generated palette extras
    # steer clear of; kept current by ``MetroGraph.add_line``.
    map_pins: tuple[str, ...] = ()

    @property
    def pinned(self) -> bool:
        """Whether the map fixes this line's colour instead of the theme."""
        return self.color is not None


@dataclass(frozen=True)
class MarkerStyle:
    """Per-station marker shape and fill.

    ``shape`` is one of :data:`VALID_MARKER_SHAPES`: ``circle`` (fully rounded),
    ``square`` (sharp corners), or ``pill`` (a flat-edged capsule elongated
    along the line, used to flag a station whose detail is shown elsewhere).
    ``fill`` is ``open`` (background-coloured interior), ``solid`` (the theme's
    default station fill), or a literal colour (named or hex). When ``fill`` is
    a literal colour the marker is drawn filled with that colour.
    """

    shape: str = MARKER_SHAPE_CIRCLE
    fill: str = MARKER_FILL_SOLID


@dataclass
class MarkerLegendEntry:
    """A caption for a marker shape/fill combination in the marker key."""

    style: MarkerStyle
    caption: str


BYPASS_V_PREFIX = "__bypass_"


def is_bypass_v(station_id: str) -> bool:
    """True if *station_id* names a hidden bypass-V helper station.

    Bypass-V helpers are the routing-only nodes inserted by
    :mod:`nf_metro.parser.resolve` to route a line around a station it does
    not stop at.  Their ids are built with :data:`BYPASS_V_PREFIX`; this is
    the one place the prefix is interpreted.
    """
    return station_id.startswith(BYPASS_V_PREFIX)


@dataclass(frozen=True, slots=True)
class BypassRequest:
    """An edge of one line that skips stations its line also runs through.

    Whether the edge detours, and where, needs the section's tracks, so the
    parser records the request and leaves the authored edge direct; the layout
    resolves it once the skipped stations are seated.  ``skipped`` holds the
    stations of the columns no other helper serves, and ``chain`` the helpers
    the parser already routed the edge through, in flow order.  ``dead_ends``
    holds the stations the edge passes where its line stops: a loop the edge
    already rides runs on past them rather than rejoining through them.
    """

    source: str
    target: str
    line_id: str
    section_id: str
    skipped: frozenset[str]
    chain: tuple[str, ...] = ()
    dead_ends: frozenset[str] = frozenset()


@dataclass
class BypassRequestState:
    """The helpers one layout pass resolved its bypass requests to."""

    # Request helpers present in the graph.
    helper_ids: set[str] = field(default_factory=set)
    # Every request helper id any pass has made.
    known_ids: set[str] = field(default_factory=set)
    # (helper, line) for each parser chain helper a request spliced into
    # another line's path: withdrawn like a request helper, on that line only.
    spliced: set[tuple[str, str]] = field(default_factory=set)
    # Each section's seat record, decided at Stage 1.1.
    seats: dict[str, SectionSeats] = field(default_factory=dict)
    # Whether Stage 6.12 has seated the MARGIN helpers.
    margin_seated: bool = False
    # Each vertical-flow station a request helper skirts, and the side along X
    # the helper sits on, decided at its section's Stage 1.1.
    beside_label_sides: dict[str, float] = field(default_factory=dict)
    # The graph's edges and trace before the pass resolved any request, and its
    # edges after: the next pass restores the authored edges exactly when
    # nothing else rewrote them in between.
    authored_edges: list[Edge] | None = None
    resolved_edges: list[Edge] | None = None
    authored_trace: RouteResolutionTrace | None = None
    # Each authored hop the pass rewrote, with the hops through its helpers.
    replacements: dict[ResolvedEdge, tuple[ResolvedEdge, ...]] = field(
        default_factory=dict
    )


CONVERGE_PREFIX = "__converge_"


def is_converge_junction(station_id: str) -> bool:
    """True if *station_id* names a hidden terminus-convergence junction.

    Convergence junctions are the hidden nodes inserted by
    :mod:`nf_metro.parser.resolve` to merge a multi-source terminus's feeders
    before its icon.  Their ids are built with :data:`CONVERGE_PREFIX`; this is
    the one place the prefix is interpreted.
    """
    return station_id.startswith(CONVERGE_PREFIX)


@dataclass
class Station:
    """A node/station in the metro map."""

    id: str
    label: str
    section_id: str | None = None
    is_port: bool = False
    is_hidden: bool = False
    # For a hidden bypass-V helper station, the id of the real station whose
    # marker the routed line bypasses.  Lets the router seat the V's flat-run
    # corners clear of that station's name label (the V carries no label of its
    # own).  None for every non-bypass station.
    bypasses_station_id: str | None = None
    # Per-station marker style from %%metro marker:; None = default pill.
    marker: MarkerStyle | None = None
    # When True, the station is lifted above the section's top track in a
    # final layout phase.  Used for file-input nodes that would otherwise
    # consume a line-track Y slot.
    off_track: bool = False
    terminus_labels: list[str] = field(default_factory=list)
    terminus_icon_types: list[str] = field(default_factory=list)
    # Optional human-readable names for each terminus icon, rendered as a
    # caption outside the icon (e.g. "Samples" below a CSV file icon).
    # Parallel list to terminus_labels; empty string means no caption.
    terminus_names: list[str] = field(default_factory=list)
    # Per-icon flag (parallel to terminus_labels): render the format label as
    # bold white text on a dark banner inside the icon (transit-map style).
    # Default False keeps the plain centred label.
    terminus_icon_banners: list[bool] = field(default_factory=list)
    # Populated by layout engine
    x: float = 0.0
    y: float = 0.0
    layer: int = 0
    track: float = 0.0
    # Rail-mode span (set by the rail-mode layout for a section whose
    # ``line_spread`` resolves to ``rails``).  ``rail_top_y``/``rail_bottom_y``
    # are the Y of the topmost and bottommost rails this station's lines
    # occupy; when they differ the renderer draws one vertical pill spanning
    # that range.  None means the station was not laid out in rail mode
    # (normal pill rules apply).
    rail_top_y: float | None = None
    rail_bottom_y: float | None = None
    # Rail Ys this station actually *uses* (one per line it carries), set
    # alongside rail_top_y/rail_bottom_y in rail mode.  A spanning pill draws
    # a knob at each of these Ys; a rail that falls within the pill's span but
    # is absent here belongs to a line the station does not use and passes
    # behind the pill with no knob.  Empty when not laid out in rail mode.
    rail_used_ys: list[float] = field(default_factory=list)
    # Set on the sub-stations an interchange expands into (see
    # :class:`Interchange`): the ``node_id`` of the owning interchange.  The
    # renderer draws the whole interchange as one glyph anchored on its first
    # member and skips the others.  None for ordinary stations.
    interchange_id: str | None = None

    @property
    def is_terminus(self) -> bool:
        """Station has one or more file icons."""
        return len(self.terminus_labels) > 0

    @property
    def is_blank_terminus(self) -> bool:
        """A file-icon station with no text label of its own.

        Rendered as its icon (and an unrounded nub) at the line convergence
        rather than a labelled pill, so layout and routing treat it specially.
        """
        return self.is_terminus and not self.label.strip()

    @property
    def is_captioned_terminus(self) -> bool:
        """A blank file-icon terminus carrying an under-icon caption."""
        return self.is_blank_terminus and any(self.terminus_names)

    @property
    def terminus_caption_line_count(self) -> int:
        """Largest rendered line count among this station's icon captions."""
        return max(
            (name.count("\n") + 1 for name in self.terminus_names if name),
            default=0,
        )


# ``Edge.line_id`` for an edge the source wrote without a ``|line_id|``
# annotation. An unannotated edge and one naming an undeclared line are
# separate authoring defects, so the sentinel keeps them apart.
UNANNOTATED_LINE_ID = "default"


@dataclass
class Edge:
    """A directed edge between stations, belonging to a metro line."""

    source: str
    target: str
    line_id: str
    source_line: int | None = None


@dataclass
class StationGroup:
    """An annotative caption spanning a set of stations within a section.

    Purely decorative: it groups related stations (e.g. variant-caller
    families) under a shared caption rendered beneath (or above) the
    spanned stations' x-extent.  It does not influence layout coordinates.
    """

    label: str
    station_ids: list[str] = field(default_factory=list)
    position: Literal["above", "below"] = "below"


TextAlign = Literal["left", "center", "right"]
TEXT_ALIGNS: tuple[TextAlign, ...] = get_args(TextAlign)
# Far beyond any real map; keeps a typo from sizing a canvas out of memory.
TEXT_MAX_COORD = 20_000.0
TEXT_MAX_SIZE = 500.0


@dataclass
class CanvasText:
    """A free text box placed on the canvas by ``%%metro text:``.

    Decorative: drawn at its own canvas coordinates and never moves the map.
    With a ``width`` the text wraps to it; without one each line runs free.
    Colours left unset follow the theme's title colour.
    """

    id: str
    text: str
    x: float
    y: float
    width: float | None = None
    font_size: float | None = None
    bold: bool = False
    italic: bool = False
    align: TextAlign = "left"
    color: str | None = None
    dark_color: str | None = None


@dataclass
class Interchange:
    """A cross-track interchange: one logical step several lines pass through
    on their own tracks, drawn as a single connector glyph rather than a point
    the lines converge to.

    Authored as ``%%metro interchange: node | rail-1 lines | rail-2 lines`` (or
    inferred by auto-layout).  In :func:`resolve._expand_interchanges` the named
    node is expanded into one ordinary sub-station per rail (``member_ids``, top
    to bottom), each carrying that rail's lines; its edges are repointed to the
    sub-station whose rail owns the edge's line.  The renderer then draws the
    members as a single glyph (link bar + per-line knobs) under the shared
    ``label``.
    """

    node_id: str
    rails: list[list[str]] = field(default_factory=list)
    label: str = ""
    # Sub-station ids created for each rail, parallel to ``rails`` (filled in by
    # the expansion pass); empty until the node has been expanded.
    member_ids: list[str] = field(default_factory=list)
    # True when auto-layout inferred this interchange rather than the author
    # writing it; carried only for diagnostics (``info``/``explain``).
    inferred: bool = False


@dataclass
class Port:
    """A synthetic entry/exit point on a section boundary.

    Ports are created from inter-section edges and explicit %%metro entry/exit
    directives. They become invisible stations that participate in layout but
    are skipped during rendering.
    """

    id: str
    section_id: str
    side: PortSide
    is_entry: bool = True
    x: float = 0.0
    y: float = 0.0
    levelled_with: str | None = None
    """The entry port placement levelled this fold side exit with across a
    row gap, written at Stage 6.15a
    (:func:`~nf_metro.layout.phases.ports._realign_fold_lr_exit_ports`) and
    read by the corridor choice.  Each layout pass starts with no record, so a
    read before that pass's Stage 6.15a finds none.  A later widening may part
    the pair; the field keeps what placement decided."""


# Synthetic node ids are built from the node's section, side, port and line,
# so a hand edit addressed to one survives changes elsewhere in the source.
# A section has at most one entry and one exit port per side, an exit port at
# most one fork junction, and an entry port at most one merge junction per
# line.

FORK_JUNCTION_PREFIX = "__junction_"
MERGE_JUNCTION_PREFIX = "__merge_"


def section_port_id(section_id: str, side: PortSide, *, is_entry: bool) -> str:
    """Return the id of *section_id*'s entry or exit port on *side*."""
    kind = "entry" if is_entry else "exit"
    return f"{section_id}__{kind}_{side.value}"


def fork_junction_id(exit_port_id: str) -> str:
    """Return the id of the junction where *exit_port_id*'s lines split."""
    return f"{FORK_JUNCTION_PREFIX}{exit_port_id}"


def merge_junction_id(entry_port_id: str, line_id: str) -> str:
    """Return the id of the junction where *line_id* merges into *entry_port_id*."""
    return f"{MERGE_JUNCTION_PREFIX}{entry_port_id}__{line_id}"


def converge_junction_id(terminus_id: str, step: int) -> str:
    """Return the id of the *step*-th convergence in front of *terminus_id*."""
    return f"{CONVERGE_PREFIX}{terminus_id}_{step}"


def unique_node_id(base: str, taken: Container[str]) -> str:
    """Return *base*, or *base* with the first free ``_n`` suffix if taken."""
    if base not in taken:
        return base
    n = 2
    while f"{base}_{n}" in taken:
        n += 1
    return f"{base}_{n}"


@dataclass
class Section:
    """A first-class visual grouping of stations (subgraph).

    Used with the new subgraph-based format where sections are explicit
    Mermaid subgraphs with entry/exit port directives.
    """

    id: str
    name: str
    number: int = 0
    number_override: int | None = None
    station_ids: list[str] = field(default_factory=list)
    internal_edges: list[Edge] = field(default_factory=list)
    entry_ports: list[str] = field(default_factory=list)  # port IDs
    exit_ports: list[str] = field(default_factory=list)  # port IDs

    @property
    def port_ids(self) -> set[str]:
        """Set of all entry- and exit-port IDs on this section."""
        return set(self.entry_ports).union(self.exit_ports)

    @property
    def draws_box(self) -> bool:
        """Whether the section renders its box, header and number badge."""
        return not (self.is_implicit or self.is_hidden)

    @property
    def is_drawn_box(self) -> bool:
        """Whether the section renders a box with a non-empty extent."""
        return self.bbox_w > 0 and self.bbox_h > 0 and self.draws_box

    @property
    def has_badge(self) -> bool:
        """Whether the section draws a number badge: it draws a box and its
        number is positive (0 means none)."""
        return self.draws_box and self.number > 0

    # Hints from %%metro entry/exit directives: list of (side, [line_ids])
    exit_hints: list[tuple[PortSide, list[str]]] = field(default_factory=list)
    entry_hints: list[tuple[PortSide, list[str]]] = field(default_factory=list)
    # Internal flow direction ("LR" = left-to-right, "TB" = top-to-bottom)
    direction: str = "LR"
    # Bounding box (set by layout engine)
    bbox_x: float = 0.0
    bbox_y: float = 0.0
    bbox_w: float = 0.0
    bbox_h: float = 0.0
    # Grid position (for section placement)
    grid_col: int = -1  # -1 means auto
    grid_row: int = -1
    grid_row_span: int = 1
    grid_col_span: int = 1
    # Global offset (set by section placement)
    offset_x: float = 0.0
    offset_y: float = 0.0
    # Implicit sections are auto-created for loose stations; no visible box
    is_implicit: bool = False
    # Hidden sections (id starts with ``_``) keep their grid cell but draw no
    # box, header or number
    is_hidden: bool = False
    # Extra runway, in whole grid columns, that the strike-clearance loop grows
    # on the entry/exit side when a boundary-fan diagonal rakes a station's name
    # label.  Sides are independent so the loop grows only the struck one.  The
    # column pitch is left fixed; the section's flat run lengthens so the
    # transition seats outside the label's x-extent.
    label_strike_entry_cols: int = 0
    label_strike_exit_cols: int = 0
    # Extra columns of intra-section gap the strike-clearance loop inserts
    # before a given layer (keyed by layer index; pushes that layer and every
    # downstream layer along the flow axis).  Lengthens the flat run into a
    # station whose own descent/ascent diagonal would otherwise rake its label.
    label_strike_layer_gaps: dict[int, int] = field(default_factory=dict)
    # Extra whole grid columns of flat lead reserved before an off-track output's
    # diagonal, keyed by the producer station id.  The strike-clearance loop
    # grows this when an off-track output's diagonal rakes its own producer's
    # name label: a longer lead seats the divergence past the label's x-extent
    # and cascades through the off-track ``layer_push`` to shift the downstream
    # subtree along.  Empty (a no-op) for every layout that draws no such strike.
    off_track_lead_extra: dict[str, int] = field(default_factory=dict)
    # Lines pinned to an end of the section's lane order, set by track
    # assignment for a line that joins the bundle from one side of the trunk:
    # negative pins toward the first lane, positive toward the last, and a
    # larger magnitude pins further out.
    lane_ends: dict[str, float] = field(default_factory=dict)
    # The stations whose runs set each pinned line's pin; the pin holds only
    # where the line reaches from them.
    lane_end_seeds: dict[str, frozenset[str]] = field(default_factory=dict)


def agreed_lane_end(pins: Iterable[float]) -> float | None:
    """The lane-end pin several *pins* of one line agree on, else ``None``.

    Pins agree when they all point toward the same end; the outermost wins.
    """
    values = list(pins)
    if values and (all(v > 0 for v in values) or all(v < 0 for v in values)):
        return max(values, key=abs)
    return None


class UnresolvedEndpointError(NfMetroError, ValueError):
    """Raised when an edge references a station id that is not in the graph.

    The resolver inserts ports and junctions as real stations, so both
    endpoints of a laid-out edge always resolve; a dangling endpoint means a
    malformed graph, not a routable topology.
    """


def format_unresolved_endpoint(edge: Edge, missing: list[str]) -> str:
    """Render an edge and its unresolved endpoint ids as an error message."""
    return (
        f"Edge {edge.source} -> {edge.target} (line '{edge.line_id}') "
        f"references unresolved station(s): {', '.join(missing)}"
    )


class UnresolvedPortSectionError(NfMetroError, ValueError):
    """Raised when a port's ``section_id`` is absent from the graph's sections.

    Every port carries a required ``section_id`` naming the section it bounds,
    and that section is registered before layout, so a laid-out port always
    resolves to its section; a missing one means a malformed graph, not a
    routable topology.
    """


def format_unresolved_port_section(port: Port) -> str:
    """Render a port and its unresolved section id as an error message."""
    return f"Port {port.id} references unresolved section '{port.section_id}'"


@dataclass
class MetroGraph:
    """Complete metro map graph definition."""

    title: str = ""
    caption: str = ""
    style: str = "default"
    # Display mode (``light`` / ``dark``), orthogonal to the brand in ``style``.
    # Empty means unset: the brand's own default mode applies.
    mode: str = ""
    lines: dict[str, MetroLine] = field(default_factory=dict)
    stations: dict[str, Station] = field(default_factory=dict)
    edges: list[Edge] = field(default_factory=list)
    sections: dict[str, Section] = field(default_factory=dict)
    ports: dict[str, Port] = field(default_factory=dict)
    junctions: list[str] = field(default_factory=list)
    route_topology: RouteTopology | None = field(
        default=None, compare=False, repr=False
    )
    route_resolution: RouteResolutionTrace | None = field(
        default=None, compare=False, repr=False
    )
    _route_topology_query: RouteTopologyQuery | None = field(
        default=None, compare=False, repr=False
    )
    fan_plan_execution: FanPlanExecution | None = field(
        default=None, compare=False, repr=False
    )
    _lane_plan: LanePlan | None = field(default=None, compare=False, repr=False)
    _corridor_plan: CorridorPlan | None = field(default=None, compare=False, repr=False)
    _lanes_between: Mapping[str, frozenset[str]] = field(
        default_factory=dict, compare=False, repr=False
    )
    """Per section, the sections a decided corridor run passes under on its
    way over this one: the boxes that run's lane must fit beneath, above
    this section's header."""
    bypass_requests: tuple[BypassRequest, ...] = field(
        default=(), compare=False, repr=False
    )
    _bypass_request_state: BypassRequestState = field(
        default_factory=BypassRequestState, compare=False, repr=False
    )
    groups: list[StationGroup] = field(default_factory=list)
    texts: list[CanvasText] = field(default_factory=list)
    grid_overrides: dict[str, tuple[int, int, int, int]] = field(default_factory=dict)
    layout_provenance: LayoutProvenance = field(
        default_factory=LayoutProvenance, repr=False
    )
    # Registry options a ``%%metro`` directive set, so a theme's layout options
    # fill only the ones the map left unset.
    directive_options: set[str] = field(default_factory=set, repr=False)
    # The resolved theme stack layout and render use (the caller's
    # ``--theme``, else the map's style), once bound.
    resolved_theme: ResolvedTheme | None = field(
        default=None, repr=False, compare=False
    )
    # The metrics compute_layout reserved against. Later measurements of the
    # laid-out geometry bind these, whatever theme the graph is drawn in.
    layout_metrics: LayoutMetrics | None = field(
        default=None, repr=False, compare=False
    )
    # Multi-section grid cells: a ``%%metro grid:`` directive may name several
    # comma-separated sections that share one cell.  Keyed by (col, row); each
    # value is the listed-order member ids, which pack side-by-side along the
    # cell's flow axis.  Single-section cells are not recorded here.
    cell_packs: dict[tuple[int, int], list[str]] = field(default_factory=dict)
    line_order: str = "definition"  # "definition" or "span"
    diamond_style: str = "straight"  # "straight" or "symmetric"
    row_align: str = "content"  # "content" (hug) or "top" (flush row tops)
    compact_offsets: bool = False
    center_ports: bool = False
    # None = auto; compute_layout resolves spacing and section gaps.
    x_spacing: float | None = None
    y_spacing: float | None = None
    section_x_gap: float | None = None
    section_y_gap: float | None = None
    section_x_padding: float | None = None
    section_y_padding: float | None = None
    # None = the engine's default; layout passes read these through
    # nf_metro.layout.pass_metrics.
    label_offset: float | None = None
    diagonal_run: float | None = None
    curve_radius_ratio: float | None = None
    # Perpendicular offset step between parallel lines in bundles (px).
    # None = use the built-in default (4 px). Set to 0 to collapse all
    # lines to a single shared track with no lateral separation.
    track_gap: float | None = None
    # None/False = auto/off; the renderer resolves these.
    width: int | None = None
    height: int | None = None
    animate: bool = False
    directional: bool = False
    strict: bool = False
    # When True, a layout/render guard failure is downgraded to a UserWarning
    # and the render proceeds best-effort on whatever geometry exists, instead
    # of aborting with no output. Takes precedence over strict.
    permissive: bool = False
    embed_manifest: bool = True
    # Lowest y the canvas-top title and standalone logo reach (0 when render
    # draws neither). Set by prepare_graph from --bare, the output format,
    # %%metro legend: and the logo before compute_layout runs, so the band
    # lift in layout/title_band.py reserves exactly what render draws.
    # None for a graph that skipped prepare_graph: read it through
    # layout.title_band.title_band_bottom, which then assumes a default SVG.
    title_band_bottom: float | None = None
    # How far layout moved the finished map down to clear that band: the map's
    # own canvas top sits at this y.  Routing and render measure every
    # canvas-top clearance from it, so the banded map is its unbanded layout
    # translated, routes included.
    title_band_lift: float = 0.0
    # When set, every real station with no explicit %%metro process: directive
    # gets its own id as a default process pattern, so a map whose station ids
    # already name their processes lights up live with no per-station mapping.
    auto_process: bool = False
    # Common fully-qualified-name prefix shared by a pipeline's processes (e.g.
    # "NFCORE_RNASEQ:RNASEQ"). When set, each explicit %%metro process: value is
    # the tail under this scope, combined as "<scope>:<tail>" and matched
    # literally, so a pasted process path needs no regex and no repeated prefix.
    process_scope: str = ""
    # Max station-columns a section row may reach before the auto-layout wraps
    # it onto the next row. None falls back to 15; raise it to keep a long
    # horizontal trunk of sections on a single row. Overridden by the
    # --fold-threshold CLI flag.
    fold_threshold: int | None = None
    # Vertical relationship between lines sharing a station (see LineSpread).
    # ``line_spread`` is the graph-wide default; ``line_spread_overrides`` maps
    # a section id to a mode that wins over the default for that section.
    # Query via ``section_line_spread`` / ``is_rail_section`` / ``station_is_rail``.
    line_spread: LineSpread = LineSpread.BUNDLE
    line_spread_overrides: dict[str, LineSpread] = field(default_factory=dict)
    # Cross-track interchanges (see :class:`Interchange`), authored via
    # ``%%metro interchange:`` or inferred by auto-layout; expanded into
    # co-column sub-stations in ``resolve._expand_interchanges``.
    interchanges: list["Interchange"] = field(default_factory=list)
    legend_placement: Placement = Placement("bottom")
    legend_min_height: float = 0.0
    # Opt-in diagonal station labels. None means "use the theme
    # default" (0 = horizontal); a directive value overrides the theme.
    label_angle: float | None = None
    # Maps a hidden bypass-V station id to the glyph-ink bbox of the label of
    # the station it bypasses, in rendered (offset-applied) coordinates.
    # Populated by ``compute_layout`` once the layout settles; the router reads
    # it to seat the V's flat-run corners clear of that label.  Empty until a
    # bypass V's diagonal would otherwise rake the bypassed station's name.
    bypass_label_obstacles: dict[str, tuple[float, float, float, float]] = field(
        default_factory=dict
    )
    # %%metro legend_combo entries: (line_ids, label) pairs.
    legend_combos: list[tuple[tuple[str, ...], str]] = field(default_factory=list)
    # Shape-checked %%metro legend_combo payloads as (line_ids, label) pairs,
    # resolved into ``legend_combos`` after parse so a combo may precede the
    # ``line:`` directives it names.
    _pending_legend_combos: list[tuple[list[str], str]] = field(
        default_factory=list, repr=False
    )
    logo_path: str = ""
    logo_path_light: str = ""
    logo_path_dark: str = ""
    LOGO_PATH_FIELDS: ClassVar[tuple[str, ...]] = (
        "logo_path",
        "logo_path_light",
        "logo_path_dark",
    )
    source_dir: str = ""
    # Hand edits from a %%metro edits: line, applied over the finished render
    # plan unless the caller passes its own (nf_metro.edits).
    hand_edits: tuple[Edit, ...] = ()
    # Output paths from %%metro output:, exactly as written, each paired with
    # the per-output render overrides declared after its `|` (empty for a bare
    # path). Consumed only by the CLI's job planning, which resolves each path
    # against the .mmd's own directory and folds the overrides over the run's
    # global options; layout and render never read this.
    declared_outputs: list[tuple[str, dict[str, object]]] = field(default_factory=list)
    logo_scale: float = 1.0  # multiplies the logo size, in the legend or standalone
    legend_logo_gap: float | None = None  # px gap between logo and legend entries
    legend_logo: str = "left"  # side of the entries the bundled logo sits on
    legend_layout: str = "vertical"  # entries stacked, or "horizontal" in rows
    # Where entries sit in the room the box leaves: left, right, center,
    # between or evenly; None is left, or centred by a top or bottom logo.
    legend_align: str | None = None
    legend_width: float | None = None  # legend box size in px; None fits the entries
    legend_height: float | None = None
    logo_position: Placement = Placement("legend")
    # Multiplies every text size for the render (station labels, title,
    # section labels, legend, terminus/icon captions) and the label-width
    # metrics that drive layout spacing, so render and layout scale together.
    font_scale: float = 1.0
    # Multiplies the drawn ink for the render (track width, station pill radius
    # and stroke) and the bundle spacing, marker footprints, and rail pitch that
    # reserve room for it, so render and layout scale together.  Label text and
    # its halo scale with font_scale instead.
    stroke_scale: float = 1.0
    # Marker-key captions from %%metro marker_legend:. When
    # non-empty, the legend renders a marker key below the line key.
    marker_legend: list[MarkerLegendEntry] = field(default_factory=list)
    # Section dependency graph (populated by auto_layout)
    section_dag: SectionDAG | None = None
    # Perpendicular entry port IDs reached by a cross-column lead-in; read by
    # the render-curve invariant (see ``PHASE_FIELD_REGISTRY``).
    _cross_column_perp_bridge_ports: set[str] = field(default_factory=set, repr=False)
    # Auto-laid sections whose grid cell a caller- or directive-supplied fold
    # threshold shifted versus the unbounded layout. A non-empty set lets the
    # render chokepoint reframe a fold-induced routing abort.
    _fold_compressed_sections: set[str] = field(default_factory=set, repr=False)
    # Pending terminus designations: station_id ->
    # list of (label, icon_type, name, banner)
    _pending_terminus: dict[str, list[tuple[str, str, str, bool]]] = field(
        default_factory=dict
    )
    # Pending off-track marks: station_ids to lift above section top track
    _pending_off_track: list[str] = field(default_factory=list)
    # Pending per-station marker styles: station_id -> MarkerStyle, applied
    # after parse so directives may precede or follow the node definition.
    _pending_markers: dict[str, MarkerStyle] = field(default_factory=dict)
    # Pending %%metro process: marks buffered during parse as
    # (station_id, regex) pairs, validated and folded into process_mapping
    # after parse so directives may precede or follow the node definition.
    _pending_process: list[tuple[str, str]] = field(default_factory=list)
    # station_id -> list of regexes matching the Nextflow process names that
    # station represents. Pure metadata: never read by layout or render, used
    # only by the live-progress server and the check-mapping linter.
    process_mapping: dict[str, list[str]] = field(default_factory=dict)
    # Lazy caches keyed off the edge list; invalidated on edge mutation.
    _station_lines_cache: dict[str, list[str]] | None = field(default=None, repr=False)
    _edges_from_cache: dict[str, list[Edge]] | None = field(default=None, repr=False)
    _edges_to_cache: dict[str, list[Edge]] | None = field(default=None, repr=False)
    # Lazy set view of `junctions`, invalidated on junction mutation.
    _junction_ids_cache: set[str] | None = field(default=None, repr=False)
    # Grid alignment metadata (populated by Stage 1.2 _align_row_y_grids)
    _row_y_grid_info: dict[int, RowGridInfo] = field(default_factory=dict, repr=False)
    # Cross-phase channel: station IDs placed at half-pitch offsets
    # relative to the row grid by Stage 6.3
    # (``_apply_half_grid_2branch_symfan``) for 2-branch symfan sections.
    # Stage 6.4 (``_snap_all_y_to_grid``) reads this set and skips those
    # stations so they keep their intentional half-grid Y.
    half_grid_station_ids: set[str] = field(default_factory=set, repr=False)
    # Cross-phase channel: station IDs recorded as riding a half-pitch spine
    # once the whole layout has settled, by
    # ``_register_half_grid_reconvergence_branches``.  Kept apart from
    # ``half_grid_station_ids`` because it is written after every reader of that
    # channel has run: a placement classifier reading it would answer one way
    # while a stage was placing content and the opposite way afterwards.  The
    # grid-alignment invariants union the two.
    post_layout_half_grid_station_ids: set[str] = field(default_factory=set, repr=False)
    # Cross-phase channel: on-track non-branch station IDs (the source/trunk
    # stations) of a 2-branch symfan section, recorded by Stage 6.3
    # (``_apply_half_grid_2branch_symfan``).  They sit on the section's local
    # symfan frame (the branch midpoint / inter-section port lane), so Stage 6.4
    # (``_snap_all_y_to_grid``) skips them rather than dragging them onto the row
    # group's grid origin, which a rowspan neighbour can leave fractional.
    symfan_trunk_station_ids: set[str] = field(default_factory=set, repr=False)
    # Cross-phase channel: flow-side exit port IDs Stage 3.1
    # (``_position_ports_on_boundary``) placed on their downstream bundle Y.
    # Stage 6.4's grid snap reads it: rounding such an exit onto its own
    # section's grid breaks the level run into its consumer by up to half a
    # pitch, which is too short for a full-radius S.
    downstream_anchored_exit_ids: set[str] = field(default_factory=set, repr=False)
    # Sections whose content Stage 4.8a dropped to reserve a side-entered
    # vertical consumer's entry clearance.  Their box top stayed put while the
    # content moved, so Stage 6.15 refits their tops.
    _carrier_clearance_shifted: set[str] = field(default_factory=set, repr=False)
    # Stage 4.8 close: each symmetric-fork branch file -> True when it sits on
    # the fan side of its fork centre; Stage 5.2 and the reanchor read it.
    _fork_file_below: dict[str, bool] = field(default_factory=dict, repr=False)
    # Stage 3.2, in full each pass: each vertical-flow side entry port levelled
    # with a same-row feeder -> that feeder (a port or junction id), and each
    # side entry whose consumer mirrors its feeder across the seam -> the
    # feeder's exit port.  Every later stage close derives the levelled ports
    # from their feeders and checks the mirrors.
    _side_entry_sources: dict[str, str] = field(default_factory=dict, repr=False)
    _side_entry_mirrors: dict[str, str] = field(default_factory=dict, repr=False)
    # Stage 6.12 window plan: each horizontal-flow diagonal's
    # (source, target, line) -> its window's start and end as offsets from the
    # source's x, which routing emits as recorded; ``None`` until the plan runs.
    _diagonal_windows: dict[tuple[str, str, str], tuple[float, float]] | None = field(
        default=None, repr=False
    )
    # Stage 6.12 window plan: each co-row diagonal group member's
    # (source, target, line) -> its group and window, which routing's own groups
    # must match under validate; ``None`` until the plan runs.
    _co_row_groups: dict[tuple[str, str, str], CoRowWindowRecord] | None = field(
        default=None, repr=False
    )
    # Stage 6.12 window plan: each horizontal-flow station label's x offset from
    # its station, decided with the station's x; the render places the label
    # there.
    label_offsets: dict[str, float] = field(default_factory=dict, repr=False)
    # Stage 6.12 window plan: each station label's box ``(x0, y0, x1, y1)`` as
    # one label pass at the decided lanes places it, relative to its station;
    # the Stage 6.13 and 6.15a content owners keep it inside its box.  Empty
    # until the plan runs in the current layout pass.
    label_extents: dict[str, tuple[float, float, float, float]] = field(
        default_factory=dict, repr=False
    )
    # The Stage 4.8 seat's hand-off to Stage 6.4, port ids only: "hold" is the
    # divergence-restore group's ports (the only LR/RL ports Stage 6.4 may
    # write) and "refs" maps each seated snap group (its sorted section ids) to
    # the port whose Y carries the group's grid origin.
    _row_seat_refs: dict[str, Any] = field(default_factory=dict, repr=False)
    # Precondition flag for the off-track reanchor: set True right after the
    # Stage 6.4 grid snap so on-track consumer Ys are final.  The reanchor
    # (``_reanchor_off_track_to_consumer``) refuses to run while False,
    # making its dependence on snapped consumers explicit rather than
    # implicit in call position.
    _consumers_grid_snapped: bool = field(default=False, repr=False)
    # Structural height-below-bbox-top per section, captured before the
    # opportunistic Pass C content-compaction phases run.  The inter-row
    # cascade (``_tighten_lower_rows_after_shrink``) stacks lower rows from
    # this structural extent so row offsets resolve from the anchors-first
    # prediction rather than the post-compaction settled extent.  Empty
    # until the snapshot at the start of ``_place_pass_c_content``.
    _struct_height_below_top: dict[str, float] = field(default_factory=dict, repr=False)
    # Frozen station Ys / section bbox tops captured before a content-balancing
    # phase, read for its slack and arrangement decisions; see
    # _snapshot_placement_refs.
    _placement_ref_y: dict[str, float] = field(default_factory=dict, repr=False)
    _placement_ref_bbox_top: dict[str, float] = field(default_factory=dict, repr=False)
    # Per-phase coordinate-snapshot enable flag.  Set once in
    # compute_layout from the NF_METRO_PHASE_SNAPSHOTS env var; read by the
    # _snap hook after each phase.  Off by default (pure observation).
    _phase_snapshots_enabled: bool = field(default=False, repr=False)
    # Set while compute_layout runs the pre-bypass passes so the final-geometry
    # guards (breeze-through and the closing "after final" checkpoint) defer:
    # the geometric bypass pass may re-lay the graph, so those guards must only
    # assert the settled geometry the renderer draws, not a transient state.
    _defer_final_guards: bool = field(default=False, repr=False)
    # Set by the "after final" checkpoint when it is reached but deferred, so
    # compute_layout runs it once on the settled post-bypass geometry.  Stays
    # false for layout paths (rail, flat) that never reach that checkpoint, so
    # the deferred run mirrors exactly which graphs the pipeline validates.
    _after_final_deferred: bool = field(default=False, repr=False)
    # Per-section rail-Y map (section_id -> {line_id: rail_y}), set by the
    # rail-mode layout so the dedicated router can resolve a port's per-line
    # rail Y.  Empty when rail mode is off.
    _rail_y: dict[str, dict[str, float]] = field(default_factory=dict, repr=False)
    # Each per-section rail panel as its rail owner laid it, relative to its
    # box; the rail-interior guard holds every later stage to it.
    _rail_lay: dict[str, RailLay] = field(default_factory=dict, repr=False)
    # Content pitch from compute_min_y_spacing, before the spread loop widens
    # y_spacing for diagonal labels.  A single-trunk section's off-track lift
    # step uses this base pitch so a widened pitch doesn't strand the icon far
    # above the trunk.  None until compute_layout records it.
    _base_y_spacing: float | None = field(default=None, repr=False)
    # Resolved column pitch (the x_spacing the engine actually laid out with,
    # after auto-resolution).  A vertical-flow (TB/BT) section stacks its lines
    # along X, so its off-track band is offset by this cross-axis pitch just as
    # a horizontal section's is offset by y_spacing.  None until compute_layout
    # records it.
    _resolved_x_spacing: float | None = field(default=None, repr=False)
    # Settled row pitch: the y_spacing the engine finished its spacing search
    # on, which is the base content pitch plus whatever the search added for
    # label crowding.  Distinct from ``_base_y_spacing``, which is the pitch
    # before that search.  None until compute_layout records it.
    _resolved_y_spacing: float | None = field(default=None, repr=False)
    # Ordered ids of the layout stages that have completed in the current
    # positioning pass (appended by the engine's per-stage ``_snap`` hook,
    # reset at the start of each pass).  Backs the inter-phase write-before-read
    # checks in ``layout/phase_state.py``: a reader can assert its writer stage
    # is already in this list before trusting a declared ``graph._*`` field.
    _stages_completed: list[str] = field(default_factory=list, repr=False)
    # True while a positioning pass runs under ``validate=True``.  The
    # phase-state accessors self-gate on it so the write-before-read checks
    # add nothing on the production (``validate=False``) path and stay reachable
    # from readers that don't carry the ``validate`` flag in their signature.
    _validate_active: bool = field(default=False, repr=False)

    # Final route guards await settled-plan validation while true. The engine's
    # render-plan upcall consumes and clears the flag.
    _final_route_guards_deferred: bool = field(default=False, repr=False)

    def _invalidate_edge_caches(self) -> None:
        """Reset caches that depend on the edge list."""
        self._station_lines_cache = None
        self._edges_from_cache = None
        self._edges_to_cache = None

    def add_line(self, line: MetroLine) -> None:
        known = self.lines.get(line.id)
        line.palette_index = known.palette_index if known else len(self.lines)
        self.lines[line.id] = line
        pins = tuple(
            c
            for peer in self.lines.values()
            if peer.color is not None
            for c in (peer.color, peer.dark_color)
            if c is not None
        )
        for peer in self.lines.values():
            peer.map_pins = pins

    def default_inactive_line_ids(self) -> frozenset[str]:
        """Line IDs the map declares inactive via the ``line:`` directive.

        The render-time default when no ``--inactive-lines`` / ``inactive_line_ids``
        override is supplied; an override replaces this set outright.
        """
        return frozenset(
            line_id for line_id, line in self.lines.items() if line.default_inactive
        )

    def resolve_inactive_line_ids(
        self, override: frozenset[str] | None
    ) -> frozenset[str]:
        """Inactive-line set for a render: *override* if given, else the default.

        ``None`` falls back to :meth:`default_inactive_line_ids`. A supplied set
        replaces that default outright and is validated against the known lines,
        raising :class:`~nf_metro.errors.UnknownInactiveLineError` on any ID the
        map does not declare.
        """
        if override is None:
            return self.default_inactive_line_ids()
        bad = override - self.lines.keys()
        if bad:
            raise UnknownInactiveLineError(
                f"unknown line ID(s) {sorted(bad)}; "
                f"known lines are {sorted(self.lines)}"
            )
        return override

    def add_station(self, station: Station) -> None:
        self.stations[station.id] = station

    def register_station(self, station: Station) -> None:
        """Add a station and register it with its section if applicable."""
        self.add_station(station)
        if station.section_id and station.section_id in self.sections:
            self.sections[station.section_id].station_ids.append(station.id)

    def add_edge(self, edge: Edge) -> None:
        self.edges.append(edge)
        self._invalidate_edge_caches()

    def replace_edges(self, new_edges: list[Edge]) -> None:
        """Replace the entire edge list and invalidate dependent caches."""
        self.edges = new_edges
        self._invalidate_edge_caches()

    def add_junction(self, junction_id: str) -> None:
        """Append a junction ID and invalidate the junction-set cache."""
        self.junctions.append(junction_id)
        self._junction_ids_cache = None

    @property
    def junction_ids(self) -> set[str]:
        """Set view of ``self.junctions`` for O(1) membership checks."""
        if self._junction_ids_cache is None:
            self._junction_ids_cache = set(self.junctions)
        return self._junction_ids_cache

    def add_section(self, section: Section) -> None:
        self.sections[section.id] = section

    def add_port(self, port: Port) -> None:
        self.ports[port.id] = port
        # Also add as a station so it participates in layout
        self.stations[port.id] = Station(
            id=port.id,
            label="",
            section_id=port.section_id,
            is_port=True,
        )
        # Register with the section
        section = self.sections.get(port.section_id)
        if section:
            section.station_ids.append(port.id)
            if port.is_entry:
                section.entry_ports.append(port.id)
            else:
                section.exit_ports.append(port.id)

    def station_lines(self, station_id: str) -> list[str]:
        """Return sorted line IDs that pass through a station.

        Uses a lazily-built cache that indexes all edges by their
        source and target stations.  The cache is invalidated
        whenever edges are added or replaced.
        """
        if self._station_lines_cache is None:
            from collections import defaultdict

            idx: dict[str, set[str]] = defaultdict(set)
            for e in self.edges:
                idx[e.source].add(e.line_id)
                idx[e.target].add(e.line_id)
            self._station_lines_cache = {sid: sorted(lids) for sid, lids in idx.items()}
        return self._station_lines_cache.get(station_id, [])

    def station_lines_ordered(self, station_id: str) -> list[str]:
        """Line IDs on a station in line-definition priority order.

        ``station_lines`` returns them alphabetically; rail-mode rendering and
        routing need definition order so a multi-line station's knobs and slots
        line up with the legend and the parallel rails.
        """
        lines = set(self.station_lines(station_id))
        return [lid for lid in self.lines if lid in lines]

    def line_reach(self, line_id: str, starts: Iterable[str]) -> set[str]:
        """Stations *line_id* reaches from *starts* along its edges, *starts* too."""
        reach = set(starts)
        stack = list(reach)
        while stack:
            for edge in self.edges_from(stack.pop()):
                if edge.line_id == line_id and edge.target not in reach:
                    reach.add(edge.target)
                    stack.append(edge.target)
        return reach

    def edges_from(self, station_id: str) -> list[Edge]:
        """Return edges whose ``source`` is *station_id* (lazy adjacency cache)."""
        if self._edges_from_cache is None:
            idx: dict[str, list[Edge]] = {}
            for e in self.edges:
                idx.setdefault(e.source, []).append(e)
            self._edges_from_cache = idx
        return self._edges_from_cache.get(station_id, [])

    def edges_to(self, station_id: str) -> list[Edge]:
        """Return edges whose ``target`` is *station_id* (lazy adjacency cache)."""
        if self._edges_to_cache is None:
            idx: dict[str, list[Edge]] = {}
            for e in self.edges:
                idx.setdefault(e.target, []).append(e)
            self._edges_to_cache = idx
        return self._edges_to_cache.get(station_id, [])

    def edge_endpoints(self, edge: Edge) -> tuple[Station, Station]:
        """Resolve an edge's ``source`` and ``target`` to their stations.

        Both endpoints of a laid-out edge always resolve, so the return type is
        non-optional. A dangling endpoint raises
        :class:`UnresolvedEndpointError` rather than yielding a ``None`` a
        caller would have to guard.
        """
        src = self.stations.get(edge.source)
        tgt = self.stations.get(edge.target)
        if src is None or tgt is None:
            missing = [
                sid
                for sid, st in ((edge.source, src), (edge.target, tgt))
                if st is None
            ]
            raise UnresolvedEndpointError(format_unresolved_endpoint(edge, missing))
        return src, tgt

    def _station_for_endpoint(self, edge: Edge, node_id: str) -> Station:
        st = self.stations.get(node_id)
        if st is None:
            raise UnresolvedEndpointError(format_unresolved_endpoint(edge, [node_id]))
        return st

    def station_for_edge_source(self, edge: Edge) -> Station:
        """Resolve an edge's ``source`` to its station (non-optional).

        The endpoint-resolution contract lets a caller reading only one end
        skip the ``None`` guard :meth:`edge_endpoints` embeds. A dangling
        source raises :class:`UnresolvedEndpointError`.
        """
        return self._station_for_endpoint(edge, edge.source)

    def station_for_edge_target(self, edge: Edge) -> Station:
        """Resolve an edge's ``target`` to its station (non-optional).

        The target counterpart of :meth:`station_for_edge_source`; raises
        :class:`UnresolvedEndpointError` on a dangling target.
        """
        return self._station_for_endpoint(edge, edge.target)

    def section_for_port(self, port: Port) -> Section:
        """Resolve a port's section (non-optional).

        A port's ``section_id`` is a required field naming a section registered
        before layout, so the lookup always resolves. A missing section raises
        :class:`UnresolvedPortSectionError` rather than yielding a ``None`` a
        caller would have to guard.
        """
        section = self.sections.get(port.section_id)
        if section is None:
            raise UnresolvedPortSectionError(format_unresolved_port_section(port))
        return section

    def is_hub(self, station_id: str) -> bool:
        """A station with both a predecessor and a successor edge.

        A pure source (no predecessor) or pure sink (no successor) has one
        free side to anchor a terminus icon or an ``off_track`` lift against;
        a hub has neither, so both marks are no-ops there.
        """
        return bool(self.edges_to(station_id)) and bool(self.edges_from(station_id))

    def is_fanout_junction(self, station_id: str) -> bool:
        """A junction that diverges to more than one downstream target."""
        if station_id not in self.junction_ids:
            return False
        return len({e.target for e in self.edges_from(station_id)}) > 1

    def is_packed_section(self, section_id: str) -> bool:
        """A section sharing a grid cell with a cell-mate (a multi-member pack)."""
        return any(
            section_id in members and len(members) > 1
            for members in self.cell_packs.values()
        )

    def line_stations(self, line_id: str) -> list[str]:
        """Return station IDs on a line, in edge order."""
        stations = []
        seen = set()
        for edge in self.edges:
            if edge.line_id == line_id:
                if edge.source not in seen:
                    stations.append(edge.source)
                    seen.add(edge.source)
                if edge.target not in seen:
                    stations.append(edge.target)
                    seen.add(edge.target)
        return stations

    def section_line_spread(self, section_id: str | None) -> LineSpread:
        """Resolved line-spread mode for a section (override beats the default)."""
        if section_id is not None and section_id in self.line_spread_overrides:
            return self.line_spread_overrides[section_id]
        return self.line_spread

    @property
    def has_rail_sections(self) -> bool:
        """True if any section is laid out in rail mode (global default or override)."""
        return self.line_spread is LineSpread.RAILS or any(
            mode is LineSpread.RAILS for mode in self.line_spread_overrides.values()
        )

    def is_rail_section(self, section_id: str | None) -> bool:
        """True if *section_id* resolves to rail mode."""
        return self.section_line_spread(section_id) is LineSpread.RAILS

    def station_is_rail(self, station_id: str) -> bool:
        """True if a station belongs to a rail-mode section."""
        st = self.stations.get(station_id)
        section_id = st.section_id if st is not None else None
        return self.is_rail_section(section_id)

    def section_for_station(self, station_id: str) -> str | None:
        """Return the section ID containing a station, or None."""
        station = self.stations.get(station_id)
        if station:
            return station.section_id
        return None

    @property
    def has_logo(self) -> bool:
        """True when any logo variant is configured."""
        return any(getattr(self, name) for name in self.LOGO_PATH_FIELDS)

    @property
    def real_sections(self) -> dict[str, Section]:
        """Sections that own a grid cell (excludes implicit holders).

        Hidden sections are included: they take part in layout even though
        they draw no box.
        """
        return {sid: sec for sid, sec in self.sections.items() if not sec.is_implicit}

    @property
    def fan_plans(self) -> tuple[FanPlan, ...]:
        """Plans and indexes published by the same immutable build."""
        execution = self.fan_plan_execution
        return execution.plans if execution is not None else ()

    @property
    def fan_plan_query(self) -> FanPlanQuery | None:
        """Read-only fan ownership index from the published build."""
        execution = self.fan_plan_execution
        return execution.query if execution is not None else None
