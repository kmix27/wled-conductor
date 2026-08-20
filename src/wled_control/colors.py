"""Color model and small LED-oriented utilities.

Ported from an earlier prototype notebook, cleaned up and with two bugs
fixed along the way:

- ``LEDUtils.show_tints`` called a bare ``tinted_white`` name (NameError) and
  tried to splat-unpack an already-built ``Color`` (TypeError). Both fixed.
- ``matplotlib`` is only needed for the debug plotting helper, so it's
  imported lazily instead of being a hard dependency of the whole package.
"""
# ToDO add RGBW support 

from __future__ import annotations

from enum import Enum

import numpy as np
from itertools import pairwise


class CTemp(Enum):
    """Warm/cool/neutral bias used by :meth:`LEDUtils.tinted_white`."""

    WARM = 0
    COOL = 1
    NEUTRAL = 2


class RGB(Enum):
    """RGB channel identity plus its luminance coefficient (Rec. 601)."""

    R = (0, 0.299)
    G = (1, 0.587)
    B = (2, 0.114)

    def __init__(self, *args):
        self._value_ = args[0]
        self.lc = args[1]
        self.idx = args[0]


class CVal(int):
    """A single 0-255 color channel value, validated on construction."""

    def __init__(self, value):
        MIN_VALUE = 0
        MAX_VALUE = 255
        if not (MIN_VALUE <= value <= MAX_VALUE):
            raise ValueError(f"RGB components must be between 0 and 255. Got {value}")
        self.value = value
        self.v = value


class Color:
    """An RGB color with convenience accessors for the shapes WLED expects."""

    def __init__(self, *args):
        if len(args) != 3:
            raise ValueError("Color needs three values")
        self.r = CVal(args[0]).v
        self.g = CVal(args[1]).v
        self.b = CVal(args[2]).v
        self.red = self.r
        self.green = self.g
        self.blue = self.b
        self.name = None

    @property
    def hex(self) -> str:
        return f"#{self.red:02x}{self.green:02x}{self.blue:02x}"

    @property
    def tuple(self) -> tuple:
        return (self.red, self.green, self.blue)

    @property
    def list(self) -> list:
        return [self.red, self.green, self.blue]

    @property
    def lum(self) -> int:
        """Perceived luminance (Rec. 601 weights)."""
        return round((self.r * 0.299) + (self.g * 0.587) + (self.b * 0.114))

    def __str__(self) -> str:
        return self.hex

    def __repr__(self) -> str:
        return f"Color(red={self.red}, green={self.green}, blue={self.blue})"

    def _set_name(self, name):
        self.name = name
        return self


class Colors(Enum):
    """A small palette of named, ready-made :class:`Color` instances."""

    RED = [255, 0, 0]
    BLACK = [0, 0, 0]
    GREEN = [0, 255, 0]
    WHITE = [255, 255, 255]

    def __init__(self, args):
        self._value_ = Color(*args)
        self.value._set_name(self.name)


class LEDUtils:
    """Standalone helpers that don't belong to a single Device/Installation."""

    @staticmethod
    def tinted_white(
        bias: RGB,
        temp: CTemp,
        lum: CVal,
        width: CVal,
        temp_shift_width: int = 10,
    ) -> Color:
        """Generate a randomized, subtly tinted "white" for candle/flicker effects."""
        if width + lum > 255:
            width = 255 - lum
        temp_shift = np.random.randint(1, temp_shift_width + 1)
        temp_comp = np.ceil(temp_shift * bias.lc)
        bias_shift = np.random.randint(1, temp_shift_width + 1)
        bias_comp = np.ceil(bias_shift * bias.lc)
        rand_lum = np.random.randint(lum - width, width + lum)
        base = [rand_lum, rand_lum, rand_lum]
        if temp == CTemp.COOL:
            base[RGB.R.idx] -= temp_comp
            base[RGB.G.idx] -= temp_comp
            base[RGB.B.idx] += temp_shift
        elif temp == CTemp.WARM:
            base[RGB.R.idx] += temp_comp
            base[RGB.G.idx] += temp_comp
            base[RGB.B.idx] -= temp_shift
        color = [
            int(v + bias_shift) if i == bias.idx else int(v - bias_comp)
            for i, v in enumerate(base)
        ]
        color = [max(0, min(255, c)) for c in color]
        return Color(*color)

    @staticmethod
    def show_tints(bias, temp, lum, width, temp_shift_width, n=2500):
        """Scatter-plot a batch of :meth:`tinted_white` draws. Debug helper only."""
        import matplotlib.pyplot as plt  # local import: optional dependency

        colors = []
        for _ in range(n):
            colors.append(
                LEDUtils.tinted_white(
                    bias=bias, temp=temp, lum=lum, width=width, temp_shift_width=temp_shift_width
                )
            )
        side = int(np.ceil(np.sqrt(n)))
        padded = colors + [Colors.BLACK.value] * (side * side - len(colors))
        rgb = np.array([c.list for c in padded], dtype=np.uint8).reshape(side, side, 3)
        plt.imshow(rgb, interpolation="none", aspect="auto")
        plt.show()

    @staticmethod
    def even_segs(lower_len: int, string_len: int, n_strings: int = 8) -> list[dict]:
        """Compute segment boundaries for strings that split their data signal
        partway along their physical run -- e.g. a string whose data line is
        tapped at a branch or fork so two physical runs share one channel.
        Each of ``n_strings`` runs is broken into a ``lower_len``-pixel group
        and a ``string_len - lower_len``-pixel group.

        Returns a list of dicts shaped like ``Segment`` kwargs (id/start/stop/
        len/grp), ready to pass to ``Device.post_state({"seg": ...})``.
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
