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
# configure two WLED devices each driving 8 strings of 130 pixels.
# named_segments is always a {layout_name: [entries]} dict -- one or more
# named layouts per controller, applied with set_layout().

CFG = {
    "device_1": {"ip": "<device_1_ip>",
         "named_segments": {
             "strings": [('string_00', Segment(id=0, start=0, stop=130)),
                         ('string_01', Segment(id=1, start=130, stop=260)),
                         # ...
                         ('string_07', Segment(id=7, start=910, stop=1040))],
         },
    },
    "device_2": {"ip": "<device_2_ip>",
         "named_segments": {
             "strings": [('string_10', Segment(id=0, start=0, stop=130)),
                         # ...
                         ('string_17', Segment(id=7, start=910, stop=1040))],
         },
    },
}

# register the installation providing controll over the entire space at once
my_installation = await Installation.create(CFG)

# create() never pushes geometry -- pick a layout (one POST per controller)
await my_installation.set_layout("strings").sync()

# chain together a command 
# the final call to .sync() sends the command to both controllers concurrently
await my_installation.seg(fx=102, bri=255).pal(27).sync()

# Tracks past present and desired future state of your devices
# commands built and sent with .sync() are diff'd against the present state of all configured controllers
# only the necessary changes are sent
# .revert() allows you to easilly return to previous states
await my_installation.revert(steps=1)

# set_layout() is chainable the same way -- it's a synchronous, local-only
# call (see its docstring), so a layout switch and an appearance update can
# be built up and pushed together as one command per controller:
await my_installation.set_layout("string").state(ps=21).sync()

# set_layout()'s optional ctrl_name restricts a switch to one controller --
# for an asymmetric Installation where different controllers want different
# layouts applied in the same chain:
await my_installation.set_layout("layout_a", "device_1") \
    .set_layout("layout_b", "device_2") \
    .sync()
```
"""

from __future__ import annotations
import asyncio
import re
import warnings
from collections import defaultdict
from pathlib import Path
from typing import Optional

from wled import WLEDConnectionError, WLEDInvalidResponseError

from wled_control._async import gather_await
from wled_control.boundary_finder import BoundaryIndexStore, BusIdentity, DeviceIdentity
from wled_control.preset_sync import SyncedPresetStore
from wled_control.device_state import DeviceStateStore
from wled_control.config import InstallationConfig, LayoutEntry
from wled_control.colors import Color, Colors
from wled_control.device import Device, _normalize_named_entry
from wled_control.models import Segment, State
from wled_control.segment_diff import (
    Category,
    LayoutDriftReport,
    compare_layout,
    geometry_mismatches,
    layout_entries_changes,
)
from wled_control.tag_query import parse_tag_query


class Installation:
    """A named collection of :class:`Device` controllers treated as one unit."""

    def __init__(self, **kwargs):
        self._ctrl: dict[str, Device] = kwargs["ctrl"]
        self.ctrl: list[Device] = []
        self.seg_idx: dict[str, dict] = {}
        # Roadmap item 5 (tagging). self.seg_tags is the single source of
        # truth for every named segment's tags, both device-declared (via
        # named_segments/layout entries -- see Device.named_tags) and
        # runtime-added (via tag()/untag() below); self.tag_idx mirrors it
        # the other way, {tag: {name, ...}}, the same "forward index +
        # reverse index" shape self.seg_idx already uses for names. Both
        # rebuilt by _rebuild_seg_idx().
        self.seg_tags: dict[str, set[str]] = {}
        self.tag_idx: dict[str, set[str]] = {}
        self.failed: dict[str, Exception] = {}
        self.boundaries = BoundaryIndexStore(kwargs.get("boundary_store_path"))
        # {ctr_name: {layout_name: [(name, Segment), ...]}} -- populated
        # from the CFG's "named_segments" dict at create() time (the only
        # accepted shape since list-form was removed, 2026-09-10), or by
        # hand, and consumed by set_layout().
        self.layouts: dict[str, dict[str, list[tuple[str, Segment]]]] = {}
        self.curr_layout = None
        self.identity_by_ctrl: dict[str, DeviceIdentity] = {}
        self.ctrl_by_identity_key: dict[str, str] = {}
        for k, v in self._ctrl.items():
            self.ctrl.append(v)
            setattr(self, k, v)
            v.ctrl_name = k
            self.identity_by_ctrl[k] = v.device_identity
            self.ctrl_by_identity_key[v.device_identity.key] = k
        self._rebuild_seg_idx()
        self._synced_presets = SyncedPresetStore(kwargs.get("synced_preset_store_path"))
        # Device facts (roadmap item 14 section B): which layout each
        # controller was last pushed, shared with every Device created by
        # create(). Read-only from here; Device.update() writes it.
        self.device_state: DeviceStateStore = kwargs.get("device_state") or DeviceStateStore()
        # The config itself (roadmap item 14 section A's minimal model),
        # kept after create()/load(): every controller -- including ones
        # that failed to connect or are "enabled": false -- and every
        # authored layout, including ones self.layouts doesn't register
        # because they exceed maxseg. File-backed once load()/save_cfg()
        # has run (self.cfg.path). See config.py.
        self.cfg: InstallationConfig = kwargs.get("cfg") or InstallationConfig()

    def _available_preset_sync_slots(self, ctrl_names=None) -> set:
        """Preset ids free on EVERY targeted controller (all registered
        controllers if ctrl_names is None) -- the id space sync_save()
        can write to without needing overwrite=True. Deliberately an
        intersection, not a union: an id only counts as "available" if
        it's free EVERYWHERE it needs to be, so writing to it can never
        silently clobber an existing preset on some other controller."""
        names = ctrl_names if ctrl_names is not None else list(self._ctrl)
        if not names:
            return set()
        return set.intersection(*(self._ctrl[n]._available_preset_slots for n in names))

    def _rebuild_seg_idx(self) -> None:
        """Rebuild ``self.seg_idx`` (the flat ``{name: {"cidx":, "sidx":}}``
        map every seg_kwd/name lookup reads) from each controller's current
        ``named_seg_index``. Called at construction time, and again after
        ``set_layout()`` changes what's actually live on a controller --
        without this, name-based lookups (``installation.seg(seg_kwd=...)``,
        etc.) would keep pointing at whatever layout was active when the
        Installation was first created.

        Also rebuilds ``self.seg_tags``/``self.tag_idx`` (roadmap item 5,
        tagging) in the same pass, since both are keyed by the same
        segment names that just changed:

        - Any tag entry for a name no longer present in the fresh
          ``seg_idx`` is dropped -- a segment name a layout switch just
          retired shouldn't leave an orphaned tag behind that could later
          "leak" onto an unrelated segment that happens to reuse the name.
        - Each still-live device's ``named_tags`` (its CFG/layout-declared
          tags -- e.g. the basic-layouts generator's auto-applied
          ``"overlay"`` tag) are merged in with set union, never a wipe --
          so tags added at runtime via ``tag()`` on a name that's still
          live survive repeated ``_rebuild_seg_idx()`` calls (every
          ``sync()`` triggers one, whether or not that particular sync
          touched layouts at all).

        Known, accepted limitation: because the merge is a union rather
        than a replace, calling ``untag()`` to remove a tag that's
        declared directly in a device's ``named_tags`` (rather than added
        at runtime) only removes it until the next rebuild re-merges it
        back in. To permanently drop a device-declared tag, use
        ``untag(name, tag, persist=True)`` (a file-backed installation;
        it edits the config entry and the device's declared tags), or edit
        the CFG/layout definition itself -- plain ``untag()`` is for
        runtime-only tags, or for temporarily overriding a declared one
        between syncs.
        """
        self.seg_idx = {}
        for i, device in enumerate(self.ctrl):
            for name, sidx in device.named_seg_index.items():
                self.seg_idx[name] = {"cidx": i, "sidx": sidx}

        live_names = set(self.seg_idx)
        self.seg_tags = {
            name: tags for name, tags in self.seg_tags.items() if name in live_names
        }
        for device in self.ctrl:
            for name, tags in device.named_tags.items():
                if tags and name in live_names:
                    self.seg_tags.setdefault(name, set()).update(tags)

        self.tag_idx = {}
        for name, tags in self.seg_tags.items():
            for tag in tags:
                self.tag_idx.setdefault(tag, set()).add(name)

    @classmethod
    async def create(
        cls,
        ctr_conf: "dict | InstallationConfig",
        retries: int = 2,
        retry_delay: float = 2.0,
        boundary_store_path: Optional[Path] = None,
        synced_preset_store_path: Optional[Path] = None,
        device_state_path: Optional[Path] = None,
    ) -> "Installation":
        """Build an Installation from a config dict, e.g. ``{"h0": {"ip": ...,
        "named_segments": {"strings": [...], "split": [...]}}, "h1":
        {...}}``.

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

        ``synced_preset_store_path`` overrides where sync_save()'s
        Installation-synced-preset bookkeeping (see ``sync_save``/
        ``sync_coverage``/``clear_synced_store``) is persisted --
        defaults to ``~/.wled_control/synced_presets.json`` if not
        given.

        ``device_state_path`` overrides where device facts are kept
        (``~/.wled_control/device_state.json``; see ``device_state.py``):
        every successful ``set_layout()`` push records the layout and the
        exact structure sent, and ``create()`` seeds each controller's
        ``active_layout``/``applied_layout`` from it (source
        ``"stored"``). Report-only: nothing is pushed, and a stored layout
        the CFG no longer matches is left for ``layout_drift()`` to
        report.

        ``ctr_conf`` may also be an ``InstallationConfig`` (``load()``
        passes one). Either way the parsed config is kept as ``self.cfg``
        -- all of it, including controllers that fail to connect and
        layouts too big to register -- so ``save_cfg()``/``persist=True``
        never drop anything authored. A controller with ``"enabled":
        False`` is kept in ``cfg`` but never contacted.

        ``named_segments`` must be a ``{layout_name: [entries]}`` dict --
        one or more named layouts per controller (see
        ``print_basic_layouts()``/``set_layout()``). Nothing is applied at
        create time: each controller keeps whatever segments are already
        live on it until ``set_layout()`` is called explicitly, e.g.
        ``await (await Installation.create(CFG)).set_layout("strings").sync()``.
        The old flat-list form (applied immediately at create time via
        ``make_named_segs()``) was removed 2026-09-10 -- it honored a
        different field set than ``set_layout()`` (sent every non-None
        ``Segment`` field, including appearance, and the ``Segment``'s own
        ``n`` instead of the CFG name). A list now raises ``TypeError``
        before any controller is contacted; wrap it as ``{"<name>":
        [...]}``, or run ``print_cfg_with_rebuilt_tags(cfg)``, which prints
        a list-form CFG back out in dict form. A controller with no
        ``named_segments`` key is fine (no layouts registered). Other
        per-controller keys besides ``"ip"``/``"named_segments"``/
        ``"maxseg"`` are ignored (e.g. a leftover ``"uniform_len_segs"``).

        Every layout in the dict is registered on
        ``self.layouts[ctr_name]``, EXCEPT one whose segment count exceeds
        that controller's ``maxseg`` (live field, or this conf's
        ``"maxseg"`` override) -- that layout is dropped with a
        ``RuntimeWarning`` instead, since it could never actually be
        applied (see ``_drop_oversized_layouts()``); the CFG can still
        name it (e.g. a config shared across controllers with different
        capacities), it just won't be selectable via ``set_layout()`` on
        this particular controller.
        """
        # Parsed (and validated -- a list-form named_segments raises
        # TypeError here) before any controller is contacted.
        cfg = InstallationConfig.from_dict(ctr_conf)
        enabled = {n: c for n, c in cfg.controllers.items() if c.enabled}

        async def _create_one(ctr_name, cc):
            attempt = 0
            while True:
                try:
                    dev = await Device.create(cc.ip, device_state_store=device_state)
                    dev.maxseg_override = cc.maxseg
                    return ctr_name, dev, cc.layouts
                except (WLEDConnectionError,WLEDInvalidResponseError)  as e:
                    if attempt >= retries:
                        return ctr_name, e, None
                    attempt += 1
                    await asyncio.sleep(retry_delay)

        device_state = DeviceStateStore(device_state_path)
        results = await asyncio.gather(*(_create_one(n, c) for n, c in enabled.items()))
        ctrl = {n: v for n, v, _lc in results if isinstance(v, Device)}
        failed = {n: v for n, v, _lc in results if not isinstance(v, Device)}
        layouts_conf_by_ctrl = {
            n: lc for n, v, lc in results if isinstance(v, Device) and lc
        }
        if failed:
            warnings.warn(
                f"Installation.create(): {len(failed)}/{len(enabled)} "
                f"controller(s) unreachable after {retries + 1} attempt(s) "
                "each, continuing without them: "
                + ", ".join(
                    f"{n} ({type(e).__name__}: {e})" for n, e in failed.items()
                ),
                RuntimeWarning,
            )
        inst = cls(
            ctrl=ctrl,
            boundary_store_path=boundary_store_path,
            synced_preset_store_path=synced_preset_store_path,
            device_state=device_state,
            cfg=cfg,
        )
        inst.failed = failed
        for ctr_name, lc in layouts_conf_by_ctrl.items():
            layouts_by_name = {name: [e.as_tuple() for e in entries] for name, entries in lc.items()}
            # A layout that can't physically fit this controller's maxseg
            # is dropped here (warned, not silently), same filter
            # print_basic_layouts()/print_installation_basic_layouts()
            # apply before printing -- so a stale/hand-edited CFG that
            # still names an oversized layout doesn't register it as
            # available (and therefore selectable via set_layout()) only
            # to fail validation later when someone actually tries to
            # apply it.
            inst.layouts[ctr_name] = inst._drop_oversized_layouts(
                ctrl[ctr_name], layouts_by_name
            )
        return inst

    @classmethod
    async def load(
        cls,
        name: Optional[str] = None,
        *,
        path: Optional[Path] = None,
        directory: Optional[Path] = None,
        **create_kwargs,
    ) -> "Installation":
        """Build an Installation from its config file,
        ``~/.wled_control/installations/<name>.json`` (``path``/
        ``directory`` override where) -- ``create()`` with the file's
        contents, plus the file backing that ``persist=True``/
        ``save_cfg()`` write back to. Other keyword arguments go to
        ``create()`` (``retries``, store paths, ...).

        Nothing is pushed: like ``create()``, controllers keep whatever is
        live until ``set_layout()``. Each controller's last applied layout
        comes back from the device-facts store (``active_layout``, source
        ``"stored"``); if the file no longer matches it (layout renamed,
        entries edited), ``layout_drift()`` reports that -- report only.
        ``"enabled": false`` controllers are kept in ``cfg`` but not
        contacted. See ``config.py`` for the file format.
        """
        cfg = InstallationConfig.load(name, path=path, directory=directory)
        return await cls.create(cfg, **create_kwargs)

    def save_cfg(
        self,
        name: Optional[str] = None,
        *,
        path: Optional[Path] = None,
        directory: Optional[Path] = None,
        overwrite: bool = False,
    ) -> Path:
        """Write this installation's config (``self.cfg`` -- the CFG as
        authored, not runtime-only tags) to
        ``~/.wled_control/installations/<name>.json``, and back the
        installation with that file from now on (``persist=True``,
        ``Installation.load(name)``). Atomic; a replaced version goes to
        ``installations/.history/<name>/`` (newest 20 kept).

        ``name`` defaults to the file it's already backed by. Refuses
        (``ConfigChangedOnDisk``) if that file was edited since it was
        loaded, and (``FileExistsError``) to replace a different existing
        file unless ``overwrite=True``. For a CFG dict with controllers
        that are offline or shouldn't be contacted, use the no-network
        path instead: ``InstallationConfig.from_dict(CFG).save(name)``.
        Returns the path written."""
        return self.cfg.save(name, path=path, directory=directory, overwrite=overwrite)

    def print_cfg(self, var: str = "CFG") -> str:
        """Print (and return) ``self.cfg`` as a pasteable Python literal --
        the ``create()`` dict in the notebook's ``(name, Segment(...),
        {tags})`` style, including persisted tag edits. Needs ``Segment``
        in scope to evaluate."""
        text = self.cfg.to_python(var)
        print(text)
        return text

    def _identity_for(self, ctr_name: str) -> DeviceIdentity:
        """Build a DeviceIdentity for a configured controller -- delegates
        to Device.device_identity, the canonical construction path (see
        that property's docstring)."""
        return self._ctrl[ctr_name].device_identity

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
        currently overlay it.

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

    def _partition_bus_into_regions(
        self,
        bus: "Bus",
        bus_boundaries: dict[str, dict],
        bus_start_label: str,
        bus_end_label: str,
    ) -> list[tuple[str, int, int]]:
        """Reconstruct the named regions that partition one physical bus,
        from its recorded boundary markers plus the bus's own ground-truth
        start/len (``Device.buses``) as an always-available fallback pair
        of sentinels -- so this works even for a bus ``mark_bus_bounds()``
        was never run on.

        Algorithm: every marker whose label matches ``"<stem>_start"``/
        ``"<stem>_end"`` (a label that doesn't fit this convention -- e.g.
        a future freeform landmark, see roadmap item 5 -- is skipped with
        a warning, not silently dropped) is combined with two synthetic
        sentinel markers at the bus's own first/last local pixel, then
        sorted by local index. Walking consecutive pairs: a pair exactly 1
        index apart is a seam between two regions (no room for a region of
        its own -- e.g. one region's ``_end`` sitting right next to the
        next region's ``_start``); a pair further apart is one region,
        named from whichever side isn't the sentinel stem (falling back to
        a placeholder name if both sides are the sentinel -- i.e. no
        interior markers at all yet on this bus).

        Returns ``[(region_name, local_start, local_end), ...]`` sorted by
        ``local_start``, both ends inclusive (matching how boundaries are
        already recorded -- e.g. ``trunk_end=39`` is the trunk's own last
        pixel, not one past it).
        """
        sentinel_stem = (
            bus_start_label[: -len("_start")]
            if bus_start_label.endswith("_start")
            else bus_start_label
        )

        markers: dict[int, tuple[str, str]] = {
            0: (sentinel_stem, "start"),
            bus.len - 1: (sentinel_stem, "end"),
        }
        for label, idx in bus_boundaries.items():
            if label in (bus_start_label, bus_end_label):
                continue  # already covered by the synthetic sentinels above
            if label.endswith("_start"):
                stem, role = label[: -len("_start")], "start"
            elif label.endswith("_end"):
                stem, role = label[: -len("_end")], "end"
            else:
                warnings.warn(
                    f"generate_segment_config: boundary label {label!r} "
                    "doesn't match the '<stem>_start'/'<stem>_end' "
                    "convention -- skipped, not consumed for segment "
                    "generation.",
                    RuntimeWarning,
                )
                continue
            markers[idx["local"]] = (stem, role)

        sorted_markers = sorted(markers.items())
        regions: list[tuple[str, int, int]] = []
        for (i1, (stem1, role1)), (i2, (stem2, role2)) in zip(
            sorted_markers, sorted_markers[1:]
        ):
            if i2 - i1 <= 1:
                continue  # seam between two regions, no room for one of its own
            candidates = [s for s in (stem1, stem2) if s != sentinel_stem]
            uniq = list(dict.fromkeys(candidates))
            if not uniq:
                name = "unnamed"
            elif len(uniq) == 1:
                name = uniq[0]
            else:
                name = f"{uniq[0]}_to_{uniq[1]}"
                warnings.warn(
                    f"generate_segment_config: ambiguous region between "
                    f"{stem1}_{role1}@{i1} and {stem2}_{role2}@{i2} -- "
                    f"neither side is the bus sentinel and they don't "
                    f"share a stem, named {name!r}. Consider re-marking "
                    "with a shared stem.",
                    RuntimeWarning,
                )
            regions.append((name, i1, i2))
        return regions

    async def _generate_segment_records(
        self,
        ctr_name: str,
        bus_start_label: str = "bus_start",
        bus_end_label: str = "bus_end",
    ) -> list[tuple[str, int, int, int]]:
        """Roadmap item 4 ("setup wizard") core: reconstruct one
        controller's named regions from previously-recorded boundaries
        (``mark_boundary()``/``mark_uniform_boundary()``/
        ``mark_bus_bounds()``) as structured ``(name, seg_id, global_start,
        global_stop)`` tuples, in id order. This is the single source of
        truth ``_generate_segment_config()`` (formats these into pasteable
        source lines) and ``_generate_basic_layout_records()``'s
        ``"boundary"`` pattern both build on.

        Reconstructs each physical bus's named regions via a fencepost
        walk over its ``"<stem>_start"``/``"<stem>_end"`` markers (see
        ``_partition_bus_into_regions()`` for the algorithm) -- a bus with
        no interior markers yet still gets one placeholder segment
        spanning its whole range (named ``"<ctr>_s<i>_unnamed"``), so
        every physical string shows up ready to rename/subdivide, rather
        than being silently skipped.

        Segment names are built as ``"<ctr_name>_s<i>_<region>"``,
        where ``<i>`` is NOT the physical GPIO pin -- it's that bus's
        position when every bus on the controller is sorted by ascending
        global ``start``, i.e. the order the strings were actually
        configured in WLED. Pin number is real hardware identity (what
        ``BoundaryIndexStore`` keys boundaries on) but isn't a stable or
        meaningful ordering for a human-facing name -- string index is.
        Every generated name is globally unique (controller + string
        index + region), while still sharing the plain region word as a
        substring, so e.g. ``installation.seg(seg_kwd="trunk", ...)`` keeps
        working as a cross-controller selector once this config is in
        place.

        Never applies anything to a live device itself.

        Deliberately produces a single non-overlaying partition per bus
        -- generating multiple overlaying named layouts from the same
        boundary data is a noted future extension (see roadmap item 9),
        not built here.
        """
        device = self._ctrl[ctr_name]
        if device.buses is None:
            await device.fetch_buses()
        identity = self._identity_for(ctr_name)
        all_boundaries = self.boundaries.get_all_buses(identity)

        sorted_buses = sorted(device.buses, key=lambda b: b.start)
        records: list[tuple[str, int, int, int]] = []
        seg_id = 0
        for string_idx, bus in enumerate(sorted_buses):
            bus_key = BusIdentity.from_bus(bus).key
            bus_boundaries = all_boundaries.get(bus_key, {})
            regions = self._partition_bus_into_regions(
                bus, bus_boundaries, bus_start_label, bus_end_label
            )
            for region_name, local_start, local_end in regions:
                seg_name = f"{ctr_name}_s{string_idx}_{region_name}"
                global_start = bus.start + local_start
                global_stop = bus.start + local_end + 1
                records.append((seg_name, seg_id, global_start, global_stop))
                seg_id += 1
        return records

    # Matches a name stem that's a run of letters followed by a run of
    # digits (e.g. "t0", "s2", "h1") -- the shape every controller/string
    # index stem in this codebase's naming convention takes.
    _STEM_INDEX_RE = re.compile(r"^[a-zA-Z]+(\d+)$")

    @staticmethod
    def _stem_tags(name: str) -> set[str]:
        """Derive auto-tags from a segment name's underscore-separated
        stems (roadmap item 5, expanded).

        Every non-empty stem becomes its own tag verbatim, e.g.
        ``"t0_s2_upper_branch"`` -> ``{"t0", "s2", "upper", "branch"}`` --
        so a segment can be targeted by controller, string index, or any
        word in its name without a hand-maintained tag for each.

        Additionally, any stem shaped like ``<letters><digits>`` (e.g.
        ``"t0"``, ``"s2"``, ``"h1"``) contributes a parity tag --
        ``"even"`` or ``"odd"`` -- based on its trailing digit run, so
        "every even string" or "every odd controller" is a plain
        ``seg_tags`` query rather than something hand-tagged per segment.
        If a name's stems disagree on parity (e.g. an odd controller, even
        string), both parity tags end up in the set -- there's no single
        correct parity for the whole name, so both stay available for a
        more specific query (``tag_mode="all"`` against a stem tag plus a
        parity tag) to disambiguate.

        Pure function of the name -- no device/segment state needed, so
        it's equally usable while generating a fresh layout and while
        rebuilding tags on an already-hand-edited CFG (see
        ``print_cfg_with_rebuilt_tags()``).
        """
        tags: set[str] = set()
        for stem in name.split("_"):
            if not stem:
                continue
            tags.add(stem)
            m = Installation._STEM_INDEX_RE.match(stem)
            if m:
                tags.add("even" if int(m.group(1)) % 2 == 0 else "odd")
        return tags

    @staticmethod
    def _format_segment_record(
        name: str,
        seg_id: int,
        start: int,
        stop: int,
        bm: Optional[int] = 0,
        tags: Optional[set[str]] = None,
        rev: Optional[bool] = False,
        mi: Optional[bool] = False,
        extra: Optional[dict] = None,
    ) -> str:
        """One segment record as a pasteable ``("name", Segment(id=..,
        start=.., stop=.., rev=False, mi=False, bm=0), {tags})`` source
        line -- used by ``_generate_segment_records()``'s 4-tuples (``bm``
        defaults to ``0``, no explicit ``tags``) and ``_generate_basic_
        layout_records()``'s 6-tuples (``bm`` always passed explicitly --
        ``0`` for a primary entry, the caller's ``overlay_bm`` for an
        overlay entry; ``tags`` carries each pattern's context tag, e.g.
        every overlay segment's ``"overlay"`` tag).

        ``bm`` defaulting to ``0`` (rather than being omitted) matters:
        WLED only updates the fields present in an outgoing diff, so a
        segment id that previously carried a non-default blend mode from
        a different, overlay-using layout would otherwise silently keep
        it after switching to a layout whose generated config never
        mentions ``bm`` at all -- confirmed against real hardware
        (2026-08-23). Pass ``bm=None`` explicitly to opt back out and omit
        the field entirely, if some future caller genuinely needs to.

        **Auto-tagging (roadmap item 5, expanded):** every rendered line
        always includes the name's stem/parity tags from ``_stem_tags()``
        unioned with whatever explicit ``tags`` the caller passed -- so a
        pattern-level context tag like ``"overlay"`` is never lost, and
        every printed segment now carries a full, name-derived tag set
        with no separate opt-in required. Since a name always has at
        least one stem, the printed line is now always the 3-tuple form
        (the old bare-2-tuple output only happened when ``tags`` was
        empty/omitted, which no name can produce anymore) -- pasted into
        a CFG, ``Device._normalize_named_entry()`` accepts it exactly the
        same either way.

        ``rev``/``mi`` default to ``False`` (what every generator emits);
        ``extra`` is any other ``Segment`` fields to render verbatim, in
        order, between ``mi`` and ``bm`` -- used by
        ``print_cfg_with_rebuilt_tags()`` so re-printing a hand-edited
        entry never drops a field it carried (``grp``, ``of``, a stray
        ``fx``, ...). A ``None`` ``rev``/``mi`` renders as ``False``, the
        value ``stage_layout()`` sends for an unset one.
        """
        bm_part = f", bm={bm}" if bm is not None else ""
        extra_part = "".join(f", {k}={v!r}" for k, v in (extra or {}).items())
        seg_expr = (
            f"Segment(id={seg_id}, start={start}, stop={stop}, "
            f"rev={bool(rev)}, mi={bool(mi)}{extra_part}{bm_part})"
        )
        all_tags = Installation._stem_tags(name) | (tags or set())
        tags_repr = "{" + ", ".join(repr(t) for t in sorted(all_tags)) + "}"
        return f'("{name}", {seg_expr}, {tags_repr})'

    async def _generate_segment_config(
        self,
        ctr_name: str,
        bus_start_label: str = "bus_start",
        bus_end_label: str = "bus_end",
    ) -> list[str]:
        """One controller's generated regions (see
        ``_generate_segment_records()``) formatted as pasteable
        ``("name", Segment(id=.., start=.., stop=.., rev=False,
        mi=False))`` source lines. Private -- the reusable core both
        ``print_segment_config()`` (one controller) and
        ``_generate_installation_config()`` (every controller) build on;
        neither wraps it in a ``named_segments =`` assignment or a ``CFG``
        dict, that's the callers' job."""
        records = await self._generate_segment_records(ctr_name, bus_start_label, bus_end_label)
        return [self._format_segment_record(*record) for record in records]

    async def print_segment_config(
        self,
        ctr_name: str,
        bus_start_label: str = "bus_start",
        bus_end_label: str = "bus_end",
        layout_name: str = "boundary",
    ) -> str:
        """Print one controller's generated boundaries as a pasteable
        ``named_segments = {layout_name: [...]}`` block -- a single layout,
        in the dict form ``create()`` requires (see
        ``_generate_segment_records()`` for the reconstruction algorithm
        and naming scheme). ``layout_name`` defaults to ``"boundary"``,
        the same name ``print_basic_layouts()`` gives this exact geometry.
        Also returns the printed text, so a notebook cell can eyeball it
        while a caller that wants it programmatically (a test, writing it
        to a file) doesn't have to re-derive it from stdout."""
        lines = await self._generate_segment_config(ctr_name, bus_start_label, bus_end_label)
        if lines:
            seg_body = ",\n        ".join(lines)
            body = f'    "{layout_name}": [\n        {seg_body},\n    ],'
        else:
            body = f'    "{layout_name}": [],'
        text = "named_segments = {\n" + body + "\n}"
        print(text)
        return text

    async def _generate_installation_config(
        self,
        bus_start_label: str = "bus_start",
        bus_end_label: str = "bus_end",
    ) -> dict[str, list[str]]:
        """``{ctr_name: [line, ...]}`` -- ``_generate_segment_config()``'s
        output for every controller in this Installation, keyed by name.
        Private; ``print_installation_config()`` is the public entry point
        that formats this into a pasteable ``CFG`` dict."""
        return {
            name: await self._generate_segment_config(name, bus_start_label, bus_end_label)
            for name in self._ctrl
        }

    async def print_installation_config(
        self,
        bus_start_label: str = "bus_start",
        bus_end_label: str = "bus_end",
        layout_name: str = "boundary",
    ) -> str:
        """Print the full ``CFG`` dict needed to initialize this entire
        Installation from recorded boundary data -- one block per
        controller, each with ``"ip"`` and a single-layout
        ``"named_segments": {layout_name: [...]}`` dict, ready to paste in
        place of a hand-written HOUSE/TREE config and apply with
        ``set_layout(layout_name)``. ``layout_name`` defaults to
        ``"boundary"`` (see ``print_segment_config()``). Also returns the
        printed text (see ``print_segment_config()`` for why).
        """
        lines = ["CFG = {"]
        for name in self._ctrl:
            device = self._ctrl[name]
            seg_lines = await self._generate_segment_config(name, bus_start_label, bus_end_label)
            lines.append(f'    "{name}": {{')
            lines.append(f'        "ip": "{device.ip}",')
            lines.append('        "named_segments": {')
            if seg_lines:
                seg_body = ",\n                ".join(seg_lines)
                lines.append(f'            "{layout_name}": [')
                lines.append(f"                {seg_body},")
                lines.append("            ],")
            else:
                lines.append(f'            "{layout_name}": [],')
            lines.append("        },")
            lines.append("    },")
        lines.append("}")
        text = "\n".join(lines)
        print(text)
        return text

    # Segment fields print_cfg_with_rebuilt_tags() renders positionally
    # (via _format_segment_record()'s own arguments); every other non-None
    # field on an entry goes through its ``extra`` argument.
    _RECORD_POSITIONAL_FIELDS = ("id", "start", "stop", "rev", "mi", "bm")

    @staticmethod
    def print_cfg_with_rebuilt_tags(cfg: dict, list_layout_name: str = "default") -> str:
        """Take an already-built ``CFG`` dict -- typically hand-maintained,
        or the Python-evaluated result of a prior ``print_installation_
        config()``/``print_basic_layouts()`` run -- and print a fresh,
        pasteable version with every segment's tags rebuilt through the
        current auto-tagging rules (``_stem_tags()``, applied inside
        ``_format_segment_record()``). No live device, connection, or
        network I/O involved, and no geometry is re-derived -- this only
        re-renders the tags. Every other field an entry carries (``rev``,
        ``mi``, ``grp``, ``of``, ``bm``, even an appearance field
        ``set_layout()`` would warn about) is printed back as it was.

        Existing tags are never dropped, only supplemented:
        ``_format_segment_record()`` unions whatever tags an entry
        already carries with the name's freshly computed stem/parity
        tags. So a tag that isn't derivable from the name alone (e.g.
        ``"primary"``/``"overlay"``, which come from which pattern
        generated the segment, not the name itself) survives a rebuild
        pass untouched, while newly added/changed auto-tagging logic gets
        picked up retroactively on every segment, including ones written
        or pasted long before that logic existed. Bare ``(name, Segment)``
        2-tuples are accepted too (nothing to preserve, tags computed
        fresh from the name).

        Output is always the ``{layout_name: [entries]}`` dict form
        ``create()`` requires. A controller whose ``named_segments`` is
        still the removed flat-list form is converted: its entries are
        printed as a single layout named ``list_layout_name`` -- which
        makes this the migration path for an old list-form CFG. Every
        other per-controller key (``"ip"``, ``"maxseg"``, ...) is passed
        through unchanged.
        """

        def rebuilt_lines(entries: list) -> list[str]:
            rendered = []
            for entry in entries:
                name, seg, tags = _normalize_named_entry(entry)
                extra = {
                    k: v
                    for k, v in seg.todict().items()
                    if k not in Installation._RECORD_POSITIONAL_FIELDS
                }
                rendered.append(
                    Installation._format_segment_record(
                        name, seg.id, seg.start, seg.stop, bm=seg.bm, tags=tags,
                        rev=seg.rev, mi=seg.mi, extra=extra,
                    )
                )
            return rendered

        lines = ["CFG = {"]
        for ctrl_name, ctrl_cfg in cfg.items():
            lines.append(f'    "{ctrl_name}": {{')
            for key, value in ctrl_cfg.items():
                if key != "named_segments":
                    if isinstance(value, str):
                        lines.append(f'        "{key}": "{value}",')
                    else:
                        lines.append(f'        "{key}": {value!r},')
                    continue
                layouts = value if isinstance(value, dict) else {list_layout_name: value}
                lines.append('        "named_segments": {')
                for layout_name, entries in layouts.items():
                    seg_lines = rebuilt_lines(entries)
                    if seg_lines:
                        seg_body = ",\n                ".join(seg_lines)
                        lines.append(f'            "{layout_name}": [')
                        lines.append(f"                {seg_body},")
                        lines.append("            ],")
                    else:
                        lines.append(f'            "{layout_name}": [],')
                lines.append("        },")
            lines.append("    },")
        lines.append("}")
        text = "\n".join(lines)
        print(text)
        return text

    async def _generate_basic_layout_records(
        self,
        ctr_name: str,
        overlay_bm: int,
        bus_start_label: str = "bus_start",
        bus_end_label: str = "bus_end",
    ) -> dict[str, list[tuple[str, int, int, int, Optional[int], set[str]]]]:
        """The five basic layout patterns for one controller, mechanically
        derived from bus geometry + recorded boundaries -- no interactive
        composition step, covers the common cases directly (roadmap item 9,
        redesigned 2026-08-21 after the first pass -- an interactive
        ``LayoutBuilder`` -- turned out to overcomplicate the common case;
        see the layouts journal fragment). Each value is
        ``[(name, seg_id, start, stop, bm, tags), ...]`` in id order --
        this is an internal, print-only intermediate shape consumed by
        ``_format_segment_record()``/``print_basic_layouts()``, NOT the
        ``(name, Segment)``/``(name, Segment, tags)`` shape
        ``self.layouts[ctr_name][layout_name]``/``set_layout()`` expect;
        those only ever get built from the pasted, hand-reviewed CFG this
        generator's printed text produces (see ``print_basic_layouts()``).
        ``tags`` is ``{"primary"}`` for every plain/non-overlay segment,
        and ``{"overlay"}`` for every overlay segment this generator
        creates (roadmap item 5) -- every primary entry also explicitly
        carries ``bm=0``, for the same reason ``_format_segment_record()``
        now defaults ``bm`` to ``0`` rather than omitting it (see that
        method's docstring): a layout switch whose generated config never
        mentions ``bm`` at all must not silently inherit whatever blend
        mode a previous, overlay-using layout left on that segment id --
        confirmed against real hardware (2026-08-23) that WLED does
        exactly that when ``bm`` is left off a diff.

        - ``"string"``: one segment per bus, always its full
          ``bus_start``->``bus_end`` range, regardless of any interior
          boundaries -- ignores fragmentation entirely.
        - ``"boundary"``: exactly ``_generate_segment_records()``'s
          existing output (fragmented via recorded interior boundaries, or
          one placeholder per bus if none are marked yet) -- reused
          directly, not reimplemented, so it can't drift from the
          single-layout wizard.
        - ``"string_overlay"``: two whole-bus segments per bus -- a primary
          plus an identical-range overlay (``overlay_bm``), for one global
          effect per string plus a second global overlay on top.
        - ``"boundary_string_overlay"``: ``"boundary"``'s fragmented
          primaries plus one whole-bus overlay per string, layered on top
          of all of that string's fragments at once.
        - ``"boundary_overlay"``: every ``"boundary"`` fragment gets its
          own identical-range overlay, named ``"<fragment>_overlay"``.
          **Deliberately accepted, not engineered around (2026-08-21):**
          this means a bare ``seg_kwd="trunk"`` query also matches
          ``"..._trunk_overlay"``, since matching is plain substring and no
          naming scheme can share a word with the base region without that
          collision. **Now that roadmap item 5 (tagging) exists:** every
          overlay segment generated here (in this pattern, and in
          ``string_overlay``/``boundary_string_overlay`` below) also
          carries an ``"overlay"`` tag in its returned record's 6th
          element, so ``seg_kwd="trunk", seg_tags=["overlay"]`` can
          disambiguate precisely once the generated config is pasted in
          and applied.

        Segment ids restart at 0 within each pattern independently (the
        five layouts are alternatives, never simultaneously active, so
        there's no cross-layout id relationship to preserve). Within one
        bus, ascending id is WLED's compositing order (bottom to top) --
        each overlay is always assigned the id immediately after what it
        overlays, so it draws on top of exactly that.

        Segment counts add up fast: an 8-bus controller fully fragmented
        into 3 regions each is 24 segments for ``"boundary"`` but 48 for
        ``"boundary_overlay"`` -- ``set_layout()``'s ``maxseg`` check will
        catch (not silently truncate) a pattern that doesn't fit a given
        controller.
        """
        device = self._ctrl[ctr_name]
        if device.buses is None:
            await device.fetch_buses()
        identity = self._identity_for(ctr_name)
        all_boundaries = self.boundaries.get_all_buses(identity)
        sorted_buses = sorted(device.buses, key=lambda b: b.start)

        # "boundary" reuses the existing, tested reconstruction directly --
        # single source of truth for the fencepost-walk fragmentation.
        boundary_records = await self._generate_segment_records(
            ctr_name, bus_start_label, bus_end_label
        )
        boundary_layout = [
            (name, sid, start, stop, 0, {"primary"})
            for name, sid, start, stop in boundary_records
        ]

        string_layout: list[tuple[str, int, int, int, Optional[int], set[str]]] = []
        string_overlay_layout: list[tuple[str, int, int, int, Optional[int], set[str]]] = []
        boundary_string_overlay_layout: list[
            tuple[str, int, int, int, Optional[int], set[str]]
        ] = []
        boundary_overlay_layout: list[tuple[str, int, int, int, Optional[int], set[str]]] = []
        bso_id = 0
        bo_id = 0

        for string_idx, bus in enumerate(sorted_buses):
            bus_key = BusIdentity.from_bus(bus).key
            bus_boundaries = all_boundaries.get(bus_key, {})
            regions = self._partition_bus_into_regions(
                bus, bus_boundaries, bus_start_label, bus_end_label
            )

            string_name = f"{ctr_name}_s{string_idx}_string"
            overlay_name = f"{ctr_name}_s{string_idx}_overlay"

            string_layout.append(
                (string_name, string_idx, bus.start, bus.stop, 0, {"primary"})
            )

            string_overlay_layout.append(
                (string_name, 2 * string_idx, bus.start, bus.stop, 0, {"primary"})
            )
            string_overlay_layout.append(
                (overlay_name, 2 * string_idx + 1, bus.start, bus.stop, overlay_bm, {"overlay"})
            )

            for region_name, local_start, local_end in regions:
                frag_name = f"{ctr_name}_s{string_idx}_{region_name}"
                global_start = bus.start + local_start
                global_stop = bus.start + local_end + 1

                boundary_string_overlay_layout.append(
                    (frag_name, bso_id, global_start, global_stop, 0, {"primary"})
                )
                bso_id += 1

                boundary_overlay_layout.append(
                    (frag_name, bo_id, global_start, global_stop, 0, {"primary"})
                )
                bo_id += 1
                boundary_overlay_layout.append(
                    (
                        f"{frag_name}_overlay",
                        bo_id,
                        global_start,
                        global_stop,
                        overlay_bm,
                        {"overlay"},
                    )
                )
                bo_id += 1

            boundary_string_overlay_layout.append(
                (overlay_name, bso_id, bus.start, bus.stop, overlay_bm, {"overlay"})
            )
            bso_id += 1

        return {
            "string": string_layout,
            "boundary": boundary_layout,
            "string_overlay": string_overlay_layout,
            "boundary_string_overlay": boundary_string_overlay_layout,
            "boundary_overlay": boundary_overlay_layout,
        }

    def _format_basic_layouts_config(
        self, records_by_layout: dict[str, list[tuple[str, int, int, int, Optional[int]]]]
    ) -> dict[str, list[str]]:
        """``_generate_basic_layout_records()``'s output, formatted into
        pasteable source lines per layout via ``_format_segment_record()``."""
        return {
            layout_name: [self._format_segment_record(*record) for record in records]
            for layout_name, records in records_by_layout.items()
        }

    async def print_basic_layouts(
        self,
        ctr_name: str,
        *,
        overlay_bm: int,
        bus_start_label: str = "bus_start",
        bus_end_label: str = "bus_end",
    ) -> str:
        """Print one controller's mechanically-generated basic layouts
        (see ``_generate_basic_layout_records()`` for what each of the
        five possible patterns means) as a pasteable ``named_segments =
        {...}`` dict, keyed by layout name -- drop it straight into the
        CFG dict's ``"named_segments"`` key (or merge its entries into an
        existing one). Also returns the printed text (see ``print_segment_config()`` for why).

        ``overlay_bm`` (WLED's per-segment blend mode) is required, not
        defaulted -- three of the five patterns need one, and guessing a
        number whose visual effect isn't confirmed on real hardware felt
        worse than making you pick.

        Any pattern whose segment count exceeds this controller's
        ``maxseg`` is dropped before printing (warned, not silent --
        see ``_drop_oversized_layouts()``) -- there's no point emitting a
        layout that could never actually be applied. A densely-fragmented
        controller (e.g. 8 strings x 3 boundary regions each) commonly
        loses ``boundary_overlay`` this way (48 segments > a typical
        ESP32's 32-segment cap) while the other four patterns still fit.
        If ``maxseg`` isn't knowable yet for this controller at all,
        nothing is dropped -- see ``_drop_oversized_layouts()``.
        """
        records_by_layout = await self._generate_basic_layout_records(
            ctr_name, overlay_bm, bus_start_label, bus_end_label
        )
        records_by_layout = self._drop_oversized_layouts(
            self._ctrl[ctr_name], records_by_layout
        )
        lines_by_layout = self._format_basic_layouts_config(records_by_layout)
        body_parts = []
        for layout_name, lines in lines_by_layout.items():
            if lines:
                seg_body = ",\n        ".join(lines)
                body_parts.append(f'    "{layout_name}": [\n        {seg_body},\n    ],')
            else:
                body_parts.append(f'    "{layout_name}": [],')
        text = (
            "named_segments = {}" if not body_parts
            else "named_segments = {\n" + "\n".join(body_parts) + "\n}"
        )
        print(text)
        return text

    async def print_installation_basic_layouts(
        self,
        *,
        overlay_bm: int,
        bus_start_label: str = "bus_start",
        bus_end_label: str = "bus_end",
    ) -> str:
        """Print the full ``CFG`` dict of every controller's basic
        layouts -- see ``print_basic_layouts()`` for what each of the
        five possible patterns means, why ``overlay_bm`` is required, and
        why a controller-specific oversized pattern (e.g. ``boundary_
        overlay`` on a densely-fragmented installation) may not appear
        for every controller, or at all -- the maxseg filter is applied
        independently per controller, same as ``print_basic_layouts()``.
        As with every CFG, none of these layouts are applied when this
        ``CFG`` is used to create an ``Installation`` -- call
        ``set_layout(name)`` explicitly to pick one live. Also returns the
        printed text.
        """
        lines = ["CFG = {"]
        for name in self._ctrl:
            device = self._ctrl[name]
            records_by_layout = await self._generate_basic_layout_records(
                name, overlay_bm, bus_start_label, bus_end_label
            )
            records_by_layout = self._drop_oversized_layouts(device, records_by_layout)
            lines_by_layout = self._format_basic_layouts_config(records_by_layout)
            lines.append(f'    "{name}": {{')
            lines.append(f'        "ip": "{device.ip}",')
            lines.append('        "named_segments": {')
            for layout_name, seg_lines in lines_by_layout.items():
                if seg_lines:
                    seg_body = ",\n                ".join(seg_lines)
                    lines.append(f'            "{layout_name}": [')
                    lines.append(f"                {seg_body},")
                    lines.append("            ],")
                else:
                    lines.append(f'            "{layout_name}": [],')
            lines.append("        },")
            lines.append("    },")
        lines.append("}")
        text = "\n".join(lines)
        print(text)
        return text

    def _maxseg_for(self, device: Device) -> int:
        """Resolve a controller's segment-count cap for ``set_layout()``'s
        validation, three tiers: the live firmware field (``device.maxseg``,
        i.e. ``info.leds.maxseg``) if the connected firmware exposes it;
        else an explicit override supplied via the CFG dict's ``"maxseg"``
        key (``device.maxseg_override``); else raise. An unknown cap is a
        known-unknown ``set_layout()`` shouldn't silently skip validating
        against -- see ``Device.maxseg`` for why this isn't always
        available from ``/json`` directly.
        """
        if device.maxseg is not None:
            return device.maxseg
        if device.maxseg_override is not None:
            return device.maxseg_override
        raise ValueError(
            f"{device!r}: maxseg isn't available from this controller's "
            "firmware (info.leds.maxseg missing) and no override was "
            "configured -- set \"maxseg\" in this controller's CFG entry "
            "so set_layout() can validate against a known cap instead "
            "of skipping the check."
        )

    def _drop_oversized_layouts(
        self, device: Device, layouts_by_name: dict[str, list]
    ) -> dict[str, list]:
        """Drop every named layout in ``layouts_by_name`` whose segment
        count exceeds ``device``'s ``maxseg`` -- a layout that can't
        physically fit on the controller isn't useful to generate, print,
        register, or apply, so this is the single filter both
        ``print_basic_layouts()``/``print_installation_basic_layouts()``
        (before printing a CFG) and ``create()`` (before registering a
        supplied CFG's layouts) run their layouts through.

        Warns once per dropped layout (``RuntimeWarning``, naming the
        layout and the counts involved) rather than silently omitting it
        -- a layout quietly missing from generated/registered output would
        be a confusing thing to debug later.

        Doesn't care what shape each layout's entries are (``(name,
        seg_id, start, stop, bm)`` tuples from ``_generate_basic_layout_
        records()``, or ``(name, Segment)`` pairs from a CFG's
        ``named_segments`` dict) -- only ``len()`` matters here.

        If ``device``'s maxseg isn't knowable at all yet (neither the
        live firmware field nor an override -- see ``_maxseg_for()``),
        filtering is skipped entirely and every layout is kept unchanged,
        since there's nothing to validate against. This is intentionally
        not an error: ``print_basic_layouts()`` may be called before a
        CFG's ``"maxseg"`` override exists yet (that's often what it's
        being used to help write), and ``create()`` performs this same
        check again once a CFG's own override (or the live field) is
        available, so an oversized layout doesn't slip through
        permanently just because it couldn't be validated at print time.
        """
        try:
            maxseg = self._maxseg_for(device)
        except ValueError:
            return layouts_by_name
        kept = {}
        for name, entries in layouts_by_name.items():
            if len(entries) > maxseg:
                warnings.warn(
                    f"{device!r}: layout {name!r} needs {len(entries)} "
                    f"segments, exceeding this controller's maxseg of "
                    f"{maxseg} -- dropped.",
                    RuntimeWarning,
                )
                continue
            kept[name] = entries
        return kept

    def set_layout(
        self,
        layout_name: str,
        ctrl_name: Optional[str] = None,
        inherit_appearance: bool = True,
    ) -> "Installation":
        """Stage a named layout as the pending segment geometry -- either
        declared in the CFG dict's ``"named_segments"`` (as a
        ``{layout_name: [segments]}`` dict) at ``create()`` time, or one
        of ``print_basic_layouts()``'s generated patterns pasted into that
        same key.

        ``ctrl_name=None`` (the default) applies ``layout_name`` on every
        controller that has it registered, skipping any that don't --
        unchanged from before ``ctrl_name`` existed. Pass an explicit
        controller name to stage a layout switch on only that one
        controller, leaving every other controller's current staged/live
        geometry untouched -- needed for an asymmetric Installation, where
        the same layout name isn't guaranteed to exist (or be wanted) on
        every controller at once (e.g. one controller's ``boundary_
        overlay`` pattern fits its ``maxseg`` while another's doesn't --
        see ``_drop_oversized_layouts()``). Chain multiple calls, one per
        controller, before a single trailing ``sync()``:

            await installation.set_layout("layout_a", "device_1") \\
                .set_layout("layout_b", "device_2") \\
                .sync()

        A plain synchronous call -- like ``.seg()``/``.state()``/
        ``.bri()`` -- that only mutates local, in-memory state; no
        network I/O happens here. The actual push happens once, at the
        next ``await ...sync()``, merged with whatever else got chained
        on top (appearance changes, ``ps``, ...) into ONE command per
        controller:

            await installation.set_layout("string").state(ps=21).sync()

            await installation.set_layout("boundary_string_overlay") \\
                .seg(seg_kwd="overlay", fx=<glitter_id>) \\
                .seg(seg_kwd="trunk", fx=<rainbow_id>) \\
                .sync()

        This works without ever reading live state first because full
        ownership of the segment array doesn't actually require knowing
        what's currently live: at push time, ``Device.update()`` always
        sends an explicit delete (``stop=0``) for every id from the
        layout's own segment count up to the controller's ``maxseg``.
        Deleting an id that doesn't actually exist is a documented no-op
        in WLED's firmware (confirmed 2026-08-21 by reading
        ``json.cpp`` directly, not assumed), and the array compaction
        that could otherwise renumber ids only runs after a request's
        entire ``"seg"`` array has been processed, never mid-request --
        so this is safe regardless of what was actually live beforehand.
        See the 2026-08-21 (round 2) journal entry for the full research
        this replaced the original live-diff design with.

        Because of that, this always sends the target layout's full
        geometry rather than diffing against a live read -- unlike the
        original live-diff design, re-applying an unchanged layout now
        always resends its geometry rather than being a no-op. A
        deliberate trade for the single-round-trip chaining this enables.
        Every staged segment also always sends its structural fields
        (``rev``/``mi``/``grp``/``spc``/``of``/``bm``) -- the layout's own
        value, else WLED's firmware default -- so a grouping, spacing,
        offset or blend mode left on a reused id by a previous preset or
        look doesn't leak into the new layout. Layout entries are
        structure only: any appearance field set on one (``fx``, ``col``,
        ...) is not applied, and a ``RuntimeWarning`` says so (see
        ``Device.stage_layout()``). Chain anything that should survive a
        layout switch (e.g. randomized offsets) after ``set_layout()``.
        Appearance fields (fx/col/bri/...) are still never touched for any
        segment id that already existed live before this call -- WLED
        keeps whatever was already running on that id over its new range,
        which is why shrinking a layout always "just worked" (the
        surviving id's effect expands to fill the larger range). For a
        segment id that's brand new (segment count increasing -- a
        fragmenting layout switch), there's no live baseline for WLED to
        carry forward, so by default (``inherit_appearance=True``) each
        new id's fx/pal/col/sx/ix/c1/c2/c3 are proactively seeded from
        whichever old, still-live segment's range it falls inside -- see
        ``Device.stage_layout()``'s docstring for the full mechanics and
        the fallback-overlap rule. This only affects a "naked"
        ``set_layout()`` call: any ``.seg()``/``.state()``/... chained
        after it mutates the same staged segments and overwrites these
        seeded values before the eventual push, so
        ``set_layout("boundary").seg(seg_kwd="trunk", fx=7).sync()``
        still applies ``fx=7`` to ``trunk``, same as always. Pass
        ``inherit_appearance=False`` to skip seeding and leave new ids on
        WLED's own built-in default instead.

        Each staged controller records ``layout_name`` as its
        ``Device.active_layout`` (rolled back with the rest on a failed
        push) -- what ``layout_drift()`` compares its live segments
        against. (``self.curr_layout`` is still set too, installation-wide,
        for ``sync_save(prepend_layout=...)``.)

        ``named_seg_index``/``self.seg_idx`` are updated to the new
        layout's names immediately, before this returns -- not deferred
        to ``sync()`` -- so a ``seg_kwd`` call chained right after
        resolves against the NEW layout, even before anything is pushed.
        Put each controller's ``set_layout()`` call before any
        appearance calls meant for its new layout: any segment-appearance
        field already queued (unsynced) against the OLD layout's ids on
        that controller is discarded when staging replaces them.

        Validates the layout's segment count against the target
        controller's maxseg (``_maxseg_for()``) before staging anything,
        and raises rather than truncating or letting WLED reject part of
        the command. Also raises if ``ctrl_name`` doesn't name a
        controller in this Installation (``KeyError``), or if it names a
        real controller that doesn't have ``layout_name`` registered
        (``ValueError`` -- unlike the default's silent skip, ``ctrl_name``
        asked for THIS controller specifically, so silently doing nothing
        would hide a typo or a config that never registered that layout
        on that controller).

        If the eventual ``sync()`` push fails partway for a controller,
        that controller's local state -- segments, ``named_seg_index``,
        ``n_seg``, and (once ``sync()`` finishes) ``self.seg_idx`` -- rolls
        back to exactly what it was before this call, so a failed switch
        never leaves the local model claiming a layout that was never
        actually applied. Each controller rolls back independently; a
        failure on one doesn't affect others that already succeeded --
        including when they were staged via separate ``set_layout()``
        calls with different ``ctrl_name``s in the same chain, e.g. the
        two-controller example above: if ``device_2``'s push fails,
        ``device_1``'s already-succeeded layout switch is unaffected, and
        only ``device_2`` rolls back. See ``sync()``'s docstring for how
        it waits for every controller's push to actually finish (success
        or failure) before rebuilding ``self.seg_idx``, so a
        still-in-flight controller's failure can't be missed.
        """
        if ctrl_name is not None:
            if ctrl_name not in self._ctrl:
                raise KeyError(
                    f"{ctrl_name!r} is not a controller in this "
                    f"Installation (have: {list(self._ctrl)})."
                )
            targets = [ctrl_name]
        else:
            targets = list(self.layouts)

        for name in targets:
            segments = self.layouts.get(name, {}).get(layout_name)
            if segments is None:
                if ctrl_name is not None:
                    raise ValueError(
                        f"{ctrl_name!r} has no layout named "
                        f"{layout_name!r} registered (available: "
                        f"{list(self.layouts.get(ctrl_name, {}))})."
                    )
                continue
            device = self._ctrl[name]
            maxseg = self._maxseg_for(device)
            if len(segments) > maxseg:
                raise ValueError(
                    f"{device!r}: layout {layout_name!r} needs "
                    f"{len(segments)} segments, but this controller's "
                    f"maxseg is {maxseg}."
                )
            device.stage_layout(
                segments, maxseg, inherit_appearance=inherit_appearance, layout_name=layout_name
            )
        self._rebuild_seg_idx()
        self.curr_layout = layout_name
        return self

    async def layout_drift(
        self, ctrl_name: Optional[str] = None, layout_name: Optional[str] = None
    ) -> dict[str, LayoutDriftReport]:
        """Does each controller's live segment array still match its
        layout? Read-only: one ``GET /json`` per controller (concurrently,
        via ``Device.fetch_live()``), nothing pushed, and the local model
        -- including a staged-but-unsynced ``set_layout()`` -- untouched.
        Returns ``{ctrl_name: LayoutDriftReport}``; ``print_layout_drift()``
        prints them.

        Which layout each controller is compared against:
        ``layout_name`` if given (``"explicit"``), else the layout last
        applied to it (``Device.applied_layout``) -- this session
        (``"active"``) or recorded in ``device_state.json`` by any earlier
        session (``"stored"``) -- else every registered layout is diffed
        and the one whose geometry matches with the fewest other
        differences is picked (``"inferred"``; ``"unmatched"`` if none
        matches, with the ranked candidates).

        Two separate questions (roadmap item 14 section B), answered when
        the chosen layout is the applied one:

        - **device drift** -- live vs *what was applied* (the exact
          structure pushed, from ``applied_layout``). ``report.segments``/
          ``missing``/``extra``; ``report.reference == "applied"``.
        - **CFG edited since applied** -- what was applied vs the current
          CFG layout (``report.cfg_changes``/``cfg_added``/
          ``cfg_removed``; ``layout_in_cfg=False`` if the layout has since
          been renamed or removed). Report only: nothing is re-applied.

        With nothing recorded for the chosen layout (inferred, or an
        explicit layout other than the applied one) the live segments are
        compared with the CFG layout directly (``reference == "cfg"``). If
        live geometry doesn't fit the applied layout but exactly fits
        another registered one, a note says so (e.g. a preset that carried
        segment geometry was loaded since).

        Each entry is paired with the live segment at its id and compared
        with a structure-only ``LAYOUT`` diff (``segment_diff``): geometry,
        ``rev``/``mi``/``grp``/``spc``/``of``/``bm`` (+ 2D), each
        normalized exactly as ``set_layout()`` would send it, and the name
        -- a device-side rename or a cleared name is drift, and the next
        ``set_layout()`` rewrites it (the CFG name wins). Appearance is
        never part of a layout. Live segments beyond the layout's ids are
        reported as ``extra`` (a ``set_layout()`` would delete them).
        ``INFO`` rows (e.g. ``bm`` on a pre-16 controller, which doesn't
        report it) are shown but don't break ``matches``.

        ``ctrl_name`` restricts the report to one controller. A controller
        that can't be reached gets a report with ``error`` set rather than
        failing the whole call.
        """
        if ctrl_name is not None and ctrl_name not in self._ctrl:
            raise KeyError(
                f"{ctrl_name!r} is not a controller in this Installation "
                f"(have: {list(self._ctrl)})."
            )
        if ctrl_name is not None and layout_name is not None and layout_name not in self.layouts.get(ctrl_name, {}):
            raise ValueError(
                f"{ctrl_name!r} has no layout named {layout_name!r} registered "
                f"(available: {list(self.layouts.get(ctrl_name, {}))})."
            )
        targets = [ctrl_name] if ctrl_name is not None else list(self._ctrl)
        results = await asyncio.gather(
            *(self._ctrl[n].fetch_live() for n in targets), return_exceptions=True
        )
        reports: dict[str, LayoutDriftReport] = {}
        for name, result in zip(targets, results):
            if isinstance(result, (WLEDConnectionError, WLEDInvalidResponseError)):
                reports[name] = LayoutDriftReport(name, None, "error", error=result)
            elif isinstance(result, BaseException):
                raise result
            else:
                reports[name] = self._layout_drift_one(name, result, layout_name)
        return reports

    @staticmethod
    def _rank_layouts(layouts: dict, live: list, ctx) -> list[tuple[str, int, int]]:
        """``(layout name, geometry mismatches, other counted differences)``
        for every registered layout against ``live``, best first."""
        candidates = []
        for lname, entries in layouts.items():
            diffs, missing, extra = compare_layout(entries, live, ctx)
            geo = geometry_mismatches(diffs, missing, extra)
            other = sum(
                1
                for d in diffs.values()
                for r in d.counted
                if r.category is not Category.GEOMETRY
            )
            candidates.append((lname, geo, other))
        candidates.sort(key=lambda c: (c[1], c[2]))
        return candidates

    def _layout_drift_one(
        self, ctrl_name: str, base: dict, layout_name: Optional[str]
    ) -> LayoutDriftReport:
        device = self._ctrl[ctrl_name]
        layouts = self.layouts.get(ctrl_name, {})
        live = State.from_json(base["state"]).seg or []
        ctx = device.diff_context(base)
        notes: list[str] = []
        if device._pending_prune_from is not None:
            notes.append(
                f"set_layout({device.active_layout!r}) is staged but not synced; "
                "compared against what's live now"
            )
        # applied_layout is only ever set by a confirmed push (or the
        # store), so a staged-but-unsynced layout never shows up here.
        applied = device.applied_layout
        if applied is not None and applied.layout is None:
            applied = None
        candidates: list[tuple[str, int, int]] = []
        if layout_name is not None:
            if layout_name not in layouts:
                notes.append(f"no layout named {layout_name!r} registered on this controller")
                return LayoutDriftReport(ctrl_name, None, "none", notes=notes)
            chosen, source = layout_name, "explicit"
        elif applied is not None:
            chosen = applied.layout
            source = "active" if applied.source == "session" else "stored"
        elif not layouts:
            return LayoutDriftReport(ctrl_name, None, "none", notes=notes)
        else:
            candidates = self._rank_layouts(layouts, live, ctx)
            if candidates[0][1] != 0:
                return LayoutDriftReport(
                    ctrl_name, None, "unmatched", candidates=candidates, notes=notes
                )
            chosen, source = candidates[0][0], "inferred"
            notes.append("no applied layout recorded; inferred from live geometry")
            ties = [c[0] for c in candidates if c[1] == 0 and c[2] == candidates[0][2]]
            if len(ties) > 1:
                notes.append(f"ambiguous: {ties} match equally well; pass layout_name= to choose")

        report = LayoutDriftReport(ctrl_name, chosen, source, candidates=candidates, notes=notes)
        if applied is not None and applied.layout == chosen:
            report.reference = "applied"
            report.applied_at = applied.at
            reference_entries = applied.as_layout_entries()
            when = "this session" if applied.source == "session" else "recorded in device_state"
            notes.append(f"compared against what was applied at {applied.at} ({when})")
            if chosen in layouts:
                report.cfg_changes, report.cfg_added, report.cfg_removed = layout_entries_changes(
                    applied.entries, layouts[chosen]
                )
            else:
                report.layout_in_cfg = False
                notes.append(
                    f"layout {chosen!r} is no longer in the CFG (renamed or removed since it "
                    "was applied); nothing is re-applied automatically"
                )
        else:
            reference_entries = layouts[chosen]
            if applied is not None:
                notes.append(f"the last layout applied to this controller is {applied.layout!r}")
        report.segments, report.missing, report.extra = compare_layout(reference_entries, live, ctx)
        if source in ("active", "stored") and layouts and geometry_mismatches(
            report.segments, report.missing, report.extra
        ):
            fits = [c[0] for c in self._rank_layouts(layouts, live, ctx) if c[1] == 0]
            if fits:
                notes.append(
                    f"live geometry doesn't fit {chosen!r} but fits {fits} -- changed outside "
                    "set_layout() (e.g. a preset carrying segment geometry)?"
                )
        return report

    async def print_layout_drift(
        self, ctrl_name: Optional[str] = None, layout_name: Optional[str] = None
    ) -> dict[str, LayoutDriftReport]:
        """``layout_drift()``, printed (one summary per controller).
        Returns the reports."""
        reports = await self.layout_drift(ctrl_name, layout_name)
        print("\n".join(r.summary() for r in reports.values()))
        return reports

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

    async def sync(self):
        """
        Push every controller's pending diff to its device, concurrently.
        Generally the final call in a chain of updates, e.g.
        ``await installation.seg(fx=102, bri=255).pal(27).sync()`` or
        ``await installation.set_layout("string").state(ps=21).sync()``,
        including a chain that staged different layouts on different
        controllers via multiple ``set_layout(name, ctrl_name)`` calls --
        every controller's ``update()`` still runs in the same
        concurrent batch either way.

        Not decorated with ``@gather_await`` like the other fan-out
        methods below, since this needs to rebuild ``self.seg_idx`` from
        every controller's current ``named_seg_index`` after ALL of them
        have actually finished (success or failure) -- ``set_layout()``
        already updates ``seg_idx`` optimistically at stage time, but if
        a controller's push then fails, ``Device.update()`` rolls its
        ``named_seg_index`` back to pre-``set_layout()`` locally; this is
        what makes sure ``self.seg_idx`` reflects that rollback too,
        rather than staying stuck pointing at a layout that was never
        actually applied.

        Deliberately calls ``asyncio.gather(..., return_exceptions=True)``
        rather than letting a controller's exception propagate straight
        out of a bare ``gather()`` -- with the default
        ``return_exceptions=False``, ``gather()`` raises as soon as the
        FIRST controller's ``update()`` fails, WITHOUT waiting for the
        others still in flight to finish. A plain ``try/finally`` around
        that (this method's previous shape) would then run
        ``_rebuild_seg_idx()`` immediately, which could read a
        still-in-flight controller's ``named_seg_index`` *before* its own
        ``update()`` had a chance to roll back from a failure of its
        own -- a real race, not just a theoretical one, once a single
        ``sync()`` call can cover multiple controllers each mid-rollback
        independently (exactly the case a chained multi-controller
        ``set_layout()`` call creates). Collecting every result first (each
        controller's own ``update()`` has already completed its own
        rollback internally by the time it appears in ``results``, success
        or failure) and rebuilding ``seg_idx`` only after ALL of them are
        done closes that race -- every controller's contribution to
        ``self.seg_idx`` is guaranteed final, not a snapshot of one still
        mid-flight.

        If exactly one controller failed, that exception is re-raised
        directly (unchanged behavior from before). If more than one
        failed in the same ``sync()`` call, the first (in ``self.ctrl``
        order) is re-raised and the rest are reported via
        ``RuntimeWarning`` rather than silently dropped -- multiple
        concurrent controller failures are rare enough, and raising a
        single exception type keeps this method's return contract simple
        for callers that just want to know sync() failed.
        """
        results = await asyncio.gather(
            *(c.update() for c in self.ctrl), return_exceptions=True
        )
        self._rebuild_seg_idx()
        errors = [r for r in results if isinstance(r, BaseException)]
        if errors:
            if len(errors) > 1:
                warnings.warn(
                    f"sync(): {len(errors)} controllers failed; raising "
                    f"the first ({type(errors[0]).__name__}) -- others: "
                    + ", ".join(f"{type(e).__name__}: {e}" for e in errors[1:]),
                    RuntimeWarning,
                )
            raise errors[0]
        return results
    
    async def sync_save(
        self,
        name: str,
        id: Optional[int | tuple[int, int]] = None,
        overwrite: bool = False,
        prepend_layout: bool = True,
        save_brightness: bool = False,
        save_segment_bounds: bool = True,
        ctrl_names: Optional[list[str]] = None,
    ) -> None:
        """Save the installation's current (or about-to-be-current) state as
        a preset, written identically across every targeted controller.

        ``id``: a specific preset id to write to, or a ``(start, stop)``
        range (stop exclusive, so ``(20, 30)`` covers 20-29) to pick from.
        Omit for "anywhere in 1-250". A specific id must be free on every
        targeted controller unless ``overwrite=True``. A range picks the
        lowest free id across every targeted controller when
        ``overwrite=False``; when ``overwrite=True`` it instead picks the
        lowest id in the range that ISN'T YET recorded as
        Installation-synced (see the synced-preset store below) -- letting
        repeated calls into the same range fill it forward, even if picking
        a given id means overwriting unrelated, non-synced content some
        controller happens to already have there.

        ``ctrl_names``: restrict this save to a subset of the Installation's
        controllers (default: all of them). This is the backfill path: to
        bring a newly-added controller in line with an existing synced
        preset, rebuild whatever chain originally produced that look,
        targeted at just the new controller, then
        ``sync_save(name, id=<existing id>, overwrite=True,
        ctrl_names=[<new ctrl_name>])`` -- the write joins that id's
        existing record instead of starting a new one. ``sync_coverage()``
        reports which controllers are missing which synced ids.

        ``prepend_layout``: prefixes ``name`` with ``self.curr_layout``
        (e.g. ``"strings_overlay:shimmer"``) -- raises if no layout is
        currently staged via ``set_layout()``.

        ``save_brightness``/``save_segment_bounds``: WLED's ``ib``/``sb``
        psave options -- see State's field-table docstring.

        If a ``ps``/``pl`` load is staged earlier in the same chain and
        hasn't reached the device yet, this pushes it first in its own
        request -- otherwise this call's ``psave`` would race WLED's
        asynchronous preset/playlist apply and could capture mid-transition
        state (see Device.update()'s own ps/pl handling, roadmap item 11).
        Every other kind of pending change (seg/eff/pal/state edits) rides
        along in this call's own final sync(), same as any other chained
        builder call -- no extra round trip for those.
        """
        targets = ctrl_names if ctrl_names is not None else list(self._ctrl)
        unknown = [n for n in targets if n not in self._ctrl]
        if unknown:
            raise KeyError(
                f"Not a controller in this Installation: {unknown} (have: {list(self._ctrl)})."
            )
        if not targets:
            raise ValueError("ctrl_names was given but empty -- nothing to save to.")

        targets_id = id is not None and not isinstance(id, tuple)
        targets_range = id is not None and isinstance(id, tuple)

        if targets_id and not (1 <= id <= 250):
            raise ValueError(f"Preset ids must be 1-250, got {id}.")
        if targets_range:
            start_id, stop_id = id
            if not (1 <= start_id < stop_id <= 251):
                raise ValueError(
                    f"Invalid preset id range {id}; ids run 1-250 (stop exclusive, "
                    f"so (1, 251) covers all of them)."
                )
        if overwrite and id is None:
            raise ValueError(
                "overwrite=True needs a specific id or an id range to know what "
                "it's allowed to overwrite -- pass one, or leave overwrite=False "
                "to pick any free slot."
            )

        if prepend_layout:
            if self.curr_layout is None:
                raise ValueError(
                    "prepend_layout=True but no layout is currently staged -- "
                    "call set_layout('layout_name') earlier in the chain, or "
                    "pass prepend_layout=False."
                )
            full_name = f"{self.curr_layout}:{name}"
        else:
            full_name = name

        # WLED's savePreset() (presets.cpp) copies the "n" field into a
        # 33-byte buffer via strlcpy(saveName, sObj["n"].as<const char*>(), 33)
        # -- 32 usable BYTES (not characters; UTF-8 on the wire), truncated
        # silently with no error surfaced back. Raising here instead of
        # truncating-and-warning: with prepend_layout on, a range/overwrite
        # fill of an Installation-synced id space could otherwise leave
        # every preset in it distinguishable only by its shared, truncated
        # layout-name prefix -- unusable, and easy to not notice until
        # you're looking at the WLED app's preset list.
        name_bytes = len(full_name.encode("utf-8"))
        if name_bytes > 32:
            raise ValueError(
                f"{full_name!r} is {name_bytes} bytes, over WLED's 32-byte "
                f"limit for the preset 'n' field ({name_bytes - 32} byte(s) "
                f"too long) -- firmware truncates this silently. Shorten "
                f"the name" + (" or the layout name" if prepend_layout else "") + "."
            )

        identity_keys = [self.identity_by_ctrl[n].key for n in targets]

        if targets_id:
            populated_elsewhere = [
                n for n in targets if id in self._ctrl[n]._populated_preset_slots
            ]
            if populated_elsewhere and not overwrite:
                raise ValueError(
                    f"Preset id {id} is already in use on {populated_elsewhere} -- "
                    f"pass overwrite=True to replace it."
                )
            _id = id
        else:
            candidate_space = range(*id) if targets_range else range(1, 251)
            if not overwrite:
                available = sorted(
                    i for i in self._available_preset_sync_slots(targets) if i in candidate_space
                )
                if not available:
                    raise ValueError(
                        f"No preset id free across {targets} in "
                        f"{'range ' + str(id) if targets_range else 'the full 1-250 space'} -- "
                        f"pass overwrite=True to reuse an already-occupied, non-synced id."
                    )
                _id = available[0]
            else:
                unsynced = [i for i in candidate_space if not self._synced_presets.is_synced(i)]
                if not unsynced:
                    raise ValueError(
                        f"Every id in {id} is already Installation-synced -- nothing "
                        f"left to claim. Use clear_synced_store({id}) first if you "
                        f"want to redo some of them."
                    )
                _id = unsynced[0]

        existing = self._synced_presets.devices_for(_id)
        stale = {
            k: e for k, e in existing.items()
            if k not in identity_keys and e["name"] != full_name
        }
        if stale:
            stale_ctrls = sorted(self.ctrl_by_identity_key.get(k, k) for k in stale)
            warnings.warn(
                f"sync_save(): preset id {_id} is recorded as "
                f"{sorted({e['name'] for e in stale.values()})} on {stale_ctrls}, which "
                f"this call doesn't target -- writing {full_name!r} here will leave "
                f"those controllers with a diverged name for the same id.",
                RuntimeWarning,
            )

        needs_presync = any(
            "ps" in self._ctrl[n].state._updated or "pl" in self._ctrl[n].state._updated
            for n in targets
        )
        if needs_presync:
            await self.sync()

        for n in targets:
            self._ctrl[n].set_state_kwargs(
                psave=_id, n=full_name, sb=save_segment_bounds, ib=save_brightness
            )
        await self.sync()

        mismatched = [
            n for n in targets
            if self._ctrl[n].presets.get(_id) is None
            or self._ctrl[n].presets[_id].n != full_name
        ]
        if mismatched:
            warnings.warn(
                f"sync_save(): preset {_id}'s stored name doesn't match what "
                f"was sent ({full_name!r}) on {mismatched} -- check that "
                f"controller's actual presets.json.",
                RuntimeWarning,
            )

        self._synced_presets.mark_synced(_id, full_name, identity_keys)

        print(f"Saved {full_name!r} to preset id {_id} on {len(targets)} controller(s): {targets}")

    def sync_coverage(self) -> dict:
        """For every currently Installation-synced preset id, the ctr_names
        of registered controllers that DON'T yet have it -- read-only, no
        network I/O. Empty per-id list means that id is fully covered by
        every controller currently in this Installation. Use with
        sync_save(..., id=<that id>, overwrite=True, ctrl_names=[...]) to
        backfill a gap, e.g. after adding a new controller."""
        gaps = {}
        all_keys = set(self.ctrl_by_identity_key)
        for preset_id in self._synced_presets.all_ids():
            recorded_keys = set(self._synced_presets.devices_for(preset_id))
            missing_keys = all_keys - recorded_keys
            if missing_keys:
                gaps[preset_id] = sorted(self.ctrl_by_identity_key[k] for k in missing_keys)
        return gaps

    def clear_synced_store(self, id_or_range) -> None:
        """Release Installation-synced bookkeeping for one id or a
        (start, stop) range (stop exclusive, same convention as sync_save's
        id) -- WITHOUT touching anything on the devices themselves. Use this
        before a deliberate redo pass: e.g. you filled ids 20-29 via ten
        sync_save(id=(20, 30), overwrite=True) calls, and now want to redo
        all ten with a changed flag (like save_brightness=True) --
        clear_synced_store((20, 30)) forgets the store's record for those
        ids so the next ten sync_save(id=(20, 30), overwrite=True) calls
        fill forward from 20 again instead of treating them as already
        spoken for. The actual overwrite of what's sitting in those slots
        still happens through the normal sync_save() write, not here."""
        ids = [id_or_range] if isinstance(id_or_range, int) else list(range(*id_or_range))
        self._synced_presets.clear(ids)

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
    async def status_update(self):
        return [c.status_update() for c in self.ctrl]

    def bri(self, val: int) -> "Installation":
        [c.bri(val) for c in self.ctrl]
        return self

    def _resolve_by_kwd(self, seg_kwd: str) -> dict[int, list[int]]:
        return self._resolve_selector(seg_kwd=seg_kwd)

    def _resolve_selector(
        self,
        seg_kwd: Optional[str | list[str]] = None,
        seg_tags: Optional[list[str]] = None,
        tag_mode: str = "any",
        where_tags: Optional[str] = None,
        exclude_kwd: Optional[str] = None,
    ) -> dict[int, list[int]]:
        """Resolve a name-substring filter (``seg_kwd``), a tag filter
        (``seg_tags``/``tag_mode``), a boolean tag-query filter
        (``where_tags``), and a name-substring exclusion (``exclude_kwd``)
        into ``{cidx: [sidx, ...]}`` -- the same shape
        ``_ctrl_indexed_set()`` already produces for ``seg_kwd`` alone
        (``_resolve_by_kwd()`` is now a thin wrapper over this).

        All filters narrow the same candidate set of named segments
        (``self.seg_idx``) and combine with AND when more than one is
        given -- e.g. ``seg_kwd="trunk", seg_tags=["overlay"]`` matches
        only a segment whose name contains "trunk" AND carries the
        "overlay" tag, precisely disambiguating the ``boundary_overlay``
        naming collision the basic-layouts generator accepted rather than
        engineered around (see ``_generate_basic_layout_records()``).

        ``seg_kwd`` also accepts a list of substrings, matching a name
        containing *any* of them (a bare string still works exactly as
        before).

        ``tag_mode="any"`` (default) matches a segment carrying at least
        one of ``seg_tags``; ``"all"`` requires every one of them.
        ``where_tags`` is a strict superset of what ``seg_tags``/
        ``tag_mode`` can express (``"a | b"`` and ``"a & b"``
        respectively) -- see ``wled_control.tag_query`` for the grammar
        (``&``/``|``/``!``/parens over tag names, e.g.
        ``"(trunk | branch) & even & !overlay"``). ``seg_tags``/
        ``tag_mode`` remain supported as the simpler any/all shorthand;
        nothing stops a caller from passing both ``seg_tags`` and
        ``where_tags``, but there's no reason to.

        ``exclude_kwd`` removes from the candidate set any name
        containing that substring -- the substring analog of
        ``where_tags``'s ``!tag``, useful because ``where_tags`` only
        sees tags, not raw name substrings (e.g. "everything matching
        'eave' except names containing 'accent'" still needs
        ``exclude_kwd``; ``where_tags`` can't express it).
        """
        return self._ctrl_indexed_set(
            self._select_names(seg_kwd, seg_tags, tag_mode, where_tags, exclude_kwd)
        )

    def _select_names(
        self,
        seg_kwd: Optional[str | list[str]] = None,
        seg_tags: Optional[list[str]] = None,
        tag_mode: str = "any",
        where_tags: Optional[str] = None,
        exclude_kwd: Optional[str] = None,
    ) -> set[str]:
        """The named segments ``_resolve_selector()`` would target, as
        names (see its docstring for the filters)."""
        names = set(self.seg_idx.keys())
        if seg_kwd is not None:
            kwds = [seg_kwd] if isinstance(seg_kwd, str) else list(seg_kwd)
            names = {n for n in names if any(k in n for k in kwds)}
        if seg_tags is not None:
            wanted = set(seg_tags)
            if tag_mode == "any":
                names = {n for n in names if wanted & self.seg_tags.get(n, set())}
            elif tag_mode == "all":
                names = {n for n in names if wanted <= self.seg_tags.get(n, set())}
            else:
                raise ValueError(f'tag_mode must be "any" or "all", got {tag_mode!r}')
        if where_tags is not None:
            query = parse_tag_query(where_tags)
            names = {n for n in names if query.matches(self.seg_tags.get(n, set()))}
        if exclude_kwd is not None:
            names = {n for n in names if exclude_kwd not in n}
        return names

    def tag(self, name: str, *tags: str, persist: bool = False) -> "Installation":
        """Add one or more tags to an already-named segment -- no network
        I/O, nothing sent to WLED (tags are ``wled_control``-only
        bookkeeping, never part of a ``Segment``'s wire format). Raises
        ``KeyError`` if ``name`` isn't a currently-live named segment,
        same convention ``Device._target_seg()`` uses for an unknown name.

        ``persist=False`` (default): session-only. Survives
        ``sync()``/``_rebuild_seg_idx()`` calls as long as ``name`` stays
        live, and is gone in a new session.

        ``persist=True``: also written to the config file, on the entry
        named ``name`` in its controller's *active* layout only (roadmap
        item 14 section B) -- the same name in other layouts is left
        alone. Needs a file-backed installation (``load()``, or
        ``save_cfg(name)`` once); see ``_persist_tag_edits()`` for what is
        refused and when. Nothing changes -- in memory or on disk -- if
        the write is refused.
        """
        if name not in self.seg_idx:
            raise KeyError(f"{name!r} is not a named segment (have: {list(self.seg_idx)}).")
        if persist:
            self._persist_tag_edits({name: (set(tags), set())})
        self.seg_tags.setdefault(name, set()).update(tags)
        for t in tags:
            self.tag_idx.setdefault(t, set()).add(name)
        return self

    def untag(self, name: str, *tags: str, persist: bool = False) -> "Installation":
        """Remove one or more tags from a named segment, or every tag it
        has if none are given. A no-op for a tag the segment didn't have.
        Raises ``KeyError`` for a name that isn't a currently-live named
        segment.

        ``persist=False`` (default): session-only. Removing a tag that's
        declared in the layout's own entries only sticks until the next
        rebuild re-merges it from that source of truth (see
        ``_rebuild_seg_idx()``).

        ``persist=True``: removed from the config file's entry in the
        active layout too (and from the controller's declared tags), so
        it stays gone -- in this session and the next. Same rules and
        refusals as ``tag(..., persist=True)``.
        """
        if name not in self.seg_idx:
            raise KeyError(f"{name!r} is not a named segment (have: {list(self.seg_idx)}).")
        if persist:
            self._persist_tag_edits({name: (set(), set(tags) if tags else None)})
        current = self.seg_tags.get(name, set())
        remove = set(tags) if tags else set(current)
        current -= remove
        if current:
            self.seg_tags[name] = current
        else:
            self.seg_tags.pop(name, None)
        for t in remove:
            names = self.tag_idx.get(t)
            if names is not None:
                names.discard(name)
                if not names:
                    self.tag_idx.pop(t, None)
        return self

    def add_tag_where(
        self,
        *tags: str,
        seg_kwd: Optional[str | list[str]] = None,
        seg_tags: Optional[list[str]] = None,
        tag_mode: str = "any",
        where_tags: Optional[str] = None,
        exclude_kwd: Optional[str] = None,
        persist: bool = False,
    ) -> "Installation":
        """Add ``tags`` to every live named segment the selector matches --
        the same filters as ``seg()``/``eff()`` (``seg_kwd``, ``seg_tags``/
        ``tag_mode``, ``where_tags``, ``exclude_kwd``; combined with AND).
        At least one filter is required, so a bare call can't tag
        everything by accident. No match is a silent no-op (the
        ``seg_tags`` convention); check with ``names_with_tag()``.

            install.add_tag_where("canopy", where_tags="branch & (upper | mid)", persist=True)

        ``persist=True`` writes every matched entry in one file write (one
        history version), with the same rules as
        ``tag(..., persist=True)``: active layout only, file-backed only,
        all-or-nothing.
        """
        if not tags:
            raise ValueError("add_tag_where() needs at least one tag to add")
        if seg_kwd is None and seg_tags is None and where_tags is None and exclude_kwd is None:
            raise ValueError(
                "add_tag_where() needs a selector (seg_kwd=, seg_tags=, where_tags= or "
                "exclude_kwd=) -- use tag(name, ...) for a single segment"
            )
        names = self._select_names(seg_kwd, seg_tags, tag_mode, where_tags, exclude_kwd)
        if persist and names:
            self._persist_tag_edits({n: (set(tags), set()) for n in names})
        for n in sorted(names):
            self.tag(n, *tags)
        return self

    def _cfg_entries_for(self, name: str) -> tuple[str, str, list[LayoutEntry]]:
        """``(ctrl_name, layout_name, entries)`` -- the config entries named
        ``name`` in its controller's active layout (what ``persist=True``
        writes to). Raises ``ValueError`` if there's no such entry, e.g.
        the layout was set on ``self.layouts`` by hand rather than coming
        from the config."""
        device = self.ctrl[self.seg_idx[name]["cidx"]]
        ctrl, layout = device.ctrl_name, device.active_layout
        cc = self.cfg.controllers.get(ctrl)
        entries = [e for e in (cc.layouts.get(layout, []) if cc and layout else []) if e.name == name]
        if not entries:
            raise ValueError(
                f"can't persist a tag on {name!r}: its controller {ctrl!r} has no config entry "
                f"named {name!r} in its active layout {layout!r}"
            )
        return ctrl, layout, entries

    def _persist_tag_edits(self, edits: dict[str, tuple[set[str], Optional[set[str]]]]) -> None:
        """Apply ``{name: (tags to add, tags to remove -- None = all)}`` to
        the config entries in each name's active layout and write the file
        once. All-or-nothing: refused before anything changes if the
        installation isn't file-backed (``ValueError``), the file changed
        on disk since load (``ConfigChangedOnDisk``), or a name has no
        config entry (``ValueError``); if the write itself fails the
        entries are restored. On success, the registered layout and the
        device's declared tags follow, so the next ``_rebuild_seg_idx()``
        agrees with the file. The caller updates the runtime
        ``seg_tags``/``tag_idx`` afterwards."""
        if self.cfg.path is None:
            raise ValueError(
                "persist=True needs a file-backed installation -- use Installation.load(name), "
                "or call save_cfg(name) once to create the file"
            )
        self.cfg.check_unchanged()
        targets = []
        for name, (add, remove) in edits.items():
            ctrl, layout, entries = self._cfg_entries_for(name)
            targets.append((name, ctrl, layout, entries, add, remove))
        before = [(e, set(e.tags)) for *_, entries, _a, _r in targets for e in entries]
        for _name, _ctrl, _layout, entries, add, remove in targets:
            for e in entries:
                if remove is None:
                    e.tags.clear()
                else:
                    e.tags -= remove
                e.tags |= add
        try:
            self.cfg.save()
        except BaseException:
            for e, tags in before:
                e.tags = tags
            raise
        for name, ctrl, layout, entries, _add, _remove in targets:
            cc = self.cfg.controllers[ctrl]
            if layout in self.layouts.get(ctrl, {}):
                self.layouts[ctrl][layout] = [e.as_tuple() for e in cc.layouts[layout]]
            device = self._ctrl[ctrl]
            declared = set().union(*(e.tags for e in entries))
            if declared:
                device.named_tags[name] = declared
            else:
                device.named_tags.pop(name, None)

    def tags_for(self, name: str) -> set[str]:
        """Every tag currently on a named segment (empty set if none)."""
        return set(self.seg_tags.get(name, set()))

    def names_with_tag(self, tag: str) -> set[str]:
        """Every named segment currently carrying ``tag`` (empty set if
        none) -- the reverse-index lookup ``self.tag_idx`` exists for."""
        return set(self.tag_idx.get(tag, set()))

    def seg(
        self,
        seg_kwd=None,
        seg_id=None,
        seg_tags=None,
        tag_mode="any",
        where_tags=None,
        exclude_kwd=None,
        **kwargs,
    ) -> "Installation":
        """Update segment fields across controllers.

        ``seg_kwd``: a substring (or list of substrings, matching any of
        them) matched against every named segment across every controller
        (e.g. ``"eave"`` matches segments on both h0 and h1).
        ``seg_tags``/``tag_mode``: filter by tag instead of (or in addition
        to -- combined with AND) ``seg_kwd``; see ``_resolve_selector()``.
        ``where_tags``: a boolean tag-query expression (``&``/``|``/``!``/
        parens), strictly more expressive than ``seg_tags``/``tag_mode`` --
        see ``wled_control.tag_query`` and ``_resolve_selector()``.
        ``exclude_kwd``: a substring that removes matching names from the
        candidate set.
        ``seg_id``: passed straight through to each controller's
        ``set_seg_kwargs`` when none of ``seg_kwd``/``seg_tags``/
        ``where_tags``/``exclude_kwd`` is used.
        """
        if (
            seg_kwd is not None
            or seg_tags is not None
            or where_tags is not None
            or exclude_kwd is not None
        ):
            idx = self._resolve_selector(seg_kwd, seg_tags, tag_mode, where_tags, exclude_kwd)
            [c.set_seg_kwargs(seg_id=idx.get(i), **kwargs) for i, c in enumerate(self.ctrl) if i in idx]
        else:
            [c.set_seg_kwargs(seg_id, **kwargs) for c in self.ctrl]
        return self

    def state(self, **kwargs) -> "Installation":
        [c.set_state_kwargs(**kwargs) for c in self.ctrl]
        return self

    def eff(
        self,
        eff_id: int,
        seg_kwd=None,
        seg_id=None,
        seg_tags=None,
        tag_mode="any",
        where_tags=None,
        exclude_kwd=None,
    ) -> "Installation":
        if (
            seg_kwd is not None
            or seg_tags is not None
            or where_tags is not None
            or exclude_kwd is not None
        ):
            idx = self._resolve_selector(seg_kwd, seg_tags, tag_mode, where_tags, exclude_kwd)
            [c.set_effect(eff_id, seg_id=idx.get(i)) for i, c in enumerate(self.ctrl) if i in idx]
        else:
            [c.set_effect(eff_id, seg_id=seg_id) for c in self.ctrl]
        return self

    def pal(
        self,
        val: int,
        seg_kwd=None,
        seg_id=None,
        seg_tags=None,
        tag_mode="any",
        where_tags=None,
        exclude_kwd=None,
    ) -> "Installation":
        if (
            seg_kwd is not None
            or seg_tags is not None
            or where_tags is not None
            or exclude_kwd is not None
        ):
            idx = self._resolve_selector(seg_kwd, seg_tags, tag_mode, where_tags, exclude_kwd)
            [c.set_pal(val, seg_id=idx.get(i)) for i, c in enumerate(self.ctrl) if i in idx]
        else:
            [c.set_pal(val, seg_id=seg_id) for c in self.ctrl]
        return self

    def speed(
        self,
        val: int,
        seg_kwd=None,
        seg_id=None,
        seg_tags=None,
        tag_mode="any",
        where_tags=None,
        exclude_kwd=None,
    ) -> "Installation":
        if (
            seg_kwd is not None
            or seg_tags is not None
            or where_tags is not None
            or exclude_kwd is not None
        ):
            idx = self._resolve_selector(seg_kwd, seg_tags, tag_mode, where_tags, exclude_kwd)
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

