"""Single source of truth for layout/render options exposed in both planes.

Every tunable that can be set both by a ``%%metro`` directive and by a CLI
flag is declared once here as a :class:`LayoutOption`. The directive
dispatcher (:mod:`nf_metro.parser.directives`) and the CLI
(:mod:`nf_metro.cli`) each build their surface from this registry, so adding
an option - its name, type, constraints, and help - wires up the directive
handler and the CLI flag together rather than in two hand-kept places.

Each option targets a field on :class:`~nf_metro.parser.model.MetroGraph` of
the same name (or :attr:`LayoutOption.attr`): the directive writes that field
during parsing, an explicitly-set CLI flag overwrites it afterwards, and the
layout engine and renderer read it. Precedence is uniform: CLI flag (when set)
> ``%%metro`` directive > the theme's ``layout:`` block (for the options
:data:`nf_metro.themes.stack.THEMEABLE_LAYOUT_OPTIONS` lists) > built-in default.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, TypeGuard

# Returned by :func:`coerce` in place of a value when the payload is unusable.
INVALID = object()

#: The two display modes a theme renders in.
LIGHT = "light"
DARK = "dark"
MODES = (LIGHT, DARK)

OptionKind = Literal["float", "int", "bool", "choice", "str"]
NumberSign = Literal["any", "nonneg", "positive"]
LineOrder = Literal["definition", "span"]
LINE_ORDER_CHOICES: tuple[LineOrder, ...] = ("definition", "span")

#: Station-columns a section row may reach before the auto-layout folds it.
DEFAULT_FOLD_THRESHOLD: int = 15


def is_line_order(value: object) -> TypeGuard[LineOrder]:
    """Return whether *value* is a supported line-order policy."""
    return isinstance(value, str) and value in LINE_ORDER_CHOICES


def parse_xy(text: str) -> tuple[float, float] | None:
    """Parse a ``x,y`` pair into floats, or None if it is not a number pair."""
    if "," not in text:
        return None
    x_str, _, y_str = text.partition(",")
    try:
        return (float(x_str.strip()), float(y_str.strip()))
    except ValueError:
        return None


#: Where the legend can go: a corner or edge keyword, or ``none``.
LEGEND_POSITIONS = ("bl", "br", "tl", "tr", "bottom", "right", "none")
#: Where a standalone logo can go: in the legend, by the title, or a block
#: keyword shared with ``%%metro legend:``.
LOGO_POSITIONS = ("legend", "title", "tl", "tr", "bl", "br", "bottom", "right")
#: Where a render draws its logo: in the legend, in the canvas-top title
#: band, placed on the map, or nowhere.
LogoSite = Literal["legend", "title", "placed", "none"]


@dataclass(frozen=True)
class Placement:
    """A block position: a keyword refined by an anchor or offset, or ``at``."""

    position: str
    anchor: str = "content"
    offset: tuple[float, float] | None = None
    at: tuple[float, float] | None = None


def parse_placement(text: str, keywords: tuple[str, ...]) -> Placement | None:
    """Parse a block position, or None when it is malformed.

    ``<keyword>``, ``<keyword> | canvas``, ``<keyword> | <dx>,<dy>`` or
    ``<x>,<y>``, with *keywords* the keywords allowed.
    """
    head, _, qualifier = text.partition("|")
    head = head.strip().lower()
    qualifier = qualifier.strip().lower()
    at = parse_xy(head)
    if at is not None:
        return None if qualifier else Placement("free", at=at)
    if head not in keywords:
        return None
    if not qualifier:
        return Placement(head)
    if qualifier == "canvas":
        return Placement(head, anchor="canvas")
    offset = parse_xy(qualifier)
    return Placement(head, offset=offset) if offset is not None else None


def parse_logo_position(text: str) -> Placement | None:
    """Parse a ``%%metro logo_position:`` value, or None when it is malformed."""
    return parse_placement(text, LOGO_POSITIONS)


@dataclass(frozen=True)
class LayoutOption:
    """One tunable settable via ``%%metro`` and the equivalent CLI flag.

    ``kind`` selects parsing and the CLI type: ``float``/``int`` numbers
    (constrained by ``sign``), a ``bool`` flag, a ``choice`` from ``choices``,
    or a free ``str``.
    """

    name: str
    kind: OptionKind
    help: str
    attr: str = ""
    choices: tuple[str, ...] = ()
    sign: NumberSign = "any"
    max_val: float | None = None  # inclusive upper bound for numeric options
    parse_time: bool = False  # consumed during parsing, not after
    hidden: bool = False  # omit the generated CLI flag from --help
    # A ``str`` option's grammar: returns the value to store, or None for a
    # malformed one, which ``expected`` then describes.
    parse: Callable[[str], object] | None = None
    expected: str = ""

    @property
    def target_attr(self) -> str:
        """Graph attribute this option writes (defaults to ``name``)."""
        return self.attr or self.name

    @property
    def cli_flag(self) -> str:
        """Long CLI flag for this option (kebab-cased ``name``)."""
        return "--" + self.name.replace("_", "-")

    def json_schema(self) -> dict[str, Any]:
        """The JSON Schema of this option's value in a theme file."""
        schema: dict[str, Any] = {"description": self.help}
        if self.kind == "choice":
            schema["enum"] = list(self.choices)
        else:
            schema["type"] = _JSON_TYPES[self.kind]
        if self.sign == "nonneg":
            schema["minimum"] = 0
        elif self.sign == "positive":
            schema["exclusiveMinimum"] = 0
        if self.max_val is not None:
            schema["maximum"] = self.max_val
        return schema


_JSON_TYPES = {"bool": "boolean", "int": "integer", "float": "number", "str": "string"}


def coerce(opt: LayoutOption, raw: str) -> tuple[Any, str]:
    """Parse a directive payload for *opt*.

    Returns ``(value, "")`` on success or ``(INVALID, expected)`` on failure,
    where *expected* describes the valid input for a warning message.
    """
    text = raw.strip()
    if opt.kind == "bool":
        token = text.lower()
        if token in ("true", "yes", "1"):
            return True, ""
        if token in ("false", "no", "0", ""):
            return False, ""
        return INVALID, "a boolean (true/false)"
    if opt.kind == "choice":
        token = text.lower()
        if token in opt.choices:
            return token, ""
        return INVALID, " or ".join(repr(c) for c in opt.choices)
    if opt.kind in ("int", "float"):
        caster = int if opt.kind == "int" else float
        try:
            num = caster(text)
        except ValueError:
            return INVALID, "a number"
        expected = _number_violation(opt, num)
        return (INVALID, expected) if expected else (num, "")
    if opt.parse is not None:
        parsed = opt.parse(text)
        return (INVALID, opt.expected) if parsed is None else (parsed, "")
    return text, ""


def _number_violation(opt: LayoutOption, num: float) -> str:
    """Describe the range *num* falls outside for *opt*, or ``""`` if inside."""
    if not math.isfinite(num):
        return "a finite number"
    if opt.sign == "nonneg" and num < 0:
        return "a non-negative number"
    if opt.sign == "positive" and num <= 0:
        return "a positive number"
    if opt.max_val is not None and num > opt.max_val:
        return f"a number <= {opt.max_val}"
    return ""


def value_violation(opt: LayoutOption, value: object) -> str:
    """Describe the valid values *value* is not one of for *opt*, or ``""``.

    The typed counterpart of :func:`coerce`, for a value that arrives already
    parsed rather than as directive text.  ``bool`` is not a number here even
    though Python treats it as one, and an ``int`` option takes no float.
    """
    if opt.kind == "bool":
        return "" if isinstance(value, bool) else "a boolean"
    if opt.kind == "choice":
        valid = isinstance(value, str) and value in opt.choices
        return "" if valid else " or ".join(repr(c) for c in opt.choices)
    if opt.kind == "str":
        if not isinstance(value, str):
            return "a string"
        malformed = opt.parse is not None and opt.parse(value.strip()) is None
        return opt.expected if malformed else ""
    expected = "an integer" if opt.kind == "int" else "a number"
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return expected
    if opt.kind == "int" and isinstance(value, float):
        return expected
    return _number_violation(opt, float(value))


def validate_layout_options(opts: Mapping[str, object]) -> None:
    """Reject any registry option in *opts* whose value its entry forbids.

    ``None`` means unset and passes; a key the registry does not declare is
    left to whichever caller reads it.
    """
    for opt in LAYOUT_OPTIONS:
        value = opts.get(opt.name)
        if value is None:
            continue
        expected = value_violation(opt, value)
        if expected:
            raise ValueError(
                f"layout option {opt.name!r} must be {expected}, got {value!r}"
            )


# Declaration order is the order CLI flags appear in --help.
LAYOUT_OPTIONS: tuple[LayoutOption, ...] = (
    LayoutOption(
        name="x_spacing",
        kind="float",
        sign="positive",
        help="Horizontal spacing between layers.",
    ),
    LayoutOption(
        name="y_spacing",
        kind="float",
        sign="positive",
        help="Vertical spacing between tracks.",
    ),
    LayoutOption(
        name="section_x_gap",
        kind="float",
        sign="nonneg",
        help="Horizontal gap between sections.",
    ),
    LayoutOption(
        name="section_y_gap",
        kind="float",
        sign="nonneg",
        help="Vertical gap between sections.",
    ),
    LayoutOption(
        name="section_x_padding",
        kind="float",
        sign="nonneg",
        help="Space between a section's box and its stations along x.",
    ),
    LayoutOption(
        name="section_y_padding",
        kind="float",
        sign="nonneg",
        help="Space between a section's box and its stations along y.",
    ),
    LayoutOption(
        name="track_gap",
        kind="float",
        sign="nonneg",
        help="Gap in px between adjacent strokes in a bundle.",
        max_val=3.0,
    ),
    LayoutOption(
        name="fold_threshold",
        kind="int",
        sign="positive",
        parse_time=True,
        help="Max station-columns in a section row before it wraps.",
    ),
    LayoutOption(
        name="diamond_style",
        kind="choice",
        choices=("straight", "symmetric"),
        help="Fork-join (diamond) branch layout.",
    ),
    LayoutOption(
        name="line_order",
        kind="choice",
        choices=LINE_ORDER_CHOICES,
        help="Track assignment order for lines.",
    ),
    LayoutOption(
        name="row_align",
        kind="choice",
        choices=("content", "top"),
        help="Section bbox sizing within a grid row.",
    ),
    LayoutOption(
        name="center_ports",
        kind="bool",
        help="Centre inter-section ports on the shorter section.",
    ),
    LayoutOption(
        name="compact_offsets",
        kind="bool",
        help="Size each station for the lines passing through it.",
    ),
    LayoutOption(
        name="label_angle",
        kind="float",
        sign="any",
        help="Station label angle in degrees (0 = horizontal).",
    ),
    LayoutOption(
        name="label_offset",
        kind="float",
        sign="nonneg",
        help="Gap between a station marker and its label.",
    ),
    LayoutOption(
        name="diagonal_run",
        kind="float",
        sign="positive",
        help="Length of the 45-degree transition between two tracks.",
    ),
    LayoutOption(
        name="curve_radius_ratio",
        kind="float",
        sign="positive",
        help="Corner radius at the line centre, in multiples of the line width.",
    ),
    LayoutOption(
        name="font_scale",
        kind="float",
        sign="positive",
        help="Scale text sizes and label metrics.",
    ),
    LayoutOption(
        name="stroke_scale",
        kind="float",
        sign="positive",
        help="Scale stroke weight and station pill size.",
    ),
    LayoutOption(
        name="logo_scale",
        kind="float",
        sign="positive",
        help="Scale the logo, in the legend block or standalone.",
    ),
    LayoutOption(
        name="legend_min_height",
        kind="float",
        sign="nonneg",
        help="Minimum legend content height in px.",
    ),
    LayoutOption(
        name="legend_logo_gap",
        kind="float",
        sign="nonneg",
        help="Gap in px between the logo and the legend entries.",
    ),
    LayoutOption(
        name="legend_logo",
        kind="choice",
        choices=("left", "top", "right", "bottom"),
        help="Side of the legend entries the logo sits on.",
    ),
    LayoutOption(
        name="legend_layout",
        kind="choice",
        choices=("vertical", "horizontal"),
        help="Stack the legend entries, or lay them out in rows.",
    ),
    LayoutOption(
        name="legend_align",
        kind="choice",
        choices=("left", "right", "center", "between", "evenly"),
        help="Where the legend entries sit in the box: left, right, center, "
        "or with the spare room shared between them or evenly around them.",
    ),
    LayoutOption(
        name="legend_width",
        kind="float",
        sign="positive",
        help="Legend box width in px; the entries flow to fit it.",
    ),
    LayoutOption(
        name="legend_height",
        kind="float",
        sign="positive",
        help="Legend box height in px; the entries flow to fit it.",
    ),
    LayoutOption(
        name="logo_position",
        kind="str",
        parse=parse_logo_position,
        expected=(
            "legend, title, a legend keyword (tl/tr/bl/br/bottom/right) with an "
            "optional '| canvas' or '| dx,dy', or 'x,y'"
        ),
        help="Where the logo goes: in the legend, by the title, or its own "
        "position, as for --legend.",
    ),
    LayoutOption(
        name="width",
        kind="int",
        sign="positive",
        help="Output width in pixels.",
    ),
    LayoutOption(
        name="height",
        kind="int",
        sign="positive",
        help="Output height in pixels.",
    ),
    LayoutOption(
        name="animate",
        kind="bool",
        help="Animate markers travelling along the lines.",
    ),
    LayoutOption(
        name="directional",
        kind="bool",
        help="Draw chevrons showing each route's flow direction.",
    ),
    LayoutOption(
        name="strict",
        kind="bool",
        help="Fail on a layout-invariant violation.",
    ),
    LayoutOption(
        name="permissive",
        kind="bool",
        help="Downgrade guard failures to warnings and continue rendering.",
    ),
    LayoutOption(
        name="auto_process",
        kind="bool",
        parse_time=True,
        help="Default each station's process pattern to its own id.",
    ),
    LayoutOption(
        name="process_scope",
        kind="str",
        parse_time=True,
        help="Prefix shared by the pipeline's processes.",
    ),
    LayoutOption(
        name="manifest",
        attr="embed_manifest",
        kind="bool",
        hidden=True,
        help="Embed the data manifest in the SVG.",
    ),
    LayoutOption(
        name="caption",
        kind="str",
        help="Caption or attribution line, rendered bottom-left.",
    ),
)
