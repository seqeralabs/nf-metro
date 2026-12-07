"""Tests for the corner geometry helpers.

These tests directly verify the invariants that are easy to accidentally
break when modifying routing logic:

1. Drawn radii are ``base + k * pitch`` per nested lane, before the clamp.
2. The outermost line at every nested corner gets the largest radius.
3. Bundle ordering is preserved through L-shapes (no crossings).
4. ``vertical=Direction.D`` and ``vertical=Direction.U`` are mirror-symmetric.
"""

from __future__ import annotations

import math

import pytest

from nf_metro.layout.constants import CURVE_RADIUS, OFFSET_STEP
from nf_metro.layout.routing.common import Direction
from nf_metro.layout.routing.corners import (
    bypass_stagger,
    corner_radii,
    l_shape_stagger,
    resolve_curve_radii,
    reversed_offset,
)

# Unit travel vectors for the four cardinal directions (screen coords, +y down).
RIGHT = (1.0, 0.0)
LEFT = (-1.0, 0.0)
DOWN = (0.0, 1.0)
UP = (0.0, -1.0)

# The eight axis-aligned 90-degree turns, as (turn_in, turn_out).
ALL_TURNS = [
    (RIGHT, DOWN),
    (RIGHT, UP),
    (LEFT, DOWN),
    (LEFT, UP),
    (DOWN, RIGHT),
    (DOWN, LEFT),
    (UP, RIGHT),
    (UP, LEFT),
]

# ---------------------------------------------------------------------------
# reversed_offset
# ---------------------------------------------------------------------------


class TestReversedOffset:
    def test_zero_becomes_max(self):
        assert reversed_offset(0.0, 6.0) == 6.0

    def test_max_becomes_zero(self):
        assert reversed_offset(6.0, 6.0) == 0.0

    def test_middle_stays(self):
        assert reversed_offset(3.0, 6.0) == 3.0

    def test_involutory(self):
        """Reversing twice gives back the original offset."""
        for off in [0.0, 1.5, 3.0, 4.5, 6.0]:
            assert reversed_offset(reversed_offset(off, 6.0), 6.0) == pytest.approx(off)

    def test_zero_bundle(self):
        """Single line: offset and max are both 0."""
        assert reversed_offset(0.0, 0.0) == 0.0


# ---------------------------------------------------------------------------
# l_shape_stagger
# ---------------------------------------------------------------------------


class TestLShapeStagger:
    """Lateral placement of each line in an L-shape's vertical channel."""

    def test_down_places_first_line_rightmost(self):
        assert [l_shape_stagger(i, 3, Direction.D) for i in range(3)] == [
            OFFSET_STEP,
            0.0,
            -OFFSET_STEP,
        ]

    def test_up_places_first_line_leftmost(self):
        assert [l_shape_stagger(i, 3, Direction.U) for i in range(3)] == [
            -OFFSET_STEP,
            0.0,
            OFFSET_STEP,
        ]

    def test_single_line_is_centred(self):
        assert l_shape_stagger(0, 1, Direction.D) == 0.0

    @pytest.mark.parametrize("vertical", [Direction.D, Direction.U])
    @pytest.mark.parametrize("n", [2, 3, 4])
    def test_symmetric_about_zero(self, n: int, vertical: Direction):
        deltas = [l_shape_stagger(i, n, vertical) for i in range(n)]
        assert sum(deltas) == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# bypass_stagger
# ---------------------------------------------------------------------------


class TestBypassStagger:
    """The U-shaped bypass's two channel offsets (deltas only)."""

    def test_single_line(self):
        """A single line sits on the channel centre in both gaps."""
        d1, d2 = bypass_stagger(0, 1, 0, 1, horizontal=Direction.R)
        assert d1 == 0.0
        assert d2 == 0.0

    @pytest.mark.parametrize("n", [1, 2, 3])
    def test_horizontal_r_matches_l_shape(self, n: int):
        """Going right, each gap's delta matches l_shape_stagger directly."""
        for i in range(n):
            d1, d2 = bypass_stagger(i, n, i, n, horizontal=Direction.R)
            assert d1 == pytest.approx(l_shape_stagger(i, n, Direction.D))
            assert d2 == pytest.approx(l_shape_stagger(i, n, Direction.U))

    @pytest.mark.parametrize("n", [2, 3])
    def test_left_going_mirrors_indices(self, n: int):
        """Going left reverses the index so the inside/outside sense mirrors."""
        for i in range(n):
            d1, d2 = bypass_stagger(i, n, i, n, horizontal=Direction.L)
            assert d1 == pytest.approx(l_shape_stagger(n - 1 - i, n, Direction.D))
            assert d2 == pytest.approx(l_shape_stagger(n - 1 - i, n, Direction.U))


# ---------------------------------------------------------------------------
# resolve_curve_radii
# ---------------------------------------------------------------------------


class TestResolveCurveRadii:
    """Tests for the shared radius resolution function."""

    def test_no_corners(self):
        """Two-point path has no corners."""
        assert resolve_curve_radii([(0, 0), (100, 0)], None) == []

    def test_single_corner_no_clamping(self):
        """Single corner with plenty of segment length uses desired radius."""
        pts = [(0, 0), (100, 0), (100, 100)]
        result = resolve_curve_radii(pts, [15.0])
        assert result == [15.0]

    def test_single_corner_clamped_by_segment(self):
        """Desired radius exceeding segment length is clamped."""
        pts = [(0, 0), (5, 0), (5, 100)]
        result = resolve_curve_radii(pts, [15.0])
        assert result == [5.0]

    def test_none_radii_uses_default(self):
        """None desired_radii falls back to default_radius."""
        pts = [(0, 0), (100, 0), (100, 100)]
        result = resolve_curve_radii(pts, None, default_radius=8.0)
        assert result == [8.0]

    def test_adjacent_corners_proportional_allocation(self):
        """Two corners sharing a short segment allocate proportionally."""
        # Shared segment is 20px, desired radii are 10 and 10
        # Each gets half = 10, which fits (equal split)
        pts = [(0, 0), (100, 0), (120, 0), (120, 100)]
        result = resolve_curve_radii(pts, [10.0, 10.0])
        assert result[0] == pytest.approx(10.0)
        assert result[1] == pytest.approx(10.0)

    def test_adjacent_corners_unequal_radii(self):
        """Unequal desired radii get proportional shares of shared segment."""
        # Shared segment = 20px, desired r1=5, r2=15
        # r1 gets 20 * 5/(5+15) = 5 -> min(5, 5) = 5
        # r2 gets 20 * 15/(5+15) = 15 -> min(15, 15) = 15
        pts = [(0, 0), (100, 0), (120, 0), (120, 100)]
        result = resolve_curve_radii(pts, [5.0, 15.0])
        assert result[0] == pytest.approx(5.0)
        assert result[1] == pytest.approx(15.0)

    def test_adjacent_corners_tight_segment(self):
        """Very short shared segment clamps both adjacent radii."""
        # Shared segment = 6px, desired r1=10, r2=10
        # r1 budget from shared = 6 * 10/20 = 3 -> clamped to 3
        # r2 budget from shared = 6 * 10/20 = 3 -> clamped to 3
        pts = [(0, 0), (100, 0), (106, 0), (106, 100)]
        result = resolve_curve_radii(pts, [10.0, 10.0])
        assert result[0] == pytest.approx(3.0)
        assert result[1] == pytest.approx(3.0)

    def test_concentric_radii_stay_distinct(self):
        """Bundle lines with different radii remain distinct after resolution."""
        pts = [(0, 0), (100, 0), (100, 100)]
        r1 = resolve_curve_radii(pts, [CURVE_RADIUS])
        r2 = resolve_curve_radii(pts, [CURVE_RADIUS + OFFSET_STEP])
        r3 = resolve_curve_radii(pts, [CURVE_RADIUS + 2 * OFFSET_STEP])
        assert r1[0] < r2[0] < r3[0]

    def test_four_corner_bypass(self):
        """Six-point bypass path resolves 4 corners."""
        pts = [(0, 0), (50, 0), (50, 200), (250, 200), (250, 0), (300, 0)]
        radii = [10.0, 12.0, 12.0, 10.0]
        result = resolve_curve_radii(pts, radii)
        assert len(result) == 4
        # All should be achievable given 50+ px segments
        for r_eff, r_des in zip(result, radii):
            assert r_eff == pytest.approx(r_des)


# ---------------------------------------------------------------------------
# corner_radii: the one rule deciding every drawn radius
# ---------------------------------------------------------------------------


def _arc_centre(
    turn_in: tuple[float, float],
    turn_out: tuple[float, float],
    corner: tuple[float, float],
    r: float,
) -> tuple[float, float]:
    """Centre of the rounded-corner arc.

    For a 90-degree corner the inscribed arc of radius *r* is tangent to both
    legs and its centre sits at ``corner + r * (turn_out - turn_in)``.  This is
    the independent ground truth against which concentric radii are checked:
    a bundle's arcs are concentric iff every line's centre coincides.
    """
    ux = turn_out[0] - turn_in[0]
    uy = turn_out[1] - turn_in[1]
    return (corner[0] + r * ux, corner[1] + r * uy)


def _l_bundle(
    turn_in: tuple[float, float], turn_out: tuple[float, float], lanes: int
) -> list[list[tuple[float, float]]]:
    """*lanes* right-angle corners at (100, 100) translated wholesale inward."""
    ux, uy = turn_out[0] - turn_in[0], turn_out[1] - turn_in[1]
    bundle = []
    for k in range(lanes):
        cx, cy = 100.0 + k * OFFSET_STEP * ux, 100.0 + k * OFFSET_STEP * uy
        bundle.append(
            [
                (cx - 60.0 * turn_in[0], cy - 60.0 * turn_in[1]),
                (cx, cy),
                (cx + 60.0 * turn_out[0], cy + 60.0 * turn_out[1]),
            ]
        )
    return bundle


class TestCornerRadii:
    @pytest.mark.parametrize("turn_in,turn_out", ALL_TURNS)
    def test_a_bundle_nests_concentrically_in_every_orientation(
        self, turn_in: tuple[float, float], turn_out: tuple[float, float]
    ) -> None:
        bundle = _l_bundle(turn_in, turn_out, 3)
        radii = corner_radii(bundle, ["a", "b", "c"], CURVE_RADIUS, OFFSET_STEP)

        assert [r[0] for r in radii] == [
            CURVE_RADIUS + 2 * OFFSET_STEP,
            CURVE_RADIUS + OFFSET_STEP,
            CURVE_RADIUS,
        ]
        centres = {
            tuple(round(c, 6) for c in _arc_centre(turn_in, turn_out, pts[1], r[0]))
            for pts, r in zip(bundle, radii, strict=True)
        }
        assert len(centres) == 1

    def test_lanes_spread_wider_than_the_pitch_stay_concentric(self) -> None:
        bundle = _l_bundle(RIGHT, DOWN, 2)
        far = [(x - 2 * OFFSET_STEP, y + 2 * OFFSET_STEP) for x, y in bundle[1]]
        radii = corner_radii([bundle[0], far], ["a", "b"], CURVE_RADIUS, OFFSET_STEP)

        assert radii == ((CURVE_RADIUS + 3 * OFFSET_STEP,), (CURVE_RADIUS,))
        assert _arc_centre(RIGHT, DOWN, bundle[0][1], radii[0][0]) == pytest.approx(
            _arc_centre(RIGHT, DOWN, far[1], radii[1][0])
        )

    def test_a_corner_turning_alone_and_a_straight_vertex_keep_the_base(self) -> None:
        polylines = [
            [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0)],
            [(0.0, 300.0), (50.0, 300.0), (100.0, 300.0)],
        ]
        assert corner_radii(polylines, ["a", "b"], CURVE_RADIUS, OFFSET_STEP) == (
            (CURVE_RADIUS,),
            (CURVE_RADIUS,),
        )

    def test_corners_turning_opposite_ways_do_not_nest(self) -> None:
        polylines = [
            [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0)],
            [(0.0, 4.0), (100.0, 4.0), (100.0, -100.0)],
        ]
        assert corner_radii(polylines, ["a", "b"], CURVE_RADIUS, OFFSET_STEP) == (
            (CURVE_RADIUS,),
            (CURVE_RADIUS,),
        )

    def test_one_lines_coincident_corners_draw_its_widest_radius(self) -> None:
        """A line turning at one vertex on two routes draws one stroke there,
        at the widest radius either route's corner asks for."""
        nested, inner = _l_bundle(RIGHT, DOWN, 2)
        fork = [nested[0], nested[1], (nested[1][0], nested[1][1] - 60.0)]
        radii = corner_radii(
            [nested, inner, fork], ["a", "b", "a"], CURVE_RADIUS, OFFSET_STEP
        )

        assert radii == (
            (CURVE_RADIUS + OFFSET_STEP,),
            (CURVE_RADIUS,),
            (CURVE_RADIUS + OFFSET_STEP,),
        )

    def test_one_lines_coincident_corners_share_the_tightest_clamp(self) -> None:
        roomy = [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0)]
        short = [(0.0, 0.0), (100.0, 0.0), (100.0, 6.0)]
        radii = corner_radii([roomy, short], ["a", "a"], CURVE_RADIUS, OFFSET_STEP)

        assert radii == ((6.0,), (6.0,))

    def test_diagonal_bends_nest_one_pitch_per_lane(self) -> None:
        outer = [(0.0, 0.0), (100.0, 0.0), (150.0, 50.0)]
        inner = [(x, y + OFFSET_STEP) for x, y in outer]
        radii = corner_radii([outer, inner], ["a", "b"], CURVE_RADIUS, OFFSET_STEP)

        assert radii == ((CURVE_RADIUS + OFFSET_STEP,), (CURVE_RADIUS,))

    def test_a_diagonal_bundle_turns_about_one_centre(self) -> None:
        half_tan = math.tan(math.pi / 8)
        lanes = [
            [(0.0, -o), (100.0 + o * half_tan, -o), (200.0 + o * half_tan, 100.0 - o)]
            for o in (0.0, OFFSET_STEP)
        ]
        radii = corner_radii(lanes, ["a", "b"], CURVE_RADIUS, OFFSET_STEP)

        assert radii[0][0] == CURVE_RADIUS
        assert radii[1][0] == pytest.approx(CURVE_RADIUS + OFFSET_STEP * half_tan)

    def test_a_fan_leaves_its_shared_leg_level(self) -> None:
        shallow = [(0.0, 0.0), (100.0, 0.0), (200.0, 100.0)]
        steep = [(0.0, 0.0), (103.0, 0.0), (163.0, 120.0)]
        radii = corner_radii([shallow, steep], ["a", "a"], CURVE_RADIUS, OFFSET_STEP)

        assert radii == ((CURVE_RADIUS,), (CURVE_RADIUS + 3.0,))

    def test_a_squeezed_bundle_gives_up_one_length(self) -> None:
        half_tan = math.tan(math.pi / 8)
        lanes = [
            [
                (0.0, -o),
                (100.0 + o * half_tan, -o),
                (112.0 + o * half_tan, 12.0 - o),
                (112.0 + o * half_tan, 100.0),
            ]
            for o in (0.0, OFFSET_STEP)
        ]
        radii = corner_radii(lanes, ["a", "b"], CURVE_RADIUS, OFFSET_STEP)

        assert radii[0][0] < CURVE_RADIUS
        assert radii[1][0] - radii[0][0] == pytest.approx(OFFSET_STEP * half_tan)

    def test_a_lone_diagonal_bend_keeps_the_base(self) -> None:
        bend = [(0.0, 0.0), (100.0, 0.0), (150.0, 50.0)]
        assert corner_radii([bend], ["a"], CURVE_RADIUS, OFFSET_STEP) == (
            (CURVE_RADIUS,),
        )

    def test_radii_are_clamped_to_their_legs(self) -> None:
        jog = [(0.0, 0.0), (100.0, 0.0), (100.0, 6.0), (200.0, 6.0)]
        outer, inner = _l_bundle(RIGHT, DOWN, 2)
        stub = [outer[0], outer[1], (outer[1][0], outer[1][1] + 5.0)]
        radii = corner_radii([jog, stub, inner], ["a", "b", "c"], 10.0, OFFSET_STEP)

        assert radii[0] == pytest.approx((3.0, 3.0))
        assert radii[1] == (5.0,)
        assert radii[2] == (10.0,)
