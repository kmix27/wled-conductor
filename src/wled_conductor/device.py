"""A single WLED controller, wrapped with typed state and segment addressing.

`Device` holds one controller's typed `State`, its effect and palette
metadata, presets, and the layout bookkeeping `Installation.set_layout()`
relies on. Setters (`on()`, `set_effect()`, `set_seg_kwargs()`, ...) only
queue changes on the local model and return the device for chaining;
`update()` pushes the queued diff in one request.

Custom and usermod palettes are fetched separately from `/json/palx`
(`fetch_custom_palette_data()`), because `/json`'s `palettes` list only
ever names WLED's built-ins.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import math
import warnings
from typing import Optional, Union

import aiohttp
from wled import WLED, WLEDInvalidResponseError
from yarl import URL

from wled_conductor.boundary_finder import DeviceIdentity
from wled_conductor.colors import Color, ColorUtils
from wled_conductor.live_view import LiveFeedTimeout, LiveFrame
from wled_conductor.models import (
    Bus,
    Segment,
    State,
    _classify_mutable_palette_ids,
    _is_v16_plus,
    _parse_wled_version,
)
from wled_conductor.segment_diff import (
    STRUCTURAL_2D,
    STRUCTURAL_DEFAULTS,
    DiffContext,
    DiffKind,
    StateDiff,
    diff_states,
    layout_command_fields,
)
from wled_conductor.palette_index import PaletteIndexStore
from wled_conductor.device_state import AppliedLayout, DeviceStateStore
from wled_conductor.parse_effect_metadata import parse_effects
from wled_conductor.effects import Effect
from wled_conductor.effect_defs import Effects
from wled_conductor._async import _fetch_sequential
from wled_conductor.const import APIRoutes as API
from wled_conductor.const import PaletteConstants as PC
from wled_conductor.palette_defs import Palettes
from wled_conductor.palette_sync import SyncedPaletteStore, _ensure_terminal_stop
from wled_conductor.palettes import Palette

logger = logging.getLogger(__name__)

REALTIME_UDP_PORT = 21324
"""WLED's UDP realtime port (`send_realtime()`)."""
_DNRGB = 4
_DNRGB_MAX_LEDS = 489
_PSAVE_POLL_INTERVAL = 0.05
_PSAVE_TIMEOUT = 3.0
"""Seconds `sync()` waits for a `psave` to show up in `/presets.json`."""


def _dnrgb_packets(frame: list, timeout: int) -> list[bytes]:
    """Split a whole-controller frame into WLED DNRGB realtime packets.

    Each packet is the protocol byte, the timeout in seconds, the first
    LED's index (big-endian), then RGB for up to 489 LEDs.

    Args:
        frame: One `(r, g, b)` per LED, from LED 0.
        timeout: Seconds WLED holds the frame; 0 ends realtime at once.

    Returns:
        The packets, in index order.
    """
    out = []
    for start in range(0, len(frame), _DNRGB_MAX_LEDS):
        chunk = frame[start : start + _DNRGB_MAX_LEDS]
        header = bytes([_DNRGB, timeout, start >> 8, start & 0xFF])
        out.append(header + bytes(v for rgb in chunk for v in rgb))
    return out


def _json_response_complete(resp) -> bool:
    """Return whether a `/json` response carries everything `Device` needs.

    WLED serializes `palettes` last into a shared buffer with no size
    check, so a memory-starved controller (ESP8266 after recent heap
    pressure) can silently drop it while still returning valid JSON.
    Checking up front turns that into a clear error instead of a
    `KeyError` deep inside `Device.__init__`.

    Args:
        resp: The parsed `/json` response.

    Returns:
        `True` if `resp` is a dict with `state`, `info`, `effects` and
        `palettes` keys.
    """
    # ESP8266 can truncate this response, dropping exactly "palettes".
    return isinstance(resp, dict) and {"state", "info", "effects", "palettes"} <= resp.keys()


def _normalize_named_entry(entry: tuple) -> tuple[str, Segment, set[str]]:
    """Normalize a layout entry to the `(name, Segment, tags)` form.

    Lets `stage_layout()` accept both shapes identically.

    Args:
        entry: A `(name, Segment)` pair or a `(name, Segment, tags)`
            triple, where `tags` is any iterable of strings.

    Returns:
        The triple form, with `tags` as a set (empty for a pair).
    """
    if len(entry) == 2:
        name, seg = entry
        return name, seg, set()
    name, seg, tags = entry
    return name, seg, set(tags)


class Device:
    """One physical WLED controller (one IP, one `/json` state).

    Build one with `await Device.create(ip)`. Setters queue changes on the
    local `state` and return the device, so calls chain; `await update()`
    pushes everything queued in a single request.

    Methods that take `seg_id` accept a segment selector: `None` (all
    segments), a segment id or list of ids, `"even"`/`"odd"`, `"grp_<n>"`
    (segments whose `grp` is `n`), or a named segment or list of names
    from the active layout.
    """

    def __init__(self, **kwargs):
        """Initialize from already-fetched responses.

        Prefer `Device.create()`, which fetches everything and finishes
        palette setup.

        Args:
            ip (required): The controller's IP address or hostname.
            _base (required): The parsed `/json` response.
            _fxdata (required): The parsed `/json/fxdata` response.
            _presets (required): The parsed `/presets.json` response.
            device_state_store (optional): Where applied layouts are
                recorded (see `device_state`). Defaults to `None`, which
                disables recording.
            synced_palette_store (optional): The `SyncedPaletteStore`
                that names this controller's synced custom palettes.
                Defaults to `None`, which leaves them unnamed.
        """
        self.ip = kwargs["ip"]
        """The controller's IP address or hostname."""
        self.ctrl_name: Optional[str] = None
        """The controller's label in its `Installation`, or `None`.

        Set by `Installation` after construction.
        """
        self._base = kwargs["_base"]
        self.state = State.from_json(self._base["state"])
        """The controller's local state model; setters queue changes here."""
        self._initial_seg_state = self.state.seg
        self.info = self._base["info"]
        """The raw `/json` `info` object."""
        self.effects = self._base["effects"]
        """Effect names, indexed by effect id."""
        self.palette_names = self._base["palettes"]
        """Built-in palette names (ids 0 to static count - 1) from `/json`."""
        self.state_history = [self.state.todict()]
        """Previous states, newest first (up to 50), walked by `revert()`."""
        self.post_history = []
        """Commands pushed by `post_state()`, newest first (up to 100)."""
        self.n_seg = len(self.state.seg)
        """Number of segments in the local model."""
        self.named_seg_index: dict[str, int] = {}
        """`{segment_name: segment_id}` for the active layout."""
        self.named_tags: dict[str, set[str]] = {}
        """`{segment_name: {tag, ...}}` declared by the active layout.

        Merged into `Installation.seg_tags` along with runtime tags.
        """
        self.maxseg_override: Optional[int] = None
        """Segment-count cap to use when firmware doesn't report `maxseg`."""
        # Set by stage_layout(); update() prunes/rolls back from these.
        self._pending_prune_from: Optional[int] = None
        self._pending_prune_maxseg: Optional[int] = None
        self._pre_layout_snapshot: Optional[dict] = None
        self.active_layout: Optional[str] = None
        """Name of the layout last staged or recorded for this controller.

        Includes a staged layout that hasn't been pushed yet (rolled back
        if the push fails). See `active_layout_source`.
        """
        self.active_layout_source: Optional[str] = None
        """Where `active_layout` came from.

        `"set_layout"` (staged this session), `"preset"` (restored by
        loading a synced preset), `"verified"` (seeded from the
        device-facts store and confirmed live by
        `Installation.create()`, so names resolve), `"stored"` (seeded
        from the store but not confirmed; names stay empty), or `None` (unknown;
        `Installation.layout_drift()` infers it).
        """
        self.applied_layout: Optional[AppliedLayout] = None
        """The last layout confirmed pushed, from this session or the store.

        Unlike `active_layout`, never describes a staged-but-unpushed
        layout.
        """
        self._device_state_store: Optional[DeviceStateStore] = kwargs.get("device_state_store")
        # (layout_name, [pushed entries]); becomes applied_layout after a successful push.
        self._staged_layout_record: Optional[tuple[Optional[str], list[dict]]] = None
        self.fxdata = kwargs['_fxdata']
        """The raw `/json/fxdata` response (effect parameter metadata)."""
        self._effects_metadata = parse_effects(self.effects, kwargs.get("_fxdata") or [])
        self.fx: Effects = Effects.lazy(
            lambda: Effects.from_metadata(
                self._effects_metadata, self.ctrl_name or self.ip, (self.info or {}).get("ver")
            )
        )
        """This controller's effect classes, generated from its fxdata.

        Holds the effects this controller reports. `d.fx.Rainbow(speed=40)`
        makes an effect value for `set_effect()`; `d.fx[9]` and
        `d.fx["Sparkle+"]` look effects up by id or WLED name, and
        `d.fx.params_of(...)` shows what this firmware has for one.
        Built on first use.
        See `Installation.fx` for the same effects across every
        controller, and
        [Effects](../guides/looks.md#effects-and-palettes).
        """
        self._set_presets_values(kwargs['_presets'])
        self.buses: Optional[list[Bus]] = None
        """Physical outputs from `/json/cfg`; `None` until `fetch_buses()`."""
        self.palette_data: Optional[dict[int, list]] = None
        """`{palette_id: raw_gradient_stops}`; `None` until palettes exist."""
        self._synced_palette_store: Optional[SyncedPaletteStore] = kwargs.get("synced_palette_store")
        self.palettes: Optional[Palettes] = None
        """This controller's palettes, with ids and gradient stops.

        `d.palettes.Lava` is a palette value for `set_pal()`;
        `d.palettes[8]` and `d.palettes["Red & Blue"]` look palettes up
        by id or name, `d.palettes.id_of(...)` resolves a value from any
        catalog, and `d.palettes.gradient(...)` holds its stops. Custom
        palettes are named from the synced-palette store. `None` until
        built (`create()` does it; `update_palettes()` rebuilds it).
        See `Installation.palettes` for every controller's palettes, and
        [Effects and palettes](../guides/looks.md#effects-and-palettes).
        """


    def __repr__(self) -> str:
        return f"Device @{self.ip}"

    @staticmethod
    def _keep_last_n(l:list[any],n:int ) -> list[any]:
        return l[:n]

    def _resolve_values(self, kwargs: dict) -> dict:
        """Replace effect and palette values with this controller's fields.

        Args:
            kwargs: `Segment` field updates, possibly with an `Effect`
                as `fx` or a `Palette` as `pal`.

        Returns:
            The updates with `fx` and `pal` as this controller's ids and
            the effect's parameters as slot keys; `kwargs` unchanged if
            neither holds a value.

        Raises:
            ValueError: If this controller lacks the effect, a set
                parameter or the palette, or a parameter is also given as
                a slot key.
        """
        effect, palette = kwargs.get("fx"), kwargs.get("pal")
        out = dict(kwargs)
        if isinstance(palette, Palette):
            if self.palettes is None:
                raise ValueError(f"{self.ctrl_name or self.ip}: palettes aren't built yet")
            out["pal"] = self.palettes.id_of(palette)
        if isinstance(effect, Effect):
            fields = self.fx.seg_fields(effect)
            clash = sorted((set(fields) - {"fx"}) & set(kwargs))
            if clash:
                raise ValueError(
                    f"{clash} set both by {effect!r} and as keywords; set each once"
                )
            out.update(fields)
        return out

    @property
    def maxseg(self) -> Optional[int]:
        """This controller's segment-count cap (`info.leds.maxseg`), or `None`.

        Not every firmware version reports it. `Installation.set_layout()`
        falls back to `maxseg_override` when this is `None`; set that (e.g.
        via the config's `"maxseg"` key) for such controllers. WLED's
        `MAX_NUM_SEGMENTS` is 16 on ESP8266, 32 on ESP32/ESP32-S2 without
        PSRAM, and 64 with PSRAM.
        """
        return ((self.info or {}).get("leds") or {}).get("maxseg")

    @property
    def _static_count(self) -> int:
        """Number of `/json/palx` entries that precede every mutable palette.

        State-defined (6) plus built-in palettes, i.e.
        `len(palette_names)`. Differs by firmware (66 built-ins on 0.16+,
        65 before) and anchors `PaletteIndexStore` page arithmetic.
        """
        return len(self.palette_names)

    @property
    def device_identity(self) -> DeviceIdentity:
        """This device's `DeviceIdentity`.

        MAC, IP and device id are read live off `info`, plus `ctrl_name` if
        an `Installation` registered one. The single construction path
        every store and `Installation` identity map builds on.
        """
        info = self.info or {}
        return DeviceIdentity(
            mac=info.get("mac"),
            ip=self.ip,
            name=self.ctrl_name,
            device_id=info.get("deviceId"),
        )

    @classmethod
    async def create(cls, ip, **kwargs) -> "Device":
        """Connect to a controller and build a fully initialized `Device`.

        Fetches `/json`, `/json/fxdata` and `/presets.json` one after
        another, seeds `applied_layout` from the device-facts store, and
        builds palettes (`update_palettes()`), which is cheap on repeat
        connects thanks to the palette index cache.

        Use it for a single-controller script. With several controllers,
        `Installation.load()` creates every `Device` for you.

        Args:
            ip: The controller's IP address or hostname.
            device_state_store (optional): A `DeviceStateStore` for applied
                layouts. Defaults to one at
                `~/.wled_conductor/device_state.json`.
            palette_index_store (optional): A `PaletteIndexStore` for
                palette caching. Defaults to one at
                `~/.wled_conductor/palette_index.json`.
            synced_palette_store (optional): The `SyncedPaletteStore`
                that names synced custom palettes. Defaults to one at
                `~/.wled_conductor/synced_palettes.json`.

        Returns:
            The connected device.

        Raises:
            WLEDInvalidResponseError: If the `/json` response is missing
                expected keys (see `_json_response_complete()`).

        See Also:
            - [`Installation.load()`][wled_conductor.installation.Installation.load]
            - [One controller](../guides/single-device.md)
        """
        async_base, async_fxdata, async_presets = await _fetch_sequential(
            ip, [API.JSON, API.FXDATA, API.PRESETS]
        )
        if not _json_response_complete(async_base):
            keys = (
                sorted(async_base.keys())
                if isinstance(async_base, dict)
                else type(async_base).__name__
            )
            raise WLEDInvalidResponseError(
                f"{ip}: /json response is missing expected keys (got {keys}) -- "
                "WLED can silently truncate this response under heap pressure "
                "right after serving other requests; see "
                "_json_response_complete()'s docstring."
            )
        store = kwargs.get("device_state_store")
        synced = kwargs.get("synced_palette_store")
        self = cls(
            ip=ip,
            _base=async_base,
            _fxdata=async_fxdata,
            _presets=async_presets,
            device_state_store=store if store is not None else DeviceStateStore(),
            synced_palette_store=synced if synced is not None else SyncedPaletteStore(),
        )
        self._seed_applied_layout()
        await self.update_palettes(store=kwargs.get("palette_index_store"))
        return self

    def _seed_applied_layout(self) -> None:
        """Seed `applied_layout`/`active_layout` from the device-facts store.

        Report-only: nothing is pushed, and a stored layout that no longer
        matches the config is left for `Installation.layout_drift()` to
        report. An unreadable store warns and seeds nothing.
        """
        store = self._device_state_store
        if store is None:
            return
        try:
            applied = store.applied(self.device_identity)
        except (OSError, ValueError) as e:
            warnings.warn(
                f"{self!r}: couldn't read the device-facts store {store.path} "
                f"({type(e).__name__}: {e}); the applied layout is unknown this session.",
                RuntimeWarning,
                stacklevel=3,
            )
            return
        if applied is not None:
            self.applied_layout = applied
            self.active_layout = applied.layout
            self.active_layout_source = "stored"

    def _record_applied_layout(self, layout_name: Optional[str], entries: list[dict]) -> None:
        """Record a pushed layout as `applied_layout` and in the store.

        The push already happened, so a store failure only warns.

        Args:
            layout_name: The layout's name.
            entries: The pushed entries (`{"id": ..., **fields}`).
        """
        applied = AppliedLayout.new(layout_name, entries)
        self.applied_layout = applied
        store = self._device_state_store
        if store is None:
            return
        try:
            store.record_applied(self.device_identity, applied)
        except (OSError, ValueError) as e:
            warnings.warn(
                f"{self!r}: layout {layout_name!r} was applied, but recording it in "
                f"{store.path} failed ({type(e).__name__}: {e}) -- a fresh session "
                "won't know it was applied.",
                RuntimeWarning,
                stacklevel=3,
            )

    def _adopt_preset_layout(
        self, layout_name: Optional[str], entries: list[dict], tags: dict[str, set[str]]
    ) -> None:
        """Take on the layout a just-loaded preset restored.

        Sets the segment names, tags, `active_layout` (source `"preset"`)
        and `applied_layout` as a `set_layout()` push of `entries` would,
        and records it in the device-facts store. Nothing is pushed: the
        preset already restored the geometry.

        Args:
            layout_name: The layout's name.
            entries: The layout's entries as `set_layout()` pushed them
                (`{"id": ..., **fields}`), names in `n`.
            tags: `{segment_name: tags}` to declare on the named segments.
        """
        self._load_layout_names(entries, tags)
        self.active_layout = layout_name
        self.active_layout_source = "preset"
        self._record_applied_layout(layout_name, entries)

    def _load_layout_names(self, entries: list[dict], tags: dict[str, set[str]]) -> None:
        """Point segment names and tags at a layout that's already live.

        Args:
            entries: The layout's entries as `set_layout()` pushed them
                (`{"id": ..., **fields}`), names in `n`.
            tags: `{segment_name: tags}` to declare on the named segments.
        """
        self.named_seg_index = {e.get("n") or "": e["id"] for e in entries}
        self.named_tags = {n: set(t) for n, t in tags.items() if t and n in self.named_seg_index}
        self.n_seg = len(entries)

    def _update_state_history(self):
        if self._pre_layout_snapshot is not None:
            # state.seg already holds the staged target; snapshot the pre-stage segments instead.
            snapshot = self.state.todict()
            snapshot["seg"] = [s.todict() for s in self._pre_layout_snapshot["seg"]]
            self.state_history = self._keep_last_n([snapshot] + self.state_history, 50)
        else:
            self.state_history = self._keep_last_n([self.state.todict()] + self.state_history, 50)

    def _update_post_history(self,data:dict[any,any])-> None:
        self.post_history = self._keep_last_n([data] + self.post_history, 100 )

    async def _post(self, uri, data=None):
        """Send a raw POST request to the controller.

        Args:
            uri: The endpoint path, e.g. `"/json/state"`.
            data: The JSON body.

        Returns:
            The parsed response.
        """
        handler = WLED(self.ip)
        resp = await handler.request(uri=uri, method="POST", data=data)
        await handler.close()
        return resp

    def _set_presets_values(self, raw_presets) ->None:
        """Parse a raw `/presets.json` response into the preset attributes."""
        self._raw_presets = raw_presets
        self.presets = State.presets_from_json(self._raw_presets)
        self._populated_preset_slots = set(self.presets.keys())
        self._available_preset_slots = set(range(1,251)).difference(self._populated_preset_slots)

    async def _update_presets(self) -> None:
        """Re-fetch `/presets.json` and refresh the preset attributes."""
        (raw_presets,) = await _fetch_sequential(self.ip, [API.PRESETS])
        self._set_presets_values(raw_presets)

    async def _await_preset_saved(self, preset_id: int, name: Optional[str]) -> bool:
        """Re-fetch `/presets.json` until a just-sent `psave` shows up in it.

        WLED writes a JSON-API `psave` from its main loop after the POST
        returns, so a read right after it can still show the old file.
        Polls until `preset_id` is present (named `name`, when given) or
        `_PSAVE_TIMEOUT` passes; the preset attributes hold the last read
        either way. An overwrite under an unchanged name passes on the
        first read, saved or not.

        Args:
            preset_id: The id the `psave` targeted.
            name: The `n` sent with it, or `None`.

        Returns:
            Whether the save showed up in time.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _PSAVE_TIMEOUT
        while True:
            await self._update_presets()
            saved = self.presets.get(preset_id)
            if saved is not None and (name is None or saved.n == name):
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(_PSAVE_POLL_INTERVAL)


    async def fetch_custom_palette_data(self, start_page: int = 0) -> dict[int, list]:
        """Page through `/json/palx` and return raw gradient data.

        Despite the name, this returns every entry from `start_page` on,
        including state-defined (0-5) and built-in ids on the early pages.
        `/json`'s `palettes` list only ever names WLED's built-ins, so
        custom and usermod palettes exist only here, as raw gradient stops
        with no name.

        Args:
            start_page: The first page to fetch. `update_palettes()` passes
                a cached page to skip known static data.

        Returns:
            `{palette_id: raw_gradient_stops}`.

        Warning:
            WLED 0.16 renumbered custom palettes to count down from 200
            (pre-16 counts down from 255). Presets saved before the
            upgrade still reference the old ids and silently resolve to
            whatever palette sits there now. Compare the gradient stops
            returned here against your original palette files to confirm
            which id is which before re-saving presets.
        """
        page = start_page
        max_page = None
        out: dict[int, list] = {}
        while max_page is None or page <= max_page:
            contents = await self._fetch_palx_page(page)
            max_page = contents["m"]
            out.update({int(pid): data for pid, data in contents.get("p", {}).items()})
            page += 1
        return out

    async def _fetch_palx_page(self, page: int) -> dict:
        """Fetch one page of `GET /json/palx?page=<page>`.

        Uses raw `aiohttp`, bypassing the `wled` client. Kept as the single
        network seam for palette paging, so tests can monkeypatch it.

        Args:
            page: The page number.

        Returns:
            The parsed page: `{"m": max_page, "p": {id: stops, ...}}`.
        """
        # python-wled has no /json/palx paging support: frenck/python-wled#2097.
        url = URL.build(scheme="http", host=self.ip, port=80, path=API.PALX, query={"page": page})
        async with aiohttp.ClientSession() as session:
            async with session.request(
                "GET", url, headers={"Accept": "application/json, text/plain, */*"}
            ) as response:
                return await response.json(content_type=None)

    @property
    def custom_palette_base(self) -> int:
        """The id this device's custom palettes count down from.

        200 on firmware 16.0.0+ (or an unknown version), 255 before --
        same rule `_classify_mutable_palette_ids()` uses,
        exposed here so `write_custom_palette()`/`Installation.
        push_palette()` don't have to re-derive it.
        """
        is_v16_plus = _is_v16_plus(_parse_wled_version((self.info or {}).get("ver")))
        return PC.WLED_CUSTOM_PALETTE_ID_BASE if is_v16_plus else PC.WLED_CUSTOM_PALETTE_ID_BASE_LEGACY

    @property
    def custom_palette_max(self) -> int:
        """This device's hard custom-palette slot cap.

        10 on ESP8266 (`const.h`'s `WLED_MAX_CUSTOM_PALETTES`, hardcoded
        regardless of flash/heap), `PaletteConstants.
        CUSTOM_PALETTE_MAX_DEFAULT` (129) everywhere else -- including an
        unrecognized `info.arch`, since every other known platform has
        more room, not less.
        """
        arch = str((self.info or {}).get("arch") or "").lower()
        if arch.startswith("esp8266"):
            return PC.CUSTOM_PALETTE_MAX_ESP8266
        return PC.CUSTOM_PALETTE_MAX_DEFAULT

    async def _post_upload(self, filename: str, body: bytes) -> None:
        """Upload a file to the controller's filesystem via `POST /upload`.

        Uses raw `aiohttp`, bypassing the `wled` client -- same rationale
        as `_fetch_palx_page()` (there's no file-upload support in
        `python-wled`), and the single network seam tests monkeypatch for
        this path. The multipart field name doesn't matter: firmware
        registers `/upload` via ESPAsyncWebServer's `onFileUpload`
        callback, which fires per uploaded file regardless of it
        (`wled_server.cpp`).

        Args:
            filename: The path to write, e.g. `"palette5.json"` (a
                leading `/` is added by firmware if missing).
            body: The file's raw bytes.

        Raises:
            RuntimeError: If the controller responds with a non-2xx
                status (e.g. the settings PIN is locked).
        """
        url = URL.build(scheme="http", host=self.ip, port=80, path=API.UPLOAD)
        data = aiohttp.FormData()
        data.add_field("file", body, filename=filename, content_type="application/json")
        async with aiohttp.ClientSession() as session:
            async with session.request("POST", url, data=data) as response:
                if response.status // 100 != 2:
                    text = await response.text()
                    raise RuntimeError(
                        f"{self.ip}: upload of {filename!r} failed with "
                        f"HTTP {response.status}: {text}"
                    )

    async def write_custom_palette(self, id: int, raw_stops: list[list]) -> None:
        """Write a custom palette's gradient data to a specific id.

        Converts `id` to this device's `/paletteN.json` file index
        (`custom_palette_base - id`) and runs `raw_stops` through
        `_ensure_terminal_stop()` before upload, so a palette propagated
        here is never missing the terminal 255 stop WLED's parser
        requires (see `palette_sync.py`). No reboot needed -- firmware
        reloads custom palettes live on upload -- but this device's own
        `self.palette_data`/`self.palettes` are
        stale until refreshed; callers (`Installation.push_palette()`)
        follow up with `update_palettes()`.

        Writes to this controller only. To give every controller the same
        palette at one id, use `Installation.push_palette()`.

        Args:
            id: The custom palette id to write (e.g. 198).
            raw_stops: Gradient stops, `[[pos, r, g, b], ...]` (the same
                shape `PaletteGradient.stops`/`/json/palx` use).

        Raises:
            ValueError: If `id` is past this device's valid custom range
                (below 72, or above `custom_palette_base`).
            RuntimeError: If the upload fails (see `_post_upload()`).

        See Also:
            - [`Installation.push_palette()`][wled_conductor.installation.Installation.push_palette]
        """
        n = self.custom_palette_base - id
        if n < 0:
            raise ValueError(
                f"{self.ip}: custom palette id {id} is above this device's "
                f"base ({self.custom_palette_base}) -- not a valid custom-palette id."
            )
        terminated = _ensure_terminal_stop(raw_stops)
        flat: list[int] = [v for stop in terminated for v in stop]
        body = json.dumps({"palette": flat}).encode("utf-8")
        await self._post_upload(f"palette{n}.json", body)
        # Keep the local snapshot in step without a round-trip: the custom
        # block now reaches at least down to id (an overwrite doesn't shrink it).
        if self.info is not None:
            self.info["cpalcount"] = max(self.info.get("cpalcount") or 0, n + 1)

    async def setup_palette_index(self, store: Optional[PaletteIndexStore] = None) -> Palettes:
        """Build palettes with a full `/json/palx` walk and cache the result.

        The slow path. Records where the mutable (custom/usermod) block
        starts and persists the static built-in block to a
        `PaletteIndexStore`, so later `update_palettes()` calls can skip
        it. Also builds distance-neighbor data (`top_n=10`), so every
        gradient has `.neighbors` from the first connect.

        Call this directly to force a full refresh when the cache can't be
        trusted for a reason `update_palettes()` can't detect: a custom
        palette edited in place, or replaced without changing the count.

        `create()` already indexes palettes; call this only to force a full re-
        read, for example after replacing custom palettes outside this session.

        Args:
            store: The palette index store. Defaults to one at
                `~/.wled_conductor/palette_index.json`.

        Returns:
            The rebuilt palettes (also set on `self.palettes`).

        See Also:
            - [`update_palettes()`][update_palettes]: the cheaper refresh.
        """
        store = store or PaletteIndexStore()
        identity = self.device_identity
        static_count = self._static_count

        page = 0
        max_page = None
        out: dict[int, list] = {}
        first_mutable_page: Optional[int] = None
        while max_page is None or page <= max_page:
            contents = await self._fetch_palx_page(page)
            max_page = contents["m"]
            for pid_str, raw in contents.get("p", {}).items():
                pid = int(pid_str)
                out[pid] = raw
                if pid >= static_count and first_mutable_page is None:
                    first_mutable_page = page
            page += 1
        if first_mutable_page is None:
            # No mutable palettes yet: point past the last page so the fast path finds nothing new.
            first_mutable_page = (max_page or 0) + 1

        self.palette_data = out
        self.palettes = self._build_palettes()

        builtin_data = {pid: raw for pid, raw in out.items() if 6 <= pid < static_count}
        store.set_index(
            identity,
            static_count=static_count,
            builtin_data=builtin_data,
            first_mutable_page=first_mutable_page,
            palcount=(self.info or {}).get("palcount"),
            ver=(self.info or {}).get("ver"),
        )
        # Only the built-in x built-in block is cached; mutable neighbors are this call's own result.
        await self.build_distance_data(store=store, top_n=10)
        return self.palettes

    async def update_palettes(self, store: Optional[PaletteIndexStore] = None) -> Palettes:
        """Build palettes, reusing the cached built-in block when possible.

        The fast path, and what `create()` calls. If the cached static
        block is still valid (`PaletteIndexStore.is_stale()` is false),
        fetches only the pages covering custom/usermod palettes (usually
        one or two) and merges them with the cached built-ins. Otherwise
        (first connect, or a firmware upgrade shifted the static block)
        falls back to `setup_palette_index()`.

        Always ends by rebuilding distance-neighbor data (`top_n=10`), so
        every gradient comes back with `.neighbors` populated. Built-in
        pairs come from the cache; every pair touching a mutable palette
        is recomputed, since those may have changed.

        Args:
            store: The palette index store. Defaults to one at
                `~/.wled_conductor/palette_index.json`.

        Returns:
            The rebuilt palettes (also set on `self.palettes`).

        Note:
            Ids 0-5 are never re-fetched on the fast path: they have no
            gradient stops.

        See Also:
            - [`setup_palette_index()`][setup_palette_index]: a full re-read.
        """
        store = store or PaletteIndexStore()
        identity = self.device_identity
        static_count = self._static_count

        if store.is_stale(identity, static_count):
            return await self.setup_palette_index(store)

        entry = store.get(identity)
        out: dict[int, list] = dict(entry["builtin_data"])
        fetched = await self.fetch_custom_palette_data(start_page=entry["first_mutable_page"])
        for pid, raw in fetched.items():
            if pid < static_count:
                # The resume page can still hold a few static entries; the cache has them.
                continue
            out[pid] = raw

        self.palette_data = out
        self.palettes = self._build_palettes()
        await self.build_distance_data(store=store, top_n=10)
        return self.palettes

    def _build_palettes(self) -> Palettes:
        """Build this controller's palette catalog from `palette_data`.

        Names custom palettes from the synced-palette store, if any.
        """
        synced = (
            self._synced_palette_store.names_for(self.device_identity.key)
            if self._synced_palette_store is not None
            else {}
        )
        return Palettes.from_device(
            self.palette_names,
            self.palette_data or {},
            info=self.info,
            synced_names=synced,
            label=self.ctrl_name or self.ip,
        )

    async def build_distance_data(
        self, store: Optional[PaletteIndexStore] = None, top_n: int = 10
    ) -> None:
        """Build palette blend-neighbor data, reusing cached built-in pairs.

        Wraps `PaletteCatalog.build_distance_data()`. Built-in x built-in
        pairs never change, so they're cached in the `PaletteIndexStore`;
        pairs involving a mutable (custom/usermod) palette are always
        recomputed. Results are stored, not returned: read
        `palettes.distance_data`, `palettes.nearest()` or each gradient's
        `.neighbors`.

        Only each built-in's `top_n` nearest built-in neighbors are cached:
        one ranked lower can never reach the global top `top_n`. A later
        call with a larger `top_n` than the cache was built at recomputes
        and re-caches.

        Args:
            store: The palette index store. Defaults to one at
                `~/.wled_conductor/palette_index.json`.
            top_n: How many nearest neighbors to keep per palette.

        Raises:
            RuntimeError: If palettes haven't been built yet.
        """
        if self.palettes is None:
            raise RuntimeError(
                f"{self!r}.palettes hasn't been built yet -- call "
                "`await device.update_palettes()` (or "
                "setup_palette_index()) first."
            )
        store = store or PaletteIndexStore()
        identity = self.device_identity
        entry = store.get(identity)
        raw_cached_bb = entry.get("bb_distance") if entry else None
        cached_top_n = entry.get("bb_top_n") if entry else None
        # A cache built at a smaller top_n may be missing a built-in that now qualifies.
        cache_usable = raw_cached_bb is not None and cached_top_n is not None and cached_top_n >= top_n
        cached_bb = raw_cached_bb if cache_usable else None

        self.palettes.build_distance_data(top_n=top_n, cached_bb=cached_bb)

        if not cache_usable and entry is not None:
            # (Re)cache each built-in's top_n nearest built-ins, never the full matrix.
            bb_ids = {pid for pid, g in self.palettes.gradients.items() if g.ptype == "builtin"}
            bb_distance = {
                pid: sorted(entries, key=lambda e: e["d"])[:top_n]
                for pid, entries in self.palettes.distance_data_by_id.items()
                if pid in bb_ids
            }
            store.set_bb_distance(identity, bb_distance, top_n=top_n)

    async def post_state(self, data=None):
        """Push a raw state command and replace `state` with the response.

        Records the command in `post_history`. Doesn't touch
        `state_history`; use `update()` for normal pushes.

        A low-level escape hatch: it sends exactly `data`, bypassing the
        queued-changes model. Normal code queues changes with the setters and
        pushes with `update()`.

        Args:
            data: The `/json/state` command body.
        """
        new_state = await self._post(uri=API.STATE, data=data)
        self.state = State.from_json(new_state)
        self._update_post_history(data=data)

    async def status_update(self):
        """Re-fetch `/json` and replace `state`, `info`, effects and palettes.

        Discards any staged-but-unpushed changes, including a staged
        `set_layout()`. Use `fetch_live()` for a read-only look.

        Use it to adopt what's live after the controller was changed elsewhere.
        `fetch_live()` reads the same data without replacing anything.

        Returns:
            The refreshed state, as `state.todict()`.

        See Also:
            - [`fetch_live()`][fetch_live]
            - [`changes_since()`][changes_since]
        """
        handler = WLED(self.ip)
        self._base = await handler.request(uri=API.JSON, method="GET")
        self.info = self._base["info"]
        self.effects = self._base["effects"]
        self.palette_names = self._base["palettes"]
        self.state = State.from_json(self._base["state"])
        await handler.close()
        return self.state.todict()

    async def fetch_live(self) -> dict:
        """Fetch `GET /json` without applying anything to the local model.

        Unlike `status_update()`, leaves `state` and `info` untouched, so a
        staged `set_layout()` survives. Used by read-only tools such as
        `changes_since()` and `Installation.layout_drift()`.

        Returns:
            The raw response (`state`/`info`/`effects`/`palettes`).

        Raises:
            WLEDInvalidResponseError: If the response is truncated (see
                `_json_response_complete()`).

        See Also:
            - [`status_update()`][status_update]: replace the model instead.
            - [`changes_since()`][changes_since]: compare instead.
        """
        handler = WLED(self.ip)
        try:
            base = await handler.request(uri=API.JSON, method="GET")
        finally:
            await handler.close()
        if not _json_response_complete(base):
            keys = sorted(base.keys()) if isinstance(base, dict) else type(base).__name__
            raise WLEDInvalidResponseError(
                f"{self.ip}: /json response is missing expected keys (got {keys}); "
                "see _json_response_complete()'s docstring."
            )
        return base

    async def fetch_live_frame(self, timeout: float = 3.0) -> LiveFrame:
        """Fetch one frame of the controller's live feed.

        The frame is what the LEDs show right now, as the WLED UI's Peek
        shows it: on a big controller only every `stride`-th LED (see
        `LiveFrame`). Read-only. Usually reached through
        `Installation.capture_view()`.

        Args:
            timeout: Seconds to wait for the frame.

        Returns:
            The frame.

        Raises:
            LiveFeedTimeout: If no frame arrives within `timeout`.
            ValueError: If the controller sends something that isn't a
                live frame.
        """
        led_count = self._led_count()
        data = await self._fetch_live_frame_bytes(timeout)
        return LiveFrame.parse(data, led_count)

    async def _fetch_live_frame_bytes(self, timeout: float) -> bytes:
        """Read one binary live-feed message from the WebSocket.

        Uses raw `aiohttp`, bypassing the `wled` client. Kept as the single
        network seam for the live feed, so tests can monkeypatch it.

        Args:
            timeout: Seconds to wait for the frame.

        Returns:
            The binary message.

        Raises:
            LiveFeedTimeout: If no frame arrives within `timeout`.
        """
        # python-wled's listen() only handles the WebSocket's JSON messages.
        url = URL.build(scheme="http", host=self.ip, port=80, path=API.WS)
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(url) as ws:
                await ws.send_json({"lv": True})
                try:
                    async with asyncio.timeout(timeout):
                        while True:
                            msg = await ws.receive()
                            if msg.type == aiohttp.WSMsgType.BINARY and msg.data[:1] == b"L":
                                break
                            if msg.type in (
                                aiohttp.WSMsgType.CLOSE,
                                aiohttp.WSMsgType.CLOSED,
                                aiohttp.WSMsgType.ERROR,
                            ):
                                raise LiveFeedTimeout(
                                    f"{self.ip}: the WebSocket closed before a live frame arrived"
                                )
                except TimeoutError as e:
                    if isinstance(e, LiveFeedTimeout):
                        raise
                    raise LiveFeedTimeout(
                        f"{self.ip}: no live frame within {timeout:g}s. WLED feeds "
                        "one live client at a time; close any WLED UI with Peek open."
                    ) from None
                await ws.send_json({"lv": False})
                return msg.data

    @contextlib.asynccontextmanager
    async def _live_socket(self):
        """Open the WebSocket for a long-lived live feed.

        Kept as the single network seam for streaming, so tests can
        monkeypatch it. Yields an `aiohttp` WebSocket: `send_json()`,
        `receive()`.
        """
        url = URL.build(scheme="http", host=self.ip, port=80, path=API.WS)
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(url, heartbeat=10) as ws:
                yield ws

    async def send_realtime(self, colors: dict, timeout: float = 2.0) -> None:
        """Light LEDs by global index for a while, without touching state.

        Sends one UDP realtime frame (WLED's DNRGB protocol, port 21324):
        the listed LEDs take their colors and every other LED goes dark,
        whatever the segments, effects or on/off state. WLED shows the
        frame until `timeout` passes without another, then goes back to
        exactly what it was showing; nothing is recorded and nothing
        needs restoring. Send frames repeatedly to animate. Needs
        "Receive UDP realtime" on in WLED's sync settings (the default).

        Use it to point at physical LEDs while a look is running, as
        `Installation.bind_view()` does. To change what the installation
        shows, set segments instead.

        Args:
            colors: `{global_index: color}`, each color a `Color` or an
                `(r, g, b)` tuple.
            timeout: Seconds WLED holds the frame, rounded up to whole
                seconds (1-254).

        Raises:
            ValueError: If an index is outside the controller's LEDs.

        See Also:
            - [`release_realtime()`][release_realtime]: hand the LEDs back
              at once.
        """
        count = self._led_count()
        frame = [(0, 0, 0)] * count
        for idx, color in colors.items():
            if not 0 <= idx < count:
                raise ValueError(f"{self.ip}: LED index {idx} outside 0-{count - 1}")
            rgb = color.list[:3] if isinstance(color, Color) else color
            frame[idx] = tuple(int(v) for v in rgb[:3])
        await self._send_udp(_dnrgb_packets(frame, max(1, min(254, math.ceil(timeout)))))

    async def release_realtime(self) -> None:
        """End a `send_realtime()` frame now, rather than at its timeout.

        Sends a frame with a zero timeout, so WLED returns to its own
        state at once.
        """
        await self._send_udp(_dnrgb_packets([(0, 0, 0)] * self._led_count(), 0))

    def _led_count(self) -> int:
        """Return `info.leds.count`; raise `ValueError` if unknown."""
        led_count = ((self.info or {}).get("leds") or {}).get("count")
        if not led_count:
            raise ValueError(f"{self.ip}: info.leds.count is unknown; connect with create() first")
        return led_count

    async def _send_udp(self, packets: list[bytes]) -> None:
        """Send UDP realtime packets to the controller.

        Kept as the single network seam for realtime, so tests can
        monkeypatch it.

        Args:
            packets: The datagrams, in order.
        """
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(
            asyncio.DatagramProtocol, remote_addr=(self.ip, REALTIME_UDP_PORT)
        )
        try:
            for packet in packets:
                transport.sendto(packet)
        finally:
            transport.close()

    def diff_context(self, base: Optional[dict] = None) -> DiffContext:
        """Build a `segment_diff.DiffContext` for this device.

        Pass the same `fetch_live()` response the compared segments came
        from: on pre-16 firmware, per-segment light capabilities come from
        `info.leds.seglc`, which is positional over that response's
        segments. Without `base`, the cached `info` is used and `lc` is
        known only for segments that report it themselves (16+); unknown
        capability disables gating rather than guessing.

        Args:
            base: A raw `/json` response, or `None` to use cached data.

        Returns:
            The diff context.
        """
        if base is None:
            info = dict(self.info or {})
            # cached seglc may describe a different segment array than
            # self.state now holds (after a sync or a staged layout) -- drop it
            info["leds"] = {k: v for k, v in (info.get("leds") or {}).items() if k != "seglc"}
            base = {
                "info": info,
                "state": {"seg": [s.todict() for s in (self.state.seg or [])]},
                "palettes": self.palette_names,
            }
        info = base.get("info") or {}
        mutable = _classify_mutable_palette_ids(
            info.get("cpalcount"), info.get("umpalcount"), _parse_wled_version(info.get("ver"))
        )
        return DiffContext.from_json(
            base,
            effects=self._effects_metadata,
            label=self.ctrl_name or self.ip,
            identity=self.device_identity.key,
            mutable_palettes=mutable,
            palette_identity=self.palettes._identity if self.palettes is not None else None,
        )

    async def changes_since(self, snapshot=None) -> StateDiff:
        """Report what changed on the device since a reference state.

        Read-only: a `LIVE` diff (`segment_diff.diff_states()`) of a fresh
        `fetch_live()` against the reference. With no `snapshot`, the
        reference is the local model, so the answer is "what changed
        outside wled_conductor", e.g. edits in the WLED app. Effect
        parameters, color slots and the palette are only reported when the
        running effect uses them, and colors/palette/`cct` only where the
        segment's light capabilities make them visible.

        Use it to see what changed outside this session, including effects,
        colors and palettes, which `Installation.layout_drift()` doesn't cover.

        Args:
            snapshot: A `snapshot()` or `state_history` dict, a `State`,
                or `None` for the local model.

        Returns:
            The state diff (reference side labeled `"before"`, live side
            `"live"`).

        Raises:
            RuntimeError: If `snapshot` is `None` while a `set_layout()` is
                staged but not synced (the local model isn't live state).

        See Also:
            - [`Installation.layout_drift()`][wled_conductor.installation.Installation.layout_drift]:
              structure, every controller.
            - [Drift](../concepts/drift.md#what-changed-on-one-controller)
        """
        if snapshot is None:
            if self._pending_prune_from is not None:
                raise RuntimeError(
                    f"{self!r}: a set_layout() is staged but not synced, so the local "
                    "model isn't live state -- sync() first, or pass snapshot="
                )
            reference = self.state
        else:
            reference = snapshot
        base = await self.fetch_live()
        live = State.from_json(base["state"])
        ctx = self.diff_context(base)
        return diff_states(
            reference,
            live,
            DiffKind.LIVE,
            dataclasses.replace(ctx, label="before"),
            dataclasses.replace(ctx, label="live"),
        )

    async def fetch_buses(self) -> list[Bus]:
        """Fetch the physical output configuration from `GET /json/cfg`.

        Each `hw.led.ins[]` entry pairs GPIO pin(s) with the global pixel
        range they drive (see `Bus`). Fetched lazily rather than in
        `create()`, since most tools never need it;
        `Installation.mark_boundary()`/`get_boundaries()` call it
        automatically.

        Returns:
            The buses (also cached on `self.buses`).
        """
        cfg = await self._fetch_cfg()
        ins = ((cfg.get("hw") or {}).get("led") or {}).get("ins") or []
        self.buses = [Bus.from_json(b) for b in ins]
        return self.buses

    async def _fetch_cfg(self) -> dict:
        """Fetch the controller's whole configuration, `GET /json/cfg`."""
        handler = WLED(self.ip)
        try:
            return await handler.request(uri=API.CFG, method="GET")
        finally:
            await handler.close()

    def bus_for_index(self, global_index: int) -> Bus:
        """Return the physical bus that drives a global pixel index.

        Args:
            global_index: A device-wide pixel index (the space
                `Segment.start`/`stop` use). For a segment-local index,
                add the segment's `start` first.

        Returns:
            The covering bus.

        Raises:
            RuntimeError: If `fetch_buses()` hasn't been called yet.
            ValueError: If no configured bus covers the index.
        """
        if self.buses is None:
            raise RuntimeError(
                f"{self!r}.buses hasn't been fetched yet -- call "
                "`await device.fetch_buses()` first (Installation."
                "mark_boundary()/get_boundaries() do this automatically)."
            )
        for bus in self.buses:
            if bus.covers(global_index):
                return bus
        raise ValueError(f"{self!r}: no configured bus covers global index {global_index}")

    def _target_seg(self, arg):
        """Resolve a segment selector into a list of segment ids.

        Args:
            arg: `None` (all segments), an int or list of ints (ids),
                `"even"`/`"odd"`, `"grp_<n>"` (match `Segment.grp`), a
                named segment, or a list of named segments.

        Returns:
            The matching segment ids.

        Raises:
            ValueError: If `arg` has an unsupported type, or names are
                used before any layout is set.
            KeyError: If a name isn't a named segment.
        """
        if arg is None:
            return list(range(self.n_seg))
        if isinstance(arg, str):
            _type = "sstr"
        elif isinstance(arg, int) or all(isinstance(item, int) for item in arg):
            _type = "int"
        elif all(isinstance(item, str) for item in arg):
            _type = "lstr"
        else:
            raise ValueError(f"Unsupported argument type {type(arg)}")

        if _type == "int":
            return arg
        if _type == "sstr":
            evenodd = {"even": 0, "odd": 1}
            if arg in evenodd.keys():
                return [i for i in range(self.n_seg) if i % 2 == evenodd[arg]]
            if arg.startswith("grp_"):
                _grp = int(arg.split("_")[1])
                return [i for i, seg in enumerate(self.state.seg) if seg.grp == _grp]
            arg = [arg]
        if len(self.named_seg_index) == 0:
            raise ValueError(f"Named segments not set for {self!r}")
        if not all(k in self.named_seg_index.keys() for k in arg):
            missing = set(arg).difference(self.named_seg_index.keys())
            raise KeyError(
                f"{missing} is not a named segment. "
                f"named segments are {list(self.named_seg_index.keys())}"
            )
        return [self.named_seg_index[k] for k in arg]

    def _seg_kwargs(self, seg_id=None, **kwargs):
        """Queue `Segment` field updates on the selected segments.

        Args:
            seg_id: Segment selector (see `Device`).
            **kwargs: `Segment` fields to set; see `set_seg_kwargs()`.

        Returns:
            This device, for chaining.
        """
        self.state.seg_id_update(self._target_seg(seg_id), self._resolve_values(dict(**kwargs)))
        return self

    def _state_kwargs(self, **kwargs):
        """Queue top-level `State` field updates.

        Args:
            **kwargs: `State` fields to set; see `set_state_kwargs()`.

        Returns:
            This device, for chaining.
        """
        self.state.update(dict(**kwargs))
        return self

    _INHERITABLE_APPEARANCE_FIELDS = ("fx", "pal", "col", "sx", "ix", "c1", "c2", "c3")

    # Layouts are structure only: stage_layout() sends every one of these for
    # every staged segment (entry value, else WLED's firmware default), so a
    # reused segment id can't carry over structure from a previous preset.
    # "bm" is only parsed on 16.0+; older firmware ignores the key.
    _LAYOUT_STRUCTURAL_DEFAULTS = STRUCTURAL_DEFAULTS
    # 2D-only structural fields: sent only when an entry sets them (not verified on 2D hardware).
    _LAYOUT_STRUCTURAL_2D = STRUCTURAL_2D

    @classmethod
    def _ignored_layout_fields(cls, name: str, seg: Segment) -> list[str]:
        """List fields on a layout entry that `stage_layout()` won't send.

        Anything outside geometry, the structural fields and the name,
        plus a `Segment.n` that differs from the entry's config name (the
        config name always wins), so `stage_layout()` can warn instead of
        dropping them silently.

        Args:
            name: The entry's config name.
            seg: The entry's segment.

        Returns:
            Field names (and a note for a mismatched `n`).
        """
        applied = (
            {"id", "start", "stop", "n"}
            | set(cls._LAYOUT_STRUCTURAL_DEFAULTS)
            | set(cls._LAYOUT_STRUCTURAL_2D)
        )
        ignored = [k for k, v in seg.todict().items() if k not in applied]
        if seg.n is not None and seg.n != name:
            ignored.append(f"n={seg.n!r} (CFG name {name!r} is used instead)")
        return ignored

    @staticmethod
    def _appearance_source_for(
        seg: Segment, old_segs: list[Segment]
    ) -> Optional[Segment]:
        """Pick the old segment a brand-new segment id inherits its look from.

        Prefers the old segment whose range contains the new segment's
        start pixel; with overlapping old segments (overlay layers), the
        lowest id wins, matching WLED's bottom-to-top compositing. Falls
        back to the old segment with the largest overlap.

        Args:
            seg: The new segment.
            old_segs: The pre-stage segments.

        Returns:
            The source segment, or `None` if nothing overlaps.
        """
        if seg.start is None:
            return None
        contains = [
            s
            for s in old_segs
            if s.start is not None and s.stop is not None and s.start <= seg.start < s.stop
        ]
        if contains:
            return contains[0]
        if seg.stop is None:
            return None
        best, best_overlap = None, 0
        for s in old_segs:
            if s.start is None or s.stop is None:
                continue
            overlap = min(seg.stop, s.stop) - max(seg.start, s.start)
            if overlap > best_overlap:
                best, best_overlap = s, overlap
        return best

    def stage_layout(
        self,
        entries: list[tuple],
        maxseg: int,
        inherit_appearance: bool = True,
        layout_name: Optional[str] = None,
    ) -> None:
        """Stage a layout as this device's pending segment geometry.

        No network I/O; called by `Installation.set_layout()`. Replaces the
        local segments with the layout's, each marked dirty so the next
        `update()` sends its full structure: `start`/`stop`, `n` (always
        the config name) and every structural field (`rev`/`mi`/`grp`/
        `spc`/`of`/`bm`, the entry's value or WLED's default), so nothing
        from a previous preset leaks onto a reused id. 2D structural
        fields are sent only when the entry sets them. `named_seg_index`
        and `n_seg` update immediately, so a `seg(seg_kwd=...)` chained
        right after resolves against the new layout.

        Segment ids that already existed keep whatever effect was running
        (appearance is never sent for them), so a shrinking layout's
        surviving ids simply stretch their effect. Brand-new ids have no
        live look to keep; with `inherit_appearance`, each is seeded with
        the `fx`/`pal`/`col`/`sx`/`ix`/`c1`-`c3` of the old segment under
        its start pixel. Appearance calls chained after `set_layout()`
        overwrite these seeds before the push.

        `update()` then deletes every id from `len(entries)` up to
        `maxseg`, giving the layout full ownership of the segment array
        without a live fetch, and rolls everything back if the push fails.

        Normally called through `Installation.set_layout()`, which also keeps
        the installation's names in step.

        Args:
            entries: The layout's resolved `(name, Segment)` or
                `(name, Segment, tags)` entries, in id order.
            maxseg: The controller's segment cap; ids up to it are pruned.
            inherit_appearance: Whether brand-new ids inherit the look of
                the old segment they cover. `False` leaves them on WLED's
                default (solid orange).
            layout_name: Recorded as `active_layout`
                (`active_layout_source="set_layout"`) and, once pushed, as
                `applied_layout`.

        Warns:
            RuntimeWarning: If entries carry fields a layout doesn't
                apply (appearance, `on`, segment `bri`, ...) or a
                `Segment.n` that differs from the config name.

        Note:
            Segment updates queued against the old ids before this call
            are discarded. Chain appearance calls after `set_layout()`,
            not before. A second `stage_layout()` before a push snapshots
            the first's staged state, so a failed push only undoes the
            most recent call.

        See Also:
            - [`Installation.set_layout()`][wled_conductor.installation.Installation.set_layout]
            - [Layouts and
              boundaries](../concepts/layouts.md#switching-layouts)
        """
        old_segs = self.state.seg
        old_by_id = {s.id: s for s in old_segs}
        self._pre_layout_snapshot = {
            "seg": self.state.seg,
            "seg_map": dict(self.state._seg_map),
            "named_seg_index": dict(self.named_seg_index),
            "named_tags": dict(self.named_tags),
            "n_seg": self.n_seg,
            "active_layout": self.active_layout,
            "active_layout_source": self.active_layout_source,
        }
        normalized = [_normalize_named_entry(e) for e in entries]
        ignored = {
            name: fields
            for name, seg, _tags in normalized
            if (fields := self._ignored_layout_fields(name, seg))
        }
        if ignored:
            warnings.warn(
                f"{self!r}: layout entries carry fields set_layout() doesn't "
                "apply (layouts are structure only -- chain appearance after "
                "set_layout(), e.g. .seg(...), or use a preset): "
                + "; ".join(f"{n!r}: {', '.join(f)}" for n, f in ignored.items()),
                RuntimeWarning,
                stacklevel=3,
            )
        new_segs = []
        pushed_entries = []
        for name, seg, _tags in normalized:
            staged = Segment(id=seg.id)
            fields = layout_command_fields(name, seg)
            pushed_entries.append({"id": seg.id, **fields})
            if inherit_appearance and seg.id not in old_by_id:
                source = self._appearance_source_for(seg, old_segs)
                if source is not None:
                    for attr in self._INHERITABLE_APPEARANCE_FIELDS:
                        value = getattr(source, attr)
                        if value is not None:
                            fields[attr] = value
            staged.update(fields)
            new_segs.append(staged)
        self.state.seg = new_segs
        self.state._seg_map = {s.id: s for s in new_segs}
        self.state._updated.add("seg")
        self.named_seg_index = {name: seg.id for name, seg, _tags in normalized}
        self.named_tags = {name: tags for name, seg, tags in normalized if tags}
        self.n_seg = len(normalized)
        self._pending_prune_from = len(normalized)
        self._pending_prune_maxseg = maxseg
        self.active_layout = layout_name
        self.active_layout_source = "set_layout"
        self._staged_layout_record = (layout_name, pushed_entries)

    async def update(self, record_history: bool = True) -> "Device":
        """Push the pending diff to the device.

        With a staged layout, also deletes (`stop=0`) every segment id from
        the layout's count up to its `maxseg`. If the push fails, all of
        `stage_layout()`'s local changes roll back, so the model never
        claims a layout that wasn't applied. Only after a successful push
        is the layout recorded as `applied_layout` and written to the
        device-facts store (a store failure only warns).

        A pushed `ps`/`pl`/`playlist` is applied asynchronously by WLED, so
        `state` is re-fetched afterwards. A `psave` is written asynchronously too, so
        `presets` is re-fetched until the saved preset shows up in it (up
        to a few seconds).

        The single-controller counterpart of `Installation.sync()`, which calls
        it on every controller at once. Logs the command it sent at
        `DEBUG` (see `show_log()`).

        Args:
            record_history: Whether to push the pre-command state onto
                `state_history`. `False` is for callers managing their own
                restore point (`snapshot()`/`restore()`).

        Returns:
            This device, for chaining.

        Raises:
            WLEDError: If the push fails; any staged layout is rolled back
                first, then the error is re-raised.

        See Also:
            - [`Installation.sync()`][wled_conductor.installation.Installation.sync]
            - [`revert()`][revert]: step back.
        """
        command = self.state.tocommand()
        if self._pending_prune_from is not None:
            prune_cmds = [
                {"id": i, "stop": 0}
                for i in range(self._pending_prune_from, self._pending_prune_maxseg)
            ]
            if prune_cmds:
                command["seg"] = command.get("seg", []) + prune_cmds
        pushed_layout = self._staged_layout_record if self._pending_prune_from is not None else None
        has_deferred_apply = any(k in ("ps", "pl", "playlist") for k in command)
        has_preset_updates = "psave" in command
        if record_history:
            # capture state as it was *before* this command -- this doesn't
            # depend on the upcoming response at all, so it's unaffected by
            # whether that response will be stale.
            self._update_state_history()
        try:
            await self.post_state(data=command)
        except Exception:
            if self._pre_layout_snapshot is not None:
                snap = self._pre_layout_snapshot
                self.state.seg = snap["seg"]
                self.state._seg_map = snap["seg_map"]
                self.named_seg_index = snap["named_seg_index"]
                self.named_tags = snap["named_tags"]
                self.n_seg = snap["n_seg"]
                self.active_layout = snap["active_layout"]
                self.active_layout_source = snap["active_layout_source"]
                self._staged_layout_record = None
                self._pending_prune_from = None
                self._pending_prune_maxseg = None
                self._pre_layout_snapshot = None
            raise
        self._pending_prune_from = None
        self._pending_prune_maxseg = None
        self._pre_layout_snapshot = None
        self._staged_layout_record = None
        if pushed_layout is not None:
            self._record_applied_layout(*pushed_layout)
        if has_deferred_apply:
            # WLED applies ps/pl/playlist asynchronously -- the response we
            # just got reflects state from *before* the preset/playlist
            # actually loads. Force a fresh read so self.state is correct.
            await self.status_update()
        if has_preset_updates:
            await self._await_preset_saved(command["psave"], command.get("n"))
        logger.debug("%r ran command: %s", self, command)
        return self

    def _diff_command(self, target_state: dict) -> dict:
        """Return the command that moves the current state to `target_state`.

        Args:
            target_state: A full-state dict (`state.todict()`,
                `snapshot()`, a `state_history` entry).

        Returns:
            Only the top-level fields that differ.
        """
        cur_state = self.state.todict()
        return {k: v for k, v in target_state.items() if v != cur_state.get(k)}

    async def revert(self, steps: int = 1):
        """Return the device to an earlier entry of `state_history`.

        Args:
            steps: How many entries back to go.

        Returns:
            The resulting state, as `state.todict()`.

        See Also:
            - [`Installation.revert()`][wled_conductor.installation.Installation.revert]:
              every controller.
            - [`snapshot()`][snapshot], [`restore()`][restore]: an exact
              moment, off the record.
        """
        previous_state = self.state_history[steps]
        await self.post_state(data=self._diff_command(previous_state))
        self._update_state_history()
        return self.state.todict()

    def snapshot(self) -> dict:
        """Capture the full current state as a plain dict.

        Independent of `state_history`: pair with `restore()` to return to
        an exact prior state without leaving scratch work on the undo
        stack `revert()` walks. Reads the local model; nothing is fetched.

        Returns:
            The state, as `state.todict()`.

        See Also:
            - [`restore()`][restore]
            - [`revert()`][revert]: undo history instead.
        """
        # ToDO force a fetch?
        return self.state.todict()

    async def restore(self, snapshot: dict) -> "Device":
        """Push whatever is needed to return to a `snapshot()`.

        Unlike `revert()`, never touches `state_history`.

        Args:
            snapshot: A dict from `snapshot()`.

        Returns:
            This device, for chaining.
        """
        await self.post_state(data=self._diff_command(snapshot))
        return self

    def on(self) -> "Device":
        """Queue turning the light on.

        Returns:
            This device, for chaining.
        """
        self.state.update({"on": True})
        return self

    def off(self) -> "Device":
        """Queue turning the light off.

        Returns:
            This device, for chaining.
        """
        self.state.update({"on": False})
        return self

    def reverse(self, seg_id=None) -> "Device":
        """Queue reversing segments (`rev=True`).

        Args:
            seg_id: Segment selector (see `Device`). Defaults to all
                segments.

        Returns:
            This device, for chaining.
        """
        return self._seg_kwargs(seg_id, rev=True)

    def unreverse(self, seg_id=None) -> "Device":
        """Queue un-reversing segments (`rev=False`).

        Args:
            seg_id: Segment selector (see `Device`). Defaults to all
                segments.

        Returns:
            This device, for chaining.
        """
        return self._seg_kwargs(seg_id, rev=False)

    def bri(self, val: int) -> "Device":
        """Queue a master brightness change.

        Args:
            val: Brightness, 0-255.

        Returns:
            This device, for chaining.
        """
        return self._state_kwargs(bri=val)

    def set_effect(self, fx: Union[Effect, int], seg_id=None) -> "Device":
        """Queue an effect change, with its parameters.

        Args:
            fx: An effect value (`d.fx.Rainbow(speed=40)`), which also
                sets the parameters it carries, or an effect id.
            seg_id: Segment selector (see `Device`). Defaults to all
                segments.

        Returns:
            This device, for chaining.

        Raises:
            ValueError: If this controller lacks the effect or a
                parameter the value sets.

        See Also:
            - [`fx`][fx]: this controller's effect classes.
        """
        return self._seg_kwargs(seg_id, fx=fx)

    def set_pal(self, pal: Union[Palette, int], seg_id=None) -> "Device":
        """Queue a palette change.

        Args:
            pal: A palette value (`d.palettes.Lava`), resolved to this
                controller's id, or a palette id (see `Segment.pal`).
            seg_id: Segment selector (see `Device`). Defaults to all
                segments.

        Returns:
            This device, for chaining.

        Raises:
            ValueError: If this controller doesn't have the palette.

        See Also:
            - [`palettes`][palettes]: this controller's palettes.
        """
        return self._seg_kwargs(seg_id, pal=pal)

    def set_speed(self, sx: int, seg_id=None) -> "Device":
        """Queue an effect speed change.

        Args:
            sx: Effect speed, 0-255.
            seg_id: Segment selector (see `Device`). Defaults to all
                segments.

        Returns:
            This device, for chaining.
        """
        return self._seg_kwargs(seg_id, sx=sx)

    def set_seg_kwargs(self, seg_id=None, **kwargs) -> "Device":
        """Queue arbitrary `Segment` field updates on the selected segments.

        Each keyword is a `Segment` field (WLED wire key); see `Segment`
        for ranges and step/random forms. Keys that aren't `Segment`
        fields are ignored.

        The general form: any segment field. The other setters are shorthands
        for one field.

        Args:
            seg_id: Segment selector (see `Device`). Defaults to all
                segments.
            on (optional): Turn the segment on or off. Defaults to
                unchanged.
            bri (optional): Segment brightness, 0-255. Defaults to
                unchanged.
            col (optional): Color slots, e.g. `[[255, 0, 0], [0, 0, 0],
                [0, 0, 0]]`; each slot also accepts a `Color`, a
                `named_colors.Colors` member, or a hex string. Defaults
                to unchanged.
            fx (optional): An effect value (see `fx`) or effect id.
                Defaults to unchanged.
            sx (optional): Effect speed, 0-255. Defaults to unchanged.
            ix (optional): Effect intensity, 0-255. Defaults to unchanged.
            pal (optional): A palette value (see `palettes`), resolved on
                this controller, or a palette id. Defaults to unchanged.
            c1 (optional): Custom slider 1, 0-255. Defaults to unchanged.
            c2 (optional): Custom slider 2, 0-255. Defaults to unchanged.
            c3 (optional): Custom slider 3, 0-31. Defaults to unchanged.
            o1 (optional): Effect option 1. Defaults to unchanged.
            o2 (optional): Effect option 2. Defaults to unchanged.
            o3 (optional): Effect option 3. Defaults to unchanged.
            rev (optional): Reverse the segment. Defaults to unchanged.
            mi (optional): Mirror the segment. Defaults to unchanged.
            of (optional): Offset. Defaults to unchanged.
            grp (optional): Grouping, 0-255. Defaults to unchanged.
            spc (optional): Spacing, 0-255. Defaults to unchanged.
            cct (optional): White temperature. Defaults to unchanged.
            bm (optional): Blend mode (WLED 16.0+). Defaults to
                unchanged.
            frz (optional): Freeze the effect. Defaults to unchanged.
            n (optional): Segment name. Defaults to unchanged.

        Returns:
            This device, for chaining.

        See Also:
            - [`Installation.seg()`][wled_conductor.installation.Installation.seg]:
              across controllers, by name or tag.
            - [`Segment`][Segment]: every field.
        """
        return self._seg_kwargs(seg_id, **kwargs)

    def set_state_kwargs(self, seg_id=None, **kwargs) -> "Device":
        """Queue arbitrary top-level `State` field updates.

        Each keyword is a `State` field (WLED wire key); see `State`.
        Keys that aren't `State` fields are ignored.

        Args:
            seg_id: Ignored; accepted for symmetry with `set_seg_kwargs()`.
            on (optional): Turn the light on or off (`"t"` toggles).
                Defaults to unchanged.
            bri (optional): Master brightness, 0-255. Defaults to
                unchanged.
            transition (optional): Crossfade time in 100 ms units (5
                seconds is `5 * 10`). Defaults to unchanged.
            tt (optional): Crossfade time for this call only, in 100 ms
                units (5 seconds is `5 * 10`). Defaults to unchanged.
            ps (optional): Preset id to load; a playlist preset starts
                its playlist. Defaults to unchanged.
            playlist (optional): A playlist to start now, unsaved (see
                `State.playlist`). Defaults to none.
            psave (optional): Save the current state to this preset id.
                Defaults to no save.
            n (optional): Name for a `psave`. Defaults to none.
            ib (optional): Include brightness in a `psave`. Defaults to
                WLED's default.
            sb (optional): Include segment bounds in a `psave`. Defaults
                to WLED's default.
            sc (optional): Save only selected segments in a `psave`.
                Defaults to WLED's default.
            pdel (optional): Delete this preset id. Defaults to none.
            nl (optional): Nightlight settings dict. Defaults to
                unchanged.
            udpn (optional): UDP sync settings dict. Defaults to
                unchanged.
            mainseg (optional): Main segment id. Defaults to unchanged.
            np (optional): Advance the running playlist. Defaults to no.
            bs (optional): Blending style (WLED 16.0+). Defaults to
                unchanged.

        Returns:
            This device, for chaining.

        See Also:
            - [`Installation.state()`][wled_conductor.installation.Installation.state]:
              every controller.
            - [`State`][State]: every field.
        """
        return self._state_kwargs(**kwargs)

    def _set_indexed_color(self, color: Color, color_idx: int = 0, seg_id=None) -> "Device":
        color = ColorUtils.coerce_color(color)

        def _with_color_set(seg):
            cur = seg.col if seg.col is not None else [
                Color(0, 0, 0).list,
                Color(0, 0, 0).list,
                Color(0, 0, 0).list,
            ]
            cur = list(cur)
            while len(cur) <= color_idx:
                cur.append(Color(0, 0, 0).list)
            cur[color_idx] = color
            return cur

        if seg_id is not None:
            target_ids = self._target_seg(seg_id)
            if isinstance(target_ids, int):
                target_ids = [target_ids]
            for sid in target_ids:
                cur = _with_color_set(self.state._seg_map[sid])
                self.state.seg_id_update(sid, {"col": cur})
        else:
            for i in range(len(self.state.seg)):
                cur = _with_color_set(self.state.seg[i])
                self.state.seg_id_update(i, {"col": cur})
        return self

    def set_primary_color(self, color: Color, seg_id=None) -> "Device":
        """Queue a primary color (slot 0) change.

        Args:
            color: The new color. Also accepts a
                `named_colors.Colors` member or a hex string
                (`ColorUtils.coerce_color()`).
            seg_id: Segment selector (see `Device`). Defaults to all
                segments.

        Returns:
            This device, for chaining.
        """
        return self._set_indexed_color(color, 0, seg_id)

    def set_secondary_color(self, color: Color, seg_id=None) -> "Device":
        """Queue a secondary (background) color (slot 1) change.

        Args:
            color: The new color. Also accepts a
                `named_colors.Colors` member or a hex string
                (`ColorUtils.coerce_color()`).
            seg_id: Segment selector (see `Device`). Defaults to all
                segments.

        Returns:
            This device, for chaining.
        """
        return self._set_indexed_color(color, 1, seg_id)

    def set_tertiary_color(self, color: Color, seg_id=None) -> "Device":
        """Queue a tertiary color (slot 2) change.

        Args:
            color: The new color. Also accepts a
                `named_colors.Colors` member or a hex string
                (`ColorUtils.coerce_color()`).
            seg_id: Segment selector (see `Device`). Defaults to all
                segments.

        Returns:
            This device, for chaining.
        """
        return self._set_indexed_color(color, 2, seg_id)

    def set_all_black(self, seg_id=None) -> "Device":
        """Queue black for all three color slots.

        Args:
            seg_id: Segment selector (see `Device`). Defaults to all
                segments.

        Returns:
            This device, for chaining.
        """
        from .named_colors import Colors

        return (
            self.set_primary_color(Colors.BLACK.value, seg_id)
            .set_secondary_color(Colors.BLACK.value, seg_id)
            .set_tertiary_color(Colors.BLACK.value, seg_id)
        )

    def illuminate_index(self, idx: int, color: Color, seg_id: int = 0) -> "Device":
        """Queue setting one pixel to a color (via the segment `i` field).

        WLED's single-pixel override stays lit until overwritten, so black out
        the previous pixel yourself when moving a marker.

        Args:
            idx: The pixel index, local to the segment.
            color: The color to set.
            seg_id: The segment id.

        Returns:
            This device, for chaining.

        See Also:
            - [`Installation.boundary_slider()`][wled_conductor.installation.Installation.boundary_slider]:
              does this for you.
        """
        self.state.seg_id_update(seg_id, {"i": [idx, color.list]})
        return self
