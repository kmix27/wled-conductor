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
from typing import Any, Optional, Union
from wled_control.colors import ColorUtils, PaletteColor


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
    

class Palette: 
    def __init__(self, id:int, name:str='', data:dict[int, list]={}):
        self.id = id
        self._raw = data
        self._name = name
        self.ui_name = name
        self.n_colors = len(self._raw)
        if 201 > self.id > 71:
            self.ptype = "custom"
        elif self.id >= 201:
            self.ptype = "usermod"
        elif self.id <= 5: 
            self.ptype = 'state_defined'
            # these all change according to the present state of the controller, and are not formatted as 
            # lists of 4 element values; [pos,r,g,b]
        else:
            self.ptype = 'builtin'
        if self.ptype != 'state_defined':
            for  i,c in enumerate(self._parsed_data):
                setattr(self, f"c{i}", c)

    def __str__(self) -> str:
        return str(self.id)
    
    def __repr__(self)->str:
        return f"Pallet {self.name} "
            
    @property
    def name(self):
        if self._name == '' and self.ptype=='custom':
            return f"custom_{200-self.id}"
        return self._name.lower().replace(' ', '_')

    @property    
    def _parsed_data(self) -> list["PaletteColor"]: 
        if self.ptype ==  "state_defined":
            return None
        return [PaletteColor(*i) for i in self._raw]
    
    @property
    def cstart(self):
        start_color = self._parsed_data[0]
        return start_color
    
    @property 
    def cend(self):
        end_color = self._parsed_data[-1]
        return end_color
    
    @property
    def start_lab(self)-> tuple[float, float, float]:
        return self.cstart.to_lab()
    
    @property 
    def end_lab(self) -> tuple[float, float, float]:
        return self.cend.to_lab()
    
    def lab_colors(self): 
        return [i.to_lab() for i in self._parsed_data]

    def mean_lab_lum(self):
        return ColorUtils.mean_lab_lum(self._parsed_data)
    
    def distance(self, other: Palette) -> dict[str, float]:
        if self.ptype == "state_defined" or other.ptype == "state_defined":
            return {}
        a_start = self.start_lab
        a_end = self.end_lab 
        b_start = other.start_lab
        b_end = other.end_lab 
        a_name = self.name
        b_name = other.name
        return {
            "default": {"d":ColorUtils.euclidian_distance(a_end, b_start),
                        "merge_point":"a_end->b_start", 
                        "name": f"{a_name}->{b_name}"
                               },
            "rev_b": {"d": ColorUtils.euclidian_distance(a_end, b_end),
                             "merge_point": "a_end->b_end", 
                             "name": f"{a_name}->rev({b_name})",
                             },                   
            "rev_a":{"d": ColorUtils.euclidian_distance(a_start, b_start),
                                "merge_point": "a_start->b_start",
                                "name":f"rev({a_name})->{b_name}",
                                },
            "rev_ab": {"d": ColorUtils.euclidian_distance(a_start, b_end), 
                               "merge_point":"a_start->b_end",
                               "name":f"rev({a_name})->rev({b_name})",
                               }
        }


class DevicePalettes:
    def __init__(self, names: list[str], data: dict[int, list]):
        self._pal = {}
        for id, p in data.items():
            try:
                name = names[id]
            except:
                name = ''
            self._tmp_pal = Palette(id, name , p )
            if self._tmp_pal.ptype == 'state_defined':
                continue
            self._pal[id] = self._tmp_pal
        for _, pal in self._pal.items():
            self._tmp_pal = pal
            setattr(self,self._tmp_pal.name, self._tmp_pal)
        delattr(self, '_tmp_pal')
    
    def build_distance_data(self):
        data = {} 
        for pal_a in self._pal.values():
            for pal_b in self._pal.values():
                if pal_a.name == pal_b.name:
                    continue
                if pal_a.name not in data.keys():
                    data[pal_a.name] = {}
                data[pal_a.name][pal_b.name] = pal_a.distance(pal_b)
        self.distance_data = data
        return data

