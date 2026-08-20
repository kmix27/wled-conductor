"""Multi-controller installation: the layer that solves "WLED is per-device."

Provides an interface to send unified commands to multiple configured 
WLED devices through the JSON API.  

An ``Installation`` owns two or more
``Device`` instances and merges each of their named segments into one flat
namespace (``self.seg_idx``), so a single call can target segments by name or
substring across every controller in the installation instead of you having
to loop over devices by hand.

Takes a chained approach to building commands, most methods return an Installation object allowing you 
to accumulate changes that can be sent once. 

Sending a concurrent single command to all devices keeps motion effects better aligned than WLED's 
own UDP send/receive as there's no introduced latency between nodes.

Example:
```
# configure two WLED devices each driving 8 strings of 130 pixels
  
CFG = {
    "device_1":{"ip":"<device_1_ip>",
         "named_segments": [('string_00', Segment(id=0,start=0, stop=130,rev=False, mi=False)),
                             ('string_01', Segment(id=1,start=130, stop=260,rev=False, mi=False)),
                             ('string_02', Segment(id=2,start=260, stop=390,rev=False, mi=False)),
                             ('string_03', Segment(id=3,start=390, stop=520,rev=False, mi=False)),
                             ('string_04', Segment(id=4,start=520, stop=650,rev=False, mi=False)),
                             ('string_05', Segment(id=5,start=650, stop=780,rev=False, mi=False)),
                             ('string_06', Segment(id=6,start=780, stop=910,rev=False, mi=False)),
                             ('string_07', Segment(id=7,start=910, stop=1040,rev=False, mi=False))],
          "uniform_len_segs":True,
          "physical_strings":8,
         },
    "device_2":{"ip":"<device_2_ip>",
          "named_segments": [('string_10', Segment(id=0,start=0, stop=130,rev=False, mi=False)),
                             ('string_11', Segment(id=1,start=130, stop=260,rev=False, mi=False)),
                             ('string_12', Segment(id=2,start=260, stop=390,rev=False, mi=False)),
                             ('string_13', Segment(id=3,start=390, stop=520,rev=False, mi=False)),
                             ('string_14', Segment(id=4,start=520, stop=650,rev=False, mi=False)),
                             ('string_15', Segment(id=5,start=650, stop=780,rev=False, mi=False)),
                             ('string_16', Segment(id=6,start=780, stop=910,rev=False, mi=False)),
                             ('string_17', Segment(id=7,start=910, stop=1040,rev=False, mi=False))],
          "uniform_len_segs":True,
          "physical_strings":8,
         }
}

# register the installation providing controll over the entire space at once
my_installation = await Installation.create(CFG)

# chain together a command 
# the final call to .sync() sends the command to both controllers concurrently
await my_installation.seg(fx=102, bri=255).pal(27).sync()

# Tracks past present and desired future state of your devices
# commands built and sent with .sync() are diff'd against the present state of all configured controllers
# only the necessary changes are sent
# .revert() allows you to easilly return to previous states   
await my_installation.revert(steps=1) 
```
"""

from __future__ import annotations
import asyncio
import warnings
from collections import defaultdict
from pathlib import Path
from typing import Optional

from wled import WLEDConnectionError, WLEDInvalidResponseError

from wled_control._async import gather_await
from wled_control.boundary_finder import BoundaryIndexStore, BusIdentity, DeviceIdentity
from wled_control.colors import Color, Colors
from wled_control.device import Device


class Installation:
    """A named collection of :class:`Device` controllers treated as one unit."""

    def __init__(self, **kwargs):
        self._ctrl: dict[str, Device] = kwargs["ctrl"]
        self.ctrl: list[Device] = []
        self.seg_idx: dict[str, dict] = {}
        self.failed: dict[str, Exception] = {}
        self.boundaries = BoundaryIndexStore(kwargs.get("boundary_store_path"))
        for i, (k, v) in enumerate(self._ctrl.items()):
            self.ctrl.append(v)
            setattr(self, k, v)
            for name, sidx in v.named_seg_index.items():
                self.seg_idx[name] = {"cidx": i, "sidx": sidx}

    @classmethod
    async def create(
        cls,
        ctr_conf: dict,
        retries: int = 2,
        retry_delay: float = 2.0,
        boundary_store_path: Optional[Path] = None,
    ) -> "Installation":
        """Build an Installation from a config dict, e.g. ``{"h0": {"ip": ...,
        "named_segments": [...], "uniform_len_segs": bool}, "h1": {...}}``.

        A controller that fails with ``wled.WLEDConnectionError`` (which
        covers its ``WLEDConnectionTimeoutError`` subclass too -- an
        unreachable/offline device, not a bug) is retried up to ``retries``
        more times, waiting ``retry_delay`` seconds between attempts. Any
        other exception type propagates immediately instead of being
        retried or absorbed, so a real bug doesn't get silently mistaken
        for a flaky device.

        If a controller is still unreachable after all attempts, the
        Installation is still built from whichever controllers *did* come
        up. The missing controller just never gets its named attribute set
        (``installation.h1`` raises a normal ``AttributeError`` if code
        tries to use it), every failure is warned about once
        (``RuntimeWarning``), and all of them are collected on
        ``installation.failed`` (``{ctr_name: exception}``) so they're
        queryable later too, not just visible in a warning that scrolled
        past.

        ``boundary_store_path`` overrides where found segment-boundary
        indices (see ``mark_boundary``/``ruler_sweep`` below) are persisted
        -- defaults to ``~/.wled_control/boundary_indices.json`` if not
        given. Records are keyed by controller hardware identity (MAC),
        so they survive re-running ``create()`` regardless of this path
        staying the same.
        """
        async def _create_one(ctr_name, conf):
            named_segments = conf.get("named_segments")
            attempt = 0
            while True:
                try:
                    if named_segments is not None:
                        ns = named_segments.copy()
                        dev = await Device.create(conf["ip"], named_offsets=ns)
                        await dev.make_named_segs(ns)
                    else:
                        dev = await Device.create(conf["ip"])
                    dev.uniform_len_segs = conf.get("uniform_len_segs", False)
                    return ctr_name, dev
                except (WLEDConnectionError,WLEDInvalidResponseError)  as e:
                    if attempt >= retries:
                        return ctr_name, e
                    attempt += 1
                    await asyncio.sleep(retry_delay)

        results = await asyncio.gather(*(_create_one(n, c) for n, c in ctr_conf.items()))
        ctrl = {n: v for n, v in results if isinstance(v, Device)}
        failed = {n: v for n, v in results if not isinstance(v, Device)}
        if failed:
            warnings.warn(
                f"Installation.create(): {len(failed)}/{len(ctr_conf)} "
                f"controller(s) unreachable after {retries + 1} attempt(s) "
                "each, continuing without them: "
                + ", ".join(
                    f"{n} ({type(e).__name__}: {e})" for n, e in failed.items()
                ),
                RuntimeWarning,
            )
        inst = cls(ctrl=ctrl, boundary_store_path=boundary_store_path)
        inst.failed = failed
        return inst

    def _identity_for(self, ctr_name: str) -> DeviceIdentity:
        """Build a DeviceIdentity for a configured controller, for use with
        the boundary index store. Reads live off the connected Device
        rather than trusting ``ctr_name`` alone, since that's just the
        config-level label -- see boundary_finder.py for why."""
        device = self._ctrl[ctr_name]
        info = device.info or {}
        return DeviceIdentity(
            mac=info.get("mac"),
            ip=device.ip,
            name=ctr_name,
            device_id=info.get("deviceId"),
        )

    async def _bus_identity_for(self, device: Device, global_index: int) -> BusIdentity:
        """Resolve which physical bus/output a global pixel index lives on,
        fetching ``device.buses`` first if it hasn't been already (see
        ``Device.fetch_buses()``). This is what lets boundary records stay
        correctly scoped per physical string instead of clobbering across
        segments/strings that happen to share a label."""
        if device.buses is None:
            await device.fetch_buses()
        return BusIdentity.from_bus(device.bus_for_index(global_index))

    async def mark_boundary(
        self, ctr_name: str, label: str, index: int, seg_id: int = 0
    ) -> None:
        """Record a found segment-boundary index for a controller (see
        roadmap item 3 / ruler_sweep below), scoped to the PHYSICAL bus/
        output it's actually on -- so the same label recorded on different
        physical strings (e.g. "trunk_end" on string 1 and string 3) is
        kept independent instead of clobbering, regardless of how the
        pixel space is currently sliced into segments. Persisted
        immediately so it survives re-running Installation.create().

        ``index`` is the segment-LOCAL pixel index -- the same one
        illuminate_index/ruler_sweep/bisect_boundary/boundary_slider all
        work in (WLED's "i" field addresses within a segment, not the
        whole device -- confirmed via kno.wled.ge's JSON API docs).
        ``seg_id`` identifies which segment's current ``start`` offset to
        resolve that local index against, in order to (a) find the
        physical bus it lands on and (b) derive the global index -- both
        get stored alongside the local one.
        """
        device = self._ctrl[ctr_name]
        global_index = device.state.seg[seg_id].start + index
        bus = await self._bus_identity_for(device, global_index)
        self.boundaries.mark(self._identity_for(ctr_name), bus, label, index, global_index)
    
    async def mark_uniform_boundary(self, ctr_name:str, label:str,  index:int ) -> None:
        """ Applies the same boundary label for all bus locations (strings) on a controller at the given index. 
            ``index`` is the segment-LOCAL pixel index -- the same one
            illuminate_index/ruler_sweep/bisect_boundary/boundary_slider all
            work in (WLED's "i" field addresses within a segment, not the
            whole device -- confirmed via kno.wled.ge's JSON API docs).
        """
        device = self._ctrl[ctr_name]
        for i in range(device.n_seg):
            await self.mark_boundary(ctr_name, label, index, i )

    async def mark_bus_bounds(
        self, ctr_name: str, start_label: str = "bus_start", end_label: str = "bus_end"
    ) -> None:
        """Mark every physical bus/string on a controller with its own
        first-pixel and last-pixel boundary, derived directly from
        confirmed bus geometry (``Device.buses``, from ``GET /json/cfg``)
        rather than resolved through a segment's ``start`` offset the way
        ``mark_boundary``/``mark_uniform_boundary`` do.

        This sidesteps the segment<->bus 1:1 assumption
        ``mark_uniform_boundary`` makes (true on the tree install today
        only by coincidence of routing constraints -- not true in general;
        see ``wled-journal-2026-08-15-physical-bus-scoping.md``) by reading
        each bus's own ``start``/``len`` straight off its ``Bus`` record
        instead of going through ``device.state.seg[seg_id].start``. Every
        bus gets exactly two entries regardless of how many segments
        currently overlap it.

        Also doubles as a guaranteed-correct reference point next to any
        hand-marked boundary -- e.g. a mis-marked ``upper_branch_end``
        sitting one past a bus's real last pixel is immediately visible
        next to a correctly-derived ``bus_end`` via ``get_boundaries_all()``.

        Fetches ``device.buses`` first if it hasn't been already. Labels
        default to ``"bus_start"``/``"bus_end"``; override if you'd rather
        use different names (e.g. to match ``"string_start"``/
        ``"string_end"`` terminology).
        """
        device = self._ctrl[ctr_name]
        if device.buses is None:
            await device.fetch_buses()
        identity = self._identity_for(ctr_name)
        for bus in device.buses:
            if bus.start is None or bus.len is None:
                raise ValueError(
                    f"{device!r}: bus {bus.pin!r} is missing start/len data "
                    "from /json/cfg -- can't derive its bounds."
                )
            bus_identity = BusIdentity.from_bus(bus)
            self.boundaries.mark(identity, bus_identity, start_label, 0, bus.start)
            self.boundaries.mark(
                identity, bus_identity, end_label, bus.len - 1, bus.stop - 1
            )

    async def get_boundaries(self, ctr_name: str, seg_id: int = 0) -> dict[str, dict]:
        """``{label: {"local": idx, "global": idx}}`` previously recorded
        for the physical bus that segment ``seg_id`` currently lives on
        (resolved via its current ``start`` offset -- works regardless of
        how segments have been split/renamed since the boundary was
        marked, since the physical bus itself is what's actually being
        looked up). Use ``get_boundaries_all()`` to see every physical
        bus's boundaries on a controller at once."""
        device = self._ctrl[ctr_name]
        global_index = device.state.seg[seg_id].start
        bus = await self._bus_identity_for(device, global_index)
        return self.boundaries.get(self._identity_for(ctr_name), bus)

    def get_boundaries_all(self, ctr_name: str) -> dict[str, dict[str, dict]]:
        """``{bus_key: {label: {"local":, "global":}}}`` across every
        physical bus recorded for a controller -- doesn't need to resolve
        a specific segment/bus, so (unlike ``get_boundaries()``) this
        doesn't touch the network."""
        return self.boundaries.get_all_buses(self._identity_for(ctr_name))

    async def ruler_sweep(
        self,
        ctr_name: str,
        seg_id: int = 0,
        *,
        start: int = 0,
        stop: Optional[int] = None,
        step: int = 10,
        color: Color = Colors.WHITE.value,
        dwell: float = 1.0,
        clear_first: bool = True,
    ) -> None:
        """Illuminate every `step`-th pixel index on one controller's
        segment, pausing `dwell` seconds between each, so you can eyeball
        landmark positions on a long/complex run before zooming in with a
        bisection helper or the live slider.

        Explicitly blacks out the previously-lit pixel before lighting the
        next one. WLED's individual-LED override (the `i` field
        illuminate_index uses) freezes the segment and stays lit until
        something explicitly overwrites it -- confirmed against real
        hardware 2026-08-15, it does NOT get cleared just by lighting a
        different index next. Skipping this leaves a trail of stuck-on
        pixels behind as the sweep progresses.

        Captures the segment's exact state (whatever was actually running
        -- an effect, a different color, off, ...) the instant this is
        called, and restores exactly that when done, including if
        interrupted -- confirmed against real hardware 2026-08-15 that
        always reverting to black regardless of what was there before was
        confusing to work with. None of this sweep's own illuminate/black
        calls are recorded onto the device's undo history
        (`state_history`), so `Installation.revert()`/`Device.revert()`
        afterward see straight through to whatever was current before this
        was called, same as if the sweep never happened.

        Doesn't record anything itself -- once you've spotted a landmark,
        call await installation.mark_boundary(ctr_name, label, idx,
        seg_id=seg_id) separately.

            await install.ruler_sweep("t0", seg_id=0, step=15, dwell=1.5)
            # ... note where the lit pixel crosses the branch fork by eye ...
            await install.mark_boundary("t0", "branch_fork", 47, seg_id=0)
        """
        device = self._ctrl[ctr_name]
        stop = stop if stop is not None else device.state.seg[seg_id].len
        snapshot = device.snapshot()
        prev_idx: Optional[int] = None
        try:
            if clear_first:
                await device.set_all_black(seg_id=seg_id).update(record_history=False)
            for idx in range(start, stop, step):
                if prev_idx is not None and prev_idx != idx:
                    await device.illuminate_index(prev_idx, Colors.BLACK.value, seg_id=seg_id).update(record_history=False)
                await device.illuminate_index(idx, color, seg_id=seg_id).update(record_history=False)
                print(f"{ctr_name}[{seg_id}] idx={idx}")
                prev_idx = idx
                await asyncio.sleep(dwell)
        finally:
            await device.restore(snapshot)

    async def bisect_boundary(
        self,
        ctr_name: str,
        label: Optional[str] = None,
        seg_id: int = 0,
        *,
        start: int = 0,
        stop: Optional[int] = None,
        color: Color = Colors.WHITE.value,
        clear_first: bool = True,
        ask=input,
    ) -> Optional[int]:
        """Binary-search for a segment boundary: light the midpoint index,
        ask whether it's at-or-after the landmark you're looking for, and
        narrow the search range accordingly -- ~log2(n) steps instead of
        manually stepping through every index. Converges to the smallest
        index satisfying "at or after the boundary", i.e. the first pixel
        on the far side of the split.

        Answer 'y'/'yes' at the prompt if the lit pixel is AT or PAST the
        landmark (further along the physical string, or exactly on it);
        'n'/'no' if it's still before. 'q'/'quit' aborts and returns None
        -- the segment still gets restored to its original state either
        way (same try/finally pattern as ruler_sweep).

        Like ruler_sweep, explicitly blacks out the previously-lit midpoint
        before lighting the next one -- WLED's individual-LED override
        doesn't clear on its own (confirmed against real hardware
        2026-08-15; see ruler_sweep's docstring for detail) -- and, also
        like ruler_sweep, captures the segment's exact state when called
        and restores exactly that when done rather than hard-coding black,
        without recording any of its own illuminate/black calls onto the
        device's undo history (see ruler_sweep's docstring for detail).

        If `label` is given, the converged index is recorded immediately
        via mark_boundary() before returning -- leave it None to inspect
        the result first (e.g. re-run to double check) before deciding to
        persist it yourself.

            idx = await install.bisect_boundary("t0", "branch_fork", seg_id=0)
            # prompts interactively in the notebook cell, returns e.g. 47,
            # and records it under "branch_fork" since a label was given

        `ask` is the prompt function, defaulting to the builtin `input` --
        overridable (mainly for tests) to supply answers programmatically.
        """
        device = self._ctrl[ctr_name]
        stop = stop if stop is not None else device.state.seg[seg_id].len
        if start >= stop:
            raise ValueError(f"empty search range: start={start} >= stop={stop}")
        snapshot = device.snapshot()
        low, high = start, stop
        prev_idx: Optional[int] = None
        try:
            if clear_first:
                await device.set_all_black(seg_id=seg_id).update(record_history=False)
            while low < high:
                mid = (low + high) // 2
                if prev_idx is not None and prev_idx != mid:
                    await device.illuminate_index(prev_idx, Colors.BLACK.value, seg_id=seg_id).update(record_history=False)
                await device.illuminate_index(mid, color, seg_id=seg_id).update(record_history=False)
                prev_idx = mid
                answer = None
                while answer not in ("y", "n", "q"):
                    raw = ask(
                        f"{ctr_name}[{seg_id}] idx={mid} (range {low}-{high - 1}) "
                        f"-- at or after the boundary? [y/n, q to abort]: "
                    ).strip().lower()
                    if raw in ("y", "yes"):
                        answer = "y"
                    elif raw in ("n", "no"):
                        answer = "n"
                    elif raw in ("q", "quit"):
                        answer = "q"
                if answer == "q":
                    print(f"{ctr_name}[{seg_id}] bisect_boundary aborted")
                    return None
                elif answer == "y":
                    high = mid
                else:
                    low = mid + 1
            print(f"{ctr_name}[{seg_id}] converged: idx={low}")
            if label is not None:
                await self.mark_boundary(ctr_name, label, low, seg_id=seg_id)
            return low
        finally:
            await device.restore(snapshot)

    def boundary_slider(
        self,
        ctr_name: str,
        seg_id: int = 0,
        *,
        start: int = 0,
        stop: Optional[int] = None,
        color: Color = Colors.WHITE.value,
        label: str = "",
    ):
        """Live ``ipywidgets.IntSlider`` bound to ``illuminate_index`` --
        roadmap item 3's third approach, for free-form browsing of a
        segment's pixel indices (vs. ``ruler_sweep``'s coarse scan or
        ``bisect_boundary``'s structured search). Requires the optional
        ``ipywidgets`` dependency (``pip install wled_control[widgets]``).

            display(install.boundary_slider("t0", seg_id=0))

        Returns a ``BoundarySlider`` -- drag its slider, type a label,
        click "Mark boundary here" to record via ``mark_boundary()``, click
        "Restore original" (or call ``.restore()``) when done, since unlike
        ``ruler_sweep``/``bisect_boundary`` this doesn't auto-revert (no
        natural end point for a widget that just sits in a cell). Restores
        whatever the segment's exact state was when the slider was
        constructed (not just black), and none of the slider's own
        illuminate calls are recorded onto the device's undo history --
        same behavior as ``ruler_sweep``/``bisect_boundary``, see
        ``ruler_sweep``'s docstring for detail.
        """
        from .boundary_slider import BoundarySlider

        return BoundarySlider(
            self, ctr_name, seg_id, start=start, stop=stop, color=color, label=label
        )

    @gather_await
    async def sync(self):
        """
        Push every controller's pending diff to its device, concurrently.
        generally the final call in a chain of updates eg 
        
        """
        return [c.update() for c in self.ctrl]

    @gather_await
    async def revert(self, steps: int = 1):
        """Undo the last `steps` sync()'d update(s) on every controller, concurrently."""
        return [c.revert(steps) for c in self.ctrl]

    async def demo_sync(self, seconds: int = 10) -> None:
        """Push whatever changes are currently queued (via seg/eff/etc.),
        hold for `seconds`, then back them out.

            await install.seg(seg_kwd="string", bri=200).demo_sync(15)

        The push and the wait are wrapped in the same try/finally so an
        interrupted demo -- an exception partway through sync(), a cancelled
        task, Ctrl-C in a notebook cell -- still triggers the revert instead of
        leaving the installation stuck showing the demo state indefinitely.
        """
        try:
            await self.sync()
            await asyncio.sleep(seconds)
        finally:
            await self.revert()

    def _ctrl_indexed_set(self, seg_names) -> dict[int, list[int]]:
        """Group named segments by which controller (index into ``self.ctrl``)
        they live on, resolving each to its local segment id."""
        d: dict[int, list[int]] = defaultdict(list)
        for s in seg_names:
            idxs = self.seg_idx[s]
            d[idxs["cidx"]].append(idxs["sidx"])
        return d

    @gather_await
    async def sync_split_segs(self, lower_len: int):
        return [c.split_segs(lower_len) for c in self.ctrl]

    @gather_await
    async def sync_unsplit_segs(self):
        return [c.unsplit_segs() for c in self.ctrl]
    
    @gather_await 
    async def status_update(self):
        return [c.status_update() for c in self.ctrl]

    def bri(self, val: int) -> "Installation":
        [c.bri(val) for c in self.ctrl]
        return self

    def _resolve_by_kwd(self, seg_kwd: str) -> dict[int, list[int]]:
        seg_names = [k for k in self.seg_idx.keys() if seg_kwd in k]
        return self._ctrl_indexed_set(seg_names)

    def seg(self, seg_kwd=None, seg_id=None, **kwargs) -> "Installation":
        """Update segment fields across controllers.

        ``seg_kwd``: a substring matched against every named segment across
        every controller (e.g. ``"eave"`` matches segments on both h0 and h1).
        ``seg_id``: passed straight through to each controller's
        ``set_seg_kwargs`` when ``seg_kwd`` isn't used.
        """
        if seg_kwd is not None:
            idx = self._resolve_by_kwd(seg_kwd)
            [c.set_seg_kwargs(seg_id=idx.get(i), **kwargs) for i, c in enumerate(self.ctrl) if i in idx]
        else:
            [c.set_seg_kwargs(seg_id, **kwargs) for c in self.ctrl]
        return self

    def state(self, **kwargs) -> "Installation":
        [c.set_state_kwargs(**kwargs) for c in self.ctrl]
        return self

    def eff(self, eff_id: int, seg_kwd=None, seg_id=None) -> "Installation":
        if seg_kwd is not None:
            idx = self._resolve_by_kwd(seg_kwd)
            [c.set_effect(eff_id, seg_id=idx.get(i)) for i, c in enumerate(self.ctrl) if i in idx]
        else:
            [c.set_effect(eff_id, seg_id=seg_id) for c in self.ctrl]
        return self

    def pal(self, val: int, seg_kwd=None, seg_id=None) -> "Installation":
        if seg_kwd is not None:
            idx = self._resolve_by_kwd(seg_kwd)
            [c.set_pal(val, seg_id=idx.get(i)) for i, c in enumerate(self.ctrl) if i in idx]
        else:
            [c.set_pal(val, seg_id=seg_id) for c in self.ctrl]
        return self

    def speed(self, val: int, seg_kwd=None, seg_id=None) -> "Installation":
        if seg_kwd is not None:
            idx = self._resolve_by_kwd(seg_kwd)
            [c.set_speed(val, seg_id=idx.get(i)) for i, c in enumerate(self.ctrl) if i in idx]
        else:
            [c.set_speed(val, seg_id=seg_id) for c in self.ctrl]
        return self

    def reset_offsets(self) -> "Installation":
        [c.reset_offsets() for c in self.ctrl]
        return self

    def _indexed_color(self, color: Color, color_idx: int) -> "Installation":
        [c._set_indexed_color(color, color_idx) for c in self.ctrl]
        return self

    def primary(self, color: Color) -> "Installation":
        return self._indexed_color(color, 0)

    def secondary(self, color: Color) -> "Installation":
        return self._indexed_color(color, 1)

    def tertiary(self, color: Color) -> "Installation":
        return self._indexed_color(color, 2)

    def randomize_offsets(self) -> "Installation":
        [c.randomize_offsets() for c in self.ctrl]
        return self

    def reset_offsets(self) -> "Installation":
        [c.reset_offsets() for c in self.ctrl]
        return self

    def reverse(self, seg_id=None) -> "Installation":
        [c.reverse(seg_id) for c in self.ctrl]
        return self

    def unreverse(self, seg_id=None) -> "Installation":
        [c.unreverse(seg_id) for c in self.ctrl]
        return self

    def mirror(self, seg_id=None) -> "Installation":
        [c.set_seg_kwargs(seg_id, mi=True) for c in self.ctrl]
        return self

    def unmirror(self, seg_id=None) -> "Installation":
        [c.set_seg_kwargs(seg_id, mi=False) for c in self.ctrl]
        return self

    async def save(self, preset_id: int):
        await self.state(psave=preset_id).sync()

    async def on(self):
        await self.state(on=True).sync()

    async def off(self):
        await self.state(on=False).sync()
