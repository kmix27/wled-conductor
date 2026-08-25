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

from typing import Optional

import aiohttp
import numpy as np
from wled import WLED
from yarl import URL

from wled_control.colors import Color
from wled_control.models import Bus, Segment, State, Palette, DevicePalettes
from wled_control.parse_effect_metadata import parse_effects
from wled_control._async import _fetch_concurrent


def _normalize_named_entry(entry: tuple) -> tuple[str, Segment, set[str]]:
    """Accept either a ``(name, Segment)`` pair (today's ``named_segments``/
    layout-entry convention) or a ``(name, Segment, tags)`` triple (roadmap
    item 5, tagging) and return the triple form uniformly, defaulting to an
    empty tag set for the 2-tuple case. ``tags`` may be any iterable of
    strings; always normalized to a ``set``.

    Central so ``make_named_segs()``/``stage_layout()`` both accept either
    shape identically, without ``named_segments``'s existing 2-tuple
    convention ever having to change for callers who don't use tags --
    including every existing hand-written CFG and every fragment of
    ``installation.py``'s wizard/basic-layouts generators that don't
    (yet) emit a 3rd element.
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
        self._base = kwargs["_base"]
        self.named_offsets = kwargs["named_offsets"]
        self.state = State.from_json(self._base["state"])
        self._initial_seg_state = self.state.seg
        self.info = self._base["info"]
        self.effects = self._base["effects"]
        self.palette_names = self._base["palettes"]
        self.state_history = [self.state.todict()]
        self.n_seg = len(self.state.seg)
        self.state_uri = "/json/state"
        self.named_seg_index: dict[str, int] = {}
        # {segment_name: {tag, ...}} -- roadmap item 5 (tagging). Populated
        # from an optional 3rd element on named_segments/layout entries
        # (see _normalize_named_entry()) by make_named_segs()/
        # stage_layout(); merged into Installation.seg_tags by
        # Installation._rebuild_seg_idx(), which is also where runtime
        # tags added via Installation.tag() live on top of whatever's
        # declared here.
        self.named_tags: dict[str, set[str]] = {}
        self.uniform_len_segs = False
        self.maxseg_override: Optional[int] = None
        # set by stage_layout() (Installation.set_layout()) when a layout
        # switch is queued but not yet pushed -- see stage_layout()/
        # update() below. _pre_layout_snapshot is what update() rolls
        # back to if the push that would apply the staged layout fails.
        self._pending_prune_from: Optional[int] = None
        self._pending_prune_maxseg: Optional[int] = None
        self._pre_layout_snapshot: Optional[dict] = None
        self.fxdata = kwargs['_fxdata']
        self._effects_metadata = parse_effects(self.effects, kwargs.get("_fxdata") or [])
        self._raw_presets = kwargs['_presets']
        self.presets = State.presets_from_json(self._raw_presets)
        self.buses: Optional[list[Bus]] = None
        # Populated by build_palettes() (an extra /json/palx round trip,
        # so it's opt-in, not part of create() -- see that method).
        # Pre-defined here so reading .palettes before that's been called
        # is a clear None, not an AttributeError.
        self.palette_data: Optional[dict[int, list]] = None
        self.palettes: Optional[DevicePalettes] = None


    def __repr__(self) -> str:
        return f"Device @{self.ip}"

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



    @classmethod
    async def create(cls, ip, **kwargs) -> "Device":
        async_base,  async_fxdata, async_presets = await _fetch_concurrent(
            ip, ["/json", "/json/fxdata", "/presets.json"]
        )
        named_offsets = kwargs.get("named_offsets", None)
        return cls(
            ip=ip,
            _base=async_base,
            named_offsets=named_offsets,
            _fxdata=async_fxdata,
            _presets=async_presets,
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
            self.state_history = [snapshot] + self.state_history
        else:
            self.state_history = [self.state.todict()] + self.state_history

    async def post(self, uri, data=None):
        handler = WLED(self.ip)
        resp = await handler.request(uri=uri, method="POST", data=data)
        await handler.close()
        return resp

    async def fetch_custom_palette_data(self) -> dict[int, list]:
        """Page through ``/json/palx`` and return ``{palette_id: raw_gradient_stops}``
        for every custom and usermod palette this controller has.

        This is a less stable hack because WLED doesn't support pagination.
        https://github.com/frenck/python-wled/issues/2097

        The plain ``/json`` response's top-level ``"palettes"`` array (what
        populates ``self.palette_names``) is a hardcoded, compile-time list
        of *built-in* palette names only -- WLED has never generated it from
        the device's actual palette list, at any version, so custom/usermod
        palettes never show up there. They only exist behind this separate,
        paginated endpoint, and only as raw gradient color-stop data (the
        same shape as a ``palette0.json``-style upload) -- custom palettes
        have no name in the API at all.

        This matters specifically since WLED 0.16 renumbered custom
        palettes to count down from id 200 (200, 199, 198, ...), with ids
        201-255 reserved for usermod-generated palettes (e.g. AudioReactive).
        Presets saved before that renumbering reference the *old* ids and
        silently resolve to whatever built-in palette now sits there. Diff
        the gradient stops this returns against your original palette
        upload files to confirm which id is which before re-saving presets.
        """
        page = 0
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

    async def build_palettes(self) -> "DevicePalettes":
        """Fetch and parse this device's custom/usermod palette data into
        ``self.palettes``. Not part of ``create()`` -- it's an extra
        ``/json/palx`` round trip (itself potentially several requests, one
        per page, via the pagination hack above) that most callers won't
        need every time a ``Device`` is built, so it stays opt-in.
        ``self.palettes``/``self.palette_data`` are ``None`` until this has
        been awaited at least once.
        """
        self.palette_data = await self.fetch_custom_palette_data()
        # `info=self.info` makes classification version-aware (see
        # DevicePalettes.__init__/_classify_mutable_palette_ids in
        # models.py) -- self.info is already fetched as part of Device
        # creation, so this is zero extra network cost. Pre-16 firmware
        # counts custom palettes down from 255, not 200, and has no
        # separate usermod id range at all; confirmed against real
        # hardware, see
        # wled-journal-2026-08-25-baseline-compat-fixes-designed.md.
        self.palettes = DevicePalettes(self.palette_names, self.palette_data, info=self.info)
        return self.palettes

    async def post_state(self, data=None):
        new_state = await self.post(uri=self.state_uri, data=data)
        self.state = State.from_json(new_state)

    async def status_update(self):
        handler = WLED(self.ip)
        self._base = await handler.request(uri="/json", method="GET")
        self.info = self._base["info"]
        self.effects = self._base["effects"]
        self.palette_names = self._base["palettes"]
        self.state = State.from_json(self._base["state"])
        await handler.close()
        return self.state.todict()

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

    def stage_layout(self, entries: list[tuple], maxseg: int) -> None:
        """Locally stage ``entries`` (one layout's resolved ``(name,
        Segment)`` list, in id order -- or ``(name, Segment, tags)`` if the
        layout declares tags, see ``_normalize_named_entry()``) as this
        device's pending segment geometry -- no network I/O. Called by
        ``Installation.set_layout()``.

        Replaces ``self.state.seg``/``self.state._seg_map`` with fresh
        ``Segment`` objects for the target layout's ids, each freshly
        marked dirty (via ``Segment.update()``) so ``tocommand()``
        includes its full geometry (``start``/``stop``/``rev``/``mi``,
        ``bm`` if the layout sets one, and ``n`` for parity with the WLED
        UI) the next time ``update()`` runs -- regardless of whether
        those values happen to already match what's live, since nothing
        here reads live state. Updates ``named_seg_index``/``n_seg``
        immediately, so a ``seg(seg_kwd=...)`` call chained right after
        (before ``update()``/``sync()`` ever runs) resolves against the
        NEW layout right away.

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
        call, not every one since the last successful ``sync()``.

        Any segment-appearance field already queued (via
        ``set_seg_kwargs``) against the OLD ids and not yet pushed is
        discarded here, since those ids may not exist in the new layout
        -- chain appearance calls AFTER ``set_layout()``, not before.

        Known gap: doesn't reset ``bm`` on a target id that previously
        held one but shouldn't in the new layout (e.g. switching an
        overlay id back to a plain segment) -- WLED's "no blend" default
        value isn't confirmed here, so nothing is sent for ``bm`` rather
        than guessing one. Pre-existing in the live-diff design this
        replaced, not new here.
        """
        self._pre_layout_snapshot = {
            "seg": self.state.seg,
            "seg_map": dict(self.state._seg_map),
            "named_seg_index": dict(self.named_seg_index),
            "named_tags": dict(self.named_tags),
            "n_seg": self.n_seg,
        }
        normalized = [_normalize_named_entry(e) for e in entries]
        new_segs = []
        for name, seg, _tags in normalized:
            staged = Segment(id=seg.id)
            fields = {
                "start": seg.start,
                "stop": seg.stop,
                "rev": seg.rev,
                "mi": seg.mi,
                "n": name,
            }
            if seg.bm is not None:
                fields["bm"] = seg.bm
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
        """
        command = self.state.tocommand()
        if self._pending_prune_from is not None:
            prune_cmds = [
                {"id": i, "stop": 0}
                for i in range(self._pending_prune_from, self._pending_prune_maxseg)
            ]
            if prune_cmds:
                command["seg"] = command.get("seg", []) + prune_cmds
        has_deferred_apply = any(k in ("ps", "pl") for k in command)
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
                self._pending_prune_from = None
                self._pending_prune_maxseg = None
                self._pre_layout_snapshot = None
            raise
        self._pending_prune_from = None
        self._pending_prune_maxseg = None
        self._pre_layout_snapshot = None
        if has_deferred_apply:
            # WLED applies ps/pl asynchronously -- the response we just got
            # reflects state from *before* the preset/playlist actually
            # loads. Force a fresh read so self.state is correct afterward.
            await self.status_update()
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

    async def make_named_segs(self, named_offsets) -> "Device":
        """Apply ``named_offsets`` (``(name, Segment)`` pairs, or
        ``(name, Segment, tags)`` triples -- see ``_normalize_named_entry()``)
        as this device's live segments, and record ``named_seg_index``/
        ``named_tags`` from them."""
        entries = [_normalize_named_entry(e) for e in named_offsets]
        seg_data = [seg.todict() for name, seg, _tags in entries]
        self.named_seg_index = {name: seg.id for name, seg, _tags in entries}
        self.named_tags = {name: tags for name, seg, tags in entries if tags}
        await self.post_state({"seg": seg_data})
        self.n_seg = len(entries)
        return self

    async def split_segs(self, lower_len: int) -> "Device":
        if not self.uniform_len_segs:
            raise ValueError("split is only defined on even length strings")
        from .colors import LEDUtils

        string_len = self.state.seg[0].len
        n_strings = len(self.named_offsets)
        seg_data = LEDUtils.even_segs(lower_len, string_len, n_strings)
        await self.post_state({"seg": seg_data})
        self.n_seg = len(self.state.seg)
        return self

    async def unsplit_segs(self) -> "Device":
        await self.make_named_segs(self.named_offsets)
        return self
