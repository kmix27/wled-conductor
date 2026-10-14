"""Coverage for colors.py -- previously zero, which is how the 2026-08-24
CVal/ColorComponent refactor silently broke rgb_to_lab() (undefined `CC`)
and LEDUtils.tinted_white() (no test ever called either). See the
2026-08-25 code-review journal fragment for the full bug list this covers.
"""

import sys

import pytest

from wled_conductor.colors import (
    CTemp,
    CVal,
    Color,
    ColorComponent,
    ColorUtils,
    LEDUtils,
    PaletteColor,
)
from wled_conductor.named_colors import Colors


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


class TestColorHex:
    def test_rgb_hex_with_hash(self):
        assert Color("#ff8000").tuple == (255, 128, 0)

    def test_rgb_hex_without_hash(self):
        assert Color("ff8000").tuple == (255, 128, 0)

    def test_rgbw_hex_is_eight_digits(self):
        c = Color("#ff8000c8")
        assert c.is_rgbw is True
        assert c.tuple == (255, 128, 0, 200)

    def test_hex_round_trips_through_color_hex(self):
        assert Color(Color("#ff8000").hex).tuple == (255, 128, 0)

    def test_wrong_length_raises(self):
        with pytest.raises(ValueError):
            Color("#fff")
        with pytest.raises(ValueError):
            Color("#ff80001")

    def test_non_hex_digits_raise(self):
        with pytest.raises(ValueError):
            Color("#zzzzzz")


class TestColorShow:
    def test_returns_html_when_ipython_available(self):
        pytest.importorskip("IPython")
        result = Color(255, 0, 0).show()
        assert "#ff0000" in result.data

    def test_named_member_includes_its_name(self):
        pytest.importorskip("IPython")
        result = Colors.RED.show()
        assert "RED" in result.data
        assert "#ff0000" in result.data

    def test_falls_back_to_ansi_without_ipython(self, monkeypatch, capsys):
        monkeypatch.setitem(sys.modules, "IPython.display", None)
        result = Color(255, 0, 0).show()
        assert result is None
        out = capsys.readouterr().out
        assert "\033[48;2;255;0;0m" in out
        assert "#ff0000" in out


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

    def test_coerce_color_from_color_instance(self):
        assert ColorUtils.coerce_color(Color(255, 0, 0)) == [255, 0, 0]

    def test_coerce_color_from_colors_member(self):
        assert ColorUtils.coerce_color(Colors.RED) == [255, 0, 0]

    def test_coerce_color_from_hex_string(self):
        assert ColorUtils.coerce_color("#ff8000") == [255, 128, 0]

    def test_coerce_color_from_plain_list_passes_through_as_list(self):
        assert ColorUtils.coerce_color((1, 2, 3)) == [1, 2, 3]

    def test_coerce_color_leaves_non_hex_sentinel_strings_alone(self):
        assert ColorUtils.coerce_color("r") == "r"

    def test_normalize_col_none_stays_none(self):
        assert ColorUtils.normalize_col(None) is None

    def test_normalize_col_wraps_bare_color(self):
        assert ColorUtils.normalize_col(Color(255, 0, 0)) == [[255, 0, 0]]

    def test_normalize_col_wraps_bare_colors_member(self):
        assert ColorUtils.normalize_col(Colors.RED) == [[255, 0, 0]]

    def test_normalize_col_wraps_bare_hex_string(self):
        assert ColorUtils.normalize_col("#ff0000") == [[255, 0, 0]]

    def test_normalize_col_mixed_slot_list(self):
        result = ColorUtils.normalize_col([Colors.RED, [0, 0, 0], "#00ff00"])
        assert result == [[255, 0, 0], [0, 0, 0], [0, 255, 0]]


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

    def test_pure_primaries_are_pure(self):
        assert Colors.BLACK.value.tuple == (0, 0, 0)
        assert Colors.GREEN.value.tuple == (0, 255, 0)
        assert Colors.BLUE.value.tuple == (0, 0, 255)
        assert Colors.WHITE.value.tuple == (255, 255, 255)

    def test_xkcd_member_matches_survey_hex(self):
        assert Colors.ReddishPurple.value.hex == "#910951"

    def test_apostrophe_collapses_into_one_word(self):
        """"robin's egg blue" must read as RobinsEggBlue, not split the
        possessive "s" into a word of its own (RobinSEggBlue)."""
        assert Colors.RobinsEggBlue.value.hex == "#98eff9"
        assert Colors.RobinsEgg.value.hex == "#6dedfd"

    def test_slash_and_space_variants_stay_distinct(self):
        """xkcd's survey has two passes per word pair: a monitor-dialog
        pick ("green/yellow") and a free-typed crowd name ("green
        yellow"), with different hex values -- both must survive as
        separate members."""
        assert Colors.GreenOrYellow.value.hex != Colors.GreenYellow.value.hex

    def test_every_xkcd_survey_name_has_a_member(self):
        from wled_conductor.named_colors import _xkcd_identifier
        from wled_conductor.xkcd_colors import XKCD_COLORS

        for name, hexval in XKCD_COLORS.items():
            member = Colors[_xkcd_identifier(name)]
            assert member.value.hex == hexval

    def test_member_count(self):
        # 5 pure primaries + one per xkcd survey name.
        from wled_conductor.xkcd_colors import XKCD_COLORS

        assert len(list(Colors)) == 5 + len(XKCD_COLORS)


class TestHueGroup:
    def test_legacy_primaries_land_in_expected_groups(self):
        from wled_conductor.named_colors import hue_group

        assert hue_group(Colors.RED.value) == "Reds"
        assert hue_group(Colors.GREEN.value) == "Greens"
        assert hue_group(Colors.BLACK.value) == "Neutrals (grays, black, white)"
        assert hue_group(Colors.WHITE.value) == "Neutrals (grays, black, white)"

    def test_low_saturation_color_is_neutral_regardless_of_hue(self):
        from wled_conductor.named_colors import hue_group

        # A pale, nearly-grey blue: hue reads as blue, but saturation is
        # low enough that it should still land in Neutrals.
        assert hue_group(Color(200, 198, 202)) == "Neutrals (grays, black, white)"


class TestGroupedMembers:
    def test_every_member_is_bucketed_exactly_once(self):
        from wled_conductor.named_colors import GROUP_ORDER, grouped_members

        buckets = grouped_members()
        assert set(buckets.keys()) == set(GROUP_ORDER)
        all_members = [m for members in buckets.values() for m in members]
        assert len(all_members) == len(list(Colors))
        assert len(set(all_members)) == len(all_members)  # no duplicates

    def test_groups_sorted_by_hue_then_lightness(self):
        from wled_conductor.named_colors import grouped_members

        buckets = grouped_members()
        reds = buckets["Reds"]
        keys = [(m.value.hue_degrees, m.value.lightness_percent) for m in reds]
        assert keys == sorted(keys)


class TestColorsShowGrid:
    def test_html_grid_includes_every_requested_group(self):
        pytest.importorskip("IPython")
        result = Colors.show_grid(groups=["Reds", "Greens"])
        assert "Reds" in result.data
        assert "Greens" in result.data
        assert "Yellows" not in result.data

    def test_html_grid_tile_carries_name_and_hex_as_tooltip(self):
        pytest.importorskip("IPython")
        result = Colors.show_grid(groups=["Reds"])
        assert 'title="RED #ff0000"' in result.data

    def test_ansi_fallback_without_ipython(self, monkeypatch, capsys):
        monkeypatch.setitem(sys.modules, "IPython.display", None)
        result = Colors.show_grid(groups=["Reds"])
        assert result is None
        out = capsys.readouterr().out
        assert "=== Reds" in out
        assert "RED #ff0000" in out
