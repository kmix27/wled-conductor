"""A single WLED controller, wrapped with typed state + segment addressing.

Ported from an earlier prototype notebook. Bugs fixed along the way (see README for
the full list):

- ``unreverse()`` set ``rev=True`` (identical to ``reverse()``); now ``False``.
- ``set_effect`` / ``set_pal`` / ``set_speed`` didn't exist, so
  ``Installation.sync_eff/sync_pal/sync_speed`` crashed with ``AttributeError``
  the moment they were called. Added here, plumbed through ``_seg_kwargs`` like
  every other per-segment setter, and accept an optional ``seg_id``.
- ``illuminate_index``'s two branches (single segment vs. ``seg_id=None`` for
  "all segments") encoded color differently (RGB list vs. hex string) for no
  functional reason. Both now use the same ``.list`` representation.
- ``_set_indexed_color`` would raise if a segment's ``col`` hadn't been
  populated yet (``None``); it now defaults to three black slots first.
- An f-string built ``self.__repr__`` (the bound method object) instead of
  calling it; fixed to actually call it.

``fetch_custom_palette_data()`` (added 2026-08-13) is new, not a port: the
prototype never had a way to see custom/usermod palettes at all, since
``self.palette_names`` only ever reflects WLED's hardcoded built-in palette
name list. See its docstring for why that distinction matters for presets
saved before WLED 0.16 renumbered custom palettes.
"""

from __future__ import annotations

import dataclasses
import warnings
from typing import Optional

import aiohttp
import numpy as np
from wled import WLED, WLEDInvalidResponseError
from yarl import URL

from wled_control.boundary_finder import DeviceIdentity
from wled_control.colors import Color
from wled_control.models import (
    Bus,
    Segment,
    State,
    Palette,
    DevicePalettes,
    _classify_mutable_palette_ids,
    _parse_wled_version,
)
from wled_control.segment_diff import (
    STRUCTURAL_2D,
    STRUCTURAL_DEFAULTS,
    DiffContext,
    DiffKind,
    StateDiff,
    diff_states,
    layout_command_fields,
)
from wled_control.palette_index import PaletteIndexStore
from wled_control.device_state import AppliedLayout, DeviceStateStore
from wled_control.parse_effect_metadata import parse_effects
from wled_control._async import _fetch_sequential


def _json_response_complete(resp) -> bool:
    """True iff a fetched ``/json`` response carries all four top-level
    keys ``Device.__init__`` needs (``state``/``info``/``effects``/
    ``palettes``).

    Confirmed via WLED firmware source (``wled00/json.cpp``): ``palettes``
    is serialized into the same shared JsonDocument as
    ``state``/``info``/``effects``, added last and with no heap/size
    check beforehand -- on a memory-constrained chip (ESP8266) that
    hasn't recovered from recent heap pressure, ArduinoJson can silently
    drop the tail of the document (in practice, ``palettes``
    specifically, since it's added last), while the request still
    completes "successfully" and the body still parses as valid JSON.
    Confirmed on real hardware 2026-08-27 via diagnostic logging: a
    single-connection retry came back missing exactly ``palettes``,
    immediately after an initial *concurrent* fetch (the pre-2026-08-27
    design) that raised WLED's ERR_NOBUF (503, {"error": 3}) -- see
    ``wled-journal-2026-08-27-json-response-shape-validation.md``.

    Checked directly in ``Device.create()`` (below) right after fetching
    ``/json`` -- sequentially fetching it FIRST, before this same call
    makes the device serve anything else (see ``_fetch_sequential()``'s
    docstring in ``_async.py``), is expected to make this rare in
    practice, but this check exists so a still-incomplete response fails
    loudly and clearly with a specific, actionable exception, instead of
    silently reaching ``Device.__init__`` and crashing three frames away
    with a confusing ``KeyError`` on ``self._base["palettes"]``."""
    return isinstance(resp, dict) and {"state", "info", "effects", "palettes"} <= resp.keys()


def _normalize_named_entry(entry: tuple) -> tuple[str, Segment, set[str]]:
    """Accept either a ``(name, Segment)`` pair (the layout-entry
    convention) or a ``(name, Segment, tags)`` triple (roadmap item 5,
    tagging) and return the triple form uniformly, defaulting to an empty
    tag set for the 2-tuple case. ``tags`` may be any iterable of strings;
    always normalized to a ``set``.

    Central so ``stage_layout()`` and ``Installation.print_cfg_with_
    rebuilt_tags()`` accept either shape identically, without the 2-tuple
    convention ever having to change for callers who don't use tags.
    """
    if len(entry) == 2:
        name, seg = entry
        return name, seg, set()
    name, seg, tags = entry
    return name, seg, set(tags)


class Device:
    """One physical WLED controller (one IP, one ``/json`` state)."""

    def __init__(self, **kwargs):
        self.ip = kwargs["ip"]
        # Set by Installation after construction (Device itself doesn't know
        # its config-level label) -- None for a bare Device never registered
        # on an Installation. See device_identity below.
        self.ctrl_name: Optional[str] = None
        self._base = kwargs["_base"]
        self.state = State.from_json(self._base["state"])
        self._initial_seg_state = self.state.seg
        self.info = self._base["info"]
        self.effects = self._base["effects"]
        self.palette_names = self._base["palettes"]
        self.state_history = [self.state.todict()]
        self.post_history = []
        self.n_seg = len(self.state.seg)
        self.state_uri = "/json/state"
        self.named_seg_index: dict[str, int] = {}
        # {segment_name: {tag, ...}} -- roadmap item 5 (tagging). Populated
        # from an optional 3rd element on layout entries (see
        # _normalize_named_entry()) by stage_layout(); merged into
        # Installation.seg_tags by
        # Installation._rebuild_seg_idx(), which is also where runtime
        # tags added via Installation.tag() live on top of whatever's
        # declared here.
        self.named_tags: dict[str, set[str]] = {}
        self.maxseg_override: Optional[int] = None
        # set by stage_layout() (Installation.set_layout()) when a layout
        # switch is queued but not yet pushed -- see stage_layout()/
        # update() below. _pre_layout_snapshot is what update() rolls
        # back to if the push that would apply the staged layout fails.
        self._pending_prune_from: Optional[int] = None
        self._pending_prune_maxseg: Optional[int] = None
        self._pre_layout_snapshot: Optional[dict] = None
        # Name of the layout last staged through stage_layout() (set by
        # Installation.set_layout(); rolled back on a failed push), or
        # seeded at create() from the device-facts store (roadmap item 14
        # section B). active_layout_source says which: "set_layout" /
        # "stored" / None (nothing known -- layout_drift() infers then).
        self.active_layout: Optional[str] = None
        self.active_layout_source: Optional[str] = None
        # What was last *confirmed* pushed by a layout switch: set only
        # after a successful update() that applied a staged layout, or
        # seeded from the store at create(). Unlike active_layout it never
        # describes a staged-but-unsynced layout. See device_state.py.
        self.applied_layout: Optional[AppliedLayout] = None
        self._device_state_store: Optional[DeviceStateStore] = kwargs.get("device_state_store")
        # (layout_name, [pushed entries]) for the layout staged by
        # stage_layout() -- turned into applied_layout by update() once
        # the push succeeds.
        self._staged_layout_record: Optional[tuple[Optional[str], list[dict]]] = None
        self.fxdata = kwargs['_fxdata']
        self._effects_metadata = parse_effects(self.effects, kwargs.get("_fxdata") or [])
        self._set_presets_values(kwargs['_presets'])
        self.buses: Optional[list[Bus]] = None
        # Populated by update_palettes() (called unconditionally at
        # the end of create(), 2026-08-25 -- see that method's docstring
        # for why this is no longer opt-in the way the old build_palettes()
        # was: the PaletteIndexStore fast path makes this cheap enough,
        # typically one or two extra /json/palx page fetches, to pay on
        # every connect). Still pre-defined None here so reading
        # .palettes/.palette_data before create() has finished this step
        # (or on a Device built by hand, not via create()) is a clear
        # None, not an AttributeError.
        self.palette_data: Optional[dict[int, list]] = None
        self.palettes: Optional[DevicePalettes] = None


    def __repr__(self) -> str:
        return f"Device @{self.ip}"

    @staticmethod
    def _keep_last_n(l:list[any],n:int ) -> list[any]:
        return l[:n]

    @property
    def maxseg(self) -> Optional[int]:
        """This controller's segment-count cap (``info.leds.maxseg``), if
        the connected firmware's ``/json`` response exposes it -- ``None``
        otherwise.

        Confirmed real (kno.wled.ge's JSON API docs) but NOT reliably
        present on every firmware version -- unlike the rest of what this
        package reads off ``/json``, this field was found missing while
        investigating ``Installation.apply_layout()``'s segment-count
        validation, requiring a read of WLED's ``FX.h``
        (``MAX_NUM_SEGMENTS``: 16 on ESP8266, 32 on ESP32-S2/plain ESP32
        without PSRAM, 64 on ESP32 with PSRAM) to pin down by hand for
        hardware where it's absent. ``Installation.set_layout()`` falls
        back to ``maxseg_override`` when this is ``None`` -- set that
        explicitly (e.g. via the CFG dict's ``"maxseg"`` key) for a
        controller whose firmware doesn't populate this field.
        """
        return ((self.info or {}).get("leds") or {}).get("maxseg")

    @property
    def _static_count(self) -> int:
        """``state_defined`` (6) + built-in count -- the number of
        ``/json/palx`` entries that unconditionally precede every mutable
        (custom/usermod) entry in pagination, regardless of firmware
        version (66 built-ins on WLED 0.16+, 65 pre-0.16 -- confirmed
        different firmware versions ship a different built-in palette
        count, see the PaletteIndexStore design doc's STATUS section).
        This is the same ``len(device.palette_names)`` value the design
        doc calls ``static_count`` throughout -- see
        ``palette_index.py``'s module docstring and
        ``setup_palette_index()``/``update_palettes()`` below for
        how it anchors page-position arithmetic despite the id-space gaps
        between built-in and custom/usermod ids."""
        return len(self.palette_names)

    @property
    def device_identity(self) -> DeviceIdentity:
        """This device's DeviceIdentity: mac/ip/device_id read live off
        info, plus ctrl_name if Installation has registered this device
        under one. Single canonical construction path -- PaletteIndexStore,
        SyncedPresetStore, and Installation's ctrl_name<->identity maps all
        build on this instead of each reconstructing it themselves
        (previously duplicated here and in Installation._identity_for())."""
        info = self.info or {}
        return DeviceIdentity(
            mac=info.get("mac"),
            ip=self.ip,
            name=self.ctrl_name,
            device_id=info.get("deviceId"),
        )

    def _palette_identity(self) -> DeviceIdentity:
        """Backward-compatible alias -- setup_palette_index()/
        update_palettes()/build_distance_data() already call this name;
        kept so nothing else needs to change. See device_identity."""
        return self.device_identity

    @classmethod
    async def create(cls, ip, **kwargs) -> "Device":
        async_base, async_fxdata, async_presets = await _fetch_sequential(
            ip, ["/json", "/json/fxdata", "/presets.json"]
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
        self = cls(
            ip=ip,
            _base=async_base,
            _fxdata=async_fxdata,
            _presets=async_presets,
            device_state_store=store if store is not None else DeviceStateStore(),
        )
        self._seed_applied_layout()
        # Palette data is now built unconditionally as part of create(),
        # not opt-in the way the old build_palettes() was -- confirmed
        # with the user 2026-08-25. update_palettes() (see its
        # docstring) is cheap enough on a repeat connect (typically one or
        # two extra /json/palx page fetches instead of a full walk) that
        # paying it here, on every connect, is worth it -- this is what
        # the design doc's "natively build this data on Device.create()"
        # goal actually meant. Pass palette_index_store=<PaletteIndexStore
        # instance> as a create() kwarg to use something other than the
        # default `~/.wled_control/palette_index.json` store (tests do
        # this to stay off the real filesystem -- see conftest.py).
        await self.update_palettes(store=kwargs.get("palette_index_store"))
        return self

    def _seed_applied_layout(self) -> None:
        """Seed ``applied_layout``/``active_layout`` from the device-facts
        store (source ``"stored"``) -- what the last successful
        ``set_layout()`` push recorded for this controller, in any
        session. Report-only by design: nothing is pushed, and a stored
        layout that no longer matches the CFG is left for
        ``Installation.layout_drift()`` to report. An unreadable store
        (corrupt JSON, a newer schema) warns and seeds nothing rather than
        failing ``create()`` over a tool-owned cache file."""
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
        """After a successful push that applied a staged layout: remember
        it as ``applied_layout`` and write it to the device-facts store.
        The push already happened, so a store failure only warns."""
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

    def _update_state_history(self):
        if self._pre_layout_snapshot is not None:
            # stage_layout() already replaced self.state.seg with the
            # not-yet-pushed TARGET geometry, optimistically, before any
            # network call -- so self.state.todict() at this point would
            # capture the wrong "before" snapshot (the state we're about
            # to move TO, not the one we're moving FROM). revert() would
            # then diff the live post-push state against this same
            # snapshot and see no difference to undo. Use the segments as
            # they actually were, captured by stage_layout(), instead.
            snapshot = self.state.todict()
            snapshot["seg"] = [s.todict() for s in self._pre_layout_snapshot["seg"]]
            self.state_history = self._keep_last_n([snapshot] + self.state_history, 50)
        else:
            self.state_history = self._keep_last_n([self.state.todict()] + self.state_history, 50)
    
    def _update_post_history(self,data:dict[any,any])-> None:
        self.post_history = self._keep_last_n([data] + self.post_history, 100 )

    async def post(self, uri, data=None):
        handler = WLED(self.ip)
        resp = await handler.request(uri=uri, method="POST", data=data)
        await handler.close()
        return resp
    
    def _set_presets_values(self, raw_presets) ->None:
        """parses raw preset valus from api and sets class attributes from the values"""
        self._raw_presets = raw_presets
        self.presets = State.presets_from_json(self._raw_presets)
        self._populated_preset_slots = set(self.presets.keys())
        self._available_preset_slots = set(range(1,251)).difference(self._populated_preset_slots)

    async def _update_presets(self) -> None:
        """Re-fetches raw preset values from the api, parses, and updates the preset class attributes."""
        (raw_presets,) = await _fetch_sequential(self.ip, ["/presets.json"])
        self._set_presets_values(raw_presets)


    async def fetch_custom_palette_data(self, start_page: int = 0) -> dict[int, list]:
        """Page through ``/json/palx`` (starting at ``start_page``, default
        0) and return ``{palette_id: raw_gradient_stops}`` for every entry
        found from that page onward -- despite the name, this is NOT
        limited to custom/usermod palettes: ``/json/palx`` also serves
        ``state_defined`` (ids 0-5) and built-in (ids 6 up to
        ``static_count - 1``) entries on its early pages, which is exactly
        what ``setup_palette_index()`` relies on to build the cached
        built-in block in the first place. Called with the default
        ``start_page=0`` this returns everything, same as before this
        parameter existed. ``update_palettes()`` (the fast path)
        is what actually uses a non-zero ``start_page`` -- resuming from a
        cached ``first_mutable_page`` instead of re-walking pages known to
        be pure static data.

        This is a less stable hack because WLED doesn't support pagination.
        https://github.com/frenck/python-wled/issues/2097

        The plain ``/json`` response's top-level ``"palettes"`` array (what
        populates ``self.palette_names``) is a hardcoded, compile-time list
        of ``state_defined`` + built-in palette names only -- WLED has
        never generated it from the device's actual full palette list, at
        any version, so custom/usermod palettes never show up there. They
        only exist behind this separate, paginated endpoint, and only as
        raw gradient color-stop data (the same shape as a
        ``palette0.json``-style upload) -- custom palettes have no name in
        the API at all.

        This matters specifically since WLED 0.16 renumbered custom
        palettes to count down from id 200 (200, 199, 198, ...), with ids
        201-255 reserved for usermod-generated palettes (e.g. AudioReactive)
        -- pre-16 firmware instead counts custom palettes down from id 255,
        with no separate usermod range at all (see models.py's
        ``_classify_mutable_palette_ids()``). Presets saved before that
        renumbering reference the *old* ids and silently resolve to
        whatever built-in palette now sits there. Diff the gradient stops
        this returns against your original palette upload files to confirm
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
        """One page of ``GET /json/palx?page=<page>`` via raw ``aiohttp``,
        bypassing the ``wled`` client -- see ``fetch_custom_palette_data()``'s
        docstring for why. Split out from the paging loop above so the one
        actual network call is a single, easily-substituted seam: tests
        monkeypatch this method directly (see ``tests/conftest.py``'s
        ``fake_wled`` fixture) instead of needing a real controller or a
        full aiohttp mock, the same way the rest of this class's I/O gets
        faked out by monkeypatching the ``WLED`` name.
        """
        url = URL.build(scheme="http", host=self.ip, port=80, path="/json/palx", query={"page": page})
        async with aiohttp.ClientSession() as session:
            async with session.request(
                "GET", url, headers={"Accept": "application/json, text/plain, */*"}
            ) as response:
                return await response.json(content_type=None)

    async def setup_palette_index(self, store: Optional[PaletteIndexStore] = None) -> "DevicePalettes":
        """Slow path -- "setup local index" (see the Claude Project "LED
        installations" doc claude/wled-journal-2026-08-25-palette-index-
        store-plan.md for the full design). Full ``/json/palx`` walk from
        page 0 -- the same cost the old ``build_palettes()`` always paid,
        every time -- but also records where the mutable (custom/usermod)
        block starts and persists the static (``state_defined`` +
        built-in) block to a local ``PaletteIndexStore``, so a later
        ``update_palettes()`` call can skip re-fetching and
        re-parsing all of it.

        Always pays the full walk. Call this directly (instead of
        ``update_palettes()``) to force a full refresh when you
        know the cache can't be trusted for a reason
        ``update_palettes()`` can't detect on its own -- an
        in-place edit to an existing custom palette's colors (same count,
        so ``info.palcount`` doesn't change), or a custom palette replaced
        in a way that happens to keep the count identical. Both are
        documented, accepted blind spots of the fast path -- see the
        design doc's "known blind spot" notes -- not bugs.

        Also establishes distance-neighbor data (``build_distance_data(
        top_n=10)``) before returning -- every device gets populated
        ``.neighbors`` starting from its very first ``create()``, not only
        from a second connect onward. See ``build_distance_data()``'s
        docstring for what gets cached (the built-in x built-in block
        only) vs. what's a one-time result on this call's own
        ``DevicePalettes`` instance (mutable-palette neighbor data).
        """
        store = store or PaletteIndexStore()
        identity = self._palette_identity()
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
            # No mutable (custom/usermod) palettes exist at all -- every
            # page fetched was pure static data. Point past the last page
            # fetched, so a later update_palettes() call's page
            # walk starts past the end and (correctly) finds nothing new
            # until a custom palette actually gets added.
            first_mutable_page = (max_page or 0) + 1

        self.palette_data = out
        # `info=self.info` makes classification version-aware (see
        # DevicePalettes.__init__/_classify_mutable_palette_ids in
        # models.py) -- self.info is already fetched as part of Device
        # creation, so this is zero extra network cost. Pre-16 firmware
        # counts custom palettes down from 255, not 200, and has no
        # separate usermod id range at all; confirmed against real
        # hardware, see
        # wled-journal-2026-08-25-baseline-compat-fixes-designed.md.
        self.palettes = DevicePalettes(self.palette_names, self.palette_data, info=self.info)

        builtin_data = {pid: raw for pid, raw in out.items() if 6 <= pid < static_count}
        store.set_index(
            identity,
            static_count=static_count,
            builtin_data=builtin_data,
            first_mutable_page=first_mutable_page,
            palcount=(self.info or {}).get("palcount"),
            ver=(self.info or {}).get("ver"),
        )
        # 2026-08-25 (later still, per explicit user request): also
        # establish distance-neighbor data here, not just the id/gradient
        # index -- setup_palette_index() is already the "pay the full
        # cost once" path, so folding build_distance_data()'s built-in x
        # built-in (BB) computation in here means every device gets
        # populated .neighbors from its very first create() onward, not
        # only starting with a device's second connect. top_n=10 matches
        # build_distance_data()'s own default. This also computes and
        # populates neighbors for whatever mutable (custom/usermod)
        # palettes exist AT SETUP TIME (this call's DevicePalettes
        # instance sees everything -- it's the full slow-path walk), via
        # the same call -- see build_distance_data()'s docstring; only the
        # BB portion gets cached, the MM/BM portion is this instance's own
        # one-time result, not persisted (those can change, unlike BB).
        await self.build_distance_data(store=store, top_n=10)
        return self.palettes

    async def update_palettes(self, store: Optional[PaletteIndexStore] = None) -> "DevicePalettes":
        """Fast path -- "index mutable palettes". Reads the free
        ``static_count``/``palcount`` signals and, if the cached built-in
        block is still trustworthy (``PaletteIndexStore.is_stale()`` --
        i.e. this device has been indexed before and its static block
        hasn't shifted), fetches only the ``/json/palx`` pages needed to
        cover the mutable (custom/usermod) range -- typically one or two
        page fetches instead of a full walk from page 0 -- and merges them
        with the cached built-in data. Falls back to the full
        ``setup_palette_index()`` automatically the first time this device
        is seen, or whenever the static block itself has shifted (a
        firmware upgrade).

        This is what ``Device.create()`` calls unconditionally -- see its
        docstring for why that's no longer opt-in the way the old
        ``build_palettes()`` was.

        Also ends every call with ``await self.build_distance_data(
        top_n=10)`` (2026-08-26, per explicit user request -- see the
        Claude Project "LED installations" doc claude/wled-journal-2026-
        08-25-palette-index-store-followup-fixes.md's follow-up), so the
        returned ``DevicePalettes`` always comes back with EVERY palette's
        ``.neighbors`` already populated -- built-in AND custom/usermod --
        not just id/gradient data. The built-in x built-in (BB) block is
        reused from the ``PaletteIndexStore`` cache (no LAB math, just
        ``build_distance_data()``'s own ``cached_bb`` skip), but every
        pair touching a mutable palette is genuinely recomputed fresh on
        every single call -- a custom palette's neighbor list can't be
        cached the way the built-in block can, since the mutable set
        itself is exactly what might have changed since the last connect
        (a palette added, edited, or removed). This means "fast path"
        no longer means "skips distance computation" -- it means "skips
        the things that provably never need recomputing" (the network
        re-walk of already-known static data, and the built-in x built-in
        distance math). The network fetch savings are real and large (one
        or two page fetches instead of a full walk); spending an extra
        second or two on the still-cheap-by-comparison MM/BM distance math
        on every call buys back a `Device` object that's always
        immediately complete and usable, with no second call a caller has
        to remember to make to get something that visibly already exists
        for every built-in palette.
        """
        store = store or PaletteIndexStore()
        identity = self._palette_identity()
        static_count = self._static_count

        if store.is_stale(identity, static_count):
            return await self.setup_palette_index(store)

        entry = store.get(identity)
        out: dict[int, list] = dict(entry["builtin_data"])
        # Note: state_defined ids (0-5) are never included here, unlike a
        # slow-path walk (which starts at page 0 and sees them for real).
        # Their content is never used regardless (see StateDefinedPalette
        # in models.py -- "nothing here ever needs to fetch, cache, or
        # care about what these 6 entries actually contain"), so
        # self.palettes.state_defined may end up empty on the fast path
        # where a slow-path build would have (irrelevant) entries for it.
        # Deliberately not worth reproducing -- see the design doc.
        fetched = await self.fetch_custom_palette_data(start_page=entry["first_mutable_page"])
        for pid, raw in fetched.items():
            if pid < static_count:
                # The page we resumed from can legitimately still contain
                # a few static entries right before the first mutable one
                # (first_mutable_page is a whole-page granularity anchor,
                # not an exact offset) -- already have these from the
                # cached builtin_data, discard the re-fetched copy.
                continue
            out[pid] = raw

        self.palette_data = out
        self.palettes = DevicePalettes(self.palette_names, self.palette_data, info=self.info)
        await self.build_distance_data(store=store, top_n=10)
        return self.palettes

    async def build_palettes(self) -> "DevicePalettes":
        """Backward-compatible alias for ``update_palettes()`` --
        kept so existing callers (notebooks, etc.) keep working unchanged
        after the 2026-08-25 PaletteIndexStore rework. Prefer calling
        ``update_palettes()``/``setup_palette_index()`` directly by
        name going forward; this now always goes through the smart
        fast/slow dispatcher instead of unconditionally paying the full
        walk the old implementation did. ``self.palettes``/
        ``self.palette_data`` are ``None`` until this (or ``create()``,
        which now calls ``update_palettes()`` itself) has run at
        least once.
        """
        return await self.update_palettes()

    async def build_distance_data(
        self, store: Optional[PaletteIndexStore] = None, top_n: int = 10
    ) -> None:
        """Smart entry point for ``DevicePalettes.build_distance_data()``
        -- reuses a cached built-in x built-in (BB) distance-neighbor
        block from the ``PaletteIndexStore`` when one exists for this
        device (skipping the built-in x built-in pairs, which never
        change, and only computing pairs that touch a mutable
        custom/usermod palette), computing and caching it fresh the first
        time this is called for a device. ``self.palettes`` must already
        be built (via ``create()``/``update_palettes()``/
        ``setup_palette_index()``/``build_palettes()``) before calling
        this. Like ``DevicePalettes.build_distance_data()``, results are
        stored, not returned -- read ``self.palettes.distance_data`` (or
        ``self.palettes.nearest()``/each palette's ``.neighbors``).

        This is the BB/MM/BM split from the design doc: BB (built-in x
        built-in) is cached and reused, MM (mutable x mutable) and BM
        (built-in x mutable) are always recomputed live, since both
        involve palettes that can change between calls.

        Only each built-in id's `top_n` nearest OTHER built-in neighbors
        are ever cached -- not the full built-in x built-in matrix. A
        built-in ranked outside its own top `top_n` among built-ins can
        never rank inside the *global* top `top_n` once mutable palettes
        are merged in (every built-in that beats it is already among the
        cached entries), so caching more than `top_n` per id would be
        pure storage waste with no correctness benefit. If a later call
        asks for a larger `top_n` than what's currently cached, the
        existing cache is no longer sufficient to guarantee correctness
        (it might be missing a built-in that would now qualify) -- that's
        detected via the cached `bb_top_n` and triggers a full recompute,
        which then re-caches at the new, larger `top_n`.
        """
        if self.palettes is None:
            raise RuntimeError(
                f"{self!r}.palettes hasn't been built yet -- call "
                "`await device.build_palettes()` (or "
                "update_palettes()/setup_palette_index()) first."
            )
        store = store or PaletteIndexStore()
        identity = self._palette_identity()
        entry = store.get(identity)
        raw_cached_bb = entry.get("bb_distance") if entry else None
        cached_top_n = entry.get("bb_top_n") if entry else None
        # The cache is only usable if it was built at >= the top_n being
        # asked for now -- a cache built at a smaller top_n might be
        # missing a built-in that would newly qualify at this larger
        # top_n (see the docstring above).
        cache_usable = raw_cached_bb is not None and cached_top_n is not None and cached_top_n >= top_n
        cached_bb = raw_cached_bb if cache_usable else None

        self.palettes.build_distance_data(top_n=top_n, cached_bb=cached_bb)

        if not cache_usable and entry is not None:
            # Either no bb_distance was cached yet, or the cached one was
            # built at a smaller top_n than this call needs -- extract the
            # built-in x built-in block from what was just (fully)
            # computed, trim each id down to its top_n nearest OTHER
            # built-ins, and cache that (never the full matrix -- see the
            # docstring above).
            bb_ids = {pid for pid, pal in self.palettes._pal.items() if pal.ptype == "builtin"}
            bb_distance = {
                pid: sorted(entries, key=lambda e: e["d"])[:top_n]
                for pid, entries in self.palettes.distance_data_by_id.items()
                if pid in bb_ids
            }
            store.set_bb_distance(identity, bb_distance, top_n=top_n)

    async def post_state(self, data=None):
        new_state = await self.post(uri=self.state_uri, data=data)
        self.state = State.from_json(new_state)
        self._update_post_history(data=data)

    async def status_update(self):
        handler = WLED(self.ip)
        self._base = await handler.request(uri="/json", method="GET")
        self.info = self._base["info"]
        self.effects = self._base["effects"]
        self.palette_names = self._base["palettes"]
        self.state = State.from_json(self._base["state"])
        await handler.close()
        return self.state.todict()

    async def fetch_live(self) -> dict:
        """``GET /json`` without applying anything: returns the raw
        response (``state``/``info``/``effects``/``palettes``) and leaves
        ``self.state``/``self.info`` untouched. ``status_update()`` replaces
        ``self.state`` wholesale, which would silently discard a staged
        ``set_layout()`` that hasn't been synced yet -- read-only tools
        (``changes_since()``, ``Installation.layout_drift()``) use this
        instead. Raises ``WLEDInvalidResponseError`` on a truncated
        response, same check as ``create()``."""
        handler = WLED(self.ip)
        try:
            base = await handler.request(uri="/json", method="GET")
        finally:
            await handler.close()
        if not _json_response_complete(base):
            keys = sorted(base.keys()) if isinstance(base, dict) else type(base).__name__
            raise WLEDInvalidResponseError(
                f"{self.ip}: /json response is missing expected keys (got {keys}); "
                "see _json_response_complete()'s docstring."
            )
        return base

    def diff_context(self, base: Optional[dict] = None) -> DiffContext:
        """A ``segment_diff.DiffContext`` for this device. Pass a fresh
        ``fetch_live()`` response as ``base`` whenever segments from that
        same response are being compared: per-segment light capabilities
        on pre-16 firmware come from ``info.leds.seglc``, which is
        positional over that response's segments. Without ``base``, the
        cached ``info`` is used and ``lc`` comes only from segments that
        report it themselves (16+) -- unknown otherwise, which disables
        capability gating rather than guessing."""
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
        )

    async def changes_since(self, snapshot=None) -> StateDiff:
        """What changed on the device since ``snapshot`` -- read-only, a
        ``LIVE`` state diff (``segment_diff.diff_states()``) of a fresh
        ``fetch_live()`` against the reference. ``snapshot`` may be a
        ``snapshot()``/``state_history`` dict or a ``State``; ``None``
        means this device's local model (``self.state``, i.e. whatever
        wled_control last pushed or fetched), so the answer is "what
        changed outside wled_control since then" -- e.g. edits in the WLED
        app. Effect parameters, colour slots and the palette are only
        reported when the running effect uses them (``/json/fxdata``), and
        colours/palette/cct only where the segment's light capabilities
        make them visible; see ``segment_diff`` for the rules.

        With a ``set_layout()`` staged but not synced, ``self.state``
        holds the staged geometry, not what's live -- pass an explicit
        ``snapshot`` in that case."""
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
        """Fetch this controller's physical bus/output configuration from
        ``GET /json/cfg`` and cache it on ``self.buses``.

        Confirmed (2026-08-15, by reading WLED firmware source directly --
        ``wled00/json.cpp`` + ``wled00/cfg.cpp``) that ``/json/cfg`` serves
        the output of the exact same ``serializeConfig()`` function WLED
        uses to write ``cfg.json`` to its own filesystem, so
        ``hw.led.ins[]`` here is authoritative: one entry per physical
        output, each pairing a GPIO pin with the global ``[start, start +
        len)`` pixel range it drives -- the real GPIO -> global-pixel-space
        mapping the WLED UI itself reads and displays, not something
        inferred from segments. See ``Bus`` in models.py.

        Fetched lazily rather than in ``create()`` -- most tools never need
        bus resolution, so this avoids an extra HTTP round-trip on every
        connect. ``Installation.mark_boundary()``/``get_boundaries()`` call
        this automatically the first time they need it.
        """
        handler = WLED(self.ip)
        try:
            cfg = await handler.request(uri="/json/cfg", method="GET")
        finally:
            await handler.close()
        ins = ((cfg.get("hw") or {}).get("led") or {}).get("ins") or []
        self.buses = [Bus.from_json(b) for b in ins]
        return self.buses

    def bus_for_index(self, global_index: int) -> Bus:
        """The physical bus/output that drives a given GLOBAL pixel index
        (the same space ``Segment.start``/``stop`` uses -- not a
        segment-local ``illuminate_index`` index; add the owning segment's
        ``start`` first if that's what you have).

        Raises if ``fetch_buses()`` hasn't been called yet (buses aren't
        auto-fetched at ``create()`` time -- see ``fetch_buses()``), or if
        no configured bus covers this index.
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

        Accepts: ``None`` (all segments), an int or list of ints (already
        ids), ``"even"``/``"odd"``, ``"grp_<n>"`` (match ``Segment.grp``), a
        single named-segment string, or a list of named-segment strings.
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
        self.state.seg_id_update(self._target_seg(seg_id), dict(**kwargs))
        return self

    def _state_kwargs(self, **kwargs):
        self.state.update(dict(**kwargs))
        return self

    _INHERITABLE_APPEARANCE_FIELDS = ("fx", "pal", "col", "sx", "ix", "c1", "c2", "c3")

    # Structural fields a layout owns (roadmap item 14 Phase 0 decision:
    # layout entries are structure only -- see wled-config-field-audit.md).
    # stage_layout() sends every one of these for every staged segment:
    # the layout entry's own value if it sets one, else WLED's firmware
    # default. Omitting a field means "keep whatever was there" on the
    # device -- deserializeSegment() only touches fields present in the
    # command, and setGeometry() deliberately preserves grp/spc/of across a
    # start/stop change -- so a reused segment id would otherwise carry
    # over whatever a previous preset or look left on it. The values are
    # WLED's Segment constructor defaults, defined once in segment_diff
    # (STRUCTURAL_DEFAULTS) so the LAYOUT diff normalizes an entry exactly
    # the way this sends it. "bm" is only parsed on 16.0+; older firmware
    # silently ignores the key, so sending it is harmless.
    _LAYOUT_STRUCTURAL_DEFAULTS = STRUCTURAL_DEFAULTS
    # 2D-only structural fields: sent when a layout entry sets them, never
    # defaulted (WLED only reports them on a matrix, and nothing here has
    # been verified against 2D hardware).
    _LAYOUT_STRUCTURAL_2D = STRUCTURAL_2D

    @classmethod
    def _ignored_layout_fields(cls, name: str, seg: Segment) -> list[str]:
        """Fields set on a layout entry's ``Segment`` that
        ``stage_layout()`` will NOT send -- anything outside geometry
        (``id``/``start``/``stop``), the structural fields above, and the
        segment's name. A ``Segment.n`` that differs from the entry's CFG
        name is reported too, since the CFG name always wins. Used to warn
        instead of dropping these silently."""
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
        """Pick which pre-stage (old, still-live) segment a brand-new
        segment id should inherit its appearance from, for
        ``stage_layout(inherit_appearance=True)``.

        Prefers whichever old segment's live range actually contains the
        new segment's start pixel -- if several old segments overlap
        there (an old layout with overlay layers), the lowest-id one
        wins, matching WLED's own bottom-to-top compositing order, so a
        newly split fragment inherits the base/primary layer's look, not
        an overlay's. Falls back to whichever old segment overlaps the
        new segment's range the most, for the edge case where no old
        segment's start/stop actually contains the new start pixel
        (e.g. the new fragment starts exactly on an old boundary edge).
        Returns ``None`` if nothing overlaps at all -- e.g. the new
        layout covers pixels no prior segment ever did -- in which case
        the new id is left on WLED's own default, same as before this
        existed.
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
        """Locally stage ``entries`` (one layout's resolved ``(name,
        Segment)`` list, in id order -- or ``(name, Segment, tags)`` if the
        layout declares tags, see ``_normalize_named_entry()``) as this
        device's pending segment geometry -- no network I/O. Called by
        ``Installation.set_layout()``.

        Replaces ``self.state.seg``/``self.state._seg_map`` with fresh
        ``Segment`` objects for the target layout's ids, each freshly
        marked dirty (via ``Segment.update()``) so ``tocommand()``
        includes its full structure the next time ``update()`` runs --
        ``start``/``stop``, ``n`` (always the CFG name, for parity with
        the WLED UI), and every field in ``_LAYOUT_STRUCTURAL_DEFAULTS``
        (``rev``/``mi``/``grp``/``spc``/``of``/``bm``): the layout entry's
        own value if set, else WLED's firmware default, so nothing a
        previous preset or look left on a reused id leaks into the new
        layout. 2D structural fields (``_LAYOUT_STRUCTURAL_2D``) are sent
        only when the entry sets them. All of this is sent regardless of
        whether the values happen to already match what's live, since
        nothing here reads live state. Updates ``named_seg_index``/``n_seg``
        immediately, so a ``seg(seg_kwd=...)`` call chained right after
        (before ``update()``/``sync()`` ever runs) resolves against the
        NEW layout right away.

        For segment ids that already existed on this device before this
        call (present in the pre-stage live ``state.seg``), the diff
        stays structure-only: appearance fields
        (fx/pal/col/...) are never sent for those ids, so WLED simply
        keeps whatever effect was already running on that id over its
        new range -- this is why shrinking a layout (segment count
        decreasing) always "just worked": the surviving id's effect
        expands to fill its new, larger range.

        For segment ids that are BRAND NEW (the id count is increasing --
        e.g. one bus's whole-string segment fragmenting into several
        boundary regions), there is no live baseline for WLED to keep,
        so it would otherwise fall back to its own built-in default
        (solid, WLED's default orange) -- confusing after a "naked"
        ``set_layout()`` call with no appearance chained after it. When
        ``inherit_appearance=True`` (the default), each new id's
        fx/pal/col/sx/ix/c1/c2/c3 are proactively seeded from whichever
        pre-stage segment's live range contains (or most overlaps) that
        new id's start pixel (see ``_appearance_source_for()``) -- so a
        naked ``set_layout()`` call preserves whatever was visually
        running across the region being fragmented, on every new
        fragment, instead of resetting it. This only ever *seeds* the
        outgoing diff for ids that didn't exist before; any appearance
        call chained after ``set_layout()`` (``.seg()``/``.state()``/...)
        mutates the same staged ``Segment`` objects afterward and simply
        overwrites these seeded values before the eventual push, so
        chained commands still take precedence exactly as before. Pass
        ``inherit_appearance=False`` to opt out and get the old
        behavior (new ids left on WLED's own default) for a specific
        call.

        Remembers ``len(entries)``/``maxseg`` (not the current live
        segment count -- unknown here, and unneeded) so ``update()`` can
        append an explicit delete for every id from ``len(entries)`` up
        to ``maxseg``, guaranteeing full ownership of the segment array
        without a live fetch -- see ``Installation.set_layout()``'s
        docstring for why deleting ids that may not actually exist is
        safe.

        Captures a snapshot of the current segments/``named_seg_index``/
        ``n_seg`` first, so ``update()`` can roll everything back to
        exactly this if the push that finally applies this layout fails
        partway. A second ``stage_layout()`` call before the first is
        ever pushed re-snapshots from the (still-pending, unsent) first
        call's staged state, not the original live one -- rollback after
        a failed push only ever undoes the most recent ``stage_layout()``
        call, not every one since the last successful ``sync()``. (Which
        also means a second, still-unpushed ``stage_layout()`` call's
        "new id" appearance inheritance sources from that first call's
        staged-but-unsent segments, not the original live ones -- correct,
        since that's the actual pre-stage state a rollback would restore.)

        Any segment-appearance field already queued (via
        ``set_seg_kwargs``) against the OLD ids and not yet pushed is
        discarded here, since those ids may not exist in the new layout
        -- chain appearance calls AFTER ``set_layout()``, not before.

        ``layout_name`` (passed by ``Installation.set_layout()``) becomes
        ``active_layout`` (``active_layout_source="set_layout"``) --
        rolled back with everything else if the push fails. The entries'
        ``layout_command_fields()`` are kept too: once ``update()``'s push
        succeeds they become ``applied_layout`` and are written to the
        device-facts store (``device_state.py``), which is what
        ``Installation.layout_drift()`` compares live segments against.

        Layout entries are structure only (roadmap item 14 Phase 0). Any
        other field set on an entry's ``Segment`` (``fx``, ``col``,
        ``bri``, ``on``, ...), and a ``Segment.n`` that differs from the
        entry's CFG name, is not applied -- a ``RuntimeWarning`` names
        each one rather than dropping it silently. Set appearance by
        chaining after ``set_layout()`` (``.seg(...)``), or via a preset.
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
        """Push the currently pending diff to the device.

        ``record_history=False`` skips the ``state_history`` push -- for
        callers that manage their own restore point instead (see
        ``snapshot()``/``restore()`` below), so their intermediate calls
        don't land on the undo stack ``revert()`` walks.

        If a layout is staged and not yet pushed (``stage_layout()``, via
        ``Installation.set_layout()``), this also appends an explicit
        delete (``stop=0``) for every segment id from the staged layout's
        own count up to its ``maxseg`` -- this is what gives
        ``set_layout()`` full ownership of the segment array without
        ever reading live state first; see its docstring for why
        deleting ids that may not actually be live is safe. If the push
        itself fails, everything ``stage_layout()`` optimistically
        changed locally (segments, ``named_seg_index``, ``n_seg``) rolls
        back to exactly what it was immediately before that
        ``stage_layout()`` call, so a failed switch never leaves the
        local model claiming a layout that was never actually applied.

        Only after a push that applied a staged layout succeeds is it
        recorded: ``applied_layout`` is set and the pushed structure is
        written to the device-facts store (``device_state.json``) --
        never on a failed push, and a store write failure only warns.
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
        has_deferred_apply = any(k in ("ps", "pl") for k in command)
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
            # WLED applies ps/pl asynchronously -- the response we just got
            # reflects state from *before* the preset/playlist actually
            # loads. Force a fresh read so self.state is correct afterward.
            await self.status_update()
        if has_preset_updates:
            await self._update_presets()
        print(f"{self!r} ran command: {command}")
        return self

    def _diff_command(self, target_state: dict) -> dict:
        """The WLED command needed to move from the current state to
        ``target_state`` (a full-state dict, e.g. from ``state.todict()``/
        ``snapshot()``/a ``state_history`` entry) -- only the fields that
        actually differ. Shared by ``revert()`` and ``restore()``."""
        cur_state = self.state.todict()
        return {k: v for k, v in target_state.items() if v != cur_state.get(k)}

    async def revert(self, steps: int = 1):
        previous_state = self.state_history[steps]
        await self.post_state(data=self._diff_command(previous_state))
        self._update_state_history()
        return self.state.todict()

    def snapshot(self) -> dict:
        """Capture the device's full current state as a plain dict,
        independent of ``state_history`` -- pair with ``restore()`` so a
        tool can return to an exact prior state (whatever was actually
        running -- an effect, a different color, ...) without leaving
        scratch work on the undo stack ``revert()`` walks. Used by
        ``Installation.ruler_sweep()``/``bisect_boundary()``/
        ``boundary_slider()``."""
        # ToDO force a fetch?
        return self.state.todict()

    async def restore(self, snapshot: dict) -> "Device":
        """Push whatever's needed to bring the device back to a
        previously captured ``snapshot()``, WITHOUT touching
        ``state_history`` -- unlike ``revert()``, a ``restore()`` call
        never lands on the undo stack itself."""
        await self.post_state(data=self._diff_command(snapshot))
        return self

    def on(self) -> "Device":
        self.state.update({"on": True})
        return self

    def off(self) -> "Device":
        self.state.update({"on": False})
        return self

    def reset_offsets(self, seg_id=None) -> "Device":
        return self._seg_kwargs(seg_id, of=0)

    def reverse(self, seg_id=None) -> "Device":
        return self._seg_kwargs(seg_id, rev=True)

    def unreverse(self, seg_id=None) -> "Device":
        return self._seg_kwargs(seg_id, rev=False)

    def bri(self, val: int) -> "Device":
        return self._state_kwargs(bri=val)

    def set_effect(self, fx: int, seg_id=None) -> "Device":
        return self._seg_kwargs(seg_id, fx=fx)

    def set_pal(self, pal: int, seg_id=None) -> "Device":
        return self._seg_kwargs(seg_id, pal=pal)

    def set_speed(self, sx: int, seg_id=None) -> "Device":
        return self._seg_kwargs(seg_id, sx=sx)

    def randomize_offsets(self) -> "Device":
        for i in range(self.n_seg):
            self.state.seg_id_update(i, {"of": int(np.random.randint(1, max(self.state.seg[i].len - 1, 2)))})
        return self

    def set_seg_kwargs(self, seg_id=None, **kwargs) -> "Device":
        return self._seg_kwargs(seg_id, **kwargs)

    def set_state_kwargs(self, seg_id=None, **kwargs) -> "Device":
        return self._state_kwargs(**kwargs)

    def _set_indexed_color(self, color: Color, color_idx: int = 0, seg_id=None) -> "Device":
        def _with_color_set(seg):
            cur = seg.col if seg.col is not None else [
                Color(0, 0, 0).list,
                Color(0, 0, 0).list,
                Color(0, 0, 0).list,
            ]
            cur = list(cur)
            while len(cur) <= color_idx:
                cur.append(Color(0, 0, 0).list)
            cur[color_idx] = color.list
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
        return self._set_indexed_color(color, 0, seg_id)

    def set_secondary_color(self, color: Color, seg_id=None) -> "Device":
        return self._set_indexed_color(color, 1, seg_id)

    def set_tertiary_color(self, color: Color, seg_id=None) -> "Device":
        return self._set_indexed_color(color, 2, seg_id)

    def set_all_black(self, seg_id=None) -> "Device":
        from .colors import Colors

        return (
            self.set_primary_color(Colors.BLACK.value, seg_id)
            .set_secondary_color(Colors.BLACK.value, seg_id)
            .set_tertiary_color(Colors.BLACK.value, seg_id)
        )

    def illuminate_index(self, idx: int, color: Color, seg_id: Optional[int] = 0) -> "Device":
        """Set one pixel index to a color.

        ``seg_id`` defaults to ``0`` (targets a single segment's local pixel
        index). Pass ``seg_id=None`` explicitly to instead push the same
        indexed-color command onto every segment.
        """
        if seg_id is not None:
            self.state.seg_id_update(seg_id, {"i": [idx, color.list]})
        else:
            self.state.seg_update({"i": [idx, color.list]})
        return self
