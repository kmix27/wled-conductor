"""Color model and small LED-oriented utilities.

`Color` wraps an RGB or RGBW value and exposes it in the shapes WLED
expects (`list`, `hex`) plus CIELAB for perceptual comparisons.
`PaletteColor` adds a gradient position for palette stops. `matplotlib`
is only imported by the `LEDUtils.show_tints()` debug helper, so it isn't
a hard dependency.
"""


from __future__ import annotations

from enum import Enum
from typing import Optional
import numpy as np
from itertools import pairwise
import colorsys


class ColorConstants:
    """Channel bounds, luminance coefficients and XYZ conversion weights.

    Per channel (`R`, `G`, `B`, `W`): `*_RGB_LUM` are Rec. 601 luma
    coefficients, `*_RGBW_LUM` the same scaled for an RGBW strip, and
    `*_X/Y/Z_WEIGHT` the channel's column of the sRGB-to-XYZ (D65)
    matrix.
    """

    WHITE_EFFICIENCY = 0.45
    """Share of a white channel's output counted toward XYZ, 0.0-1.0."""
    RGB_HEADROOM = 1.0 - WHITE_EFFICIENCY
    """Scale applied to RGB channels' XYZ contribution on an RGBW strip."""
    MIN_FLOAT_VALUE = 0.0
    MAX_FLOAT_VALUE = 1.0
    MIN_INT_VALUE = 0
    MAX_INT_VALUE = 255
    R_RGB_LUM = 0.299
    R_RGBW_LUM = 0.1645
    R_X_WEIGHT = 0.4124564
    R_Y_WEIGHT = 0.2126729
    R_Z_WEIGHT = 0.0193339
    G_RGB_LUM = 0.587
    G_RGBW_LUM = 0.3229
    G_X_WEIGHT = 0.3575761
    G_Y_WEIGHT = 0.7151522
    G_Z_WEIGHT = 0.1191920
    B_RGB_LUM = 0.114
    B_RGBW_LUM = 0.0627
    B_X_WEIGHT = 0.1804375
    B_Y_WEIGHT =  0.0721750
    B_Z_WEIGHT = 0.9503041
    W_RGB_LUM = 0.114
    W_RGBW_LUM = 0.0627

class CTemp(Enum):
    """Warm, cool or neutral bias for `LEDUtils.tinted_white()`."""

    WARM = 0
    COOL = 1
    NEUTRAL = 2


class ColorComponent(Enum):
    """A color channel with its luminance coefficients and XYZ weights.

    Each member exposes `idx` (position in an RGB(W) list),
    `channel_name`, `rgb_lc`/`rgbw_lc` (Rec. 601 luminance coefficient
    for an RGB or RGBW strip) and `wx`/`wy`/`wz` (sRGB-to-XYZ weights).
    """

    R = (
        0, 
        "R", 
        ColorConstants.R_RGB_LUM, 
        ColorConstants.R_RGBW_LUM, 
        ColorConstants.R_X_WEIGHT, 
        ColorConstants.R_Y_WEIGHT, 
        ColorConstants.R_Z_WEIGHT,
    )
    G = (
        1, 
        "G", 
        ColorConstants.G_RGB_LUM, 
        ColorConstants.G_RGBW_LUM, 
        ColorConstants.G_X_WEIGHT, 
        ColorConstants.G_Y_WEIGHT, 
        ColorConstants.G_Z_WEIGHT,
    )
    B = (
        2, 
        "B", 
        ColorConstants.B_RGB_LUM, 
        ColorConstants.B_RGBW_LUM, 
        ColorConstants.B_X_WEIGHT, 
        ColorConstants.B_Y_WEIGHT, 
        ColorConstants.B_Z_WEIGHT,
    )
    W = (
        3,
        "W",
        ColorConstants.W_RGB_LUM,
        ColorConstants.W_RGBW_LUM,
        0.95047 * ColorConstants.WHITE_EFFICIENCY,
        1.0 * ColorConstants.WHITE_EFFICIENCY,
        1.08883 * ColorConstants.WHITE_EFFICIENCY,
    )

    def __init__(self, *args):
        self._value_ = args[0]
        self.idx = args[0]
        self.channel_name = args[1]
        # luminosity coef
        self.rgb_lc = args[2]
        self.rgbw_lc = args[3]
        # weights for matrix transform
        self.wx = args[4]
        self.wy = args[5]
        self.wz = args[6]


class CVal:
    """A single validated color channel value.

    Carries the value in several derived forms: `value`/`v` (0-255),
    `normalized_value`/`nv` (0.0-1.0), `linearized_value`/`lv` (gamma 2.2
    linear) and `lcv` (luminance-weighted). It is not itself arithmetic;
    use `.value` for math.
    """

    def __init__(self, value: int | float, channel: "ColorComponent", is_rgbw=False):
        """Validate and store a channel value.

        Args:
            value: An int 0-255 or a float 0.0-1.0.
            channel: Which channel this value belongs to.
            is_rgbw: Whether the color is RGBW, which changes the
                luminance coefficient and XYZ scaling.

        Raises:
            ValueError: If `value` is out of range.
            TypeError: If `value` is neither an int nor a float.
        """

        if isinstance(value, float):
            if not (
                ColorConstants.MIN_FLOAT_VALUE
                <= value
                <= ColorConstants.MAX_FLOAT_VALUE
            ):
                raise ValueError(
                    f"RGB float components must be between 0.0 and 1.0. got {value}"
                )
            self.normalized_value = self.nv = value
            self.value = self.v = round(value * 255)
        elif isinstance(value, int):
            if not (
                ColorConstants.MIN_INT_VALUE <= value <= ColorConstants.MAX_INT_VALUE
            ):
                raise ValueError(
                    f"RGB int components must be between 0 and 255. Got {value}"
                )
            self.value = self.v = value
            self.normalized_value = self.nv = value / 255
        else:
            raise TypeError(
                f"Unable to convert type {type(value)} to CVal, pass int | float"
            )
        self.linearized_value = self.lv = self.nv**2.2
        self.channel = channel
        self.is_rgbw = is_rgbw
        self.lcv = self.value * (
            self.channel.rgbw_lc if self.is_rgbw else self.channel.rgb_lc
        )

    def __repr__(self) -> str:
        return f"<CVal(value={self.value}, channel=ColorComponent.{self.channel.channel_name}, is_rgbw={self.is_rgbw} )>"

    def d65mt(self):
        """Convert this channel's contribution to CIE XYZ (D65 matrix).

        Returns:
            An `(x, y, z)` tuple.
        """
        if (
            self.is_rgbw and self.channel.value != 3
        ):  # white channel weights are pre-scaled
            return (
                self.lv * self.channel.wx * ColorConstants.RGB_HEADROOM,
                self.lv * self.channel.wy * ColorConstants.RGB_HEADROOM,
                self.lv * self.channel.wz * ColorConstants.RGB_HEADROOM,
            )
        return (
            self.lv * self.channel.wx,
            self.lv * self.channel.wy,
            self.lv * self.channel.wz,
        )


class Color:
    """An RGB or RGBW color with accessors for the shapes WLED expects.

    Channel values are available as `red`/`r`, `green`/`g`, `blue`/`b` and
    `white` (0-255), and as `sr`/`sg`/`sb`/`sw` (0.0-1.0). `white`/`sw`
    are `None` for an RGB color.
    """

    def __init__(self, *args):
        """Build a color from channel values.

        Args:
            *args: 3 (RGB) or 4 (RGBW) channel values, each an int 0-255
                or a float 0.0-1.0.

        Raises:
            ValueError: If a channel value is out of range.
            TypeError: If a channel value is neither an int nor a float.
        """
        self.is_rgbw = len(args) == 4
        self._r = CVal(args[0], ColorComponent.R, self.is_rgbw)
        self._g = CVal(args[1], ColorComponent.G, self.is_rgbw)
        self._b = CVal(args[2], ColorComponent.B, self.is_rgbw)
        # unscaled 0-255 rgb values
        self.red = self.r = self._r.v
        self.green = self.g = self._g.v
        self.blue = self.b = self._b.v
        # scaled 0-1 rgb values
        self.sr = self._r.nv
        self.sg = self._g.nv
        self.sb = self._b.nv
        if self.is_rgbw:
            self._w = CVal(args[3], ColorComponent.W, True)
            self.sw = self._w.nv
            self.white = self._w.v
        else:
            self._w = self.sw = self.white = None
        self.name = None

    @property
    def hex(self) -> str:
        """The color as `#rrggbb`; the white channel is ignored."""
        # ToDo - handle rgbw
        return f"#{self.red:02x}{self.green:02x}{self.blue:02x}"

    @property
    def _hls(self) -> list:
        # ToDo - handle rgbw
        h, l, s = colorsys.rgb_to_hls(self.sr, self.sg, self.sb)
        return [h, l, s]

    @property
    def hue_degrees(self) -> int:
        """Hue in degrees (0-360), from HLS; ignores the white channel."""
        # ToDo - handle rgbw
        return round(self._hls[0] * 360)

    @property
    def lightness_percent(self) -> int:
        """HLS lightness as a percentage; ignores the white channel."""
        # ToDo - handle rgbw
        return round(self._hls[1] * 100)

    @property
    def saturation_percent(self) -> int:
        """HLS saturation as a percentage; ignores the white channel."""
        # ToDo - handle rgbw
        return round(self._hls[2] * 100)

    @property
    def tuple(self) -> tuple:
        """Channel values (0-255) as a tuple: RGB, or RGBW."""
        if not self.is_rgbw:
            return (self.red, self.green, self.blue)
        return (self.red, self.green, self.blue, self.white)

    @property
    def ctuple(self) -> tuple:
        """Channel values as a tuple of `CVal` objects."""
        if not self.is_rgbw:
            return (self._r, self._g, self._b)
        return (self._r, self._g, self._b, self._w)

    @property
    def list(self) -> list:
        """Channel values (0-255) as a list: the shape WLED's `col` uses."""
        if not self.is_rgbw:
            return [self.red, self.green, self.blue]
        return [self.red, self.green, self.blue, self.white]

    @property
    def clist(self) -> list:
        """Channel values as a list of `CVal` objects."""
        if not self.is_rgbw:
            return [self._r, self._g, self._b]
        return [self._r, self._g, self._b, self._w]

    @property
    def lum(self) -> int:
        """Perceived luminance (Rec. 601 weights)."""
        return sum([round(chan.lcv) for chan in self.clist])

    def to_lab(self):
        """Convert to CIELAB.

        Returns:
            An `(L, a, b)` tuple.
        """
        return ColorUtils.rgb_to_lab(*self.clist)

    def delta_e(self, other: Color) -> float:
        """Return the CIE76 delta-E distance to another color.

        Args:
            other: The color to compare against.

        Returns:
            The Euclidean distance between the two colors in CIELAB.
        """
        return ColorUtils.delta_e_cie76(self, other)

    def __str__(self) -> str:
        return self.hex

    def __repr__(self) -> str:
        if self.is_rgbw:
            return f"Color(red={self.red}, green={self.green}, blue={self.blue}, white={self.white} )"
        return f"Color(red={self.red}, green={self.green}, blue={self.blue})"

    def _set_name(self, name):
        self.name = name
        return self


class PaletteColor(Color):
    """A palette gradient stop: a `Color` plus its position in the gradient.

    The position is available as `position`/`pos` (0-255) and
    `normalized_position`/`npos` (0.0-1.0).
    """

    # ToDo - research/test how controllers driving rgbw lights define their palettes
    def __init__(self, *args):
        """Build a gradient stop from WLED's `[pos, r, g, b]` shape.

        Args:
            *args: The stop's position (0-255) followed by 3 or 4 channel
                values, as accepted by `Color`.
        """
        self.position = self.pos = args[0]
        self.normalized_position = self.npos = args[0] / 255
        super().__init__(*args[1:])


class Colors(Enum):
    """A few named, ready-made `Color` instances (use `.value`)."""

    RED = [255, 0, 0]
    BLACK = [0, 0, 0]
    GREEN = [0, 255, 0]
    WHITE = [255, 255, 255]

    def __init__(self, args):
        self._value_ = Color(*args)
        self.value._set_name(self.name)


class ColorUtils:
    """Color-space conversion and distance helpers (static methods)."""

    def __init__():
        pass

    @staticmethod
    def rgb_to_lab(
        r: int | CVal, g: int | CVal, b: int | CVal, w: Optional[int | CVal] = None
    ) -> tuple[float, float, float]:
        """Convert sRGB(W) channel values to CIELAB.

        Args:
            r: Red, as 0-255 or a `CVal`.
            g: Green, as 0-255 or a `CVal`.
            b: Blue, as 0-255 or a `CVal`.
            w: White, as 0-255 or a `CVal`, for an RGBW color. RGB
                channels are then scaled by `ColorConstants.RGB_HEADROOM`.

        Returns:
            An `(L, a, b)` tuple.
        """
        # enforce CVal conversion
        is_rgbw = True if w is not None else False
        r = r if isinstance(r, CVal) else CVal(r, ColorComponent.R, is_rgbw)
        g = g if isinstance(g, CVal) else CVal(g, ColorComponent.G, is_rgbw)
        b = b if isinstance(b, CVal) else CVal(b, ColorComponent.B, is_rgbw)
        w_transforms = (0.0, 0.0, 0.0)
        if is_rgbw:
            w = w if isinstance(w, CVal) else CVal(w, ColorComponent.W, True)
            w_transforms = w.d65mt()
        transforms = [r.d65mt(), g.d65mt(), b.d65mt(), w_transforms]
        # apply D65 matrix transform to linierized rgb vals for xyz conversion
        x = sum([i[0] for i in transforms])
        y = sum([i[1] for i in transforms])
        z = sum([i[2] for i in transforms])
        # Normalize for D65 White Point Reference (X=95.047, Y=100.000, Z=108.883)
        x /= 0.95047
        y /= 1.00000
        z /= 1.08883
        # Apply the non-linear transformation function for LAB space
        fx = x ** (1 / 3) if x > 0.008856 else (7.787 * x) + (16 / 116)
        fy = y ** (1 / 3) if y > 0.008856 else (7.787 * y) + (16 / 116)
        fz = z ** (1 / 3) if z > 0.008856 else (7.787 * z) + (16 / 116)
        # Compute final L*, a*, b* values
        l_val = (116 * fy) - 16
        a_val = 500 * (fx - fy)
        b_val = 200 * (fy - fz)

        return l_val, a_val, b_val

    @staticmethod
    def euclidian_distance(
        t1: tuple[float, float, float], t2: tuple[float, float, float]
    ) -> float:
        """Return the Euclidean distance between two 3-tuples.

        Args:
            t1: The first `(L, a, b)` tuple.
            t2: The second `(L, a, b)` tuple.

        Returns:
            The distance; for CIELAB inputs, the CIE76 delta-E.
        """
        l1, a1, b1 = t1
        l2, a2, b2 = t2
        return ((l1 - l2) ** 2 + (a1 - a2) ** 2 + (b1 - b2) ** 2) ** 0.5

    @staticmethod
    def delta_e_cie76(
        rgb1: Color | tuple[int, int, int],
        rgb2: Color | tuple[int, int, int] | tuple[float, float, float],
    ) -> float:
        """Return the CIE76 delta-E distance between two colors.

        Args:
            rgb1: A `Color`, or channel values accepted by `Color`.
            rgb2: A `Color`, or channel values accepted by `Color`.

        Returns:
            The Euclidean distance between the two colors in CIELAB.
        """
        if not isinstance(rgb1, Color):
            rgb1 = Color(*rgb1)
        if not isinstance(rgb2, Color):
            rgb2 = Color(*rgb2)
        return ColorUtils.euclidian_distance(rgb1.to_lab(), rgb2.to_lab())

    @staticmethod
    def mean_lab_lum(colors: list[Color]) -> float:
        """Return the mean CIELAB lightness (L) of a list of colors.

        Args:
            colors: The colors to average.

        Returns:
            The mean L value.
        """
        from statistics import mean

        return mean([c.to_lab()[0] for c in colors])


class LEDUtils:
    """Standalone helpers that don't belong to a Device or Installation."""

    @staticmethod
    def tinted_white(
        bias: ColorComponent,
        temp: CTemp,
        lum: CVal,
        width: CVal,
        temp_shift_width: int = 10,
    ) -> Color:
        """Generate a randomized, subtly tinted white for flicker effects.

        Args:
            bias: The channel to push the tint toward.
            temp: Warm, cool or neutral temperature shift.
            lum: Base brightness level.
            width: How far brightness may vary around `lum`; clamped so
                the result stays within 0-255.
            temp_shift_width: Upper bound of the random temperature and
                bias shifts, in 0-255 steps.

        Returns:
            A new RGB `Color`.
        """
        # CVal isn't arithmetic; do the math on plain 0-255 ints.
        lum_v = lum.value
        width_v = width.value
        if width_v + lum_v > 255:
            width_v = 255 - lum_v
        temp_shift = np.random.randint(1, temp_shift_width + 1)
        temp_comp = np.ceil(temp_shift * bias.rgb_lc)
        bias_shift = np.random.randint(1, temp_shift_width + 1)
        bias_comp = np.ceil(bias_shift * bias.rgb_lc)
        rand_lum = np.random.randint(lum_v - width_v, width_v + lum_v)
        base = [rand_lum, rand_lum, rand_lum]
        if temp == CTemp.COOL:
            base[ColorComponent.R.idx] -= temp_comp
            base[ColorComponent.G.idx] -= temp_comp
            base[ColorComponent.B.idx] += temp_shift
        elif temp == CTemp.WARM:
            base[ColorComponent.R.idx] += temp_comp
            base[ColorComponent.G.idx] += temp_comp
            base[ColorComponent.B.idx] -= temp_shift
        color = [
            int(v + bias_shift) if i == bias.idx else int(v - bias_comp)
            for i, v in enumerate(base)
        ]
        color = [max(0, min(255, c)) for c in color]
        return Color(*color)

    @staticmethod
    def show_tints(bias, temp, lum, width, temp_shift_width, n=2500):
        """Plot a grid of `tinted_white()` draws (debug helper).

        Requires matplotlib.

        Args:
            bias: Passed to `tinted_white()`.
            temp: Passed to `tinted_white()`.
            lum: Passed to `tinted_white()`.
            width: Passed to `tinted_white()`.
            temp_shift_width: Passed to `tinted_white()`.
            n: Number of draws to plot.
        """
        import matplotlib.pyplot as plt  # local import: optional dependency

        colors = []
        for _ in range(n):
            colors.append(
                LEDUtils.tinted_white(
                    bias=bias,
                    temp=temp,
                    lum=lum,
                    width=width,
                    temp_shift_width=temp_shift_width,
                )
            )
        side = int(np.ceil(np.sqrt(n)))
        padded = colors + [Colors.BLACK.value] * (side * side - len(colors))
        rgb = np.array([c.list for c in padded], dtype=np.uint8).reshape(side, side, 3)
        plt.imshow(rgb, interpolation="none", aspect="auto")
        plt.show()

    @staticmethod
    def even_segs(lower_len: int, string_len: int, n_strings: int = 8) -> list[dict]:
        """Compute segments for strings that split their data partway along.

        For strings whose data line is tapped at a fork, so two physical
        runs share one channel. Each of `n_strings` runs is broken into a
        `lower_len`-pixel segment and a `string_len - lower_len`-pixel
        segment.

        Args:
            lower_len: Pixels before the split on each string.
            string_len: Total pixels per string.
            n_strings: Number of strings.

        Returns:
            Dicts of `Segment` fields (`id`/`start`/`stop`/`len`/`grp`),
            ready to pass to `Device.post_state({"seg": ...})`.
        """
        idxs = []
        ctr = 1
        for i in range(n_strings):
            for j in range(string_len):
                idxs.append((i, j + 1, ctr))
                ctr += 1
        idxs = list(filter(lambda i: i[1] in [0, lower_len, string_len], idxs))
        start_stop = list(pairwise([i[2] for i in [(0, 0, 0)] + idxs]))
        seg_len = [i[1] for i in idxs]
        segs = []
        for i in range(len(start_stop)):
            segs.append(
                {
                    "id": i,
                    "start": start_stop[i][0],
                    "stop": start_stop[i][1],
                    "len": start_stop[i][1] - start_stop[i][0],
                    "grp": 1 if seg_len[i] == lower_len else 2,
                }
            )
        return segs
