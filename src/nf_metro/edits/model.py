"""The edits document: a canonical changeset from the engine's layout to a user's.

An edits document records how a user moved a rendered map's geometry by hand,
as the net change per target: one entry per changed section, station, port,
bundle or route, holding the engine's value (``before``) and the user's
(``after``).  It is never a log of gestures; :func:`canonicalize` folds any
sequence of edits into that form.
"""
# ruff: noqa: ANN401

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from importlib.resources import files
from typing import Any, ClassVar, TypeAlias, cast

FORMAT = "nf-metro-edits"
VERSION = 1

# Coordinates closer than this (px) are the same position, so an edit whose
# ``after`` lands within it of ``before`` is no change at all.
NO_OP_TOLERANCE = 0.01

Point: TypeAlias = tuple[float, float]
Size: TypeAlias = tuple[float | None, float | None]


class EditsFormatError(ValueError):
    """An edits document or edit entry does not match the format."""


def points_close(a: Point, b: Point, tol: float = NO_OP_TOLERANCE) -> bool:
    """Return whether two points coincide within *tol* on each axis."""
    return abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol


def polylines_close(
    a: tuple[Point, ...], b: tuple[Point, ...], tol: float = NO_OP_TOLERANCE
) -> bool:
    """Return whether two polylines have the same vertices within *tol*."""
    return len(a) == len(b) and all(
        points_close(p, q, tol) for p, q in zip(a, b, strict=True)
    )


def round_coord(value: float) -> float:
    """Round a coordinate to the precision edits files store."""
    return round(float(value), 2)


def point_json(point: Point) -> list[float]:
    return [round_coord(point[0]), round_coord(point[1])]


@dataclass(frozen=True)
class Box:
    """A section bounding box in SVG pixels."""

    x: float
    y: float
    w: float
    h: float

    @classmethod
    def of_section(cls, section: Any) -> Box:
        return cls(section.bbox_x, section.bbox_y, section.bbox_w, section.bbox_h)

    def close_to(self, other: Box, tol: float = NO_OP_TOLERANCE) -> bool:
        return all(
            abs(a - b) <= tol
            for a, b in zip(
                (self.x, self.y, self.w, self.h),
                (other.x, other.y, other.w, other.h),
                strict=True,
            )
        )

    def to_json(self) -> dict[str, float]:
        return {
            "x": round_coord(self.x),
            "y": round_coord(self.y),
            "w": round_coord(self.w),
            "h": round_coord(self.h),
        }


class _Targeted:
    """An edit names its op and its target through class-level keys."""

    OP: ClassVar[str]
    TARGET_KEY: ClassVar[str]

    @property
    def op(self) -> str:
        return self.OP

    @property
    def target(self) -> str:
        target: str = getattr(self, self.TARGET_KEY)
        return target


def _coordinate(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _point(value: Any) -> Point:
    if (
        not isinstance(value, (list, tuple))
        or len(value) != 2
        or not all(_coordinate(v) for v in value)
    ):
        raise EditsFormatError(f"expected an [x, y] point, got {value!r}")
    return (float(value[0]), float(value[1]))


def _polyline(value: Any) -> tuple[Point, ...]:
    if not isinstance(value, list) or len(value) < 2:
        raise EditsFormatError(f"expected a list of 2+ [x, y] points, got {value!r}")
    return tuple(_point(p) for p in value)


def _box(value: Any) -> Box:
    try:
        parts = [value[k] for k in ("x", "y", "w", "h")]
    except (KeyError, TypeError, IndexError):
        parts = []
    if len(parts) != 4 or not all(_coordinate(v) for v in parts):
        raise EditsFormatError(f"expected an {{x, y, w, h}} box, got {value!r}")
    return Box(*(float(v) for v in parts))


def _line_ids(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise EditsFormatError(f"expected a list of line ids, got {value!r}")
    if len(set(value)) != len(value):
        raise EditsFormatError(f"a lane order names a line twice: {value!r}")
    return tuple(value)


@dataclass(frozen=True)
class MoveSectionEdit(_Targeted):
    """Move one section, content and all, so its box's top-left lands here."""

    OP: ClassVar[str] = "move_section"
    TARGET_KEY: ClassVar[str] = "section"

    section: str
    before: Point
    after: Point

    value_json = staticmethod(point_json)
    parse_value = staticmethod(_point)

    def is_no_op(self) -> bool:
        return points_close(self.before, self.after)


@dataclass(frozen=True)
class SectionBboxEdit(_Targeted):
    """Resize one section's box, leaving its content where it is."""

    OP: ClassVar[str] = "section_bbox"
    TARGET_KEY: ClassVar[str] = "section"

    section: str
    before: Box
    after: Box

    @staticmethod
    def value_json(value: Box) -> Any:
        return value.to_json()

    @staticmethod
    def parse_value(value: Any) -> Box:
        return _box(value)

    def is_no_op(self) -> bool:
        return self.before.close_to(self.after)


@dataclass(frozen=True)
class MoveStationEdit(_Targeted):
    """Move one visible station (marker centre) to a new position."""

    OP: ClassVar[str] = "move_station"
    TARGET_KEY: ClassVar[str] = "station"

    station: str
    before: Point
    after: Point

    value_json = staticmethod(point_json)
    parse_value = staticmethod(_point)

    def is_no_op(self) -> bool:
        return points_close(self.before, self.after)


@dataclass(frozen=True)
class MovePortEdit(_Targeted):
    """Move one section port to a new position."""

    OP: ClassVar[str] = "move_port"
    TARGET_KEY: ClassVar[str] = "port"

    port: str
    before: Point
    after: Point

    value_json = staticmethod(point_json)
    parse_value = staticmethod(_point)

    def is_no_op(self) -> bool:
        return points_close(self.before, self.after)


@dataclass(frozen=True)
class MoveJunctionEdit(_Targeted):
    """Move one junction, the hidden node where lines merge or split."""

    OP: ClassVar[str] = "move_junction"
    TARGET_KEY: ClassVar[str] = "junction"

    junction: str
    before: Point
    after: Point

    value_json = staticmethod(point_json)
    parse_value = staticmethod(_point)

    def is_no_op(self) -> bool:
        return points_close(self.before, self.after)


@dataclass(frozen=True)
class MoveLegendEdit(_Targeted):
    """Move the legend so its box's top-left lands here."""

    OP: ClassVar[str] = "move_legend"
    TARGET_KEY: ClassVar[str] = "legend"

    legend: str
    before: Point
    after: Point

    value_json = staticmethod(point_json)
    parse_value = staticmethod(_point)

    def is_no_op(self) -> bool:
        return points_close(self.before, self.after)


@dataclass(frozen=True)
class MoveLogoEdit(_Targeted):
    """Move the standalone logo so its top-left lands here."""

    OP: ClassVar[str] = "move_logo"
    TARGET_KEY: ClassVar[str] = "logo"

    logo: str
    before: Point
    after: Point

    value_json = staticmethod(point_json)
    parse_value = staticmethod(_point)

    def is_no_op(self) -> bool:
        return points_close(self.before, self.after)


def _size(value: Any) -> Size:
    if (
        not isinstance(value, (list, tuple))
        or len(value) != 2
        or not all(v is None or (_coordinate(v) and v > 0) for v in value)
    ):
        raise EditsFormatError(
            f"expected a [width, height] of positive numbers or nulls, got {value!r}"
        )
    w, h = value
    return (None if w is None else float(w), None if h is None else float(h))


def size_json(size: Size) -> list[float | None]:
    return [None if v is None else round_coord(v) for v in size]


def sizes_close(a: Size, b: Size, tol: float = NO_OP_TOLERANCE) -> bool:
    """Whether every side *a* sets is *b*'s within *tol*."""
    return all(p is None or (q is not None and abs(p - q) <= tol) for p, q in zip(a, b))


@dataclass(frozen=True)
class LegendSizeEdit(_Targeted):
    """Resize the legend box, its entries flowing to fit; a null side fits them."""

    OP: ClassVar[str] = "legend_size"
    TARGET_KEY: ClassVar[str] = "legend"

    legend: str
    before: Size
    after: Size

    value_json = staticmethod(size_json)
    parse_value = staticmethod(_size)

    def is_no_op(self) -> bool:
        return sizes_close(self.after, self.before)


SCALE_TOLERANCE = 0.001


def round_scale(value: float) -> float:
    """Round a scale factor to the precision edits files store."""
    return round(float(value), 3)


def _scale(value: Any) -> float:
    if not _coordinate(value) or value <= 0:
        raise EditsFormatError(f"expected a positive scale, got {value!r}")
    return float(value)


@dataclass(frozen=True)
class LogoScaleEdit(_Targeted):
    """Resize the logo (its ``logo_scale``), in the legend or standalone."""

    OP: ClassVar[str] = "logo_scale"
    TARGET_KEY: ClassVar[str] = "logo"

    logo: str
    before: float
    after: float

    value_json = staticmethod(round_scale)
    parse_value = staticmethod(_scale)

    def is_no_op(self) -> bool:
        return abs(self.before - self.after) <= SCALE_TOLERANCE


LABEL_SIDES = ("above", "below")


def _label_side(value: Any) -> str:
    if value not in LABEL_SIDES:
        raise EditsFormatError(f"expected a label side (above or below), got {value!r}")
    return str(value)


@dataclass(frozen=True)
class LabelSideEdit(_Targeted):
    """Put one station's label above or below its marker."""

    OP: ClassVar[str] = "label_side"
    TARGET_KEY: ClassVar[str] = "station"

    station: str
    before: str
    after: str

    value_json = staticmethod(str)
    parse_value = staticmethod(_label_side)

    def is_no_op(self) -> bool:
        return self.before == self.after


@dataclass(frozen=True)
class BundleOrderEdit(_Targeted):
    """Reorder the lanes of one bundle (the routes sharing a source and target).

    ``before`` and ``after`` list the bundle's line ids across its direction of
    travel, from the travelling viewer's left to their right.
    """

    OP: ClassVar[str] = "bundle_order"
    TARGET_KEY: ClassVar[str] = "bundle"

    bundle: str
    before: tuple[str, ...]
    after: tuple[str, ...]

    @staticmethod
    def value_json(value: tuple[str, ...]) -> Any:
        return list(value)

    parse_value = staticmethod(_line_ids)

    def is_no_op(self) -> bool:
        return self.before == self.after


@dataclass(frozen=True)
class RouteShapeEdit(_Targeted):
    """Replace one route's drawn polyline, end points included."""

    OP: ClassVar[str] = "route_shape"
    TARGET_KEY: ClassVar[str] = "route"

    route: str
    before: tuple[Point, ...]
    after: tuple[Point, ...]

    @staticmethod
    def value_json(value: tuple[Point, ...]) -> Any:
        return [point_json(p) for p in value]

    parse_value = staticmethod(_polyline)

    def is_no_op(self) -> bool:
        return polylines_close(self.before, self.after)


def _canvas(value: Any) -> Box | bool:
    if isinstance(value, bool):
        return value
    return _box(value)


@dataclass(frozen=True)
class FitCanvasEdit(_Targeted):
    """The canvas: the window of the map the SVG shows.

    A box keeps that window, grown only to keep content in view, whatever
    later edits do; the title and logo sit at its top-left corner.  ``true``
    fits the window round the content afresh on every render.
    """

    OP: ClassVar[str] = "fit_canvas"
    TARGET_KEY: ClassVar[str] = "canvas"

    canvas: str
    before: Box | bool
    after: Box | bool

    @staticmethod
    def value_json(value: Box | bool) -> Any:
        return value if isinstance(value, bool) else value.to_json()

    parse_value = staticmethod(_canvas)

    def is_no_op(self) -> bool:
        if isinstance(self.after, bool):
            return self.after is False
        return isinstance(self.before, Box) and self.before.close_to(self.after)


Edit: TypeAlias = (
    MoveSectionEdit
    | SectionBboxEdit
    | MoveStationEdit
    | MovePortEdit
    | MoveJunctionEdit
    | MoveLegendEdit
    | LegendSizeEdit
    | MoveLogoEdit
    | LogoScaleEdit
    | LabelSideEdit
    | BundleOrderEdit
    | RouteShapeEdit
    | FitCanvasEdit
)

# Edits apply in this order: a section move carries its content before any of
# that content's own edits, and a route's explicit shape wins over the end
# point adjustment a move or a lane reorder makes to it.
EDIT_TYPES: dict[str, type[Edit]] = {
    cls.OP: cls
    for cls in (
        MoveSectionEdit,
        SectionBboxEdit,
        MoveStationEdit,
        MovePortEdit,
        MoveJunctionEdit,
        MoveLegendEdit,
        LegendSizeEdit,
        MoveLogoEdit,
        LogoScaleEdit,
        LabelSideEdit,
        BundleOrderEdit,
        RouteShapeEdit,
        FitCanvasEdit,
    )
}
OP_ORDER: tuple[str, ...] = tuple(EDIT_TYPES)
_NODE_EDITS = (MoveStationEdit, MovePortEdit, MoveJunctionEdit)


def canonicalize(
    edits: Iterable[Edit], still: Callable[[Edit], bool] | None = None
) -> tuple[Edit, ...]:
    """Fold *edits* into the net change per target.

    Later entries for a target supersede earlier ones while the earliest
    ``before`` is kept, entries that end where they began are dropped, and the
    result is sorted by op then target so equal changesets serialise equally.

    A node edit that ends where the engine drew the node is still a change
    when a moved section would otherwise carry the node away: it pins the
    node to that place.  *still* says which such edits to keep; without it,
    every one is kept while any section is moved.
    """
    merged: dict[tuple[str, str], Edit] = {}
    for edit in edits:
        key = (edit.OP, edit.target)
        prior = merged.get(key)
        if prior is not None:
            edit = cast(Edit, replace(cast(Any, edit), before=prior.before))
        merged[key] = edit
    if still is None:
        moved = any(
            isinstance(e, MoveSectionEdit) and not e.is_no_op() for e in merged.values()
        )

        def still(edit: Edit) -> bool:
            return moved and isinstance(edit, _NODE_EDITS)

    kept = [e for e in merged.values() if not e.is_no_op() or still(e)]
    return tuple(sorted(kept, key=lambda e: (OP_ORDER.index(e.OP), e.target)))


def edit_to_json(edit: Edit) -> dict[str, Any]:
    """Return the JSON form of one edit."""
    return {
        "op": edit.OP,
        edit.TARGET_KEY: edit.target,
        "before": edit.value_json(cast(Any, edit.before)),
        "after": edit.value_json(cast(Any, edit.after)),
    }


def _require(data: Mapping[str, Any], key: str) -> Any:
    try:
        return data[key]
    except KeyError:
        raise EditsFormatError(f"edit is missing {key!r}: {dict(data)!r}") from None


def edit_from_json(data: Mapping[str, Any]) -> Edit:
    """Parse one edit from its JSON form."""
    if not isinstance(data, Mapping):
        raise EditsFormatError(f"an edit must be an object, got {data!r}")
    op = _require(data, "op")
    cls = EDIT_TYPES.get(op)
    if cls is None:
        raise EditsFormatError(f"unknown edit op {op!r}")
    before: Any = cls.parse_value(_require(data, "before"))
    after: Any = cls.parse_value(_require(data, "after"))
    if cls is BundleOrderEdit and sorted(before) != sorted(after):
        raise EditsFormatError(
            f"bundle_order must reorder the same lines: {before!r} vs {after!r}"
        )
    edit: Edit = cast(Any, cls)(str(_require(data, cls.TARGET_KEY)), before, after)
    return edit


def check_version(version: object) -> None:
    """Raise :class:`EditsFormatError` unless *version* is the one this reads."""
    if version != VERSION:
        raise EditsFormatError(
            f"unsupported edits version {version!r}; "
            f"this nf-metro reads version {VERSION}"
        )


def edits_to_json_list(edits: Iterable[Edit]) -> list[dict[str, Any]]:
    """Return *edits* in canonical form as JSON edits."""
    return [edit_to_json(edit) for edit in canonicalize(edits)]


def source_sha256(source: str) -> str:
    """Return the digest an edits document uses to name its source."""
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class EditsDocument:
    """A complete, self-describing edits file."""

    source: str
    nf_metro_version: str
    edits: tuple[Edit, ...]
    render_options: Mapping[str, Any] = field(default_factory=dict)
    comment: str = ""
    baseline: Mapping[str, Any] = field(default_factory=dict)
    result: Mapping[str, Any] = field(default_factory=dict)
    # Images the playground previewed at paths the source names (a logo's
    # place in its repo), as data URIs; nf-metro itself reads the real files.
    files: Mapping[str, str] = field(default_factory=dict)

    @property
    def source_sha256(self) -> str:
        return source_sha256(self.source)

    def to_json(self) -> dict[str, Any]:
        return {
            "format": FORMAT,
            "version": VERSION,
            "nf_metro_version": self.nf_metro_version,
            "source_sha256": self.source_sha256,
            "source": self.source,
            "render_options": dict(self.render_options),
            "comment": self.comment,
            "baseline": dict(self.baseline),
            "edits": edits_to_json_list(self.edits),
            "result": dict(self.result),
            **({"files": dict(self.files)} if self.files else {}),
        }

    def dumps(self) -> str:
        return json.dumps(self.to_json(), indent=2) + "\n"

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> EditsDocument:
        if data.get("format") != FORMAT:
            raise EditsFormatError(
                f"not an nf-metro edits file (format {data.get('format')!r})"
            )
        check_version(data.get("version"))
        raw_edits = data.get("edits", [])
        if not isinstance(raw_edits, list):
            raise EditsFormatError("'edits' must be a list")
        for key, kind in (
            ("render_options", dict),
            ("baseline", dict),
            ("result", dict),
            ("files", dict),
            ("source", str),
            ("comment", str),
        ):
            if data.get(key) is not None and not isinstance(data[key], kind):
                raise EditsFormatError(f"{key!r} must be a {kind.__name__}")
        return cls(
            source=str(data.get("source", "")),
            nf_metro_version=str(data.get("nf_metro_version", "")),
            edits=edits_from_json_list(raw_edits),
            render_options=dict(data.get("render_options") or {}),
            comment=str(data.get("comment") or ""),
            baseline=dict(data.get("baseline") or {}),
            result=dict(data.get("result") or {}),
            files={str(k): str(v) for k, v in (data.get("files") or {}).items()},
        )

    @classmethod
    def loads(cls, text: str) -> EditsDocument:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise EditsFormatError(f"edits file is not valid JSON: {exc}") from None
        if not isinstance(data, dict):
            raise EditsFormatError("edits file must hold a JSON object")
        return cls.from_json(data)


def edits_from_json_list(raw: Iterable[Mapping[str, Any]]) -> tuple[Edit, ...]:
    """Parse and canonicalize a bare list of JSON edits."""
    return canonicalize(edit_from_json(e) for e in raw)


def edits_schema() -> dict[str, Any]:
    """Return the JSON Schema (draft 2020-12) for an edits document."""
    text = files(__package__).joinpath("schema.json").read_text(encoding="utf-8")
    schema: dict[str, Any] = json.loads(text)
    return schema
