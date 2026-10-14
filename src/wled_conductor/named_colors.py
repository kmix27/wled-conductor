"""The `Colors` enum: named, ready-made `Color` instances.

Five pure primaries (`RED`/`GREEN`/`BLUE`/`BLACK`/`WHITE`, all-caps,
exact full-channel values) plus one member per name in the xkcd color
survey (`xkcd_colors.XKCD_COLORS`), in PascalCase (`"reddish purple"` ->
`ReddishPurple`). A `/`-joined survey name (xkcd ran two naming
passes -- a monitor-dialog pick like `"green/yellow"` and a free-typed
crowd name like `"green yellow"`, kept as distinct entries with
different hex values) becomes `GreenOrYellow`, so neither collides with
the other's identifier. The xkcd names are reproduced verbatim,
including a handful that are crude; see the survey itself for the
complete list before relying on tab-completion in front of an audience.

Access a member's `Color` through `.value` (`Colors.RED.value`,
`Colors.ReddishPurple.value`), as with any enum. For `Segment.col`
specifically, a bare member works directly --
`ColorUtils.normalize_col()` (see `colors.py`) unwraps it. `.show()`
previews a member directly, without `.value`; `Colors.show_grid()`
previews every member at once, grouped by `hue_group()` (the same loose
hue grouping `xkcd_colors.py`'s source comments were generated from --
code now, not just comments, so it's also queryable per-color).

Example:
    ```python
    from wled_conductor.named_colors import Colors as c

    c.ReddishPurple.show()  # swatch preview, e.g. in a notebook
    Colors.show_grid()  # every member, as a grid grouped by hue
    await tt.seg(col=[c.ReddishPurple, c.YellowOrange]).sync()
    ```

Built from a `{identifier: raw_value}` dict via the functional `Enum`
API rather than ~950 individual class-body lines, so members don't carry
the usual per-member trailing docstring (see `docs/docstring-style.md`)
-- there's no source line per member to hang one on, and Griffe can't
see into a programmatically built enum regardless. This is the one
deliberate exception to that convention.
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Optional

from wled_conductor.colors import Color
from wled_conductor.xkcd_colors import XKCD_COLORS


def _xkcd_identifier(name: str) -> str:
    """Turn one xkcd survey name into a PascalCase Python identifier.

    Each `/`- or space-separated word is title-cased and concatenated;
    a `/` becomes the word `"or"` first, so `"green/yellow"` (a
    monitor-dialog pick) and `"green yellow"` (the free-typed name) land
    on `GreenOrYellow` and `GreenYellow` rather than colliding.

    Args:
        name: The survey name, e.g. `"robin's egg blue"`.

    Returns:
        The identifier, e.g. `"RobinsEggBlue"`.
    """
    # Drop apostrophes rather than splitting on them, so a possessive
    # ("robin's") stays one word instead of becoming a stray "S".
    name = name.replace("'", "").replace("/", " or ")
    words = re.split(r"[^A-Za-z0-9]+", name)
    return "".join(w[:1].upper() + w[1:].lower() for w in words if w)


class _ColorsMixin:
    """Gives `Colors` members a `Color` value from a list or a hex string."""

    def __init__(self, raw):
        """Build this member's `Color` from its raw enum value.

        Args:
            raw: 3/4 channel values (the pure primaries) or a hex string
                (the xkcd-derived members).
        """
        color = Color(raw) if isinstance(raw, str) else Color(*raw)
        self._value_ = color
        self.value._set_name(self.name)

    def show(self):
        """Display a swatch of this member's color; see `Color.show()`."""
        return self.value.show()

    @classmethod
    def show_grid(cls, groups: Optional[list[str]] = None):
        """Display every member as a grid of swatches, grouped by hue.

        In a Jupyter/IPython context, returns an `IPython.display.HTML`
        page: a heading plus a wrapped row of small color tiles per
        group (see `grouped_members()`), each tile's `title` attribute
        holding its name and hex for a hover tooltip. Without IPython,
        prints each group as a header followed by one ANSI swatch line
        per member instead -- much longer in a terminal, so pass
        `groups` to limit it there.

        Args:
            groups: Only show these `GROUP_ORDER` names, in the order
                given. Defaults to every group, in `GROUP_ORDER` order.

        Returns:
            An `IPython.display.HTML` object, or `None` when it printed
            to the terminal instead.
        """
        buckets = grouped_members()
        names = groups if groups is not None else GROUP_ORDER
        try:
            from IPython.display import HTML
        except ImportError:
            HTML = None
        if HTML is not None:
            sections = []
            for name in names:
                members = buckets.get(name, [])
                if not members:
                    continue
                tiles = "".join(
                    f'<div title="{m.name} {m.value.hex}" style="width:20px;'
                    f"height:20px;background:{m.value.hex};border-radius:3px;"
                    'border:1px solid rgba(0,0,0,.15);"></div>'
                    for m in members
                )
                sections.append(
                    '<div style="font:bold 13px sans-serif;margin:12px 0 4px;">'
                    f"{name} ({len(members)})</div>"
                    '<div style="display:flex;flex-wrap:wrap;gap:3px;'
                    f'max-width:640px;">{tiles}</div>'
                )
            return HTML("".join(sections))
        for name in names:
            members = buckets.get(name, [])
            if not members:
                continue
            print(f"=== {name} ({len(members)}) ===")
            for m in members:
                c = m.value
                print(f"\033[48;2;{c.red};{c.green};{c.blue}m  \033[0m {m.name} {c.hex}")
        return None


_MEMBERS: dict[str, object] = {
    "RED": [255, 0, 0],
    "BLACK": [0, 0, 0],
    "GREEN": [0, 255, 0],
    "BLUE": [0, 0, 255],
    "WHITE": [255, 255, 255],
}
for _xkcd_name, _hex in XKCD_COLORS.items():
    _MEMBERS[_xkcd_identifier(_xkcd_name)] = _hex

Colors = Enum("Colors", _MEMBERS, type=_ColorsMixin)
"""Named `Color`s: the five pure primaries plus the xkcd survey."""


GROUP_ORDER = [
    "Neutrals (grays, black, white)",
    "Reds",
    "Oranges & browns",
    "Yellows",
    "Yellow-greens",
    "Greens",
    "Teals & cyans",
    "Blues",
    "Purples & violets",
    "Pinks & magentas",
]
"""Hue-group names, in color-wheel order; see `hue_group()`."""


def hue_group(color: Color) -> str:
    """Classify a color into one of `GROUP_ORDER`'s loose hue groups.

    Anything under 15% saturation is "Neutrals" regardless of hue (hue
    is noisy for near-gray colors -- a few points of RGB imbalance can
    point it anywhere); everything else buckets by `color.hue_degrees`
    in roughly 30-45 degree color-wheel slices, starting from red. The
    same grouping `xkcd_colors.py`'s source comments were generated
    from, so it also classifies the pure primaries sensibly (`RED`
    -> "Reds", `BLUE` -> "Blues", `BLACK`/`WHITE` -> "Neutrals").

    Args:
        color: The color to classify.

    Returns:
        One of the names in `GROUP_ORDER`.
    """
    hue, sat = color.hue_degrees, color.saturation_percent
    if sat < 15:
        return GROUP_ORDER[0]
    if hue >= 345 or hue < 15:
        return "Reds"
    if hue < 45:
        return "Oranges & browns"
    if hue < 70:
        return "Yellows"
    if hue < 90:
        return "Yellow-greens"
    if hue < 150:
        return "Greens"
    if hue < 195:
        return "Teals & cyans"
    if hue < 255:
        return "Blues"
    if hue < 290:
        return "Purples & violets"
    return "Pinks & magentas"


def grouped_members() -> dict[str, list]:
    """Return every `Colors` member bucketed by `hue_group()`.

    Each group's members are sorted by hue, then lightness -- the same
    order `xkcd_colors.py` lists its 949 members in; the pure
    primaries fall in wherever their own hue lands, interleaved with
    their xkcd neighbors rather than kept separate.

    Returns:
        `{group: [member, ...]}`, keyed by every name in `GROUP_ORDER`
        (a group with no members maps to an empty list).
    """
    buckets: dict[str, list] = {g: [] for g in GROUP_ORDER}
    for member in Colors:
        buckets[hue_group(member.value)].append(member)
    for members in buckets.values():
        members.sort(key=lambda m: (m.value.hue_degrees, m.value.lightness_percent))
    return buckets
