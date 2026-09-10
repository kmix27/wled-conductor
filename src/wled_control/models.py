"""Typed mirrors of the WLED JSON API's ``state`` and ``state.seg[]`` objects.

Field list cross-checked against https://kno.wled.ge/interfaces/json-api/
(2026-08-13). Both dataclasses track which fields have been changed locally
(``_updated``) so that ``tocommand()`` can emit a minimal diff instead of
re-sending the whole state on every call -- this is what lets
``Device.update()`` avoid clobbering fields it doesn't know about.

Bug fixed from the prototype version: ``State.todict()`` filtered on
``v not in ['seg']`` (comparing each *value* to the string "seg", which is
never true) when it meant to filter on the *key* ``k != "seg"``. It happened
to be harmless in the original because ``resolve_info['seg']`` was
unconditionally overwritten right after -- but it did real, pointless work
building a throwaway recursive ``asdict()`` of every segment. Fixed to filter
by key directly.

Forward-compatibility fix (2026-08-13): the prototype built ``State``/
``Segment`` with a bare ``State(**data)`` / ``Segment(**data)``, which raises
``TypeError: unexpected keyword argument`` the instant the firmware's JSON
response contains a field this package hasn't modeled yet -- which is exactly
what happened updating to WLED 0.16.1, which added a new top-level ``bs``
("blending style") field to ``/json/state``. Construction now goes through
``State.from_json`` / ``Segment.from_json``, which drop (and warn about)
unrecognized fields instead of crashing, so a firmware update that adds
another new field degrades to a warning instead of breaking every device
connection again. Known fields should still be added here as WLED's API
grows -- the warning is a safety net, not a substitute for keeping this
list current.
"""

from __future__ import annotations

import warnings
from dataclasses import asdict, dataclass, field
from dataclasses import fields as dataclass_fields
from itertools import combinations
from typing import Any, Optional, Union
from wled_control.colors import ColorUtils, PaletteColor


# --- 2026-08-25: version-aware custom/usermod palette id classification.
#
# Confirmed via WLED firmware source + python-wled's own implementation
# (wled/models.py, wled/const.py) and empirically validated against 5 real
# controllers spanning 2 pre-16 minor versions and 2 chip families (5/5
# exact id matches) -- see
# wled-journal-2026-08-25-baseline-compat-fixes-designed.md for the full
# derivation and confirmation data.
#
# Corrects a previously-stated "confirmed fact" (only ever checked against
# a single v16.0.1 device) that custom palettes always count down from
# id 200: pre-16.0.0 firmware counts custom palettes down from 255 instead,
# and has no separate usermod id range at all -- everything beyond the
# built-ins is lumped together as "custom".
CUSTOM_PALETTE_ID_CHANGE_VERSION = (16, 0, 0)
WLED_CUSTOM_PALETTE_ID_BASE = 200
WLED_CUSTOM_PALETTE_ID_BASE_LEGACY = 255
WLED_USERMOD_PALETTE_ID_BASE = 255
WLED_USERMOD_PALETTE_MAX_COUNT = WLED_USERMOD_PALETTE_ID_BASE - WLED_CUSTOM_PALETTE_ID_BASE  # 55


def _parse_wled_version(ver: Optional[str]) -> Optional[tuple[int, int, int]]:
    """Parse ``info.ver`` (e.g. ``"0.14.0"``, ``"16.0.1"``, or a
    ``"-b1"``-suffixed build) into a comparable ``(major, minor, patch)``
    tuple, or ``None`` if missing/unparseable. Same parsing rule as
    ``wled_fleet_probe.py``'s ``_parse_wled_version`` (kept in sync
    deliberately -- that copy is what this algorithm was validated
    against on real hardware)."""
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
    """True if `version` is confirmed WLED 16.0.0+, OR the version is
    unknown. An untagged/unparseable version defaults to the modern (16+)
    id layout -- matching this package's previous, version-blind
    behavior (customs always at 200-down) -- rather than silently
    reinterpreting a device we know nothing about as legacy just because
    `info.ver` happened to be missing from a particular `/json` response
    or test fixture."""
    return version is None or version >= CUSTOM_PALETTE_ID_CHANGE_VERSION


def _classify_mutable_palette_ids(
    cpalcount: Optional[int],
    umpalcount: Optional[int],
    version: Optional[tuple[int, int, int]],
) -> dict[int, str]:
    """``{palette_id: ptype}`` for every custom/usermod palette id this
    device's firmware actually has, derived from the counts ``/json``
    already reports (``info.cpalcount``/``info.umpalcount``) plus the
    parsed firmware version -- mirrors ``python-wled``'s own
    ``_build_custom_palettes``/``_build_usermod_palettes``
    (``wled/models.py``).

    Pre-16.0.0: custom palettes count down from 255 -- there's no separate
    usermod range at all; everything beyond the built-ins is "custom".
    16.0.0+ (or unknown version, see ``_is_v16_plus``): custom palettes
    count down from 200; usermod palettes separately count down from 255,
    capped at 55 (255 - 200) regardless of what ``umpalcount`` itself
    claims (matching ``python-wled``'s own safety cap)."""
    is_v16_plus = _is_v16_plus(version)
    custom_base = WLED_CUSTOM_PALETTE_ID_BASE if is_v16_plus else WLED_CUSTOM_PALETTE_ID_BASE_LEGACY
    ids: dict[int, str] = {custom_base - i: "custom" for i in range(cpalcount or 0)}
    if is_v16_plus:
        for i in range(min(umpalcount or 0, WLED_USERMOD_PALETTE_MAX_COUNT)):
            ids[WLED_USERMOD_PALETTE_ID_BASE - i] = "usermod"
    return ids


def _known_field_names(cls) -> set[str]:
    return {f.name for f in dataclass_fields(cls)}


def _split_known_unknown(cls, data: dict) -> tuple[dict, dict]:
    known = _known_field_names(cls)
    recognized = {k: v for k, v in data.items() if k in known}
    unknown = {k: v for k, v in data.items() if k not in known}
    return recognized, unknown


def _warn_unknown(cls, unknown: dict) -> None:
    warnings.warn(
        f"wled_control: {cls.__name__} JSON contained fields it doesn't "
        f"model yet: {sorted(unknown)}. They were dropped (available on "
        f"`._unknown`) rather than crashing -- consider extending "
        f"{cls.__name__} in wled_control/models.py to track them, "
        f"especially after a WLED firmware update.",
        stacklevel=3,
    )


@dataclass
class Segment:
    """One WLED segment (``state.seg[i]``).

    All fields are Optional (default None) -- only set ones are sent as a
    diff. Type below is the value's inner type when set.

    Field  | Name               | Type | Range               | Description
    -------+--------------------+------+---------------------+---------------------------------------------------
    id     | Segment ID         | int  | 0 to maxseg-1       | Zero-indexed segment ID. May be omitted; WLED
           |                    |      |                     | infers it from list position.
    start  | Start LED          | int  | 0 to count-1        | LED index the segment starts at.
    stop   | Stop LED           | int  | 0 to count          | LED index the segment stops at (exclusive).
    startY | Start Row (2D)     | int  | 0 to width          | Start row from top-left of a matrix. Since 0.14.0.
    stopY  | Stop Row (2D)      | int  | 1 to height         | Stop row from top-left of a matrix. Since 0.14.0.
    len    | Length             | int  | 0 to count          | Segment length (stop - start).
    grp    | Grouping           | int  | 0-255               | Consecutive LEDs grouped to show the same color.
    spc    | Spacing            | int  | 0-255               | LEDs turned off/skipped between each group.
    of     | Offset             | int  | -len+1 to len       | Rotates the segment's virtual start point.
    on     | Segment On/Off     | bool | -                   | Turns the individual segment on/off. Since 0.10.0.
    frz    | Freeze             | bool | -                   | Freezes/unfreezes the current effect on this
           |                    |      |                     | segment.
    bri    | Segment Brightness | int  | 0-255               | Individual segment brightness. Since 0.10.0.
    cct    | Color Temperature  | int  | 0-255 or 1900-10091 | White spectrum color temperature. Since 0.13.0.
    set    | Set/Group ID       | int  | 0-3                 | Assigns this segment to a group/set ID. Since
           |                    |      |                     | 0.14.0.
    col    | Colors             | list | -                   | Up to 3 color arrays: primary, secondary,
           |                    |      |                     | tertiary.
    fx     | Effect ID          | int  | 0 to fxcount-1      | Active effect ID, or "~"/"~-" to step, or "r" for
           |                    |      |                     | random.
    sx     | Effect Speed       | int  | 0-255               | Relative effect speed.
    ix     | Effect Intensity   | int  | 0-255               | Effect intensity.
    pal    | Palette ID         | int  | 0 to palcount-1     | Active palette ID, or "~"/"~-" to step, or "r" for
           |                    |      |                     | random.
    c1     | Custom Slider 1    | int  | 0-255               | Effect-specific custom slider 1.
    c2     | Custom Slider 2    | int  | 0-255               | Effect-specific custom slider 2.
    c3     | Custom Slider 3    | int  | 0-31                | Effect-specific custom slider 3.
    sel    | Selected           | bool | -                   | True if the segment is currently selected.
    rev    | Reverse            | bool | -                   | Flips the segment (horizontal axis on a 2D set-
           |                    |      |                     | up).
    o1     | Option 1           | bool | -                   | Effect-specific checkbox option 1.
    o2     | Option 2           | bool | -                   | Effect-specific checkbox option 2.
    o3     | Option 3           | bool | -                   | Effect-specific checkbox option 3.
    si     | Sound Sim Type     | int  | 0-3                 | Sound simulation type for audio-reactive effects.
    m12    | Expand 1D FX       | int  | 0-4                 | Setting for the 'Expand 1D FX' segment option.
    rY     | Reverse Y (2D)     | bool | -                   | Flips a 2D segment vertically. Since 0.14.0.
    mY     | Mirror Y (2D)      | bool | -                   | Mirrors a 2D segment vertically. Since 0.14.0.
    tp     | Transpose (2D)     | bool | -                   | Transposes a segment, swapping X/Y. Since 0.14.0.
    lx     | Loxone Primary     | str  | -                   | Loxone RGB value for the primary color.
    ly     | Loxone Secondary   | str  | -                   | Loxone RGB value for the secondary color.
    i      | Individual LEDs    | list | -                   | Individual LED control. Not in state responses.
           |                    |      |                     | Since 0.10.2.
    rpt    | Repeat             | bool | -                   | Repeats this segment's settings across others.
           |                    |      |                     | Since 0.13.0.
    mi     | Mirror             | bool | -                   | Mirrors the segment horizontally. Since 0.10.2.
    fxdef  | Force FX Defaults  | bool | -                   | Forces reload of this effect's default params.
           |                    |      |                     | Since 0.14.0.
    bm     | Blend Mode         | int  | -                   | Per-segment blend-mode override. Since 0.16.0;
           |                    |      |                     | undocumented upstream as of 2026-08.
    lc     | Light Capabilities | int  | 0-15 (bitmask)      | Read-only: bit0 RGB, bit1 white, bit2 CCT, bit3
           |                    |      |                     | manual white.
    """
    id: Optional[int] = field(default=None)
    start: Optional[int] = field(default=None)
    stop: Optional[int] = field(default=None)
    startY: Optional[int] = field(default=None)  # since WLED 0.14.0 (2D)
    stopY: Optional[int] = field(default=None)  # since WLED 0.14.0 (2D)
    len: Optional[int] = field(default=None)
    grp: Optional[int] = field(default=None)
    spc: Optional[int] = field(default=None)
    of: Optional[int] = field(default=None)
    on: Optional[bool] = field(default=None)
    frz: Optional[bool] = field(default=None)
    bri: Optional[Union[int, str]] = field(default=None)  # int, or "~"/"~-"/"w~N" to step
    cct: Optional[int] = field(default=None)
    set: Optional[int] = field(default=None)
    col: Optional[list] = field(default=None)
    fx: Optional[Union[int, str]] = field(default=None)  # int, or "~"/"~-"/"r"
    sx: Optional[Union[int, str]] = field(default=None)  # int, or "~"/"~-" to step
    ix: Optional[Union[int, str]] = field(default=None)  # int, or "~"/"~-" to step
    pal: Optional[Union[int, str]] = field(default=None)  # int, or "~"/"~-"/"r"
    c1: Optional[int] = field(default=None)
    c2: Optional[int] = field(default=None)
    c3: Optional[int] = field(default=None)
    sel: Optional[bool] = field(default=None)
    rev: Optional[bool] = field(default=None)
    o1: Optional[bool] = field(default=None)
    o2: Optional[bool] = field(default=None)
    o3: Optional[bool] = field(default=None)
    si: Optional[int] = field(default=None)
    m12: Optional[int] = field(default=None)
    rY: Optional[bool] = field(default=None)  # since WLED 0.14.0 (2D)
    mY: Optional[bool] = field(default=None)  # since WLED 0.14.0 (2D)
    tp: Optional[bool] = field(default=None)  # since WLED 0.14.0 (2D)
    lx: Optional[str] = field(default=None)  # Loxone primary color
    ly: Optional[str] = field(default=None)  # Loxone secondary color
    i: Optional[list] = field(default=None)
    rpt: Optional[bool] = field(default=None)
    mi: Optional[bool] = field(default=None)
    fxdef: Optional[bool] = field(default=None)  # since WLED 0.14.0
    bm: Optional[int] = field(default=None)  # blend mode 
    lc: Optional[int] = field(default=None) # light capability
    n: Optional[str] = field(default=None) # shows up in presets as name

    def __post_init__(self):
        self._updated: set[str] = set()
        self._unknown: dict[str, Any] = {}

    @classmethod
    def from_json(cls, data: dict) -> "Segment":
        """Build a Segment from a raw WLED JSON segment dict. Fields the
        installed firmware sends that this package doesn't model yet are
        dropped (with a warning) instead of raising."""
        recognized, unknown = _split_known_unknown(cls, data)
        obj = cls(**recognized)
        if unknown:
            obj._unknown = unknown
            _warn_unknown(cls, unknown)
        return obj

    def todict(self) -> dict:
        """Full non-None state, e.g. for snapshotting into ``state_history``."""
        return {k: v for k, v in asdict(self).items() if v is not None}

    def tocommand(self) -> dict:
        """Only the fields changed since the last diff was consumed."""
        if len(self._updated) == 0:
            return {}
        return {k: getattr(self, k) for k in self._updated}

    def update(self, fields: dict) -> "Segment":
        for k, v in fields.items():
            if hasattr(self, k):
                setattr(self, k, v)
                self._updated.add(k)
        # WLED needs "id" in every per-segment PATCH to know which segment
        # a partial update targets, so it always rides along with a diff.
        self._updated.add("id")
        return self
    
    def _attr_equality(self,attr:str, other: Segment) -> bool:
        if getattr(self, attr, None) is None:
            return getattr(other, attr, None) is None
        return getattr(self, attr, None) == getattr(other, attr, None)
    
    @property
    def is_padding(self) -> bool:
        """True if this is a WLED-emitted padding/placeholder slot rather
        than a real segment.

        Confirmed by reading WLED's json.cpp: when serializing a preset
        with segment bounds enabled (``sb`` -- true by default for a plain
        ``psave`` and always true for temp preset 255), the "seg" array is
        padded out to ``WS2812FX::getMaxSegments()`` (``MAX_NUM_SEGMENTS`` --
        32 on an ESP32 without PSRAM/ESP32-S2, 64 with PSRAM, 16 on
        ESP8266) rather than stopping at the controller's actual configured
        segment count. Each padding slot is emitted as exactly
        ``seg0["stop"] = 0;`` with no other field set -- nothing else is
        ever added to that object before the loop moves on -- so that exact
        shape (``stop == 0`` and every other field ``None``) reliably
        identifies a padding slot rather than a real (if degenerate)
        segment."""
        return self.todict() == {"stop": 0}
    



@dataclass
class State:
    """The top-level WLED ``state`` object, including its segment list.

        All fields are Optional (default None) -- only set ones are sent as a
        diff. Type below is the value's inner type when set.
    
        Field         | Name                | Type | Range         | Description
        --------------+---------------------+------+---------------+---------------------------------------------------
        on            | On/Off              | bool | -             | On/off state of the light. Use "t" instead of
                      |                     |      |               | true/false to toggle.
        bri           | Brightness          | int  | 0-255         | Brightness. If on=false, holds the last brightness
                      |                     |      |               | the light was on at.
        transition    | Transition Time     | int  | 0-65535       | Crossfade duration between color/brightness
                      |                     |      |               | changes. 1 unit = 100ms.
        tt            | Temp Transition     | int  | 0-65535       | Like transition, but applies to just this API
                      |                     |      |               | call. Not included in state response.
        ps            | Preset ID           | int  | -1 to 250     | ID of the currently set preset.
        psave         | Save Preset         | int  | 1-250         | Save current state to this preset slot. Not
                      |                     |      |               | included in state response.
        sb            | Save Segment Bounds | bool | -             | psave option: also save segment start/stop bounds.
        ib            | Save Brightness     | bool | -             | psave option: also save brightness.
        sc            | Save Selected Segs  | bool | -             | psave option: also save which segments are
                      |                     |      |               | selected.
        n             | Preset Name         | str  | -             | psave option: name to give the saved preset. Only
                      |                     |      |               | retrievable later via /presets.json, not a state
                      |                     |      |               | response field.
        pl            | Playlist ID         | int  | -1 to 250     | ID of the currently set playlist. Read-only.
        pdel          | Delete Preset       | int  | 1-250         | Preset ID to delete. Not included in state
                      |                     |      |               | response.
        nl            | Nightlight          | dict | -             | Nightlight status: on (bool), dur (1-255 min),
                      |                     |      |               | mode (0-3: instant/fade/color fade/sunrise), tbri
                      |                     |      |               | (0-255 target), rem (-1 to 15300 sec remaining,
                      |                     |      |               | read-only).
        udpn          | UDP Sync            | dict | -             | Broadcast sync settings: send (bool), recv (bool),
                      |                     |      |               | sgrp/rgrp (0-255 group bitfields), nn (bool,
                      |                     |      |               | suppress broadcast for this call).
        v             | Verbose Response    | bool | -             | If true in a POST, the response includes the full
                      |                     |      |               | state object.
        rb            | Reboot              | bool | -             | If true, the device reboots immediately.
        live          | Realtime Mode       | bool | -             | If true, enters realtime mode and blanks the LEDs.
        lor           | Live Override       | int  | 0-2           | Live data override: 0 off, 1 override until live
                      |                     |      |               | data ends, 2 override until reboot.
        time          | Set Clock           | int  | -             | Sets module time to a unix timestamp. Not included
                      |                     |      |               | in state response.
        mainseg       | Main Segment        | int  | 0 to maxseg-1 | ID of the main/active segment.
        seg           | Segments            | list | -             | Array of Segment objects -- see the Segment
                      |                     |      |               | dataclass.
        playlist      | Playlist            | dict | -             | Custom preset playlist: ps (array of preset ids),
                      |                     |      |               | dur, transition, repeat, end. Not included in
                      |                     |      |               | state response.
        tb            | Effect Timebase     | int  | -             | Sets the timebase for effects. Not reported back.
        ledmap        | LED Map             | int  | 0-9           | Loads the specified LED map. Not included in state
                      |                     |      |               | response.
        rmcpal        | Remove Palette      | bool | -             | If true, removes the most recently added custom
                      |                     |      |               | palette. Not included in state response.
        np            | Next Playlist Item  | bool | -             | If true, advances to the next preset in the active
                      |                     |      |               | playlist. Since 0.15.
        bs            | Blending Style      | int  | 0-31          | Global segment-blending style. Since 0.16.0.
        AudioReactive | Audio Reactive      | dict | -             | AudioReactive usermod's own state block. Not part
                      |                     |      |               | of the core API -- present only if that usermod is
                      |                     |      |               | compiled in.
        MultiRelay    | Multi Relay         | dict | -             | MultiRelay usermod's own state block (single relay
                      |                     |      |               | object or a list of them, e.g.
                      |                     |      |               | {"relay":0,"on":true}). Not part of the core API
                      |                     |      |               | -- present only if that usermod is compiled in.
    """

    on: Optional[bool] = field(default=None)
    bri: Optional[int] = field(default=None)
    transition: Optional[int] = field(default=None)
    tt: Optional[int] = field(default=None)
    ps: Optional[int] = field(default=None)
    psave: Optional[int] = field(default=None)
    sb: Optional[bool] = field(default=None)  # save segment bounds w/ psave
    ib: Optional[bool] = field(default=None)  # save brightness w/ psave
    sc: Optional[bool] = field(default=None)  # save selected segments w/ psave
    n: Optional[str] = field(default=None) # preset name
    ql: Optional[str] = field(default=None)  # preset quick-load label (presets.json only)
    pl: Optional[int] = field(default=None)
    pdel: Optional[int] = field(default=None)
    nl: Optional[dict] = field(default=None)
    udpn: Optional[dict] = field(default=None)
    v: Optional[bool] = field(default=None)  # request full state in response
    rb: Optional[bool] = field(default=None)  # reboot
    live: Optional[bool] = field(default=None)
    lor: Optional[int] = field(default=None)
    time: Optional[int] = field(default=None)
    mainseg: Optional[int] = field(default=None)
    seg: Optional[list] = field(default=None)
    playlist: Optional[dict] = field(default=None)
    tb: Optional[int] = field(default=None)
    ledmap: Optional[int] = field(default=None)
    rmcpal: Optional[bool] = field(default=None)
    np: Optional[bool] = field(default=None)  # advance playlist, since 0.15
    bs: Optional[int] = field(default=None)  # blending style, since 0.16.0
    AudioReactive: Optional[dict] = field(default=None)  # usermod, not core API
    MultiRelay: Optional[Any] = field(default=None)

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
        """Build a State from a raw WLED ``/json`` or ``/json/state`` response.
        Fields the installed firmware sends that this package doesn't model
        yet are dropped (with a warning) instead of raising -- see the module
        docstring for why this matters across firmware upgrades.

        WLED represents "no preset/playlist active" as the literal integer
        ``-1`` for both ``ps`` and ``pl``, rather than omitting the field.
        Normalized to ``None`` here so "not active" and "field not present"
        are distinguishable without every caller needing to know the magic
        number."""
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
        """Parse a raw ``/presets.json`` response into ``{preset_id: State}``.

        Preset entries are a flat merge of preset-only metadata (``n``,
        ``ql``, ...) with the same fields a live state has -- unlike a plain
        ``/json`` response, they aren't nested under a ``"state"`` key, so
        ``State.from_json()`` works directly on each entry. WLED reserves
        preset id 0 (an empty/placeholder slot in the file) and entries can
        be state snapshots (``seg`` present) or playlist entries
        (``playlist`` present) -- both parse fine here since both fields are
        modeled, but they mean different things for identity/comparison,
        see ``State.is_playlist``.

        Presets saved with segment bounds on (the default -- see
        ``Segment.is_padding``) pad ``seg`` out to the controller's max
        segment count with placeholder ``{"stop": 0}`` entries beyond the
        real, configured segments. Those are stripped here before parsing
        so ``State.seg`` only ever holds real segments -- without this, all
        the padding entries would share ``id=None`` and collide in
        ``State._seg_map``, silently discarding all but one of them.
        """
        out: dict[int, State] = {}
        for pid, entry in data.items():
            if not isinstance(entry, dict) or not entry:
                continue  # reserved slot / empty placeholder, e.g. id 0
            entry = dict(entry)
            if isinstance(entry.get("seg"), list):
                entry["seg"] = sorted([
                    s for s in entry["seg"] if s != {"stop": 0}
                ], key=lambda x: x.get("id", 0))
            out[int(pid)] = cls.from_json(entry)
        return out

    def todict(self) -> dict:
        resolve_segments = [s.todict() for s in self.seg] if self.seg else []
        resolve_info = {
            k: v for k, v in asdict(self).items() if v is not None and k != "seg"
        }
        resolve_info["seg"] = resolve_segments
        return resolve_info

    def tocommand(self) -> dict:
        if len(self._updated) == 0:
            return {}
        resolve_info = {k: getattr(self, k) for k in self._updated}
        if "seg" in self._updated:
            resolve_info["seg"] = [s.tocommand() for s in self.seg if s.tocommand() != {}]
        return resolve_info

    def update(self, fields: dict) -> "State":
        for k, v in fields.items():
            if hasattr(self, k):
                setattr(self, k, v)
                self._updated.add(k)
        return self

    def seg_update(self, fields: dict) -> "State":
        """Apply the same field update to every segment."""
        for s in self.seg:
            s.update(fields)
        self._updated.add("seg")
        return self

    def seg_id_update(self, seg_id, fields: dict) -> "State":
        """Apply a field update to one or more segments by id."""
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
        """True if this State represents a playlist preset (``playlist``
        set) rather than a state-snapshot preset (``seg`` set). WLED can
        save either shape under a preset id."""
        return self.playlist is not None


@dataclass(frozen=True)
class Bus:
    """One physical LED output/bus, as configured on WLED's
    ``/settings/leds`` UI page and reported by ``GET /json/cfg`` under
    ``hw.led.ins[]``.

    Confirmed by reading WLED's own firmware source directly (2026-08-15,
    ``wled00/json.cpp`` + ``wled00/cfg.cpp``): the ``/json/cfg`` endpoint's
    handler calls the exact same ``serializeConfig()`` function WLED uses
    to write ``cfg.json`` to its own filesystem, so this is authoritative
    bus/output configuration -- the same data the WLED web UI's LED
    Settings page reads and displays -- not something ``wled_control``
    infers or asks you to hand-declare.

    ``pin`` is the physical identity: the GPIO(s) actually wired to this
    string (a tuple even for single-pin bus types, since some bus types --
    e.g. 2-pin clocked types like APA102 -- use more than one). ``start``/
    ``len`` place this bus's LEDs within the controller's global pixel
    space -- the same space ``Segment.start``/``stop`` addresses -- i.e.
    this pairing *is* the GPIO -> global-pixel-space mapping. This is the
    ground truth for "physical string" identity: stable regardless of how
    the global pixel space is currently sliced into segments (unlike
    ``seg_id``, deliberately rewritten by ``Device.split_segs()``/
    ``unsplit_segs()``) and regardless of how many named segments target
    it (unlike ``Device.named_offsets``, which only happens to line up
    1:1 with physical strings on some installs, not others).

    Only the fields ``wled_control`` currently has a use for are modeled;
    unrecognized ``ins[]`` fields are silently dropped (not warned about
    the way ``Segment``/``State`` warn -- ``cfg.json`` carries many
    settings-page fields with no bearing on boundary-index scoping, so a
    warning here would just be noise on every firmware update).
    """

    pin: tuple = field(default_factory=tuple)
    start: Optional[int] = field(default=None)
    len: Optional[int] = field(default=None)
    order: Optional[int] = field(default=None)
    type: Optional[int] = field(default=None)
    rev: Optional[bool] = field(default=None)
    skip: Optional[int] = field(default=None)
    ref: Optional[bool] = field(default=None)
    rgbwm: Optional[int] = field(default=None)
    freq: Optional[int] = field(default=None)
    maxpwr: Optional[int] = field(default=None)
    ledma: Optional[int] = field(default=None)
    drv: Optional[int] = field(default=None)
    text: Optional[str] = field(default=None)

    @classmethod
    def from_json(cls, data: dict) -> "Bus":
        pin = tuple(data.get("pin") or ())
        known = _known_field_names(cls) - {"pin"}
        recognized = {k: v for k, v in data.items() if k in known}
        return cls(pin=pin, **recognized)

    @property
    def stop(self) -> Optional[int]:
        """Exclusive end of this bus's global index range, mirroring
        ``Segment.stop``."""
        if self.start is None or self.len is None:
            return None
        return self.start + self.len

    def covers(self, global_index: int) -> bool:
        """True if ``global_index`` (a device-wide pixel index, the same
        space ``Segment.start``/``stop`` uses) falls within this bus's
        range."""
        return self.start is not None and self.len is not None and self.start <= global_index < self.start + self.len
    

class StateDefinedPalette:
    """WLED palette ids 0-5 ("Default", "* Random Cycle", "* Color 1",
    "* Colors 1&2", "* Color Gradient", "* Colors Only") mirror the
    controller's *current* live state -- the active solid color(s), a
    live color-1/color-2 gradient -- rather than a fixed set of gradient
    stops. There's no static color data to fetch or parse for these, ever,
    so they get their own small type instead of being a `Palette` with a
    `ptype == "state_defined"` guard threaded through every gradient-
    related method. A `StateDefinedPalette` simply doesn't have
    `.cstart`/`.distance()`/`.to_lab()` etc. at all -- calling one of those
    on it is a plain, clear `AttributeError` pointing at the right class,
    not a `TypeError` several calls deep from a guard that returned
    `None`. Use `Palette.create()` rather than choosing between this and
    `Palette` by hand.
    """

    ptype = "state_defined"

    def __init__(self, id: int, name: str = ""):
        self.id = id
        self._name = name

    def __str__(self) -> str:
        return str(self.id)

    def __repr__(self) -> str:
        return f"<StateDefinedPalette(id={self.id}, name={self.name!r})>"

    @property
    def name(self) -> str:
        if self._name:
            return self._name.lower().replace(" ", "_")
        return f"state_defined_{self.id}"


class Palette:
    """One WLED palette id's gradient-stop color data -- built-in, custom,
    or usermod, never one of the six state-defined ids (see
    `StateDefinedPalette` for those; `Palette.create()` routes to the
    right type automatically)."""

    def __init__(
        self,
        id: int,
        name: str = "",
        data: Optional[list] = None,
        ptype: Optional[str] = None,
        custom_base: int = WLED_CUSTOM_PALETTE_ID_BASE,
    ):
        self.id = id
        self._raw = data if data is not None else []
        self._name = name
        self.ui_name = name
        self.n_colors = len(self._raw)
        self.neighbors = []
        # `custom_base` is the id a version-16+ device's customs count down
        # from (200) vs. a pre-16 device's (255) -- see
        # `_classify_mutable_palette_ids()`. Only matters for the
        # `custom_<n>` name fallback below; kept as a constructor param
        # (not derived from `ptype`/`id` here) so `DevicePalettes` -- the
        # only caller that actually knows the device's firmware version --
        # can pass the right one through per-device.
        self._custom_base = custom_base
        if ptype is not None:
            # Caller (DevicePalettes, version-aware) already knows which
            # this is -- trust it over the id-range guess below, which
            # can't distinguish pre-16's 255-down customs from usermod ids
            # without knowing the firmware version.
            self.ptype = ptype
        elif 201 > self.id > 71:
            self.ptype = "custom"
        elif self.id >= 201:
            self.ptype = "usermod"
        else:
            self.ptype = "builtin"
        # Parsed once, here, rather than on every access -- this used to
        # be a property that reparsed `self._raw` into fresh PaletteColor
        # objects on every single call (including from inside __init__
        # itself), which mattered once DevicePalettes.build_distance_data()
        # started calling into cstart/cend/etc. O(n^2) times.
        self._colors: list[PaletteColor] = [PaletteColor(*c) for c in self._raw]
        for i, c in enumerate(self._colors):
            setattr(self, f"c{i}", c)

    @staticmethod
    def create(
        id: int,
        name: str = "",
        data: Optional[list] = None,
        ptype: Optional[str] = None,
        custom_base: int = WLED_CUSTOM_PALETTE_ID_BASE,
    ) -> "Palette | StateDefinedPalette":
        """Build whichever type fits a raw `{palette_id: raw_gradient_stops}`
        entry -- a `StateDefinedPalette` for ids 0-5 (`data` is ignored,
        there's nothing to parse), a `Palette` otherwise. Prefer this over
        constructing either class directly when you don't already know
        which one an id needs -- e.g. every entry `DevicePalettes` sees.
        `ptype`/`custom_base` are passed straight through to `Palette` --
        see its docstring/`__init__`."""
        if id <= 5:
            return StateDefinedPalette(id, name)
        return Palette(id, name, data, ptype=ptype, custom_base=custom_base)

    def __str__(self) -> str:
        return str(self.id)

    def __repr__(self) -> str:
        return f"<Palette(id={self.id}, name={self.name!r}, ptype={self.ptype!r})>"

    @property
    def name(self):
        if self._name == "" and self.ptype == "custom":
            return f"custom_{self._custom_base - self.id}"
        if self._name == "" and self.ptype == "usermod":
            return f"usermod_{self.id}"
        return self._name.lower().replace(" ", "_").replace("&", "and")

    @property
    def cstart(self):
        return self._colors[0]

    @property
    def cend(self):
        return self._colors[-1]

    @property
    def start_lab(self) -> tuple[float, float, float]:
        return self.cstart.to_lab()

    @property
    def end_lab(self) -> tuple[float, float, float]:
        return self.cend.to_lab()

    def lab_colors(self):
        return [c.to_lab() for c in self._colors]

    def mean_lab_lum(self):
        return ColorUtils.mean_lab_lum(self._colors)

    def _set_neighbors(self, neighbors:list):
        self.neighbors = neighbors 

    def distance(self, other: Palette ) -> dict[str, dict]:
        """Delta-E (CIE76) distance for all 4 ways two palettes' gradients
        could be run adjacent to each other (either can be reversed via a
        segment's own `rev` flag), keyed by which orientation: `default`
        (self as-is into other as-is), `rev_b` (self as-is into other
        reversed), `rev_a` (self reversed into other as-is), `rev_ab`
        (both reversed). Each value is `{"d": <delta-E>, "merge_point":
        ..., "name": <other's name>, "description": "<self>-><other>"
        (with `rev(...)` around whichever side is reversed), "command":
        <a ready-to-paste .seg(...).seg(...).sync() chain>}`.

        The 4 `d` values are the same 4 numbers regardless of which
        palette calls this -- `other.distance(self)` returns the same
        distances `self.distance(other)` does. But the orientation
        *labels* are not interchangeable between the two calls: they
        describe which rev flag(s) to set on the assumption that `self`
        sits on the first (upstream) segment and `other` on the second.
        Placing `other` first and `self` second instead needs `other.
        distance(self)`'s own labels, not `self.distance(other)`'s
        reused -- see `DevicePalettes.build_distance_data()`, which calls
        both directions for exactly this reason.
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
    """Every gradient-having palette (`Palette`) a device reports, keyed by
    name for convenience (``installation.palettes.fire``) and by id in
    ``._pal`` for anything that needs to be exact about which id it means.
    State-defined ids (0-5, see `StateDefinedPalette`) are kept separately
    in ``.state_defined`` -- they have no gradient data, so they never
    participate in name lookup or distance search, but they aren't
    discarded either.
    """

    def __init__(self, names: list[str], data: dict[int, list], info: Optional[dict] = None):
        self._pal: dict[int, Palette] = {}
        self.state_defined: dict[int, StateDefinedPalette] = {}
        # Pre-defined so a caller that hasn't called build_distance_data()
        # yet gets an empty result instead of an AttributeError -- same
        # reasoning as Device.palettes being pre-defined None in __init__.
        self.distance_data: dict[str, list[dict]] = {}
        # Same idea, id-keyed and untrimmed -- what a PaletteIndexStore
        # built-in/built-in (BB) cache is extracted from. See
        # build_distance_data()'s `cached_bb` param docstring.
        self.distance_data_by_id: dict[int, list[dict]] = {}

        # `info` (this device's raw `/json` "info" object -- already
        # fetched, zero extra cost) is what makes classification
        # version-aware. Optional and defaulted to None so existing
        # callers/tests that only ever cared about the id data itself
        # keep working unchanged, falling back to the old (pre-16-blind)
        # id-range guess in Palette.__init__. See
        # _classify_mutable_palette_ids()'s docstring for why this
        # matters -- pre-16 customs count down from 255, not 200, and
        # there's no separate usermod range at all before 16.0.0.
        version = _parse_wled_version((info or {}).get("ver")) if info else None
        is_v16_plus = _is_v16_plus(version)
        custom_base = WLED_CUSTOM_PALETTE_ID_BASE if is_v16_plus else WLED_CUSTOM_PALETTE_ID_BASE_LEGACY
        id_ptypes: dict[int, str] = {}
        if info is not None:
            id_ptypes = _classify_mutable_palette_ids(
                info.get("cpalcount"), info.get("umpalcount"), version
            )

        for id, raw in data.items():
            try:
                name = names[id]
            except IndexError:
                # `names` is WLED's built-in-only palette list -- every
                # custom (id <= 200) and usermod (id >= 201) palette is
                # out of its range by construction, not a data error.
                # Palette.name's ptype-specific fallback (custom_<n>/
                # usermod_<id>) takes over from here.
                name = ""
            ptype = id_ptypes.get(id) if info is not None else None
            # Bugfix, 2026-08-25: this used to warn for every id > 5 not
            # covered by id_ptypes, including every legitimate BUILT-IN id
            # -- id_ptypes only ever maps custom/usermod ids (see
            # _classify_mutable_palette_ids()), it was never supposed to
            # predict built-ins in the first place, so this fired a
            # RuntimeWarning for every single built-in palette on every
            # DevicePalettes(..., info=...) call. Harmless until now (only
            # noticed once Device.create() started building palettes
            # unconditionally, at which point it became 65-72 warnings on
            # every single connect). `names` (== device.palette_names) has
            # exactly `static_count` entries -- id < len(names) means this
            # id falls inside the known static (state_defined + built-in)
            # block, where id_ptypes was never expected to have an
            # opinion, so only warn for an id genuinely outside BOTH the
            # known static range AND id_ptypes -- a real, unaccounted-for
            # anomaly (unseen firmware version, or a race between the
            # /json and /json/palx fetches).
            if info is not None and id >= len(names) and id not in id_ptypes:
                warnings.warn(
                    f"DevicePalettes: palette id {id} wasn't predicted by "
                    f"info.cpalcount/umpalcount for firmware version "
                    f"{(info or {}).get('ver')!r} -- falling back to a "
                    f"guess from its id range. See "
                    f"wled-journal-2026-08-25-baseline-compat-fixes-designed.md.",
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
                # Two palettes resolved to the same name (a duplicate
                # WLED-supplied name, or two fallback names colliding) --
                # keep the first one reachable by attribute, warn instead
                # of silently overwriting it. Both stay reachable via
                # ._pal by id either way.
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
        """For every ordered pair of gradient palettes, keep only the
        closest of `Palette.distance()`'s 4 possible merge orientations,
        then keep each palette's `top_n` nearest neighbors by that
        distance.

        Results are stored on the object, not returned: `distance_data`
        (`{palette_name: [top_n neighbor entries, nearest first]}`, what
        `nearest()` reads), `distance_data_by_id` (the full, untrimmed
        per-id lists), and -- with `update_neighbors=True` -- each
        palette's own `.neighbors`.

        This exists to answer "I set palette X on the first segment --
        what are my options for the segment next to it," for *any*
        palette as the one set first. That requires genuinely symmetric
        data: `a.distance(b)`'s best orientation gives the right rev
        flag(s) when `a` is first and `b` is second, but not the reverse
        placement -- the `d` value carries over, the orientation label
        doesn't (see `Palette.distance()`'s docstring). So each
        palette's neighbor list is built from its own `.distance()` call
        against every other palette, not derived by copying the other's
        -- `.distance()` runs `n*(n-1)` times (both directions of every
        pair) rather than `n*(n-1)/2`. That's a deliberate trade: this
        only runs once per "what would blend here" lookup, so the extra
        compute is worth it for every palette to get correctly-labeled
        options, without a caller needing to know to flip labels by hand.

        `cached_bb` (added for the PaletteIndexStore built-in/mutable
        split, 2026-08-25): an optional `{palette_id: [neighbor_entry,
        ...]}` of PREVIOUSLY computed, full (unsorted, untrimmed by
        `top_n`) neighbor lists for a set of ids -- normally the built-in
        ids, which almost never change. When supplied, any pair where
        BOTH ids are keys of `cached_bb` is skipped entirely (its cached
        entries are reused as-is instead of re-calling `.distance()`),
        so only pairs touching at least one id NOT in `cached_bb` (i.e.
        the mutable custom/usermod palettes) actually get computed --
        `Device.build_distance_data()` is what supplies this from a
        `PaletteIndexStore`, see its docstring for the full BB/MM/BM
        split this implements. Omit (the default, `None`) to compute
        every pair fresh, exactly as before this parameter existed --
        fully backward compatible for any caller that doesn't pass it.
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
                # Both sides already have a full, cached neighbor entry
                # for this pair (from a prior build against the same
                # built-in data) -- nothing to recompute.
                continue
            a, b = self._pal[a_id], self._pal[b_id]
            best_ab = min(a.distance(b).values(), key=lambda o: o["d"])
            best_ba = min(b.distance(a).values(), key=lambda o: o["d"])
            neighbors[a_id].append({"id": b_id, "name": b.name, **best_ab})
            neighbors[b_id].append({"id": a_id, "name": a.name, **best_ba})

        # Full, unsorted, untrimmed per-id neighbor lists -- what a
        # PaletteIndexStore built-in/built-in (BB) cache is built FROM
        # (top_n trimming and sorting happen below, after any cached_bb
        # merge, so a cache built at one top_n stays valid for a later
        # build_distance_data() call with a different top_n).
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
        """The closest palettes to `name`, from the last `build_distance_data()`
        call (call that first -- this doesn't build anything itself). `n`
        defaults to however many `build_distance_data(top_n=...)` kept;
        pass a smaller `n` to narrow further."""
        entries = self.distance_data.get(name, [])
        return entries[:n] if n is not None else entries
    
    def display_nearest_commands(self,name:str, n:Optional[int] = None) -> None:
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



                  

