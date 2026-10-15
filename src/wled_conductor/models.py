"""Typed mirrors of the WLED JSON API's `state` and `state.seg[]` objects.

Also holds the palette models (`Palette`, `StateDefinedPalette`,
`DevicePalettes`) and the read-only `Bus` mirror of `/json/cfg`'s
`hw.led.ins[]`.

`Segment` and `State` track which fields were changed locally, so
`tocommand()` emits a minimal diff instead of the whole state. This is what
lets `Device.update()` avoid clobbering fields it doesn't know about.

Construction goes through `State.from_json()` / `Segment.from_json()`,
which drop (and warn about) fields the firmware sends that aren't modeled
yet, so a firmware update that adds a field degrades to a warning instead
of breaking every connection. The warning is a safety net, not a
substitute for keeping the field lists current.

Field names are WLED's JSON wire keys. Field semantics follow
https://kno.wled.ge/interfaces/json-api/ and WLED firmware source
(v0.14.0, v0.14.4, v0.15.0, v16.0.1).
"""

from __future__ import annotations

import warnings
from dataclasses import asdict, dataclass, field
from dataclasses import fields as dataclass_fields
from itertools import combinations
from typing import Any, Optional, Union
from wled_conductor.colors import ColorUtils, PaletteColor
from wled_conductor.const import PaletteConstants as PC


def _parse_wled_version(ver: Optional[str]) -> Optional[tuple[int, int, int]]:
    """Parse a WLED `info.ver` string into a comparable tuple.

    Args:
        ver: A version string such as `"0.14.0"`, `"16.0.1"`, or a
            `"-b1"`-suffixed build.

    Returns:
        A `(major, minor, patch)` tuple, or `None` if `ver` is missing or
        unparseable.
    """
    # Keep in sync with wled_fleet_probe.py (the hardware-validated copy).
    if not ver:
        return None
    try:
        parts = [int(p) for p in ver.split("-")[0].split(".")[:3]]
    except ValueError:
        return None
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def _is_v16_plus(version: Optional[tuple[int, int, int]]) -> bool:
    """Return whether a firmware version uses the 16.0.0+ palette id layout.

    An unknown version counts as 16+, so a device whose `info.ver` happens
    to be missing isn't silently given the pre-16 id layout.

    Args:
        version: A parsed `(major, minor, patch)` tuple, or `None`.

    Returns:
        `True` for 16.0.0+ or an unknown version, `False` otherwise.
    """
    return version is None or version >= PC.CUSTOM_PALETTE_ID_CHANGE_VERSION


def _classify_mutable_palette_ids(
    cpalcount: Optional[int],
    umpalcount: Optional[int],
    version: Optional[tuple[int, int, int]],
) -> dict[int, str]:
    """Map every custom/usermod palette id a device has to its type.

    Mirrors python-wled's `_build_custom_palettes` /
    `_build_usermod_palettes`. Before 16.0.0, custom palettes count down
    from 255 and there is no separate usermod range. On 16.0.0+ (or an
    unknown version), customs count down from 200 and usermods separately
    count down from 255, capped at 55 regardless of `umpalcount`.

    Args:
        cpalcount: The device's `info.cpalcount`.
        umpalcount: The device's `info.umpalcount`.
        version: The parsed firmware version, or `None` if unknown.

    Returns:
        `{palette_id: ptype}`, where `ptype` is `"custom"` or `"usermod"`.
    """
    is_v16_plus = _is_v16_plus(version)
    custom_base = PC.WLED_CUSTOM_PALETTE_ID_BASE if is_v16_plus else PC.WLED_CUSTOM_PALETTE_ID_BASE_LEGACY
    ids: dict[int, str] = {custom_base - i: "custom" for i in range(cpalcount or 0)}
    if is_v16_plus:
        for i in range(min(umpalcount or 0, PC.WLED_USERMOD_PALETTE_MAX_COUNT)):
            ids[PC.WLED_USERMOD_PALETTE_ID_BASE - i] = "usermod"
    return ids


def _known_field_names(cls) -> set[str]:
    """Return the dataclass field names of `cls`."""
    return {f.name for f in dataclass_fields(cls)}


def _split_known_unknown(cls, data: dict) -> tuple[dict, dict]:
    """Split a raw JSON dict into fields `cls` models and fields it doesn't.

    Args:
        cls: The dataclass to check field names against.
        data: The raw JSON object.

    Returns:
        A `(recognized, unknown)` pair of dicts.
    """
    known = _known_field_names(cls)
    recognized = {k: v for k, v in data.items() if k in known}
    unknown = {k: v for k, v in data.items() if k not in known}
    return recognized, unknown


def _warn_unknown(cls, unknown: dict) -> None:
    """Warn that a JSON object carried fields `cls` doesn't model."""
    warnings.warn(
        f"wled_conductor: {cls.__name__} JSON contained fields it doesn't "
        f"model yet: {sorted(unknown)}. They were dropped (available on "
        f"`._unknown`) rather than crashing -- consider extending "
        f"{cls.__name__} in wled_conductor/models.py to track them, "
        f"especially after a WLED firmware update.",
        stacklevel=3,
    )


@dataclass
class Segment:
    """One WLED segment (`state.seg[i]`).

    Every field is optional and defaults to `None`; only fields changed
    since the last command are emitted by `tocommand()`, so a partial
    update never overwrites fields the caller didn't touch.

    Each field's docstring notes how the structured diff treats it: its
    category and its verdict per context (layout / look / live), as
    defined in `segment_diff.FIELD_RULES`. Fields marked write-only are
    commands that WLED never reports back and the diff never compares.
    """

    id: Optional[int] = field(default=None)
    """Zero-indexed segment ID (0 to maxseg-1).

    May be omitted on write; WLED then infers it from list position.
    Writing an id at or past the current count appends, so ids are always
    compacted, never sparse. Always included in `tocommand()` output once
    anything changed, since WLED needs it to target a partial update.
    Diff: the key segments are paired by, not compared as a field.
    """
    start: Optional[int] = field(default=None)
    """LED index the segment starts at (0 to count-1).

    Changing `start`/`stop` without sending `n` in the same command clears
    the segment's name. Diff: geometry; layout drift, look n/a, live block.
    """
    stop: Optional[int] = field(default=None)
    """LED index the segment stops at, exclusive (0 to count).

    `stop=0` deletes the segment. Firmware clamps it to the strip length.
    Diff: geometry; layout drift, look n/a, live block.
    """
    startY: Optional[int] = field(default=None)
    """Start row from the top-left of a 2D matrix (0 to width).

    Since WLED 0.14.0. Only serialized on a matrix. Diff: geometry (matrix
    only); layout drift, look n/a, live block.
    """
    stopY: Optional[int] = field(default=None)
    """Stop row from the top-left of a 2D matrix (1 to height).

    Since WLED 0.14.0. Only serialized on a matrix. Diff: geometry (matrix
    only); layout drift, look n/a, live block.
    """
    len: Optional[int] = field(default=None)
    """Segment length, `stop - start` (0 to count).

    Derived; a write-side alternative to `stop`. Not saved into presets.
    Diff: never compared (`start`/`stop` are).
    """
    grp: Optional[int] = field(default=None)
    """Grouping: consecutive LEDs lit with the same color (0-255).

    Firmware coerces `grp=0` to `grp=1, spc=0`. Persists across geometry
    changes. `set_layout()` always sends it (the firmware default if the
    entry doesn't set it). Diff: structural; layout drift, look drift,
    live drift.
    """
    spc: Optional[int] = field(default=None)
    """Spacing: LEDs turned off/skipped between each group (0-255).

    Persists across geometry changes. `set_layout()` always sends it.
    Diff: structural; layout drift, look drift, live drift.
    """
    of: Optional[int] = field(default=None)
    """Offset: rotates the segment's virtual start point (-len+1 to len).

    Firmware stores it normalized to `[0, len-1]`: values past `len-1`
    wrap, negatives count from the end. Persists across geometry changes
    (clamped). `set_layout()` always sends it (0 unless the entry sets
    one). Diff: structural, compared after normalizing; look drift, live
    drift; layout drift only when the entry sets a nonzero offset, else
    info (the offset is the look's).
    """
    on: Optional[bool] = field(default=None)
    """Turns the individual segment on/off.

    Since WLED 0.10.0. A segment turned off is part of a look. Diff:
    transient; layout n/a, look drift, live info.
    """
    frz: Optional[bool] = field(default=None)
    """Freezes/unfreezes the current effect on this segment.

    Also set implicitly by any `i` write. Diff: transient; layout n/a,
    look n/a, live info.
    """
    bri: Optional[Union[int, str]] = field(default=None)
    """Individual segment brightness (0-255), or `"~"`/`"~-"`/`"w~N"` to step.

    Since WLED 0.10.0. Writing 0 turns the segment off and leaves the
    stored opacity untouched. Treated as per-location tuning, not part of
    a replayable look. Diff: appearance; layout n/a, look per-device, live
    drift.
    """
    cct: Optional[int] = field(default=None)
    """White spectrum color temperature (0-255, or kelvin 1900-10091).

    Since WLED 0.13.0. Kelvin input is converted by firmware. Only visible
    on CCT-capable segments (`lc` bit 2); firmware default is 127. Diff:
    appearance, gated on CCT capability; layout n/a, look drift, live
    drift.
    """
    set: Optional[int] = field(default=None)
    """Assigns this segment to a UI group/set ID (0-3).

    Since WLED 0.14.0. UI-only: firmware never reads it for rendering, and
    `set_layout()` doesn't send it. Diff: label; layout n/a, look n/a,
    live info.
    """
    col: Optional[list] = field(default=None)
    """Up to 3 color slots: primary, secondary (background), tertiary.

    Each slot is an RGB or RGBW array. Firmware also accepts hex strings
    (8-digit hex is RRGGBBWW), kelvin and `"r"` on write, but always
    reports arrays. New segments default slot 0 to orange (`0xFFA000`).
    On write, each slot also accepts a `Color`, a `named_colors.Colors`
    member, or a hex string in place of the array -- normalized by
    `ColorUtils.normalize_col()` on construction and on `update()`. A
    bare `Color`/`Colors` member/hex string (not wrapped in a list) is
    treated as a single slot. Diff: appearance, per slot, gated on the
    active effect's use of the slot and on `lc`; layout n/a, look drift,
    live drift.
    """
    fx: Optional[Union[int, str]] = field(default=None)
    """Active effect ID (0 to fxcount-1), `"~"`/`"~-"` to step, `"r"` random.

    Effect ids are not portable across firmware versions (e.g. 77, 151 and
    161 are different effects on 0.14.4 and 16.0.1), so cross-device
    diffs compare by effect name. Firmware skips reserved ids forward on
    write. Diff: appearance; layout n/a, look drift, live drift.
    """
    sx: Optional[Union[int, str]] = field(default=None)
    """Relative effect speed (0-255), or `"~"`/`"~-"` to step.

    Diff: effect parameter, compared only when the active effect uses it
    (per `/json/fxdata`); layout n/a, look drift, live drift.
    """
    ix: Optional[Union[int, str]] = field(default=None)
    """Effect intensity (0-255), or `"~"`/`"~-"` to step.

    Diff: effect parameter, compared only when the active effect uses it;
    layout n/a, look drift, live drift.
    """
    pal: Optional[Union[int, str]] = field(default=None)
    """Active palette ID (0 to palcount-1), `"~"`/`"~-"` to step, `"r"` random.

    `0` means the active effect's own default palette. Built-in ids 0-70
    are identical across firmware versions; custom ids are not (they count
    down from 200 on 16.0+, from 255 before). Ignored on segments without
    RGB. Diff: appearance, gated on the effect's palette use and RGB
    capability; layout n/a, look drift, live drift.
    """
    c1: Optional[int] = field(default=None)
    """Effect-specific custom slider 1 (0-255).

    Diff: effect parameter, compared only when the active effect uses it;
    layout n/a, look drift, live drift.
    """
    c2: Optional[int] = field(default=None)
    """Effect-specific custom slider 2 (0-255).

    Diff: effect parameter, compared only when the active effect uses it;
    layout n/a, look drift, live drift.
    """
    c3: Optional[int] = field(default=None)
    """Effect-specific custom slider 3 (0-31, clamped by firmware).

    Diff: effect parameter, compared only when the active effect uses it;
    layout n/a, look drift, live drift.
    """
    sel: Optional[bool] = field(default=None)
    """True if the segment is currently selected in the UI.

    wled_conductor always addresses segments by `id`, so selection doesn't
    affect it. Diff: transient; ignored in every context.
    """
    rev: Optional[bool] = field(default=None)
    """Flips the segment (the horizontal axis on a 2D setup).

    An effect change with `fxdef` can overwrite it from the effect's
    defaults. `set_layout()` always sends it. Diff: structural; layout
    drift, look drift, live drift.
    """
    o1: Optional[bool] = field(default=None)
    """Effect-specific checkbox option 1.

    Diff: effect parameter, compared only when the active effect uses it;
    layout n/a, look drift, live drift.
    """
    o2: Optional[bool] = field(default=None)
    """Effect-specific checkbox option 2.

    Diff: effect parameter, compared only when the active effect uses it;
    layout n/a, look drift, live drift.
    """
    o3: Optional[bool] = field(default=None)
    """Effect-specific checkbox option 3.

    Diff: effect parameter, compared only when the active effect uses it;
    layout n/a, look drift, live drift.
    """
    si: Optional[int] = field(default=None)
    """Sound simulation type for audio-reactive effects (0-3).

    WLED 0.14.4 clamps it to 0-1. Diff: appearance, compared only for
    audio effects; layout n/a, look drift, live drift.
    """
    m12: Optional[int] = field(default=None)
    """Setting for the "Expand 1D FX" segment option (0-4).

    Always serialized, but meaningless on a 1D strip; `fxdef` resets it.
    Diff: structural (matrix only); layout drift, look drift, live drift.
    """
    rY: Optional[bool] = field(default=None)
    """Flips a 2D segment vertically.

    Since WLED 0.14.0. Diff: structural (matrix only); layout drift, look
    drift, live drift.
    """
    mY: Optional[bool] = field(default=None)
    """Mirrors a 2D segment vertically.

    Since WLED 0.14.0. Diff: structural (matrix only); layout drift, look
    drift, live drift.
    """
    tp: Optional[bool] = field(default=None)
    """Transposes a 2D segment, swapping X and Y.

    Since WLED 0.14.0. Diff: structural (matrix only); layout drift, look
    drift, live drift.
    """
    lx: Optional[str] = field(default=None)
    """Loxone RGB value for the primary color.

    Write-only; only honored by firmware built with `WLED_ENABLE_LOXONE`.
    """
    ly: Optional[str] = field(default=None)
    """Loxone RGB value for the secondary color.

    Write-only; only honored by firmware built with `WLED_ENABLE_LOXONE`.
    """
    i: Optional[list] = field(default=None)
    """Individual LED control, e.g. `[index, [r, g, b]]`.

    Since WLED 0.10.2. Write-only: not included in state responses. Any
    `i` write also freezes the segment (`frz`).
    """
    rpt: Optional[bool] = field(default=None)
    """Repeats this segment's settings across the rest of the strip.

    Since WLED 0.13.0. Write-only.
    """
    mi: Optional[bool] = field(default=None)
    """Mirrors the segment horizontally.

    Since WLED 0.10.2. Changing it resets the effect; an effect change
    with `fxdef` can overwrite it. `set_layout()` always sends it. Diff:
    structural; layout drift, look drift, live drift.
    """
    fxdef: Optional[bool] = field(default=None)
    """Forces a reload of the active effect's default parameters.

    Since WLED 0.14.0. Reloads `sx`/`ix`/`c1`-`c3`/`o1`-`o3`/`m12`/`si`/
    `rev`/`mi`/`rY`/`mY`/`pal`. Write-only.
    """
    bm: Optional[int] = field(default=None)
    """Per-segment blend mode override.

    Since WLED 0.16.0 (undocumented upstream as of 2026-08). 0 top (the
    default), 1 bottom, 2 add, 3 subtract, 4 difference, 5 average,
    6 multiply, 7 divide, 8 lighten, 9 darken, 10 screen, 11 overlay,
    12 hardlight, 13 softlight, 14 dodge, 15 burn, 16 stencil; 17 and up
    render as top. Pre-16 firmware neither parses nor reports it, so
    `None` there means 0. `set_layout()` always sends it (older firmware
    ignores the key). Diff: structural; layout drift, look drift, live
    drift, except a non-zero value against a pre-16 device (`info`).
    """
    lc: Optional[int] = field(default=None)
    """Light capabilities bitmask (0-15), read-only.

    Bit 0 RGB, bit 1 white, bit 2 CCT, bit 3 manual white. Reported per
    segment on 16.0+; older firmware reports it positionally in
    `info.leds.seglc`. Diff: never compared, but gates whether `col`,
    `cct` and `pal` differences are visible.
    """
    n: Optional[str] = field(default=None)
    """Segment name; also the preset name in `/presets.json` entries.

    Reported in live state whenever set, `""` in presets when unset, and
    truncated by firmware to 32 characters (ESP8266) or 64 (ESP32).
    Cleared by a geometry change sent without `n`. The CFG name wins: the
    next `set_layout()` rewrites it. Diff: label; layout drift, look info,
    live drift.
    """

    def __post_init__(self):
        self._updated: set[str] = set()
        self._unknown: dict[str, Any] = {}
        if self.col is not None:
            self.col = ColorUtils.normalize_col(self.col)

    @classmethod
    def from_json(cls, data: dict) -> "Segment":
        """Build a `Segment` from a raw WLED JSON segment object.

        Fields the firmware sends that this class doesn't model are
        dropped with a warning instead of raising, and kept on
        `._unknown`.

        Args:
            data: One entry of `state.seg[]`.

        Returns:
            The parsed segment.
        """
        recognized, unknown = _split_known_unknown(cls, data)
        obj = cls(**recognized)
        if unknown:
            obj._unknown = unknown
            _warn_unknown(cls, unknown)
        return obj

    def todict(self) -> dict:
        """Return every non-`None` field, e.g. for a `state_history` snapshot.

        Returns:
            `{field: value}` for every field that is set.
        """
        return {k: v for k, v in asdict(self).items() if v is not None}

    def tocommand(self) -> dict:
        """Return only the fields changed since the last diff was consumed.

        Returns:
            `{field: value}` for every changed field, or `{}` if nothing
            changed.
        """
        if len(self._updated) == 0:
            return {}
        return {k: getattr(self, k) for k in self._updated}

    def update(self, fields: dict) -> "Segment":
        """Set fields and mark them for the next command.

        Keys that aren't `Segment` fields are ignored. `id` is always
        marked, since WLED needs it to target a partial update. `col` is
        normalized (`ColorUtils.normalize_col()`), so a `Color`, a named
        `Colors` member, or a hex string works as a slot alongside plain
        RGB/RGBW lists.

        Args:
            fields: `{field: value}` to apply.

        Returns:
            This segment, for chaining.
        """
        for k, v in fields.items():
            if hasattr(self, k):
                if k == "col" and v is not None:
                    v = ColorUtils.normalize_col(v)
                setattr(self, k, v)
                self._updated.add(k)
        self._updated.add("id")
        return self

    @property
    def is_padding(self) -> bool:
        """Whether this is a WLED-emitted preset padding slot.

        Presets saved with segment bounds (`sb`, the default for `psave`)
        pad `seg` out to the controller's maximum segment count (16 on
        ESP8266, 32 on ESP32 without PSRAM or ESP32-S2, 64 with PSRAM).
        Firmware emits each padding slot as exactly `{"stop": 0}`, so that
        shape reliably identifies one rather than a real, degenerate
        segment.
        """
        return self.todict() == {"stop": 0}




@dataclass
class State:
    """The top-level WLED `state` object, including its segment list.

    Every field is optional and defaults to `None`; only fields changed
    since the last command are emitted by `tocommand()`. Many fields are
    write-only commands (marked as such) that WLED never reports back.
    """

    on: Optional[bool] = field(default=None)
    """On/off state of the light. Send `"t"` instead of a bool to toggle.

    Diff: look drift, live drift.
    """
    bri: Optional[int] = field(default=None)
    """Master brightness (0-255).

    If `on` is false, holds the last brightness the light was on at. Part
    of the look, unlike segment `bri`. Diff: look drift, live drift.
    """
    transition: Optional[int] = field(default=None)
    """Crossfade duration between color/brightness changes (0-65535).

    One unit is 100 ms. Diff: look drift, live drift.
    """
    tt: Optional[int] = field(default=None)
    """Like `transition`, but applies to this API call only (0-65535).

    Write-only: not included in the state response.
    """
    ps: Optional[int] = field(default=None)
    """ID of the currently set preset (1-250).

    WLED reports `-1` for "none"; `from_json()` normalizes that to `None`.
    Any state change resets it, so it can't confirm a preset is still
    showing. Runtime status. Diff: not compared.
    """
    psave: Optional[int] = field(default=None)
    """Saves the current state to this preset slot (1-250).

    Write-only: not included in the state response.
    """
    sb: Optional[bool] = field(default=None)
    """`psave` option: also save segment start/stop bounds. Write-only."""
    ib: Optional[bool] = field(default=None)
    """`psave` option: also save brightness. Write-only."""
    sc: Optional[bool] = field(default=None)
    """`psave` option: save only the selected segments. Write-only."""
    n: Optional[str] = field(default=None)
    """`psave` option: name to give the saved preset.

    Only retrievable later via `/presets.json`, not a state response field.
    Preset metadata. Diff: not compared.
    """
    ql: Optional[str] = field(default=None)
    """Preset quick-load label.

    Appears only in `/presets.json` entries. Preset metadata. Diff:
    not compared.
    """
    pl: Optional[int] = field(default=None)
    """ID of the currently running playlist, read-only.

    WLED reports `-1` for "none"; `from_json()` normalizes that to `None`.
    Runtime status. Diff: not compared.
    """
    pdel: Optional[int] = field(default=None)
    """Preset ID to delete (1-250).

    Write-only: not included in the state response.
    """
    nl: Optional[dict] = field(default=None)
    """Nightlight settings.

    Keys: `on` (bool), `dur` (1-255 minutes), `mode` (0-3: instant, fade,
    color fade, sunrise), `tbri` (0-255 target brightness), `rem` (-1 to
    15300 seconds remaining, read-only). A per-device setting. Diff: live
    info.
    """
    udpn: Optional[dict] = field(default=None)
    """UDP broadcast sync settings.

    Keys: `send` (bool), `recv` (bool), `sgrp`/`rgrp` (0-255 group
    bitfields), `nn` (bool, suppress the broadcast for this call only). A
    per-device setting. Diff: live info.
    """
    v: Optional[bool] = field(default=None)
    """If true in a POST, the response includes the full state object.

    Write-only.
    """
    rb: Optional[bool] = field(default=None)
    """If true, the device reboots immediately. Write-only."""
    live: Optional[bool] = field(default=None)
    """If true, enters realtime mode and blanks the LEDs.

    Runtime status. Diff: not compared.
    """
    lor: Optional[int] = field(default=None)
    """Live data override (0-2).

    0 off, 1 override until live data ends, 2 override until reboot.
    Runtime status. Diff: not compared.
    """
    time: Optional[int] = field(default=None)
    """Sets the module's clock to a unix timestamp.

    Write-only: not included in the state response.
    """
    mainseg: Optional[int] = field(default=None)
    """ID of the main (active) segment (0 to maxseg-1).

    Runtime status. Diff: not compared.
    """
    seg: Optional[list] = field(default=None)
    """The segments, as `Segment` objects.

    Raw dicts are converted to `Segment` on construction.
    """
    playlist: Optional[dict] = field(default=None)
    """Custom preset playlist.

    Keys: `ps` (list of preset ids), `dur`, `transition`, `repeat`, `end`.
    Stored in `/presets.json`, not included in the state response. See
    `is_playlist`.
    """
    tb: Optional[int] = field(default=None)
    """Sets the timebase for effects. Write-only: not reported back."""
    ledmap: Optional[int] = field(default=None)
    """Loads the specified LED map (0-9).

    Reported in the state response since WLED 0.15. Runtime status; not
    compared.
    """
    rmcpal: Optional[bool] = field(default=None)
    """If true, removes the most recently added custom palette.

    Write-only: not included in the state response.
    """
    np: Optional[bool] = field(default=None)
    """If true, advances to the next preset in the active playlist.

    Since WLED 0.15. Write-only.
    """
    bs: Optional[int] = field(default=None)
    """Global segment blending (transition) style (0-31).

    Since WLED 0.16.0. Diff: look drift, live drift.
    """
    AudioReactive: Optional[dict] = field(default=None)
    """The AudioReactive usermod's own state block.

    Not part of the core API; present only if that usermod is compiled
    in. Diff: not compared.
    """
    MultiRelay: Optional[Any] = field(default=None)
    """The MultiRelay usermod's own state block.

    A single relay object or a list of them, e.g.
    `{"relay": 0, "on": true}`. Not part of the core API; present only if
    that usermod is compiled in. Diff: not compared.
    """

    def __post_init__(self):
        self._updated: set[str] = set()
        self._unknown: dict[str, Any] = {}
        self._seg_map: dict[int, Segment] = {}
        if self.seg is not None:
            self.seg = [
                Segment.from_json(s) if isinstance(s, dict) else s for s in self.seg
            ]
            self._seg_map = {s.id: s for s in self.seg}

    @classmethod
    def from_json(cls, data: dict) -> "State":
        """Build a `State` from a raw `/json` `state` or `/json/state` object.

        Fields the firmware sends that this class doesn't model are
        dropped with a warning instead of raising, and kept on
        `._unknown`. WLED's `-1` for "no preset/playlist active" in `ps`
        and `pl` is normalized to `None`.

        Args:
            data: The raw state object.

        Returns:
            The parsed state.
        """
        recognized, unknown = _split_known_unknown(cls, data)
        obj = cls(**recognized)
        if obj.ps == -1:
            obj.ps = None
        if obj.pl == -1:
            obj.pl = None
        if unknown:
            obj._unknown = unknown
            _warn_unknown(cls, unknown)
        return obj

    @classmethod
    def presets_from_json(cls, data: dict) -> dict[int, "State"]:
        """Parse a raw `/presets.json` response into `State` objects.

        Preset entries are a flat merge of preset metadata (`n`, `ql`, ...)
        with the same fields a live state has, so each parses directly.
        Entries may be state snapshots (`seg` set) or playlists
        (`playlist` set); see `is_playlist`. Empty entries (including the
        reserved id 0) are skipped, and preset padding slots (see
        `Segment.is_padding`) are stripped so `seg` only holds real
        segments, sorted by id.

        Args:
            data: The raw `/presets.json` object, keyed by preset id.

        Returns:
            `{preset_id: State}`.
        """
        out: dict[int, State] = {}
        for pid, entry in data.items():
            if not isinstance(entry, dict) or not entry:
                continue  # reserved slot / empty placeholder, e.g. id 0
            entry = dict(entry)
            if isinstance(entry.get("seg"), list):
                # Padding slots would all share id=None and collide in _seg_map
                entry["seg"] = sorted([
                    s for s in entry["seg"] if s != {"stop": 0}
                ], key=lambda x: x.get("id", 0))
            out[int(pid)] = cls.from_json(entry)
        return out

    def todict(self) -> dict:
        """Return every non-`None` field, with segments as plain dicts.

        Returns:
            `{field: value}` for every field that is set; `seg` is always
            present (possibly empty).
        """
        resolve_segments = [s.todict() for s in self.seg] if self.seg else []
        resolve_info = {
            k: v for k, v in asdict(self).items() if v is not None and k != "seg"
        }
        resolve_info["seg"] = resolve_segments
        return resolve_info

    def tocommand(self) -> dict:
        """Return only the fields changed since the last diff was consumed.

        Returns:
            `{field: value}` for every changed field. `seg`, if changed,
            holds only the segments that have changes of their own.
        """
        if len(self._updated) == 0:
            return {}
        resolve_info = {k: getattr(self, k) for k in self._updated}
        if "seg" in self._updated:
            resolve_info["seg"] = [s.tocommand() for s in self.seg if s.tocommand() != {}]
        return resolve_info

    def update(self, fields: dict) -> "State":
        """Set top-level fields and mark them for the next command.

        Keys that aren't `State` fields are ignored.

        Args:
            fields: `{field: value}` to apply.

        Returns:
            This state, for chaining.
        """
        for k, v in fields.items():
            if hasattr(self, k):
                setattr(self, k, v)
                self._updated.add(k)
        return self

    def seg_update(self, fields: dict) -> "State":
        """Apply the same field update to every segment.

        Args:
            fields: `{field: value}` to apply to each segment.

        Returns:
            This state, for chaining.
        """
        for s in self.seg:
            s.update(fields)
        self._updated.add("seg")
        return self

    def seg_id_update(self, seg_id, fields: dict) -> "State":
        """Apply a field update to one or more segments by id.

        Args:
            seg_id: A segment id or a list of segment ids.
            fields: `{field: value}` to apply to each targeted segment.

        Returns:
            This state, for chaining.

        Raises:
            ValueError: If any id doesn't exist in this state.
        """
        if not isinstance(seg_id, list):
            seg_id = [seg_id]
        for s in seg_id:
            if s not in self._seg_map.keys():
                raise ValueError(f"seg_id: {s} doesn't exist")
            self._seg_map[s].update(fields)
        self._updated.add("seg")
        return self

    @property
    def is_playlist(self) -> bool:
        """Whether this is a playlist preset rather than a state snapshot.

        WLED can save either shape under a preset id: a playlist has
        `playlist` set, a snapshot has `seg` set.
        """
        return self.playlist is not None


@dataclass(frozen=True)
class Bus:
    """One physical LED output (bus), as reported by `GET /json/cfg`.

    Mirrors one entry of `hw.led.ins[]`, the same configuration WLED's
    LED Settings page shows. `/json/cfg` serves the output of the same
    `serializeConfig()` WLED uses to write `cfg.json`, so this is
    authoritative, not inferred.

    `pin` plus `start`/`len` is the GPIO-to-global-pixel mapping: the
    ground truth for "physical string" identity, stable no matter how the
    pixel space is currently sliced into segments.

    Only the fields wled_conductor uses are modeled. Other `ins[]` fields
    are dropped silently (unlike `Segment`/`State`), since `cfg.json`
    carries many settings-page fields that don't matter here.
    """

    pin: tuple = field(default_factory=tuple)
    """GPIO pin(s) wired to this output.

    Always a tuple: some bus types (e.g. 2-pin clocked APA102) use more
    than one pin.
    """
    start: Optional[int] = field(default=None)
    """First global pixel index this bus drives.

    The same index space `Segment.start`/`stop` addresses.
    """
    len: Optional[int] = field(default=None)
    """Number of pixels this bus drives."""
    order: Optional[int] = field(default=None)
    """Color order code (e.g. GRB vs RGB), as configured in WLED."""
    type: Optional[int] = field(default=None)
    """WLED LED/bus type code (chip family and protocol)."""
    rev: Optional[bool] = field(default=None)
    """Whether the bus is configured as reversed."""
    skip: Optional[int] = field(default=None)
    """Number of leading LEDs skipped on this output."""
    ref: Optional[bool] = field(default=None)
    """Whether the output keeps refreshing while the light is off."""
    rgbwm: Optional[int] = field(default=None)
    """Auto-white (RGBW) calculation mode."""
    freq: Optional[int] = field(default=None)
    """Output frequency, for PWM and clocked bus types."""
    maxpwr: Optional[int] = field(default=None)
    """Per-bus power limit, as configured in WLED."""
    ledma: Optional[int] = field(default=None)
    """Configured current per LED, in mA."""
    drv: Optional[int] = field(default=None)
    """Output driver selection, as configured in WLED."""
    text: Optional[str] = field(default=None)
    """The bus's `text` value from `cfg.json`; not used by wled_conductor."""

    @classmethod
    def from_json(cls, data: dict) -> "Bus":
        """Build a `Bus` from one raw `hw.led.ins[]` entry.

        Args:
            data: The raw bus object. Unmodeled keys are dropped silently.

        Returns:
            The parsed bus.
        """
        pin = tuple(data.get("pin") or ())
        known = _known_field_names(cls) - {"pin"}
        recognized = {k: v for k, v in data.items() if k in known}
        return cls(pin=pin, **recognized)

    @property
    def stop(self) -> Optional[int]:
        """Exclusive end of this bus's global index range.

        Mirrors `Segment.stop`; `None` if `start` or `len` is unknown.
        """
        if self.start is None or self.len is None:
            return None
        return self.start + self.len

    def covers(self, global_index: int) -> bool:
        """Return whether a global pixel index falls within this bus.

        Args:
            global_index: A device-wide pixel index (the same space
                `Segment.start`/`stop` use).

        Returns:
            `True` if the index is in `[start, start + len)`.
        """
        return self.start is not None and self.len is not None and self.start <= global_index < self.start + self.len


class StateDefinedPalette:
    """One of WLED's palette ids 0-5, which mirror the live state.

    Ids 0-5 ("Default", "* Random Cycle", "* Color 1", "* Colors 1&2",
    "* Color Gradient", "* Colors Only") are drawn from the segment's
    current colors, not from fixed gradient stops, so there is no color
    data to fetch or compare. This type deliberately lacks `Palette`'s
    gradient methods, so misuse fails with a clear `AttributeError`. Use
    `Palette.create()` to get the right type for an id.
    """

    ptype = "state_defined"

    def __init__(self, id: int, name: str = ""):
        """Initialize a state-defined palette.

        Args:
            id: The palette id (0-5).
            name: WLED's display name for the id, if known.
        """
        self.id = id
        self._name = name

    def __str__(self) -> str:
        return str(self.id)

    def __repr__(self) -> str:
        return f"<StateDefinedPalette(id={self.id}, name={self.name!r})>"

    @property
    def name(self) -> str:
        """Attribute-safe name: lowercased with underscores, or a fallback."""
        if self._name:
            return self._name.lower().replace(" ", "_")
        return f"state_defined_{self.id}"


class Palette:
    """One WLED palette's gradient-stop color data.

    Covers built-in, custom and usermod palettes, never the six
    state-defined ids (see `StateDefinedPalette`). `Palette.create()`
    routes an id to the right type automatically.
    """

    def __init__(
        self,
        id: int,
        name: str = "",
        data: Optional[list] = None,
        ptype: Optional[str] = None,
        custom_base: int = PC.WLED_CUSTOM_PALETTE_ID_BASE,
    ):
        """Initialize a palette from raw gradient stops.

        Args:
            id: The palette id.
            name: WLED's display name. Custom and usermod palettes have
                none, and fall back to `custom_<n>` / `usermod_<id>`.
            data: Raw gradient stops from `/json/palx`.
            ptype: `"builtin"`, `"custom"` or `"usermod"`. When omitted,
                guessed from the id range (which can't tell pre-16
                customs from usermod ids); `DevicePalettes` passes the
                version-aware value.
            custom_base: The id this device's customs count down from:
                200 on WLED 16.0+, 255 before. Only used for the
                `custom_<n>` name fallback.
        """
        self.id = id
        self._raw = data if data is not None else []
        self._name = name
        self.ui_name = name
        """WLED's display name, unmodified."""
        self.n_colors = len(self._raw)
        """Number of gradient stops."""
        self.neighbors = []
        """Nearest palettes by blend distance; see `build_distance_data()`."""
        self._custom_base = custom_base
        if ptype is not None:
            # A caller-supplied (version-aware) ptype beats the id-range guess.
            self.ptype = ptype
        elif 201 > self.id > 71:
            self.ptype = "custom"
        elif self.id >= 201:
            self.ptype = "usermod"
        else:
            self.ptype = "builtin"
        # Parsed once here: distance math reads these O(n^2) times.
        self._colors: list[PaletteColor] = [PaletteColor(*c) for c in self._raw]
        for i, c in enumerate(self._colors):
            setattr(self, f"c{i}", c)

    @staticmethod
    def create(
        id: int,
        name: str = "",
        data: Optional[list] = None,
        ptype: Optional[str] = None,
        custom_base: int = PC.WLED_CUSTOM_PALETTE_ID_BASE,
    ) -> "Palette | StateDefinedPalette":
        """Build the right palette type for an id.

        Prefer this over constructing either class directly when you don't
        already know which one an id needs.

        Args:
            id: The palette id.
            name: WLED's display name, if any.
            data: Raw gradient stops; ignored for ids 0-5.
            ptype: Passed through to `Palette`.
            custom_base: Passed through to `Palette`.

        Returns:
            A `StateDefinedPalette` for ids 0-5, a `Palette` otherwise.
        """
        if id <= 5:
            return StateDefinedPalette(id, name)
        return Palette(id, name, data, ptype=ptype, custom_base=custom_base)

    def __str__(self) -> str:
        return str(self.id)

    def __repr__(self) -> str:
        return f"<Palette(id={self.id}, name={self.name!r}, ptype={self.ptype!r})>"

    @property
    def name(self):
        """Attribute-safe name (lowercase, `_` for spaces, `and` for `&`).

        Unnamed custom and usermod palettes fall back to `custom_<n>`
        (counting from the device's custom base) and `usermod_<id>`.
        """
        if self._name == "" and self.ptype == "custom":
            return f"custom_{self._custom_base - self.id}"
        if self._name == "" and self.ptype == "usermod":
            return f"usermod_{self.id}"
        return self._name.lower().replace(" ", "_").replace("&", "and")

    @property
    def cstart(self):
        """The first gradient stop."""
        return self._colors[0]

    @property
    def cend(self):
        """The last gradient stop."""
        return self._colors[-1]

    @property
    def start_lab(self) -> tuple[float, float, float]:
        """The first gradient stop in CIELAB."""
        return self.cstart.to_lab()

    @property
    def end_lab(self) -> tuple[float, float, float]:
        """The last gradient stop in CIELAB."""
        return self.cend.to_lab()

    def lab_colors(self):
        """Return every gradient stop in CIELAB.

        Returns:
            A list of `(L, a, b)` tuples, in stop order.
        """
        return [c.to_lab() for c in self._colors]

    def mean_lab_lum(self):
        """Return the mean CIELAB lightness across the gradient stops."""
        return ColorUtils.mean_lab_lum(self._colors)

    def _set_neighbors(self, neighbors:list):
        self.neighbors = neighbors

    def distance(self, other: Palette ) -> dict[str, dict]:
        """Compute how well this palette blends into another, 4 ways.

        Two adjacent segments can each be reversed with `rev`, so there are
        4 ways to join the gradients. Each is scored by the CIE76 delta-E
        between the colors that meet at the join.

        The 4 distances are the same whichever palette calls this, but the
        orientation labels are not: they assume `self` is on the first
        (upstream) segment and `other` on the second. To place `other`
        first, use `other.distance(self)`'s labels.

        Args:
            other: The palette on the second (downstream) segment.

        Returns:
            A dict keyed by orientation: `"default"` (both as-is),
            `"rev_b"` (other reversed), `"rev_a"` (self reversed) and
            `"rev_ab"` (both reversed). Each value holds `d` (the
            delta-E), `merge_point`, `name` (other's name), `description`
            (e.g. `"a->rev(b)"`) and `command` (a ready-to-paste
            `.seg(...).seg(...).sync()` chain).
        """
        a_start = self.start_lab
        a_end = self.end_lab
        b_start = other.start_lab
        b_end = other.end_lab
        a_name = self.name
        b_name = other.name
        def build_command(pal_a=self,pal_b=other, rev_a=False, rev_b=False):
            return f".seg(seg_tags=[], seg_kwd='', pal={pal_a.id}, rev={rev_a}).seg(seg_tags=[], seg_kwd='', pal={pal_b.id}, rev={rev_b}).sync()"

        return {
            "default": {
                "d": ColorUtils.euclidian_distance(a_end, b_start),
                "merge_point": "a_end->b_start",
                "name": b_name,
                "description": f"{a_name}->{b_name}",
                "command": build_command()
            },
            "rev_b": {
                "d": ColorUtils.euclidian_distance(a_end, b_end),
                "merge_point": "a_end->b_end",
                "name": b_name,
                "description": f"{a_name}->rev({b_name})",
                "command": build_command(rev_b=True)
            },
            "rev_a": {
                "d": ColorUtils.euclidian_distance(a_start, b_start),
                "merge_point": "a_start->b_start",
                "name": b_name,
                "description": f"rev({a_name})->{b_name}",
                "command": build_command(rev_a=True)
            },
            "rev_ab": {
                "d": ColorUtils.euclidian_distance(a_start, b_end),
                "merge_point": "a_start->b_end",
                "name": b_name,
                "description": f"rev({a_name})->rev({b_name})",
                "command": build_command(rev_a=True, rev_b=True)
            },
        }


class DevicePalettes:
    """Every palette a device reports, reachable by name and by id.

    Gradient palettes are attributes by name (`device.palettes.fire`) and
    live in `._pal` by id. State-defined ids 0-5 are kept separately in
    `state_defined`: they have no gradient data, so they never take part
    in name lookup or distance search.
    """

    def __init__(self, names: list[str], data: dict[int, list], info: Optional[dict] = None):
        """Build the palette set from a device's palette names and data.

        Args:
            names: WLED's built-in palette name list (`/json`'s
                `palettes`). Custom and usermod ids fall outside it by
                design and get fallback names.
            data: `{palette_id: raw_gradient_stops}` from `/json/palx`.
            info: The device's raw `/json` `info` object. Makes custom vs
                usermod classification version-aware; when omitted, types
                are guessed from id ranges.

        Warns:
            RuntimeWarning: If a palette id isn't predicted by
                `info.cpalcount`/`umpalcount`, or two palettes resolve to
                the same attribute name (the first one keeps the name).
        """
        self._pal: dict[int, Palette] = {}
        self.state_defined: dict[int, StateDefinedPalette] = {}
        """State-defined palettes (ids 0-5), by id."""
        self.distance_data: dict[str, list[dict]] = {}
        """`{palette_name: [neighbors]}`; see `build_distance_data()`."""
        self.distance_data_by_id: dict[int, list[dict]] = {}
        """Untrimmed, unsorted `{palette_id: [neighbor entries]}`.

        Set by `build_distance_data()`; the source for the
        `PaletteIndexStore` built-in cache.
        """

        version = _parse_wled_version((info or {}).get("ver")) if info else None
        is_v16_plus = _is_v16_plus(version)
        custom_base = PC.WLED_CUSTOM_PALETTE_ID_BASE if is_v16_plus else PC.WLED_CUSTOM_PALETTE_ID_BASE_LEGACY
        id_ptypes: dict[int, str] = {}
        if info is not None:
            id_ptypes = _classify_mutable_palette_ids(
                info.get("cpalcount"), info.get("umpalcount"), version
            )

        for id, raw in data.items():
            try:
                name = names[id]
            except IndexError:
                # Custom/usermod ids are outside the built-in name list by design.
                name = ""
            ptype = id_ptypes.get(id) if info is not None else None
            # Built-ins (id < len(names)) are never in id_ptypes; only warn outside both.
            if info is not None and id >= len(names) and id not in id_ptypes:
                warnings.warn(
                    f"DevicePalettes: palette id {id} wasn't predicted by "
                    f"info.cpalcount/umpalcount for firmware version "
                    f"{(info or {}).get('ver')!r} -- falling back to a "
                    f"guess from its id range.",
                    RuntimeWarning,
                )
            pal = Palette.create(id, name, raw, ptype=ptype, custom_base=custom_base)
            if isinstance(pal, StateDefinedPalette):
                self.state_defined[id] = pal
                continue
            self._pal[id] = pal
        for pal in self._pal.values():
            attr_name = pal.name
            if hasattr(self, attr_name):
                # Name collision: keep the first palette on the attribute; both stay in _pal.
                warnings.warn(
                    f"DevicePalettes: name collision on {attr_name!r} "
                    f"(palette id {pal.id}) -- keeping the first palette "
                    f"seen with this name; reach this one via "
                    f"._pal[{pal.id}] instead.",
                    RuntimeWarning,
                )
                continue
            setattr(self, attr_name, pal)

    def __repr__(self) -> str:
        return (
            f"<DevicePalettes({len(self._pal)} palettes, "
            f"{len(self.state_defined)} state-defined)>"
        )

    def build_distance_data(
        self,
        top_n: int = 10,
        update_neighbors: bool = True,
        cached_bb: Optional[dict[int, list[dict]]] = None,
    ) -> None:
        """Find each palette's nearest blend neighbors.

        For every ordered pair of gradient palettes, keeps the best of
        `Palette.distance()`'s 4 orientations, then each palette's `top_n`
        nearest neighbors. Results are stored, not returned: in
        `distance_data` (what `nearest()` reads), `distance_data_by_id`,
        and optionally each palette's `.neighbors`.

        This answers "palette X is on the first segment; what blends
        into it on the next one?" for every palette. Orientation labels
        aren't symmetric, so `.distance()` runs in both directions of
        every pair (`n*(n-1)` calls) rather than copying results across.

        Args:
            top_n: How many nearest neighbors to keep per palette.
            update_neighbors: Whether to also set each palette's
                `.neighbors`.
            cached_bb: Previously computed, full (untrimmed) neighbor lists
                keyed by palette id, normally the built-ins. Pairs where
                both ids are keys are reused instead of recomputed, so only
                pairs touching a mutable (custom/usermod) palette are
                computed. `Device.build_distance_data()` supplies this from
                a `PaletteIndexStore`. `None` computes every pair.
        """
        ids = list(self._pal)
        neighbors: dict[int, list[dict]] = {pid: [] for pid in ids}
        cached_ids = set(cached_bb) if cached_bb else set()
        if cached_bb:
            for pid, entries in cached_bb.items():
                if pid in neighbors:
                    neighbors[pid] = list(entries)
        for a_id, b_id in combinations(ids, 2):
            if a_id in cached_ids and b_id in cached_ids:
                continue
            a, b = self._pal[a_id], self._pal[b_id]
            best_ab = min(a.distance(b).values(), key=lambda o: o["d"])
            best_ba = min(b.distance(a).values(), key=lambda o: o["d"])
            neighbors[a_id].append({"id": b_id, "name": b.name, **best_ab})
            neighbors[b_id].append({"id": a_id, "name": a.name, **best_ba})

        # Kept untrimmed so a cache built at one top_n stays valid for another.
        self.distance_data_by_id = neighbors
        self.distance_data = {
            self._pal[pid].name: sorted(entries, key=lambda e: e["d"])[:top_n]
            for pid, entries in neighbors.items()
        }
        if update_neighbors:
            for pname, neighbor_array in self.distance_data.items():
                if hasattr(self, pname):
                    pal_obj = getattr(self,pname)
                    pal_obj._set_neighbors(neighbor_array)

    def nearest(self, name: str, n: Optional[int] = None) -> list[dict]:
        """Return the closest palettes to `name`.

        Reads the last `build_distance_data()` result; call that first.

        Args:
            name: The palette's attribute name.
            n: How many to return. Defaults to however many
                `build_distance_data(top_n=...)` kept.

        Returns:
            Neighbor entries, nearest first, or `[]` if `name` is unknown.
        """
        entries = self.distance_data.get(name, [])
        return entries[:n] if n is not None else entries

    def display_nearest_commands(self,name:str, n:Optional[int] = None) -> None:
        """Render the nearest palettes' blend commands as notebook Markdown.

        Requires IPython.

        Args:
            name: The palette's attribute name.
            n: How many neighbors to show. Defaults to all kept.
        """
        from IPython.display import display, Markdown
        commands = []
        neighbors = self.nearest(name=name, n=n)
        for n in neighbors:
            _c = '.'+'\\\n.'.join(n['command'][1:].split('.'))
            commands.append(f"""### {n['description']} distance {n['d']:.4f}""")
            commands.append(f"```python  ")
            commands.append(_c)
            commands.append("```  \n")
        display(Markdown('\n'.join(commands)))





