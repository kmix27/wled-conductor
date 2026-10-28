"""Structured, field-by-field diff of WLED segments and states.

A difference between two segments isn't one thing: what it means depends
on which field differs, which of three contexts the two sides come from,
and what the active effect and the segment's light capabilities make
visible. So a diff is a list of per-field records, each with a verdict,
rather than a bool. The per-field rules live in `FIELD_RULES` and
`STATE_RULES`; each `Segment` field's docstring summarizes its row.

Contexts (`DiffKind`):

- `LAYOUT`: an authored layout entry (side a) vs a live segment on the
  same device (side b). Structure only: geometry,
  `rev`/`mi`/`grp`/`spc`/`of`/`bm` (+ 2D) and the name. An offset (`of`)
  is the look's, shown as `INFO`, unless the entry sets a nonzero one.
- `LIVE`: the same segment on the same device at two times (a
  `snapshot()` or `state_history` entry vs now). Everything that renders
  is in scope; a geometry change means "no longer the same segment"
  (`BLOCK`).
- `LOOK`: two authored appearances (preset vs preset, a replay source vs
  a target). The only kind that may be cross-device: different
  `DiffContext.identity` values make it so, and then `fx` is compared by
  effect name and `pal` by palette identity.

Verdicts (`Verdict`), in increasing severity: `IGNORE` (differs but
invisible, e.g. a dormant effect parameter), `INFO` (shown, but never
makes two things unequal), `PER_DEVICE` (legitimate per-controller
tuning, e.g. segment `bri`), `UNRESOLVED` (can't tell whether the values
mean the same thing, e.g. a custom palette across devices), `DRIFT`
(probably changed outside wled_conductor) and `BLOCK` (not the same segment
at all).

Context may only suppress a difference when it positively says the field
is dormant (effect metadata says the effect doesn't use it, or `lc` says
the segment has no RGB). A color slot is also in use when the effect
uses a palette and the palette is one built from the segment's colors
(`PALETTE_COLOR_SLOTS`), whatever slots the effect declares. Missing context never suppresses: the field is
compared and the reason says its relevance is unknown, since a false
drift is visible while a false ignore is silent.

Effect-relative fields (`sx`...`o3`, `si`, `pal`, color slots) are
compared as values only when both sides run the same effect. When the
effect changed, `fx` carries the verdict; a change to something side b's
effect uses is `INFO` ("changed along with the effect"), anything it
doesn't use is `IGNORE`.

Pure module: no I/O. `Device.diff_context()` builds a `DiffContext`;
`Device.changes_since()` and `Installation.layout_drift()` are the
consumers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Iterable, Mapping, Optional, Union

from .models import Segment, State, _parse_wled_version


class Verdict(str, Enum):
    """What a field difference means, from harmless to disqualifying."""

    IGNORE = "ignore"
    """Differs, but invisible (a dormant parameter, a transient flag)."""
    INFO = "info"
    """Worth showing, but never makes two things unequal."""
    PER_DEVICE = "per-device"
    """Legitimate per-controller tuning (e.g. segment `bri`)."""
    UNRESOLVED = "unresolved"
    """Can't tell whether the two values mean the same thing."""
    DRIFT = "drift"
    """Probably changed outside wled_conductor."""
    BLOCK = "block"
    """Not the same segment at all (e.g. geometry changed)."""

    @property
    def severity(self) -> int:
        """Rank for comparisons: `IGNORE` is 0, `BLOCK` is 5."""
        return _SEVERITY[self]


_SEVERITY = {
    Verdict.IGNORE: 0,
    Verdict.INFO: 1,
    Verdict.PER_DEVICE: 2,
    Verdict.UNRESOLVED: 3,
    Verdict.DRIFT: 4,
    Verdict.BLOCK: 5,
}


class DiffKind(str, Enum):
    """The context a comparison is made in (see the module docstring)."""

    LAYOUT = "layout"
    """An authored layout entry vs a live segment on the same device."""
    LOOK = "look"
    """Two authored appearances; may be cross-device."""
    LIVE = "live"
    """The same segment on the same device at two different times."""


class Category(str, Enum):
    """The kind of field a difference is on."""

    GEOMETRY = "geometry"
    """Where the segment is: `start`/`stop` (+ 2D rows)."""
    STRUCTURAL = "structural"
    """Per-segment render transform: `grp`/`spc`/`of`/`rev`/`mi`/`bm`/2D."""
    APPEARANCE = "appearance"
    """What it shows: effect, parameters, palette, colors, `cct`, `bri`."""
    TRANSIENT = "transient"
    """Runtime flags: `on`, `frz`, `sel`."""
    LABEL = "label"
    """Names and UI grouping: `n`, `set`."""
    STATE = "state"
    """A top-level `State` field."""


STRUCTURAL_DEFAULTS: dict[str, Any] = {
    "rev": False,
    "mi": False,
    "grp": 1,
    "spc": 0,
    "of": 0,
    "bm": 0,
}
"""WLED's firmware defaults for the per-segment render transform.

The single definition of "firmware default" for layouts:
`Device.stage_layout()` sends these for any field an entry leaves unset,
and a `LAYOUT` diff normalizes unset entry fields the same way.
Identical on WLED 0.14.4, 0.15.0 and 16.0.1.
"""
STRUCTURAL_2D: tuple[str, ...] = ("startY", "stopY", "rY", "mY", "tp", "m12")
"""2D-only structural fields: sent only when an entry sets them."""

EFFECT_PARAMS: tuple[str, ...] = ("sx", "ix", "c1", "c2", "c3", "o1", "o2", "o3")
"""Effect parameters whose relevance depends on the active effect."""

PALETTE_COLOR_SLOTS: dict[int, frozenset[int]] = {
    2: frozenset({0}),
    3: frozenset({0, 1}),
    4: frozenset({0, 1, 2}),
    5: frozenset({0, 1, 2}),
}
"""`{palette_id: color slots}` for the palettes built from segment colors.

`"* Color 1"` (2) draws from slot 0, `"* Colors 1&2"` (3) from slots 0
and 1, `"* Color Gradient"` (4) and `"* Colors Only"` (5) from all
three. Under these, an effect that uses a palette shows the slots even
when it declares none. The ids are the same on every firmware version.
"""

# Light-capability bits (lc): bit0 RGB, bit1 white, bit2 CCT.
LC_RGB, LC_WHITE, LC_CCT = 0x01, 0x02, 0x04


def layout_command_fields(name: str, seg: Segment) -> dict[str, Any]:
    """Return the fields `set_layout()` sends for one layout entry.

    Geometry, the config name as `n` (the config always wins), every
    `STRUCTURAL_DEFAULTS` field (the entry's value, else the default) and
    any 2D structural field the entry sets. Shared by
    `Device.stage_layout()` and the `LAYOUT` diff so they can't disagree.

    Args:
        name: The entry's config name.
        seg: The entry's segment.

    Returns:
        `{field: value}` to send (without `id`).
    """
    fields: dict[str, Any] = {"start": seg.start, "stop": seg.stop, "n": name}
    for attr, default in STRUCTURAL_DEFAULTS.items():
        value = getattr(seg, attr)
        fields[attr] = default if value is None else value
    for attr in STRUCTURAL_2D:
        value = getattr(seg, attr)
        if value is not None:
            fields[attr] = value
    return fields


# --- the rules table ---------------------------------------------------------


@dataclass(frozen=True)
class FieldRule:
    """How the diff treats one segment field.

    The verdict applies to a relevant, normalized difference; `None` for a
    context means the field isn't compared there.
    """

    category: Category
    """The field's category."""
    layout: Optional[Verdict]
    """Verdict in a `LAYOUT` diff, or `None` if not compared."""
    look: Optional[Verdict]
    """Verdict in a `LOOK` diff, or `None` if not compared."""
    live: Optional[Verdict]
    """Verdict in a `LIVE` diff, or `None` if not compared."""
    gate: Optional[str] = None
    """Relevance check run before the verdict.

    One of `"param"`, `"audio"`, `"palette"`, `"color"`, `"cct"`, or
    `None` for none.
    """
    matrix_only: bool = False
    """Skip the field unless one side is a 2D matrix."""

    def verdict_for(self, kind: DiffKind) -> Optional[Verdict]:
        """Return the verdict for a context, or `None` if not compared.

        Args:
            kind: The diff context.

        Returns:
            The verdict, or `None`.
        """
        return {DiffKind.LAYOUT: self.layout, DiffKind.LOOK: self.look, DiffKind.LIVE: self.live}[kind]


_D, _I, _B, _P, _X = Verdict.DRIFT, Verdict.INFO, Verdict.BLOCK, Verdict.PER_DEVICE, Verdict.IGNORE
_G, _S, _A, _T, _L = (
    Category.GEOMETRY,
    Category.STRUCTURAL,
    Category.APPEARANCE,
    Category.TRANSIENT,
    Category.LABEL,
)

# Order is comparison/report order.
FIELD_RULES: dict[str, FieldRule] = {
    # geometry / identity
    "start": FieldRule(_G, layout=_D, look=None, live=_B),
    "stop": FieldRule(_G, layout=_D, look=None, live=_B),
    "startY": FieldRule(_G, layout=_D, look=None, live=_B, matrix_only=True),
    "stopY": FieldRule(_G, layout=_D, look=None, live=_B, matrix_only=True),
    # structural render transform
    "grp": FieldRule(_S, layout=_D, look=_D, live=_D),
    "spc": FieldRule(_S, layout=_D, look=_D, live=_D),
    "of": FieldRule(_S, layout=_D, look=_D, live=_D),
    "rev": FieldRule(_S, layout=_D, look=_D, live=_D),
    "mi": FieldRule(_S, layout=_D, look=_D, live=_D),
    "rY": FieldRule(_S, layout=_D, look=_D, live=_D, matrix_only=True),
    "mY": FieldRule(_S, layout=_D, look=_D, live=_D, matrix_only=True),
    "tp": FieldRule(_S, layout=_D, look=_D, live=_D, matrix_only=True),
    "m12": FieldRule(_S, layout=_D, look=_D, live=_D, matrix_only=True),
    "bm": FieldRule(_S, layout=_D, look=_D, live=_D),
    # labels
    "n": FieldRule(_L, layout=_D, look=_I, live=_D),
    # UI-only segment set; set_layout() doesn't send it, so not a layout field
    "set": FieldRule(_L, layout=None, look=None, live=_I),
    # appearance (effect-relative / capability-gated)
    "fx": FieldRule(_A, layout=None, look=_D, live=_D),
    **{p: FieldRule(_A, layout=None, look=_D, live=_D, gate="param") for p in EFFECT_PARAMS},
    "si": FieldRule(_A, layout=None, look=_D, live=_D, gate="audio"),
    "pal": FieldRule(_A, layout=None, look=_D, live=_D, gate="palette"),
    "col": FieldRule(_A, layout=None, look=_D, live=_D, gate="color"),
    "cct": FieldRule(_A, layout=None, look=_D, live=_D, gate="cct"),
    # per-location tuning: never a look difference
    "bri": FieldRule(_A, layout=None, look=_P, live=_D),
    # transient
    "on": FieldRule(_T, layout=None, look=_D, live=_I),
    "frz": FieldRule(_T, layout=None, look=None, live=_I),
    "sel": FieldRule(_T, layout=None, look=None, live=_X),
}
"""Per-field diff rules for `Segment`, in comparison/report order.

Never compared: `len` (derived), `lc` (context, not content) and the
write-only commands `rpt`/`i`/`fxdef`/`lx`/`ly`. Keep each `Segment`
field's docstring in sync with its row.
"""

STATE_RULES: dict[str, dict[DiffKind, Verdict]] = {
    "on": {DiffKind.LOOK: _D, DiffKind.LIVE: _D},
    "bri": {DiffKind.LOOK: _D, DiffKind.LIVE: _D},
    "transition": {DiffKind.LOOK: _D, DiffKind.LIVE: _D},
    "bs": {DiffKind.LOOK: _D, DiffKind.LIVE: _D},
    "nl": {DiffKind.LIVE: _I},
    "udpn": {DiffKind.LIVE: _I},
}
"""Per-field diff rules for top-level `State` fields.

Global look fields drift in `LOOK`/`LIVE`; per-device settings are
`INFO`; runtime status and write-only commands are never compared.
"""


# --- context -----------------------------------------------------------------


@dataclass(frozen=True)
class DiffContext:
    """Everything one side of a comparison needs besides the segment.

    Build it with `DiffContext.from_json()` (or `Device.diff_context()`)
    from one `/json` response: `info.leds.seglc` is positional over that
    response's segments, so mixing fetches would mislabel them. Every
    field is optional; a missing one means "don't gate on this", never
    "treat as dormant".
    """

    label: str = "?"
    """Name for this side in reports (e.g. a controller name)."""
    identity: Optional[str] = None
    """Device identity key; differing identities make a `LOOK` cross-device."""
    version: Optional[tuple[int, int, int]] = None
    """Parsed firmware version."""
    led_count: Optional[int] = None
    """Total LEDs (`info.leds.count`); `stop` is clamped to it."""
    is_matrix: bool = False
    """Whether the device is a 2D matrix (enables matrix-only fields)."""
    name_max_len: Optional[int] = None
    """Firmware's segment name limit: 32 on ESP8266, 64 on ESP32."""
    effects: Mapping[int, dict] = field(default_factory=dict)
    """Parsed effect metadata by id (`parse_effects()` output)."""
    builtin_palette_count: Optional[int] = None
    """Number of built-in palette ids (state-defined included)."""
    mutable_palettes: Mapping[int, str] = field(default_factory=dict)
    """`{palette_id: "custom" | "usermod"}` for this device."""
    seg_lc: Mapping[int, int] = field(default_factory=dict)
    """Light capabilities per segment id (`seg.lc`, else `seglc`)."""
    device_lc: Optional[int] = None
    """Device-wide `info.leds.lc`; an OR over segments, so proves absence."""
    palette_identity: Optional[Callable[[int], Any]] = None
    """Maps a custom/usermod palette id to a cross-device identity.

    `Device.diff_context()` sets it to the device catalog's: a synced
    custom palette's identifier, `None` for any other id. Two custom
    palettes compare equal when their identities are, whatever their ids;
    a side without one compares as `UNRESOLVED`.
    """

    @classmethod
    def from_json(
        cls,
        base: dict,
        *,
        effects: Optional[Mapping[int, dict]] = None,
        label: str = "?",
        identity: Optional[str] = None,
        mutable_palettes: Optional[Mapping[int, str]] = None,
        palette_identity: Optional[Callable[[int], Any]] = None,
    ) -> "DiffContext":
        """Build a context from one `GET /json` response.

        Args:
            base: The response (`state`, `info` and `palettes` are read).
            effects: `parse_effects()` output for the device.
            label: Name for this side in reports.
            identity: Device identity key.
            mutable_palettes: `{id: "custom" | "usermod"}`. When omitted,
                ids below the built-in count are built-in and the rest
                custom, which is the same split.
            palette_identity: Maps a custom palette id to its
                cross-device identity (see the field). Defaults to none.

        Returns:
            The context.
        """
        info = base.get("info") or {}
        leds = info.get("leds") or {}
        segs = ((base.get("state") or {}).get("seg")) or []
        seg_lc: dict[int, int] = {}
        seglc = leds.get("seglc")
        # seglc: one entry per ACTIVE segment, in order (json.cpp
        # serializeInfo, 0.14.0-16.0.1); state.seg lists the same active
        # segments in the same order -- only trust it if the counts agree.
        use_seglc = isinstance(seglc, list) and len(seglc) == len(segs)
        for k, s in enumerate(segs):
            sid = s.get("id", k)
            if s.get("lc") is not None:
                seg_lc[sid] = s["lc"]
            elif use_seglc:
                seg_lc[sid] = seglc[k]
        arch = str(info.get("arch") or "").lower()
        name_max = 32 if arch.startswith("esp8266") else 64 if arch.startswith("esp32") else None
        palettes = base.get("palettes")
        return cls(
            label=label,
            identity=identity,
            version=_parse_wled_version(info.get("ver")),
            led_count=leds.get("count"),
            is_matrix=bool(leds.get("matrix")),
            name_max_len=name_max,
            effects=dict(effects or {}),
            builtin_palette_count=len(palettes) if isinstance(palettes, list) else None,
            mutable_palettes=dict(mutable_palettes or {}),
            seg_lc=seg_lc,
            device_lc=leds.get("lc"),
            palette_identity=palette_identity,
        )

    def lc_for(self, seg: Segment) -> Optional[int]:
        """Return a segment's light capabilities, if known.

        Args:
            seg: The segment.

        Returns:
            Its own `lc` (16+), else this context's `seglc` entry for its
            id, else `None`.
        """
        if seg.lc is not None:
            return seg.lc
        return self.seg_lc.get(seg.id)

    def capability(self, seg: Segment, bit: int) -> Optional[bool]:
        """Return whether a segment has a capability bit, if known.

        Falls back to the device-wide `lc`, which can only prove absence.

        Args:
            seg: The segment.
            bit: An `LC_*` bit.

        Returns:
            `True`/`False` if known, `None` if unknown.
        """
        lc = self.lc_for(seg)
        if lc is not None:
            return bool(lc & bit)
        if self.device_lc is not None and not (self.device_lc & bit):
            return False
        return None

    def effect_name(self, fx: Any) -> Optional[str]:
        """Return an effect id's name from this device's metadata.

        Args:
            fx: An effect id.

        Returns:
            The name, or `None` if unknown.
        """
        meta = self.effects.get(fx) if isinstance(fx, int) else None
        return meta.get("name") if meta else None

    def palette_kind(self, pal: int) -> Optional[str]:
        """Classify a palette id on this device.

        Args:
            pal: A palette id.

        Returns:
            `"builtin"`, `"custom"`, `"usermod"`, or `None` if unknown.
        """
        if pal in self.mutable_palettes:
            return self.mutable_palettes[pal]
        if self.builtin_palette_count is not None:
            return "builtin" if pal < self.builtin_palette_count else "custom"
        return None


# --- effect relevance ----------------------------------------------------------


@dataclass(frozen=True)
class EffectRelevance:
    """Which segment fields an effect uses, from `/json/fxdata`."""

    params: frozenset
    """Effect parameters it uses (subset of `EFFECT_PARAMS`)."""
    colors: frozenset
    """Color slot indexes it uses (0-2)."""
    palette: bool
    """Whether it uses a palette."""
    audio: Optional[bool]
    """Whether it's audio-reactive; `None` if unknown."""
    declared: bool
    """Whether the effect declares metadata (vs WLED's UI fallback)."""


def effect_relevance(meta: Optional[dict], fx_id: Optional[int]) -> Optional[EffectRelevance]:
    """Work out which fields an effect uses from its parsed metadata.

    An undeclared effect (empty fxdata, e.g. Solid) doesn't use nothing:
    WLED's UI then shows speed and intensity (all five sliders for ids
    128 and up), all three color slots and the palette, and the same
    fallback is used here. Audio relevance stays unknown.

    Args:
        meta: The effect's `parse_effects()` entry, or `None`.
        fx_id: The effect id.

    Returns:
        The relevance, or `None` if there's no metadata at all.
    """
    if meta is None:
        return None
    declared = meta.get("declared", bool(meta.get("raw")))
    if not declared:
        n_sliders = 2 if (fx_id is None or fx_id < 128) else 5
        return EffectRelevance(
            params=frozenset(EFFECT_PARAMS[:n_sliders]),
            colors=frozenset({0, 1, 2}),
            palette=True,
            audio=None,
            declared=False,
        )
    colors = frozenset(int(k[3:]) for k in (meta.get("colors") or {}))
    flags = {f.get("code") for f in (meta.get("flags") or [])}
    return EffectRelevance(
        params=frozenset(meta.get("params") or {}),
        colors=colors,
        palette="palette" in meta,
        audio=bool(flags & {"v", "f"}),
        declared=True,
    )


def _union_relevance(a: Optional[EffectRelevance], b: Optional[EffectRelevance]) -> Optional[EffectRelevance]:
    """Combine two relevances (same effect, two devices); unknown wins."""
    if a is None or b is None:
        return None  # one side unknown -> unknown
    audio = None if a.audio is None or b.audio is None else (a.audio or b.audio)
    return EffectRelevance(
        params=a.params | b.params,
        colors=a.colors | b.colors,
        palette=a.palette or b.palette,
        audio=audio,
        declared=a.declared and b.declared,
    )


# --- normalization -------------------------------------------------------------


class _Unresolvable:
    """A value that can't be normalized without firmware state.

    E.g. a random or kelvin color, or a step sentinel like `"~"`.
    """

    def __init__(self, raw: Any, why: str):
        self.raw, self.why = raw, why

    def __repr__(self) -> str:
        return f"<{self.raw!r}: {self.why}>"


def _norm_offset(of: Any, start: Any, stop: Any) -> Any:
    """Normalize an offset the way firmware stores it.

    Relative to `stop - start`: values past `len-1` wrap, negatives count
    from the end, and the result is clamped to `len-1` (same on 0.14.4,
    0.15.0 and 16.0.1).

    Args:
        of: The offset.
        start: The segment start.
        stop: The segment stop.

    Returns:
        The normalized offset, or `of` unchanged if any input isn't an
        int.
    """
    if not isinstance(of, int) or not isinstance(start, int) or not isinstance(stop, int):
        return of
    length = stop - start if stop > start else 1
    off_abs = abs(of)
    if off_abs > length - 1:
        off_abs %= length
    if of < 0:
        off_abs = length - off_abs
    if stop > start and off_abs > length - 1:
        off_abs = length - 1
    return off_abs


def _norm_color_slot(v: Any) -> Any:
    """Normalize one `col` slot for comparison.

    Args:
        v: The slot, as an array, hex string, kelvin int or channel dict.

    Returns:
        An `(r, g, b, w)` tuple (`w` is `None` when the slot has no white
        channel), `None` for an empty slot, or `_Unresolvable`.
    """
    if v is None:
        return None
    if isinstance(v, (list, tuple)):
        if not v:
            return None
        vals = [int(x) for x in v][:4]
        rgb = (vals + [0, 0, 0])[:3]
        return (rgb[0], rgb[1], rgb[2], vals[3] if len(vals) > 3 else None)
    if isinstance(v, str):
        if v == "r":
            return _Unresolvable(v, "random colour")
        h = v.lstrip("#")
        try:
            c = int(h, 16)
        except ValueError:
            return _Unresolvable(v, "not a hex colour")
        if len(h) == 6:
            return ((c >> 16) & 255, (c >> 8) & 255, c & 255, None)
        if len(h) == 8:  # colorFromHexString(): RRGGBBWW
            return ((c >> 24) & 255, (c >> 16) & 255, (c >> 8) & 255, c & 255)
        return _Unresolvable(v, "hex colour must be 6 or 8 digits")
    if isinstance(v, int):
        return (0, 0, 0, 0) if v == 0 else _Unresolvable(v, "kelvin colour (needs firmware's colorKtoRGB)")
    if isinstance(v, dict):
        if {"r", "g", "b"} <= v.keys():
            return (v["r"], v["g"], v["b"], v.get("w"))
        return _Unresolvable(v, "partial channel object depends on the current colour")
    return _Unresolvable(v, "unrecognized colour")


def _colors_equal(a: Any, b: Any) -> bool:
    """Compare normalized color slots; RGB only if either lacks white."""
    if a is None or b is None or isinstance(a, _Unresolvable) or isinstance(b, _Unresolvable):
        return a == b
    if a[3] is None or b[3] is None:  # one side has no white channel
        return a[:3] == b[:3]
    return a == b


def _clamp(v: Any, lo: int, hi: int) -> Any:
    """Clamp an int (not a bool) to `[lo, hi]`; return other values as-is."""
    return max(lo, min(hi, v)) if isinstance(v, int) and not isinstance(v, bool) else v


# --- records -------------------------------------------------------------------


@dataclass(frozen=True)
class FieldDiff:
    """One field that differs between two segments or states."""

    field: str
    """The field name; `"col[1]"` etc. for a color slot."""
    category: Category
    """The field's category."""
    verdict: Verdict
    """What the difference means."""
    a: Any
    """Normalized value on side a; `None` if not reported or authored."""
    b: Any
    """Normalized value on side b; `None` if not reported or authored."""
    reason: str = ""
    """Why this verdict, when it isn't obvious."""

    def __str__(self) -> str:
        why = f" -- {self.reason}" if self.reason else ""
        return f"{self.field}: {self.a!r} -> {self.b!r} [{self.verdict.value}]{why}"


def _counts(r: FieldDiff) -> bool:
    """Return whether a record makes two things unequal.

    `INFO` and `IGNORE` records are shown or explained, never counted.
    """
    return r.verdict.severity > Verdict.INFO.severity


def _worst(records: Iterable[FieldDiff]) -> Optional[Verdict]:
    """Return the most severe verdict among records, or `None` if empty."""
    worst = None
    for r in records:
        if worst is None or r.verdict.severity > worst.severity:
            worst = r.verdict
    return worst


@dataclass(frozen=True)
class SegmentDiff:
    """Every differing field between two segments, one `FieldDiff` each.

    Includes `IGNORE` records, with their reason, so "why wasn't X
    flagged?" has an answer. Index by field name (`diff["fx"]`) or test
    membership (`"fx" in diff`).
    """

    kind: DiffKind
    """The context the comparison was made in."""
    records: tuple[FieldDiff, ...]
    """Every differing field, in `FIELD_RULES` order."""
    label_a: str = "a"
    """Report label for side a."""
    label_b: str = "b"
    """Report label for side b."""

    @property
    def significant(self) -> tuple[FieldDiff, ...]:
        """Records other than `IGNORE` (what summaries print)."""
        return tuple(r for r in self.records if r.verdict is not Verdict.IGNORE)

    @property
    def counted(self) -> tuple[FieldDiff, ...]:
        """Records at `PER_DEVICE` or above (what `equal` looks at)."""
        return tuple(r for r in self.records if _counts(r))

    @property
    def equal(self) -> bool:
        """Whether nothing differs at `PER_DEVICE` or above."""
        return not self.counted

    @property
    def worst(self) -> Optional[Verdict]:
        """The most severe verdict, or `None` if nothing differs."""
        return _worst(self.records)

    @property
    def blocked(self) -> bool:
        """Whether any record is `BLOCK` (not the same segment)."""
        return any(r.verdict is Verdict.BLOCK for r in self.records)

    def with_verdict(self, *verdicts: Verdict) -> tuple[FieldDiff, ...]:
        """Return the records with any of the given verdicts.

        Args:
            *verdicts: The verdicts to keep.

        Returns:
            The matching records.
        """
        return tuple(r for r in self.records if r.verdict in verdicts)

    def by_category(self) -> dict[Category, list[FieldDiff]]:
        """Group the records by field category.

        Returns:
            `{category: [record, ...]}`.
        """
        out: dict[Category, list[FieldDiff]] = {}
        for r in self.records:
            out.setdefault(r.category, []).append(r)
        return out

    def __getitem__(self, field_name: str) -> FieldDiff:
        for r in self.records:
            if r.field == field_name:
                return r
        raise KeyError(field_name)

    def __contains__(self, field_name: str) -> bool:
        return any(r.field == field_name for r in self.records)

    def summary(self, include_ignored: bool = False, indent: str = "") -> str:
        """Render the records as text, one per line.

        Args:
            include_ignored: Whether to include `IGNORE` records.
            indent: Prefix for each line.

        Returns:
            The summary, or `"(no differences)"`.
        """
        rows = self.records if include_ignored else self.significant
        if not rows:
            return f"{indent}(no differences)"
        return "\n".join(f"{indent}{r}" for r in rows)


# --- the diff ------------------------------------------------------------------


def diff_segments(
    a: Segment,
    b: Segment,
    kind: DiffKind,
    ctx_a: Optional[DiffContext] = None,
    ctx_b: Optional[DiffContext] = None,
    *,
    name: Optional[str] = None,
) -> SegmentDiff:
    """Compare two segments field by field (see the module docstring).

    Args:
        a: Side a. For `LAYOUT`, the layout entry, normalized through
            `layout_command_fields()` first (exactly what `set_layout()`
            sends).
        b: Side b. For `LAYOUT`, the live segment.
        kind: The comparison context.
        ctx_a: Side a's context. Defaults to an empty one.
        ctx_b: Side b's context. Defaults to `ctx_a` (same device). For a
            cross-device `LOOK`, pass a context with a different
            `identity`.
        name: For `LAYOUT`, the entry's config name (wins over `a.n`).

    Returns:
        The segment diff.
    """
    ctx_a = ctx_a or DiffContext(label="a")
    ctx_b = ctx_b or ctx_a
    # An offset belongs to the look unless the layout entry sets a nonzero one.
    layout_owns_of = kind is DiffKind.LAYOUT and bool(a.of)
    if kind is DiffKind.LAYOUT:
        entry_name = name if name is not None else a.n
        a = Segment(**{k: v for k, v in layout_command_fields(entry_name, a).items()}, id=a.id)
    cross = (
        kind is DiffKind.LOOK
        and ctx_a.identity is not None
        and ctx_b.identity is not None
        and ctx_a.identity != ctx_b.identity
    )
    is_matrix = ctx_a.is_matrix or ctx_b.is_matrix
    records: list[FieldDiff] = []
    same_effect, fx_reason = _same_effect(a, b, ctx_a, ctx_b, cross)
    rel_b = effect_relevance(ctx_b.effects.get(b.fx) if isinstance(b.fx, int) else None, b.fx)
    if same_effect is False:
        # Different effects: gate on b's effect alone (changes it uses become INFO).
        relevance = rel_b
    else:
        relevance = _union_relevance(
            effect_relevance(ctx_a.effects.get(a.fx) if isinstance(a.fx, int) else None, a.fx),
            rel_b,
        )

    for fname, rule in FIELD_RULES.items():
        base_verdict = rule.verdict_for(kind)
        if base_verdict is None:
            continue
        if rule.matrix_only and not is_matrix:
            continue
        va, vb = getattr(a, fname), getattr(b, fname)
        if kind is DiffKind.LAYOUT and va is None:
            continue  # the entry didn't author it (2D fields, set)
        if fname == "col":
            records.extend(_diff_colors(a, b, base_verdict, ctx_a, ctx_b, same_effect, relevance))
            continue
        na, nb = _normalize(fname, va, a, ctx_a, kind, b, ctx_b), _normalize(fname, vb, b, ctx_b, kind, a, ctx_a)
        if fname == "fx":
            rec = _diff_fx(na, nb, base_verdict, ctx_a, ctx_b, cross, fx_reason)
            if rec:
                records.append(rec)
            continue
        if fname == "pal":
            rec = _diff_pal(na, nb, base_verdict, a, b, ctx_a, ctx_b, cross, same_effect, relevance)
            if rec:
                records.append(rec)
            continue
        if na == nb:
            continue
        if rule.gate is not None:  # dormant beats unresolvable/not-reported
            gated, why = _gate(rule.gate, fname, base_verdict, a, b, ctx_a, ctx_b, same_effect, relevance)
            if gated is Verdict.IGNORE:
                records.append(FieldDiff(fname, rule.category, gated, na, nb, why))
                continue
        verdict, reason = base_verdict, ""
        if isinstance(na, _Unresolvable) or isinstance(nb, _Unresolvable):
            u = na if isinstance(na, _Unresolvable) else nb
            records.append(FieldDiff(fname, rule.category, Verdict.UNRESOLVED, na, nb, u.why))
            continue
        if na is None or nb is None:
            missing = ctx_a.label if na is None else ctx_b.label
            if fname == "bm":
                # bm is only parsed/reported on 16.0+; absent == 0 (normal).
                other = nb if na is None else na
                if other in (None, 0):
                    continue
                records.append(FieldDiff(
                    fname, rule.category, Verdict.INFO, na, nb,
                    f"blend modes need WLED 16+; {missing} doesn't report bm (ignores it)",
                ))
                continue
            records.append(FieldDiff(fname, rule.category, Verdict.INFO, na, nb, f"not reported by {missing}"))
            continue
        if fname == "n":
            verdict, reason = _name_verdict(na, nb, base_verdict, kind, ctx_a, ctx_b)
            if verdict is None:
                continue
        elif rule.gate is not None:
            verdict, reason = _gate(rule.gate, fname, base_verdict, a, b, ctx_a, ctx_b, same_effect, relevance)
        elif fname == "of" and kind is DiffKind.LAYOUT and not layout_owns_of:
            verdict, reason = Verdict.INFO, "an offset set by the look; the layout doesn't set one"
        elif fname == "of" and kind is DiffKind.LOOK and _length(a) != _length(b):
            verdict, reason = Verdict.INFO, "segment lengths differ, so offsets aren't comparable"
        elif fname == "bri" and kind is DiffKind.LOOK:
            reason = "segment bri is per-location tuning, not part of a look"
        elif rule.category is Category.GEOMETRY and kind is DiffKind.LIVE:
            reason = "geometry changed -- no longer the same segment"
        records.append(FieldDiff(fname, rule.category, verdict, na, nb, reason))

    return SegmentDiff(kind, tuple(records), ctx_a.label, ctx_b.label)


def _length(seg: Segment) -> Optional[int]:
    """Return a segment's length from `start`/`stop`, else its `len`."""
    if isinstance(seg.start, int) and isinstance(seg.stop, int):
        return seg.stop - seg.start
    return seg.len


def _normalize(fname: str, v: Any, seg: Segment, ctx: DiffContext, kind: DiffKind,
               other: Segment, other_ctx: DiffContext) -> Any:
    """Normalize one field value the way the firmware would store it."""
    if v is None:
        if fname == "n":
            return ""  # WLED omits n when unset (live), "" in presets
        return None
    if fname in ("fx", "pal", "sx", "ix", "bri") and isinstance(v, str):
        return _Unresolvable(v, "a step/random sentinel, resolved by firmware")
    if fname == "of":
        return _norm_offset(v, seg.start, seg.stop)
    if fname == "grp":
        return 1 if v == 0 else v
    if fname == "spc" and seg.grp == 0:
        return 0
    if fname == "stop" and isinstance(v, int) and ctx.led_count is not None:
        return min(v, ctx.led_count)
    if fname == "c3":
        return _clamp(v, 0, 31)
    if fname == "si":
        v16 = ctx.version is None or ctx.version >= (0, 15, 0)
        return _clamp(v, 0, 3 if v16 else 1)
    if fname == "cct" and isinstance(v, int) and v > 255:
        return (min(max(v, 1900), 10091) - 1900) >> 5  # setCCT(): kelvin -> 0-255
    if fname == "n" and isinstance(v, str):
        # the side that authored it gets truncated the way the OTHER side's
        # firmware would store it
        limit = other_ctx.name_max_len if kind is DiffKind.LAYOUT else None
        return v[:limit] if limit else v
    return v


def _name_verdict(na: str, nb: str, base: Verdict, kind: DiffKind,
                  ctx_a: DiffContext, ctx_b: DiffContext) -> tuple[Optional[Verdict], str]:
    """Return the verdict and reason for a segment name difference."""
    if kind is DiffKind.LAYOUT:
        if nb == "":
            return base, (
                "name cleared on the device -- WLED clears n when start/stop "
                "change without a name (a geometry edit outside set_layout()); "
                "the next set_layout() rewrites it"
            )
        return base, "renamed on the device; the CFG name wins on the next set_layout()"
    if kind is DiffKind.LOOK:
        return base, "segment names are per-device labels"
    return base, "renamed"


def _same_effect(a: Segment, b: Segment, ctx_a: DiffContext, ctx_b: DiffContext,
                 cross: bool) -> tuple[Optional[bool], str]:
    """Return `(same_effect, reason)`; `same_effect` is `None` if unknown.

    Cross-device comparisons match by effect name, since ids differ
    across firmware versions.
    """
    if a.fx is None or b.fx is None or isinstance(a.fx, str) or isinstance(b.fx, str):
        return None, "effect unknown on one side"
    if not cross:
        return a.fx == b.fx, ""
    na, nb = ctx_a.effect_name(a.fx), ctx_b.effect_name(b.fx)
    if na is None or nb is None:
        return None, "effect id has no name on " + (ctx_a.label if na is None else ctx_b.label)
    return na == nb, ""


def _diff_fx(na: Any, nb: Any, base: Verdict, ctx_a: DiffContext, ctx_b: DiffContext,
             cross: bool, fx_reason: str) -> Optional[FieldDiff]:
    """Compare effect ids (by name when cross-device)."""
    if isinstance(na, _Unresolvable) or isinstance(nb, _Unresolvable):
        u = na if isinstance(na, _Unresolvable) else nb
        return FieldDiff("fx", Category.APPEARANCE, Verdict.UNRESOLVED, na, nb, u.why)
    if na is None or nb is None:
        if na == nb:
            return None
        return FieldDiff("fx", Category.APPEARANCE, Verdict.INFO, na, nb,
                         f"not reported by {ctx_a.label if na is None else ctx_b.label}")
    if not cross:
        if na == nb:
            return None
        ea, eb = ctx_a.effect_name(na), ctx_b.effect_name(nb)
        reason = f"{ea} -> {eb}" if ea and eb else ""
        return FieldDiff("fx", Category.APPEARANCE, base, na, nb, reason)
    ea, eb = ctx_a.effect_name(na), ctx_b.effect_name(nb)
    if ea is None or eb is None:
        return FieldDiff("fx", Category.APPEARANCE, Verdict.UNRESOLVED, na, nb,
                         fx_reason + " -- effect ids aren't portable across firmware versions")
    if ea == eb:
        return None  # same effect by name, whatever the ids
    return FieldDiff("fx", Category.APPEARANCE, base, na, nb, f"{ea!r} vs {eb!r} (compared by name)")


def _gate(gate: str, fname: str, base: Verdict, a: Segment, b: Segment,
          ctx_a: DiffContext, ctx_b: DiffContext, same_effect: Optional[bool],
          relevance: Optional[EffectRelevance]) -> tuple[Verdict, str]:
    """Apply a `FieldRule.gate` check; returns `(verdict, reason)`."""
    if gate in ("param", "audio"):
        if same_effect is False:
            if relevance is None:
                used = False  # _changed_with_effect() reports unknown relevance itself
            elif gate == "param":
                used = fname in relevance.params
            else:
                used = relevance.audio is not False
            return _changed_with_effect(used, relevance)
        if relevance is None:
            return base, "effect metadata unavailable -- relevance unknown"
        if gate == "param":
            if fname in relevance.params:
                return base, "" if relevance.declared else "effect declares no metadata; UI shows this control"
            return Verdict.IGNORE, "the active effect doesn't use this parameter"
        if relevance.audio is None:
            return base, "effect declares no metadata -- audio relevance unknown"
        if relevance.audio:
            return base, ""
        return Verdict.IGNORE, "not an audio-reactive effect"
    if gate == "cct":
        cap = _cap_both(a, b, ctx_a, ctx_b, LC_CCT)
        if cap is False:
            return Verdict.IGNORE, "segment has no CCT capability (lc)"
        return base, "" if cap else "CCT capability unknown (no lc)"
    return base, ""


def _changed_with_effect(used_by_b: bool, relevance: Optional[EffectRelevance]) -> tuple[Verdict, str]:
    """Return the verdict for an effect-relative field after an effect change.

    `INFO` if side b's effect uses the field (or that's unknown),
    `IGNORE` if it positively doesn't.
    """
    if relevance is None:
        return Verdict.INFO, "changed along with the effect (new effect's metadata unavailable)"
    if used_by_b:
        return Verdict.INFO, "changed along with the effect"
    return Verdict.IGNORE, "effect changed, and the new effect doesn't use this"


def _cap_both(a: Segment, b: Segment, ctx_a: DiffContext, ctx_b: DiffContext, bit: int) -> Optional[bool]:
    """Combine both sides' knowledge of a capability bit.

    Returns:
        `True` if either side has it, `False` if a side positively lacks
        it and neither has it, else `None`.
    """
    caps = [ctx_a.capability(a, bit), ctx_b.capability(b, bit)]
    if any(c is True for c in caps):
        return True
    if any(c is False for c in caps):
        return False
    return None


def _diff_pal(na: Any, nb: Any, base: Verdict, a: Segment, b: Segment,
              ctx_a: DiffContext, ctx_b: DiffContext, cross: bool,
              same_effect: Optional[bool], relevance: Optional[EffectRelevance]) -> Optional[FieldDiff]:
    """Compare palette ids, gated on RGB capability and effect relevance."""
    cat = Category.APPEARANCE
    if isinstance(na, _Unresolvable) or isinstance(nb, _Unresolvable):
        u = na if isinstance(na, _Unresolvable) else nb
        return FieldDiff("pal", cat, Verdict.UNRESOLVED, na, nb, u.why)
    if na is None or nb is None:
        if na == nb:
            return None
        return FieldDiff("pal", cat, Verdict.INFO, na, nb,
                         f"not reported by {ctx_a.label if na is None else ctx_b.label}")
    if not cross and na == nb:
        return None
    # relevance first: a dormant palette never matters, whatever its identity
    if _cap_both(a, b, ctx_a, ctx_b, LC_RGB) is False:
        if na == nb:
            return None
        return FieldDiff("pal", cat, Verdict.IGNORE, na, nb, "segment has no RGB (lc); WLED ignores pal")
    if same_effect is False:
        if na == nb:
            return None
        verdict, why = _changed_with_effect(relevance is not None and relevance.palette, relevance)
        return FieldDiff("pal", cat, verdict, na, nb, why)
    reason = ""
    if relevance is None:
        reason = "effect metadata unavailable -- palette relevance unknown"
    elif not relevance.palette:
        if na == nb:
            return None
        return FieldDiff("pal", cat, Verdict.IGNORE, na, nb, "the active effect doesn't use a palette")
    if not cross:
        return FieldDiff("pal", cat, base, na, nb, reason)
    return _diff_pal_cross(na, nb, base, ctx_a, ctx_b, reason)


def _diff_pal_cross(na: int, nb: int, base: Verdict, ctx_a: DiffContext,
                    ctx_b: DiffContext, reason: str) -> Optional[FieldDiff]:
    """Compare palettes across devices.

    Built-ins compare by id (0-70 are identical across firmware versions;
    71 is 16.0+ only). Custom and usermod palettes compare through
    `DiffContext.palette_identity` when both sides have one, and are
    `UNRESOLVED` otherwise.
    """
    cat = Category.APPEARANCE
    ka, kb = ctx_a.palette_kind(na), ctx_b.palette_kind(nb)
    mutable = ("custom", "usermod")
    if ka == "builtin" and kb == "builtin":
        return None if na == nb else FieldDiff("pal", cat, base, na, nb, reason)
    if ka is None or kb is None:  # classification unknown on a side
        if na == nb:
            return None
        return FieldDiff("pal", cat, base, na, nb, reason or "palette classification unknown on one side")
    if ka == "builtin" or kb == "builtin":  # one built-in, one custom
        if na == nb:
            not_builtin = ctx_a.label if ka != "builtin" else ctx_b.label
            return FieldDiff("pal", cat, Verdict.UNRESOLVED, na, nb,
                             f"palette {na} is built-in on one side but not on {not_builtin} (e.g. 71 is 16.0+ only)")
        return FieldDiff("pal", cat, base, na, nb, "built-in vs custom palette")
    assert ka in mutable and kb in mutable
    if ctx_a.palette_identity is not None and ctx_b.palette_identity is not None:
        ia, ib = ctx_a.palette_identity(na), ctx_b.palette_identity(nb)
        if ia is not None and ib is not None:
            if ia == ib:
                return None
            return FieldDiff("pal", cat, base, na, nb, "custom palettes differ by content identity")
    return FieldDiff("pal", cat, Verdict.UNRESOLVED, na, nb,
                     "no cross-device identity available for this custom/usermod palette")


def _diff_colors(a: Segment, b: Segment, base: Verdict, ctx_a: DiffContext, ctx_b: DiffContext,
                 same_effect: Optional[bool], relevance: Optional[EffectRelevance]) -> list[FieldDiff]:
    """Compare the three color slots, one record per differing slot."""
    ca, cb = a.col, b.col
    if ca is None and cb is None:
        return []
    out: list[FieldDiff] = []
    cap = _cap_both(a, b, ctx_a, ctx_b, LC_RGB | LC_WHITE)
    # After an effect change only side b's palette renders; otherwise either side's may.
    pals = [b.pal] if same_effect is False else [a.pal, b.pal]
    pal_slots = {
        i: pal for pal in pals if isinstance(pal, int) for i in PALETTE_COLOR_SLOTS.get(pal, ())
    } if relevance is not None and relevance.palette else {}
    for i in range(3):
        va = _norm_color_slot(ca[i]) if isinstance(ca, (list, tuple)) and i < len(ca) else None
        vb = _norm_color_slot(cb[i]) if isinstance(cb, (list, tuple)) and i < len(cb) else None
        if _colors_equal(va, vb):
            continue
        fname = f"col[{i}]"
        verdict, why = _color_slot_gate(i, base, cap, same_effect, relevance, pal_slots.get(i))
        if verdict is Verdict.IGNORE:  # dormant beats unresolvable/not-reported
            out.append(FieldDiff(fname, Category.APPEARANCE, verdict, va, vb, why))
            continue
        if isinstance(va, _Unresolvable) or isinstance(vb, _Unresolvable):
            u = va if isinstance(va, _Unresolvable) else vb
            out.append(FieldDiff(fname, Category.APPEARANCE, Verdict.UNRESOLVED, va, vb, u.why))
            continue
        if va is None or vb is None:
            if ca is None or cb is None:
                missing = ctx_a.label if ca is None else ctx_b.label
                verdict, why = Verdict.INFO, f"not reported by {missing}"
            else:
                why = "slot missing on one side"
        out.append(FieldDiff(fname, Category.APPEARANCE, verdict, va, vb, why))
    return out


def _color_slot_gate(i: int, base: Verdict, cap: Optional[bool], same_effect: Optional[bool],
                     relevance: Optional[EffectRelevance], palette: Optional[int] = None) -> tuple[Verdict, str]:
    """Gate one color slot on capability, effect use and palette use.

    `palette` is the color-built palette that draws from the slot, if any.
    """
    if cap is False:
        return Verdict.IGNORE, "segment has neither RGB nor white (lc); WLED ignores col"
    if same_effect is False:
        used = relevance is not None and (i in relevance.colors or palette is not None)
        return _changed_with_effect(used, relevance)
    if relevance is None:
        return base, "effect metadata unavailable -- slot relevance unknown"
    if i in relevance.colors:
        return base, "" if relevance.declared else "effect declares no metadata; UI shows this slot"
    if palette is not None:
        return base, f"palette {palette} is built from this slot"
    return Verdict.IGNORE, "the active effect doesn't use this colour slot"


# --- state-level ---------------------------------------------------------------


@dataclass(frozen=True)
class StateDiff:
    """A whole-state comparison: state fields plus per-segment diffs."""

    kind: DiffKind
    """The context the comparison was made in."""
    state: tuple[FieldDiff, ...]
    """Differences on top-level `State` fields (see `STATE_RULES`)."""
    segments: dict[int, SegmentDiff]
    """One diff per segment id present on both sides."""
    added: tuple[int, ...]
    """Segment ids only on side b."""
    removed: tuple[int, ...]
    """Segment ids only on side a."""
    label_a: str = "a"
    """Report label for side a."""
    label_b: str = "b"
    """Report label for side b."""

    @property
    def equal(self) -> bool:
        """Whether nothing counted differs and no segment was added/removed."""
        return (
            not self.added
            and not self.removed
            and not any(_counts(r) for r in self.state)
            and all(d.equal for d in self.segments.values())
        )

    @property
    def worst(self) -> Optional[Verdict]:
        """The most severe verdict; at least `DRIFT` if segments changed."""
        records = list(self.state) + [r for d in self.segments.values() for r in d.records]
        w = _worst(records)
        if (self.added or self.removed) and (w is None or w.severity < Verdict.DRIFT.severity):
            return Verdict.DRIFT
        return w

    def summary(self, include_ignored: bool = False, names: Optional[Mapping[int, str]] = None) -> str:
        """Render the diff as text.

        Args:
            include_ignored: Whether to include `IGNORE` records.
            names: Optional `{segment_id: name}` to label segments.

        Returns:
            A multi-line summary.
        """
        lines = [f"{self.label_a} -> {self.label_b} ({self.kind.value})"]
        for r in self.state:
            if include_ignored or r.verdict is not Verdict.IGNORE:
                lines.append(f"  state.{r}")
        for sid, d in sorted(self.segments.items()):
            rows = d.records if include_ignored else d.significant
            if rows:
                label = f"seg {sid}" + (f" ({names[sid]})" if names and sid in names else "")
                lines.append(f"  {label}:")
                lines.extend(f"    {r}" for r in rows)
        if self.added:
            lines.append(f"  segments only on {self.label_b}: {list(self.added)}")
        if self.removed:
            lines.append(f"  segments only on {self.label_a}: {list(self.removed)}")
        if len(lines) == 1:
            lines.append("  (no differences)")
        return "\n".join(lines)


def diff_states(
    a: Union[State, dict],
    b: Union[State, dict],
    kind: DiffKind = DiffKind.LIVE,
    ctx_a: Optional[DiffContext] = None,
    ctx_b: Optional[DiffContext] = None,
) -> StateDiff:
    """Compare two whole states; segments are paired by id.

    Args:
        a: Side a, as a `State` or a `todict()`-shaped dict (e.g. a
            `Device.snapshot()` or `state_history` entry).
        b: Side b, in either form.
        kind: The comparison context.
        ctx_a: Side a's context. Defaults to an empty one.
        ctx_b: Side b's context. Defaults to `ctx_a`.

    Returns:
        The state diff.
    """
    a = a if isinstance(a, State) else State.from_json(dict(a))
    b = b if isinstance(b, State) else State.from_json(dict(b))
    ctx_a = ctx_a or DiffContext(label="a")
    ctx_b = ctx_b or ctx_a
    state_records: list[FieldDiff] = []
    for fname, verdicts in STATE_RULES.items():
        verdict = verdicts.get(kind)
        if verdict is None:
            continue
        va, vb = getattr(a, fname), getattr(b, fname)
        if va == vb:
            continue
        if va is None or vb is None:
            missing = ctx_a.label if va is None else ctx_b.label
            state_records.append(FieldDiff(fname, Category.STATE, Verdict.INFO, va, vb, f"not reported by {missing}"))
            continue
        state_records.append(FieldDiff(fname, Category.STATE, verdict, va, vb))
    segs_a = {s.id: s for s in (a.seg or [])}
    segs_b = {s.id: s for s in (b.seg or [])}
    segments = {
        sid: diff_segments(segs_a[sid], segs_b[sid], kind, ctx_a, ctx_b)
        for sid in sorted(segs_a.keys() & segs_b.keys())
    }
    return StateDiff(
        kind,
        tuple(state_records),
        segments,
        added=tuple(sorted(segs_b.keys() - segs_a.keys())),
        removed=tuple(sorted(segs_a.keys() - segs_b.keys())),
        label_a=ctx_a.label,
        label_b=ctx_b.label,
    )


# --- layout drift (Installation.layout_drift()'s report) ------------------------


@dataclass
class LayoutDriftReport:
    """Whether one controller's live segments still match its layout.

    Also reports whether the config changed since that layout was
    applied. Built by `Installation.layout_drift()`; read-only.
    """

    ctrl_name: str
    """The controller."""
    layout_name: Optional[str]
    """The layout compared against, or `None` if none was chosen."""
    source: str
    """How the layout was chosen.

    `"active"` (applied this session), `"stored"` (last applied, from the
    device-facts store), `"explicit"` (named by the caller), `"inferred"`
    (best geometry match), `"unmatched"` (nothing matches) or `"none"` (no
    layouts registered).
    """
    segments: dict[str, SegmentDiff] = field(default_factory=dict)
    """`LAYOUT` diff per entry name, against the live segment at its id."""
    missing: list[str] = field(default_factory=list)
    """Entry names with no live segment at their id."""
    extra: list[Segment] = field(default_factory=list)
    """Live segments whose id isn't in the layout (`set_layout()` deletes)."""
    candidates: list[tuple[str, int, int]] = field(default_factory=list)
    """Ranked `(layout, geometry_mismatches, other_diffs)` when inferred."""
    notes: list[str] = field(default_factory=list)
    """Human-readable notes explaining the comparison."""
    error: Optional[BaseException] = None
    """The fetch error, if the controller couldn't be reached."""
    reference: str = "cfg"
    """What live segments were compared against.

    `"applied"` (the structure last pushed, so `segments`/`missing`/
    `extra` are pure device drift) or `"cfg"` (the current config layout).
    """
    applied_at: Optional[str] = None
    """When the reference layout was applied (with `reference="applied"`)."""
    cfg_changes: dict[str, tuple[FieldDiff, ...]] = field(default_factory=dict)
    """Per entry name, how the config differs from what was applied.

    Only with `reference="applied"`; each record is applied (a) vs
    config (b).
    """
    cfg_added: list[str] = field(default_factory=list)
    """Entries added to the config layout since it was applied."""
    cfg_removed: list[str] = field(default_factory=list)
    """Entries removed from the config layout since it was applied."""
    layout_in_cfg: bool = True
    """`False` if the applied layout was since renamed or removed."""

    @property
    def device_drift(self) -> bool:
        """Whether live segments differ from the reference."""
        return bool(self.missing or self.extra or any(not d.equal for d in self.segments.values()))

    @property
    def cfg_edited(self) -> bool:
        """Whether the config layout changed or vanished since applied."""
        return bool(self.cfg_changes or self.cfg_added or self.cfg_removed or not self.layout_in_cfg)

    @property
    def matches(self) -> bool:
        """Whether live matches the current config layout exactly.

        No device drift and no config edit since applied, so a
        `set_layout()` would change nothing structural the layout owns (it
        still resets offsets set by the look). `INFO` rows never count.
        """
        return (
            self.error is None
            and self.layout_name is not None
            and not self.device_drift
            and not self.cfg_edited
        )

    @property
    def drift(self) -> list[tuple[str, FieldDiff]]:
        """Every significant record, as `(entry_name, record)` pairs."""
        return [(n, r) for n, d in self.segments.items() for r in d.significant]

    def _status(self) -> str:
        if self.matches:
            return "matches"
        if not self.cfg_edited:
            return "DRIFT"
        edit = "layout no longer in the CFG" if not self.layout_in_cfg else "CFG edited since applied"
        if self.device_drift:
            return f"DRIFT, and {edit}"
        return f"matches what was applied; {edit}"

    def summary(self) -> str:
        """Render the report as text.

        Returns:
            A multi-line summary, starting with the controller and status.
        """
        head = f"{self.ctrl_name}: "
        if self.error is not None:
            return head + f"could not fetch live state ({type(self.error).__name__}: {self.error})"
        if self.layout_name is None:
            head += {"none": "no layouts registered", "unmatched": "live geometry matches no registered layout"}.get(
                self.source, "no layout"
            )
        else:
            head += f"layout {self.layout_name!r} ({self.source}) -- " + self._status()
        lines = [head]
        lines.extend(f"  note: {n}" for n in self.notes)
        vs = "applied" if self.reference == "applied" else "CFG"
        for name, d in self.segments.items():
            if d.significant:
                lines.append(f"  {name}:")
                lines.extend(f"    {r}" for r in d.significant)
        if self.missing:
            lines.append(f"  missing on device (no live segment at their id; {vs} layout): {self.missing}")
        if self.extra:
            lines.append(
                "  extra live segments (not in the layout; set_layout() would delete them): "
                + ", ".join(f"id {s.id} [{s.start}-{s.stop})" + (f" {s.n!r}" if s.n else "") for s in self.extra)
            )
        if self.cfg_changes or self.cfg_added or self.cfg_removed:
            lines.append("  CFG edits since applied (applied -> CFG; the next set_layout() sends these):")
            for name, recs in self.cfg_changes.items():
                lines.append(f"    {name}: " + "; ".join(f"{r.field} {r.a!r} -> {r.b!r}" for r in recs))
            if self.cfg_added:
                lines.append(f"    added to the layout: {self.cfg_added}")
            if self.cfg_removed:
                lines.append(f"    removed from the layout: {self.cfg_removed}")
        if self.candidates and self.source in ("inferred", "unmatched"):
            lines.append(
                "  candidates (layout, geometry mismatches, other differences): "
                + ", ".join(f"{n} ({g}, {o})" for n, g, o in self.candidates)
            )
        return "\n".join(lines)

    def __str__(self) -> str:
        """Return `summary()`."""
        return self.summary()

    def _repr_pretty_(self, p, cycle) -> None:
        """Display as `summary()` in IPython/Jupyter."""
        p.text(self.summary())


class LayoutDriftReports(dict):
    """`{ctrl_name: LayoutDriftReport}`, displayed as the summaries.

    What `Installation.layout_drift()` returns. A plain dict otherwise:
    `print()` it, or leave it as a notebook cell's last expression, to see
    every controller's `summary()`.
    """

    def __str__(self) -> str:
        """Return every report's `summary()`, one per controller."""
        return "\n".join(r.summary() for r in self.values())

    def _repr_pretty_(self, p, cycle) -> None:
        """Display as the summaries in IPython/Jupyter."""
        p.text(str(self))


def _entry_field_order(keys: Iterable[str]) -> list[str]:
    """Sort field names into `id` + `FIELD_RULES` order, unknowns last."""
    order = ["id"] + list(FIELD_RULES)
    return sorted(keys, key=lambda k: (order.index(k) if k in order else len(order), k))


def layout_entries_changes(
    applied: Iterable[Mapping[str, Any]],
    entries: list,
) -> tuple[dict[str, tuple[FieldDiff, ...]], list[str], list[str]]:
    """Report what the next `set_layout()` would send differently.

    Both sides are exactly what `set_layout()` sends, so this is plain
    per-field equality with no firmware normalization. Entries are paired
    by segment id; a renamed entry shows up as an `n` change.

    Args:
        applied: The pushed structure, `{"id": ...,
            **layout_command_fields()}` per entry, as recorded in the
            device-facts store.
        entries: The current config layout, `(name, Segment[, tags])`.

    Returns:
        `(changes, added, removed)`: one `DRIFT` record per changed field
        keyed by config entry name (a = applied, b = config), entry names
        only in the config, and entry names only in the applied layout.
    """
    applied_by_id = {e["id"]: dict(e) for e in applied}
    cfg_by_id: dict[int, dict] = {}
    for entry in entries:
        name, seg = entry[0], entry[1]
        cfg_by_id[seg.id] = {"id": seg.id, **layout_command_fields(name, seg)}
    changes: dict[str, tuple[FieldDiff, ...]] = {}
    for sid in sorted(applied_by_id.keys() & cfg_by_id.keys()):
        a, b = applied_by_id[sid], cfg_by_id[sid]
        records = []
        for k in _entry_field_order(a.keys() | b.keys()):
            if a.get(k) != b.get(k):
                rule = FIELD_RULES.get(k)
                category = rule.category if rule is not None else Category.STRUCTURAL
                records.append(FieldDiff(k, category, Verdict.DRIFT, a.get(k), b.get(k), "CFG edited since applied"))
        if records:
            changes[b["n"]] = tuple(records)
    added = [cfg_by_id[i]["n"] for i in sorted(cfg_by_id.keys() - applied_by_id.keys())]
    removed = [applied_by_id[i].get("n") or f"id {i}" for i in sorted(applied_by_id.keys() - cfg_by_id.keys())]
    return changes, added, removed


def compare_layout(
    entries: list,
    live: list[Segment],
    ctx: Optional[DiffContext] = None,
) -> tuple[dict[str, SegmentDiff], list[str], list[Segment]]:
    """Pair layout entries with live segments by id and diff each pair.

    Args:
        entries: The layout, `(name, Segment[, tags])`.
        live: The live segments.
        ctx: The device's context.

    Returns:
        `(diffs, missing, extra)`: a `LAYOUT` diff per entry name, entry
        names with no live segment at their id, and live segments whose
        id isn't in the layout.
    """
    live_by_id = {s.id: s for s in live}
    diffs: dict[str, SegmentDiff] = {}
    missing: list[str] = []
    layout_ids = set()
    for entry in entries:
        name, seg = entry[0], entry[1]
        layout_ids.add(seg.id)
        target = live_by_id.get(seg.id)
        if target is None:
            missing.append(name)
            continue
        diffs[name] = diff_segments(seg, target, DiffKind.LAYOUT, ctx, name=name)
    extra = [s for s in live if s.id not in layout_ids]
    return diffs, missing, extra


def geometry_mismatches(diffs: Mapping[str, SegmentDiff], missing: list, extra: list) -> int:
    """Count geometry differences in a `compare_layout()` result.

    Args:
        diffs: Per-entry diffs.
        missing: Entry names with no live segment.
        extra: Live segments not in the layout.

    Returns:
        Missing plus extra segments plus geometry records.
    """
    return (
        len(missing)
        + len(extra)
        + sum(1 for d in diffs.values() for r in d.records if r.category is Category.GEOMETRY)
    )
