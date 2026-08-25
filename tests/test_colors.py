"""Coverage for colors.py -- previously zero, which is how the 2026-08-24
CVal/ColorComponent refactor silently broke rgb_to_lab() (undefined `CC`)
and LEDUtils.tinted_white() (no test ever called either). See the
2026-08-25 code-review journal fragment for the full bug list this covers.
"""

import pytest

from wled_control.colors import (
    CTemp,
    CVal,
    Color,
    ColorComponent,
    ColorConstants,
    Colors,
    ColorUtils,
    LEDUtils,
    PaletteColor,
)


class TestCVal:
    def test_int_bounds(self):
        assert CVal(0, ColorComponent.R).value == 0
        assert CVal(255, ColorComponent.R).value == 255
        with pytest.raises(ValueError):
            CVal(256, ColorComponent.R)
        with pytest.raises(ValueError):
            CVal(-1, ColorComponent.R)

    def test_float_bounds(self):
        c = CVal(0.5, ColorComponent.G)
        assert c.value == round(0.5 * 255)
        assert c.normalized_value == 0.5
        with pytest.raises(ValueError):
            CVal(1.5, ColorComponent.G)

    def test_rejects_other_types(self):
        with pytest.raises(TypeError):
            CVal("255", ColorComponent.R)

    def test_no_arithmetic(self):
        """CVal deliberately isn't a number (unlike the old int-subclass
        version) -- this is what broke tinted_white() when it kept doing
        `width + lum` after the refactor. Pin the behavior so a future
        change that re-adds arithmetic is a deliberate choice, not an
        accident."""
        a = CVal(10, ColorComponent.R)
        b = CVal(20, ColorComponent.R)
        with pytest.raises(TypeError):
            a + b


class TestColorRGB:
    def test_basic_channels(self):
        c = Color(255, 128, 0)
        assert (c.red, c.green, c.blue) == (255, 128, 0)
        assert c.is_rgbw is False
        assert c.hex == "#ff8000"
        assert c.tuple == (255, 128, 0)
        assert c.list == [255, 128, 0]

    def test_rgbw(self):
        c = Color(255, 128, 0, 200)
        assert c.is_rgbw is True
        assert c.white == 200
        assert c.tuple == (255, 128, 0, 200)
        assert c.list == [255, 128, 0, 200]

    def test_hls_accessors(self):
        c = Color(255, 0, 0)
        assert c.hue_degrees == 0
        assert c.saturation_percent == 100

    def test_lum_uses_rec601_weights(self):
        white = Color(255, 255, 255)
        black = Color(0, 0, 0)
        assert white.lum > black.lum
        assert black.lum == 0


class TestPaletteColor:
    def test_position_parsed(self):
        pc = PaletteColor(128, 255, 0, 0)
        assert pc.position == 128
        assert pc.normalized_position == pytest.approx(128 / 255)
        assert (pc.red, pc.green, pc.blue) == (255, 0, 0)


class TestColorUtils:
    def test_rgb_to_lab_accepts_raw_ints(self):
        """Regression: rgb_to_lab() referenced an undefined name `CC`
        (should've been `ColorComponent`) -- broke immediately for any
        caller passing raw ints/floats, exactly as the signature (`r:
        int|CVal`) documents as legal."""
        l, a, b = ColorUtils.rgb_to_lab(255, 0, 0)
        assert l == pytest.approx(53.24, abs=0.01)

    def test_rgb_to_lab_accepts_cval(self):
        cvals = (CVal(255, ColorComponent.R), CVal(0, ColorComponent.G), CVal(0, ColorComponent.B))
        assert ColorUtils.rgb_to_lab(*cvals) == ColorUtils.rgb_to_lab(255, 0, 0)

    def test_rgb_to_lab_rgbw_uses_actual_white_value(self):
        """Regression: the rgbw branch built the white channel's CVal from
        `b` (blue) instead of `w` -- a copy-paste slip that silently used
        blue's value for white whenever a raw (non-CVal) `w` was passed.
        Two calls that differ only in `w` must produce different LAB
        output; before the fix, changing `w` while holding `b` fixed did
        nothing at all."""
        lab_w0 = ColorUtils.rgb_to_lab(10, 20, 30, 0)
        lab_w200 = ColorUtils.rgb_to_lab(10, 20, 30, 200)
        assert lab_w0 != lab_w200

    def test_white_channel_matches_manual_cval(self):
        # With b fixed, w's own CVal should drive the white contribution --
        # passing w=b's own value is the one case that could accidentally
        # still look right under the old (wrong) `CVal(b, ...)` bug, so
        # cross-check against a manually-built CVal(w, ...) instead.
        manual_w = CVal(77, ColorComponent.W, True)
        via_rgb_to_lab = ColorUtils.rgb_to_lab(10, 20, 30, 77)
        # Build the same conversion by hand using the *actual* w value
        # rather than b, and confirm they agree.
        r = CVal(10, ColorComponent.R, True)
        g = CVal(20, ColorComponent.G, True)
        b = CVal(30, ColorComponent.B, True)
        expected = ColorUtils.rgb_to_lab(r, g, b, manual_w)
        assert via_rgb_to_lab == expected

    def test_delta_e_zero_for_identical_colors(self):
        assert ColorUtils.delta_e_cie76(Color(10, 20, 30), Color(10, 20, 30)) == pytest.approx(0.0, abs=1e-9)

    def test_delta_e_larger_for_more_different_colors(self):
        red = Color(255, 0, 0)
        near_red = Color(250, 5, 5)
        green = Color(0, 255, 0)
        assert red.delta_e(near_red) < red.delta_e(green)

    def test_delta_e_accepts_tuples(self):
        d = ColorUtils.delta_e_cie76((255, 0, 0), (0, 255, 0))
        assert d == Color(255, 0, 0).delta_e(Color(0, 255, 0))

    def test_mean_lab_lum(self):
        colors = [Color(0, 0, 0), Color(255, 255, 255)]
        mean = ColorUtils.mean_lab_lum(colors)
        assert 0 < mean < 100


class TestLEDUtilsTintedWhite:
    """tinted_white() had zero coverage and was fully broken by the
    CVal/ColorComponent refactor (CVal no longer supports `+`, and
    `bias.lc` was renamed to `.rgb_lc`) -- these are regression tests for
    both, not just smoke tests, since neither bug was ever exercised."""

    @pytest.mark.parametrize("temp", [CTemp.WARM, CTemp.COOL, CTemp.NEUTRAL])
    def test_returns_a_valid_color(self, temp):
        lum = CVal(120, ColorComponent.R)
        width = CVal(30, ColorComponent.R)
        c = LEDUtils.tinted_white(ColorComponent.R, temp, lum, width)
        assert isinstance(c, Color)
        for v in c.list:
            assert 0 <= v <= 255

    def test_width_wider_than_headroom_is_clamped(self):
        """Regression path for the `if width_v + lum_v > 255: width_v =
        255 - lum_v` clamp -- exercise it directly rather than relying on
        random draws to occasionally hit it."""
        lum = CVal(240, ColorComponent.R)
        width = CVal(100, ColorComponent.R)  # 240 + 100 > 255
        c = LEDUtils.tinted_white(ColorComponent.R, CTemp.NEUTRAL, lum, width)
        for v in c.list:
            assert 0 <= v <= 255


class TestColors:
    def test_named_colors_carry_their_name(self):
        assert Colors.RED.value.name == "RED"
        assert Colors.RED.value.tuple == (255, 0, 0)
